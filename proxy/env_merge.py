"""fnmusic-ext .env 安全合并工具（防覆盖 / 平滑升级）.

install.sh 在写入 .env 前先收集“本次安装期望的配置”，再调用本模块与
已有 .env 做增量合并：

- 已存在的配置项一律保留用户现有值（密钥、自定义路径、ONLINE_SOURCES 等），
  除非该键出现在 explicit（用户本次明确提供了新值）列表中；
- 新版本引入的新配置项 / 缺失配置项自动安全补齐；
- 用户手工添加的自定义键原样保留；
- 用户手写的注释/非赋值行按原顺序去重后保留在文件末尾（合并多次不堆积）；
- 合并结果原子写入并保持 0640 权限及已有共享组，合并前由调用方负责备份。

CLI:
    python3 proxy/env_merge.py --existing .env --desired desired.env \
        --output .env --explicit KEY1,KEY2 [--quiet]
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_ENV_LOCK = threading.RLock()
NETEASE_PLAYLIST_RECIPIENTS_KEY = "FNMUSIC_NETEASE_PLAYLIST_USER_GUIDS"


def parse_netease_playlist_recipient_guids(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        try:
            guids = json.loads(raw)
            if isinstance(guids, list) and all(
                isinstance(guid, str) and guid and guid.isprintable()
                and guid == guid.strip() and guid != "shared" for guid in guids
            ):
                return tuple(sorted(set(guids)))
        except (ValueError, RecursionError):
            pass
    raise ValueError("网易账号歌单接收用户必须是有效用户 GUID 的 JSON 数组")


@contextmanager
def _thread_env_lock(deadline: float | None):
    acquired = (_ENV_LOCK.acquire() if deadline is None else
                _ENV_LOCK.acquire(timeout=max(0.0, deadline - time.monotonic())))
    if not acquired:
        raise TimeoutError("配置文件正忙，未写入配置")
    try:
        yield
    finally:
        _ENV_LOCK.release()


@contextmanager
def env_file_lock(path: str | Path, *, timeout: float | None = None):
    """Serialize read/merge/replace across the host proxy and WebUI."""
    deadline = time.monotonic() + timeout if timeout is not None else None
    with _thread_env_lock(deadline):
        lock_path = Path(str(Path(path).resolve()) + ".lock")

        def _open_lock():
            # Stale root-owned 0640 lock files (from older installs) block
            # non-root callers (appuser / dropped proxy) from opening with
            # "a+b" (flock LOCK_EX needs write permission). Self-heal by
            # unlinking the stale file and recreating it group-writable.
            try:
                return lock_path.open("a+b")
            except PermissionError:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                return lock_path.open("a+b")

        with _open_lock() as lock:
            if os.name == "posix":
                import fcntl
                import stat as _stat
                p = Path(path)
                if p.exists():
                    st = p.stat()
                    if os.geteuid() == 0:
                        try:
                            os.fchown(lock.fileno(), -1, st.st_gid)
                        except OSError:
                            pass
                    # flock(LOCK_EX) requires the fd to be opened for writing,
                    # so the lock MUST be group-writable even though .env itself
                    # is 0640 (group read-only, for secret protection).
                    lock_mode = _stat.S_IMODE(st.st_mode) | 0o020
                else:
                    lock_mode = 0o660
                try:
                    os.fchmod(lock.fileno(), lock_mode)
                except (OSError, PermissionError):
                    # Non-owner (appuser / dropped proxy) cannot fchmod a
                    # root-created lock file; the mode was already set correctly
                    # by the creator, so just continue.
                    pass
                if deadline is None:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                else:
                    while True:
                        try:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("配置文件正忙，未写入配置")
                            time.sleep(min(0.01, remaining))
            else:
                import msvcrt
                lock.seek(0)
                if not lock.read(1):
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                if deadline is None:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    while True:
                        try:
                            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("配置文件正忙，未写入配置")
                            time.sleep(min(0.01, remaining))
            try:
                yield
            finally:
                if os.name == "posix":
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                else:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

# 第三音源 lxmusic（洛雪音乐源）默认配置：合并时自动识别并安全补齐
LX_COMMENT = "洛雪音乐源 lxmusic（第三音源，宿主机端口 8772 -> 容器 8000）"
LX_DEFAULTS: "list[tuple[str, str]]" = [
    ("FNMUSIC_LX_ENABLED", "true"),
    ("FNMUSIC_LX_URL", "http://127.0.0.1:8772"),
    ("FNMUSIC_LX_AUTO_SWITCH", "true"),
    ("FNMUSIC_LX_PLATFORM_PREFERRED", "false"),
    ("FNMUSIC_LX_SOURCE_ORDER", "[]"),
]
LX_PREFIX = "FNMUSIC_LX_"


def escape_single_quoted(value: str) -> str:
    """转义 .env 单引号包裹值中的单引号（与 install.sh dotenv_escape 一致）。"""
    return value.replace("'", "'\\''")


def unquote_env_value(raw: str) -> str:
    """去掉 KEY=VALUE 行 VALUE 部分的引号并还原转义的单引号。"""
    v = raw.strip()
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        inner = v[1:-1]
        return inner.replace("'\\''", "'")
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        inner = v[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return v


def quote_env_value(value: str) -> str:
    return "'" + escape_single_quoted(value) + "'"


def parse_env_text(text: str) -> "tuple[list[tuple[str, str]], list[str]]":
    """解析 .env 文本，规则与 parse_env_file 一致。"""
    kv: "list[tuple[str, str]]" = []
    others: list[str] = []
    for line in str(text or "").splitlines():
        m = _LINE_RE.match(line)
        if m:
            kv.append((m.group(1), unquote_env_value(m.group(2))))
        elif line.strip():
            others.append(line.rstrip())
    return kv, others


def parse_env_file(path: str | Path, *, strict: bool = False) -> "tuple[list[tuple[str, str]], list[str]]":
    """解析 .env 文件。

    返回 (kv_list, other_lines)：kv_list 为按出现顺序的 (key, value) 元组，
    other_lines 为注释/空行等非赋值行（仅记录内容，位置信息不保留）。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        if strict:
            raise
        return [], []
    return parse_env_text(text)


