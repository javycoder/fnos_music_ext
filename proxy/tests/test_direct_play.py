import time
import asyncio
import json
from collections import OrderedDict

import pytest
import httpx

from fastapi import FastAPI, Request

from proxy.direct_play import DirectMediaTarget, DirectTargetBindings, FileTargetBindings
from proxy.media_url import MediaURLDecision

from proxy import app as proxy_app


def target(generation=1):
    return DirectMediaTarget(
        provider="lx",
        platform="kg",
        canonical_id="lx:kg:1",
        url="https://cdn.example/a.flac",
        reuse_deadline=time.monotonic() + 60,
        expiry_source="policy",
        source_generation=generation,
        representation_key="flac:1",
    )


def test_bindings_keep_same_scope_and_guid():
    store = DirectTargetBindings()
    item = target()
    store.put("user", "online:lx:kg:1", item, 1, 60)
    assert store.get("user", "online:lx:kg:1").target is item
    assert store.get("other", "online:lx:kg:1") is None


def test_generation_invalidates_range_target():
    store = DirectTargetBindings()
    store.put("user", "online:lx:kg:1", target(1), 1, 60)
    assert store.get("user", "online:lx:kg:1") is not None
    store.put("user", "online:lx:kg:2", target(2), 2, 60)
    assert store.get("user", "online:lx:kg:1") is None


def test_binding_never_extends_target_reuse_deadline(monkeypatch):
    monkeypatch.setattr("proxy.direct_play.time.monotonic", lambda: 100.0)
    item = target()
    item.reuse_deadline = 100.01
    store = DirectTargetBindings()
    binding = store.put("user", "online:lx:kg:1", item, 1, 60)
    assert binding.expires_at == 100.01
    monkeypatch.setattr("proxy.direct_play.time.monotonic", lambda: 100.02)
    assert store.get("user", "online:lx:kg:1") is None


def make_request(method="GET", path="/music/api/v1/track/stream", headers=None):
    return Request({
        "type": "http", "method": method, "scheme": "https",
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()],
        "server": ("example.test", 443), "client": ("203.0.113.10", 50000),
        "app": FastAPI(),
    })


def direct_target():
    item = target(proxy_app._DIRECT_PLAY_GENERATIONS["lx"])
    item.reuse_deadline = time.monotonic() + 120
    return item


def configure_direct(monkeypatch):
    monkeypatch.setitem(proxy_app.CONF, "lx_enabled", True)
    monkeypatch.setitem(proxy_app.CONF, "lx_direct_play", True)
    monkeypatch.setattr(proxy_app, "_DIRECT_TARGET_BINDINGS", DirectTargetBindings(max_entries=8))
    monkeypatch.setattr(proxy_app, "_DIRECT_FILE_BINDINGS", FileTargetBindings(max_entries=8))
    # 改道登记按用例隔离，避免一条用例的登记影响其它用例的 409 断言
    monkeypatch.setattr(proxy_app, "_DIRECT_POLICY_RELAY", OrderedDict())
    monkeypatch.setattr(proxy_app, "_DIRECT_PLAY_GENERATIONS", dict(proxy_app._DIRECT_PLAY_GENERATIONS))
    monkeypatch.setattr(proxy_app, "_source_enabled", lambda _guid: True)
    async def auth(_request):
        return True
    monkeypatch.setattr(proxy_app, "_strict_direct_play_auth", auth)
    monkeypatch.setattr(
        proxy_app, "_resolve_direct_target",
        lambda _request, _guid, _source: _async_result(direct_target()))
    monkeypatch.setattr(
        proxy_app, "validate_media_url",
        lambda _url, **_kwargs: MediaURLDecision(True, host="cdn.example"))
    monkeypatch.setattr(proxy_app, "_register_background_fetch", lambda *_args, **_kwargs: False)


def _async_result(value):
    async def result():
        return value
    return result()


@pytest.mark.asyncio
async def test_initial_head_returns_302_without_save_task(monkeypatch):
    configure_direct(monkeypatch)
    saved = []
    monkeypatch.setattr(proxy_app, "_register_background_fetch", lambda *_args, **_kwargs: saved.append(True))
    response = await proxy_app._direct_redirect_response(make_request("HEAD"), "online:lx:kg:1")
    assert response.status_code == 302
    assert response.headers["location"] == "https://cdn.example/a.flac"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert saved == []


