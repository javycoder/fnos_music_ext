"""音乐源规范 v1 核心包：清单校验、数据模型、线协议客户端、注册表、网关与一致性检查。

不启动任何真实服务；参考假音乐源（fixtures/reference_source）在进程内经
httpx.ASGITransport 访问，另起一个线程里的真实 uvicorn 端口给标准库实现的一致性
检查脚本使用。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from proxy.music_source import (
    HttpSourceBackend, ManifestError, SearchPage, SourceBackend, SourceClient, SourceEntry,
    SourceError, SourceGateway, SourceRegistry, StreamLocator, UnsupportedCapability,
    builtin_manifests, enabled_ids, item_from_wire, load_manifest, track_to_wire,
    validate_manifest,
)
from proxy.music_source import spec as source_spec

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "reference_source"
CHECKER = Path(__file__).resolve().parents[2] / "tools" / "check_source_contract.py"


def _reference_app():
    sys.path.insert(0, str(FIXTURE))
    try:
        from reference_source import app as reference
    finally:
        sys.path.remove(str(FIXTURE))
    return reference


@pytest.fixture
def reference():
    return _reference_app()


def _manifest(**overrides):
    data = json.loads((FIXTURE / "manifest.json").read_text(encoding="utf-8"))
    data.update(overrides)
    return data


# ---------------------------------------------------------------- 清单 ----

def test_builtin_manifests_pass_the_same_validation_as_plugins():
    manifests = builtin_manifests()
    assert set(manifests) == {"musicdl", "netease", "lxmusic"}
    for source_id, manifest in manifests.items():
        assert manifest.id == source_id
        assert manifest.runtime_kind == "builtin"
        assert manifest.selectable
        assert manifest.to_json() == validate_manifest(manifest.raw, builtin=True).raw
    # 行为零变化：内置三源今天交付的每条流都是明文音频，全部申报可存储
    for source_id, manifest in manifests.items():
        assert manifest.qualities and all(manifest.qualities.values()), source_id


def test_manifest_rejects_third_party_use_of_builtin_only_fields():
    with pytest.raises(ManifestError):
        validate_manifest(_manifest(runtime={"kind": "builtin", "entry": "x.y:app"}))
    with pytest.raises(ManifestError):
        validate_manifest(_manifest(id="netease"))
    with pytest.raises(ManifestError):
        validate_manifest(_manifest(id="official"))


@pytest.mark.parametrize("mutation, fragment", [
    (lambda data: data.__setitem__("specVersion", 2), "specVersion"),
    (lambda data: data.pop("id"), "id"),
    (lambda data: data.__setitem__("id", "Bad-Id"), "id"),
    (lambda data: data.__setitem__("capabilities", ["stream"]), "search"),
    (lambda data: data.__setitem__("capabilities", ["search", "teleport"]), "capabilities"),
    (lambda data: data.__setitem__("capabilities", ["search", "search", "stream", "track"]), "重复"),
    (lambda data: data.pop("qualities"), "qualities"),
    (lambda data: data.__setitem__("qualities", [{"quality": "lossless"}]), "storable"),
    (lambda data: data.__setitem__("qualities", [{"quality": "cd", "storable": True}]), "七档"),
    (lambda data: data.__setitem__("streamModes", []), "streamModes"),
    (lambda data: data.__setitem__("streamModes", ["carrier-pigeon"]), "streamModes"),
    (lambda data: data.__setitem__("runtime", {"kind": "python", "entry": "not an entry"}), "entry"),
    (lambda data: data.__setitem__("settings", [{"key": "FNMUSIC_X", "kind": "str", "label": "x"}]), "PLUGIN_"),
    (lambda data: data.__setitem__("settings", [{"key": "PLUGIN_A", "kind": "str", "label": "x"}]), "PLUGIN_"),
    (lambda data: data.__setitem__("settings", [{"key": "PLUGIN_AA", "kind": "enum", "label": "x",
                                                 "values": ["a"], "default": "b"}]), "default"),
    (lambda data: data.__setitem__("titlePrefix", "[QQ]"), "方括号"),
    (lambda data: data.__setitem__("titlePrefix", "Q\nQ"), "控制字符"),
    (lambda data: data.__setitem__("titlePrefix", "x" * 17), "超长"),
    (lambda data: data.__setitem__("titlePrefix", "VIP"), "内置标记"),
    (lambda data: data.__setitem__("version", "1.0 beta"), "version"),
    (lambda data: data.pop("version"), "version"),
])
def test_manifest_validation_reports_the_offending_field(mutation, fragment):
    data = _manifest()
    mutation(data)
    with pytest.raises(ManifestError) as caught:
        validate_manifest(data)
    assert fragment in str(caught.value)


def test_track_is_optional_for_a_main_source():
    minimal = validate_manifest({
        "specVersion": 1, "id": "tiny", "name": "t", "version": "1.0",
        "runtime": {"kind": "python", "entry": "t.app:app"}, "capabilities": ["search", "stream"],
        "qualities": [{"quality": "standard", "storable": True}], "streamModes": ["relay"],
    })
    assert minimal.selectable and minimal.pagination is False and minimal.account == {}
    lyrics_only = validate_manifest({
        "specVersion": 1, "id": "tiny", "name": "t", "version": "1.0",
        "runtime": {"kind": "python", "entry": "t.app:app"}, "capabilities": ["lyric"],
    })
    assert not lyrics_only.selectable and lyrics_only.qualities == {}


def test_manifest_version_is_validated_before_errors_are_raised():
    """version 不合法必须和其余字段一样被拒绝（此前在错误汇总之后校验，错误被吞掉）。"""
    for bad in ("1.0 beta", "", None, 1, "x" * 40):
        data = _manifest()
        if bad is None:
            data.pop("version", None)
        else:
            data["version"] = bad
        with pytest.raises(ManifestError) as caught:
            validate_manifest(data)
        assert "version" in str(caught.value)


def test_manifest_title_prefix_is_optional():
    """titlePrefix：第三方音乐源声明的搜索结果来源标记；不写就不加任何标记。"""
    assert validate_manifest(_manifest()).title_prefix == ""
    assert validate_manifest(_manifest()).title_tag == ""
    # 首尾空白去掉；方括号与结尾空格由宿主补齐
    declared = validate_manifest(_manifest(titlePrefix="  QQ 音乐 "))
    assert declared.title_prefix == "QQ 音乐"
    assert declared.title_tag == "[QQ 音乐] "
    assert declared.to_json()["titlePrefix"] == "  QQ 音乐 "   # 清单原样对外，不改动作者的内容
    # 中文与 16 个字符的上限
    assert validate_manifest(_manifest(titlePrefix="x" * 16)).title_prefix == "x" * 16


def test_manifest_storable_must_be_explicit_per_tier():
    manifest = validate_manifest(_manifest())
    assert manifest.qualities == {"standard": True, "higher": True, "exhigh": True,
                                  "lossless": True, "hires": False}
    assert manifest.storable_qualities == ("standard", "higher", "exhigh", "lossless")
    assert manifest.storable("hires") is False


def test_load_manifest_reports_missing_file():
    with pytest.raises(ManifestError):
        load_manifest(FIXTURE / "missing" / "manifest.json")


# ---------------------------------------------------------------- 模型 ----

def test_item_from_wire_normalizes_and_rejects_structural_garbage():
    item = item_from_wire({"id": " 42 ", "title": "歌", "duration_s": "3.5", "file_size": None,
                           "artists": "A", "meta": {"k": "v"}, "unknown": 1}, "qqmusic")
    assert item == {
        "id": "42", "source": "qqmusic", "title": "歌", "version": "", "artist": "",
        "artist_id": "", "album": "", "album_id": "", "ext": "", "cover_url": "",
        "artists": ["A"], "qualities": [], "duration_s": 3.5, "file_size": 0, "lyric": "",
        "meta": {"k": "v"},
    }
    # id 含冒号会挤走在线 GUID 的源段；无标题的条目整条丢弃
    assert item_from_wire({"id": "a:b", "title": "x"}, "qqmusic") is None
    assert item_from_wire({"id": "a", "title": ""}, "qqmusic") is None
    assert item_from_wire("junk", "qqmusic") is None


@pytest.mark.parametrize("invalid", ["NaN", "1e999", float("-inf"), 10 ** 400])
def test_invalid_track_numbers_do_not_break_a_search_page(invalid):
    page = SearchPage.from_wire({"items": [
        {"id": "one", "title": "a", "duration_s": invalid, "file_size": "1e999"},
        {"id": "two", "title": "b", "duration_s": 12, "file_size": 42},
    ], "total": "1e999"}, "qqmusic")
    assert page.total is None
    assert [(item["duration_s"], item["file_size"]) for item in page.items] == [(0.0, 0), (12, 42)]


def test_track_round_trip_preserves_meta():
    item = {"id": "a", "source": "qqmusic", "title": "t", "meta": {"mid": "m1"}, "file_size": 5}
    wire = track_to_wire(item)
    assert wire["meta"] == {"mid": "m1"} and wire["file_size"] == 5 and "source" not in wire
    assert item_from_wire(wire, "qqmusic")["meta"] == {"mid": "m1"}


@pytest.mark.parametrize("locator", [
    {"kind": "url", "url": "https://x/a.mp3"},
    {"kind": "relay", "path": "/audio/1"},
])
def test_stream_locator_missing_storable_means_false(locator):
    assert StreamLocator.from_wire(locator).storable is False
    assert StreamLocator.from_wire({**locator, "storable": "true"}).storable is False
    assert StreamLocator.from_wire({**locator, "storable": True}).storable is True


@pytest.mark.parametrize("locator", [
    {}, {"kind": "magic"}, {"kind": "url"}, {"kind": "url", "url": "ftp://x/a"},
    {"kind": "relay"}, {"kind": "relay", "path": "//evil/a"}, {"kind": "relay", "path": "audio"},
])
def test_stream_locator_rejects_unusable_addresses(locator):
    with pytest.raises(ValueError):
        StreamLocator.from_wire(locator)


def test_stream_locator_parses_optional_fields_tolerantly():
    locator = StreamLocator.from_wire({
        "kind": "url", "url": "https://x/a.flac", "storable": True, "ext": ".FLAC", "size": "12",
        "expires_at": 1900000000, "headers": {"Referer": "https://x/"}, "quality": "lossless",
    })
    assert (locator.ext, locator.size, locator.expires_at, locator.quality) == ("flac", 12, 1900000000.0, "lossless")
    assert locator.headers == {"Referer": "https://x/"} and locator.relay is False
    assert StreamLocator.from_wire({"kind": "url", "url": "https://x/a", "size": 0}).size is None


def test_search_page_partial_flag_covers_errors_object():
    page = SearchPage.from_wire({"items": [{"id": "1", "title": "a"}, "bad"], "errors": {"kw": "timeout"},
                                 "has_more": True, "total": "9"}, "qqmusic")
    assert [item["id"] for item in page.items] == ["1"] and page.partial is True
    assert page.has_more is True and page.total == 9


# ---------------------------------------------------------------- 线协议 ----

def _transport(reference, handler=None):
    async def dispatch(request: httpx.Request) -> httpx.Response:
        if handler is not None:
            replaced = handler(request)
            if replaced is not None:
                return replaced
        return await _asgi(reference.app, request)
    return httpx.MockTransport(dispatch)


async def _asgi(app, request: httpx.Request) -> httpx.Response:
    response = await httpx.AsyncClient(transport=httpx.ASGITransport(app=app)).send(request)  # type: ignore[arg-type]
    return response


def _client(reference, handler=None):
    return SourceClient("http://source.test", http=_http(reference, handler, "http://source.test"))


def _http(reference, handler=None, url="http://plugin.test"):
    return httpx.AsyncClient(base_url=url, transport=_transport(reference, handler))


def test_client_unwraps_envelope_and_maps_failures(reference):
    async def run():
        client = _client(reference, lambda request: None)
        health = asyncio.get_running_loop()
        assert (await client.health())["ok"] is True
        data = await client.call("search", {"query": "周杰伦", "limit": 3})
        assert data["ok"] is True and len(data["items"]) == 3
        data = await client.call("catalog", {"x": 1}, op="echo")
        assert data == {"ok": True, "x": 1}
        with pytest.raises(SourceError) as caught:
            await client.call("catalog", {"op": "nope"})
        assert caught.value.code == "unsupported"
        with pytest.raises(SourceError) as caught:
            await client.call("search", {})
        assert (caught.value.code, caught.value.capability) == ("invalid_request", "search")
        with pytest.raises(SourceError) as caught:
            await client.call("teleport", {})
        assert caught.value.code == "unsupported"
        with pytest.raises(SourceError) as caught:
            await client.call("stream", {}, op="x")
        assert caught.value.op == "x"
    asyncio.run(run())


@pytest.mark.parametrize("response, code", [
    (httpx.Response(500, text="boom"), "upstream_unavailable"),
    (httpx.Response(503, json={"ok": False, "error": {"code": "rate_limited", "retry_after": 7}}), "rate_limited"),
    (httpx.Response(429, json={"error": {"code": "made-up", "message": "slow"}}), "rate_limited"),
    (httpx.Response(404, json={"ok": False, "error": {"code": "not_found"}}), "not_found"),
    (httpx.Response(409), "quality_unavailable"),
    (httpx.Response(200, text="<html>"), "invalid_request"),
    (httpx.Response(200, json=[1, 2]), "invalid_request"),
])
def test_client_normalizes_every_failure_to_a_known_code(reference, response, code):
    async def run():
        client = _client(reference, lambda request: response)
        with pytest.raises(SourceError) as caught:
            await client.call("search", {"query": "x"})
        assert caught.value.code == code
    asyncio.run(run())


def test_client_timeout_and_transport_errors_are_upstream_unavailable():
    def hang(request):
        raise httpx.ReadTimeout("slow", request=request)

    def drop(request):
        raise httpx.ConnectError("refused", request=request)

    async def run():
        for handler in (hang, drop):
            with pytest.raises(SourceError) as caught:
                await _client(None, handler).call("search", {"query": "x"})
            assert caught.value.code == "upstream_unavailable"
    asyncio.run(run())


def test_source_error_serializes_to_wire_envelope():
    assert SourceError("no_permission", "未登录").to_wire() == {
        "ok": False, "error": {"code": "no_permission", "message": "未登录"}}
    assert SourceError("nonsense").code == "upstream_unavailable"


# ---------------------------------------------------------------- 后端 ----

def test_http_backend_typed_methods(reference):
    backend = HttpSourceBackend(validate_manifest(_manifest()), _client(reference))

    async def run():
        page = await backend.search("晴天", limit=2, page=2)
        assert isinstance(page, SearchPage) and len(page.items) == 2
        assert all(item["source"] == "reference" and item["id"].startswith("ref-") for item in page.items)
        item = page.items[0]
        detail = await backend.track({**item, "meta": {"token": "keep"}})
        assert detail["cover_url"].endswith(".jpg") and detail["meta"] == {"token": "keep"}
        assert detail["id"] == item["id"] and detail["title"]
        with pytest.raises(SourceError) as caught:
            await backend.track({"id": "nope", "title": "x"})
        assert caught.value.code == "not_found"
        result = await backend.stream(item, "lossless")
        assert result.locator.kind == "url" and result.locator.storable is True
        assert result.quality == "lossless" and result.locator.url.startswith("http://")
        with pytest.raises(SourceError) as caught:
            await backend.stream(item, "hires")
        assert caught.value.code == "quality_unavailable"
        encrypted = (await backend.search("encrypted song", limit=1)).items[0]
        assert (await backend.stream(encrypted, "lossless")).locator.storable is False
        relay = (await backend.search("relay song", limit=1)).items[0]
        locator = (await backend.stream(relay, "standard")).locator
        assert locator.relay and locator.path.startswith("/relay/")
        lyrics = await backend.lyric(item)
        assert "[00:00.00]参考歌词" in lyrics.lyric and lyrics.tlyric
        assert (await backend.lyric({**item, "id": "ref-x-2"})) is None
        with pytest.raises(UnsupportedCapability):
            await backend.invoke("account")
    asyncio.run(run())


def test_backend_dispatch_rejects_undeclared_or_unimplemented_capabilities(reference):
    class Partial(SourceBackend):
        async def cap_search(self, request, **kwargs):
            return SearchPage([])

    manifest = validate_manifest({"specVersion": 1, "id": "partial", "name": "p", "version": "1",
                                  "runtime": {"kind": "python", "entry": "p.app:app"},
                                  "capabilities": ["search", "catalog"], "streamModes": [],
                                  "qualities": []})
    backend = Partial(manifest)
    assert not manifest.selectable and backend.implements("search") and not backend.implements("lyric")
    assert not backend.implements("catalog", "toplist")
    with pytest.raises(UnsupportedCapability):
        asyncio.run(backend.invoke("catalog", "toplist"))


# ---------------------------------------------------------------- 注册表 ----

def _install_plugin(root: Path, source_id: str, manifest: dict | None) -> Path:
    target = root / "music-sources" / source_id
    target.mkdir(parents=True)
    if manifest is not None:
        (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (target / ".installed").write_text(json.dumps({"installed_at": "2026-12-14T22:00:00+08:00"}), encoding="utf-8")
    return target


@pytest.fixture
def slot(monkeypatch):
    """让参考音乐源在槽位上自报为 qqmusic（身份校验的默认场景）。"""
    monkeypatch.setenv("REFERENCE_ID", "qqmusic")


def test_registry_lists_builtins_and_follows_install_uninstall(tmp_path):
    root = tmp_path / "data"
    registry = SourceRegistry(data_root=str(root))
    assert [entry.id for entry in registry.entries().values()] == ["lxmusic", "musicdl", "netease"]
    before = registry.revision()

    _install_plugin(root, "qqmusic", _manifest(id="qqmusic", runtime={"kind": "python", "entry": "q.app:app"}))
    assert "qqmusic" in registry.entries() and registry.revision() != before
    entry = registry.get("qqmusic")
    assert entry.kind == "plugin" and entry.selectable and entry.installed_at.startswith("2026-12-14")
    assert entry.path == str(root / "music-sources" / "qqmusic")
    assert entry.describe()["selectable"] is True

    # 目录与清单 id 不一致 → 列出但不可选，附原因
    _install_plugin(root, "other", _manifest(id="mismatch", runtime={"kind": "python", "entry": "o.app:app"}))
    assert "id" in registry.get("other").error and not registry.get("other").selectable
    broken = _install_plugin(root, "broken", None)
    assert "缺少" in registry.get("broken").error

    shutil.rmtree(broken)
    shutil.rmtree(root / "music-sources" / "other")
    shutil.rmtree(root / "music-sources" / "qqmusic")
    assert [entry.id for entry in registry.entries().values()] == ["lxmusic", "musicdl", "netease"]
    assert registry.revision() == before


def test_registry_alias_and_missing(tmp_path):
    registry = SourceRegistry(data_root=str(tmp_path))
    assert registry.get("musicbox").id == "netease" and registry.get("lx").id == "lxmusic"
    assert registry.get("nope") is None and registry.get("") is None


# ---------------------------------------------------------------- 网关 ----

def _gateway(tmp_path, **conf):
    return SourceGateway(conf, registry=SourceRegistry(data_root=str(tmp_path)))


def test_enabled_ids_prefers_authoritative_key_over_legacy_flags():
    known = {"musicdl", "netease", "lxmusic", "qqmusic"}
    assert enabled_ids({"source": "qqmusic", "netease_enabled": True}, known) == ("qqmusic",)
    assert enabled_ids({"source": "musicbox", "musicdl_enabled": True, "lx_enabled": True}, known) == ("netease",)
    assert enabled_ids({"source": "lx", "lx_enabled": False}, known) == ("lxmusic",)
    # 权威键指向未知音源（拼写错误 / 插件被手工删除）：视同未配置，回退旧开关
    assert enabled_ids({"source": "netase", "lx_enabled": True}, known) == ("lxmusic",)
    assert enabled_ids({"source": "qqmusic", "netease_enabled": True}, {"musicdl"}) == ("netease",)
    assert enabled_ids({"lx_enabled": True, "netease_enabled": True}, known) == ("netease", "lxmusic")
    assert enabled_ids({}, known) == ()


def test_gateway_resolves_builtin_plugin_and_disabled_sources(tmp_path, reference, slot):
    class FakeBuiltin(SourceBackend):
        async def cap_search(self, request, **kwargs):
            return SearchPage([])

    gateway = _gateway(tmp_path, musicdl_enabled=True)
    gateway.register_builtin(FakeBuiltin(builtin_manifests()["musicdl"]))
    assert gateway.primary_id() == "musicdl" and gateway.is_enabled("MUSICDL")
    assert gateway.backend("netease") is None  # 未启用
    assert gateway.backend("nope") is None      # 未登记
    assert gateway.enabled_for("search") == [gateway.backend("musicdl")]
    # 权威键指向尚未安装的音源：视同未配置，回退旧开关
    gateway = _gateway(tmp_path, source="qqmusic", musicdl_enabled=True)
    gateway.register_builtin(FakeBuiltin(builtin_manifests()["musicdl"]))
    assert gateway.primary_id() == "musicdl"

    _install_plugin(tmp_path, "qqmusic", _manifest(id="qqmusic", runtime={"kind": "python", "entry": "q.app:app"}))
    gateway = SourceGateway({"source": "qqmusic", "source_plugin_url": "http://plugin.test"},
                            registry=SourceRegistry(data_root=str(tmp_path)),
                            http_factory=lambda url: _http(reference, None, url))
    backend = gateway.backend("qqmusic")
    assert isinstance(backend, HttpSourceBackend) and gateway.backend("qqmusic") is backend
    assert gateway.backend("musicdl") is None  # 单选：选了插件，内置不再启用
    assert gateway.has("qqmusic", "search") and not gateway.has("qqmusic", "account")
    assert [item.id for item in gateway.enabled_for("lyric")] == ["qqmusic"]
    assert gateway.slot_occupied_by("musicdl") is True and gateway.slot_occupied_by("qqmusic") is False

    async def run():
        items = (await backend.search("稻香", limit=2)).items
        assert len(items) == 2 and items[0]["source"] == "qqmusic"
        # 通用入口返回线协议数据对象；内置走登记的进程内适配器，不做身份校验
        assert (await gateway.call(backend, "catalog", "echo", k=1))["k"] == 1
        builtin = FakeBuiltin(builtin_manifests()["musicdl"])
        assert (await gateway.call(builtin, "search", query="x", limit=1)).items == []
        with pytest.raises(UnsupportedCapability):
            await gateway.call(backend, "account", "status")
    asyncio.run(run())


def test_gateway_verifies_plugin_slot_identity_and_opens_circuit(tmp_path, reference, slot):
    _install_plugin(tmp_path, "qqmusic", _manifest(id="qqmusic", runtime={"kind": "python", "entry": "q.app:app"}))

    def foreign(request: httpx.Request) -> httpx.Response | None:
        if request.url.path == "/source/v1/manifest":
            return httpx.Response(200, json={**reference.MANIFEST, "id": "someone-else"})
        return None

    def down(request: httpx.Request) -> httpx.Response | None:
        if request.url.path == "/source/v1/manifest":
            raise httpx.ConnectError("refused", request=request)
        return None

    async def run():
        # 槽位上跑着别的音源 / 插件进程没起来：都按不可用处理，并进入熔断窗口
        for handler in (foreign, down):
            gateway = SourceGateway({"source": "qqmusic", "source_plugin_url": "http://plugin.test"},
                                    registry=SourceRegistry(data_root=str(tmp_path)),
                                    http_factory=lambda url, h=handler: _http(reference, h, url))
            backend = gateway.backend("qqmusic")
            with pytest.raises(SourceError) as caught:
                await gateway.call(backend, "search", query="x", limit=1)
            assert caught.value.code == "upstream_unavailable"
            with pytest.raises(SourceError):
                await gateway.ensure_ready(backend)
            gateway._down.clear()
            gateway._verified[backend.id] = time.monotonic()  # 已核实：放行
            assert len((await backend.search("x", limit=1)).items) == 1
    asyncio.run(run())


def test_gateway_normalizes_backend_crashes_and_leaks_no_secrets_in_logs(tmp_path, caplog):
    class Exploding(SourceBackend):
        async def cap_search(self, request, **kwargs):
            raise RuntimeError("cookie=SECRET; url=https://cdn/x?sign=abc")

    gateway = _gateway(tmp_path, source="musicdl")
    backend = Exploding(builtin_manifests()["musicdl"])
    with caplog.at_level("INFO", logger="fnmusic_sources"):
        with pytest.raises(SourceError) as caught:
            asyncio.run(gateway.call(backend, "search", query="x", limit=1))
    assert caught.value.code == "upstream_unavailable"
    assert "SECRET" not in caplog.text and "sign=abc" not in caplog.text
    assert "source=musicdl capability=search" in caplog.text


def test_plugin_search_results_show_only_the_declared_prefix(tmp_path, reference, slot, monkeypatch):
    """走完整链路（线协议 → 条目 → 搜索结果显示）：第三方音乐源的来源标记只认清单 titlePrefix。"""
    import proxy.app as pa

    def shown_titles(folder: str, manifest: dict) -> list[str]:
        # 每个场景用各自的数据卷（安装辅助函数要求目录不存在）
        root = tmp_path / folder
        registry = SourceRegistry(data_root=str(root))
        _install_plugin(root, "qqmusic", manifest)
        # 显示标记时查的是应用主体里那个音乐源入口对象的注册表，换成同一个数据卷
        monkeypatch.setattr(pa.SOURCE_GATEWAY, "registry", registry)
        gateway = SourceGateway({"source": "qqmusic", "source_plugin_url": "http://plugin.test"},
                                registry=registry, http_factory=lambda url: _http(reference, None, url))
        page = asyncio.run(gateway.backend("qqmusic").search("稻香", limit=2))
        # 与搜索接口下发前 merge_online_tracks 的调用方式一致
        return [pa.build_online_track(item, mark_source=True)["title"] for item in page.items]

    assert shown_titles("declared", _manifest(id="qqmusic", titlePrefix="REF")) == [
        "[REF] 稻香 第1首", "[REF] 稻香 第2首"]
    # 不声明 titlePrefix：不加任何标记（此前会冒用 musicdl 的 [dl]）
    assert shown_titles("bare", _manifest(id="qqmusic")) == ["稻香 第1首", "稻香 第2首"]


def test_spec_constants_match_the_document():
    text = (Path(__file__).resolve().parents[2] / "docs" / "MUSIC_SOURCE_SPEC.md").read_text(encoding="utf-8")
    for capability in source_spec.CAPABILITIES:
        assert f"`{capability}`" in text
    for code in source_spec.ERROR_CODES:
        assert f"`{code}`" in text
    assert f"specVersion = {source_spec.SPEC_VERSION}" in text
    # 规范里写明了来源标记字段与它的格式限制
    assert "`titlePrefix`" in text and f"{source_spec.TITLE_PREFIX_MAX}" in text


# ------------------------------------------------- 一致性检查脚本（真实端口）----

@pytest.fixture(scope="module")
def reference_port():
    """在线程里用真实 uvicorn 起参考音乐源，给仅标准库的检查脚本访问。"""
    import uvicorn

    app = _reference_app().app
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    yield port
    server.should_exit = True
    thread.join(timeout=5)


def _checker() -> object:
    spec = importlib.util.spec_from_file_location("check_source_contract", CHECKER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_contract_checker_passes_against_the_reference_source(reference_port, monkeypatch):
    checker = _checker()
    report = []
    monkeypatch.setattr(sys, "stdout", _Capture(report))
    code = checker.main(["--base-url", f"http://127.0.0.1:{reference_port}", "--query", "周杰伦",
                         "--manifest", str(FIXTURE / "manifest.json"), "--json", "--probe-audio"])
    rows = json.loads("".join(report))["rows"]
    assert code == 0, rows
    names = {row["name"] for row in rows if row["ok"] and not row["skipped"]}
    assert {"manifest", "health", "search", "track", "stream.standard", "stream.lossless",
            "stream.download", "lyric", "audio"} <= names
    assert all(row["ok"] for row in rows)


def test_contract_checker_flags_broken_sources(reference_port, monkeypatch):
    checker = _checker()
    monkeypatch.setenv("REFERENCE_DENY", "1")
    report = []
    monkeypatch.setattr(sys, "stdout", _Capture(report))
    code = checker.main(["--base-url", f"http://127.0.0.1:{reference_port}", "--query", "x", "--json"])
    rows = {row["name"]: row for row in json.loads("".join(report))["rows"]}
    assert code == 0  # 无权益是合理结果，不算违约
    assert rows["stream.standard"]["ok"] and "no_permission" in rows["stream.standard"]["detail"]
    monkeypatch.delenv("REFERENCE_DENY")

    monkeypatch.setenv("REFERENCE_NOT_READY", "1")
    report = []
    monkeypatch.setattr(sys, "stdout", _Capture(report))
    assert checker.main(["--base-url", f"http://127.0.0.1:{reference_port}", "--json"]) == 1
    rows = {row["name"]: row for row in json.loads("".join(report))["rows"]}
    assert rows["health"]["ok"] is False
    monkeypatch.delenv("REFERENCE_NOT_READY")
    assert checker.main(["--base-url", "http://127.0.0.1:1", "--json"]) == 2


def test_locator_validator_catches_missing_storable_and_bad_kind():
    checker = _checker()
    assert any("storable" in row for row in checker._locator_errors({"kind": "url", "url": "https://x/a"}))
    assert checker._locator_errors({"kind": "url", "url": "https://x/a", "storable": True}) == []
    assert checker._locator_errors({"kind": "relay", "path": "audio", "storable": False})


class _Capture:
    def __init__(self, sink: list) -> None:
        self.sink = sink

    def write(self, text: str) -> int:
        self.sink.append(text)
        return len(text)

    def flush(self) -> None:
        pass