def replace_env_value(text: str, key: str, value: str) -> "tuple[str, bool]":
    """把 .env 文本中生效的最后一处赋值换成 value，其余行原样保留。

    识别规则与 parse_env_text 相同；文本里没有该键时不改动，返回 (原文, False)。
    """
    lines = str(text or "").splitlines(keepends=True)
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        body = line.rstrip("\r\n")
        match = _LINE_RE.match(body)
        if not match or match.group(1) != key:
            continue
        lines[index] = f"{key}={quote_env_value(value)}" + line[len(body):]
        return "".join(lines), True
    return text, False


TRUTHY = {"true", "1", "yes", "on"}


def _env_flag(raw: "str | None") -> "bool | None":
    """解析 .env 布尔值；空值/无法识别返回 None（视为未设置）。"""
    value = str(raw or "").strip().lower()
    if value in TRUTHY:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    return None


def resolve_musicdl_official_search(env: dict, *, env_file_exists: bool) -> bool:
    """缺省 musicdl 官方聚合搜索开关（FNMUSIC_MUSICDL_OFFICIAL_SEARCH）。

    规则：键已存在时服从用户值；缺键时——已安装（.env 存在）且当前启用了
    musicdl 的老用户默认旧版（自实现聚合，行为不变），其余（全新安装、
    未启用 musicdl 的存量安装）默认新版（musicdl 官方聚合）。安装脚本与
    musicdl 服务入口共用本函数，避免两套默认值漂移。
    """
    flag = _env_flag(env.get("FNMUSIC_MUSICDL_OFFICIAL_SEARCH"))
    if flag is not None:
        return flag
    musicdl_on = _env_flag(env.get("FNMUSIC_MUSICDL_ENABLED")) is True
    if env_file_exists and musicdl_on:
        return False
    return True


