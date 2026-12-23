#!/usr/bin/env python3
"""把飞牛桌面网关的 Unix socket 原样转到本机 WebUI。

应用中心按 ui/config 的 gatewaySocket 连接
<应用目录>/fnmusic-ext.sock，把 https://<主机>:<桌面端口>/app/fnmusic-ext/
转到这个 socket。WebUI 自己监听 127.0.0.1:8774，并认识 /app/fnmusic-ext 前缀。

本模块还处理以下例外端点（都只在桌面网关链路里存在，直连 8774 不经过这里，
都要求网关注入的 X-Trim-Isadmin: true；其余请求一律原样转发，不动字节）：
- POST /app/fnmusic-ext/api/host-file——浏览器把 NAS 上选中的 .js 源脚本路径
  发来，由宿主侧（本进程，root）代读文件内容。
- POST /app/fnmusic-ext/api/fs-check——浏览器把储存目录（缓存/下载目录）路径
  发来，由宿主侧按真实落盘视角（root proxy）探测目录存在性与可写性。
- POST /app/fnmusic-ext/api/logs/export——浏览器把飞牛目录选择器返回的 NAS
  目录发来，由宿主侧以当前用户身份保存标准 ZIP。
- /api/maintenance：仅转发已确认的清理/任务查询到固定私有 Unix socket，
  不持有业务状态，也不把未知维护请求交给普通 WebUI。
"""
from __future__ import annotations

import json
import os
import re
import http.client
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, unquote
from pathlib import Path

try:
    import pwd
except ImportError:  # Development-machine unit tests run on non-Linux hosts.
    pwd = None

# 本文件由 systemd 以脚本方式拉起（fnmusic-ext.service ExecStartPost：
# python3 .../proxy/webui_gateway.py），sys.path[0] 是 proxy/ 自身而非仓库根，
# 必须先把仓库根补进 sys.path 才能导入 proxy.self_update，否则服务启动即崩。
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from proxy.fscheck import probe_dir_writable as _probe_dir_writable
from proxy.self_update import (
    UpdateTargetError,
    get_active_job,
    get_capability,
    get_job,
    get_most_recent_job,
    resolve_target,
    start_update_job,
)
from proxy.update_release import formal_version

UPSTREAM = ("127.0.0.1", 8774)
SOCK_NAME = "fnmusic-ext.sock"
PID_FILE = Path("/run/fnmusic-ext/webui-gateway.pid")
# create_connection 的 timeout 会留在套接字上，之后的 recv 也受它限制。
# 洛雪源校验要几十秒才有响应；沿用 5 秒会让桌面网关中途拆连接，nginx 回 502。
CONNECT_TIMEOUT = 5
RELAY_TIMEOUT = 180

HOST_FILE_PATHS = ("/app/fnmusic-ext/api/host-file", "/api/host-file")
HOST_FILE_MAX_BODY = 1 << 20          # 请求体上限 1MB（只装一个路径字符串）
HOST_FILE_MAX_BYTES = 9_000_000       # 与 lxmusic SCRIPT_MAX_BYTES 对齐
FS_CHECK_PATHS = ("/app/fnmusic-ext/api/fs-check", "/api/fs-check")
FS_CHECK_MAX_BODY = 1 << 20           # 同 host-file：只装一个路径字符串
LOG_EXPORT_PATHS = ("/app/fnmusic-ext/api/logs/export", "/api/logs/export")
LOG_EXPORT_MAX_BODY = 1 << 20
LOG_EXPORT_VOLUME = re.compile(r"/vol[1-9][0-9]*(?:/.+)?\Z")
LOG_EXPORT_FILENAME = re.compile(r"fnmusic-logs-[0-9]{14}-[0-9a-f]{8}\.zip\Z")
MAINTENANCE_SOCKET = "/run/fnmusic-ext/maintenance.sock"
MAINTENANCE_ROOT = "/api/maintenance"
PLAYBACK_CLEAR_PATH = MAINTENANCE_ROOT + "/playback-cache/clear"
MAINTENANCE_MAX_HEADER = 16 * 1024
MAINTENANCE_MAX_BODY = 4096
MAINTENANCE_TIMEOUT = 35
# 大模型测试单次配置最高 180 秒（recommend.LLM_TIMEOUT_MAX_S），网关需等待完整结果返回
LLM_TEST_TIMEOUT = 195
ORGANIZE_PATH = MAINTENANCE_ROOT + "/organize"
USER_STORAGE_PATH = MAINTENANCE_ROOT + "/user-storage"
SCAN_ADMIN_TEST_PATH = MAINTENANCE_ROOT + "/scan-admin-test"
SCAN_USER_PATH = MAINTENANCE_ROOT + "/scan-user"
LLM_TEST_PATH = MAINTENANCE_ROOT + "/llm-test"
ORGANIZE_LAYOUTS = frozenset(("flat", "artist", "album", "artist_album"))
SELF_UPDATE_ROOT = "/api/self-update"
SELF_UPDATE_MAX_HEADER = 16 * 1024
SELF_UPDATE_MAX_BODY = 4096


