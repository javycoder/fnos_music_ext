"""Adversarial proxy tests: synthetic clients, temporary cache only."""
import asyncio
import importlib
import logging
import os
import time

import httpx
import pytest
from starlette.requests import Request

p = importlib.import_module("proxy.app")
fake_official_guid = p.fake_official_guid


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    p._SEARCH_CACHE.clear()
    p.reset_source_search_gates()
    for key in ("cache_dir", "library_dir", "fav_dir"):
        monkeypatch.setitem(p.CONF, key, str(tmp_path / key))
    monkeypatch.setitem(p.CONF, "music_db", str(tmp_path / "missing.db"))
    monkeypatch.setitem(p.CONF, "search_debounce_s", 0.0)
    # 本文件验证"续传关闭（旧契约）"下的行为：无分离下载器、中断不留 part。
    # 切歌续传（handoff）的新行为由 test_official_bind.py 覆盖。
    monkeypatch.setitem(p.CONF, "tee_handoff_max", 0)
    for key in ("musicdl_enabled", "netease_enabled", "lx_enabled"):
        monkeypatch.setitem(p.CONF, key, True)
    for attr in ("upstream_client", "musicdl_client", "musicbox_client", "lx_client"):
        monkeypatch.setattr(p.app.state, attr, None, raising=False)
    yield
    p.reset_source_search_gates()
    p._SEARCH_CACHE.clear()


def request(query="", token="a"):
    return Request({"type": "http", "method": "GET", "path": "/music/api/v1/search/track",
                    "query_string": query.encode(), "headers": [(b"authorization", token.encode())],
                    "app": p.app, "scheme": "http", "server": ("test", 80)})


def song(sid, title="Song", duration=200, **kw):
    return {"id": sid, "source": sid.split(":")[0], "title": title,
            "artist": "Artist", "duration_s": duration, **kw}


def session(req, items):
    entry = {"items": items, "pages": {}, "cursor": 0, "keyword": "Song", "ts": time.time(),
             "credentials": p._credential_scope(req)}
    p._SEARCH_CACHE["test"] = entry
    return entry


@pytest.mark.anyio
async def test_livez_never_constructs_dependency_clients(monkeypatch):
    def forbidden(*args):
        pytest.fail("liveness must not touch dependencies")
    for name in ("get_upstream_client", "get_musicdl_client", "get_musicbox_client", "get_lx_client"):
        monkeypatch.setattr(p, name, forbidden)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=p.app), base_url="http://local.test",
    ) as client:
        response = await client.get("/_ext/livez")
    assert response.json() == {"ok": True, "service": "fnmusic-ext", "pid": os.getpid()}


@pytest.mark.anyio
async def test_health_concurrent_wall_clock_budget(monkeypatch):
    started = []
    async def stalled(req):
        started.append(time.monotonic())
        await asyncio.sleep(30)
    clients = []
    for getter in ("get_upstream_client", "get_musicdl_client", "get_musicbox_client", "get_lx_client"):
        client = httpx.AsyncClient(transport=httpx.MockTransport(stalled), base_url="http://test")
        clients.append(client)
        monkeypatch.setattr(p, getter, lambda app, c=client: c)
    before = time.monotonic()
    result = await p.ext_healthz(request())
    elapsed = time.monotonic() - before
    assert 2.3 < elapsed < 2.65
    assert len(started) == 4 and max(started) - min(started) < .1
    assert not result["ok"] and result["degraded"]
    assert all(x["error"] == "TimeoutError" for x in result["details"].values())
    for client in clients:
        await client.aclose()


@pytest.mark.anyio
async def test_health_one_source_suffices_but_reports_degradation(monkeypatch):
    for getter, status, payload in [("get_upstream_client", 401, {}), ("get_musicdl_client", 200, {"ok": True}),
                                  ("get_musicbox_client", 200, {"ok": False, "reason": "offline"})]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req, s=status, d=payload: httpx.Response(s, json=d)), base_url="http://test")
        monkeypatch.setattr(p, getter, lambda app, c=client: c)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    result = await p.ext_healthz(request())
    assert result["ok"] and result["degraded"]
    assert result["musicbox"] == "fail" and result["lxmusic"] == "disabled"
    assert result["details"]["musicbox"]["dependency"]["reason"] == "offline"


@pytest.mark.parametrize("initial, second_prefix", [(1, "[music box] "), (3, "[dl] ")])
def test_online_window_local_first_layout_and_local_duplicates(initial, second_prefix, monkeypatch):
    """本地优先全局布局：在线条目在 items 上连续分页、不重不漏；本地重复由 merge 过滤。"""
    monkeypatch.setitem(p.CONF, "online_limit", 3)
    raw = [song(f"kuwo:{i}", str(i)) for i in range(initial)] + [song(f"netease:{i}", str(i)) for i in range(5)]
    entry = session(request(), p.deduplicate_online_items(raw))
    items = [x["title"] for x in entry["items"]]
    # local_total=0（上游无本地条目）：翻页走完整个在线段（dedup 后同名条目已合并）
    walked: list[str] = []
    page = 1
    while True:
        window = p._online_window(entry, page, 2, local_total=0)
        if not window:
            break
        walked.extend(x["title"] for x in window)
        page += 1
        assert page < 20
    assert walked == items
    # 本地重复过滤不影响窗口本身（过滤发生在 merge_online_tracks）；
    # 追加的在线条目带来源标记（首条与本地重复被过滤，第二带对应源前缀）
    envelope = {"data": {"list": [{"title": walked[0], "artist": "Artist"}], "total": 1}}
    window = p._online_window(entry, 1, 2, local_total=0)
    merged = p.merge_online_tracks(envelope, window, selected=True)
    assert [x["title"] for x in merged["data"]["list"]] == [walked[0], second_prefix + walked[1]]