def merge_env(
    existing: "list[tuple[str, str]]",
    desired: "list[tuple[str, str]]",
    explicit: "set[str] | None" = None,
) -> "tuple[list[tuple[str, str]], dict[str, list[str]]":
    """增量合并配置。

    规则：
    1. desired 中存在、existing 中不存在的键 -> 安全补齐（added）；
    2. explicit 中的键 -> 采用 desired 新值（updated，用户本次明确提供）；
    3. 其余已有键 -> 保留用户现有值（preserved）；
    4. existing 中多出的自定义键 -> 原样保留（custom_kept）。
    """
    explicit = set(explicit or ())
    existing_map = dict(existing)
    desired_map = dict(desired)
    if any(key.startswith("FNMUSIC_") for key in existing_map.keys() | desired_map.keys()):
        # 先迁移旧偏好，再补安装默认值；不能让默认lossless覆盖旧balanced/smooth。
        # 同时支持包导入和安装脚本直接执行本文件，不维护第二套映射。
        try:
            from .quality_policy import quality_migration
        except ImportError:
            from quality_policy import quality_migration
        legacy_keys = {"FNMUSIC_QUALITY_MODE", "FNMUSIC_DL_QUALITY",
                       "FNMUSIC_LX_QUALITY", "FNMUSIC_NETEASE_QUALITY"}
        context = dict(existing_map)
        context.update({key: value for key, value in desired_map.items() if key in explicit})
        proposals = (quality_migration(context) if legacy_keys.intersection(existing_map)
                     else {"FNMUSIC_PLAY_QUALITY": "lossless", "FNMUSIC_DOWNLOAD_QUALITY": "app"})
        for key, value in proposals.items():
            if key in explicit or str(existing_map.get(key) or "").strip():
                continue
            desired_map[key] = value
            if key in existing_map:
                explicit.add(key)  # 空白新键也需要完成一次幂等迁移。
        desired = [(key, desired_map[key]) for key, _ in desired]
        seen_desired = {key for key, _ in desired}
        desired += [(key, value) for key, value in desired_map.items() if key not in seen_desired]
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    summary = {"added": [], "updated": [], "preserved": [], "custom_kept": []}

    for key, _val in existing:
        if key in seen:
            continue
        seen.add(key)
        if key in desired_map:
            if key in explicit:
                result.append((key, desired_map[key]))
                summary["updated"].append(key)
            else:
                result.append((key, existing_map[key]))
                summary["preserved"].append(key)
        else:
            result.append((key, existing_map[key]))
            summary["custom_kept"].append(key)

    for key, val in desired:
        if key in seen:
            continue
        seen.add(key)
        result.append((key, val))
        summary["added"].append(key)

    return result, summary


def ensure_prefix_defaults(
    kv: "list[tuple[str, str]]",
    defaults: "list[tuple[str, str]]" = None,
    prefix: str = LX_PREFIX,
) -> "tuple[list[tuple[str, str]], list[str]]":
    """自动识别并补齐指定前缀（默认 FNMUSIC_LX_*）的缺失配置项。

    已存在的键一律不动（保留用户现有值，包括 false / 自定义 URL），
    仅追加缺失键；返回 (新列表, 追加的键列表)。
    """
    if defaults is None:
        defaults = LX_DEFAULTS
    known = {k for k, _ in kv}
    out = list(kv)
    added: list[str] = []
    for key, val in defaults:
        if key.startswith(prefix) and key not in known:
            out.append((key, val))
            added.append(key)
    return out, added


def render_env(
    kv: "list[tuple[str, str]]",
    header: str = "",
    comments: "dict[str, str] | None" = None,
    trailing: "list[str] | None" = None,
) -> str:
    lines = []
    if header:
        lines.append(f"# {header}")
    for key, val in kv:
        if comments and key in comments:
            lines.append(f"# {comments[key]}")
        lines.append(f"{key}={quote_env_value(val)}")
    if trailing:
        lines.append("")
        lines.extend(trailing)
    return "\n".join(lines) + "\n"


def preserve_user_comments(
    lines: "list[str]",
    header: str = "",
) -> "list[str]":
    """筛出应保留的用户手写注释/非赋值行。

    剔除两类工具自生成行（避免合并多次后堆积）：
    - render_env 写出的文件头注释 ``# {header}``；
    - FNMUSIC_LX_* 键上方的 LX_COMMENT 注释（渲染时会重新生成）。
    其余行按原顺序去重（用户写了两遍相同注释也只保留一份）。
    """
    auto = set()
    if header:
        auto.add(f"# {header}".strip())
    out: "list[str]" = []
    seen: "set[str]" = set()
    for ln in lines:
        stripped = ln.strip()
        if not stripped or stripped in auto:
            continue
        if stripped.lstrip("#").strip() == LX_COMMENT:
            continue
        if stripped in seen:
            continue
        seen.add(stripped)
        out.append(stripped)
    return out