def socket_path_for(base: Path) -> Path:
    """fpk 布局是 <应用目录>/repo。socket 必须放在应用目录下，桌面网关才找得到。"""
    parent = base.resolve().parent
    if (parent / "ui").is_dir() and base.name == "repo":
        return parent / SOCK_NAME
    run = Path("/run/fnmusic-ext")
    run.mkdir(parents=True, exist_ok=True)
    return run / SOCK_NAME


def _relay(src: socket.socket, dst: socket.socket, prefix: bytes = b"") -> None:
    try:
        if prefix:
            dst.sendall(prefix)
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _read_request_head(client: socket.socket) -> "tuple[bytes, dict[str, str]] | None":
    """读到 HTTP 头部结束；返回 (头部原始字节, 解析出的头)。超时/格式异常返回 None。"""
    buf = b""
    deadline = time.monotonic() + CONNECT_TIMEOUT
    try:
        while b"\r\n\r\n" not in buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            client.settimeout(remaining)
            if len(buf) > 65536:
                return None
            chunk = client.recv(8192)
            if not chunk:
                return None
            buf += chunk
    except OSError:
        return None
    head, _, rest = buf.partition(b"\r\n\r\n")
    headers: dict[str, str] = {}
    lines = head.decode("latin-1", "replace").split("\r\n")
    for line in lines[1:]:
        if ":" in line:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
    if rest:
        headers["__rest__"] = rest.decode("latin-1", "replace")
    headers["__raw__"] = head.decode("latin-1", "replace")
    return head + b"\r\n\r\n" + rest, headers


def _read_full_body(client: socket.socket, headers: dict[str, str], head_raw: bytes,
                    max_body: int = HOST_FILE_MAX_BODY) -> "bytes | None":
    """按 Content-Length 收齐 POST 体（小请求：仅路径字符串）。"""
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        return None
    if length < 0 or length > max_body:
        return None
    head_end = head_raw.find(b"\r\n\r\n") + 4
    body = head_raw[head_end:]
    while len(body) < length:
        chunk = client.recv(65536)
        if not chunk:
            return None
        body += chunk
    return body[:length]


def _http_response(status: int, reason: str, payload: bytes, content_type: str) -> bytes:
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("latin-1")
    return head + payload


def _json_response(status: int, obj: dict) -> bytes:
    return _http_response(status, "OK" if status == 200 else "Error",
                          json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                          "application/json; charset=utf-8")