def test_online_window_local_pages_have_no_online_items():
    """纯本地页（分页区间未触及在线段）在线切片为空；边界页拼接本地尾部与在线头部。"""
    entry = session(request(), [song(f"kuwo:{i}", str(i)) for i in range(5)])
    # 本地 4 条、size 2：第 1-2 页纯本地，第 3 页起是在线段（无拼接边界，整页在线）
    assert p._online_window(entry, 1, 2, local_total=4) == []
    assert p._online_window(entry, 2, 2, local_total=4) == []
    assert [x["title"] for x in p._online_window(entry, 3, 2, local_total=4)] == ["0", "1"]
    assert [x["title"] for x in p._online_window(entry, 4, 2, local_total=4)] == ["2", "3"]
    # 本地不满一页：首页 = 本地 1 条 + 在线 1 条（窗口只给在线头部 1 条）
    assert [x["title"] for x in p._online_window(entry, 1, 2, local_total=1)] == ["0"]
    assert [x["title"] for x in p._online_window(entry, 2, 2, local_total=1)] == ["1", "2"]


def test_strict_identity_alternatives_and_scope(monkeypatch):
    original = song("kuwo:1")
    variants = [song("netease:1"), song("lx:kg:1", duration=230), song("lx:kg:2", title="Song (Live)"),
                song("lx:kg:3", version="remix"), song("lx:kg:4", duration=0)]
    merged = p.deduplicate_online_items([original] + variants)
    assert len(merged) == 5
    assert merged[0]["_alternatives"] == [variants[0]]
    assert p._search_scope(request("page=1&size=2")) == p._search_scope(request("page=2&size=2"))
    assert p._search_scope(request(token="a")) != p._search_scope(request(token="b"))
    old = p._search_scope(request())
    monkeypatch.setitem(p.CONF, "online_sources", "Other")
    assert p._search_scope(request()) != old
    assert p._search_ttl({"items": [original]}) > p._search_ttl({"items": [original], "partial": True}) > p._search_ttl({"items": []})
    assert p._search_ttl({"items": [], "partial": True}) == p._search_ttl({"items": []})


@pytest.mark.anyio
async def test_search_timeout_returns_local_and_drops_late_online(monkeypatch):
    """到点还没有在线结果就放弃这次搜索，晚到的歌曲不能再写进缓存。"""
    monkeypatch.setitem(p.CONF, "search_timeout", 0.08)
    monkeypatch.setitem(p.CONF, "search_debounce_s", 0.0)
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)

    release = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(*args):
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
        return {"items": [song("kuwo:1")]}

    monkeypatch.setattr(p, "fetch_musicdl_search", slow)
    p.app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"code": 0, "data": {"list": [{"guid": "local:1", "title": "本地"}], "total": 1}})),
        base_url="http://test")
    import json
    try:
        body = json.loads((await asyncio.wait_for(p.search_track(request("q=Song")), 2)).body)
        guids = [item["guid"] for item in body["data"]["list"]]
        assert guids == ["local:1"]
        entry = next(iter(p._SEARCH_CACHE.values()))
        await asyncio.wait_for(cancelled.wait(), 2)
        assert entry.get("abandoned") is True
        assert not entry["task"].done()
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(entry["task"], return_exceptions=True), 2)
    assert entry["items"] == []
    assert not any(item.get("id") == "kuwo:1" for item in entry["items"])


@pytest.mark.anyio
async def test_all_sources_failed_empty_not_cached_and_retried(monkeypatch):
    """全源失败（source busy/熔断）交回的 0 条不进缓存：同词重搜立即重新聚合拿到在线结果。"""
    monkeypatch.setitem(p.CONF, "search_timeout", 1.0)
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)

    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": True, "items": [], "errors": {
                "KuwoMusicClient": "source busy (previous search still running); retry later",
                "MiguMusicClient": "circuit breaker open"}}
        return {"ok": True, "items": [song("kuwo:1")]}

    monkeypatch.setattr(p, "fetch_musicdl_search", flaky)
    p.app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"code": 0, "data": {"list": [{"guid": "local:1", "title": "本地"}], "total": 1}})),
        base_url="http://test")

    import json
    body = json.loads((await p.search_track(request("q=Song"))).body)
    assert [item["guid"] for item in body["data"]["list"]] == ["local:1"]
    entry = next(iter(p._SEARCH_CACHE.values()))
    await asyncio.wait({entry["task"]})
    assert entry["items"] == []
    assert entry["ts"] == 0

    body2 = json.loads((await p.search_track(request("q=Song"))).body)
    guids = [item["guid"] for item in body2["data"]["list"]]
    assert fake_official_guid("online:kuwo:1") in guids
    assert calls["n"] == 2
    for e in p._SEARCH_CACHE.values():
        task = e.get("task")
        if task:
            await asyncio.wait({task})


