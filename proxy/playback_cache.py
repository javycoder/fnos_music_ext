"""试听与 HLS 缓存的统一回收器。

只管理两类可复用缓存：
- 当前缓存根第一层的 ``online_*.<音频扩展名>``；
- ``hls/<会话目录>`` 下通过完整性检查的整组 HLS 产物。

曲库音频、入库暂存、重试文件、App 下载转码、歌词、封面、``.ref`` 与未知文件
一律排除。所有删除都在私有元数据确认身份后进行，遇到占用、归属不明或身份
变化时保留并报告。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass, field

from starlette.background import BackgroundTask

try:
    from . import transcode as tc
    from .cache_gc import _KNOWN_EXTS, _ROLLING_AUDIO_RE
    from .maintenance import (
        DANGEROUS,
        _absolute,
        _directory,
        _identity,
        _json,
        _read,
        _regular,
        _stat,
        _within,
    )
except ImportError:  # uvicorn --app-dir proxy / 直接 import app
    import transcode as tc  # type: ignore
    from cache_gc import _KNOWN_EXTS, _ROLLING_AUDIO_RE  # type: ignore
    from maintenance import (  # type: ignore
        DANGEROUS,
        _absolute,
        _directory,
        _identity,
        _json,
        _read,
        _regular,
        _stat,
        _within,
    )

logger = logging.getLogger("fnmusic_proxy.playback_cache")

GC_DIR = ".fnmusic-playback-gc"
META_DIR = "meta"
TRASH_DIR = "trash"
RECORD_VERSION = 1
# 旧版回收器必须视这类记录为未发布缓存，避免降级后绕过曲库复查。
LEGACY_USE_VERSION = 2
ROLLING = "rolling"
HLS = "hls"
TRASH_SUFFIX = ".manifest.json"
IDLE_PROTECT_S = 120.0
PIN_MAX_S = 1800.0

_SEGMENT_RE = re.compile(r"^\d{5}\.m4s$")
_HLS_STATIC = frozenset(("state.json", "preset.m3u8", "init.mp4"))
_META_LOCK = threading.RLock()
_PINS: dict[str, int] = {}
_PIN_EXPIRES: dict[str, float] = {}
_IDLE: dict[str, float] = {}
_RELEASE_HOOK = None


def set_release_hook(hook) -> None:
    """播放保护释放时通知宿主安排一次清理。"""
    global _RELEASE_HOOK
    _RELEASE_HOOK = hook


@dataclass
class CleanupResult:
    removed_entries: int = 0
    reclaimed_bytes: int = 0
    skipped_in_use: int = 0
    skipped_unsafe: int = 0
    error_count: int = 0
    details: list[dict] = field(default_factory=list)

    def note(self, action: str, path: str, reason: str = "") -> None:
        if len(self.details) < 200:
            self.details.append({"action": action, "path": path, "reason": reason})


@dataclass
class _Candidate:
    kind: str
    path: str
    rel: str
    size: int
    completed_ns: int
    last_used_ns: int
    identity: object
    members: tuple[tuple[str, tuple], ...] = ()
    legacy: bool = False
    unsafe: str = ""


def _key(rel: str) -> str:
    return os.path.normpath(rel).replace(os.sep, "/")


def _record_name(kind: str, rel: str) -> str:
    return hashlib.sha256(f"{kind}\0{_key(rel)}".encode("utf-8")).hexdigest() + ".json"


def _now_ns() -> int:
    return time.time_ns()


def _atomic_write_json(path: str, data: dict) -> None:
    directory = os.path.dirname(path)
    name = os.path.basename(path)
    temp = f".{name}.{uuid.uuid4().hex}.tmp"
    with _directory(directory) as parent:
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, separators=(",", ":"))
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temp, dir_fd=parent)
            except OSError:
                pass


def _ensure_layout(root: str) -> tuple[str, str, str]:
    """创建或打开私有元数据区，返回 (gc, meta, trash) 三个目录。"""
    root = _absolute(root)
    if root in DANGEROUS:
        raise ValueError("dangerous cache root refused")
    with _directory(root) as parent:
        root_stat = os.fstat(parent)
        if not stat.S_ISDIR(root_stat.st_mode):
            raise ValueError("cache root is not a directory")
        try:
            os.mkdir(GC_DIR, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        gc_stat = os.stat(GC_DIR, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISDIR(gc_stat.st_mode) or gc_stat.st_uid != os.geteuid()
                or gc_stat.st_mode & 0o022):
            raise ValueError("unsafe playback cache metadata directory")
    gc_path = os.path.join(root, GC_DIR)
    meta_path = os.path.join(gc_path, META_DIR)
    trash_path = os.path.join(gc_path, TRASH_DIR)
    for path in (meta_path, trash_path):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        st = _stat(path)
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()
                or st.st_mode & 0o022):
            raise ValueError("unsafe playback cache metadata subdirectory")
    return gc_path, meta_path, trash_path


def _validate_root(root: str, forbidden_roots=()) -> tuple[str, tuple[int, int]]:
    path = _absolute(root)
    if path in DANGEROUS or path == "/":
        raise ValueError("dangerous cache root refused")
    try:
        with _directory(path) as fd:
            st = os.fstat(fd)
    except OSError as exc:
        raise ValueError(f"cache root unavailable: {path}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("cache root is not a directory")
    for forbidden in forbidden_roots or ():
        if not forbidden:
            continue
        try:
            other = _absolute(forbidden)
        except (OSError, ValueError):
            continue
        if path == other or _within(path, other) or _within(other, path):
            raise ValueError("cache root overlaps a library or download directory")
    return path, (st.st_dev, st.st_ino)


def _read_record(meta_dir: str, kind: str, rel: str):
    path = os.path.join(meta_dir, _record_name(kind, rel))
    try:
        record = _json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("v") not in (RECORD_VERSION, LEGACY_USE_VERSION):
        return None
    if record.get("kind") != kind or record.get("rel") != _key(rel):
        return None
    completed = record.get("completed_ns")
    last_used = record.get("last_used_ns")
    if (not isinstance(completed, int) or isinstance(completed, bool) or completed <= 0
            or not isinstance(last_used, int) or isinstance(last_used, bool) or last_used <= 0):
        return None
    return record


def _write_record(meta_dir: str, kind: str, rel: str, identity, completed_ns: int,
                  last_used_ns: int, *, legacy: bool = False) -> None:
    _atomic_write_json(
        os.path.join(meta_dir, _record_name(kind, rel)),
        {
            "v": LEGACY_USE_VERSION if legacy else RECORD_VERSION,
            "kind": kind,
            "rel": _key(rel),
            "identity": identity,
            "completed_ns": int(completed_ns),
            "last_used_ns": int(last_used_ns),
        },
    )


def _remove_record(meta_dir: str, kind: str, rel: str) -> None:
    try:
        with _directory(meta_dir) as parent:
            os.unlink(_record_name(kind, rel), dir_fd=parent)
    except OSError:
        pass


def _record_matches_rolling(record, st) -> bool:
    identity = record.get("identity")
    return (isinstance(identity, list) and len(identity) == 1
            and isinstance(identity[0], list) and len(identity[0]) == 7
            and tuple(identity[0]) == _identity(st))


def _record_matches_hls(record, members: tuple[tuple[str, tuple], ...]) -> bool:
    identity = record.get("identity")
    if not isinstance(identity, dict):
        return False
    if set(identity) != {name for name, _ in members}:
        return False
    for name, current in members:
        expected = identity.get(name)
        if (not isinstance(expected, list) or len(expected) != 7
                or tuple(expected) != current):
            return False
    return True


def _rolling_refs(root: str) -> tuple[set[str], bool]:
    """返回根目录 .ref 指向的词干集合；任一 .ref 不可读时返回不确定。"""
    stems: set[str] = set()
    uncertain = False
    try:
        with _directory(root) as parent:
            names = os.listdir(parent)
    except OSError:
        return set(), True
    for name in names:
        if not name.endswith(".ref"):
            continue
        try:
            stem = _read(os.path.join(root, name), limit=65536).decode("utf-8").strip()
            if not stem or "\0" in stem:
                raise ValueError("invalid .ref")
            base, ext = os.path.splitext(stem)
            if ext.lstrip(".").lower() in _KNOWN_EXTS:
                stem = base
            stems.add(os.path.normpath(os.path.join(root, stem)))
        except (OSError, ValueError):
            uncertain = True
    return stems, uncertain


def _rolling_candidate(root: str, name: str, st, meta_dir: str,
                       refs: set[str], refs_uncertain: bool) -> _Candidate:
    rel = _key(name)
    path = os.path.join(root, name)
    record = _read_record(meta_dir, ROLLING, rel)
    # 元数据存在但身份变化也按旧缓存处理，不继承旧文件的使用时间。
    if record and not _record_matches_rolling(record, st):
        record = None
    legacy = record is None or record["v"] == LEGACY_USE_VERSION
    referenced = refs_uncertain or os.path.splitext(path)[0] in refs
    identity = _identity(st)
    return _Candidate(
        kind=ROLLING, path=path, rel=rel, size=st.st_size,
        completed_ns=record["completed_ns"] if record else st.st_mtime_ns,
        last_used_ns=record["last_used_ns"] if record else st.st_mtime_ns,
        identity=[list(identity)], members=((name, identity),), legacy=legacy,
        unsafe="referenced or unverifiable .ref" if legacy and referenced else "",
    )


def _hls_inventory(directory: str, root_dev: int):
    members: list[tuple[str, tuple]] = []
    try:
        with _directory(directory) as parent:
            names = os.listdir(parent)
            for name in names:
                if name not in _HLS_STATIC and not _SEGMENT_RE.fullmatch(name):
                    return None
                st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (not _regular(st) or st.st_dev != root_dev
                        or stat.S_ISDIR(st.st_mode)):
                    return None
                members.append((name, _identity(st)))
    except (OSError, ValueError):
        return None
    if not {"state.json", "preset.m3u8", "init.mp4"} <= {name for name, _ in members}:
        return None
    return tuple(sorted(members))


def _hls_candidate(name: str, directory: str, meta_dir: str,
                   root_dev: int) -> _Candidate | None:
    members = _hls_inventory(directory, root_dev)
    if not members:
        return None
    state = tc._usable_cache(directory)
    if not state:
        return None
    guid = state.get("guid")
    if not isinstance(guid, str) or not guid:
        return None
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", guid)
    if name != safe:
        return None
    rel = _key(os.path.join("hls", name))
    record = _read_record(meta_dir, HLS, rel)
    if record and _record_matches_hls(record, members):
        return _Candidate(
            kind=HLS, path=directory, rel=rel, size=sum(m[1][4] for m in members),
            completed_ns=record["completed_ns"],
            last_used_ns=record["last_used_ns"],
            identity={n: list(i) for n, i in members}, members=members,
            legacy=record["v"] == LEGACY_USE_VERSION,
        )
    done_ts = state.get("done_ts")
    completed_ns = int(done_ts * 1_000_000_000) if isinstance(done_ts, (int, float)) and done_ts > 0 else 0
    if completed_ns <= 0:
        try:
            completed_ns = os.stat(os.path.join(directory, "preset.m3u8")).st_mtime_ns
        except OSError:
            return None
    return _Candidate(
        kind=HLS, path=directory, rel=rel, size=sum(m[1][4] for m in members),
        completed_ns=completed_ns, last_used_ns=completed_ns,
        identity={n: list(i) for n, i in members}, members=members,
        legacy=True,
    )


def _scan(root: str) -> list[_Candidate]:
    root = _absolute(root)
    meta_dir = os.path.join(root, GC_DIR, META_DIR)
    refs, refs_uncertain = _rolling_refs(root)
    candidates: list[_Candidate] = []
    root_dev = 0
    try:
        with _directory(root) as parent:
            root_dev = os.fstat(parent).st_dev
            names = os.listdir(parent)
    except OSError:
        return []
    for name in names:
        path = os.path.join(root, name)
        try:
            st = _stat(path)
        except (OSError, ValueError):
            continue
        if (name != GC_DIR and _ROLLING_AUDIO_RE.fullmatch(name)
                and _regular(st) and st.st_dev == root_dev):
            candidates.append(_rolling_candidate(root, name, st, meta_dir, refs, refs_uncertain))
    hls_root = os.path.join(root, "hls")
    try:
        with _directory(hls_root) as parent:
            hls_names = os.listdir(parent)
    except OSError:
        return candidates
    for name in hls_names:
        directory = os.path.join(hls_root, name)
        try:
            st = _stat(directory)
            if not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
                continue
            candidate = _hls_candidate(name, directory, meta_dir, root_dev)
        except (OSError, ValueError):
            continue
        if candidate:
            candidates.append(candidate)
    return candidates


def _prune_protection() -> None:
    now = time.monotonic()
    for key, expires in list(_PIN_EXPIRES.items()):
        if expires <= now:
            _PINS.pop(key, None)
            _PIN_EXPIRES.pop(key, None)
            _IDLE[key] = now + IDLE_PROTECT_S
    for key, until in list(_IDLE.items()):
        if until <= now:
            _IDLE.pop(key, None)


def is_protected(rel: str) -> bool:
    with _META_LOCK:
        _prune_protection()
        key = _key(rel)
        return _PINS.get(key, 0) > 0 or _IDLE.get(key, 0) > time.monotonic()


def pin(rel: str):
    """登记一个播放保护，返回幂等的释放函数。"""
    key = _key(rel)
    with _META_LOCK:
        _PINS[key] = _PINS.get(key, 0) + 1
        _PIN_EXPIRES[key] = time.monotonic() + PIN_MAX_S
        _IDLE.pop(key, None)
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        with _META_LOCK:
            count = _PINS.get(key, 0) - 1
            if count <= 0:
                _PINS.pop(key, None)
                _PIN_EXPIRES.pop(key, None)
                _IDLE[key] = time.monotonic() + IDLE_PROTECT_S
            else:
                _PINS[key] = count
        if _RELEASE_HOOK is not None:
            try:
                _RELEASE_HOOK()
            except Exception:  # noqa: BLE001
                logger.debug("playback cache release hook failed", exc_info=True)

    return release


def record_use(root: str, rel: str) -> None:
    """首次实际读到媒体字节时刷新最近使用时间，不延长完成时间。"""
    if re.fullmatch(r"hls/[a-zA-Z0-9_.-]+", rel) and _key(rel) == rel:
        kind = HLS
    elif "/" not in rel and "\\" not in rel and _ROLLING_AUDIO_RE.fullmatch(rel):
        kind = ROLLING
    else:
        return
    try:
        root = _absolute(root)
        if root in DANGEROUS:
            return
        path = os.path.join(root, rel)
        meta_dir = os.path.join(root, GC_DIR, META_DIR)
        with _META_LOCK:
            root_stat = _stat(root)
            if not stat.S_ISDIR(root_stat.st_mode):
                return
            record = _read_record(meta_dir, kind, rel)
            if record is not None:
                if kind == ROLLING:
                    st = _stat(path)
                    if not _regular(st) or not _record_matches_rolling(record, st):
                        return
                else:
                    members = _hls_inventory(path, root_stat.st_dev)
                    if not members or not _record_matches_hls(record, members):
                        return
                _write_record(
                    meta_dir, kind, rel, record["identity"], record["completed_ns"],
                    _now_ns(), legacy=record["v"] == LEGACY_USE_VERSION,
                )
                return

            # 只接纳没有记录的旧缓存，不覆盖损坏记录或替换旧身份。
            try:
                _stat(os.path.join(meta_dir, _record_name(kind, rel)))
            except FileNotFoundError:
                pass
            else:
                return
            if kind == ROLLING:
                st = _stat(path)
                if not _regular(st) or st.st_dev != root_stat.st_dev:
                    return
                refs, uncertain = _rolling_refs(root)
                candidate = _rolling_candidate(root, rel, st, meta_dir, refs, uncertain)
            else:
                candidate = _hls_candidate(os.path.basename(path), path, meta_dir, root_stat.st_dev)
            if candidate is None or candidate.unsafe or candidate.completed_ns <= 0:
                return
            _, meta_dir, _ = _ensure_layout(root)
            if kind == ROLLING:
                if _identity(_stat(path)) != tuple(candidate.identity[0]):
                    return
            elif _hls_inventory(path, root_stat.st_dev) != candidate.members:
                return
            # 播放只能更新 LRU；旧缓存仍必须经过官方曲库和引用检查才可回收。
            _write_record(meta_dir, kind, rel, candidate.identity, candidate.completed_ns,
                          _now_ns(), legacy=True)
    except Exception:  # noqa: BLE001
        logger.debug("playback cache use mark failed: %s", rel, exc_info=True)


def protect_response(response, root: str, rel: str):
    """在响应真正发送期间保护缓存，首个非空媒体块后刷新使用时间。"""
    release = pin(rel)
    original = response.body_iterator

    async def guarded():
        marked = False
        try:
            async for chunk in original:
                if chunk and not marked:
                    marked = True
                    record_use(root, rel)
                yield chunk
        finally:
            release()

    response.body_iterator = guarded()
    old_background = response.background

    async def finish():
        release()
        if old_background is not None:
            await old_background()

    response.background = BackgroundTask(finish)
    return response


def publish_rolling(root: str, path: str) -> None:
    """纯试听音频发布后登记完成时间。"""
    try:
        root = _absolute(root)
        path = _absolute(path)
        if os.path.dirname(path) != root:
            return
        with _META_LOCK:
            _, meta_dir, _ = _ensure_layout(root)
            st = _stat(path)
            if not _regular(st):
                return
            now = _now_ns()
            _write_record(meta_dir, ROLLING, os.path.basename(path), [list(_identity(st))], now, now)
    except Exception:  # noqa: BLE001
        logger.warning("playback cache rolling publish failed: %s", path, exc_info=True)


def publish_hls(root: str, directory: str) -> None:
    """完整 HLS 会话发布后登记完成时间。"""
    try:
        root = _absolute(root)
        directory = _absolute(directory)
        hls_root = os.path.join(root, "hls")
        if os.path.dirname(directory) != hls_root:
            return
        with _META_LOCK:
            _, meta_dir, _ = _ensure_layout(root)
            members = _hls_inventory(directory, os.stat(directory).st_dev)
            if not members:
                return
            state = tc._read_state(directory)
            done_ts = state.get("done_ts")
            completed_ns = int(done_ts * 1_000_000_000) if isinstance(done_ts, (int, float)) and done_ts > 0 else _now_ns()
            _write_record(
                meta_dir, HLS, os.path.join("hls", os.path.basename(directory)),
                {name: list(identity) for name, identity in members},
                completed_ns, completed_ns,
            )
    except Exception:  # noqa: BLE001
        logger.warning("playback cache hls publish failed: %s", directory, exc_info=True)


def _delete_rolling(root: str, meta_dir: str, candidate: _Candidate, root_id: tuple[int, int],
                    official_paths, library_lock, protected) -> tuple[str, int]:
    try:
        if protected and protected(candidate):
            return "in_use", 0
        if official_paths is not None and candidate.path in official_paths:
            return "unsafe", 0
        if library_lock is not None and not library_lock.acquire(blocking=False):
            return "in_use", 0
        try:
            with _directory(root) as parent:
                root_stat = os.fstat(parent)
                if (root_stat.st_dev, root_stat.st_ino) != root_id:
                    return "unsafe", 0
                # 曲库写入可能已经换掉文件或新增 .ref；必须在取得曲库锁之后检查。
                refs, uncertain = _rolling_refs(root)
                if uncertain or os.path.splitext(candidate.path)[0] in refs:
                    return "unsafe", 0
                with _META_LOCK:
                    if is_protected(candidate.rel):
                        return "in_use", 0
                    name = os.path.basename(candidate.path)
                    st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if not _regular(st) or tuple(candidate.identity[0]) != _identity(st):
                        return "unsafe", 0
                    os.unlink(name, dir_fd=parent)
                    _remove_record(meta_dir, ROLLING, candidate.rel)
                    return "removed", st.st_size
        finally:
            if library_lock is not None:
                library_lock.release()
    except FileNotFoundError:
        return "unsafe", 0
    except OSError:
        return "error", 0


def _delete_hls(root: str, meta_dir: str, trash_dir: str, candidate: _Candidate,
                root_id: tuple[int, int], protected) -> tuple[str, int]:
    try:
        with _directory(root) as parent:
            if (os.fstat(parent).st_dev, os.fstat(parent).st_ino) != root_id:
                return "unsafe", 0
        members = _hls_inventory(candidate.path, root_id[0])
        if not members or members != candidate.members:
            return "unsafe", 0
        if protected and protected(candidate):
            return "in_use", 0
        target = os.path.join(trash_dir, uuid.uuid4().hex)
        sidecar = target + TRASH_SUFFIX
        manifest = {
            "v": RECORD_VERSION,
            "kind": HLS,
            "members": [
                {"name": name, "identity": list(identity), "size": identity[4]}
                for name, identity in candidate.members
            ],
        }
        # 清单先于改名写入私有目录；改名失败时目录保持原样，不留半识别状态。
        _atomic_write_json(sidecar, manifest)
        try:
            with _META_LOCK:
                if is_protected(candidate.rel) or (protected and protected(candidate)):
                    os.unlink(sidecar)
                    return "in_use", 0
                root_stat = _stat(root)
                if ((root_stat.st_dev, root_stat.st_ino) != root_id
                        or _hls_inventory(candidate.path, root_id[0]) != members):
                    os.unlink(sidecar)
                    return "unsafe", 0
                os.rename(candidate.path, target)
                _remove_record(meta_dir, HLS, candidate.rel)
        except OSError:
            try:
                os.unlink(sidecar)
            except OSError:
                pass
            raise
        removed_bytes = 0
        removed_all = True
        with _directory(target) as parent:
            for name, identity in candidate.members:
                try:
                    st = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    removed_all = False
                    continue
                if not _regular(st) or _identity(st) != identity:
                    removed_all = False
                    continue
                try:
                    os.unlink(name, dir_fd=parent)
                except OSError:
                    removed_all = False
                    continue
                removed_bytes += st.st_size
        if not removed_all:
            return "error", removed_bytes
        try:
            os.unlink(sidecar)
            os.rmdir(target)
        except OSError:
            pass
        return "removed", removed_bytes
    except OSError:
        return "error", 0


def _retry_trash(trash_dir: str, result: CleanupResult) -> None:
    try:
        with _directory(trash_dir) as parent:
            names = os.listdir(parent)
    except OSError:
        return
    for name in names:
        directory = os.path.join(trash_dir, name)
        if name.endswith(TRASH_SUFFIX):
            continue
        try:
            if not stat.S_ISDIR(_stat(directory).st_mode):
                continue
            sidecar = directory + TRASH_SUFFIX
            if not os.path.isfile(sidecar):
                # 没有可验证清单的残留不属于本回收器，保持原样。
                continue
            manifest = _json(sidecar)
            if (not isinstance(manifest, dict) or manifest.get("v") != RECORD_VERSION
                    or not isinstance(manifest.get("members"), list)):
                continue
            removed_bytes = 0
            complete = True
            with _directory(directory) as parent:
                for member in manifest["members"]:
                    if (not isinstance(member, dict)
                            or not isinstance(member.get("name"), str)
                            or (member["name"] not in _HLS_STATIC
                                and not _SEGMENT_RE.fullmatch(member["name"]))):
                        complete = False
                        continue
                    try:
                        st = os.stat(member["name"], dir_fd=parent, follow_symlinks=False)
                    except OSError:
                        # 成员已经不存在说明此前已删除，可继续核对剩余成员。
                        continue
                    identity = tuple(member.get("identity") or ())
                    if len(identity) != 7 or _identity(st) != identity:
                        complete = False
                        continue
                    os.unlink(member["name"], dir_fd=parent)
                    removed_bytes += st.st_size
            if complete:
                try:
                    os.unlink(sidecar)
                    os.rmdir(directory)
                    result.removed_entries += 1
                    result.reclaimed_bytes += removed_bytes
                except OSError:
                    result.error_count += 1
        except (OSError, ValueError, TypeError):
            result.error_count += 1


def _official_paths(provider) -> set[str] | None:
    if provider is None:
        return None
    try:
        return {os.path.normpath(path) for path in provider() if path}
    except Exception:  # noqa: BLE001
        return None


async def sweep(root: str, policy, *, manual: bool = False, forbidden_roots=(),
                official_paths_provider=None, protected=None, library_lock=None,
                now_ns: int | None = None, should_continue=None) -> CleanupResult:
    """执行一次清理；自动与手动入口共用同一套识别和保护规则。"""
    result = CleanupResult()
    root, root_id = _validate_root(root, forbidden_roots)
    _, meta_dir, trash_dir = _ensure_layout(root)
    await asyncio.to_thread(_retry_trash, trash_dir, result)

    candidates = await asyncio.to_thread(_scan, root)
    legacy = [candidate for candidate in candidates if candidate.legacy]
    official_paths = None
    if legacy:
        official_paths = await asyncio.to_thread(_official_paths, official_paths_provider)
        if official_paths is None:
            for candidate in legacy:
                candidate.unsafe = "official library state unavailable"
        else:
            for candidate in legacy:
                if candidate.path in official_paths:
                    candidate.unsafe = "present in official library"
    safe = [candidate for candidate in candidates if not candidate.unsafe]
    result.skipped_unsafe += len(candidates) - len(safe)
    for candidate in candidates:
        if candidate.unsafe:
            result.note("skipped_unsafe", candidate.path, candidate.unsafe)

    if not manual and policy is None:
        return result
    now = now_ns or _now_ns()
    deleted: set[str] = set()
    order = sorted(safe, key=lambda c: (c.last_used_ns, c.completed_ns, c.rel))

    async def delete_candidate(candidate: _Candidate) -> None:
        if should_continue is not None and not should_continue():
            return
        if is_protected(candidate.rel) or (protected and protected(candidate)):
            result.skipped_in_use += 1
            result.note("skipped_in_use", candidate.path, "playback in use")
            return
        try:
            if candidate.kind == ROLLING:
                status, reclaimed = await asyncio.to_thread(
                    _delete_rolling, root, meta_dir, candidate, root_id,
                    official_paths, library_lock, protected,
                )
            else:
                status, reclaimed = await asyncio.to_thread(
                    _delete_hls, root, meta_dir, trash_dir, candidate, root_id, protected,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            result.error_count += 1
            return
        if status == "removed":
            deleted.add(candidate.rel)
            result.removed_entries += 1
            result.reclaimed_bytes += reclaimed
        elif status == "in_use":
            result.skipped_in_use += 1
            result.note("skipped_in_use", candidate.path, "playback in use")
        elif status == "unsafe":
            result.skipped_unsafe += 1
            result.note("skipped_unsafe", candidate.path, "identity or reference changed")
        else:
            result.error_count += 1
            # HLS 部分成员已经删除时，实际释放的字节仍要计入结果。
            result.reclaimed_bytes += reclaimed
            result.note("error", candidate.path, "delete failed")

    if manual:
        for candidate in order:
            if should_continue is not None and not should_continue():
                break
            if candidate.rel not in deleted:
                await delete_candidate(candidate)
        return result

    if policy.age_enabled:
        expired = [c for c in order
                  if now - c.completed_ns >= policy.max_age_seconds * 1_000_000_000]
        for candidate in expired:
            if should_continue is not None and not should_continue():
                return result
            if candidate.rel not in deleted:
                await delete_candidate(candidate)

    if policy.size_enabled:
        total = sum(c.size for c in safe if c.rel not in deleted)
        for candidate in order:
            if should_continue is not None and not should_continue():
                break
            if total <= policy.max_bytes:
                break
            if candidate.rel in deleted:
                continue
            await delete_candidate(candidate)
            if candidate.rel in deleted:
                total -= candidate.size
    return result
