"""第三方音乐源的安装 / 卸载 / 列表 / 详情（命令行 sourcectl.sh 与管理页共用）。

规范见 docs/MUSIC_SOURCE_SPEC.md §9。要点：
- 代码与依赖在 <数据目录>/music-sources/<id>/（依赖装在同目录 .lib/）；登录凭据等
  状态在 <数据目录>/source-state/<id>/，卸载默认保留，--purge 才删。
- 安装：解包校验（防路径穿越 / 符号链接、体积与文件数上限）→ 清单校验 → 依赖装进
  .lib（--target 而非 venv：数据目录会随迁移 / 备份换路径）→ 写指纹（Python 版本 +
  requirements 哈希，不匹配自动重装）→ 原子落位 → 冒烟检查（临时起进程对
  /source/v1/manifest 与 /healthz）。任何一步失败都回到安装前。
- 卸载：内置 / 保留 id 拒绝；卸载当前音源时先把权威键 FNMUSIC_SOURCE 置空（旧开关
  本来就是全 false，即无主音源）并停插件进程；默认保留状态目录。
- 安装不自动启用（保持单选）：装完在管理页「音乐源」里选择即可。

库函数不退出进程（出错抛 SourcePluginError，消息面向用户）；main() 是 CLI。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

try:
    from .env_merge import env_file_lock, parse_env_file, replace_env_value, write_env_atomic
    from .music_source.manifest import MANIFEST_FILE, Manifest, validate_manifest
    from .music_source.registry import SourceRegistry, data_dir, plugin_dir, plugin_state_dir
    from .music_source.spec import (
        BUILTIN_SOURCE_IDS, PLUGIN_STATE_NAME, RESERVED_SOURCE_IDS, SOURCE_ENV_KEY, SOURCE_ID_RE,
    )
except ImportError:  # 脚本式启动（如 python3 /srv/proxy/source_plugins.py）：把自身目录放进 sys.path
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from env_merge import env_file_lock, parse_env_file, replace_env_value, write_env_atomic  # type: ignore
    from music_source.manifest import MANIFEST_FILE, Manifest, validate_manifest  # type: ignore
    from music_source.registry import SourceRegistry, data_dir, plugin_dir, plugin_state_dir  # type: ignore
    from music_source.spec import (  # type: ignore
        BUILTIN_SOURCE_IDS, PLUGIN_STATE_NAME, RESERVED_SOURCE_IDS, SOURCE_ENV_KEY, SOURCE_ID_RE,
    )

FINGERPRINT_FILE = ".fnmusic-fingerprint"
INSTALLED_FILE = ".installed"
MAX_PACKAGE_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_FILES = 5000
PIP_TIMEOUT_S = 600
SMOKE_TIMEOUT_S = 20.0
OFFICIAL_INDEX = "https://pypi.org/simple"
FALLBACK_INDEXES = (
    "https://mirrors.tencent.com/pypi/simple/",
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    OFFICIAL_INDEX,
)
# 依赖安装失败时从 pip 输出里只回显这些行（不含索引凭据或完整环境）
_PIP_KEEP_RE = re.compile(r"(No matching distribution|Could not find|ERROR:|error:|requires|not found|Permission)", re.I)

NO_PIP_NEEDED = {"none", "skip", "false", "0", "no"}


class SourcePluginError(RuntimeError):
    """安装 / 卸载失败；message 直接展示给用户，hint 是可操作的下一步。"""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint

    def __str__(self) -> str:
        return f"{self.args[0]}{'（' + self.hint + '）' if self.hint else ''}"


# ---------------------------------------------------------------- 配置与环境 ----

def _read_env_file(path: str | None) -> dict[str, str]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        pairs, _ = parse_env_file(path)
    except (OSError, UnicodeDecodeError):
        return {}
    return dict(pairs)


def _app_root() -> Path:
    """仓库 / 安装目录根（容器内为 /srv/container、/srv/proxy 的上一级 /srv）。"""
    return Path(__file__).resolve().parent.parent


def _launcher_path(env: dict[str, str]) -> Path:
    """插件槽位启动器：镜像内 /srv/container/run_source_plugin.py；仓库内 container/…。"""
    configured = (env.get("FNMUSIC_SOURCE_LAUNCHER") or os.environ.get("FNMUSIC_SOURCE_LAUNCHER") or "").strip()
    if configured:
        return Path(configured)
    return _app_root() / "container" / "run_source_plugin.py"


def _python_for_pip(env: dict[str, str]) -> str:
    """装插件依赖 / 跑启动器的 Python：与槽位进程同一个解释器。"""
    configured = (env.get("FNMUSIC_SOURCE_PYTHON") or os.environ.get("FNMUSIC_SOURCE_PYTHON") or "").strip()
    if configured:
        return configured
    return sys.executable


def _pip_indexes(env: dict[str, str]) -> list[str]:
    """主索引（.env 的 FNMUSIC_PIP_INDEX）→ 备用镜像 → 官方 PyPI。"""
    primary = (env.get("FNMUSIC_PIP_INDEX") or os.environ.get("FNMUSIC_PIP_INDEX") or "").strip()
    ordered: list[str] = []
    if primary:
        ordered.append(primary)
    for index in FALLBACK_INDEXES:
        if index not in ordered:
            ordered.append(index)
    return ordered


def _requirements_hash(reqs_path: Path) -> str:
    if not reqs_path.is_file():
        return ""
    return hashlib.sha256(reqs_path.read_bytes()).hexdigest()


def _fingerprint(python: str, req_hash: str) -> str:
    return f"python={python}\nrequirements={req_hash}\n"


def _needs_deps(python: str, lib_dir: Path, reqs_path: Path) -> bool:
    """指纹不匹配或 .lib 缺失 → 需要（重）装依赖。无 requirements 就都不需要。"""
    req_hash = _requirements_hash(reqs_path)
    if not req_hash:
        return False
    marker = lib_dir.parent / FINGERPRINT_FILE
    try:
        recorded = marker.read_text(encoding="utf-8")
    except OSError:
        return True
    return recorded != _fingerprint(python, req_hash) or not lib_dir.is_dir()


def _contract_problem(manifest: Manifest, data: dict[str, Any]) -> str:
    if not isinstance(data, dict):
        return "清单不是 JSON 对象"
    for key, expected in (("id", manifest.id), ("version", manifest.version)):
        if str(data.get(key) or "") != expected:
            return f"清单 {key} 与安装包不一致（{data.get(key)!r} != {expected!r}）"
    return ""


# ---------------------------------------------------------------- 解包与校验 ----

def _safe_member(name: str, root: Path) -> Path:
    """拒绝绝对路径、.. 与解析后跑出暂存目录的成员。"""
    if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise SourcePluginError(f"安装包包含不安全的路径：{name!r}")
    target = (root / name).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise SourcePluginError(f"安装包路径越界：{name!r}")
    return target


def _extract_zip(archive: Path, dest: Path) -> None:
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES:
                raise SourcePluginError(f"安装包文件数过多（>{MAX_FILES}）")
            total = 0
            for info in infos:
                target = _safe_member(info.filename, dest)
                mode = (info.external_attr >> 16) & 0xFFFF
                if (mode & 0o170000) == 0o120000:
                    raise SourcePluginError(f"安装包不允许符号链接：{info.filename!r}")
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total += info.file_size
                if total > MAX_UNPACKED_BYTES:
                    raise SourcePluginError(f"解包后体积过大（>{MAX_UNPACKED_BYTES // 1024 // 1024} MB）")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 1024 * 256)
    except zipfile.BadZipFile as exc:
        raise SourcePluginError(f"不是有效的 zip 安装包：{exc}") from exc


def _copy_tree(source: Path, dest: Path) -> None:
    """目录安装：复制到暂存目录（不跟随符号链接；跳过节外链接）。"""
    total = 0
    count = 0
    dest.mkdir(parents=True, exist_ok=True)
    for current, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [name for name in dirs if name not in ("__pycache__", ".git", ".lib", ".state", ".pytest_cache", ".venv")]
        for name in files:
            if name in ("REQUIREMENTS.md", ".env"):
                continue
            src = Path(current) / name
            if src.is_symlink():
                raise SourcePluginError(f"安装目录不允许符号链接：{src}")
            count += 1
            if count > MAX_FILES:
                raise SourcePluginError(f"安装目录文件数过多（>{MAX_FILES}）")
            target = dest / src.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            total += target.stat().st_size
            if total > MAX_UNPACKED_BYTES:
                raise SourcePluginError(f"安装目录体积过大（>{MAX_UNPACKED_BYTES // 1024 // 1024} MB）")


def _download(url: str, dest: Path) -> Path:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise SourcePluginError(f"只支持 http/https 地址下载安装包：{url}")
    name = Path(parsed.path).name or "source.zip"
    target = dest / (name if name.endswith(".zip") else name + ".zip")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "fnmusic-ext-sourcectl"})
        with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as out:
            length = 0
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                length += len(chunk)
                if length > MAX_PACKAGE_BYTES:
                    raise SourcePluginError(f"安装包过大（>{MAX_PACKAGE_BYTES // 1024 // 1024} MB）")
                out.write(chunk)
    except SourcePluginError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SourcePluginError(f"下载安装包失败：{url}（{type(exc).__name__}）",
                                "检查网络或改用本地目录 / zip 安装") from exc
    return target


def _stage_package(source: str, work: Path) -> Path:
    """把 --source 变成承载插件内容的暂存目录。"""
    local = Path(source).expanduser()
    if source == "-":
        # Docker 进程不能打开宿主文件。只接收有大小上限的 ZIP，仍走本地包的完整校验。
        local = work / "stdin.zip"
        with local.open("wb") as output:
            while chunk := sys.stdin.buffer.read(256 * 1024):
                if output.tell() + len(chunk) > MAX_PACKAGE_BYTES:
                    raise SourcePluginError("安装包过大")
                output.write(chunk)
    if local.is_dir():
        content = work / "content"
        _copy_tree(local, content)
        return _locate_package_root(content)
    if local.is_file():
        if local.stat().st_size > MAX_PACKAGE_BYTES:
            raise SourcePluginError(f"安装包过大（>{MAX_PACKAGE_BYTES // 1024 // 1024} MB）")
        content = work / "content"
        content.mkdir()
        _extract_zip(local, content)
        return _locate_package_root(content)
    archive = _download(source, work)
    content = work / "content"
    content.mkdir()
    _extract_zip(archive, content)
    return _locate_package_root(content)


def _locate_package_root(extracted: Path) -> Path:
    """清单在解包根，或在唯一的顶层目录里（git archive / 仓库 zip 常见）。"""
    if (extracted / MANIFEST_FILE).is_file():
        return extracted
    candidates = [child for child in extracted.iterdir() if child.is_dir() and not child.is_symlink()]
    nested = [child for child in candidates if (child / MANIFEST_FILE).is_file()]
    if len(nested) == 1 and len(candidates) == 1:
        return nested[0]
    raise SourcePluginError(f"安装包里找不到 {MANIFEST_FILE}（需在根目录或唯一的顶层目录）")


# ---------------------------------------------------------------- 依赖与冒烟 ----

def _install_deps(package: Path, lib_dir: Path, env: dict[str, str], run: Callable[..., Any]) -> None:
    reqs = package / "requirements.txt"
    if not reqs.is_file():
        lib_dir.mkdir(parents=True, exist_ok=True)
        return
    entries = [ln.strip() for ln in reqs.read_text(encoding="utf-8", errors="replace").splitlines()]
    entries = [ln for ln in entries if ln and not ln.startswith("#") and not ln.startswith(("--", "-c "))]
    if not entries or (len(entries) == 1 and entries[0].lower() in NO_PIP_NEEDED):
        lib_dir.mkdir(parents=True, exist_ok=True)
        return
    python = _python_for_pip(env)
    lib_dir.parent.mkdir(parents=True, exist_ok=True)
    if lib_dir.exists():
        shutil.rmtree(lib_dir)
    lib_dir.mkdir(parents=True)
    errors: list[str] = []
    for index in _pip_indexes(env):
        proc = run([python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                    "--target", str(lib_dir), "-r", str(reqs), "-i", index],
                   capture_output=True, text=True, timeout=PIP_TIMEOUT_S)
        if proc.returncode == 0:
            return
        lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if _PIP_KEEP_RE.search(ln)]
        errors.append(f"{index}: {lines[-1] if lines else 'pip 退出码 ' + str(proc.returncode)}")
        if lib_dir.exists():
            shutil.rmtree(lib_dir)
            lib_dir.mkdir(parents=True)
    raise SourcePluginError("插件依赖安装失败（已尝试全部 pip 源）", "；".join(errors[-2:])[:240])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(url: str, timeout: float) -> tuple[int, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return exc.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def smoke_check(package: Path, source_id: str, env: dict[str, str], *, state_dir: Path | None = None,
                log_path: Path | None = None, timeout: float = SMOKE_TIMEOUT_S,
                run: Callable[..., Any] = subprocess.run) -> None:
    """用槽位启动器临时起进程：清单 id/version 一致且 /healthz 为 ok:true 才算通过。"""
    manifest = validate_manifest(json.loads((package / MANIFEST_FILE).read_text(encoding="utf-8")))
    launcher = _launcher_path(env)
    if not launcher.is_file():
        raise SourcePluginError(f"找不到插件槽位启动器 {launcher}",
                                "确认 fnmusic-ext 3.5.0 及以上已完整部署")
    port = _free_port()
    state = state_dir if state_dir is not None else Path(plugin_state_dir(source_id, data_dir()))
    command = [_python_for_pip(env), str(launcher), "--plugin-dir", str(package),
               "--state-dir", str(state), "--source-id", source_id,
               "--host", "127.0.0.1", "--port", str(port)]
    log = open(log_path, "ab") if log_path else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(command, stdout=log, stderr=log, stdin=subprocess.DEVNULL)
    finally:
        if log is not subprocess.DEVNULL:
            log.close()  # type: ignore[union-attr]
    try:
        deadline = time.monotonic() + timeout
        manifest_ok = False
        problem = "尚未响应"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise SourcePluginError(f"插件启动失败（退出码 {proc.returncode}）",
                                        "查看启动器日志：入口导入失败或依赖不完整")
            status, data = _http_json(f"http://127.0.0.1:{port}/source/v1/manifest", 1.0)
            if status == 200 and isinstance(data, dict):
                problem = _contract_problem(manifest, data)
                if problem:
                    raise SourcePluginError(f"插件自报清单不一致：{problem}")
                manifest_ok = True
                status, health = _http_json(f"http://127.0.0.1:{port}/healthz", 1.5)
                if status == 200 and isinstance(health, dict) and health.get("ok") is True:
                    return
                problem = f"健康检查未就绪（{health.get('detail') if isinstance(health, dict) else status}）"
            time.sleep(0.2)
        if manifest_ok:
            raise SourcePluginError(f"插件冒烟检查失败：{problem}",
                                    "确认插件在被启动后能尽快让 /source/v1/health 返回 ok:true")
        raise SourcePluginError(f"插件冒烟检查失败：{problem}", "进程 20 秒内没有响应 /source/v1/manifest")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


# ---------------------------------------------------------------- 配置写回 ----

def _env_path(env_file: str | None) -> Path | None:
    configured = env_file or os.environ.get("FNMUSIC_ENV_FILE") or os.environ.get("FNMUSIC_ENV_PATH")
    return Path(configured) if configured else None


def _set_env_value(path: Path, key: str, value: str) -> None:
    with env_file_lock(path):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        new_text, _replaced = replace_env_value(text, key, value)
        if not any(found == key for found, _ in parse_env_file(path)[0]):
            prefix = new_text if new_text.endswith("\n") or not new_text else new_text + "\n"
            new_text = prefix + f"{key}={value}\n"
        write_env_atomic(path, new_text)


def _command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def _control_process(env: dict[str, str], action: str, program: str = "source-plugin") -> tuple[bool, str]:
    """对插件槽位程序执行 supervisorctl stop/start/restart（Docker / 原生形态各自找路）。

    环境变量 FNMUSIC_SUPERVISORCTL 可覆盖为完整的控制命令（管理页、测试注入用）。
    """
    if os.environ.get("FNMUSIC_SOURCECTL_ISOLATED") == "1":
        return False, "--base 隔离操作不控制宿主服务"
    override = (env.get("FNMUSIC_SUPERVISORCTL") or os.environ.get("FNMUSIC_SUPERVISORCTL") or "").strip()
    candidates: list[list[str]] = []
    if override:
        candidates.append(override.split())
    mode = (env.get("FNMUSIC_DEPLOY_MODE") or os.environ.get("FNMUSIC_DEPLOY_MODE") or "docker").strip()
    if mode == "native":
        home = (env.get("FNMUSIC_HOME") or os.environ.get("FNMUSIC_HOME") or "").strip()
        if home:
            candidates.append([str(Path(home) / ".venv-sources" / "bin" / "supervisorctl"),
                               "-c", str(Path(home) / "sources-native" / "supervisord.conf")])
        for ctl in (shutil.which("supervisorctl"), "/usr/bin/supervisorctl"):
            if ctl:
                candidates.append([ctl, "-c", "/etc/supervisor/supervisord.conf"])
    else:
        candidates.append(["supervisorctl", "-c", "/etc/supervisor/supervisord.conf"])
    for command in candidates:
        if not Path(command[0]).exists() and shutil.which(command[0]) is None:
            continue
        try:
            proc = subprocess.run(command + [action, program], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stdout + proc.stderr).strip()[:200]
    return False, "找不到 supervisorctl"


# ---------------------------------------------------------------- 主流程 ----

def _validate_package(package: Path) -> Manifest:
    if not (package / MANIFEST_FILE).is_file():
        raise SourcePluginError(f"安装包缺少 {MANIFEST_FILE}")
    try:
        raw = json.loads((package / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise SourcePluginError(f"{MANIFEST_FILE} 无法解析：{type(exc).__name__}") from exc
    try:
        manifest = validate_manifest(raw)
    except Exception as exc:  # noqa: BLE001 - ManifestError 或其它校验错误
        raise SourcePluginError(f"清单不合规：{exc}") from exc
    if manifest.id in BUILTIN_SOURCE_IDS:
        raise SourcePluginError(f"id {manifest.id!r} 与内置音源冲突，内置音源不可被覆盖")
    if manifest.id in RESERVED_SOURCE_IDS:
        raise SourcePluginError(f"id {manifest.id!r} 是保留名，换一个 id")
    if manifest.runtime_kind != "python":
        raise SourcePluginError(f"runtime.kind 必须是 python（收到 {manifest.runtime_kind!r}）")
    if not manifest.selectable:
        raise SourcePluginError("清单声明了能力但缺少可被选为主音源的最低要求（search + stream）")
    return manifest


def install(source: str, *, env_file: str | None = None, data_root: str | None = None,
            run: Callable[..., Any] = subprocess.run, log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """安装 / 重装 / 升级一个第三方音乐源。返回 {id, name, version, path, upgraded, settings}。"""
    say = log or (lambda message: None)
    env = _read_env_file(env_file or os.environ.get("FNMUSIC_ENV_FILE"))
    root = data_root or data_dir()
    with tempfile.TemporaryDirectory(prefix="fnmusic-source-install-") as temp:
        work = Path(temp)
        package = _stage_package(source, work)
        manifest = _validate_package(package)
        source_id = manifest.id
        target = Path(plugin_dir(source_id, root))
        upgraded = target.exists()
        staging = target.parent / f".{source_id}.staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        try:
            staging.mkdir(parents=True)
            for item in package.iterdir():
                if item.name in (".lib", FINGERPRINT_FILE, INSTALLED_FILE, "__pycache__", ".git"):
                    continue
                dest = staging / item.name
                if item.is_dir():
                    shutil.copytree(item, dest, symlinks=False,
                                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                else:
                    shutil.copy2(item, dest)
            say(f"校验通过：{manifest.id} {manifest.version}（{manifest.name}）")
            reqs_hash = _requirements_hash(staging / "requirements.txt")
            python = _python_for_pip(env)
            if _needs_deps(python, staging / ".lib", staging / "requirements.txt"):
                say("安装依赖到 .lib/ ...")
                _install_deps(staging, staging / ".lib", env, run)
            (staging / FINGERPRINT_FILE).write_text(_fingerprint(python, reqs_hash), encoding="utf-8")
            installed_at = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())
            (staging / INSTALLED_FILE).write_text(
                json.dumps({"installed_at": installed_at, "version": manifest.version}, ensure_ascii=False),
                encoding="utf-8")
            target.parent.mkdir(parents=True, exist_ok=True)
            backup = target.parent / f".{source_id}.previous-{os.getpid()}"
            if target.exists():
                os.replace(target, backup)
            try:
                os.replace(staging, target)
            except OSError:
                if backup.exists() and not target.exists():
                    os.replace(backup, target)
                raise
            say("冒烟检查（临时启动插件进程）...")
            try:
                smoke_check(target, source_id, env, state_dir=plugin_state_dir(source_id, root),
                            log_path=work / "smoke.log", run=run)
            except Exception:
                # 回滚：删掉新落位的目录，恢复上一版
                shutil.rmtree(target, ignore_errors=True)
                if backup.exists():
                    os.replace(backup, target)
                raise
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    # 装的正是当前音源：运行中的插件进程还是旧代码。新版本刚通过冒烟检查，重启
    # 插件槽位让它换上新版；重启不了（开发机上没有 supervisorctl 等）就提示怎么生效
    restarted: bool | None = None
    if str(env.get(SOURCE_ENV_KEY) or "").strip() == source_id:
        ok, detail = _control_process(env, "restart")
        restarted = ok
        if ok:
            say(f"{source_id} 是当前音源：已重启插件进程，新版本已生效")
        else:
            say(f"{source_id} 是当前音源，但插件进程没有重启成功（{detail or '原因未知'}）："
                f"请在管理页「音乐源」里保存一次，或重启音源容器，新版本才会生效")
    return {"id": manifest.id, "name": manifest.name, "version": manifest.version,
            "path": str(target), "upgraded": upgraded, "settings": list(manifest.settings),
            "restarted": restarted}


def uninstall(source_id: str, *, purge: bool = False, env_file: str | None = None,
              data_root: str | None = None, run: Callable[..., Any] = subprocess.run,
              log: Callable[[str], None] | None = None) -> dict[str, Any]:
    """卸载第三方音乐源。当前音源自动停用；--purge 才删状态目录。"""
    say = log or (lambda message: None)
    source_id = (source_id or "").strip()
    if not SOURCE_ID_RE.fullmatch(source_id):
        raise SourcePluginError(f"不合法的音乐源 id：{source_id!r}")
    if source_id in BUILTIN_SOURCE_IDS:
        raise SourcePluginError(f"内置音源 {source_id!r} 不可卸载（只能停用）")
    root = data_root or data_dir()
    target = Path(plugin_dir(source_id, root))
    state = Path(plugin_state_dir(source_id, root))
    env_path = _env_path(env_file)
    env = _read_env_file(str(env_path) if env_path else env_file)
    if not target.exists() and not state.exists():
        raise SourcePluginError(f"找不到已安装的音乐源 {source_id!r}（{target} 不存在）")
    was_current = False
    current = ""
    if env_path is not None and env_path.is_file():
        with env_file_lock(env_path):
            pairs, _ = parse_env_file(env_path)
            current = dict(pairs).get(SOURCE_ENV_KEY, "").strip()
            if current == source_id:
                was_current = True
                text = env_path.read_text(encoding="utf-8")
                new_text, _ = replace_env_value(text, SOURCE_ENV_KEY, "")
                write_env_atomic(env_path, new_text)
    if was_current:
        say(f"{source_id} 是当前音源：已置空 {SOURCE_ENV_KEY}，插件进程停用")
    # 所有插件共用一个进程。另一个插件正在使用时，不得因卸载非当前插件而停服。
    if was_current or (target.exists() and current in BUILTIN_SOURCE_IDS):
        _control_process(env, "stop")
    shutil.rmtree(target, ignore_errors=True)
    if purge and state.exists():
        shutil.rmtree(state, ignore_errors=True)
    say(f"已卸载 {source_id}（状态目录{'已删除' if purge else '保留'}：{state}）")
    return {"id": source_id, "was_current": was_current, "state_kept": not purge, "state": str(state)}


def list_sources(*, env_file: str | None = None, data_root: str | None = None) -> list[dict[str, Any]]:
    """内置 + 已安装第三方音源（注册表扫描结果），附 enabled 标记。"""
    registry = SourceRegistry(data_root=data_root) if data_root else SourceRegistry()
    env = _read_env_file(env_file or os.environ.get("FNMUSIC_ENV_FILE"))
    current = str(env.get(SOURCE_ENV_KEY) or "").strip()
    if not current:
        for leg_key, sid in (("FNMUSIC_MUSICDL_ENABLED", "musicdl"), ("FNMUSIC_NETEASE_ENABLED", "netease"),
                             ("FNMUSIC_LX_ENABLED", "lxmusic")):
            if str(env.get(leg_key, "")).strip().lower() in ("true", "1", "yes"):
                current = sid
                break
    rows = []
    for source_id, entry in registry.entries().items():
        described = entry.describe()
        described["enabled"] = source_id == current
        rows.append(described)
    return rows


def info(source_id: str, *, data_root: str | None = None, env_file: str | None = None) -> dict[str, Any]:
    registry = SourceRegistry(data_root=data_root) if data_root else SourceRegistry()
    entry = registry.get(source_id)
    if entry is None:
        raise SourcePluginError(f"未知音乐源 {source_id!r}")
    described = entry.describe()
    described["enabled"] = any(row["id"] == source_id and row["enabled"]
                               for row in list_sources(env_file=env_file, data_root=data_root))
    return described


# ---------------------------------------------------------------- CLI ----

def _default_env_path(args: argparse.Namespace) -> str | None:
    if args.env_file:
        return args.env_file
    env = os.environ.get("FNMUSIC_ENV_FILE") or os.environ.get("FNMUSIC_ENV_PATH")
    if env:
        return env
    candidate = _app_root() / ".env"
    return str(candidate) if candidate.exists() else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sourcectl", description="fnmusic-ext 第三方音乐源管理命令")
    parser.add_argument("--env-file", help=".env 路径（默认 $FNMUSIC_ENV_FILE 或部署根目录 .env）")
    parser.add_argument("--data-root", help="数据目录（默认 $SOURCES_DATA_DIR 或安装目录 sources-data）")
    sub = parser.add_subparsers(dest="command", required=True)
    p_install = sub.add_parser("install", help="安装/升级音乐源：<zip | 目录 | URL>")
    p_install.add_argument("source")
    p_uninstall = sub.add_parser("uninstall", help="卸载音乐源：<id> [--purge]")
    p_uninstall.add_argument("source_id")
    p_uninstall.add_argument("--purge", action="store_true", help="同时删除状态目录（登录凭据等）")
    sub.add_parser("list", help="列出内置与已安装音乐源")
    p_info = sub.add_parser("info", help="查看某个音乐源详情")
    p_info.add_argument("source_id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    env_file = _default_env_path(args)
    say = lambda message: print(f"[sourcectl] {message}", flush=True)  # noqa: E731
    try:
        if args.command == "install":
            result = install(args.source, env_file=env_file, data_root=args.data_root, log=say)
            say(f"已安装 {result['id']} {result['version']}（{result['path']}）")
            if result["restarted"] is None:
                # 不是当前音源：装好了也不会用上
                say("安装不会自动启用：请在管理页「音乐源」里选择它并保存。")
            return 0
        if args.command == "uninstall":
            result = uninstall(args.source_id, purge=args.purge, env_file=env_file,
                               data_root=args.data_root, log=say)
            return 0
        if args.command == "list":
            rows = list_sources(env_file=env_file, data_root=args.data_root)
            for row in rows:
                flags = "内置" if row["builtin"] else "第三方"
                state = "启用" if row["enabled"] else "未启用"
                error = f"  错误：{row['error']}" if row["error"] else ""
                say(f"{row['id']:<12} {row['version']:<10} {flags} {state}  {row['name']}{error}")
            return 0
        if args.command == "info":
            row = info(args.source_id, env_file=env_file, data_root=args.data_root)
            print(json.dumps(row, ensure_ascii=False, indent=2))
            return 0
    except SourcePluginError as exc:
        print(f"[sourcectl] 失败：{exc}", file=sys.stderr, flush=True)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
