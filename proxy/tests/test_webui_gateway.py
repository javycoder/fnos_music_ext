"""桌面网关 socket 把 HTTP 原样转到 WebUI 端口；/api/host-file、/api/fs-check 由网关本地处理。"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import socket
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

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


def _loopback_policy() -> "tuple[frozenset[int], int]":
    """Test peers connect from this interpreter, so its own uid must be allowed."""
    return frozenset({getattr(os, "geteuid", lambda: 0)()}), 0o600


def _start_gateway(tmp_path: Path, port: int) -> Path:
    sock_path = tmp_path / "fnmusic-ext.sock"
    errors = []

    def _run():
        try:
            serve(sock_path, ("127.0.0.1", port), policy=_loopback_policy())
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


def test_probe_dir_writable_preserves_preexisting_name_collision(tmp_path: Path, monkeypatch):
    fixed_uuid = type("FixedUUID", (), {"hex": "0123456789abcdef"})()
    monkeypatch.setattr(_MOD.os, "getpid", lambda: 4242)
    monkeypatch.setattr(_MOD.uuid, "uuid4", lambda: fixed_uuid)
    probe = tmp_path / ".fnmusic-fscheck-4242-01234567"
    probe.write_bytes(b"pre-existing data")

    assert _MOD._probe_dir_writable(str(tmp_path)) is False
    assert probe.read_bytes() == b"pre-existing data"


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
@pytest.mark.parametrize("path", ["/api/maintenance/cleanup", "/api/maintenance/music-users"])
def test_maintenance_requires_admin(tmp_path, admin, path):
    sock = _start_gateway(tmp_path, 1)
    data = _request(sock, _maintenance_request(admin=admin, path=path))
    assert data.startswith(b"HTTP/1.1 403")


@pytest.mark.parametrize("body", [b'{}', b'{"confirm_beta":false}', b'{"confirm_beta":1}',
                                   b'{"confirm_beta":true,"path":"/tmp"}', b'[]', b'null'])
def test_maintenance_requires_only_explicit_confirmation(tmp_path, body):
    sock = _start_gateway(tmp_path, 1)
    assert _request(sock, _maintenance_request(body=body)).startswith(b"HTTP/1.1 400")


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
        finally:
            await maintenance.stop(server)
    asyncio.run(run())


@pytest.mark.parametrize(
    ("content_length", "transfer_encoding", "admin", "expected", "expected_auth_checks"),
    [
        ("64", "chunked", "true", b"HTTP/1.1 400", 0),
        (None, "chunked", "true", b"HTTP/1.1 400", 0),
        ("invalid", None, "true", b"HTTP/1.1 400", 0),
        (str(_MOD.MAINTENANCE_MAX_BODY + 1), None, "true", b"HTTP/1.1 400", 0),
        ("64", None, "false", b"HTTP/1.1 403", 1),
    ],
)
def test_maintenance_rejects_before_body_or_backend_io(
    monkeypatch, content_length, transfer_encoding, admin, expected,
    expected_auth_checks,
):
    class Client:
        def __init__(self):
            self.responses = []
            self.recv_calls = 0
            self.closed = False

        def settimeout(self, _timeout):
            pass

        def sendall(self, data):
            self.responses.append(data)

        def recv(self, _size):
            self.recv_calls += 1
            raise AssertionError("rejected requests must not read a request body")

        def close(self):
            self.closed = True

    client = Client()
    auth_checks = []
    backend_calls = []
    check_admin = _MOD._admin_claim_from_raw_head

    def tracked_admin_check(head):
        auth_checks.append(True)
        return check_admin(head)

    def backend_socket(*_args, **_kwargs):
        backend_calls.append(True)
        raise AssertionError("rejected requests must not create a backend socket")

    monkeypatch.setattr(_MOD, "_admin_claim_from_raw_head", tracked_admin_check)
    monkeypatch.setattr(_MOD.socket, "socket", backend_socket)
    headers = [
        "POST /api/maintenance/cleanup HTTP/1.1",
        "Host: localhost",
        f"X-Trim-Isadmin: {admin}",
    ]
    if content_length is not None:
        headers.append(f"Content-Length: {content_length}")
    if transfer_encoding is not None:
        headers.append(f"Transfer-Encoding: {transfer_encoding}")
    # Keep any declared positive Content-Length, but intentionally provide only
    # the head. A rejected request must not attempt to read a missing body.
    raw = "\r\n".join(headers).encode("ascii") + b"\r\n\r\n"

    _MOD.handle_maintenance(client, raw, "POST", "/api/maintenance/cleanup")

    assert client.responses[0].startswith(expected)
    assert client.recv_calls == 0
    assert len(auth_checks) == expected_auth_checks
    assert backend_calls == []
    assert client.closed



# --------------------------------- trusted ingress (G0-FNMEXT) ---
#
# These checks drive the already-read-head path in-memory so they run on every
# platform; the real AF_UNIX kernel boundary lives in
# test_gateway_channel_linux.py.


class _HeadClient:
    """In-memory client that supplies one already-read head and nothing else."""

    def __init__(self, raw: bytes):
        self._chunks = [raw]
        self.data = b""
        self.closed = False
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def recv(self, _size):
        if self._chunks:
            return self._chunks.pop(0)
        return b""

    def sendall(self, data):
        self.data += data

    def close(self):
        self.closed = True


class _SilentThread:
    def __init__(self, *, target, args, daemon):
        self.target = target
        self.args = args

    def start(self):
        pass

    def join(self):
        pass


def _dispatch_raw(monkeypatch, raw: bytes, *, engine=None):
    upstream_calls = []

    def forbidden_connect(*_args, **_kwargs):
        upstream_calls.append(True)
        raise AssertionError("rejected request must not open an upstream socket")

    monkeypatch.setattr(_MOD.socket, "create_connection", forbidden_connect)
    if engine is not None:
        monkeypatch.setattr(_MOD, "manual_save_route", engine)
    client = _HeadClient(raw)
    _MOD._handle(client, ("127.0.0.1", 1))
    return client, upstream_calls


_FRAMING_CASES = [
    pytest.param(b"Content-Length: 1\r\nContent-Length: 1\r\n",
                 "invalid_framing", id="duplicate-content-length"),
    pytest.param(b"Content-Length: 5\r\nTransfer-Encoding: chunked\r\n",
                 "invalid_framing", id="content-length-transfer-encoding"),
    pytest.param(b"Content-Length: abc\r\n", "invalid_framing",
                 id="invalid-content-length"),
    pytest.param(b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n",
                 "invalid_framing", id="duplicate-transfer-encoding"),
    pytest.param(b"Bad Header: x\r\n", "invalid_framing", id="invalid-header-name"),
    pytest.param(b"X-Big: " + b"x" * 70000 + b"\r\n", "invalid_framing",
                 id="header-bytes-limit"),
    pytest.param(b"".join(b"X-H%d: v\r\n" % index for index in range(130)),
                 "invalid_framing", id="too-many-headers"),
    pytest.param(b"X-Trim-Isadmin: true\r\nX-Trim-Isadmin: true\r\n",
                 "invalid_identity_claim", id="duplicate-admin-claim"),
]


class _StatusEngine:
    def __init__(self):
        self.calls = 0

    def status(self):
        self.calls += 1
        return {"ok": True, "data": {}}


@pytest.mark.parametrize(("extra_headers", "expected_code"), _FRAMING_CASES)
def test_ambiguous_forwarded_head_is_rejected_before_upstream(
    monkeypatch, extra_headers, expected_code,
):
    raw = (
        b"GET /app/fnmusic-ext/ HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"X-Trim-Isadmin: true\r\n"
        b"X-Trim-Userid: 1000\r\n"
        + extra_headers
        + b"Connection: close\r\n\r\n"
    )
    client, upstream_calls = _dispatch_raw(monkeypatch, raw)
    head, _, body = client.data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 400")
    payload = json.loads(body.decode("utf-8"))
    assert payload["code"] == expected_code
    assert payload["ok"] is False
    assert upstream_calls == []
    assert client.closed is True


@pytest.mark.parametrize(
    "extra_headers",
    [
        b"Content-Length: 1\r\nContent-Length: 1\r\n",
        b"X-Trim-Isadmin: true\r\nX-Trim-Isadmin: true\r\n",
        b"X-Trim-Isadmin: TRUE\r\n",
    ],
)
def test_manual_save_ambiguous_head_is_rejected_before_engine(
    monkeypatch, extra_headers,
):
    engine = _StatusEngine()
    raw = (
        b"GET " + _MOD.MANUAL_SAVE_STATUS_PATHS[0].encode() + b" HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"X-Trim-Isadmin: true\r\n"
        b"X-Trim-Userid: 1000\r\n"
        b"x-fnmusic-save: 1\r\n"
        + extra_headers
        + b"Connection: close\r\n\r\n"
    )
    client, upstream_calls = _dispatch_raw(monkeypatch, raw, engine=engine)
    head, _, body = client.data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 400")
    payload = json.loads(body.decode("utf-8"))
    assert payload["code"] == "invalid_request"
    assert upstream_calls == []
    assert engine.calls == 0
    assert client.closed is True


def test_local_host_file_route_keeps_its_documented_403_for_ambiguous_claims(
    monkeypatch,
):
    raw = (
        b"POST /app/fnmusic-ext/api/host-file HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"X-Trim-Isadmin: true\r\n"
        b"X-Trim-Isadmin: false\r\n"
        b"Content-Length: 2\r\n"
        b"Connection: close\r\n\r\n{}"
    )

    def forbidden(*_args, **_kwargs):
        pytest.fail("rejected host-file request must not read a body")

    monkeypatch.setattr(_MOD, "_read_full_body", forbidden)
    client, upstream_calls = _dispatch_raw(monkeypatch, raw)
    head, _, body = client.data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 403")
    assert "仅管理员".encode("utf-8") in body
    assert upstream_calls == []
    assert client.closed is True


def test_ordinary_duplicate_non_identity_header_still_forwards(monkeypatch):
    raw = (
        b"GET /app/fnmusic-ext/ HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"X-Note: first\r\n"
        b"X-Note: second\r\n"
        b"\r\n"
    )
    remote = SimpleNamespace(settimeout=lambda _timeout: None,
                             close=lambda: None)
    connected = []

    def fake_connect(*args, **kwargs):
        connected.append((args, kwargs))
        return remote

    monkeypatch.setattr(_MOD.socket, "create_connection", fake_connect)
    monkeypatch.setattr(_MOD.threading, "Thread", _SilentThread)
    client = _HeadClient(raw)
    _MOD._handle(client, ("127.0.0.1", 1))
    assert connected
    assert client.closed is True


def test_channel_policy_defaults_to_root_only(monkeypatch):
    monkeypatch.delenv(_MOD.GATEWAY_PEER_ALLOW_ENV, raising=False)
    monkeypatch.delenv(_MOD.GATEWAY_SOCKET_MODE_ENV, raising=False)
    assert _MOD._channel_policy() == (frozenset({0}), 0o600)


def test_channel_policy_derives_the_shared_default_mode(monkeypatch):
    monkeypatch.setenv(_MOD.GATEWAY_PEER_ALLOW_ENV, "0,33")
    monkeypatch.delenv(_MOD.GATEWAY_SOCKET_MODE_ENV, raising=False)
    assert _MOD._channel_policy() == (frozenset({0, 33}), 0o660)


@pytest.mark.parametrize(
    ("name", "value", "expected_code"),
    [
        (_MOD.GATEWAY_PEER_ALLOW_ENV, "abc", "peer_allow_invalid"),
        (_MOD.GATEWAY_PEER_ALLOW_ENV, " 0 ", "peer_allow_invalid"),
        (_MOD.GATEWAY_SOCKET_MODE_ENV, "0666", "socket_mode_invalid"),
        (_MOD.GATEWAY_SOCKET_MODE_ENV, "0777", "socket_mode_invalid"),
    ],
)
def test_invalid_channel_policy_refuses_startup_with_a_fixed_code(
    monkeypatch, capsys, name, value, expected_code,
):
    monkeypatch.delenv(_MOD.GATEWAY_PEER_ALLOW_ENV, raising=False)
    monkeypatch.delenv(_MOD.GATEWAY_SOCKET_MODE_ENV, raising=False)
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as raised:
        _MOD._policy_or_exit()
    assert raised.value.code == 2
    assert expected_code in capsys.readouterr().err


def test_channel_rejection_log_is_throttled_and_fixed(monkeypatch, capsys):
    monkeypatch.setattr(_MOD, "_channel_reject_log_state", {})
    first = _MOD._log_channel_rejection("peer_uid_not_allowed")
    second = _MOD._log_channel_rejection("peer_uid_not_allowed")
    _MOD._log_channel_rejection(
        "peer_credentials_unsupported",
        SimpleNamespace(pid=42, uid=0, gid=0),
    )
    err = capsys.readouterr().err
    assert first is None and second is None
    assert err.count("code=peer_uid_not_allowed") == 1
    assert err.count("code=peer_credentials_unsupported") == 1
    assert "pid=42" in err and "uid=0" in err
    assert "Host:" not in err and "Cookie" not in err


class _CloseableClient:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _peer(uid: int):
    return _MOD.gateway_identity.PeerCredentialsMetadata(
        pid=123, uid=uid, gid=uid)


def test_admit_peer_accepts_an_allowed_uid(monkeypatch):
    peer = _peer(0)
    monkeypatch.setattr(
        _MOD.gateway_identity, "read_peer_credentials", lambda _sock: peer)
    client = _CloseableClient()
    assert _MOD._admit_peer(client, frozenset({0})) is True
    assert client.closed is False


def test_admit_peer_rejects_an_unlisted_uid(monkeypatch, capsys):
    monkeypatch.setattr(_MOD, "_channel_reject_log_state", {})
    peer = _peer(1000)
    monkeypatch.setattr(
        _MOD.gateway_identity, "read_peer_credentials", lambda _sock: peer)
    client = _CloseableClient()
    assert _MOD._admit_peer(client, frozenset({0})) is False
    assert client.closed is True
    err = capsys.readouterr().err
    assert "code=peer_uid_not_allowed" in err
    assert "uid=1000" in err


def test_admit_peer_maps_unsupported_credentials_to_the_documented_code(
    monkeypatch, capsys,
):
    monkeypatch.setattr(_MOD, "_channel_reject_log_state", {})

    def unsupported(_sock):
        raise _MOD.gateway_identity.PeerCredentialsError("UNSUPPORTED_PLATFORM")

    monkeypatch.setattr(
        _MOD.gateway_identity, "read_peer_credentials", unsupported)
    client = _CloseableClient()
    assert _MOD._admit_peer(client, frozenset({0})) is False
    assert client.closed is True
    assert "code=peer_credentials_unsupported" in capsys.readouterr().err


def test_admit_peer_maps_malformed_credentials_to_the_documented_code(
    monkeypatch, capsys,
):
    monkeypatch.setattr(_MOD, "_channel_reject_log_state", {})

    def malformed(_sock):
        raise _MOD.gateway_identity.PeerCredentialsError(
            "INVALID_PEER_CREDENTIALS_PAYLOAD")

    monkeypatch.setattr(
        _MOD.gateway_identity, "read_peer_credentials", malformed)
    client = _CloseableClient()
    assert _MOD._admit_peer(client, frozenset({0})) is False
    assert client.closed is True
    assert "code=peer_credentials_invalid" in capsys.readouterr().err


def test_serve_reasserts_the_policy_socket_mode(monkeypatch, tmp_path):
    events = []

    class FakeServer:
        def bind(self, _path):
            events.append("bind")

        def listen(self, _backlog):
            events.append("listen")

        def accept(self):
            raise KeyboardInterrupt

        def close(self):
            events.append("server-close")

    monkeypatch.setattr(_MOD.socket, "socket", lambda *_a, **_k: FakeServer())
    monkeypatch.setattr(_MOD.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(_MOD.socket, "SOCK_STREAM", 1, raising=False)
    monkeypatch.setattr(_MOD.os, "chmod", lambda _path, mode: events.append(mode))
    sock_path = tmp_path / "unused.sock"
    with pytest.raises(KeyboardInterrupt):
        _MOD.serve(sock_path, policy=(frozenset({0}), 0o600))
    assert events == ["bind", 0o600, "listen", "server-close"]


def test_gateway_log_writes_fixed_line_and_never_raises(tmp_path, monkeypatch):
    """网关持久日志：固定文案落盘、自动建目录、不可写路径绝不抛异常。"""
    log_path = tmp_path / "gateway.log"
    monkeypatch.setenv(_MOD.GATEWAY_LOG_ENV, str(log_path))
    monkeypatch.setattr(_MOD, "_gateway_log_disabled", False)

    _MOD.gateway_log("dispatch manual-save op=status path=/app/fnmusic-ext/api/manual-save/status")
    text = log_path.read_text(encoding="utf-8")
    assert "manual-save op=status" in text
    assert "pid=" in text

    nested = tmp_path / "a" / "b" / "gateway.log"
    monkeypatch.setenv(_MOD.GATEWAY_LOG_ENV, str(nested))
    _MOD.gateway_log("gateway-start sock=/tmp/x")
    assert nested.exists()

    monkeypatch.setenv(_MOD.GATEWAY_LOG_ENV, "/proc/definitely/not/writable/gw.log")
    monkeypatch.setattr(_MOD, "_gateway_log_disabled", False)
    _MOD.gateway_log("must-not-raise")


def test_gateway_log_path_never_contains_query_or_user_data():
    head = b"GET /app/fnmusic-ext/api/manual-save/search?keyword=secret HTTP/1.1\r\nHost: x\r\n\r\n"
    assert _MOD._log_path_only(head) == "/app/fnmusic-ext/api/manual-save/search"
    assert _MOD._log_path_only(b"") == ""


def test_force_connection_close_rewrites_keepalive_and_keeps_upgrade():
    keepalive = (
        b"PUT /app/fnmusic-ext/api/config HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Connection: keep-alive\r\n"
        b"Proxy-Connection: keep-alive\r\n"
        b"Content-Length: 2\r\n"
        b"\r\n{}"
    )
    rewritten = _MOD._force_connection_close(keepalive)
    head, _, body = rewritten.partition(b"\r\n\r\n")
    assert body == b"{}"
    assert b"Connection: keep-alive" not in head
    assert b"Proxy-Connection" not in head
    assert b"Connection: close" in head

    implicit = b"GET /app/fnmusic-ext/ HTTP/1.1\r\nHost: localhost\r\n\r\n"
    assert b"Connection: close\r\n\r\n" in _MOD._force_connection_close(implicit)

    ws = (
        b"GET /app/fnmusic-ext/ws HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Connection: keep-alive, Upgrade\r\n"
        b"Upgrade: websocket\r\n\r\n"
    )
    assert _MOD._force_connection_close(ws) == ws


def test_socket_forces_connection_close_for_http11_keepalive(tmp_path: Path):
    seen_connections = []

    class _KeepAliveHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            seen_connections.append(self.headers.get("Connection"))
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    upstream = _TestHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    port = upstream.server_address[1]
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    sock_path = _start_gateway(tmp_path, port)
    try:
        # 不带 Connection: close 且显式发 keep-alive，服务端若不关闭会在 recv 超时
        raw = b"GET /app/fnmusic-ext/api/config HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n"
        data = _request(sock_path, raw, timeout=1.5)
    finally:
        upstream.shutdown()
    assert seen_connections == ["close"]
    assert b"200" in data.split(b"\r\n", 1)[0]
    assert data.endswith(b"ok")