@pytest.mark.anyio
@pytest.mark.parametrize("fast_result", [None, []])
async def test_empty_or_error_first_completion_still_waits_for_song(monkeypatch, fast_result):
    monkeypatch.setitem(p.CONF, "search_timeout", 1.0)
    monkeypatch.setitem(p.CONF, "search_debounce_s", 0.0)
    # 旧的 3 秒 + 5 秒不再截断这次等待。
    monkeypatch.setitem(p.CONF, "netease_wait_s", .01)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", .05)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    async def fast(*args):
        await asyncio.sleep(.02)
        return fast_result
    async def available(*args):
        await asyncio.sleep(.06)
        return {"items": [song("kuwo:1")]}
    monkeypatch.setattr(p, "fetch_musicbox_search", fast)
    monkeypatch.setattr(p, "fetch_musicdl_search", available)
    p.app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})), base_url="http://test")
    response = await p.search_track(request("q=Song"))
    import json
    assert json.loads(response.body)["data"]["list"][0]["guid"] == fake_official_guid("online:kuwo:1")
    for entry in p._SEARCH_CACHE.values():
        await entry["task"]


class Audio(httpx.AsyncByteStream):
    def __init__(self, fail=False):
        self.fail = fail
        self.closed = False
        self.reads = 0
    async def __aiter__(self):
        self.reads += 1
        yield b"x" * 2048
        self.reads += 1
        if self.fail:
            raise httpx.ReadError("connection lost")
        yield b"y" * 2048
    async def aclose(self):
        self.closed = True


@pytest.mark.anyio
async def test_unknown_length_error_never_finalizes(tmp_path):
    audio = Audio(fail=True)
    response = p.stream_tee_response(httpx.Response(200, stream=audio), "online:kuwo:1", None, pre_info=song("kuwo:1"))
    with pytest.raises(httpx.ReadError):
        async for _ in response.body_iterator:
            pass
    assert audio.closed
    assert not list(tmp_path.rglob("*.part")) and not list(tmp_path.rglob("*.mp3"))


@pytest.mark.anyio
async def test_mid_stream_abort_is_logged(tmp_path, caplog):
    """流中途断开必须留痕：这是"播到一半卡住"排查时唯一的 journal 证据。"""
    audio = Audio(fail=True)
    response = p.stream_tee_response(
        httpx.Response(200, stream=audio, headers={"content-length": "4096"}),
        "online:kuwo:1", None, pre_info=song("kuwo:1"))
    with caplog.at_level(logging.INFO, logger=p.logger.name):
        with pytest.raises(httpx.ReadError):
            async for _ in response.body_iterator:
                pass
    assert any("Stream aborted mid-way for online:kuwo:1" in rec.message
               and "ReadError" in rec.message for rec in caplog.records)
    assert any(rec.message.startswith("[diag] stream_delivery kind=online guid=online:kuwo:1")
               and "outcome=upstream_error" in rec.message
               and "bytes=2048" in rec.message for rec in caplog.records)
    assert not list(tmp_path.rglob("*.part")) and not list(tmp_path.rglob("*.mp3"))


@pytest.mark.anyio
async def test_stream_delivery_completion_and_disconnect_are_logged(tmp_path, caplog):
    audio = Audio()
    response = p.stream_tee_response(
        httpx.Response(200, stream=audio, headers={"content-length": "4096"}),
        "online:kuwo:2", None, pre_info=song("kuwo:2"))
    with caplog.at_level(logging.INFO, logger=p.logger.name):
        chunks = [chunk async for chunk in response.body_iterator]
    assert chunks == [b"x" * 2048, b"y" * 2048]
    assert any(rec.message.startswith("[diag] stream_delivery kind=online guid=online:kuwo:2")
               and "outcome=complete" in rec.message
               and "first_ms=" in rec.message for rec in caplog.records)

    audio = Audio()
    response = p.stream_tee_response(httpx.Response(200, stream=audio), "online:kuwo:3", None)
    assert await anext(response.body_iterator) == b"x" * 2048
    await response.body_iterator.aclose()
    assert any(rec.message.startswith("[diag] stream_delivery kind=online guid=online:kuwo:3")
               and "outcome=client_closed" in rec.message
               and "bytes=2048" in rec.message for rec in caplog.records)


class _EnospcPartFile:
    """首次写成功、第二次写抛 ENOSPC 的 .part 文件替身（模拟磁盘写满）。"""

    def __init__(self, fh):
        self._fh = fh
        self._writes = 0

    def write(self, data):
        self._writes += 1
        if self._writes >= 2:
            raise OSError(28, "No space left on device")
        return self._fh.write(data)

    def close(self):
        return self._fh.close()


@pytest.mark.anyio
async def test_tee_disk_write_failure_keeps_streaming(tmp_path, caplog, monkeypatch):
    """本地写盘失败只弃件不停流：磁盘满/IO 错绝不能掐断对客户端的播放响应。"""
    real_open = open

    def failing_open(file, mode="r", *args, **kwargs):
        if mode == "wb" and str(file).endswith(".part"):
            return _EnospcPartFile(real_open(file, mode, *args, **kwargs))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", failing_open)
    audio = Audio()
    response = p.stream_tee_response(
        httpx.Response(200, stream=audio, headers={"content-length": "4096"}),
        "online:kuwo:9", None, pre_info=song("kuwo:9"))
    with caplog.at_level(logging.WARNING, logger=p.logger.name):
        chunks = [chunk async for chunk in response.body_iterator]
    # 客户端字节流完整：上游是好的，播放不为落库买单
    assert chunks == [b"x" * 2048, b"y" * 2048]
    assert any("tee disk write failed for online:kuwo:9" in rec.message
               and "OSError" in rec.message for rec in caplog.records)
    assert not any("Stream aborted mid-way" in rec.message for rec in caplog.records)
    # 弃件清走：不完整 part 既不残留也不转正
    assert not list(tmp_path.rglob("*.part")) and not list(tmp_path.rglob("*.mp3"))