@pytest.mark.asyncio
async def test_nonzero_range_reuses_bound_target(monkeypatch):
    configure_direct(monkeypatch)
    first = await proxy_app._direct_redirect_response(make_request("GET"), "online:lx:kg:1")
    assert first.status_code == 302
    calls = []
    async def resolve(request, guid, source):
        calls.append((guid, source))
        return direct_target()
    monkeypatch.setattr(proxy_app, "_resolve_direct_target", resolve)
    second = await proxy_app._direct_redirect_response(
        make_request("GET", headers={"Range": "bytes=100-200"}), "online:lx:kg:1")
    assert second.status_code == 302
    assert calls == []


@pytest.mark.asyncio
async def test_public_http_target_redirects_and_range_reuses_it(monkeypatch):
    # 「允许 HTTP」需显式开启：开启后 http 直链与 https 直链行为一致（原有行为）
    configure_direct(monkeypatch)
    monkeypatch.setitem(proxy_app.CONF, "direct_allow_http", True)
    selected = direct_target()
    selected.url = "http://cdn.example/a.flac"
    selected.protocol = "http"
    validations = []

    def validate(url, *, require_https=True):
        validations.append((url, require_https))
        return MediaURLDecision(True, host="cdn.example")

    monkeypatch.setattr(proxy_app, "validate_media_url", validate)

    async def resolve(*_args):
        return selected

    monkeypatch.setattr(proxy_app, "_resolve_direct_target", resolve)
    first = await proxy_app._direct_redirect_response(make_request("GET"), "online:lx:kg:1")
    second = await proxy_app._direct_redirect_response(
        make_request("GET", headers={"Range": "bytes=100-200"}), "online:lx:kg:1")
    assert first.status_code == 302 and first.headers["location"] == selected.url
    assert second.status_code == 302 and second.headers["location"] == selected.url
    assert validations == [(selected.url, False), (selected.url, False)]


def http_direct_target():
    """「允许 HTTP」关闭时的测试目标：公网 http 直链。

    protocol 字段故意标成 https：lx 回传的该字段默认 https，musicdl 的该字段表示
    媒体类型，协议闸门只认地址本身的协议。
    """
    selected = direct_target()
    selected.url = "http://cdn.example/a.flac"
    selected.protocol = "https"
    return selected


def configure_http_target(monkeypatch):
    """直连开启、「允许 HTTP」关闭、音源给出 http 直链。"""
    configure_direct(monkeypatch)
    monkeypatch.setitem(proxy_app.CONF, "direct_allow_http", False)
    monkeypatch.setattr(
        proxy_app, "_resolve_direct_target",
        lambda _request, _guid, _source: _async_result(http_direct_target()))


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_http_target_falls_back_to_nas_relay_when_allow_http_disabled(monkeypatch, method):
    """「允许 HTTP」默认关闭：http 直链不下发、不建立绑定，交回 NAS 中转链路。"""
    configure_http_target(monkeypatch)
    validations = []
    monkeypatch.setattr(
        proxy_app, "validate_media_url",
        lambda url, **_kwargs: validations.append(url) or MediaURLDecision(True, host="cdn.example"))
    events = []
    monkeypatch.setattr(proxy_app, "fn_diag", lambda _log, event, **fields: events.append((event, fields)))
    guid = "online:lx:kg:1"
    assert await proxy_app._direct_redirect_response(make_request(method), guid) is None
    # 公网地址校验先于协议闸门执行
    assert validations == ["http://cdn.example/a.flac"]
    # 未建立绑定：之后的非零 Range 不会被当成「曾经直连」而拒绝
    assert not proxy_app._DIRECT_TARGET_BINDINGS.known(proxy_app._direct_scope(make_request()), guid)
    bypassed = [fields for event, fields in events if event == "direct_bypassed"]
    assert [fields.get("reason") for fields in bypassed] == ["http_disabled"]
    # 诊断只记主机名，不记完整地址
    assert bypassed[0]["host"] == "cdn.example"


