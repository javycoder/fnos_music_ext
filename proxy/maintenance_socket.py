"""Private HTTP transport for maintenance; business state stays in the proxy callback."""
from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import socket
import stat
from pathlib import Path

DEFAULT_SOCKET = "/run/fnmusic-ext/maintenance.sock"
MAX_HEADER = 16 * 1024
MAX_BODY = 4096
REQUEST_TIMEOUT = 5
CALLBACK_TIMEOUT = 30
# 大模型测试允许配置最长 180 秒请求（recommend.LLM_TIMEOUT_MAX_S），留出热重载与解析余量避免通道先超时
LLM_TEST_CALLBACK_TIMEOUT = 195
CLEANUP_PATH = "/api/maintenance/cleanup"
PLAYBACK_CLEAR_PATH = "/api/maintenance/playback-cache/clear"
ORGANIZE_PATH = "/api/maintenance/organize"
USER_STORAGE_PATH = "/api/maintenance/user-storage"
SCAN_ADMIN_TEST_PATH = "/api/maintenance/scan-admin-test"
SCAN_USER_PATH = "/api/maintenance/scan-user"
LLM_TEST_PATH = "/api/maintenance/llm-test"
FS_CHECK_PATH = "/api/fs-check"
DIAGNOSTICS_PATH = "/api/diagnostics/status"
LAYOUTS = frozenset(("flat", "artist", "album", "artist_album"))


def _parent(path: Path) -> None:
    # Never chmod an existing shared gateway directory. Inspect each component
    # before creating the next one, rather than following symlinks via mkdir.
    for directory in reversed(path.parent.parents):
        st = directory.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise PermissionError(f"Unsafe directory: {directory}")
        if st.st_mode & 0o022 and not (st.st_uid == 0 and st.st_mode & stat.S_ISVTX):
            raise PermissionError(f"Writable ancestor: {directory}")
    try:
        path.parent.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = path.parent.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or st.st_mode & 0o022):
        raise PermissionError(f"Unsafe socket directory: {path.parent}")


def _route(method: str, path: str) -> bool:
    return ((method == "POST" and path == CLEANUP_PATH)
            or (method == "POST" and path == PLAYBACK_CLEAR_PATH)
            or (method == "GET" and path == DIAGNOSTICS_PATH)
            or (method == "GET" and path == "/api/maintenance/music-users")
            or (method == "GET" and path == USER_STORAGE_PATH)
            or (method == "POST" and path == SCAN_ADMIN_TEST_PATH)
            or (method == "POST" and path == SCAN_USER_PATH)
            or (method == "POST" and path == LLM_TEST_PATH)
            or (method == "GET" and re.fullmatch(CLEANUP_PATH + r"/[0-9a-fA-F]{32}", path) is not None)
            or (method == "GET" and re.fullmatch(PLAYBACK_CLEAR_PATH + r"/[0-9a-fA-F]{32}", path) is not None)
            or (method == "POST" and path == ORGANIZE_PATH)
            or (method == "GET" and (path == ORGANIZE_PATH or
                re.fullmatch(ORGANIZE_PATH + r"/[0-9a-fA-F]{32}", path) is not None))
            or (method == "POST" and path == FS_CHECK_PATH))


def _validate_body(method: str, path: str, body):
    if method == "GET":
        return {}
    if path == CLEANUP_PATH:
        if body != {"confirm_beta": True} or type(body.get("confirm_beta")) is not bool:
            raise ValueError("Explicit confirmation required")
        return {"confirm_beta": True}
    if path == PLAYBACK_CLEAR_PATH:
        if body != {"confirm": True} or type(body.get("confirm")) is not bool:
            raise ValueError("Explicit playback cache confirmation required")
        return {"confirm": True}
    if path == FS_CHECK_PATH:
        if (not isinstance(body, dict) or set(body) != {"path"} or
                not isinstance(body.get("path"), str)):
            raise ValueError("Invalid fs-check body")
        target = body["path"]
        if (not target.startswith("/") or ".." in target.split("/") or
                any(char in target for char in "\r\n\x00")):
            raise ValueError("Invalid fs-check path")
        return {"path": target}
    if path == SCAN_ADMIN_TEST_PATH:
        if body != {}:
            raise ValueError("Scan admin test body must be empty")
        return {}
    if path == LLM_TEST_PATH:
        if body != {}:
            raise ValueError("LLM test body must be empty")
        return {}
    if path == SCAN_USER_PATH:
        if (not isinstance(body, dict) or set(body) != {"user_guid"}
                or not isinstance(body.get("user_guid"), str)):
            raise ValueError("Invalid scan user")
        user_guid = body["user_guid"].strip()
        if (not user_guid or user_guid == "shared" or len(user_guid) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in user_guid)):
            raise ValueError("Invalid scan user")
        return {"user_guid": user_guid}
    if (not isinstance(body, dict) or set(body) not in (
            {"confirm_beta", "root", "layout"},
            {"confirm_beta", "root", "layout", "user_guid"}) or
            type(body.get("confirm_beta")) is not bool or body.get("confirm_beta") is not True or
            not isinstance(body.get("layout"), str) or
            body.get("layout") not in LAYOUTS or
            not isinstance(body.get("root"), str)):
        raise ValueError("Explicit organize confirmation required")
    root = body["root"]
    if (not root.startswith("/") or ".." in root.split("/") or
            any(char in root for char in "\r\n\x00")):
        raise ValueError("Invalid organize root")
    result = {"confirm_beta": True, "root": root, "layout": body["layout"]}
    if "user_guid" in body:
        if not isinstance(body.get("user_guid"), str):
            raise ValueError("Invalid organize user")
        user_guid = body["user_guid"].strip()
        if (not user_guid or user_guid == "shared" or len(user_guid) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in user_guid)):
            raise ValueError("Invalid organize user")
        result["user_guid"] = user_guid
    return result