@pytest.mark.anyio
async def test_tee_part_open_failure_keeps_streaming(tmp_path, caplog, monkeypatch):
    """开 .part 文件即失败（磁盘满/权限）时放弃落库，照常播放。"""
    real_open = open

    def failing_open(file, mode="r", *args, **kwargs):
        if mode == "wb" and str(file).endswith(".part"):
            raise OSError(28, "No space left on device")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", failing_open)
    audio = Audio()
    response = p.stream_tee_response(
        httpx.Response(200, stream=audio, headers={"content-length": "4096"}),
        "online:kuwo:10", None, pre_info=song("kuwo:10"))
    with caplog.at_level(logging.WARNING, logger=p.logger.name):
        chunks = [chunk async for chunk in response.body_iterator]
    assert chunks == [b"x" * 2048, b"y" * 2048]
    assert any("tee disk write failed for online:kuwo:10" in rec.message for rec in caplog.records)
    assert not any("Stream aborted mid-way" in rec.message for rec in caplog.records)
    assert not list(tmp_path.rglob("*.part")) and not list(tmp_path.rglob("*.mp3"))


@pytest.mark.anyio
async def test_disconnect_closes_stream_without_detached_downloader(tmp_path):
    audio = Audio()
    response = p.stream_tee_response(httpx.Response(200, stream=audio), "online:kuwo:1", None, pre_info={})
    assert audio.reads == 0
    assert await anext(response.body_iterator) == b"x" * 2048
    assert audio.reads == 1
    await response.body_iterator.aclose()
    assert audio.closed and audio.reads == 1
    assert not list(tmp_path.rglob("*.part")) and not list(tmp_path.rglob("*.mp3"))


@pytest.mark.anyio
async def test_prebyte_fallback_and_no_splicing(monkeypatch):
    req = request("guid=online:kuwo:1")
    items = p.deduplicate_online_items([song("kuwo:1"), song("netease:2")])
    session(req, items)
    attempts = []
    streams = []
    async def opened(req, guid, rang, force_mp3=False, fresh_url=False, refresh=False):
        attempts.append(guid)
        if guid == "online:kuwo:1":
            raise httpx.ReadError("before first byte")
        audio = Audio(fail=True)
        streams.append(audio)
        resp = httpx.Response(200, stream=audio)
        chunks = resp.aiter_bytes()
        return resp, None, "mp3", {}, chunks, await anext(chunks)
    monkeypatch.setattr(p, "_open_online_stream", opened)
    async def no_recovery(*args):
        return False
    monkeypatch.setattr(p, "_recover_source", no_recovery)
    response = await p.stream_track(req)
    assert attempts == ["online:kuwo:1", "online:netease:2"]
    assert response.status_code == 307
    assert response.headers["location"].startswith("/")  # never absolute
    assert streams[0].closed  # prevalidation connection is not orphaned
    target = httpx.URL(response.headers["location"])
    assert target.params["guid"] == "online:netease:2"
    assert target.params["_ext_rendition"] == "1"
    # The chosen source is explicit in the client URL after session eviction.
    p._SEARCH_CACHE.clear()
    seek = request(str(target.query, "utf-8"))
    seek.scope["headers"].append((b"range", b"bytes=2048-"))
    response = await p.stream_track(seek)
    assert await anext(response.body_iterator) == b"x" * 2048
    with pytest.raises(httpx.ReadError):
        await anext(response.body_iterator)
    assert attempts == ["online:kuwo:1", "online:netease:2", "online:netease:2"]


@pytest.mark.anyio
async def test_fallback_redirect_survives_relayed_https_client(monkeypatch):
    # A wan client (fn Connect relay / port forward) sends Host=<public domain>
    # with X-Forwarded-Proto: https, but behind the gateway unix socket the
    # ASGI scheme stays http and the Host header carries no port. The fallback
    # 307 must stay relative: an absolute Location would downgrade the client
    # to http://<domain>/... which no listener serves on that path.
    req = Request({"type": "http", "method": "GET", "path": "/music/api/v1/track/stream",
                   "query_string": b"guid=online:kuwo:1",
                   "headers": [(b"authorization", b"a"), (b"host", b"relay.example.com"),
                               (b"x-forwarded-proto", b"https")],
                   "app": p.app, "scheme": "http", "server": ("relay.example.com", 443)})
    items = p.deduplicate_online_items([song("kuwo:1"), song("netease:2")])
    session(req, items)

    async def opened(req, guid, rang, force_mp3=False, fresh_url=False, refresh=False):
        if guid == "online:kuwo:1":
            raise httpx.ReadError("before first byte")
        audio = Audio()
        resp = httpx.Response(200, stream=audio)
        chunks = resp.aiter_bytes()
        return resp, None, "mp3", {}, chunks, await anext(chunks)

    monkeypatch.setattr(p, "_open_online_stream", opened)

    async def no_recovery(*args):
        return False

    monkeypatch.setattr(p, "_recover_source", no_recovery)
    response = await p.stream_track(req)
    assert response.status_code == 307
    location = response.headers["location"]
    assert location.startswith("/")
    assert "relay.example.com" not in location
    assert not location.startswith(("http://", "https://"))
    target = httpx.URL(location)
    assert target.path == "/music/api/v1/track/stream"
    assert target.params["guid"] == "online:netease:2"
    assert target.params["_ext_rendition"] == "1"