# fsync 返回这些 errno 表示该文件系统不支持落盘刷新，只能沿用旧行为；其余错误
# （EIO 等）必须让写入在 replace 之前失败并保留旧配置。
_FSYNC_UNSUPPORTED = frozenset(filter(None, (
    errno.EINVAL, getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None),
    getattr(errno, "ENOSYS", None))))


def _fsync_directory(directory: Path) -> None:
    """让目录项（rename）本身落盘。"""
    if os.name != "posix":
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        # 新文件内容此时已经落盘；目录刷写失败只会让这次替换在断电后回退为旧的
        # 完好配置，不能把已经生效的保存报告成失败。
        pass
    finally:
        os.close(dir_fd)


def write_env_atomic(path: str | Path, content: str | bytes, mode: int = 0o640) -> None:
    """原子替换写入；临时文件落盘后才 rename，断电后不会留下半截或全 0 的文件。"""
    data = content.encode("utf-8") if isinstance(content, str) else content
    path = Path(path)
    try:
        existing = path.stat()
    except FileNotFoundError:
        existing = None
    tmp_fd, tmp_name = tempfile.mkstemp(dir=str(path.parent or "."), prefix=".env.merge.")
    try:
        with os.fdopen(tmp_fd, "wb") as f:
            f.write(data)
            # 原子替换不能丢失已有共享组。root保留完整属主；非root只改组，
            # 内核允许使用补充组，拒绝时必须在replace之前失败并保留旧配置。
            if existing is not None and hasattr(os, "fchown"):
                if getattr(os, "geteuid", lambda: -1)() == 0:
                    os.fchown(f.fileno(), existing.st_uid, existing.st_gid)
                elif os.fstat(f.fileno()).st_gid != existing.st_gid:
                    os.fchown(f.fileno(), -1, existing.st_gid)
            if hasattr(os, "fchmod"):
                os.fchmod(f.fileno(), mode)
            # os.replace 只保证读到「旧文件或新文件」，不保证新内容已落盘：btrfs 等
            # 文件系统上断电后 rename 可能先于数据持久化，留下大小不变、尾部全 0 的
            # 文件（#173）。
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError as exc:
                if exc.errno not in _FSYNC_UNSUPPORTED:
                    raise
        os.replace(tmp_name, str(path))
        _fsync_directory(path.parent)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


class DotenvError(ValueError):
    pass


def parse_startup_dotenv(text: str) -> dict[str, str]:
    """Parse the installer's shell-quoted dotenv as data, never as commands."""
    env = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        key, sep, value = line.partition("=")
        if not sep or not key.replace("_", "a").isalnum():
            raise DotenvError("invalid dotenv assignment")
        try:
            words = shlex.split(value, comments=True)
        except ValueError:
            raise DotenvError("invalid dotenv quoting") from None
        if len(words) > 1:
            raise DotenvError("dotenv value must be quoted")
        env[key] = words[0] if words else ""
    return env


def _newest_env_backup(path: Path) -> tuple[bytes, str] | None:
    prefix = path.name + ".bak."
    candidates = [path.with_name(path.name + ".webui.bak")]
    candidates.extend(p for p in path.parent.glob(prefix + "*")
                      if re.fullmatch(r"[0-9]{14}", p.name[len(prefix):]))
    snapshots = []
    for candidate in candidates:
        try:
            st = candidate.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            # The installer uses cp -p, so mtime reflects the saved configuration's
            # freshness rather than the time the copy was made.
            snapshots.append((st.st_mtime_ns, candidate.name, candidate))
    for _, name, candidate in sorted(snapshots, reverse=True):
        try:
            data = candidate.read_bytes()
            if b"\0" not in data and parse_startup_dotenv(data.decode("utf-8")):
                return data, name
        except (OSError, ValueError):
            continue
    return None


def _read_env_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def _check_recovery_owner(path: Path) -> None:
    uid = getattr(os, "geteuid", lambda: 0)()
    if uid and path.stat().st_uid != uid:
        # A non-root atomic replace would silently take over a root-owned file.
        raise PermissionError("configuration owner must perform recovery")