@pytest.mark.asyncio
async def test_unsafe_http_target_is_rejected_before_allow_http_policy(monkeypatch):
    """公网地址校验先于协议闸门：私网 http 目标仍然 502，不会借回退让 NAS 去拉取。"""
    configure_http_target(monkeypatch)
    monkeypatch.setattr(
        proxy_app, "validate_media_url",
        lambda _url, **_kwargs: MediaURLDecision(False, "host_not_public", "127.0.0.1"))
    events = []
    monkeypatch.setattr(proxy_app, "fn_diag", lambda _log, event, **fields: events.append((event, fields)))
    response = await proxy_app._direct_redirect_response(make_request("GET"), "online:lx:kg:1")
    assert response.status_code == 502
    assert json.loads(response.body)["data"]["reason"] == "host_not_public"
    assert [event for event, _fields in events] == ["direct_rejected"]
    assert not proxy_app._DIRECT_POLICY_RELAY


@pytest.mark.asyncio
async def test_stale_http_target_does_not_register_relay(monkeypatch):
    configure_http_target(monkeypatch)

    async def validate_during_reload(*args, **kwargs):
        proxy_app._DIRECT_PLAY_GENERATIONS["lx"] += 1
        return MediaURLDecision(True, host="cdn.example")

    monkeypatch.setattr(proxy_app.asyncio, "to_thread", validate_during_reload)
    response = await proxy_app._direct_redirect_response(make_request(), "online:lx:kg:1")
    assert response.status_code == 409
    assert not proxy_app._DIRECT_POLICY_RELAY


@pytest.mark.asyncio
async def test_https_target_still_redirects_when_allow_http_disabled(monkeypatch):
    """「允许 HTTP」只拦 http：https 直链照常下发，续传照常复用。"""
    configure_direct(monkeypatch)
    monkeypatch.setitem(proxy_app.CONF, "direct_allow_http", False)
    guid = "online:lx:kg:1"
    first = await proxy_app._direct_redirect_response(make_request("GET"), guid)
    assert first.status_code == 302 and first.headers["location"] == "https://cdn.example/a.flac"
    second = await proxy_app._direct_redirect_response(make_request("GET", headers={"Range": "bytes=100-200"}), guid)
    assert second.status_code == 302 and second.headers["location"] == "https://cdn.example/a.flac"


@pytest.mark.asyncio
async def test_direct_binding_clears_policy_relay_registry(monkeypatch):
    """音源之后给出 https 地址时恢复直连，同时清除改道登记，续传回到直连规则。"""
    configure_http_target(monkeypatch)
    guid = "online:lx:kg:1"
    assert await proxy_app._direct_redirect_response(make_request(), guid) is None
    scope = proxy_app._direct_scope(make_request())
    assert proxy_app._direct_policy_relayed(scope, guid) is True
    monkeypatch.setattr(proxy_app, "_resolve_direct_target", lambda *_args: _async_result(direct_target()))
    response = await proxy_app._direct_redirect_response(make_request(), guid)
    assert response.status_code == 302
    assert proxy_app._direct_policy_relayed(scope, guid) is False

@pytest.mark.asyncio
async def test_nonzero_range_without_identity_is_rejected(monkeypatch):
    configure_direct(monkeypatch)
    response = await proxy_app._direct_redirect_response(
        make_request("GET", headers={"Range": "bytes=100-"}), "online:lx:kg:1")
    assert response.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("guid,setting,provider", [
    ("online:netease:1", "netease_direct_play", "netease"),
    ("online:kuwo:1", "musicdl_direct_play", "musicdl"),
    ("online:lx:kg:1", "lx_direct_play", "lx"),
])
async def test_all_providers_select_direct_path(monkeypatch, guid, setting, provider):
    configure_direct(monkeypatch)
    monkeypatch.setitem(proxy_app.CONF, setting, True)
    async def resolve(*_args):
        selected = direct_target()
        selected.provider = provider
        selected.source_generation = proxy_app._DIRECT_PLAY_GENERATIONS[provider]
        return selected
    monkeypatch.setattr(proxy_app, "_resolve_direct_target", resolve)
    response = await proxy_app._direct_redirect_response(make_request(), guid)
    assert response.status_code == 302
    assert response.body == b""


@pytest.mark.asyncio
async def test_range_keeps_direct_target_after_background_cache_appears(monkeypatch):
    configure_direct(monkeypatch)
    guid = "online:lx:kg:1"
    await proxy_app._direct_redirect_response(make_request(), guid)
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("a bound continuation must not consult local files")
    monkeypatch.setattr(proxy_app, "resolve_local_play", forbidden)
    monkeypatch.setattr(proxy_app, "find_cache_file", lambda *_args, **_kwargs: "/cached/rewritten.flac")
    response = await proxy_app.stream_track(make_request(headers={"Range": "bytes=123-"}), guid)
    assert response.status_code == 302