@pytest.mark.anyio
async def test_disabled_alternative_and_seek_never_cross_sources(monkeypatch):
    req = request("guid=online:kuwo:1")
    session(req, p.deduplicate_online_items([song("kuwo:1"), song("netease:2")]))
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    attempts = []
    async def failed(req, guid, rang, force_mp3=False, fresh_url=False, refresh=False):
        attempts.append(guid)
        return None
    async def no_recovery(*args):
        return False
    monkeypatch.setattr(p, "_open_online_stream", failed)
    monkeypatch.setattr(p, "_recover_source", no_recovery)
    assert (await p.stream_track(req)).status_code == 404
    assert attempts == ["online:kuwo:1"]
    attempts.clear()
    monkeypatch.setitem(p.CONF, "netease_enabled", True)
    req.scope["headers"].append((b"range", b"bytes=100-"))
    # Create a fresh Request to avoid cached headers.
    req = Request(req.scope)
    assert (await p.stream_track(req)).status_code == 404
    assert attempts == ["online:kuwo:1"]


@pytest.mark.anyio
async def test_metadata_recovers_backend_after_restart_once(monkeypatch):
    req = request()
    session(req, [song("kuwo:1")])
    calls = []
    restored = False
    async def fetch(req, guid, include_lyric=True):
        calls.append("info")
        return song("kuwo:1", album="restored") if restored else None
    async def search(*args):
        nonlocal restored
        calls.append("search")
        restored = True
        return {"items": [song("kuwo:1")]}
    monkeypatch.setattr(p, "_fetch_online_info", fetch)
    monkeypatch.setattr(p, "fetch_musicdl_search", search)
    assert (await p._online_info(req, "online:kuwo:1"))["album"] == "restored"
    assert calls == ["info", "search", "info"]
    restored = False
    assert (await p._online_info(req, "online:kuwo:1"))["title"] == "Song"
    assert calls.count("search") == 1


@pytest.mark.anyio
async def test_startup_stall_is_bounded_and_closes_transport(monkeypatch):
    class Stalled(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            await asyncio.sleep(30)
            yield b"never"
        async def aclose(self):
            self.closed = True
    audio = Stalled()
    p.app.state.musicdl_client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, stream=audio)), base_url="http://test")
    # 生产默认单次尝试预算是 6 秒；这里只缩小预算数值，验证"到点必被掐断、
    # 并释放传输"的语义，取消与关闭路径和生产一致。
    monkeypatch.setattr(p, "_STREAM_ATTEMPT_S", 0.3)
    before = time.monotonic()
    response = await p.stream_track(request("guid=online:kuwo:1"))
    assert response.status_code == 404
    assert 0.25 < time.monotonic() - before < 2.0
    assert audio.closed


def test_stream_attempt_budget_keeps_production_floor():
    """预算常量本身仍是 6 秒：提速只改测试注入值，不改变线上等待。"""
    assert p._STREAM_ATTEMPT_S == 6.0
    assert p._STREAM_STARTUP_S == 12.0


@pytest.mark.anyio
async def test_clean_unknown_length_eof_finalizes(tmp_path, asgi_audio):
    audio = Audio()
    response = p.stream_tee_response(httpx.Response(200, stream=audio, headers={"content-type": "audio/mpeg"}),
                                    "online:kuwo:1", None, pre_info=song("kuwo:1"))
    data = await asgi_audio(response)
    assert len(data) == 4096 and audio.closed
    cached = p.find_cache_file("online:kuwo:1")
    assert cached and open(cached, "rb").read() == data
    assert not list(tmp_path.rglob("*.part"))


def test_repeated_empty_page_recovers_without_replacing_prefix(monkeypatch):
    monkeypatch.setitem(p.CONF, "online_limit", 2)
    entry = session(request(), [])
    assert p._online_window(entry, 1, 2, local_total=0) == []
    entry["items"] = [song("kuwo:1")]
    assert p._online_window(entry, 1, 2, local_total=0)[0]["id"] == "kuwo:1"
    entry["items"] += [song("netease:2", title="Late")]
    assert [item["id"] for item in p._online_window(entry, 1, 2, local_total=0)] == ["kuwo:1", "netease:2"]


@pytest.mark.anyio
async def test_late_priority_cannot_replace_published_first_page(monkeypatch):
    monkeypatch.setitem(p.CONF, "netease_wait_s", .01)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", .15)
    monkeypatch.setitem(p.CONF, "online_limit", 1)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    async def slow(*args):
        await asyncio.sleep(.07)
        return [song("netease:1"), song("netease:2", title="Late")]
    async def fast(*args):
        return {"items": [song("kuwo:1")]}
    monkeypatch.setattr(p, "fetch_musicbox_search", slow)
    monkeypatch.setattr(p, "fetch_musicdl_search", fast)
    p.app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})), base_url="http://test")
    import json
    first = json.loads((await p.search_track(request("q=Song&page=1&size=1"))).body)
    await next(iter(p._SEARCH_CACHE.values()))["task"]
    second = json.loads((await p.search_track(request("q=Song&page=2&size=1"))).body)
    repeated = json.loads((await p.search_track(request("q=Song&page=1&size=1"))).body)
    assert first["data"]["list"][0]["guid"] == fake_official_guid("online:kuwo:1")
    assert second["data"]["list"][0]["guid"] == fake_official_guid("online:netease:2")
    assert repeated["data"]["list"] == first["data"]["list"]
    assert next(iter(p._SEARCH_CACHE.values()))["items"][0]["_alternatives"][0]["id"] == "netease:1"