def handle_host_file(client: socket.socket, headers: dict[str, str], head_raw: bytes) -> None:
    """POST /api/host-file：校验 admin + .js 路径，读文件内容回 JSON {script}。"""
    try:
        if headers.get("x-trim-isadmin", "").lower() != "true":
            client.sendall(_json_response(403, {"ok": False, "error": "仅管理员可读取主机文件"}))
            return
        body = _read_full_body(client, headers, head_raw)
        if body is None:
            client.sendall(_json_response(400, {"ok": False, "error": "请求体无效"}))
            return
        try:
            req = json.loads(body.decode("utf-8"))
            path = str(req.get("path") or "")
        except Exception:  # noqa: BLE001
            client.sendall(_json_response(400, {"ok": False, "error": "请求体必须是 JSON"}))
            return
        target = Path(path)
        if not path.startswith("/") or ".." in target.parts:
            client.sendall(_json_response(400, {"ok": False, "error": "路径必须是绝对路径且不含 .."}))
            return
        if not path.lower().endswith(".js"):
            client.sendall(_json_response(400, {"ok": False, "error": "只支持读取 .js 后缀文件"}))
            return
        try:
            st = target.stat()
        except OSError:
            client.sendall(_json_response(404, {"ok": False, "error": f"文件不存在: {path}"}))
            return
        if not os.path.isfile(str(target)) or st.st_size > HOST_FILE_MAX_BYTES:
            client.sendall(_json_response(400, {"ok": False, "error": "不是常规文件或超过 9MB 上限"}))
            return
        try:
            script = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            client.sendall(_json_response(400, {"ok": False, "error": f"读取失败: {exc}"}))
            return
        client.sendall(_json_response(200, {"ok": True, "script": script}))
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def handle_fs_check(client: socket.socket, headers: dict[str, str], head_raw: bytes) -> None:
    """POST /api/fs-check：校验 admin + 目录路径，按宿主 root 视角（真实落盘方是
    root 跑的 proxy）探测目录存在性与可写性。无副作用：不创建目录，临时探测
    文件即落即删。目录不存在时用最近存在祖先目录的可写性代表"能否创建"。"""
    try:
        if headers.get("x-trim-isadmin", "").lower() != "true":
            client.sendall(_json_response(403, {"ok": False, "error": "仅管理员可校验目录"}))
            return
        body = _read_full_body(client, headers, head_raw, FS_CHECK_MAX_BODY)
        if body is None:
            client.sendall(_json_response(400, {"ok": False, "error": "请求体无效"}))
            return
        try:
            req = json.loads(body.decode("utf-8"))
            path = str(req.get("path") or "")
        except Exception:  # noqa: BLE001
            client.sendall(_json_response(400, {"ok": False, "error": "请求体必须是 JSON"}))
            return
        if any(ch in path for ch in "\r\n\x00"):
            client.sendall(_json_response(400, {"ok": False, "error": "路径不能包含换行或空字符"}))
            return
        target = Path(path)
        if not path.startswith("/") or ".." in target.parts:
            client.sendall(_json_response(400, {"ok": False, "error": "路径必须是绝对路径且不含 .."}))
            return
        exists = writable = False
        ancestor = target
        while True:
            try:
                ancestor.stat()
            except FileNotFoundError:
                # 只能跳过真正缺失的路径；悬空链接本身占位，mkdir 无法替换它。
                if ancestor.is_symlink() or ancestor.parent == ancestor:
                    break
                ancestor = ancestor.parent
                continue
            except OSError:
                # ENOTDIR（文件祖先）、EACCES 等不能当作缺失后继续向上放行。
                break
            if ancestor.is_dir():
                exists = ancestor == target
                writable = _probe_dir_writable(str(ancestor))
            # 首个存在节点不是目录时同样停止，不能跳过普通文件。
            break
        client.sendall(_json_response(200, {
            "ok": True, "path": path, "exists": exists, "writable": writable,
        }))
    except OSError:
        pass
    finally:
        try:
            client.close()
        except OSError:
            pass


def _valid_log_export_directory(path: str) -> "Path | None":
    if (not path.startswith("/") or ".." in Path(path).parts or
            any(char in path for char in "\r\n\x00") or
            not LOG_EXPORT_VOLUME.fullmatch(path)):
        return None
    try:
        normalized = Path(os.path.normpath(path))
        if str(normalized) != path.rstrip("/") or normalized.is_symlink():
            return None
        status = normalized.lstat()
        if not os.path.isdir(str(normalized)) or os.path.realpath(normalized) != str(normalized):
            return None
        return normalized
    except (OSError, ValueError):
        return None


def _export_filename(disposition: str) -> "str | None":
    match = re.search(r'filename="?([^";]+)"?', disposition or "")
    return match.group(1) if match and LOG_EXPORT_FILENAME.fullmatch(match.group(1)) else None