@pytest.mark.asyncio
@pytest.mark.parametrize("expired,disabled", [(True, False), (False, True)])
async def test_old_range_cannot_fall_through_to_another_representation(monkeypatch, expired, disabled):
    configure_direct(monkeypatch)
    guid = "online:lx:kg:1"
    await proxy_app._direct_redirect_response(make_request(), guid)
    if expired:
        monkeypatch.setattr("proxy.direct_play.time.monotonic", lambda: float("inf"))
    if disabled:
        monkeypatch.setitem(proxy_app.CONF, "lx_direct_play", False)
    response = await proxy_app.stream_track(make_request(headers={"Range": "bytes=99-"}), guid)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_head_cache_has_priority_over_direct_resolver(monkeypatch, tmp_path):
    configure_direct(monkeypatch)
    cached = tmp_path / "audio.flac"
    cached.write_bytes(b"temporary fixture")
    async def no_local(*_args):
        return None
    async def cached_head(*_args):
        return proxy_app.Response(status_code=200)
    async def forbidden(*_args):
        raise AssertionError("cached HEAD must not resolve a CDN URL")
    monkeypatch.setattr(proxy_app, "resolve_local_play", no_local)
    monkeypatch.setattr(proxy_app, "find_cache_file", lambda *_args, **_kwargs: str(cached))
    monkeypatch.setattr(proxy_app, "_stream_head_response", cached_head)
    monkeypatch.setattr(proxy_app, "_resolve_direct_target", forbidden)
    response = await proxy_app.stream_track(make_request("HEAD"), "online:lx:kg:1")
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", [{}, {"Authorization": "Bearer valid"}, {"Cookie": "session=valid"},
                                       {"X-Trim-Music-Temp-Token": "ticket"}, {"authx": "signature"}])