@pytest.mark.anyio
@pytest.mark.parametrize("content_range,length,cached", [
    ("bytes 0-4095/999999", "4096", False),
    ("bytes 0-4095/*", "4096", False),
    ("bytes 100-4195/4196", "4096", False),
    ("invalid", "4096", False),
    ("bytes 0-4095/4096", "4096", True),
    ("bytes 0-4095/4096", "", True),
    ("bytes 0-4095/4096", "8192", False),
])
async def test_only_full_resource_206_can_finalize(content_range, length, cached, tmp_path, asgi_audio):
    audio = Audio()
    headers = {"content-type": "audio/mpeg", "content-range": content_range}
    if length:
        headers["content-length"] = length
    response = p.stream_tee_response(httpx.Response(206, stream=audio, headers=headers),
                                    "online:kuwo:1", "bytes=0-", pre_info=song("kuwo:1"))
    assert len(await asgi_audio(response)) == 4096
    assert bool(p.find_cache_file("online:kuwo:1")) == cached
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.anyio
@pytest.mark.parametrize("range_header,status_code,content_range,content_length,cached", [
    # 定长 Range 且上游返回完整 206：应成功缓存
    ("bytes=0-4095", 206, "bytes 0-4095/4096", "4096", True),
    # 定长 Range 但上游忽略 Range 返回完整 200：应成功缓存
    ("bytes=0-4095", 200, None, "4096", True),
    # 定长 Range 上游仅返回部分切片（如 0-1023/4096）：绝不缓存
    ("bytes=0-1023", 206, "bytes 0-1023/4096", "1024", False),
    # Safari 两字节嗅探 Range (bytes=0-1)：绝不缓存
    ("bytes=0-1", 206, "bytes 0-1/4096", "2", False),
    # 非零起点 Range (bytes=100-4095)：绝不缓存
    ("bytes=100-4095", 206, "bytes 100-4095/4096", "3996", False),
])
async def test_bounded_range_full_resource_caching(
    range_header, status_code, content_range, content_length, cached, tmp_path, monkeypatch, asgi_audio,
):
    """Issue #128 核心回归：只要单次响应返回整轨资源（完整 206 或完整 200），即应落盘转正；不完整切片严禁落盘。"""
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    audio = Audio()
    headers = {"content-type": "audio/mpeg"}
    if content_range:
        headers["content-range"] = content_range
    if content_length:
        headers["content-length"] = content_length
    guid = f"online:kuwo:bounded_{abs(hash((range_header, status_code, content_range)))}"
    response = p.stream_tee_response(
        httpx.Response(status_code, stream=audio, headers=headers),
        guid, range_header, pre_info=song("kuwo:test")
    )
    payload = await asgi_audio(response)
    assert len(payload) == 4096
    assert bool(p.find_cache_file(guid)) == cached
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.anyio
async def test_gzip_audio_rejected_before_first_byte(tmp_path):
    import gzip
    packed = gzip.compress(b"x" * 4096)
    seen = []
    def handler(req):
        seen.append(req.headers.get("accept-encoding"))
        return httpx.Response(200, content=packed, headers={"content-type": "audio/mpeg",
            "content-encoding": "gzip", "content-length": str(len(packed))})
    p.app.state.musicdl_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    response = await p.stream_track(request("guid=online:kuwo:1"))
    assert response.status_code == 404 and seen == ["identity"]
    assert not list(tmp_path.rglob("*.mp3"))


def _titles(resp):
    import json
    body = json.loads(resp.body)
    # 在线条目歌名带来源标记（仅显示）；本组用例关注门控/分页语义，统一剥标记比较
    return [p.strip_source_tag(item.get("title") or "") for item in body["data"]["list"]]


def _cached(keyword):
    return [entry for entry in p._SEARCH_CACHE.values() if entry.get("keyword") == keyword]


def _upstream():
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"code": 0, "data": {"list": [], "total": 0}})),
        base_url="http://test",
    )


def _track(item_title):
    return {
        "id": "kuwo:1", "source": "kuwo", "title": item_title, "artist": "Artist",
        "duration_s": 200, "ext": "mp3",
    }


async def _until(pred, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


@pytest.mark.anyio
async def test_same_user_keeps_only_latest_musicdl_keyword(monkeypatch):
    """musicdl 不能取消：中间词不发上游，先发出的结果不进缓存，最终词会发。"""
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "netease_wait_s", 5.0)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", 5.0)
    seen = []
    hold = asyncio.Event()
    started = asyncio.Event()

    async def musicdl(request):
        keyword = request.url.params["keyword"]
        seen.append(keyword)
        if keyword == "k1":
            started.set()
            await hold.wait()
        return httpx.Response(200, json={"ok": True, "items": [_track(keyword)]})

    p.app.state.upstream_client = _upstream()
    p.app.state.musicdl_client = httpx.AsyncClient(transport=httpx.MockTransport(musicdl), base_url="http://test")
    first = asyncio.create_task(p.search_track(request("q=k1", token="user")))
    await started.wait()
    second = asyncio.create_task(p.search_track(request("q=k2", token="user")))
    await _until(lambda: second.done() or any(slot["keyword"] == "k2" for slot in p._MUSICDL_SEARCH_GATE._queue))
    third = asyncio.create_task(p.search_track(request("q=k3", token="user")))
    await second
    assert _titles(second.result()) == []
    hold.set()
    await first
    await third
    assert seen == ["k1", "k3"]
    assert _titles(first.result()) == []
    assert _titles(third.result()) == ["k3"]
    assert all(entry.get("ts") == 0 and not entry.get("items") for entry in _cached("k1"))
    assert all(entry.get("ts") == 0 and not entry.get("items") for entry in _cached("k2"))
    assert any(entry.get("ts") and entry.get("items") for entry in _cached("k3"))


