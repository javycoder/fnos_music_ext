"""Tests for music-token authenticated manual-save bridge (/music/api/v1/_ext/manual-save/*)."""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from proxy import app as proxy_app


def _make_mock_upstream(user_me_status: int = 200, user_me_body: dict | None = None):
    seen_upstream_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_upstream_headers.append(dict(request.headers))
        assert request.url.path == "/music/api/v1/user/me"
        return httpx.Response(
            status_code=user_me_status,
            json=user_me_body if user_me_body is not None else {},
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://unix")
    return client, seen_upstream_headers


def _make_mock_gateway(status_code: int = 200, payload: dict | None = None):
    calls: list[SimpleNamespace] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            SimpleNamespace(
                method=request.method,
                url=str(request.url),
                path=request.url.path,
                query=request.url.query.decode("utf-8"),
                headers=dict(request.headers),
                body=request.content,
            )
        )
        return httpx.Response(
            status_code=status_code,
            json=payload if payload is not None else {"ok": True, "code": "ok", "message": "", "data": {}},
        )

    def builder(timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="http://gateway",
            timeout=timeout_s,
        )

    return builder, calls


@pytest.fixture()
def bridge_client(monkeypatch):
    def _configure(
        *,
        user_me_status: int = 200,
        user_me_body: dict | None = None,
        gw_status: int = 200,
        gw_payload: dict | None = None,
        gw_missing: bool = False,
    ):
        upstream_client, seen_upstream_headers = _make_mock_upstream(user_me_status, user_me_body)
        monkeypatch.setattr(proxy_app, "get_upstream_client", lambda _app: upstream_client)

        gw_builder, gw_calls = _make_mock_gateway(gw_status, gw_payload)
        if gw_missing:
            monkeypatch.setattr(proxy_app, "_build_gateway_client", lambda _timeout: None)
        else:
            monkeypatch.setattr(proxy_app, "_build_gateway_client", gw_builder)

        return TestClient(proxy_app.app), seen_upstream_headers, gw_calls

    return _configure


def test_bridge_forwards_verified_admin_identity_and_strips_client_spoof_headers(bridge_client, monkeypatch):
    monkeypatch.setenv("FNMUSIC_BRIDGE_TOKEN", "b" * 64)
    client, seen_upstream_headers, gw_calls = bridge_client(
        user_me_status=200,
        user_me_body={
            "code": 0,
            "msg": "",
            "data": {
                "guid": "64972aed1d8343d385e7f84439d6ebf1",
                "name": "kurumi",
                "role": "admin",
                "trimNasUserId": "1000",
                "trimNasUsername": "kurumi",
                "isBanned": False,
            },
        },
        gw_payload={"ok": True, "code": "ok", "message": "", "data": {"enabled": True}},
    )

    resp = client.get(
        "/music/api/v1/_ext/manual-save/status",
        headers={
            "cookie": "music-token=abc123",
            "x-fnmusic-save": "1",
            "x-trim-isadmin": "false",
            "x-trim-userid": "9999",
            "x-trim-username": "attacker",
            "x-fnmusic-bridge-token": "spoof",
        },
    )

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert len(seen_upstream_headers) == 1
    assert seen_upstream_headers[0].get("cookie") == "music-token=abc123"
    assert "x-trim-userid" not in seen_upstream_headers[0]
    assert "x-trim-isadmin" not in seen_upstream_headers[0]

    assert len(gw_calls) == 1
    assert gw_calls[0].method == "GET"
    assert gw_calls[0].path == "/app/fnmusic-ext/api/manual-save/status"
    assert gw_calls[0].headers["x-fnmusic-save"] == "1"
    assert gw_calls[0].headers["x-trim-isadmin"] == "true"
    assert gw_calls[0].headers["x-trim-userid"] == "1000"
    assert gw_calls[0].headers["x-trim-username"] == "kurumi"
    assert gw_calls[0].headers["x-fnmusic-bridge-token"] == "b" * 64
    assert "cookie" not in gw_calls[0].headers


def test_bridge_rejects_unauthenticated_or_non_admin(bridge_client):
    unauth_client, _, unauth_gw = bridge_client(user_me_status=401, user_me_body={"code": 99999})
    r1 = unauth_client.get(
        "/music/api/v1/_ext/manual-save/status",
        headers={"x-fnmusic-save": "1"},
    )
    assert r1.status_code == 401
    assert r1.json()["code"] == "unauthorized"
    assert unauth_gw == []

    user_client, _, user_gw = bridge_client(
        user_me_status=200,
        user_me_body={
            "code": 0,
            "data": {"guid": "u1", "name": "guest", "role": "user", "trimNasUserId": "1001"},
        },
    )
    r2 = user_client.get(
        "/music/api/v1/_ext/manual-save/status",
        headers={"cookie": "music-token=user", "x-fnmusic-save": "1"},
    )
    assert r2.status_code == 403
    assert r2.json()["code"] == "forbidden"
    assert user_gw == []


def test_bridge_validates_csrf_method_subpath_and_forwards_post_body_and_query(bridge_client):
    client, _, gw_calls = bridge_client(
        user_me_status=200,
        user_me_body={
            "code": 0,
            "data": {"guid": "a1", "name": "管理员", "role": "admin", "trimNasUserId": "1000"},
        },
        gw_payload={"ok": True, "code": "ok", "message": "", "data": {"items": []}},
    )

    assert client.get("/music/api/v1/_ext/manual-save/status").status_code == 403
    assert (
        client.get("/music/api/v1/_ext/manual-save/unknown", headers={"x-fnmusic-save": "1"}).status_code
        == 404
    )
    assert (
        client.post("/music/api/v1/_ext/manual-save/status", headers={"x-fnmusic-save": "1"}).status_code
        == 405
    )

    r_search = client.get(
        "/music/api/v1/_ext/manual-save/search?keyword=%E6%99%B4%E5%A4%A9",
        headers={"cookie": "music-token=ok", "x-fnmusic-save": "1"},
    )
    assert r_search.status_code == 200
    assert gw_calls[0].path == "/app/fnmusic-ext/api/manual-save/search"
    assert gw_calls[0].query == "keyword=%E6%99%B4%E5%A4%A9"
    # Non-ASCII display name is omitted rather than failing header validation.
    assert "x-trim-username" not in gw_calls[0].headers

    r_track = client.post(
        "/music/api/v1/_ext/manual-save/track",
        headers={"cookie": "music-token=ok", "x-fnmusic-save": "1"},
        json={"song_id": 186016, "quality": "lossless"},
    )
    assert r_track.status_code == 200
    assert gw_calls[1].method == "POST"
    assert gw_calls[1].path == "/app/fnmusic-ext/api/manual-save/track"
    assert json.loads(gw_calls[1].body.decode("utf-8")) == {"song_id": 186016, "quality": "lossless"}


def test_bridge_returns_503_when_gateway_socket_absent(bridge_client):
    client, _, _ = bridge_client(
        user_me_status=200,
        user_me_body={
            "code": 0,
            "data": {"guid": "a1", "name": "kurumi", "role": "admin", "trimNasUserId": "1000"},
        },
        gw_missing=True,
    )
    resp = client.get(
        "/music/api/v1/_ext/manual-save/status",
        headers={"cookie": "music-token=ok", "x-fnmusic-save": "1"},
    )
    assert resp.status_code == 503
    assert resp.json()["code"] == "service_unavailable"
