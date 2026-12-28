"""音乐源抽象层接入应用主体后的行为。

覆盖三件事：
- 内置三源是进程内适配器：清单 runtime.entry 与适配器类一致，经宿主通道调用既有
  取数函数（测试对 app 模块的猴补丁照常生效），详情 / 歌词沿用各自的归一化。
- 网关把在线 GUID 的源段解析成后端（含 musicdl 的通配回落）；权威键 FNMUSIC_SOURCE
  与三个旧开关保持一致。
- 第三方音源的搜索 / 详情 / 歌词 / 取流都经网关；申报「不可存」的流照常可播，但
  任何落盘路径都不写盘；落盘用途逐级降到可存档位。

不启动真实服务：第三方音源用参考假音乐源（fixtures/reference_source），经
httpx.MockTransport 在进程内访问。
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from starlette.requests import Request

import proxy.app as p
import proxy.music_source.backend as source_backend
import proxy.music_source.gateway as source_gateway
import proxy.music_source.stream as source_stream
from proxy.music_source import SourceRegistry, UnsupportedCapability
from proxy.music_source import builtin as source_builtin
from proxy.music_source.stream import SOURCE_EXT, is_storable

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "reference_source"
LEGACY = ("netease_enabled", "musicdl_enabled", "lx_enabled")


def _reference():
    sys.path.insert(0, str(FIXTURE))
    try:
        from reference_source import app as reference
    finally:
        sys.path.remove(str(FIXTURE))
    return reference


REFERENCE = _reference()


def _upstream():
    return httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})),
        base_url="http://test")


def request(keyword="", token="user"):
    """搜索接口的请求。关键词须百分号编码——真实客户端就是这样发 query_string 的。"""
    return Request({"type": "http", "method": "GET", "path": "/music/api/v1/search/track",
                    "query_string": urlencode({"q": keyword}).encode(),
                    "headers": [(b"authorization", token.encode())],
                    "app": p.app, "scheme": "http", "server": ("test", 80)})


def _play(guid, token="user", range_header=None):
    headers = [(b"authorization", token.encode())]
    if range_header:
        headers.append((b"range", range_header.encode()))
    return Request({"type": "http", "method": "GET", "path": "/music/api/v1/track/stream",
                    "query_string": f"guid={guid}".encode(), "headers": headers,
                    "app": p.app, "scheme": "http", "server": ("test", 80)})


def _install(root: Path, source_id: str) -> None:
    target = root / "music-sources" / source_id
    target.mkdir(parents=True)
    manifest = json.loads((FIXTURE / "manifest.json").read_text(encoding="utf-8"))
    manifest.update(id=source_id, runtime={"kind": "python", "entry": "reference_source.app:app"})
    (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (target / ".installed").write_text(
        json.dumps({"installed_at": "2026-12-15T20:00:00+08:00"}), encoding="utf-8")


def _only(monkeypatch, flag: str) -> None:
    """只启用一个内置音源（经旧开关，权威键留空）；flag=none 即全部停用。"""
    monkeypatch.setitem(p.CONF, "source", "")
    for key in LEGACY:
        monkeypatch.setitem(p.CONF, key, key == flag)


def _files(*roots: str) -> list[str]:
    return [str(path) for root in roots if root and Path(root).exists()
            for path in Path(root).rglob("*") if path.is_file()]


def _dispatch(calls):
    """把发往音乐源（含直链）的请求转给参考音乐源——纯 ASGI，全程不出网。"""
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}") if request.method == "POST" else None
        calls.append((request.method, request.url.path, body))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=REFERENCE.app)) as client:
            return await client.send(request)
    return handler


def _direct_to(calls):
    """直链交付走专用客户端：把它也接到参考音乐源上（不出网）。"""
    return lambda: httpx.AsyncClient(
        timeout=source_stream.DIRECT_TIMEOUT, follow_redirects=True,
        transport=httpx.MockTransport(_dispatch(calls)))


def _streams(calls) -> list[str]:
    """音乐源收到的取流请求依次尝试的档位。"""
    return [body["quality"] for method, path, body in calls if path == "/source/v1/stream"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    p._SEARCH_CACHE.clear()
    p.reset_source_search_gates()
    for key in ("cache_dir", "library_dir", "fav_dir"):
        monkeypatch.setitem(p.CONF, key, str(tmp_path / key))
    monkeypatch.setitem(p.CONF, "tee_save_dir", str(tmp_path / "tee"))
    monkeypatch.setitem(p.CONF, "music_db", str(tmp_path / "missing.db"))
    monkeypatch.setitem(p.CONF, "search_debounce_s", 0.0)
    monkeypatch.setitem(p.CONF, "tee_save_by_user", False)
    monkeypatch.setitem(p.CONF, "tee_handoff_max", 0)
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", False)
    clients = {attr: None for attr in ("upstream_client", "musicdl_client", "musicbox_client", "lx_client")}
    clients["upstream_client"] = _upstream()
    for attr, client in clients.items():
        monkeypatch.setattr(p.app.state, attr, client, raising=False)
    yield
    p.reset_source_search_gates()
    p._SEARCH_CACHE.clear()
    p._full_fetch_failed.clear()
    p._full_fetch_tasks.clear()


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    """把参考音乐源当作已安装的第三方音源 qqmusic 接进应用主体的网关，并设为当前音源。

    calls 记录发往音乐源的每个请求：(方法, 路径, JSON 请求体或 None)。
    """
    monkeypatch.setenv("REFERENCE_ID", "qqmusic")
    _install(tmp_path, "qqmusic")
    calls: list[tuple[str, str, object]] = []

    def factory(url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=url, transport=httpx.MockTransport(_dispatch(calls)))

    for key in ("source", "source_plugin_url", *LEGACY):
        monkeypatch.setitem(p.CONF, key, p.CONF.get(key))
    monkeypatch.setitem(p.CONF, "source", "qqmusic")
    monkeypatch.setitem(p.CONF, "source_plugin_url", "http://plugin.test")
    monkeypatch.setattr(p.SOURCE_GATEWAY, "registry", SourceRegistry(data_root=str(tmp_path)))
    monkeypatch.setattr(p.SOURCE_GATEWAY, "_http_factory", factory)
    p.SOURCE_GATEWAY.forget_plugins()
    assert set(p.SOURCE_GATEWAY.sync_legacy_flags()) <= set(LEGACY)
    backend = p.SOURCE_GATEWAY.backend("qqmusic")
    assert backend is not None and p.SOURCE_GATEWAY.enabled_ids() == ("qqmusic",)
    yield SimpleNamespace(calls=calls, backend=backend)
    p.SOURCE_GATEWAY.forget_plugins()


async def _searched(query: str) -> tuple[str, dict]:
    """搜一次并返回 (第一个结果的 GUID, 条目)。参考音乐源的曲目 id = ref-<查询词去空白>-<序号>。"""
    await p.search_track(request(query))
    guid = f"online:qqmusic:ref-{query.replace(' ', '')}-1"
    item, _ = p._retained_track(request(query), guid)
    assert item is not None
    return p.online_guid_from_item(item), item


# ---------------------------------------------------------------- 内置适配器 ----

def test_builtin_manifest_entries_match_the_adapter_classes():
    for source_id, manifest in source_builtin.builtin_manifests().items():
        module_name, _, attr = manifest.entry.partition(":")
        adapter = getattr(importlib.import_module(module_name), attr)
        assert manifest.entry == source_builtin.adapter_entry(source_id)
        assert issubclass(adapter, source_builtin.base.BuiltinBackend)


def test_builtin_adapters_implement_what_their_manifests_declare():
    for source_id in ("netease", "musicdl", "lxmusic"):
        manifest = source_builtin.builtin_manifests()[source_id]
        backend = p.SOURCE_GATEWAY.any_backend(source_id)
        assert backend.implements("search") and backend.implements("stream")
        # 歌词：网易云有独立的取词接口；洛雪、musicdl 的歌词取自详情接口的内嵌字段
        assert backend.implements("lyric") is (source_id == "netease")
        # 曲目详情：musicdl 的清单没有声明 track（它的详情只供在线 info 使用）
        assert backend.implements("track") is (source_id != "musicdl")
        # 行为零变化：三个内置音源的每一档都如实申报为可存储
        assert manifest.storable_qualities == tuple(manifest.qualities) != ()
    with pytest.raises(UnsupportedCapability):
        asyncio.run(p.SOURCE_GATEWAY.any_backend("lxmusic").lyric({"id": "lx:kg:1", "source": "lx", "title": "x"}))


@pytest.mark.anyio
async def test_builtin_search_goes_through_the_host_shim(monkeypatch):
    """适配器经宿主通道按名晚绑定：测试对 app 模块取数函数的猴补丁照常生效。"""
    seen = []

    async def fake(client, query, limit, sources=None):
        seen.append((query, limit, sources))
        return {"items": [{"id": "kuwo:1", "source": "kuwo", "title": "T"}], "errors": {"migu": "timeout"}}
    monkeypatch.setattr(p, "fetch_musicdl_search", fake)
    backend = p.SOURCE_GATEWAY.any_backend("musicdl")
    req = p._synth_request({})
    page = await p.SOURCE_GATEWAY.call(backend, "search", request=req, query="晴天", limit=5)
    assert [item["id"] for item in page.items] == ["kuwo:1"] and page.partial is True
    # 按平台精确重搜
    await p.SOURCE_GATEWAY.call(backend, "search", request=req, query="晴天", limit=5, platforms=["kuwo"])
    assert seen == [("晴天", p.CONF["online_limit"], None), ("晴天", p.CONF["online_limit"], "kuwo")]


@pytest.mark.anyio
async def test_netease_adapter_keeps_its_info_and_lyric_normalization(monkeypatch):
    _only(monkeypatch, "netease_enabled")
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/info"):
            return httpx.Response(200, json={"ok": True, "data": {
                "name": "晴天", "ar": [{"name": "周杰伦"}], "al": {"name": "叶惠美", "picUrl": "https://p/c.jpg"},
                "dt": 269000, "sq": {"size": 1}}})
        return httpx.Response(200, json={"ok": True, "data": {"lyric": "[00:01.00]故事的小黄花"}})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    monkeypatch.setattr(p, "get_netease_client", lambda app: client)
    req = p._synth_request({})
    guid = "online:netease:186016"

    info = await p._fetch_online_info(req, guid, include_lyric=False)
    assert (info["title"], info["artist"], info["album"], info["ext"]) == ("晴天", "周杰伦", "叶惠美", "flac")
    assert info["lyric"] == "" and calls == ["/api/v1/song/186016/info"]

    # 有独立取词实现的音源：歌词问一次即定，拿到才落盘（落盘用的标题、歌手取自不带歌词的详情）
    assert await p.resolve_online_lyric(req, guid) == "[00:01.00]故事的小黄花"
    assert calls == ["/api/v1/song/186016/info", "/api/v1/song/186016/lyric", "/api/v1/song/186016/info"]
    assert p.read_lyric_cache(guid) == "[00:01.00]故事的小黄花"
    # 第二次走本地 .lrc，不再请求
    assert await p.resolve_online_lyric(req, guid) == "[00:01.00]故事的小黄花"
    assert len(calls) == 3

    backend = p.SOURCE_GATEWAY.any_backend("netease")
    lyrics = await backend.lyric({"id": "netease:186016", "source": "netease", "title": "x"})
    assert lyrics.lyric == "[00:01.00]故事的小黄花"
    # 曲目补全 = 不带歌词的详情，没给出的字段沿用传入条目
    detail = await backend.track({"id": "netease:186016", "source": "netease", "title": "搜索里的标题",
                                  "cover_url": "", "lyric": "旧歌词"})
    assert detail["title"] == "晴天" and detail["cover_url"] == "https://p/c.jpg"
    assert detail["lyric"] == "旧歌词" and detail["id"] == "netease:186016"
    assert calls[3:] == ["/api/v1/song/186016/lyric", "/api/v1/song/186016/info"]


@pytest.mark.anyio
async def test_lx_and_musicdl_info_come_from_their_detail_endpoints(monkeypatch):
    _only(monkeypatch, "lx_enabled")
    lx_calls = []

    async def lx_handler(request: httpx.Request) -> httpx.Response:
        lx_calls.append(request.url.path)
        if request.url.path == "/api/v1/track/info":
            return httpx.Response(200, json={"ok": True, "data": {
                "title": "七里香", "artist": "周杰伦", "ext": "flac", "lx_source": "kw"}})
        return httpx.Response(200, json={"ok": True, "data": {"lyric": "[00:02.00]窗外的麻雀"}})
    monkeypatch.setattr(p, "get_lx_client", lambda app: httpx.AsyncClient(
        transport=httpx.MockTransport(lx_handler), base_url="http://test"))
    req = p._synth_request({})
    guid = "online:lx:kw:ABCDEF1234567890"
    info = await p._fetch_online_info(req, guid)
    assert (info["id"], info["title"], info["ext"], info["lx_source"]) == ("lx:kw:ABCDEF1234567890", "七里香", "flac", "kw")
    # 详情没带歌词 → 补取歌词接口；歌词随详情带回，没有独立取词实现
    assert info["lyric"] == "[00:02.00]窗外的麻雀"
    assert lx_calls == ["/api/v1/track/info", "/api/v1/track/lyric"]
    assert p.SOURCE_GATEWAY.any_backend("lxmusic").implements("lyric") is False

    _only(monkeypatch, "musicdl_enabled")
    raw = {"ok": True, "id": "kuwo:228908", "source": "kuwo", "title": "稻香", "lyric": "[00:03.00]回家吧"}
    dl_calls = []

    async def dl_handler(request: httpx.Request) -> httpx.Response:
        dl_calls.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=raw)
    monkeypatch.setattr(p, "get_musicdl_client", lambda app: httpx.AsyncClient(
        transport=httpx.MockTransport(dl_handler), base_url="http://test"))
    assert await p._fetch_online_info(req, "online:kuwo:228908") == raw
    assert dl_calls == [("/info", {"id": "kuwo:228908"})]


# ---------------------------------------------------------------- 网关 ----

def test_gateway_resolves_guid_source_segments_to_adapters(monkeypatch):
    _only(monkeypatch, "musicdl_enabled")
    resolve = p.SOURCE_GATEWAY.backend_for_source
    assert type(resolve("netease")).__name__ == "NeteaseBackend"
    assert type(resolve("lx")).__name__ == "LxmusicBackend"
    # musicdl 的条目以平台名为源段：源段没命中其他音源时通配回落到它
    assert type(resolve("kuwo")).__name__ == "MusicdlBackend"
    assert type(resolve("nope")).__name__ == "MusicdlBackend" and resolve("") is None
    _only(monkeypatch, "netease_enabled")
    # 默认不看启用状态（可用性由调用方经 _source_enabled 判定）；enabled_only 才看
    assert resolve("lx") is not None and resolve("lx", enabled_only=True) is None
    assert resolve("netease", enabled_only=True) is not None
    # 没有任何音源启用时，通配回落也不该命中
    _only(monkeypatch, "none")
    assert resolve("kuwo", enabled_only=True) is None and resolve("netease", enabled_only=True) is None


def test_gateway_wildcard_beats_unenabled_same_id_plugin(tmp_path, monkeypatch):
    """已启用的 musicdl 通配源段优先于未启用的同名插件，避免插件的 id 截走 musicdl 平台曲目。

    插件 id 与 musicdl 子平台名相同（如 kugou）时：插件未启用，musicdl 的
    online:kugou:… 仍归 musicdl；插件本身成为当前音源时，该源段归插件。
    """
    _install(tmp_path, "kugou")
    monkeypatch.setitem(p.CONF, "source", "")
    _only(monkeypatch, "musicdl_enabled")
    monkeypatch.setattr(p.SOURCE_GATEWAY, "registry", SourceRegistry(data_root=str(tmp_path)))
    p.SOURCE_GATEWAY.forget_plugins()
    try:
        resolve = p.SOURCE_GATEWAY.backend_for_source
        assert type(resolve("kugou")).__name__ == "MusicdlBackend"
        assert type(resolve("kuwo")).__name__ == "MusicdlBackend"
        # 插件启用后，该源段归插件
        monkeypatch.setattr(p.SOURCE_GATEWAY, "conf", {**p.CONF, "source": "kugou",
                                                       "source_plugin_url": "http://plugin.test"})
        assert type(resolve("kugou")).__name__ == "HttpSourceBackend"
        assert type(resolve("kuwo")).__name__ == "MusicdlBackend"
    finally:
        p.SOURCE_GATEWAY.forget_plugins()


def test_env_watch_keeps_legacy_flags_coherent_with_the_authoritative_key(tmp_path, monkeypatch):
    for key in ("source", *LEGACY):
        monkeypatch.setitem(p.CONF, key, p.CONF.get(key))
    for key in ("FNMUSIC_SOURCE", "FNMUSIC_NETEASE_ENABLED"):
        monkeypatch.setenv(key, "")
    _only(monkeypatch, "netease_enabled")
    env = tmp_path / ".env"

    env.write_text("FNMUSIC_SOURCE=lx\n", encoding="utf-8")
    changed = p._apply_env_hot_reload(str(env))
    assert "source" in changed and p.CONF["source"] == "lxmusic"
    assert [p.CONF[key] for key in LEGACY] == [False, False, True]
    assert p.SOURCE_GATEWAY.enabled_ids() == ("lxmusic",)

    # 手改旧开关不改权威键：权威键还在，它说了算
    env.write_text("FNMUSIC_SOURCE=lx\nFNMUSIC_NETEASE_ENABLED=true\n", encoding="utf-8")
    p._apply_env_hot_reload(str(env))
    assert p.CONF["netease_enabled"] is False and p.SOURCE_GATEWAY.enabled_ids() == ("lxmusic",)

    # 写得不合法（拼写错误）保留上一有效值；清空则回退旧开关
    env.write_text("FNMUSIC_SOURCE=netase\n", encoding="utf-8")
    assert "source" not in p._apply_env_hot_reload(str(env)) and p.CONF["source"] == "lxmusic"
    env.write_text("FNMUSIC_SOURCE=\nFNMUSIC_NETEASE_ENABLED=true\nFNMUSIC_LX_ENABLED=false\n", encoding="utf-8")
    p._apply_env_hot_reload(str(env))
    assert p.CONF["source"] == "" and p.SOURCE_GATEWAY.enabled_ids() == ("netease",)


# ---------------------------------------------------------------- 第三方音源 ----

@pytest.mark.anyio
async def test_plugin_search_info_and_lyric_flow_through_the_gateway(plugin):
    result = await p.search_track(request("晴天"))
    titles = [p.strip_source_tag(item.get("title") or "") for item in json.loads(result.body)["data"]["list"]]
    assert len(titles) >= 3 and titles[:3] == ["晴天 第1首", "晴天 第2首", "晴天 第3首"]
    guid, item = await _searched("晴天")
    assert guid == "online:qqmusic:ref-晴天-1" and p._source_enabled(guid)
    # meta 是音乐源的私有字段：宿主不解释，取流时原样回传
    assert item["meta"] == {"token": "tok-1", "encrypted": False, "relay": False}

    info = await p._fetch_online_info(request(), guid, include_lyric=False)
    assert info["title"] == "补全 第1首" and info["cover_url"].endswith("/cover/ref-晴天-1.jpg") and info["lyric"] == ""
    assert "[00:00.00]参考歌词" in (await p._online_info(request(), guid))["lyric"]
    assert await p.resolve_online_lyric(request(), guid) == "[00:00.00]参考歌词\n[00:03.00]第二行"
    assert p.read_lyric_cache(guid) == "[00:00.00]参考歌词\n[00:03.00]第二行"

    # 重搜经网关：不带平台参数的搜索落在同一个音乐源上
    _, entry = p._retained_track(request("晴天"), guid)
    assert await p._recover_source(request(), guid, entry) is True
    body = next(body for method, path, body in reversed(plugin.calls) if path == "/source/v1/search")
    assert body["query"] == "晴天" and "platforms" not in body


@pytest.mark.anyio
async def test_plugin_rate_limit_is_not_retried_as_an_empty_search(plugin, monkeypatch):
    attempts = []
    now = 100.0
    monkeypatch.setattr(source_gateway, "time", SimpleNamespace(monotonic=lambda: now))

    async def limited(*args, **kwargs):
        attempts.append(1)
        raise p.SourceError("rate_limited", retry_after=30, status_code=429)

    monkeypatch.setattr(plugin.backend, "cap_search", limited)
    monkeypatch.setitem(p.CONF, "search_empty_retry", 1)
    monkeypatch.setitem(p.CONF, "search_empty_retry_delay", 0)
    for keyword in ("one", "two"):
        entry = {"items": []}
        await p._aggregate_search(request(keyword), keyword, entry)
        assert entry["partial"] and not entry["items"]
    assert len(attempts) == 1
    assert await p.SOURCE_GATEWAY.call(plugin.backend, "track", track={"id": "ref-song-1"})
    now += 30
    with pytest.raises(p.SourceError, match="rate_limited"):
        await p.SOURCE_GATEWAY.call(plugin.backend, "search", query="three", limit=5)
    assert len(attempts) == 2


@pytest.mark.anyio
async def test_plugin_track_survives_optional_lyric_error(plugin, monkeypatch):
    async def unavailable(*args, **kwargs):
        raise p.SourceError("upstream_unavailable", capability="lyric")

    monkeypatch.setattr(plugin.backend, "cap_lyric", unavailable)
    info = await p._fetch_online_info(request(), "online:qqmusic:ref-song-1")
    assert info and info["title"] and info["lyric"] == ""


@pytest.mark.anyio
@pytest.mark.parametrize("uptime", [2.0, 100.0])
async def test_plugin_slot_mismatch_blocks_playback_and_transcoding(plugin, monkeypatch, uptime):
    monkeypatch.setattr(source_gateway, "time", SimpleNamespace(monotonic=lambda: uptime))
    monkeypatch.setenv("REFERENCE_ID", "other")
    guid = "online:qqmusic:ref-relay-1"
    req = _play(guid)
    result = await p._plugin_transcode_source(req, guid, plugin.backend)
    assert result == (None, None)
    assert await p._open_online_stream(req, guid, None) is None
    assert [path for _, path, _ in plugin.calls] == ["/source/v1/manifest"]


@pytest.mark.anyio
async def test_plugin_streams_relay_and_url_with_the_storable_flag(plugin, monkeypatch):
    monkeypatch.setitem(p.CONF, "play_quality", "lossless")
    # 直链交付走专用客户端：把它也接到参考音乐源上（不出网），并记录
    direct_calls: list[tuple[str, str, object]] = []
    monkeypatch.setattr(source_backend, "direct_client", _direct_to(direct_calls))
    req = p._synth_request({"authorization": "user"})

    async def play(query, expect_storable):
        # encrypted / relay 标记只在搜索结果里：先搜，曲目条目带着 meta 留在搜索缓存
        guid, _ = await _searched(query)
        opened = await p._open_online_stream(req, guid, None, quality_override="lossless", include_quality=True)
        assert opened is not None, plugin.calls
        resp, owned, ext, info, chunks, first, actual = opened
        body = first + b"".join([chunk async for chunk in chunks])
        await resp.aclose()
        if owned:
            await owned.aclose()
        assert (len(body), ext, actual) == (len(REFERENCE.AUDIO), "mp3", "lossless")
        # 是否允许落盘随响应带出
        assert is_storable(resp) is expect_storable
        assert resp.extensions.get(SOURCE_EXT) == "qqmusic"
        assert resp.extensions.get("fnmusic.storable") is expect_storable

    await play("晴天", True)
    assert [path for method, path, body in direct_calls] == ["/audio/ref-晴天-1"]
    # 加密格式：照常可播，但这条流申报不可存
    await play("encrypted", False)
    assert [path for method, path, body in direct_calls] == ["/audio/ref-晴天-1", "/audio/ref-encrypted-1"]
    # 中继交付：字节由音乐源服务自己转发，不经过直链客户端
    await play("relay", True)
    assert len(direct_calls) == 2 and ("GET", "/relay/ref-relay-1", None) in plugin.calls


@pytest.mark.anyio
async def test_unstorable_stream_plays_but_is_never_written_to_disk(plugin, monkeypatch, asgi_audio):
    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    monkeypatch.setitem(p.CONF, "fav_auto_bind", True)
    monkeypatch.setitem(p.CONF, "play_quality", "lossless")
    # 直连开关全开也不该影响第三方曲目：不走直连，更不能回 409
    for name in p._DIRECT_PLAY_CONF_KEYS.values():
        monkeypatch.setitem(p.CONF, name, True)
    finalized, fetched, after = [], [], []
    monkeypatch.setattr(p, "_tee_finalize", lambda *a, **k: finalized.append(a[1]) or {"deferred": True})
    monkeypatch.setattr(p, "_register_full_fetch", lambda *a, **k: fetched.append(a[1]))
    monkeypatch.setattr(p, "_auto_lyric_after_finalize", lambda *a, **k: after.append(a[1]))

    # 中继交付的加密格式：全程不经过直链客户端
    guid, item = await _searched("encrypted relay song")
    assert item["meta"]["encrypted"] is True and item["meta"]["relay"] is True
    assert await p._direct_redirect_response(_play(guid), guid) is None

    # 整轨播放：字节完整送达
    response = await p.stream_track(_play(guid))
    assert response.status_code == 200
    assert len(await asgi_audio(response)) == len(REFERENCE.AUDIO)
    assert not _files(p.CONF["cache_dir"], p.CONF["library_dir"], p.CONF["tee_save_dir"])
    assert (finalized, fetched, after) == ([], [], [])

    # 定长窗口客户端（另一个会话）：完整响应过不了 tee 写盘门，平时会注册后台整轨
    # 下载兜底；不可存的流没有可兜底的东西，不注册
    response = await p.stream_track(_play(guid, token="seeker", range_header="bytes=0-1023"))
    assert response.status_code == 206 and len(await asgi_audio(response)) == 1024
    assert fetched == []
    # 收藏自动绑定：后台整轨下载在所有档位都拿不到可存的流，按失败处理并进入冷却
    assert await p._full_fetch_download(guid, {"authorization": "user"}) is None
    assert _streams(plugin.calls)[-4:] == ["lossless", "exhigh", "higher", "standard"]
    assert len(p._full_fetch_failed) == 1 and finalized == []
    # APP 下载同样明确失败，且不产生产物
    task = {"guid": guid, "quality": "lossless", "target_quality": "lossless", "provider": "qqmusic",
            "generation": 0, "purpose": "download", "state": "waiting", "percent": 0,
            "downloadId": "dl-unstorable", "touched": 0.0, "started": 0.0}
    await p._dl_produce(task, {"authorization": "user"})
    assert task["state"] == "failed" and task["errmsg"] == "online source unavailable"
    assert not _files(p.CONF["cache_dir"], p.CONF["library_dir"], p.CONF["tee_save_dir"])
    # 转码分片也要写盘：不可存的流不作为转码输入
    assert await p._transcode_source(_play(guid), guid) == (None, None)


@pytest.mark.anyio
async def test_storable_plugin_stream_is_saved_like_builtin_ones(plugin, monkeypatch, asgi_audio):
    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    finalized = []
    monkeypatch.setattr(p, "_tee_finalize", lambda *a, **k: finalized.append(a[1]) or {"deferred": True})
    guid, _ = await _searched("relay song")

    data = await asgi_audio(await p.stream_track(_play(guid)))
    assert len(data) == len(REFERENCE.AUDIO)
    assert finalized == [guid]
    assert [path for method, path, body in plugin.calls if path.startswith("/relay/")] == ["/relay/ref-relaysong-1"]
    # 转码输入 = 音乐源服务上的中继路径（不带分段的 Range 头）
    src, headers = await p._transcode_source(_play(guid), guid)
    assert src.startswith("http://plugin.test/relay/ref-relaysong-1?q=")
    assert not {"range", "accept-encoding"} & {key.lower() for key in (headers or {})}


@pytest.mark.anyio
async def test_saving_downgrades_tier_by_tier_to_a_storable_one(plugin, monkeypatch):
    """高档位只有加密格式、低档位明文：播放照常取最高档，落盘逐级降到可存档位且不回升。"""
    monkeypatch.setenv("REFERENCE_ENCRYPTED_TIERS", "lossless")
    monkeypatch.setitem(p.CONF, "play_quality", "lossless")
    monkeypatch.setattr(p, "_dl_should_transcode", lambda *a, **k: False)
    finalized = []
    monkeypatch.setattr(p, "_tee_finalize", lambda *a, **k: finalized.append(a[1]) or {"deferred": True})
    monkeypatch.setattr(p, "_auto_lyric_after_finalize", lambda *a, **k: None)
    # 中继交付的曲目：全程不经过直链客户端
    guid, _ = await _searched("relay song")

    opened = await p._open_online_stream(
        p._synth_request({"authorization": "user"}), guid, None, include_quality=True)
    resp, owned, ext, info, chunks, first, actual = opened
    await resp.aclose()
    # 播放用途：最高档照常可播，只是不可存
    assert actual == "lossless" and is_storable(resp) is False

    # 后台整轨下载：跳过不可存的 lossless，取 exhigh
    await p._full_fetch_download(guid, {"authorization": "user"})
    assert _streams(plugin.calls) == ["lossless", "lossless", "exhigh"] and finalized == [guid]
    # APP 下载同理，实际档位如实记录
    task = {"guid": guid, "quality": "lossless", "target_quality": "lossless", "provider": "qqmusic",
            "generation": 0, "purpose": "download", "state": "waiting", "percent": 0,
            "downloadId": "dl-downgrade", "touched": 0.0, "started": 0.0}
    try:
        await p._dl_produce(task, {"authorization": "user"})
        assert task["state"] == "completed" and task["actual_quality"] == "exhigh"
    finally:
        for path in task.get("_owned_paths", ()):
            Path(path).unlink(missing_ok=True)
    assert _streams(plugin.calls) == ["lossless", "lossless", "exhigh", "lossless", "exhigh"]