def _restore_env(path: Path, log_name: str) -> bytes:
    _check_recovery_owner(path)
    with env_file_lock(path, timeout=10):
        current = _read_env_bytes(path)
        if b"\0" not in current:
            return current
        _check_recovery_owner(path)
        backup = _newest_env_backup(path)
        if backup is None:
            raise DotenvError(".env contains NUL bytes and no intact backup is readable: "
                              ".env.webui.bak, .env.bak.*")
        data, source = backup
        suffix = time.strftime("%Y%m%d%H%M%S", time.gmtime())
        kept = path.with_name(f"{path.name}.bak.corrupt-{suffix}-{time.time_ns() % 10**9:09d}")
        write_env_atomic(path, data, mode=stat.S_IMODE(path.stat().st_mode))
        try:
            write_env_atomic(kept, current, mode=0o600)
            note = f"; damaged copy kept as {kept.name}"
        except OSError:
            note = ""
    print(f"[{log_name}] note: .env contained NUL bytes (damaged by an unclean shutdown); "
          f"restored from {source}{note}", file=sys.stderr, flush=True)
    return data


def read_startup_dotenv(path: Path, *, wait_for_host: float = 0, log_name: str = "takeover") -> str:
    """Repair NUL damage under the shared lock before any service consumes .env."""
    try:
        data = _read_env_bytes(path)
        if b"\0" in data:
            try:
                data = _restore_env(path, log_name)
            except (OSError, DotenvError):
                if wait_for_host <= 0:
                    raise
                # Docker can see a root-owned .env or a 0600 host backup but
                # must not loosen its permissions. Let the host recover it.
                deadline = time.monotonic() + wait_for_host
                while time.monotonic() < deadline:
                    time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                    data = _read_env_bytes(path)
                    if data and b"\0" not in data:
                        break
                else:
                    raise
        return data.decode("utf-8")
    except TimeoutError:
        raise DotenvError("config file busy; damaged .env not repaired") from None
    except OSError:
        raise DotenvError("unable to read or restore .env; check its owner and backup permissions") from None
    except UnicodeDecodeError:
        raise DotenvError(".env is not valid UTF-8") from None


def read_installed_version(env_path: str | Path) -> str:
    """读取现有 .env 中记录的已安装版本（FNMUSIC_VERSION）。"""
    kv, _ = parse_env_file(env_path)
    return dict(kv).get("FNMUSIC_VERSION", "")


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description="fnmusic-ext .env safe merge")
    parser.add_argument("--existing", required=True, help="现有 .env 路径（可不存在）")
    parser.add_argument("--desired", required=True, help="本次安装期望的 .env 内容")
    parser.add_argument("--output", required=True, help="合并结果输出路径")
    parser.add_argument("--explicit", default="", help="用户本次明确提供新值的键，逗号分隔")
    parser.add_argument("--header", default="generated by install.sh — do not commit")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    existing_kv, existing_others = parse_env_file(args.existing)
    desired_kv, _ = parse_env_file(args.desired)
    explicit = {k.strip() for k in args.explicit.split(",") if k.strip()}
    merged, summary = merge_env(existing_kv, desired_kv, explicit)

    # 第三音源 FNMUSIC_LX_* 自动识别：缺失时安全补齐（带注释）
    merged, lx_added = ensure_prefix_defaults(merged)
    summary["added"].extend(lx_added)

    # 用户手写注释不能在升级合并时被静默丢弃：去重后保留在文件末尾
    kept_comments = preserve_user_comments(existing_others, header=args.header)

    write_env_atomic(
        args.output,
        render_env(
            merged,
            args.header,
            comments={k: LX_COMMENT for k, _ in LX_DEFAULTS},
            trailing=kept_comments,
        ),
    )
    if not args.quiet:
        for action in ("added", "updated", "preserved", "custom_kept"):
            keys = summary[action]
            if keys:
                print(f"{action}: {','.join(sorted(keys))}", file=sys.stderr)
    return 0


def recovery_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Recover .env before starting the source services")
    parser.add_argument("path", type=Path)
    parser.add_argument("--wait-for-host", type=float, default=0)
    args = parser.parse_args(argv)
    try:
        read_startup_dotenv(args.path, wait_for_host=args.wait_for_host, log_name="entrypoint")
    except DotenvError as exc:
        parser.exit(1, f"[entrypoint] {exc}\n")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["recover"]:
        raise SystemExit(recovery_main(sys.argv[2:]))
    raise SystemExit(main())
