#!/usr/bin/env python3
"""第三方音乐源插件槽位启动器（规范 v1，docs/MUSIC_SOURCE_SPEC.md §5）。

同一时刻只运行一个第三方音乐源进程，端口固定：容器内 8006 → 宿主 127.0.0.1:8776。

插件模式（给了 --plugin-dir，或音源 id 是已安装的第三方音源）：
  1. 重新校验 manifest.json（runtime.kind 必须是 python）；
  2. 把 <安装目录>/.lib（存在才加）与 <安装目录> 前置到 PYTHONPATH；
  3. 注入环境变量：HOST / PORT / FNMUSIC_SOURCE_ID / FNMUSIC_SOURCE_DATA_DIR /
     FNMUSIC_SOURCE_DIR / FNMUSIC_LOG_DIR（透传），以及 .env 里的全部 PLUGIN_* 设置项；
  4. 导入 runtime.entry 指向的 ASGI app，外层包一层后交给 uvicorn。外层代答两个只读端点：
       GET /source/v1/manifest   清单原文 JSON（宿主据此校验槽位上跑的是谁）
       GET /healthz              转发插件的 /source/v1/health；ok:true 才 200，否则 503（有界超时）
     其余请求原样交给插件。

空闲模式（没给 --plugin-dir，且音源 id 为空或为内置音源）：不加载任何插件，
/healthz 返回 503 + {"ok": false, "idle": true}，其余 404。进程保持运行——supervisor
状态稳定，健康检查能区分「空闲」与「挂了」。

任何启动失败（端口被占、清单不合规、入口导入失败）都以非零码退出并打印原因，
由 supervisor 按 startretries 重试。

用法：
    run_source_plugin.py --env-file /repo/.env --data-dir /data --host 0.0.0.0 --port 8006
    run_source_plugin.py --plugin-dir <暂存目录> --state-dir <临时目录> --source-id <id>
                         --host 127.0.0.1 --port <空闲端口>        # 安装时的冒烟检查
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

HEALTH_TIMEOUT_S = 5.0          # /healthz 转发插件 /source/v1/health 的上限
HEALTHZ_PATH = "/healthz"
_HERE = Path(__file__).resolve().parent
_PROXY_DIR = _HERE.parent / "proxy"   # 仓库：<repo>/container/../proxy；镜像：/srv/container/../proxy


class LauncherError(Exception):
    """启动失败；message 面向用户，直接打印后以非零码退出。"""


def _bootstrap_path() -> None:
    """脚本方式运行时（含隔离模式的解释器）把 proxy/ 放进 sys.path。

    规范核心包与 .env 解析模块既在 proxy.music_source / proxy.env_merge 下，也能在
    proxy/ 位于 sys.path 时以顶层模块名导入；启动器一律用后者。
    """
    if str(_PROXY_DIR) not in sys.path:
        sys.path.insert(0, str(_PROXY_DIR))


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[attr-defined]
        except (AttributeError, OSError, ValueError):
            pass


_bootstrap_path()
_utf8_streams()

try:
    from env_merge import parse_env_file
    from music_source.errors import ManifestError
    from music_source.manifest import MANIFEST_FILE, Manifest, load_manifest
    from music_source.registry import data_dir, plugin_dir, plugin_state_dir
    from music_source.spec import (
        HEALTH_PATH, MANIFEST_PATH, PLUGIN_CONTAINER_PORT, PLUGIN_DATA_ENV, SOURCE_ENV_KEY,
        canonical_source_id, is_builtin,
    )
except ImportError as exc:  # 镜像白名单漏放行或解释器不对：给出可操作的提示而不是一段 traceback
    print(f"[source-plugin] 启动器缺少依赖（{exc}）：请在音源服务的虚拟环境或应用镜像内运行，"
          f"并确认 proxy/music_source 与 proxy/env_merge.py 已随镜像分发", file=sys.stderr, flush=True)
    raise SystemExit(1) from exc

# 宿主模块已全部导入，撤掉这条搜索路径：插件进程内的 import 只看到 .lib、插件目录、
# 标准库与 site-packages，不会被宿主 proxy/ 下的同名模块（如 version）截胡。
try:
    sys.path.remove(str(_PROXY_DIR))
except ValueError:
    pass


def log(message: str) -> None:
    print(f"[source-plugin] {message}", flush=True)


def fail(message: str) -> int:
    print(f"[source-plugin] {message}", file=sys.stderr, flush=True)
    return 1


# ---------------------------------------------------------------- 参数与环境 ----

def _read_env(path: str | None) -> dict[str, str]:
    """读 .env；文件缺失或损坏时按空配置处理（不让一个坏文件拖垮整个槽位）。"""
    if not path:
        return {}
    try:
        pairs, _ = parse_env_file(path)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"[source-plugin] 警告：{path} 无法读取（{type(exc).__name__}），按空配置处理",
              file=sys.stderr, flush=True)
        return {}
    return dict(pairs)


def _requested_id(args: argparse.Namespace, env: dict[str, str]) -> str:
    """音源 id：--source-id 优先，其次 .env 的 FNMUSIC_SOURCE；都做归一化（含历史别名）。"""
    if args.source_id is not None:
        source_id = canonical_source_id(args.source_id)
        if not source_id:
            raise LauncherError(f"--source-id 不合法：{args.source_id!r}")
        return source_id
    return canonical_source_id(env.get(SOURCE_ENV_KEY, ""))


def _advertise_host(bind_host: str) -> str:
    """注入给插件的 HOST：监听在任意地址时给回环地址（容器内即 127.0.0.1:8006）。"""
    return "127.0.0.1" if bind_host in ("", "0.0.0.0", "::", "[::]") else bind_host


def _prepare_plugin(plugin: Path, requested_id: str, args: argparse.Namespace,
                    env: dict[str, str]) -> tuple[Any, Manifest, str]:
    """校验安装目录、准备 PYTHONPATH 与环境变量，导入 ASGI app。返回 (app, 清单, 状态目录)。"""
    if not plugin.is_dir():
        raise LauncherError(f"音乐源 {requested_id or plugin.name} 未安装：{plugin} 不存在")
    try:
        manifest = load_manifest(plugin / MANIFEST_FILE)
    except ManifestError as exc:
        raise LauncherError(f"插件清单不合规，拒绝加载（{plugin}）：{exc}") from exc
    if manifest.runtime_kind != "python":
        raise LauncherError(f"插件清单 runtime.kind 必须是 python（收到 {manifest.runtime_kind!r}）")
    if requested_id and manifest.id != requested_id:
        raise LauncherError(f"清单 id {manifest.id!r} 与要求的音源 {requested_id!r} 不一致，拒绝加载")

    state = Path(args.state_dir) if args.state_dir else Path(plugin_state_dir(manifest.id, args.data_dir))
    try:
        os.makedirs(state, mode=0o700, exist_ok=True)
        os.chmod(state, 0o700)      # 状态目录里放登录凭据：只允许运行用户自己读
    except OSError as exc:
        raise LauncherError(f"无法创建状态目录 {state}：{exc}") from exc

    # PYTHONPATH：.lib（存在才加）在前，插件目录在后；两者都只存在于安装目录内
    lib = plugin / ".lib"
    front = ([str(lib)] if lib.is_dir() else []) + [str(plugin)]
    existing = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = os.pathsep.join(front + ([existing] if existing else []))
    for entry in front:
        while entry in sys.path:
            sys.path.remove(entry)
    sys.path[:0] = front

    # 环境变量：先清掉继承来的 PLUGIN_*，再以 .env 为准（空值等同未设置，与 env_flag.sh 一致）
    for key in list(os.environ):
        if key.startswith("PLUGIN_"):
            os.environ.pop(key, None)
    os.environ["HOST"] = _advertise_host(args.host)
    os.environ["PORT"] = str(args.port)
    os.environ["FNMUSIC_SOURCE_ID"] = manifest.id
    os.environ[PLUGIN_DATA_ENV] = str(state)
    os.environ["FNMUSIC_SOURCE_DIR"] = str(plugin)
    for key, value in env.items():
        if key.startswith("PLUGIN_") and value != "":
            os.environ[key] = value

    module_name, _, attr = manifest.entry.partition(":")
    try:
        module = importlib.import_module(module_name)
        asgi_app = getattr(module, attr)
    except Exception:  # noqa: BLE001 - 插件的任何导入错误都要带着原因失败
        print(f"[source-plugin] 入口 {manifest.entry} 导入失败，完整 traceback：", file=sys.stderr, flush=True)
        traceback.print_exc()
        raise LauncherError(f"入口 {manifest.entry} 导入失败（{type(sys.exc_info()[1]).__name__}），"
                            f"依赖请写进 requirements.txt") from None
    if not callable(asgi_app):
        raise LauncherError(f"入口 {manifest.entry} 不是可调用的 ASGI app")
    return asgi_app, manifest, str(state)


# ---------------------------------------------------------------- 外层 ASGI ----

async def _respond(send: Any, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("latin-1")),
        (b"cache-control", b"no-store"),
    ]})
    await send({"type": "http.response.body", "body": body})


class SlotApp:
    """包在插件 ASGI app 外面的一层：代答清单与健康端点，其余原样转交。"""

    def __init__(self, app: Any, manifest: Manifest, health_timeout_s: float = HEALTH_TIMEOUT_S) -> None:
        self.app = app
        self.manifest = manifest
        self.health_timeout_s = health_timeout_s
        self.manifest_body = json.dumps(manifest.raw, ensure_ascii=False).encode("utf-8")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            # 生命周期消息交给插件（FastAPI 的 startup 需要）；不支持的插件由 uvicorn 自行降级
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = str(scope.get("method", "GET")).upper()
        if path == MANIFEST_PATH and method == "GET":
            await _respond(send, 200, json.loads(self.manifest_body))
            return
        if path == HEALTHZ_PATH and method == "GET":
            ok, detail = await self._plugin_health(scope)
            if ok:
                await _respond(send, 200, {"ok": True, "id": self.manifest.id, "version": self.manifest.version})
            else:
                await _respond(send, 503, {"ok": False, "id": self.manifest.id, "detail": detail})
            return
        await self.app(scope, receive, send)

    async def _plugin_health(self, scope: dict[str, Any]) -> tuple[bool, str]:
        """进程内调用插件的 GET /source/v1/health：HTTP 200 且 ok:true 才算就绪。"""
        health_scope = dict(scope)
        health_scope.update({
            "method": "GET", "path": HEALTH_PATH, "raw_path": HEALTH_PATH.encode("latin-1"),
            "query_string": b"", "asgi": {"version": scope.get("asgi", {}).get("version", "3.0"), "spec_version": "2.4"},
            "headers": [(key, value) for key, value in scope.get("headers", [])
                        if key not in (b"content-length", b"transfer-encoding")],
        })
        started: dict[str, Any] = {}
        chunks: list[bytes] = []

        async def wrapped_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                started["status"] = message.get("status")
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        blocked = asyncio.Event()

        async def nothing_to_read() -> dict[str, Any]:
            await blocked.wait()
            return {"type": "http.disconnect"}

        try:
            await asyncio.wait_for(self.app(health_scope, nothing_to_read, wrapped_send),
                                   timeout=self.health_timeout_s)
        except asyncio.TimeoutError:
            return False, f"timeout（>{self.health_timeout_s:.0f}s）"
        except Exception as exc:  # noqa: BLE001 - 插件健康检查抛异常等同未就绪
            return False, f"error:{type(exc).__name__}"
        status = started.get("status")
        if status != 200:
            return False, f"http_{status}" if status is not None else "no_response"
        try:
            payload = json.loads(b"".join(chunks).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False, "invalid_body"
        return isinstance(payload, dict) and payload.get("ok") is True, "not_ready"


async def idle_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """空闲模式：不加载任何插件。/healthz → 503 + idle；其余 404。"""
    if scope["type"] != "http":
        return
    if scope.get("path") == HEALTHZ_PATH and str(scope.get("method", "GET")).upper() == "GET":
        await _respond(send, 503, {"ok": False, "idle": True})
        return
    await _respond(send, 404, {"ok": False, "error": {"code": "not_found"}})


# ---------------------------------------------------------------- 入口 ----

def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_source_plugin.py",
        description="第三方音乐源插件槽位启动器：按 .env 的 FNMUSIC_SOURCE 加载插件，或以空闲模式占位。")
    parser.add_argument("--env-file", help="仓库 .env；读取 FNMUSIC_SOURCE 与 PLUGIN_* 设置项")
    parser.add_argument("--data-dir", help="数据卷目录（music-sources/ 与 source-state/ 的父目录）；"
                                           "缺省取 registry.data_dir()")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（容器内 0.0.0.0，由 docker 发布到 127.0.0.1）")
    parser.add_argument("--port", type=int, default=PLUGIN_CONTAINER_PORT, help="监听端口（默认 8006）")
    parser.add_argument("--plugin-dir", help="直接指定插件安装目录（安装时的冒烟检查用）；"
                                             "缺省按音源 id 在数据卷里定位")
    parser.add_argument("--state-dir", help="状态目录；缺省 <数据卷>/source-state/<id>")
    parser.add_argument("--source-id", help="音源 id；缺省读 --env-file 的 FNMUSIC_SOURCE")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if not 0 <= args.port <= 65535:
        return fail(f"--port 超出范围：{args.port}")
    env = _read_env(args.env_file)
    try:
        source_id = _requested_id(args, env)
    except LauncherError as exc:
        return fail(str(exc))

    plugin = Path(args.plugin_dir).resolve() if args.plugin_dir else None
    if plugin is None and source_id and not is_builtin(source_id):
        plugin = Path(plugin_dir(source_id, args.data_dir))

    if plugin is None:
        app: Any = idle_app
        chosen = f"内置音源 {source_id}" if source_id else "空"
        log(f"空闲模式：当前音源为{chosen}（FNMUSIC_SOURCE={env.get(SOURCE_ENV_KEY, '') or '未设置'}），"
            f"不加载插件；{HEALTHZ_PATH} 返回 503 idle")
    else:
        try:
            app, manifest, state = _prepare_plugin(plugin, source_id, args, env)
        except LauncherError as exc:
            return fail(str(exc))
        settings = sorted(key for key in os.environ if key.startswith("PLUGIN_"))
        log(f"插件模式：音源 {manifest.id} {manifest.version}（{manifest.name}），"
            f"入口 {manifest.entry}，安装目录 {plugin}，状态目录 {state}")
        log(f"监听 {args.host}:{args.port}（注入 HOST={os.environ['HOST']} PORT={os.environ['PORT']}），"
            f"设置项 {', '.join(settings) if settings else '无'}")
        app = SlotApp(app, manifest)

    try:
        import uvicorn
    except ImportError as exc:
        return fail(f"缺少 uvicorn（{exc}）：启动器需要在音源服务的虚拟环境或应用镜像内运行")
    log(f"在 {args.host}:{args.port} 提供服务")
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info", access_log=False)
    try:
        uvicorn.Server(config).run()
    except SystemExit as exc:
        code = exc.code
        if code in (None, 0):
            return 0
        return fail(f"监听 {args.host}:{args.port} 失败（退出码 {code}）：常见原因是端口已被占用，"
                    f"或插件在启动阶段报错，详见上方日志")
    except OSError as exc:
        return fail(f"监听 {args.host}:{args.port} 失败：{exc}")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass
    raise SystemExit(main())
