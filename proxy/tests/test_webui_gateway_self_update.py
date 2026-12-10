from __future__ import annotations

import http.client
import json
import socket
import threading
from unittest.mock import patch

import pytest

from proxy.webui_gateway import _self_update_target, handle_self_update
from proxy.self_update import TargetSnapshot, UpdateTargetError


def test_self_update_target_parsing():
    assert _self_update_target(b"GET /api/self-update HTTP/1.1\r\n") == ("GET", "/api/self-update")
    assert _self_update_target(b"GET /app/fnmusic-ext/api/self-update HTTP/1.1\r\n") == ("GET", "/api/self-update")
    assert _self_update_target(b"GET /api/self-update/target?tag=v2.12.0 HTTP/1.1\r\n") == ("GET", "/api/self-update/target?tag=v2.12.0")
    assert _self_update_target(b"POST /api/self-update HTTP/1.1\r\n") == ("POST", "/api/self-update")
    assert _self_update_target(b"GET /api/about HTTP/1.1\r\n") is None


def _call_gateway_handler(head_raw: bytes, method: str, target: str) -> tuple[int, dict]:
    client_sock, server_sock = socket.socketpair()
    t = threading.Thread(target=handle_self_update, args=(server_sock, head_raw, method, target), daemon=True)
    t.start()

    resp = http.client.HTTPResponse(client_sock)
    resp.begin()
    status = resp.status
    data = resp.read()
    t.join(timeout=2.0)
    client_sock.close()
    return status, json.loads(data)


def test_handle_self_update_requires_admin():
    head_raw = b"GET /api/self-update HTTP/1.1\r\nHost: localhost\r\n\r\n"
    status, body = _call_gateway_handler(head_raw, "GET", "/api/self-update")
    assert status == 403
    assert "仅管理员可执行更新" in body["error"]


def test_handle_self_update_get_status():
    head_raw = b"GET /api/self-update HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n\r\n"
    with patch("proxy.webui_gateway.get_active_job", return_value=None), \
         patch("proxy.webui_gateway.get_most_recent_job", return_value=None):
        status, body = _call_gateway_handler(head_raw, "GET", "/api/self-update")
        assert status == 200
        assert body["ok"] is True
        assert "capability" in body
        assert body["job"] is None


def test_handle_self_update_get_target_valid_and_invalid():
    head_invalid = b"GET /api/self-update/target?tag=bad tag HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n\r\n"
    status, body = _call_gateway_handler(head_invalid, "GET", "/api/self-update/target?tag=bad tag")
    assert status == 400

    head_valid = b"GET /api/self-update/target?tag=v2.12.0 HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n\r\n"
    mock_snap = TargetSnapshot(
        target_id="0123456789abcdef0123456789abcdef",
        tag="v2.12.0",
        formal_base="2.12.0",
        install_version="2.12.0-0",
        architecture="amd64",
        asset_name="fnmusic-ext-2.12.0-0.x86_64.fpk",
        download_url="https://example.com/fpk",
        sha256="abc",
        sha256_url="https://example.com/sha",
        source="gitee",
        size=1024,
        candidates=[],
        created_at=100.0,
        expires_at=700.0,
    )
    with patch("proxy.webui_gateway.resolve_target", return_value=mock_snap):
        status, body = _call_gateway_handler(head_valid, "GET", "/api/self-update/target?tag=v2.12.0")
        assert status == 200
        assert body["ok"] is True
        assert body["target"]["target_id"] == "0123456789abcdef0123456789abcdef"
    with patch("proxy.webui_gateway.resolve_target", return_value=None):
        status, body = _call_gateway_handler(head_valid, "GET", "/api/self-update/target?tag=v2.12.0")
        assert status == 404
        assert body["ok"] is False
        assert body["error_code"] == "RELEASE_UNAVAILABLE"


def _request(method: str, target: str, headers: bytes = b"", body: bytes = b""):
    head = (f"{method} {target} HTTP/1.1\r\nHost: localhost\r\n".encode()
            + headers + b"\r\n" + body)
    return _call_gateway_handler(head, method, target)


@pytest.mark.parametrize("error_code", [
    "RELEASE_UNAVAILABLE", "METADATA_NETWORK_ERROR", "INVALID_METADATA",
    "ASSET_NOT_FOUND", "CHECKSUM_UNAVAILABLE", "UNSUPPORTED_ARCH",
])
def test_target_structured_diagnostics(error_code):
    message = "无法解析正式版更新目标，请稍后重试"
    with patch("proxy.webui_gateway.resolve_target",
               side_effect=UpdateTargetError(error_code, message)):
        status, body = _request("GET", "/api/self-update/target?tag=v3.3.0",
                                b"X-Trim-Isadmin: true\r\n")
    assert status == 503
    assert body == {"ok": False, "error_code": error_code, "error": message}