@pytest.mark.anyio
async def test_lx_new_keyword_cancels_previous_request(monkeypatch):
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "musicdl_enabled", False)
    monkeypatch.setitem(p.CONF, "netease_wait_s", 5.0)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", 5.0)
    seen = []
    cancelled = []
    started = asyncio.Event()

    async def lx(request):
        keyword = request.url.params["keyword"]
        seen.append(keyword)
        assert request.headers.get("x-fnmusic-scope")
        if keyword == "old":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(keyword)
                raise
        return httpx.Response(200, json={"ok": True, "items": [{
            "id": "lx:kw:1", "lx_source": "kw", "title": keyword, "artist": "Artist",
            "duration_s": 200, "ext": "mp3",
        }]})

    p.app.state.upstream_client = _upstream()
    p.app.state.lx_client = httpx.AsyncClient(transport=httpx.MockTransport(lx), base_url="http://test")
    old = asyncio.create_task(p.search_track(request("q=old", token="user")))
    await started.wait()
    new = asyncio.create_task(p.search_track(request("q=new", token="user")))
    await old
    await new
    # 深分页预取可能对新词多发一次第 2 页请求；旧词必须被取消且不再被打
    assert seen[0] == "old" and "new" in seen
    assert "old" not in seen[1:]
    assert cancelled == ["old"]
    assert _titles(old.result()) == []
    assert _titles(new.result()) == ["new"]
    assert all(entry.get("ts") == 0 and not entry.get("items") for entry in _cached("old"))


@pytest.mark.anyio
async def test_other_user_keeps_result_and_waits(monkeypatch):
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "netease_wait_s", 5.0)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", 5.0)
    seen = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def musicdl(request):
        keyword = request.url.params["keyword"]
        seen.append(keyword)
        if keyword == "from-a":
            started.set()
            await release.wait()
        return httpx.Response(200, json={"ok": True, "items": [_track(keyword)]})

    p.app.state.upstream_client = _upstream()
    p.app.state.musicdl_client = httpx.AsyncClient(transport=httpx.MockTransport(musicdl), base_url="http://test")
    first = asyncio.create_task(p.search_track(request("q=from-a", token="alice")))
    await started.wait()
    second = asyncio.create_task(p.search_track(request("q=from-b", token="bob")))
    await asyncio.sleep(0.05)
    assert seen == ["from-a"]
    release.set()
    await first
    await second
    assert seen == ["from-a", "from-b"]
    assert _titles(first.result()) == ["from-a"]
    assert _titles(second.result()) == ["from-b"]


@pytest.mark.anyio
async def test_same_keyword_next_page_joins_inflight_search(monkeypatch):
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "netease_wait_s", 5.0)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", 5.0)
    seen = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def musicdl(request):
        seen.append(request.url.params["keyword"])
        started.set()
        await release.wait()
        return httpx.Response(200, json={"ok": True, "items": [_track("song")]})

    p.app.state.upstream_client = _upstream()
    p.app.state.musicdl_client = httpx.AsyncClient(transport=httpx.MockTransport(musicdl), base_url="http://test")
    first = asyncio.create_task(p.search_track(request("q=song&page=1&size=20", token="user")))
    await started.wait()
    second = asyncio.create_task(p.search_track(request("q=song&page=2&size=20", token="user")))
    await asyncio.sleep(0.05)
    assert seen == ["song"]
    release.set()
    await first
    await second
    assert seen == ["song"]


@pytest.mark.anyio
async def test_search_waits_until_keyword_is_quiet(monkeypatch):
    """1 秒窗口内连续换词只搜最后一次，窗口从最后一次输入重新计算。"""
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "netease_wait_s", 5.0)
    monkeypatch.setitem(p.CONF, "late_page_wait_s", 5.0)
    monkeypatch.setitem(p.CONF, "search_debounce_s", 0.2)
    seen = []
    started_at = []

    async def musicdl(request):
        seen.append(request.url.params["keyword"])
        started_at.append(time.monotonic())
        return httpx.Response(200, json={"ok": True, "items": [_track(request.url.params["keyword"])]})

    p.app.state.upstream_client = _upstream()
    p.app.state.musicdl_client = httpx.AsyncClient(transport=httpx.MockTransport(musicdl), base_url="http://test")
    origin = time.monotonic()
    first = asyncio.create_task(p.search_track(request("q=k1", token="user")))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(p.search_track(request("q=k2", token="user")))
    await asyncio.sleep(0.05)
    third = asyncio.create_task(p.search_track(request("q=k3", token="user")))
    await asyncio.sleep(0.05)
    assert seen == []
    await first
    await second
    await third
    assert seen == ["k3"]
    assert _titles(first.result()) == []
    assert _titles(second.result()) == []
    assert _titles(third.result()) == ["k3"]
    assert started_at[0] - origin >= 0.25
    assert all(entry.get("ts") == 0 and not entry.get("items") for entry in _cached("k1"))
    assert all(entry.get("ts") == 0 and not entry.get("items") for entry in _cached("k2"))