async def test_strict_auth_requires_confirmed_official_user(monkeypatch, credential):
    def handler(request):
        assert any(request.headers.get(key) for key in (
            "authorization", "cookie", "x-trim-music-temp-token", "authx"))
        return httpx.Response(200, json={"code": 0, "data": {"guid": "test-user"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://official") as client:
        monkeypatch.setattr(proxy_app, "get_upstream_client", lambda _app: client)
        assert await proxy_app._strict_direct_play_auth(make_request(headers=credential)) is bool(credential)


@pytest.mark.asyncio
async def test_auth_is_rechecked_for_bound_ranges(monkeypatch):
    configure_direct(monkeypatch)
    guid = "online:lx:kg:1"
    await proxy_app._direct_redirect_response(make_request(), guid)
    async def denied(*_args):
        return False
    monkeypatch.setattr(proxy_app, "_strict_direct_play_auth", denied)
    response = await proxy_app._direct_redirect_response(make_request(headers={"Range": "bytes=100-"}), guid)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_direct_save_is_deduplicated_and_retains_target(monkeypatch):
    monkeypatch.setitem(proxy_app.CONF, "tee_save_enabled", True)
    monkeypatch.setattr(proxy_app, "find_cache_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(proxy_app, "_full_fetch_tasks", {})
    monkeypatch.setattr(proxy_app, "_full_fetch_failed", {})
    monkeypatch.setattr(proxy_app, "_tee_active", {})
    received = []
    release = asyncio.Event()
    async def download(_guid, _headers, **kwargs):
        received.append(kwargs["direct_target"])
        await release.wait()
    monkeypatch.setattr(proxy_app, "_full_fetch_download", download)
    guid = "online:lx:kg:1"
    selected = direct_target()
    assert proxy_app._register_background_fetch(make_request(), guid, "tee_save_enabled", selected)
    assert not proxy_app._register_background_fetch(make_request(), guid, "tee_save_enabled", selected)
    await asyncio.sleep(0)
    assert received == [selected]
    release.set()
    await asyncio.gather(*proxy_app._full_fetch_tasks.values())


def test_hot_reload_changes_direct_generation_and_handles_boolean_aliases(monkeypatch, tmp_path):
    monkeypatch.setattr(proxy_app, "_DIRECT_PLAY_GENERATIONS", {"netease": 0, "musicdl": 0, "lx": 0})
    monkeypatch.setattr(proxy_app, "_DIRECT_TARGET_BINDINGS", DirectTargetBindings())
    monkeypatch.setitem(proxy_app.CONF, "lx_direct_play", False)
    config = tmp_path / "direct.env"
    config.write_text("FNMUSIC_LX_DIRECT_PLAY=ON\n")
    proxy_app.apply_env_hot_reload(str(config))
    assert proxy_app.CONF["lx_direct_play"] is True
    assert proxy_app._DIRECT_PLAY_GENERATIONS["lx"] == 1
    config.write_text("FNMUSIC_LX_DIRECT_PLAY=false\n")
    proxy_app.apply_env_hot_reload(str(config))
    assert proxy_app.CONF["lx_direct_play"] is False
    assert proxy_app._DIRECT_PLAY_GENERATIONS["lx"] == 2


@pytest.mark.asyncio
async def test_hot_reload_toggling_allow_http_invalidates_every_direct_binding(monkeypatch, tmp_path):
    """「允许 HTTP」对三个音源同时生效：切换后各音源代号加一，旧绑定作废。"""
    configure_direct(monkeypatch)
    for setting in proxy_app._DIRECT_PLAY_CONF_KEYS.values():
        monkeypatch.setitem(proxy_app.CONF, setting, True)
    monkeypatch.setitem(proxy_app.CONF, "direct_allow_http", False)
    monkeypatch.setenv("FNMUSIC_DIRECT_ALLOW_HTTP", "false")

    async def resolve(_request, _guid, source):
        selected = direct_target()
        selected.provider = {"netease": "netease", "lx": "lx"}.get(source, "musicdl")
        selected.source_generation = proxy_app._DIRECT_PLAY_GENERATIONS[selected.provider]
        return selected

    monkeypatch.setattr(proxy_app, "_resolve_direct_target", resolve)
    scope = proxy_app._direct_scope(make_request())
    bindings = proxy_app._DIRECT_TARGET_BINDINGS
    guids = ("online:netease:1", "online:kuwo:1", "online:lx:kg:1")
    for guid in guids:
        assert (await proxy_app._direct_redirect_response(make_request(), guid)).status_code == 302
        assert bindings.get(scope, guid) is not None
    before = dict(proxy_app._DIRECT_PLAY_GENERATIONS)
    config = tmp_path / "allow-http.env"
    config.write_text("FNMUSIC_DIRECT_ALLOW_HTTP=on\n")
    proxy_app.apply_env_hot_reload(str(config))
    assert proxy_app.CONF["direct_allow_http"] is True
    assert proxy_app._DIRECT_PLAY_GENERATIONS == {provider: count + 1 for provider, count in before.items()}
    # 旧代号的绑定全部作废：非零续传不再复用切换前的直链
    for guid in guids:
        assert bindings.get(scope, guid) is None
    config.write_text("FNMUSIC_DIRECT_ALLOW_HTTP=false\n")
    proxy_app.apply_env_hot_reload(str(config))
    assert proxy_app.CONF["direct_allow_http"] is False
    assert proxy_app._DIRECT_PLAY_GENERATIONS == {provider: count + 2 for provider, count in before.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "track_"])
async def test_registered_path_guid_is_resolved_before_direct_policy(monkeypatch, prefix):
    configure_direct(monkeypatch)
    monkeypatch.setattr(proxy_app, "_FAKE_GUID_REVERSE", {"a" * 32: "online:lx:kg:1"})
    async def no_local(*_args):
        return None
    monkeypatch.setattr(proxy_app, "resolve_local_play", no_local)
    monkeypatch.setattr(proxy_app, "find_cache_file", lambda *_args, **_kwargs: None)
    response = await proxy_app.stream_track(make_request("HEAD"), prefix + "a" * 32)
    assert response.status_code == 302


@pytest.mark.asyncio
async def test_hls_stub_never_enters_direct_resolution(monkeypatch):
    configure_direct(monkeypatch)
    request = make_request()
    request.scope["query_string"] = b"_ext_hls_stub=1"
    assert await proxy_app._direct_redirect_response(request, "online:lx:kg:1") is None
    assert b"_ext_hls_stub=1" in proxy_app._legacy_hls_stub("online:lx:kg:1", {}).body


@pytest.mark.asyncio
async def test_disabled_direct_policy_returns_to_existing_stream_path(monkeypatch):
    configure_direct(monkeypatch)
    monkeypatch.setitem(proxy_app.CONF, "lx_direct_play", False)
    assert await proxy_app._direct_redirect_response(make_request(), "online:lx:kg:1") is None


@pytest.mark.asyncio
async def test_evicted_direct_target_cannot_switch_range_to_new_cache(monkeypatch, tmp_path):
    configure_direct(monkeypatch)
    monkeypatch.setattr(proxy_app, "_DIRECT_TARGET_BINDINGS", DirectTargetBindings(max_entries=1))
    await proxy_app._direct_redirect_response(make_request(), "online:lx:kg:1")
    await proxy_app._direct_redirect_response(make_request(), "online:lx:kg:2")
    cached = tmp_path / "tagged.flac"
    cached.write_bytes(b"different representation")
    monkeypatch.setattr(proxy_app, "find_cache_file", lambda *_args, **_kwargs: str(cached))
    response = await proxy_app.stream_track(make_request(headers={"Range": "bytes=99-"}), "online:lx:kg:1")
    assert response.status_code == 409


def test_file_range_binding_rejects_rewritten_audio(tmp_path):
    bindings = FileTargetBindings()
    path = tmp_path / "audio.flac"
    path.write_bytes(b"original")
    bindings.remember("user", "song", str(path))
    assert bindings.matches("user", "song", str(path))
    path.write_bytes(b"rewritten tags and bytes")
    assert not bindings.matches("user", "song", str(path))


@pytest.mark.asyncio
async def test_unsafe_public_target_rejects_redirect(monkeypatch):
    configure_direct(monkeypatch)
    monkeypatch.setattr(
        proxy_app, "validate_media_url",
        lambda _url, **_kwargs: MediaURLDecision(False, "host_not_public", "127.0.0.1"))
    response = await proxy_app._direct_redirect_response(make_request("GET"), "online:lx:kg:1")
    assert response.status_code == 502


@pytest.mark.asyncio
async def test_generation_change_prevents_stale_publication(monkeypatch):
    configure_direct(monkeypatch)
    async def resolve(_request, _guid, _source):
        proxy_app._DIRECT_PLAY_GENERATIONS["lx"] += 1
        return direct_target()
    monkeypatch.setattr(proxy_app, "_resolve_direct_target", resolve)
    response = await proxy_app._direct_redirect_response(make_request("GET"), "online:lx:kg:1")
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_policy_relayed_range_continues_through_nas_instead_of_409(monkeypatch):
    """被「允许 HTTP」改道的客户端按「直连关闭」处理续传。

    首播走 NAS 中转；续传记录过期后（长时间暂停）非零 Range 仍走中转，
    不再解析直链，也不返回 409。没有改道登记的客户端仍按直连规则拒绝。
    """
    configure_http_target(monkeypatch)
    monkeypatch.setattr(proxy_app, "_ONLINE_PLAYBACK", OrderedDict())
    guid = "online:lx:kg:1"
    opened = []
    resolved = []

    async def relay(_request, candidate, range_header, **_kwargs):
        # NAS 中转开流：整轨 1000 字节；Range 请求按区间返回并带一致的总长
        opened.append((candidate, range_header))
        headers = {"content-type": "audio/flac", "etag": '"relay"'}
        if range_header:
            headers["content-range"] = "bytes 100-199/1000"
            response = httpx.Response(206, content=b"x" * 100, headers=headers)
        else:
            response = httpx.Response(200, content=b"x" * 1000, headers=headers)
        return response, None, "flac", {}, None, b""

    async def no_local(*_args):
        return None

    delivered = []

    def relay_delivery(_response, _candidate, range_header, **_kwargs):
        delivered.append(range_header)
        return proxy_app.Response(status_code=206 if range_header else 200)

    real_resolve = proxy_app._resolve_direct_target

    async def resolve(request, _guid, source):
        resolved.append(_guid)
        return await real_resolve(request, _guid, source)

    monkeypatch.setattr(proxy_app, "_resolve_direct_target", resolve)
    monkeypatch.setattr(proxy_app, "_open_online_stream", relay)
    monkeypatch.setattr(proxy_app, "resolve_local_play", no_local)
    monkeypatch.setattr(proxy_app, "find_cache_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(proxy_app, "_register_full_fetch", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(proxy_app, "stream_tee_response", relay_delivery)

    # 首播：http 直链被协议闸门改道，进入 NAS 中转
    assert (await proxy_app.stream_track(make_request(), guid)).status_code == 200
    assert opened == [(guid, None)] and resolved == [guid]

    # 长时间暂停：在线播放的续传记录已过期
    monkeypatch.setattr(proxy_app, "_ONLINE_PLAYBACK", OrderedDict())
    ranged = await proxy_app.stream_track(make_request(headers={"Range": "bytes=100-"}), guid)
    assert ranged.status_code == 206
    assert opened[-1] == (guid, "bytes=100-")
    assert resolved == [guid]
    assert delivered == [None, "bytes=100-"]

    # 对照：另一个客户端没有改道登记，直连开启时无续传身份仍被拒绝
    other = make_request(headers={"Range": "bytes=100-", "Cookie": "session=other"})
    assert (await proxy_app.stream_track(other, guid)).status_code == 409
    assert len(opened) == 2


@pytest.mark.asyncio
async def test_policy_relayed_range_reads_local_file_instead_of_409(monkeypatch, tmp_path):
    """改道期间曲库文件已出现：续传记录过期后，非零 Range 读本地文件而不是 409。"""
    configure_http_target(monkeypatch)
    monkeypatch.setattr(proxy_app, "_ONLINE_PLAYBACK", OrderedDict())
    guid = "online:lx:kg:1"
    assert await proxy_app._direct_redirect_response(make_request(), guid) is None
    library = tmp_path / "a.flac"
    library.write_bytes(b"0123456789")

    async def local_hit(_request, _guid):
        return {"path": str(library)}

    served = []

    async def serve_local(_guid, _local, range_header):
        served.append(range_header)
        return proxy_app.Response(status_code=206)

    monkeypatch.setattr(proxy_app, "resolve_local_play", local_hit)
    monkeypatch.setattr(proxy_app, "_serve_local_stream", serve_local)
    ranged = await proxy_app.stream_track(make_request(headers={"Range": "bytes=100-"}), guid)
    assert ranged.status_code == 206
    assert served == ["bytes=100-"]
    # 对照：另一个客户端没有改道登记，本地文件没有指纹记录时仍被拒绝
    other = make_request(headers={"Range": "bytes=100-", "Cookie": "session=other"})
    assert (await proxy_app.stream_track(other, guid)).status_code == 409
    assert served == ["bytes=100-"]


def test_policy_relay_registry_slides_expires_and_is_bounded(monkeypatch):
    """改道登记：命中即续期，空闲超时后失效，超出上限淘汰最旧条目。"""
    monkeypatch.setattr(proxy_app, "_DIRECT_POLICY_RELAY", OrderedDict())
    monkeypatch.setattr(proxy_app, "_DIRECT_POLICY_RELAY_MAX", 2)
    clock = {"now": 1000.0}
    monkeypatch.setattr("proxy.app.time.monotonic", lambda: clock["now"])
    remember = proxy_app._remember_direct_policy_relay
    relayed = proxy_app._direct_policy_relayed
    remember("user-a", "online:lx:kg:1")
    assert relayed("user-a", "online:lx:kg:1") is True
    # 临近过期时命中会续期
    clock["now"] += proxy_app._DIRECT_POLICY_RELAY_TTL_S - 1
    assert relayed("user-a", "online:lx:kg:1") is True
    clock["now"] += proxy_app._DIRECT_POLICY_RELAY_TTL_S - 1
    assert relayed("user-a", "online:lx:kg:1") is True
    # 空闲超过有效期后失效并清除
    clock["now"] += proxy_app._DIRECT_POLICY_RELAY_TTL_S + 1
    assert relayed("user-a", "online:lx:kg:1") is False
    assert not proxy_app._DIRECT_POLICY_RELAY
    for index in range(3):
        remember(f"user-{index}", "online:lx:kg:1")
    assert len(proxy_app._DIRECT_POLICY_RELAY) == 2
    assert relayed("user-0", "online:lx:kg:1") is False
    assert relayed("user-2", "online:lx:kg:1") is True