@pytest.mark.parametrize("exception_type", [ValueError, RuntimeError, OSError])
def test_target_unexpected_errors_do_not_leak_urls_or_credentials(exception_type):
    sensitive = "https://user:password@example.com/file?token=secret"
    with patch("proxy.webui_gateway.resolve_target", side_effect=exception_type(sensitive)):
        status, body = _request("GET", "/api/self-update/target?tag=v3.3.0",
                                b"X-Trim-Isadmin: true\r\n")
    assert status == 503
    assert body["error_code"] == "RELEASE_UNAVAILABLE"
    assert "example.com" not in json.dumps(body)
    assert "password" not in json.dumps(body)
    assert "secret" not in json.dumps(body)


@pytest.mark.parametrize("query", [
    "", "tag=", "tag=v3.3.0a", "tag=3.3.0-2", "tag=v03.3.0",
    "tag=v3.3.0&tag=v3.2.3", "tag=v3.3.0&url=https://example.com/fpk",
])
def test_target_rejects_invalid_or_ambiguous_query_before_resolution(query):
    with patch("proxy.webui_gateway.resolve_target") as resolve:
        status, body = _request("GET", "/api/self-update/target?" + query,
                                b"X-Trim-Isadmin: true\r\n")
    assert status == 400
    assert body["error_code"] == "INVALID_TARGET"
    resolve.assert_not_called()


@pytest.mark.parametrize("method,target", [
    ("GET", "/api/self-update"),
    ("GET", "/api/self-update/target?tag=v3.3.0"),
    ("GET", "/api/self-update/jobs/" + "a" * 32),
    ("POST", "/api/self-update"),
])
@pytest.mark.parametrize("admin_header", [b"", b"X-Trim-Isadmin: false\r\n", b"X-Trim-Isadmin: 1\r\n"])
def test_all_update_endpoints_require_gateway_admin(method, target, admin_header):
    with patch("proxy.webui_gateway.resolve_target") as resolve, \
         patch("proxy.webui_gateway.start_update_job") as start, \
         patch("proxy.webui_gateway.get_capability") as capability, \
         patch("proxy.webui_gateway.get_job") as get_job:
        status, body = _request(method, target, admin_header)
    assert status == 403
    assert body["error_code"] == "ADMIN_REQUIRED"
    for operation in (resolve, start, capability, get_job):
        operation.assert_not_called()


@pytest.mark.parametrize("headers,body", [
    (b"Transfer-Encoding: chunked\r\n", b""),
    (b"Content-Length: 4097\r\n", b""),
    (b"Content-Length: -1\r\n", b""),
    (b"Content-Length: abc\r\n", b""),
    (b"Content-Length: 0\r\ncontent-length: 0\r\n", b""),
    (b"X-Trim-Isadmin: false\r\n", b""),
    (b"Bad Header: value\r\n", b""),
    (b"X-Large: " + b"a" * 16384 + b"\r\n", b""),
    (b"Content-Length: 1\r\n", b"x"),
    (b"Content-Length: 0\r\n", b"unexpected"),
])
def test_target_rejects_request_smuggling_and_bodies(headers, body):
    with patch("proxy.webui_gateway.resolve_target") as resolve:
        status, response = _request("GET", "/api/self-update/target?tag=v3.3.0",
                                    b"X-Trim-Isadmin: true\r\n" + headers, body)
    assert status == 400
    assert response["error_code"] == "INVALID_REQUEST"
    resolve.assert_not_called()


def test_status_preserves_unsupported_capability():
    capability = {"allowed": False, "native_upgrade": False,
                  "error_code": "DAEMON_UNAVAILABLE", "target_arch": "amd64"}
    with patch("proxy.webui_gateway.get_capability", return_value=capability) as get_capability, \
         patch("proxy.webui_gateway.get_active_job", return_value=None), \
         patch("proxy.webui_gateway.get_most_recent_job", return_value=None):
        status, body = _request("GET", "/api/self-update", b"X-Trim-Isadmin: true\r\n")
    assert status == 200
    assert body["capability"] == capability
    get_capability.assert_called_once_with()


def test_handle_self_update_post_validation_and_dispatch():
    payload_bad = json.dumps({"target_id": "short"}).encode()
    head_bad = (
        b"POST /api/self-update HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n"
        b"Content-Length: " + str(len(payload_bad)).encode() + b"\r\n\r\n" + payload_bad
    )
    status, body = _call_gateway_handler(head_bad, "POST", "/api/self-update")
    assert status == 400

    payload_good = json.dumps({"target_id": "0123456789abcdef0123456789abcdef", "confirm": True}).encode()
    head_good = (
        b"POST /api/self-update HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n"
        b"Content-Length: " + str(len(payload_good)).encode() + b"\r\n\r\n" + payload_good
    )
    with patch("proxy.webui_gateway.start_update_job", return_value=(202, {"ok": True, "job_id": "job123"})):
        status, body = _call_gateway_handler(head_good, "POST", "/api/self-update")
        assert status == 202
        assert body["ok"] is True
        assert body["job_id"] == "job123"