@pytest.mark.anyio
@pytest.mark.parametrize("through_gate", [False, True])
async def test_timeout_retry_is_new_round_before_old_cleanup(monkeypatch, through_gate):
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "search_deep_page", False)
    monkeypatch.setitem(p.CONF, "search_timeout", .08)
    cleanup = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []

    async def fetch(*args):
        calls.append(1)
        if len(calls) == 1:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await cleanup.wait()
                return {"items": [song("kuwo:old", "old")]}
        return {"items": [song("kuwo:new", "new")]}

    if through_gate:
        async def gated_fetch(*args):
            return await p._MUSICDL_SEARCH_GATE.run(p._FETCH_SCOPE.get(), args[1], lambda: fetch(*args))
        monkeypatch.setattr(p, "fetch_musicdl_search", gated_fetch)
    else:
        monkeypatch.setattr(p, "fetch_musicdl_search", fetch)
    p.app.state.upstream_client = _upstream()
    try:
        first = await asyncio.wait_for(p.search_track(request("q=Song")), .3)
        assert _titles(first) == []
        old = next(iter(p._SEARCH_CACHE.values()))
        await cancelled.wait()
        if not through_gate:
            assert not old["task"].done()
        old.update(deep_round=9, exhausted={"lx"}, deep_cursors={"lx": 8}, source_seen_ids={"lx": {"old"}})
        second = await asyncio.wait_for(p.search_track(request("q=Song")), .3)
        new = next(iter(p._SEARCH_CACHE.values()))
        assert new is not old
        assert _titles(second) == ["new"]
        assert new["deep_round"] == 1 and new["exhausted"] == set()
        assert not new.get("deep_cursors") and not new.get("source_seen_ids")
    finally:
        cleanup.set()
        for entry in p._SEARCH_CACHE.values():
            if entry.get("task"):
                await asyncio.gather(entry["task"], return_exceptions=True)
    await asyncio.gather(old["task"], return_exceptions=True)
    assert old["items"] == []
    assert [item["title"] for item in new["items"]] == ["new"]


@pytest.mark.anyio
async def test_expired_round_does_not_inherit_old_items(monkeypatch):
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "search_deep_page", False)
    p.app.state.upstream_client = _upstream()
    async def fetch(*args):
        return {"items": [song("kuwo:new", "new")]}
    monkeypatch.setattr(p, "fetch_musicdl_search", fetch)
    await p.search_track(request("q=Song"))
    old = next(iter(p._SEARCH_CACHE.values()))
    await old["task"]
    old.update(ts=0, items=[song("kuwo:stale", "stale")], deep_round=7, exhausted={"lx"})
    response = await p.search_track(request("q=Song"))
    assert _titles(response) == ["new"]
    assert next(iter(p._SEARCH_CACHE.values())) is not old


@pytest.mark.anyio
async def test_cancel_one_same_keyword_waiter_keeps_shared_aggregate(monkeypatch):
    monkeypatch.setitem(p.CONF, "netease_enabled", False)
    monkeypatch.setitem(p.CONF, "lx_enabled", False)
    monkeypatch.setitem(p.CONF, "search_deep_page", False)
    p.app.state.upstream_client = _upstream()
    started, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def fetch(*args):
        calls.append(1)
        started.set()
        await release.wait()
        return {"items": [song("kuwo:shared")]}
    monkeypatch.setattr(p, "fetch_musicdl_search", fetch)
    first = asyncio.create_task(p.search_track(request("q=Song")))
    await started.wait()
    second = asyncio.create_task(p.search_track(request("q=Song")))
    await asyncio.sleep(.02)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    entry = next(iter(p._SEARCH_CACHE.values()))
    assert not entry["task"].cancelled() and not entry.get("abandoned")
    release.set()
    assert _titles(await second) == ["Song"]
    assert calls == [1]


@pytest.mark.anyio
async def test_musicdl_gate_orphan_retry_does_not_join_old_job():
    gate = p.SourceSearchGate(cancellable=False)
    started, cancelled, cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def old_fetch():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await cleanup.wait()
            return "old"
    first = asyncio.create_task(gate.run("alice", "same", old_fetch))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    async def fresh_fetch():
        return "new"
    try:
        second = asyncio.create_task(gate.run("alice", "same", fresh_fetch))
        assert await asyncio.wait_for(second, .2) == "new"
        assert cancelled.is_set()
    finally:
        cleanup.set()
        await asyncio.sleep(.01)
        gate.reset()


@pytest.mark.anyio
async def test_gate_cancel_waiter_does_not_cancel_other_user_or_shared_waiter():
    gate = p.SourceSearchGate(cancellable=False)
    started, release = asyncio.Event(), asyncio.Event()
    async def fetch():
        started.set()
        await release.wait()
        return "shared"
    first = asyncio.create_task(gate.run("alice", "same", fetch))
    await started.wait()
    shared = asyncio.create_task(gate.run("alice", "same", fetch))
    async def other_fetch():
        return "bob"
    other = asyncio.create_task(gate.run("bob", "same", other_fetch))
    await asyncio.sleep(.01)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not gate._running["task"].cancelled()
    release.set()
    assert await shared == "shared"
    assert await other == "bob"
    gate.reset()