def _run_log_writer(uid: int, target: Path, response: http.client.HTTPResponse,
                    first_chunk: bytes) -> None:
    account = pwd.getpwuid(uid)
    command = [
        "setpriv", f"--reuid={uid}", f"--regid={account.pw_gid}", "--init-groups",
        sys.executable, str(Path(__file__).with_name("log_export_writer.py")), str(target),
    ]
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, close_fds=True,
    )
    completed = False
    try:
        assert process.stdin is not None
        if first_chunk:
            process.stdin.write(first_chunk)
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            process.stdin.write(chunk)
        process.stdin.close()
        stderr = process.stderr.read() if process.stderr is not None else b""
        if process.wait(timeout=RELAY_TIMEOUT) != 0:
            detail = stderr.decode("utf-8", "replace").strip()
            raise OSError(detail or f"写入进程失败（exit={process.returncode}）")
        completed = True
    finally:
        if not completed:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=CONNECT_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
            try:
                target.unlink()
            except OSError:
                pass


def handle_log_export(client: socket.socket, headers: dict[str, str], head_raw: bytes,
                      upstream: tuple[str, int]) -> None:
    """POST /api/logs/export：选中的 NAS 目录内由当前用户身份落盘。"""
    connection = None
    try:
        if headers.get("x-trim-isadmin", "").lower() != "true":
            client.sendall(_json_response(403, {"ok": False, "error": "仅管理员可保存日志"}))
            return
        uid_text = headers.get("x-trim-userid", "").strip()
        if not re.fullmatch(r"[1-9][0-9]*", uid_text):
            client.sendall(_json_response(403, {"ok": False, "error": "缺少有效的飞牛用户身份"}))
            return
        uid = int(uid_text)
        if pwd is None:
            client.sendall(_json_response(503, {
                "ok": False, "error": "当前系统不支持用户身份写入",
            }))
            return
        try:
            pwd.getpwuid(uid)
        except KeyError:
            client.sendall(_json_response(403, {"ok": False, "error": "飞牛用户不存在"}))
            return
        client.settimeout(CONNECT_TIMEOUT)
        body = _read_full_body(client, headers, head_raw, LOG_EXPORT_MAX_BODY)
        client.settimeout(None)
        if body is None:
            client.sendall(_json_response(400, {"ok": False, "error": "请求体无效"}))
            return
        try:
            request = json.loads(body.decode("utf-8"))
            directory = request.get("directory") if isinstance(request, dict) else None
        except Exception:  # noqa: BLE001
            directory = None
        target_dir = _valid_log_export_directory(directory) if isinstance(directory, str) else None
        if target_dir is None:
            client.sendall(_json_response(400, {
                "ok": False, "error": "日志保存目录必须是已存在的存储卷目录",
            }))
            return

        connection = http.client.HTTPConnection(upstream[0], upstream[1], timeout=CONNECT_TIMEOUT)
        connection.request("GET", "/app/fnmusic-ext/api/logs/export", headers={
            "X-Trim-Isadmin": "true",
            "Connection": "close",
        })
        response = connection.getresponse()
        if response.status != 200:
            error = response.read(65536).decode("utf-8", "replace")
            client.sendall(_json_response(502, {
                "ok": False, "error": f"生成日志包失败（HTTP {response.status}）",
                "detail": error[:512],
            }))
            return
        filename = _export_filename(response.getheader("Content-Disposition", ""))
        if filename is None:
            response.read(1)
            client.sendall(_json_response(502, {"ok": False, "error": "日志包响应无效"}))
            return
        if connection.sock is not None:
            connection.sock.settimeout(RELAY_TIMEOUT)
        first_chunk = response.read(65536)
        if not first_chunk.startswith(b"PK\x03\x04"):
            client.sendall(_json_response(502, {"ok": False, "error": "日志包不是标准 ZIP"}))
            return
        target = target_dir / filename
        try:
            _run_log_writer(uid, target, response, first_chunk)
        except FileNotFoundError as exc:
            client.sendall(_json_response(503, {
                "ok": False, "error": "NAS 写入组件不可用", "detail": str(exc)[:256],
            }))
            return
        except OSError as exc:
            client.sendall(_json_response(400, {
                "ok": False, "error": f"保存日志失败: {exc}",
            }))
            return
        client.sendall(_json_response(200, {
            "ok": True,
            "filename": filename,
            "path": str(target),
        }))
    except OSError:
        try:
            client.sendall(_json_response(503, {"ok": False, "error": "日志导出服务不可用"}))
        except OSError:
            pass
    finally:
        if connection is not None:
            connection.close()
        try:
            client.close()
        except OSError:
            pass


