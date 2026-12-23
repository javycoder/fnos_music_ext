"""桌面网关 socket 把 HTTP 原样转到 WebUI 端口；/api/host-file、/api/fs-check 由网关本地处理。"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import socket
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="desktop gateway requires a Unix socket host")


_SPEC = importlib.util.spec_from_file_location(
    "webui_gateway", Path(__file__).resolve().parents[1] / "webui_gateway.py")
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
serve = _MOD.serve
socket_path_for = _MOD.socket_path_for


class _TestHTTPServer(ThreadingHTTPServer):
    """Short shutdown polling is test cleanup, not an upstream timing boundary."""

    def serve_forever(self, poll_interval=0.01):
        return super().serve_forever(poll_interval=poll_interval)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def _start_gateway(tmp_path: Path, port: int) -> Path:
    sock_path = tmp_path / "fnmusic-ext.sock"
    errors = []

    def _run():
        try:
            serve(sock_path, ("127.0.0.1", port))
        except Exception as exc:  # noqa: BLE001 — 断言里带出线程失败原因
            errors.append(exc)

    threading.Thread(target=_run, daemon=True).start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    last = None
    for _ in range(50):
        try:
            client.connect(str(sock_path))
            break
        except OSError as exc:
            last = exc
            time.sleep(0.02)
    else:
        raise AssertionError(f"socket 未就绪: {last}; thread={errors}")
    client.close()
    return sock_path


def _request(sock_path: Path, raw: bytes, timeout: float = 5) -> bytes:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(sock_path))
    client.sendall(raw)
    data = b""
    client.settimeout(timeout)
    try:
        while True:
            chunk = client.recv(4096)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        pass
    finally:
        client.close()
    return data


def _post_host_file(path: str, is_admin: str = "true") -> bytes:
    body = json.dumps({"path": path}).encode()
    return (
        "POST /app/fnmusic-ext/api/host-file HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"X-Trim-Isadmin: {is_admin}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode() + body


def test_socket_path_for_fpk_layout(tmp_path: Path):
    app = tmp_path / "fnmusic-ext"
    (app / "ui").mkdir(parents=True)
    repo = app / "repo"
    repo.mkdir()
    assert socket_path_for(repo) == app / "fnmusic-ext.sock"


class _SlowHandler(BaseHTTPRequestHandler):
    """Delay beyond the test-scaled connect timeout, not the relay timeout."""

    delay = 0.3

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        time.sleep(self.delay)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def test_slow_upstream_is_not_cut_at_connect_timeout(tmp_path: Path, monkeypatch):
    # Keep the production boundary explicit, but scale the real socket wait.
    assert _MOD.CONNECT_TIMEOUT == 5
    assert _MOD.RELAY_TIMEOUT >= 180
    monkeypatch.setattr(_MOD, "CONNECT_TIMEOUT", 0.1)
    relay_timeouts = []
    real_relay = _MOD._relay

    def checked_relay(src, dst, prefix=b""):
        if not prefix:  # upstream -> desktop: must not retain connect timeout
            relay_timeouts.append(src.gettimeout())
        return real_relay(src, dst, prefix)

    monkeypatch.setattr(_MOD, "_relay", checked_relay)
    upstream = _TestHTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    raw = (
        b"POST /app/fnmusic-ext/api/lx/verify HTTP/1.1\r\n"
        b"Host: localhost\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
    )
    try:
        data = _request(sock_path, raw, timeout=3)
    finally:
        upstream.shutdown()
        upstream.server_close()
    assert relay_timeouts == [_MOD.RELAY_TIMEOUT]
    assert _SlowHandler.delay > _MOD.CONNECT_TIMEOUT
    assert b"200" in data.split(b"\r\n", 1)[0]
    assert b'{"ok":true}' in data


def test_socket_forwards_desktop_path(tmp_path: Path):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    data = _request(sock_path, b"GET /app/fnmusic-ext/ HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
    upstream.shutdown()
    assert b"/app/fnmusic-ext/" in data


def test_host_file_requires_admin(tmp_path: Path):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    data = _request(sock_path, _post_host_file("/tmp/x.js", is_admin="false"))
    upstream.shutdown()
    assert b"403" in data.split(b"\r\n", 1)[0]
    assert "仅管理员".encode() in data


def test_host_file_validates_path_and_reads_content(tmp_path: Path):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)

    script = "/*\n * @name 测试\n */\nvar a = 1;\n"
    js = tmp_path / "source.js"
    js.write_text(script, encoding="utf-8")

    # 非法：相对路径 / .. / 非 .js / 不存在
    for bad in ("relative/x.js", "/tmp/../etc/passwd", str(tmp_path / "a.txt"), str(tmp_path / "nope.js")):
        data = _request(sock_path, _post_host_file(bad))
        assert b"400" in data.split(b"\r\n", 1)[0] or b"404" in data.split(b"\r\n", 1)[0], bad

    # 正常读取
    data = _request(sock_path, _post_host_file(str(js)))
    head, _, body = data.partition(b"\r\n\r\n")
    assert b"200" in head.split(b"\r\n", 1)[0]
    payload = json.loads(body.decode())
    assert payload["ok"] is True
    assert payload["script"] == script
    upstream.shutdown()


def test_host_file_only_post_intercepted(tmp_path: Path):
    """GET /api/host-file 不是代读端点，走正常转发。"""
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    data = _request(sock_path, b"GET /app/fnmusic-ext/api/host-file HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    upstream.shutdown()
    # 上游原样回显请求路径（未拦截）
    assert b"/app/fnmusic-ext/api/host-file" in data


# ------------------------------------------------------------------ fs-check ---

def _post_fs_check(path: str, is_admin: str = "true") -> bytes:
    body = json.dumps({"path": path}).encode()
    return (
        "POST /app/fnmusic-ext/api/fs-check HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"X-Trim-Isadmin: {is_admin}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode() + body


def _post_log_export(directory: str, is_admin: str = "true", uid: str = "1000") -> bytes:
    body = json.dumps({"directory": directory}).encode()
    return (
        "POST /app/fnmusic-ext/api/logs/export HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"X-Trim-Isadmin: {is_admin}\r\n"
        f"X-Trim-Userid: {uid}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode() + body


def _fs_check(sock_path: Path, path: str, is_admin: str = "true") -> "tuple[bytes, dict]":
    data = _request(sock_path, _post_fs_check(path, is_admin))
    head, _, body = data.partition(b"\r\n\r\n")
    return head.split(b"\r\n", 1)[0], (json.loads(body.decode()) if body else {})


def test_fs_check_requires_admin(tmp_path: Path):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    status, payload = _fs_check(sock_path, str(tmp_path), is_admin="false")
    upstream.shutdown()
    assert b"403" in status
    assert payload["ok"] is False
    assert "仅管理员" in payload["error"]


def test_fs_check_validates_path(tmp_path: Path):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    for bad in ("relative/x", "/tmp/../etc", "", "/tmp/a\x00b", "/tmp/a\x00b/sub", "/tmp/a\nb", "/tmp/a\rb"):
        status, payload = _fs_check(sock_path, bad)
        assert b"400" in status, bad
        assert payload["ok"] is False, bad
    upstream.shutdown()


def test_fs_check_existing_dir_writability(tmp_path: Path):
    """存在目录：root 之外的运行身份下可写目录 → True，只读目录 → False。"""
    if os.geteuid() == 0:
        pytest.skip("root 不受权限位约束，只读目录用例无意义")
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    status, payload = _fs_check(sock_path, str(tmp_path))
    assert b"200" in status
    assert payload == {"ok": True, "path": str(tmp_path), "exists": True, "writable": True}
    readonly = tmp_path / "ro"
    readonly.mkdir()
    readonly.chmod(0o500)
    try:
        status, payload = _fs_check(sock_path, str(readonly))
        assert b"200" in status
        assert payload["exists"] is True and payload["writable"] is False
    finally:
        readonly.chmod(0o700)
    upstream.shutdown()


def test_fs_check_missing_dir_probes_nearest_ancestor(tmp_path: Path):
    """目录不存在：用最近存在祖先的可写性代表"能否创建"，且不创建目录。"""
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    missing = tmp_path / "a" / "b" / "c"
    status, payload = _fs_check(sock_path, str(missing))
    upstream.shutdown()
    assert b"200" in status
    assert payload == {"ok": True, "path": str(missing), "exists": False, "writable": True}
    assert not missing.exists()  # 无副作用
    # 探测临时文件已自删
    assert not list(tmp_path.glob(".fnmusic-fscheck-*"))


@pytest.mark.parametrize("suffix", ["", "/sub", "/sub/deep"])
@pytest.mark.parametrize("kind", ["file", "file_link", "dangling_link"])
def test_fs_check_non_directory_blocks_creation(tmp_path: Path, suffix: str, kind: str):
    """目标或祖先不是目录时不可创建，不能跳过它去探测更上层目录。"""
    obstacle = tmp_path / "obstacle"
    if kind == "file":
        obstacle.write_text("unchanged")
    elif kind == "file_link":
        regular = tmp_path / "regular"
        regular.write_text("unchanged")
        obstacle.symlink_to(regular)
    else:
        obstacle.symlink_to(tmp_path / "missing")
    sock_path = _start_gateway(tmp_path, 1)  # 本地拦截不需要上游
    path = str(obstacle) + suffix
    status, payload = _fs_check(sock_path, path)
    assert b"200" in status
    assert payload == {"ok": True, "path": path, "exists": False, "writable": False}
    assert obstacle.is_symlink() if kind != "file" else obstacle.read_text() == "unchanged"
    assert not list(tmp_path.glob(".fnmusic-fscheck-*"))
    assert not (tmp_path / "missing").exists()


def test_fs_check_directory_symlink_allows_missing_child(tmp_path: Path):
    directory = tmp_path / "directory"
    directory.mkdir()
    link = tmp_path / "link"
    link.symlink_to(directory, target_is_directory=True)
    sock_path = _start_gateway(tmp_path, 1)
    path = str(link / "missing" / "child")
    status, payload = _fs_check(sock_path, path)
    assert b"200" in status
    assert payload == {"ok": True, "path": path, "exists": False, "writable": True}
    assert not list(directory.iterdir())


def test_fs_check_only_post_intercepted(tmp_path: Path):
    """GET /api/fs-check 不是校验端点，走正常转发。"""
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    data = _request(sock_path, b"GET /app/fnmusic-ext/api/fs-check HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    upstream.shutdown()
    assert b"/app/fnmusic-ext/api/fs-check" in data


class _ZipHandler(BaseHTTPRequestHandler):
    filename = "fnmusic-logs-20261010235959-aaaaaaaa.zip"
    valid = True
    status = 200

    def do_GET(self):  # noqa: N802
        if not self.valid:
            payload = b'{"ok":false}'
            self.send_response(self.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Disposition", f'attachment; filename="{self.filename}"')
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("proxy.log", "safe\n")
        payload = buffer.getvalue() if self.filename.endswith(".zip") else b"not-a-zip"
        self.send_response(self.status)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f'attachment; filename="{self.filename}"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        return


def test_log_export_requires_admin_and_identity(tmp_path: Path):
    sock = _start_gateway(tmp_path, 1)
    for headers, expected in (
        ({"admin": "false", "uid": "1000"}, "仅管理员".encode("utf-8")),
        ({"admin": "true", "uid": ""}, "有效的飞牛用户身份".encode("utf-8")),
        ({"admin": "true", "uid": "0"}, "有效的飞牛用户身份".encode("utf-8")),
        ({"admin": "true", "uid": "abc"}, "有效的飞牛用户身份".encode("utf-8")),
    ):
        raw = _post_log_export("/vol1/music", is_admin=headers["admin"], uid=headers["uid"])
        data = _request(sock, raw)
        assert data.startswith(b"HTTP/1.1 403"), data
        assert expected in data


def test_log_export_validates_storage_directory(tmp_path: Path):
    sock = _start_gateway(tmp_path, 1)
    for directory in ("relative", "/tmp/export", "/vol1/../vol1", "/vol1/missing",
                      "/vol1/a\nb"):
        data = _request(sock, _post_log_export(directory))
        assert data.startswith(b"HTTP/1.1 400"), directory
        assert "存储卷目录".encode("utf-8") in data


def test_log_export_streams_zip_as_gateway_user(tmp_path: Path, monkeypatch):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _ZipHandler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    export_dir = tmp_path / "nas-export"
    export_dir.mkdir()

    class Account:
        pw_gid = 1000

    class Pwd:
        @staticmethod
        def getpwuid(uid):
            assert uid == 1000
            return Account()

    monkeypatch.setattr(_MOD, "pwd", Pwd)
    monkeypatch.setattr(_MOD, "_valid_log_export_directory",
                        lambda path: export_dir if path == "/vol1/music" else None)

    calls = []

    def write_as_user(uid, target, response, first_chunk):
        calls.append((uid, target, response.read()))
        payload = first_chunk + calls[0][2]
        spec = importlib.util.spec_from_file_location(
            "log_export_writer", Path(__file__).resolve().parents[1] / "log_export_writer.py")
        writer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(writer)
        writer.write_archive(io.BytesIO(payload), target)

    monkeypatch.setattr(_MOD, "_run_log_writer", write_as_user)
    try:
        data = _request(sock_path, _post_log_export("/vol1/music"), timeout=5)
    finally:
        upstream.shutdown()
        upstream.server_close()
    head, _, body = data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200"), data
    payload = json.loads(body.decode())
    filename = "fnmusic-logs-20261010235959-aaaaaaaa.zip"
    assert payload == {"ok": True, "filename": filename, "path": str(export_dir / filename)}
    assert calls[0][0] == 1000
    with zipfile.ZipFile(export_dir / filename) as archive:
        assert archive.read("proxy.log") == b"safe\n"


def test_log_export_rejects_invalid_upstream_archive(tmp_path: Path, monkeypatch):
    export_dir = tmp_path / "nas-export"
    export_dir.mkdir()
    monkeypatch.setattr(_MOD, "_valid_log_export_directory", lambda path: export_dir)
    cases = [
        ("bad-name.zip", True, 200, "日志包响应无效".encode("utf-8")),
        ("fnmusic-logs-20261010235959-aaaaaaaa.zip", False, 200, "不是标准 ZIP".encode("utf-8")),
    ]
    for case_index, (filename, valid, status, expected) in enumerate(cases):
        attributes = {"filename": filename, "valid": valid, "status": status}
        handler = type("DynamicZipHandler", (_ZipHandler,), attributes)
        upstream = _TestHTTPServer(("127.0.0.1", 0), handler)
        port = upstream.server_address[1]
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        case_dir = tmp_path / f"invalid-case-{case_index}"
        case_dir.mkdir()
        sock_path = _start_gateway(case_dir, port)
        try:
            data = _request(sock_path, _post_log_export("/vol1/music"), timeout=5)
        finally:
            upstream.shutdown()
            upstream.server_close()
        assert data.startswith(b"HTTP/1.1 502"), data
        assert expected in data


def test_log_export_only_post_intercepted(tmp_path: Path):
    upstream = _TestHTTPServer(("127.0.0.1", 0), _Handler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    data = _request(sock_path, b"GET /app/fnmusic-ext/api/logs/export HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    upstream.shutdown()
    assert b"/app/fnmusic-ext/api/logs/export" in data


def _maintenance_request(method="POST", path="/api/maintenance/cleanup",
                         body=b'{"confirm_beta":true}', admin="true", extra=b""):
    return (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n"
            f"X-Trim-Isadmin: {admin}\r\nContent-Length: {len(body)}\r\n".encode()
            + extra + b"\r\n" + body)


@pytest.mark.parametrize("admin", ["false", "", "1"])
@pytest.mark.parametrize("path", [
    "/api/maintenance/cleanup", "/api/maintenance/music-users",
    "/api/maintenance/playback-cache/clear",
])
def test_maintenance_requires_admin(tmp_path, admin, path):
    sock = _start_gateway(tmp_path, 1)
    data = _request(sock, _maintenance_request(admin=admin, path=path))
    assert data.startswith(b"HTTP/1.1 403")


@pytest.mark.parametrize("body", [b'{}', b'{"confirm_beta":false}', b'{"confirm_beta":1}',
                                   b'{"confirm_beta":true,"path":"/tmp"}', b'[]', b'null'])
def test_maintenance_requires_only_explicit_confirmation(tmp_path, body):
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request(body=body)).startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("body", [
    b'{}', b'{"confirm":false}', b'{"confirm":1}', b'{"confirm":true,"path":"/tmp"}',
    b'[]', b'null',
])
def test_playback_cache_clear_requires_only_explicit_confirmation(tmp_path, body):
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request(
        path="/api/maintenance/playback-cache/clear", body=body)).startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("layout", [[], {}, None, 1, "../escape"])
def test_organize_invalid_layout_is_rejected_before_socket(tmp_path, layout):
    sock = _start_gateway(tmp_path, 1)
    body = json.dumps({"confirm_beta": True, "root": "/music", "layout": layout}).encode()
    assert _request(sock, _maintenance_request(
        path="/api/maintenance/organize", body=body)).startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/maintenance/cleanup/" + "g" * 32),
    ("GET", "/api/maintenance/cleanup/" + "a" * 31),
    ("GET", "/api/maintenance/cleanup/" + "a" * 33),
    ("GET", "/api/maintenance/cleanup/" + "a" * 32 + "?path=/tmp"),
    ("DELETE", "/api/maintenance/cleanup"),
    ("POST", "/app/fnmusic-ext/api/maintenance/unknown"),
])
def test_unknown_maintenance_never_reaches_webui(tmp_path, method, path):
    # No upstream exists: only a local rejection can produce this HTTP response.
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request(method, path)).startswith(b"HTTP/1.1 404")


def test_maintenance_unreachable_is_503(tmp_path, monkeypatch):
    monkeypatch.setattr(_MOD, "MAINTENANCE_SOCKET", str(tmp_path / "absent.sock"))
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request()).startswith(b"HTTP/1.1 503")


@pytest.mark.parametrize("extra", [b"Transfer-Encoding: chunked\r\n", b"Content-Length: 1\r\n",
                                    b"X-Trim-Isadmin: false\r\n",
                                    b"Long: " + b"x" * 16384 + b"\r\n"])
def test_maintenance_rejects_bad_headers(tmp_path, extra):
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request(extra=extra)).startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("prefix", ["", "/app/fnmusic-ext"])
def test_maintenance_real_unix_delegation(tmp_path, monkeypatch, prefix):
    spec = importlib.util.spec_from_file_location(
        "maintenance_socket", Path(__file__).resolve().parents[1] / "maintenance_socket.py")
    maintenance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(maintenance)
    private_path = tmp_path / "maintenance.sock"
    monkeypatch.setattr(_MOD, "MAINTENANCE_SOCKET", str(private_path))
    gateway_path = _start_gateway(tmp_path, 1)

    async def run():
        calls = []
        job = "a" * 32

        async def callback(method, path, body):
            calls.append((method, path, body))
            if method == "POST":
                return 202, {"job_id": job, "state": "pending"}
            return 200, {"job_id": job, "state": "done", "deleted": 7}

        server = await maintenance.start(asyncio.get_running_loop(), callback, private_path)
        try:
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                path=prefix + "/api/maintenance/cleanup"))
            assert data.startswith(b"HTTP/1.1 202")
            assert json.loads(data.split(b"\r\n\r\n")[1]) == {"job_id": job, "state": "pending"}
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                "GET", prefix + "/api/maintenance/cleanup/" + job, b""))
            assert data.startswith(b"HTTP/1.1 200")
            assert json.loads(data.split(b"\r\n\r\n")[1]) == {"job_id": job, "state": "done", "deleted": 7}
            assert calls == [("POST", "/api/maintenance/cleanup", {"confirm_beta": True}),
                             ("GET", "/api/maintenance/cleanup/" + job, {})]
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                path=prefix + "/api/maintenance/playback-cache/clear",
                body=b'{"confirm":true}'))
            assert data.startswith(b"HTTP/1.1 202")
            assert calls[-1] == ("POST", "/api/maintenance/playback-cache/clear", {"confirm": True})
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                "GET", prefix + "/api/maintenance/playback-cache/clear/" + job, b""))
            assert data.startswith(b"HTTP/1.1 200")
            assert calls[-1] == ("GET", "/api/maintenance/playback-cache/clear/" + job, {})
            organize_body = json.dumps({
                "confirm_beta": True, "root": "/vol1/music", "layout": "artist"
            }).encode("utf-8")
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                path=prefix + "/api/maintenance/organize", body=organize_body))
            assert data.startswith(b"HTTP/1.1 202")
            assert calls[-1] == ("POST", "/api/maintenance/organize", {
                "confirm_beta": True, "root": "/vol1/music", "layout": "artist"})
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                "GET", prefix + "/api/maintenance/music-users", b""))
            assert data.startswith(b"HTTP/1.1 200")
            assert calls[-1] == ("GET", "/api/maintenance/music-users", {})
            data = await asyncio.to_thread(_request, gateway_path, _maintenance_request(
                "POST", prefix + "/api/maintenance/llm-test", b"{}"))
            assert data.startswith(b"HTTP/1.1 202")
            assert calls[-1] == ("POST", "/api/maintenance/llm-test", {})
        finally:
            await maintenance.stop(server)
    asyncio.run(run())


def test_maintenance_llm_test_gateway_security_and_timeout(tmp_path, monkeypatch):
    # issue #182：单次超时上限 180 秒，网关须等满完整结果
    assert _MOD.LLM_TEST_TIMEOUT >= 195
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request(
        "POST", "/api/maintenance/llm-test", b"{}", admin="false")).startswith(b"HTTP/1.1 403")
    assert _request(sock, _maintenance_request(
        "POST", "/api/maintenance/llm-test", b'{"api_key":"x"}')).startswith(b"HTTP/1.1 400")

    spec = importlib.util.spec_from_file_location(
        "maintenance_socket", Path(__file__).resolve().parents[1] / "maintenance_socket.py")
    maintenance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(maintenance)
    private_path = tmp_path / "m2.sock"
    monkeypatch.setattr(_MOD, "MAINTENANCE_SOCKET", str(private_path))

    async def run():
        async def callback(method, path, body):
            assert (method, path, body) == ("POST", "/api/maintenance/llm-test", {})
            return 200, {"ok": True, "stage": "ok", "elapsed_ms": 50}

        server = await maintenance.start(asyncio.get_running_loop(), callback, private_path)
        try:
            data = await asyncio.to_thread(_request, sock, _maintenance_request(
                "POST", "/app/fnmusic-ext/api/maintenance/llm-test", b"{}"))
            assert data.startswith(b"HTTP/1.1 200")
            assert json.loads(data.split(b"\r\n\r\n")[1])["ok"] is True
        finally:
            await maintenance.stop(server)

    asyncio.run(run())
