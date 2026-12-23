"""Administrator scan login stays in memory and rejects non-admin accounts."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from proxy.scan_auth import ScanAdminSession, ScanAuthError, authx_header


def test_authx_header_names_only():
    header = authx_header("/music/api/v1/shared-library/scan", "{}")
    assert header.startswith("nonce=")
    assert "timestamp=" in header and "sign=" in header


def _client(role: str, calls: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/password-login"):
            assert b"secret-value" in request.content
            return httpx.Response(200, json={"code": 0, "data": {"userToken": "memory-token"}})
        if request.url.path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "data": {"user": {"role": role}}})
        return httpx.Response(404, json={"code": 404})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:5666")


def test_admin_session_caches_token_and_hides_it_from_errors():
    calls: list[str] = []
    session = ScanAdminSession(_client("admin", calls))
    conf = {"scan_admin_username": "admin", "scan_admin_password": "secret-value", "scan_admin_device_id": ""}

    async def run():
        first = await session.headers(conf)
        second = await session.headers(conf)
        return first, second

    first, second = asyncio.run(run())
    assert first == second
    assert first["cookie"] == "music-token=memory-token"
    assert calls.count("/music/api/v1/user/password-login") == 1
    assert "secret-value" not in str(first)


def test_non_admin_cannot_scan():
    session = ScanAdminSession(_client("user", []))
    conf = {"scan_admin_username": "plain", "scan_admin_password": "secret-value", "scan_admin_device_id": "device"}
    with pytest.raises(ScanAuthError) as caught:
        asyncio.run(session.verify(conf))
    assert caught.value.code == "not_admin"
    assert "secret-value" not in str(caught.value)


# === issue #180：登录被拒时区分 HTTP 状态与官方业务码 ===
_CONF = {"scan_admin_username": "admin", "scan_admin_password": "secret-value", "scan_admin_device_id": ""}


def _rejected_login(status: int, payload) -> ScanAdminSession:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/password-login")
        return httpx.Response(status, json=payload)

    return ScanAdminSession(
        httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:5666"))


def test_login_rejected_by_http_status_reports_status_not_body():
    session = _rejected_login(401, {"code": 401, "msg": "secret-value body-not-echoed"})
    with pytest.raises(ScanAuthError) as caught:
        asyncio.run(session.headers(_CONF))
    assert caught.value.code == "login_rejected"
    assert caught.value.detail == "HTTP 401"
    assert caught.value.describe() == "login_rejected（HTTP 401）"
    # 被拒后不缓存令牌，错误信息里没有凭据与原始响应体
    assert session._token == ""
    assert "secret-value" not in caught.value.describe()
    assert "body-not-echoed" not in caught.value.describe()


@pytest.mark.parametrize("payload, detail", [
    ({"code": 40001, "msg": "用户名或密码错误"}, "code=40001 用户名或密码错误"),
    ({"code": 500}, "code=500"),
    ("not-an-object", "响应不是 JSON 对象"),
    # 提示压成单行并截断
    ({"code": 500, "msg": "bad\n\r\t password\r\n" + "x" * 100}, "code=500 " + ("bad password " + "x" * 100)[:80]),
])
def test_login_rejected_by_business_code_reports_code_and_message(payload, detail):
    session = _rejected_login(200, payload)
    with pytest.raises(ScanAuthError) as caught:
        asyncio.run(session.verify(_CONF))
    assert caught.value.code == "login_rejected"
    assert caught.value.detail == detail
    assert "secret-value" not in caught.value.describe()


def test_verify_rejected_reports_detail():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/password-login"):
            return httpx.Response(200, json={"code": 0, "data": {"userToken": "memory-token"}})
        return httpx.Response(403, json={"code": 403, "msg": "forbidden"})

    session = ScanAdminSession(
        httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:5666"))
    with pytest.raises(ScanAuthError) as caught:
        asyncio.run(session.verify(_CONF))
    assert caught.value.code == "verify_rejected"
    assert caught.value.describe() == "verify_rejected（HTTP 403）"