def serve(sock_path: Path, upstream: tuple[str, int] = UPSTREAM) -> None:
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        sock_path.unlink()
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    os.chmod(sock_path, 0o666)
    server.listen(64)
    while True:
        try:
            client, _addr = server.accept()
            threading.Thread(target=_handle, args=(client, upstream), daemon=True).start()
        except OSError:
            # Socket closed during shutdown.
            break
        except Exception:  # noqa: BLE001
            # Transient error (e.g. resource limit) — brief pause then retry.
            time.sleep(0.1)


def _post_request_path(head_raw: bytes) -> "str | None":
    """取请求行的 POST 路径；非 POST 或解析失败返回 None。"""
    try:
        request_line = head_raw.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    except Exception:  # noqa: BLE001
        return None
    parts = request_line.split()
    if len(parts) < 2 or parts[0].upper() != "POST":
        return None
    return parts[1]


def _is_host_file_request(head_raw: bytes) -> bool:
    return _post_request_path(head_raw) in HOST_FILE_PATHS


def _is_fs_check_request(head_raw: bytes) -> bool:
    return _post_request_path(head_raw) in FS_CHECK_PATHS


def _is_log_export_request(head_raw: bytes) -> bool:
    return _post_request_path(head_raw) in LOG_EXPORT_PATHS


def _maintenance_target(head_raw: bytes):
    parts = head_raw.split(b"\r\n", 1)[0].decode("latin-1").split()
    if len(parts) < 2:
        return None
    target = parts[1]
    prefix = "/app/fnmusic-ext"
    if target.startswith(prefix + "/"):
        target = target[len(prefix):]
    # Reserve the entire namespace, including malformed/unknown maintenance paths.
    decoded = unquote(target)
    if decoded.startswith(prefix + "/"):
        decoded = decoded[len(prefix):]
    if target.startswith(MAINTENANCE_ROOT) or decoded.startswith(MAINTENANCE_ROOT):
        return parts[0], target
    return None


def _self_update_target(head_raw: bytes):
    parts = head_raw.split(b"\r\n", 1)[0].decode("latin-1").split()
    if len(parts) < 2:
        return None
    target = parts[1]
    prefix = "/app/fnmusic-ext"
    if target.startswith(prefix + "/"):
        target = target[len(prefix):]
    decoded = unquote(target)
    if decoded.startswith(prefix + "/"):
        decoded = decoded[len(prefix):]
    path_only = target.split("?", 1)[0]
    decoded_path = decoded.split("?", 1)[0]
    if path_only == SELF_UPDATE_ROOT or path_only.startswith(SELF_UPDATE_ROOT + "/"):
        return parts[0], target
    if decoded_path == SELF_UPDATE_ROOT or decoded_path.startswith(SELF_UPDATE_ROOT + "/"):
        return parts[0], target
    return None