def _recover_stale_socket(path: Path) -> None:
    """Remove only an owned, unchanged socket which refuses connections.

    A successful connect, timeout, permission error, or changed identity is not
    evidence of a stale listener. Never unlink in those cases. A disappearing
    path is checked again; the later bind still refuses any concurrent winner.
    """
    for _ in range(3):
        try:
            before = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
            raise PermissionError(f"Unsafe existing socket path: {path}")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(REQUEST_TIMEOUT)
            try:
                probe.connect(str(path))
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    continue
                if exc.errno != errno.ECONNREFUSED:
                    raise
            else:
                raise FileExistsError(f"Socket is listening: {path}")
        try:
            after = path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISSOCK(after.st_mode) or after.st_uid != os.getuid()
                or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)):
            raise FileExistsError(f"Socket identity changed during probe: {path}")
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        return
    raise FileExistsError(f"Socket path changed repeatedly during probe: {path}")


async def start(loop, callback, path=DEFAULT_SOCKET):
    """Await to bind a 0600 socket on the callback's own running event loop.

    Recover only confirmed owned stale sockets; never replace a live listener.
    Call stop() to remove only the inode owned by this server.
    """
    if asyncio.get_running_loop() is not loop:
        raise ValueError("maintenance server must run on the supplied loop")
    path = Path(os.path.abspath(path))
    _parent(path)
    _recover_stale_socket(path)

    clients = {}

    def handle(reader, writer):
        if not server.is_serving():
            writer.close()
            return
        task = loop.create_task(run_handle(reader, writer))
        clients[task] = writer
        task.add_done_callback(lambda done: clients.pop(done, None))

    async def run_handle(reader, writer):
        task = asyncio.current_task()
        status, payload = 400, {"ok": False, "error": "Invalid maintenance request"}
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                head = await reader.readuntil(b"\r\n\r\n")
                if len(head) > MAX_HEADER:
                    raise ValueError("Header too large")
                lines = head[:-4].decode("ascii").split("\r\n")
                method, target, version = lines[0].split(" ")
                if version not in ("HTTP/1.0", "HTTP/1.1") or not _route(method, target):
                    raise ValueError("Invalid route")
                headers = {}
                for line in lines[1:]:
                    key, value = line.split(":", 1)
                    if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
                        raise ValueError("Invalid header")
                    key = key.lower()
                    if key in headers:
                        raise ValueError("Duplicate header")
                    headers[key] = value.strip()
                if "transfer-encoding" in headers:
                    raise ValueError("Transfer encoding is unsupported")
                length = headers.get("content-length", "0")
                if not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > MAX_BODY:
                    raise ValueError("Invalid content length")
                body = await reader.readexactly(int(length))
                if method == "POST":
                    body = json.loads(body)
                    body = _validate_body(method, target, body)
                elif body:
                    raise ValueError("GET body is unsupported")
                else:
                    body = {}
            callback_timeout = LLM_TEST_CALLBACK_TIMEOUT if target == LLM_TEST_PATH else CALLBACK_TIMEOUT
            status, payload = await asyncio.wait_for(callback(method, target, body), callback_timeout)
            if type(status) is not int or not 200 <= status <= 599 or not isinstance(payload, dict):
                raise RuntimeError("Invalid callback response")
        except asyncio.CancelledError:
            writer.close()
            clients.pop(task, None)
            raise
        except (ValueError, UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        except TimeoutError:
            status, payload = 408, {"ok": False, "error": "Maintenance request timed out"}
        except Exception:
            status, payload = 500, {"ok": False, "error": "Maintenance callback failed"}
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            writer.write((f"HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode() + data)
            await asyncio.wait_for(writer.drain(), REQUEST_TIMEOUT)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            clients.pop(task, None)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    identity = None
    try:
        # No await while the process umask is changed; publish no writable window.
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(path))
        finally:
            os.umask(old_umask)
        st = path.lstat()
        identity = (st.st_dev, st.st_ino)
        # 0660 (not 0600) so the container's appuser (gid=APP_GID, shared with
        # the host's Administrators group) can connect directly when the socket
        # is bind-mounted into the container.  This lets maintenance endpoints
        # (organize/cleanup/music-users) work even when the fnOS desktop gateway
        # fails to intercept the request.
        os.chmod(path, 0o660)
        # Chown group to .env's group (APP_GID) so the container's appuser
        # can connect when the socket is mounted into the container.
        try:
            _env = os.environ.get("FNMUSIC_ENV_FILE") or os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
            if os.path.isfile(_env):
                os.chown(path, 0, os.stat(_env).st_gid)
        except OSError:
            pass
        sock.setblocking(False)
        server = await asyncio.start_unix_server(handle, sock=sock, limit=MAX_HEADER)
    except BaseException:
        sock.close()
        if identity is not None and _same_inode(path, identity):
            path.unlink()
        raise
    server._maintenance_state = (path, identity, clients)
    return server


def _same_inode(path, identity):
    try:
        st = path.lstat()
        return (st.st_dev, st.st_ino) == identity and stat.S_ISSOCK(st.st_mode)
    except FileNotFoundError:
        return False


async def stop(server):
    """Close the listener and active clients, then unlink only our own socket."""
    server.close()
    await server.wait_closed()
    path, identity, clients = server._maintenance_state
    tasks = list(clients)
    for task in tasks:
        clients[task].close()
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if _same_inode(path, identity):
        path.unlink()