@pytest.mark.parametrize("error_code,status", [
    ("DAEMON_UNAVAILABLE", 501), ("UNSUPPORTED_ARCH", 501),
    ("TARGET_EXPIRED", 410), ("TARGET_INVALID", 400),
])
def test_post_preserves_backend_structured_errors(error_code, status):
    payload = json.dumps({"target_id": "a" * 32, "confirm": True}).encode()
    response = {"ok": False, "error_code": error_code, "error": "当前环境或目标不支持自动更新"}
    with patch("proxy.webui_gateway.start_update_job", return_value=(status, response)) as start:
        actual_status, body = _request(
            "POST", "/api/self-update",
            b"X-Trim-Isadmin: true\r\nContent-Length: " + str(len(payload)).encode() + b"\r\n",
            payload,
        )
    assert actual_status == status
    assert body == response
    start.assert_called_once_with("a" * 32)


@pytest.mark.parametrize("payload", [
    [], {"target_id": "a" * 32, "confirm": 1},
    {"target_id": "a" * 32, "confirm": True, "url": "https://example.com/fpk"},
    {"target_id": "a" * 32, "confirm": True, "command": "upgrade"},
])
def test_post_rejects_untrusted_fields_or_confirmation(payload):
    raw = json.dumps(payload).encode()
    with patch("proxy.webui_gateway.start_update_job") as start:
        status, body = _request(
            "POST", "/api/self-update",
            b"X-Trim-Isadmin: true\r\nContent-Length: " + str(len(raw)).encode() + b"\r\n", raw,
        )
    assert status == 400
    assert body["ok"] is False
    start.assert_not_called()


@pytest.mark.parametrize("target,declared_length", [
    ("/api/self-update?url=https://example.com/fpk", None),
    ("/api/self-update", 0),
])
def test_post_rejects_query_and_trailing_bytes(target, declared_length):
    raw = json.dumps({"target_id": "a" * 32, "confirm": True}).encode()
    length = len(raw) if declared_length is None else declared_length
    with patch("proxy.webui_gateway.start_update_job") as start:
        status, body = _request(
            "POST", target,
            b"X-Trim-Isadmin: true\r\nContent-Length: " + str(length).encode() + b"\r\n", raw,
        )
    assert status == 400
    assert body["error_code"] == "INVALID_REQUEST"
    start.assert_not_called()


def test_post_unexpected_error_does_not_expose_credentials():
    raw = json.dumps({"target_id": "a" * 32, "confirm": True}).encode()
    with patch("proxy.webui_gateway.start_update_job",
               side_effect=RuntimeError("https://user:password@example.com/?token=secret")):
        status, body = _request(
            "POST", "/api/self-update",
            b"X-Trim-Isadmin: true\r\nContent-Length: " + str(len(raw)).encode() + b"\r\n", raw,
        )
    assert status == 500
    assert body["error_code"] == "SELF_UPDATE_UNAVAILABLE"
    assert "password" not in json.dumps(body)
    assert "secret" not in json.dumps(body)


def test_encoded_update_namespace_is_reserved_but_not_executed():
    target = "/api/%73elf-update/target?tag=v3.3.0"
    assert _self_update_target(f"GET {target} HTTP/1.1\r\n".encode()) == ("GET", target)
    with patch("proxy.webui_gateway.resolve_target") as resolve:
        status, _ = _request("GET", target, b"X-Trim-Isadmin: true\r\n")
    assert status == 404
    resolve.assert_not_called()


def test_handle_self_update_job_status_and_unknown_path():
    head_job = b"GET /api/self-update/jobs/0123456789abcdef0123456789abcdef HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n\r\n"
    with patch("proxy.webui_gateway.get_job", return_value=None):
        status, body = _call_gateway_handler(head_job, "GET", "/api/self-update/jobs/0123456789abcdef0123456789abcdef")
        assert status == 404
        assert body["error"] == "任务不存在"

    head_unknown = b"GET /api/self-update/not-exist HTTP/1.1\r\nHost: localhost\r\nX-Trim-Isadmin: true\r\n\r\n"
    status, body = _call_gateway_handler(head_unknown, "GET", "/api/self-update/not-exist")
    assert status == 404
    assert body["error"] == "未知自更新接口"


def test_gateway_bootstraps_repo_root_in_script_mode(tmp_path):
    """systemd 以脚本方式拉起 webui_gateway.py（fnmusic-ext.service
    ExecStartPost：python3 .../proxy/webui_gateway.py），sys.path[0] 是
    proxy/ 自身、不含仓库根。回归：顶层 ``from proxy.self_update import``
    必须自举仓库根，否则首次安装后服务启动即 ModuleNotFoundError
    （2026-11-16 NAS 实机安装 3.0.0-1 实测崩溃路径）。"""
    import runpy
    import subprocess
    import sys
    from pathlib import Path

    gateway = Path(__file__).resolve().parent.parent / "webui_gateway.py"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy, sys; runpy.run_path(sys.argv[1], run_name='bootstrap_check')",
            str(gateway),
        ],
        cwd=str(gateway.parent),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, (
        f"脚本方式加载 webui_gateway.py 失败（sys.path 无仓库根）:\n{proc.stderr}"
    )