def handle_maintenance(client: socket.socket, head_raw: bytes, method: str, target: str) -> None:
    remote = None
    try:
        client.settimeout(CONNECT_TIMEOUT)
        head = head_raw.split(b"\r\n\r\n", 1)[0]
        if len(head) + 4 > MAINTENANCE_MAX_HEADER:
            raise ValueError("请求头过大")
        lines = head.decode("ascii").split("\r\n")
        if len(lines[0].split(" ")) != 3 or lines[0].split(" ")[2] not in ("HTTP/1.0", "HTTP/1.1"):
            raise ValueError("请求行无效")
        headers = {}
        for line in lines[1:]:
            key, value = line.split(":", 1)
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                raise ValueError("请求头无效")
            key = key.lower()
            if key in headers:
                raise ValueError("重复请求头")
            headers[key] = value.strip()
        if headers.get("x-trim-isadmin", "").lower() != "true":
            client.sendall(_json_response(403, {"ok": False, "error": "仅管理员可执行维护"}))
            return
        cleanup = MAINTENANCE_ROOT + "/cleanup"
        cleanup_route = ((method == "POST" and target == cleanup) or
                         (method == "GET" and re.fullmatch(cleanup + r"/[0-9a-fA-F]{32}", target)))
        playback_clear_route = ((method == "POST" and target == PLAYBACK_CLEAR_PATH) or
                                 (method == "GET" and re.fullmatch(
                                     PLAYBACK_CLEAR_PATH + r"/[0-9a-fA-F]{32}", target)))
        organize_route = ((method == "POST" and target == ORGANIZE_PATH) or
                          (method == "GET" and (target == ORGANIZE_PATH or
                           re.fullmatch(ORGANIZE_PATH + r"/[0-9a-fA-F]{32}", target) is not None)))
        # 音乐用户列表只读，走同一条管理员维护通道（GET，无请求体）
        users_route = method == "GET" and target == MAINTENANCE_ROOT + "/music-users"
        user_storage_route = method == "GET" and target == USER_STORAGE_PATH
        scan_admin_test_route = method == "POST" and target == SCAN_ADMIN_TEST_PATH
        scan_user_route = method == "POST" and target == SCAN_USER_PATH
        llm_test_route = method == "POST" and target == LLM_TEST_PATH
        if not (cleanup_route or playback_clear_route or organize_route or users_route or user_storage_route
                or scan_admin_test_route or scan_user_route or llm_test_route):
            client.sendall(_json_response(404, {"ok": False, "error": "未知维护接口"}))
            return
        if "transfer-encoding" in headers:
            raise ValueError("不支持 Transfer-Encoding")
        length = headers.get("content-length", "0")
        if not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > MAINTENANCE_MAX_BODY:
            raise ValueError("Content-Length 无效")
        body = head_raw.split(b"\r\n\r\n", 1)[1][:int(length)]
        deadline = time.monotonic() + CONNECT_TIMEOUT
        while len(body) < int(length):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("请求体超时")
            client.settimeout(remaining)
            chunk = client.recv(int(length) - len(body))
            if not chunk:
                raise ValueError("请求体不完整")
            body += chunk
        if method == "POST":
            req = json.loads(body)
            if target == cleanup:
                if req != {"confirm_beta": True} or type(req.get("confirm_beta")) is not bool:
                    raise ValueError("仅允许 confirm_beta: true 确认字段")
                body = b'{"confirm_beta":true}'
            elif target == PLAYBACK_CLEAR_PATH:
                if req != {"confirm": True} or type(req.get("confirm")) is not bool:
                    raise ValueError("仅允许 confirm: true 确认字段")
                body = b'{"confirm":true}'
            elif target == SCAN_ADMIN_TEST_PATH:
                if req != {} or not isinstance(req, dict):
                    raise ValueError("管理员扫描测试不允许请求参数")
                body = b"{}"
            elif target == LLM_TEST_PATH:
                if req != {} or not isinstance(req, dict):
                    raise ValueError("大模型测试不允许请求参数")
                body = b"{}"
            elif target == SCAN_USER_PATH:
                if (not isinstance(req, dict) or set(req) != {"user_guid"}
                        or not isinstance(req.get("user_guid"), str)):
                    raise ValueError("用户扫描参数无效")
                user_guid = req["user_guid"].strip()
                if (not user_guid or user_guid == "shared" or len(user_guid) > 256
                        or any(ord(char) < 32 or ord(char) == 127 for char in user_guid)):
                    raise ValueError("用户扫描参数无效")
                body = json.dumps({"user_guid": user_guid},
                                  ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            else:
                if (not isinstance(req, dict) or
                        set(req) not in (
                            {"confirm_beta", "root", "layout"},
                            {"confirm_beta", "root", "layout", "user_guid"}) or
                        type(req.get("confirm_beta")) is not bool or
                        req.get("confirm_beta") is not True or
                        not isinstance(req.get("layout"), str) or
                        req.get("layout") not in ORGANIZE_LAYOUTS or
                        not isinstance(req.get("root"), str)):
                    raise ValueError("整理确认参数无效")
                root = req["root"]
                if (not root.startswith("/") or ".." in root.split("/") or
                        any(char in root for char in "\r\n\x00")):
                    raise ValueError("整理目录无效")
                payload = {"confirm_beta": True, "root": root, "layout": req["layout"]}
                if "user_guid" in req:
                    if not isinstance(req.get("user_guid"), str):
                        raise ValueError("整理用户无效")
                    user_guid = req["user_guid"].strip()
                    if (not user_guid or user_guid == "shared" or len(user_guid) > 256
                            or any(ord(char) < 32 or ord(char) == 127 for char in user_guid)):
                        raise ValueError("整理用户无效")
                    payload["user_guid"] = user_guid
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        elif body:
            raise ValueError("查询不允许请求体")
        remote = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        remote.settimeout(LLM_TEST_TIMEOUT if target == LLM_TEST_PATH else MAINTENANCE_TIMEOUT)
        remote.connect(MAINTENANCE_SOCKET)
        remote.sendall((f"{method} {target} HTTP/1.1\r\nHost: localhost\r\n"
                        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body)
        response = http.client.HTTPResponse(remote)
        response.begin()
        data = response.read(1 << 20)
        if len(data) >= 1 << 20:
            raise OSError("Maintenance response too large")
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise OSError("Invalid maintenance response")
        client.sendall(_json_response(response.status, payload))
    except (ValueError, UnicodeError) as exc:
        client.sendall(_json_response(400 if remote is None else 503,
                                     {"ok": False, "error": str(exc) if remote is None else "维护服务不可用"}))
    except (OSError, http.client.HTTPException):
        try:
            client.sendall(_json_response(503, {"ok": False, "error": "维护服务不可用"}))
        except OSError:
            pass
    finally:
        if remote is not None:
            remote.close()
        client.close()


def handle_self_update(client: socket.socket, head_raw: bytes, method: str, target: str) -> None:
    try:
        client.settimeout(CONNECT_TIMEOUT)
        head = head_raw.split(b"\r\n\r\n", 1)[0]
        if len(head) + 4 > SELF_UPDATE_MAX_HEADER:
            raise ValueError("请求头过大")
        lines = head.decode("ascii").split("\r\n")
        if len(lines[0].split(" ")) != 3 or lines[0].split(" ")[2] not in ("HTTP/1.0", "HTTP/1.1"):
            raise ValueError("请求行无效")
        headers = {}
        for line in lines[1:]:
            key, value = line.split(":", 1)
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                raise ValueError("请求头无效")
            key = key.lower()
            if key in headers:
                raise ValueError("重复请求头")
            headers[key] = value.strip()
        if headers.get("x-trim-isadmin", "").lower() != "true":
            client.sendall(_json_response(403, {
                "ok": False, "error_code": "ADMIN_REQUIRED", "error": "仅管理员可执行更新",
            }))
            return
        if "transfer-encoding" in headers:
            raise ValueError("不支持 Transfer-Encoding")
        length = headers.get("content-length", "0")
        if not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > SELF_UPDATE_MAX_BODY:
            raise ValueError("Content-Length 无效")
        initial_body = head_raw.partition(b"\r\n\r\n")[2]
        if method == "GET" and (int(length) != 0 or initial_body):
            raise ValueError("查询不允许请求体")

        prefix = "/app/fnmusic-ext"
        clean_target = target
        if clean_target.startswith(prefix + "/"):
            clean_target = clean_target[len(prefix):]
        if "?" in clean_target:
            path, query = clean_target.split("?", 1)
        else:
            path, query = clean_target, ""

        if method == "GET" and path == SELF_UPDATE_ROOT:
            job = get_active_job() or get_most_recent_job()
            client.sendall(_json_response(200, {
                "ok": True,
                "capability": get_capability(),
                "job": job.to_dict() if job else None,
            }))
            return

        if method == "GET" and path == SELF_UPDATE_ROOT + "/target":
            params = parse_qs(query, keep_blank_values=True)
            tag_values = params.get("tag", [])
            tag = tag_values[0].strip() if len(tag_values) == 1 else ""
            if set(params) != {"tag"} or formal_version(tag) is None:
                client.sendall(_json_response(400, {
                    "ok": False, "error_code": "INVALID_TARGET",
                    "error": "缺少 tag 参数或不是有效的正式版 tag",
                }))
                return
            try:
                snap = resolve_target(tag)
                if snap is None:
                    client.sendall(_json_response(404, {
                        "ok": False, "error_code": "RELEASE_UNAVAILABLE",
                        "error": "未找到可用的正式版安装包",
                    }))
                    return
                client.sendall(_json_response(200, {"ok": True, "target": snap.to_dict()}))
            except UpdateTargetError as exc:
                client.sendall(_json_response(503, {
                    "ok": False, "error_code": exc.error_code, "error": exc.message,
                }))
            except Exception:
                client.sendall(_json_response(503, {
                    "ok": False, "error_code": "RELEASE_UNAVAILABLE",
                    "error": "解析更新目标失败，请稍后重试或手动下载安装包",
                }))
            return

        if method == "POST" and path == SELF_UPDATE_ROOT:
            if query:
                raise ValueError("更新请求不允许查询参数")
            if len(initial_body) > int(length):
                raise ValueError("请求体长度不匹配")
            body = initial_body
            deadline = time.monotonic() + CONNECT_TIMEOUT
            while len(body) < int(length):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("请求体超时")
                client.settimeout(remaining)
                chunk = client.recv(int(length) - len(body))
                if not chunk:
                    raise ValueError("请求体不完整")
                body += chunk
            try:
                req = json.loads(body)
            except Exception:
                raise ValueError("JSON 格式无效")
            if (not isinstance(req, dict) or
                    set(req) != {"target_id", "confirm"} or
                    req.get("confirm") is not True or
                    not isinstance(req.get("target_id"), str) or
                    not re.fullmatch(r"[0-9a-fA-F]{32}", req.get("target_id", ""))):
                client.sendall(_json_response(400, {"ok": False, "error": "请求格式不正确，必须包含 target_id 与 confirm: true"}))
                return
            code, resp = start_update_job(req["target_id"])
            client.sendall(_json_response(code, resp))
            return

        job_match = re.fullmatch(SELF_UPDATE_ROOT + r"/jobs/([0-9a-fA-F]{32})", path)
        if method == "GET" and job_match:
            job_id = job_match.group(1)
            job = get_job(job_id)
            if not job:
                client.sendall(_json_response(404, {"ok": False, "error": "任务不存在"}))
                return
            client.sendall(_json_response(200, {"ok": True, "job": job.to_dict()}))
            return

        client.sendall(_json_response(404, {"ok": False, "error": "未知自更新接口"}))
    except (ValueError, UnicodeError):
        client.sendall(_json_response(400, {
            "ok": False, "error_code": "INVALID_REQUEST", "error": "自更新请求无效",
        }))
    except Exception:
        try:
            client.sendall(_json_response(500, {
                "ok": False, "error_code": "SELF_UPDATE_UNAVAILABLE", "error": "自更新网关处理失败",
            }))
        except OSError:
            pass
    finally:
        client.close()


def _handle(client: socket.socket, upstream: tuple[str, int]) -> None:
    client.settimeout(CONNECT_TIMEOUT)
    head = _read_request_head(client)
    if head is None:
        client.close()
        return
    head_raw, headers = head
    maintenance = _maintenance_target(head_raw)
    if maintenance is not None:
        handle_maintenance(client, head_raw, *maintenance)
        return
    self_update = _self_update_target(head_raw)
    if self_update is not None:
        handle_self_update(client, head_raw, *self_update)
        return
    client.settimeout(None)
    if _is_host_file_request(head_raw):
        handle_host_file(client, headers, head_raw)
        return
    if _is_fs_check_request(head_raw):
        handle_fs_check(client, headers, head_raw)
        return
    if _is_log_export_request(head_raw):
        handle_log_export(client, headers, head_raw, upstream)
        return
    try:
        remote = socket.create_connection(upstream, timeout=CONNECT_TIMEOUT)
        remote.settimeout(RELAY_TIMEOUT)
    except OSError:
        client.close()
        return
    left = threading.Thread(target=_relay, args=(client, remote, head_raw), daemon=True)
    right = threading.Thread(target=_relay, args=(remote, client), daemon=True)
    left.start()
    right.start()
    left.join()
    right.join()
    client.close()
    remote.close()


def _stop_previous() -> None:
    if not PID_FILE.is_file():
        return
    try:
        pid = int(PID_FILE.read_text().strip())
    except ValueError:
        return
    if pid == os.getpid():
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass


def _daemonize() -> None:
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.chdir("/")
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        try:
            os.dup2(devnull, fd)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    base = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    path = socket_path_for(base)
    _stop_previous()
    _daemonize()
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))
    try:
        serve(path)
    finally:
        try:
            PID_FILE.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
