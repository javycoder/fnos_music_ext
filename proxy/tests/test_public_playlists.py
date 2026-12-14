"""公共歌单注入、曲目缓存与只读保护测试。"""
import json

import asyncio
import time
import httpx
import pytest
import proxy.app as proxy_app_module
from fastapi import Response
from fastapi.testclient import TestClient
from pathlib import Path

from proxy import publicplaylists as pubpl
from proxy.app import CONF, app, fake_official_guid, resolve_real_guid, save_online_favorites


SELECTION = [
    {"provider": "musicbox", "source": "netease", "kind": "chart", "id": "3778678"},
]
SUMMARY = {
    "id": "3778678", "kind": "chart", "source": "netease", "name": "热歌榜",
    "cover_url": "http://img.test/hot.jpg", "track_count": 2, "author": "网易",
    "description": "", "updated_at": 1760000000,
}
TRACKS = [
    {"song_id": 101, "name": "晴天", "artist": "周杰伦", "album_name": "叶惠美",
     "album_pic_url": "http://img.test/a.jpg", "duration_ms": 269000, "fee": 1, "needs_vip": True},
    {"song_id": 102, "name": "七里香", "artist": "周杰伦", "album_name": "七里香",
     "album_pic_url": "", "duration_ms": 299000, "fee": 0},
]


def _musicbox_handler(mode="ok"):
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        path = request.url.path
        if mode == "down":
            return httpx.Response(500)
        if path == "/api/v1/public-playlists/3778678":
            return httpx.Response(200, json={"ok": True, "data": SUMMARY})
        if path == "/api/v1/public-playlists/3778678/tracks":
            return httpx.Response(200, json={"ok": True, "data": TRACKS, "total": 2, "truncated": False})
        return httpx.Response(404)

    handler.state = state
    return handler


def _upstream(guid="user-public-1"):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "data": {"guid": guid}})
        if path.endswith("/playlist/list"):
            return httpx.Response(200, json={
                "code": 0,
                "data": {"list": [{"guid": "official", "name": "官方", "trackCount": 3}], "total": 1},
            })
        return httpx.Response(200, json={"code": 0, "data": None})
    return handler


@pytest.fixture(autouse=True)
def setup_env(tmp_path, monkeypatch):
    pubpl.reset_for_test()
    monkeypatch.setenv("FNMUSIC_PUBLIC_PLAYLISTS_DIR", str(tmp_path / "public_cache"))
    monkeypatch.setenv("FNMUSIC_MUSIC_DB", str(tmp_path / "missing.db"))
    monkeypatch.setitem(CONF, "recommend_hot", False)
    monkeypatch.setitem(CONF, "recommend_daily", False)
    monkeypatch.setitem(CONF, "netease_enabled", True)
    monkeypatch.setitem(CONF, "netease_my_playlists", False)
    monkeypatch.setitem(CONF, "netease_playlist_resident", False)
    monkeypatch.setitem(CONF, "public_playlists_enabled", True)
    monkeypatch.setitem(CONF, "public_playlists_selection", json.dumps(SELECTION))
    monkeypatch.setitem(CONF, "public_playlists_by_user", json.dumps({
        user: SELECTION for user in ("user-public-1", "user-a", "user-b")
    }))
    yield
    pubpl.reset_for_test()
    app.state.upstream_client = None
    app.state.musicbox_client = None
    app.state.lx_client = None


def _wire(mode="ok"):
    handler = _musicbox_handler(mode)
    app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(_upstream()), base_url="http://unix")
    app.state.musicbox_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://musicbox")
    return handler


def test_selection_guid_and_default_initialization():
    entry = pubpl.parse_selection("", {"netease_enabled": True, "lx_enabled": False})
    assert [item["id"] for item in entry] == ["3778678", "3779629", "19723756", "2884035"]
    guid = pubpl.playlist_guid(entry[0])
    assert guid == "online:playlist:public:netease:netease:chart:3778678"
    assert pubpl.entry_from_guid(guid)["id"] == "3778678"
    legacy_guid = "online:playlist:public:musicbox:netease:chart:3778678"
    legacy_entry = pubpl.entry_from_guid(legacy_guid)
    assert legacy_entry["provider"] == "musicbox"


def test_explicit_empty_selection_does_not_restore_defaults():
    assert pubpl.parse_selection("[]", {"netease_enabled": True}) == []


def test_active_selection_set_follows_mode_and_runtime_availability():
    shared = [
        {"provider": "musicbox", "source": "netease", "kind": "chart", "id": "100"},
        {"provider": "lx", "source": "kg", "kind": "playlist", "id": "200"},
    ]
    personal = [
        {"provider": "musicbox", "source": "netease", "kind": "chart", "id": "300"},
    ]
    conf = {
        "public_playlists_enabled": True,
        "public_playlists_sync_all": True,
        "public_playlists_selection": json.dumps(shared),
        "public_playlists_by_user": json.dumps({"a": personal}),
        "netease_enabled": True,
        "lx_enabled": False,
    }
    assert pubpl.all_configured_selections(conf) == [shared[0]]
    conf["public_playlists_sync_all"] = False
    conf["lx_enabled"] = True
    conf["lx_sources"] = ["kg"]
    assert pubpl.all_configured_selections(conf) == personal


def test_unconfigured_user_cannot_read_public_playlist(monkeypatch):
    handler = _wire()
    monkeypatch.setitem(CONF, "public_playlists_by_user", '{"other":[]}')
    guid = pubpl.playlist_guid(SELECTION[0])
    with TestClient(app) as client:
        assert client.get("/music/api/v1/playlist/detail", params={"guid": guid}).json()["code"] != 0
        assert client.get("/music/api/v1/track/playlist-detail/list",
                          params={"playlistGUID": guid}).json()["code"] != 0
        assert client.get("/music/api/v1/static/cover", params={"id": guid}).status_code == 404
        batch = client.get("/music/api/v1/playlist/batch-detail", params={"guids": guid}).json()
        assert batch["data"]["list"] == []
    assert handler.state["calls"] == 0


def test_shared_selection_authorizes_authenticated_new_user(monkeypatch):
    _wire()
    monkeypatch.setitem(CONF, "public_playlists_sync_all", True)
    monkeypatch.setitem(CONF, "public_playlists_by_user", '{"other":[]}')

    async def fake_cover(*_args, **_kwargs):
        return Response(status_code=204)

    monkeypatch.setattr(proxy_app_module, "_playlist_cover_response", fake_cover)
    guid = pubpl.playlist_guid(SELECTION[0])
    with TestClient(app) as client:
        rows = client.get("/music/api/v1/playlist/list").json()["data"]["list"]
        assert guid in [row["guid"] for row in rows]
        assert client.get(
            "/music/api/v1/playlist/detail", params={"guid": guid}
        ).json()["code"] == 0
        assert client.get(
            "/music/api/v1/track/playlist-detail/list",
            params={"playlistGUID": guid, "size": -1},
        ).json()["code"] == 0
        assert client.get("/music/api/v1/static/cover", params={"id": guid}).status_code == 204


def test_shared_selection_still_rejects_anonymous_placeholder(monkeypatch):
    _wire()
    monkeypatch.setitem(CONF, "public_playlists_sync_all", True)

    def upstream(_request):
        return httpx.Response(200, json={"code": 0, "data": {}})

    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), base_url="http://unix"
    )
    guid = pubpl.playlist_guid(SELECTION[0])
    with TestClient(app) as client:
        assert client.get(
            "/music/api/v1/playlist/detail", params={"guid": guid}
        ).json()["code"] != 0
        assert client.get(
            "/music/api/v1/track/playlist-detail/list",
            params={"playlistGUID": guid},
        ).json()["code"] != 0
        assert client.get("/music/api/v1/static/cover", params={"id": guid}).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["summary", "tracks"])
async def test_cancelled_waiter_keeps_shared_public_resolution(monkeypatch, kind):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def fetch(*args):
        calls.append(True)
        entered.set()
        await release.wait()
        return SUMMARY if kind == "summary" else []

    monkeypatch.setattr(pubpl, "_fetch_summary" if kind == "summary" else "_fetch_tracks", fetch)
    monkeypatch.setattr(pubpl, "_provider_client", lambda *args: None)
    load = (lambda: pubpl.load_summary(app.state, SELECTION[0])) if kind == "summary" else (
        lambda: pubpl.load_tracks(app.state, SELECTION[0], lambda row: row))
    first = asyncio.create_task(load())
    await entered.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(load())
    await asyncio.sleep(0)
    release.set()
    await second
    assert len(calls) == 1


@pytest.mark.anyio
async def test_public_shutdown_cancels_shared_work(monkeypatch):
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def fetch(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(pubpl, "_fetch_summary", fetch)
    monkeypatch.setattr(pubpl, "_provider_client", lambda *args: None)
    waiter = asyncio.create_task(pubpl.load_summary(app.state, SELECTION[0]))
    await entered.wait()
    await pubpl.shutdown()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert cancelled.is_set() and not pubpl._summary_tasks


def test_public_detail_requires_finos_authentication():
    handler = _wire()
    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(401, json={"code": 401})),
        base_url="http://unix",
    )
    with TestClient(app) as client:
        response = client.get("/music/api/v1/playlist/detail", params={"guid": pubpl.playlist_guid(SELECTION[0])})
    assert response.status_code == 401
    assert handler.state["calls"] == 0


def test_netease_selection_deduplicates_chart_and_playlist():
    rows = [SELECTION[0], {**SELECTION[0], "kind": "playlist"}]
    assert pubpl.parse_selection(json.dumps(rows)) == SELECTION


def test_lx_without_playback_platforms_is_not_injected():
    entry = {"provider": "lx", "source": "kg", "kind": "playlist", "id": "id_1"}
    assert not pubpl._selection_runtime_usable(entry, {"lx_enabled": True, "lx_sources": []})


def test_cached_card_remains_visible_while_another_summary_loads(monkeypatch):
    entry = {**SELECTION[0], "id": "3779629"}
    monkeypatch.setitem(CONF, "public_playlists_selection", json.dumps([SELECTION[0], entry]))
    pubpl._summary_cache[pubpl.playlist_guid(SELECTION[0])] = (SUMMARY, float("inf"))

    async def run():
        gate = asyncio.Event()
        async def handler(request):
            await gate.wait()
            return httpx.Response(200, json={"ok": True, "data": {**SUMMARY, "id": entry["id"]}})
        state = type("State", (), {})()
        state.musicbox_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://musicbox")
        monkeypatch.setattr(pubpl, "schedule_prefetch", lambda *args: None)
        try:
            cards = await pubpl.peek_cards(state, CONF, lambda item: item, "user-public-1")
            assert [card["guid"] for card in cards] == [pubpl.playlist_guid(SELECTION[0])]
            gate.set()
            await asyncio.gather(*list(pubpl._summary_tasks.values()))
        finally:
            await state.musicbox_client.aclose()
    asyncio.run(run())


def test_tracks_failure_cooldown_without_disk_snapshot():
    handler = _musicbox_handler("down")

    async def run() -> int:
        state = type("State", (), {})()
        state.musicbox_client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://musicbox",
        )
        try:
            for _ in range(2):
                with pytest.raises(RuntimeError):
                    await pubpl.load_tracks(state, SELECTION[0], lambda item: {"guid": str(item["song_id"])})
            return handler.state["calls"]
        finally:
            await state.musicbox_client.aclose()

    assert asyncio.run(run()) == 1


def test_playlist_list_detail_tracks_and_readonly():
    _wire()
    with TestClient(app) as client:
        resp = client.get("/music/api/v1/playlist/list")
        assert resp.status_code == 200
        rows = resp.json()["data"]["list"]
        assert [row["guid"] for row in rows] == [pubpl.playlist_guid(SELECTION[0]), "official"]
        assert rows[0]["name"] == "[网易] 热歌榜"
        assert rows[0]["trackCount"] == 2
        assert rows[0]["coverId"].startswith("track_")

        resp = client.get("/music/api/v1/playlist/detail", params={"guid": pubpl.playlist_guid(SELECTION[0])})
        assert resp.status_code == 200
        assert resp.json()["data"]["name"] == "[网易] 热歌榜"

        resp = client.get("/music/api/v1/track/playlist-detail/list", params={
            "playlistGUID": pubpl.playlist_guid(SELECTION[0]), "size": -1,
        })
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total"] == 2
        assert data["list"][0]["title"].startswith("[VIP] 晴天")
        assert not str(data["list"][0]["guid"]).startswith("online:")

        for path in ("/music/api/v1/playlist/add-track", "/music/api/v1/playlist/remove-track"):
            assert client.post(path, json={"guid": pubpl.playlist_guid(SELECTION[0]), "trackGUIDs": ["x"]}).json()["code"] == 0
        assert client.post("/music/api/v1/playlist/delete", json={"guid": pubpl.playlist_guid(SELECTION[0])}).json()["code"] == 0


def test_public_playlist_favorite_state_is_user_scoped_and_refreshes():
    """公共歌单按当前用户和实时收藏状态回填红心，不污染磁盘与内存缓存。"""
    current_user = {"guid": "user-a"}

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "data": {"guid": current_user["guid"]}})
        return httpx.Response(200, json={"code": 0, "data": None})

    _wire()
    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), base_url="http://unix"
    )
    playlist_guid = pubpl.playlist_guid(SELECTION[0])
    base = "/music/api/v1/track/playlist-detail/list"
    params = {"playlistGUID": playlist_guid, "page": 1, "size": -1}
    with TestClient(app) as client:
        before = client.get(base, params=params).json()["data"]["list"]
    assert all(track["isFavorite"] is False for track in before)
    fake = before[0]["guid"]
    real = resolve_real_guid(fake)

    save_online_favorites("user-a", [{"guid": real, "createdAt": 1, "track": {}}])
    with TestClient(app) as client:
        user_a = client.get(base, params=params).json()["data"]["list"]
        current_user["guid"] = "user-b"
        user_b = client.get(base, params=params).json()["data"]["list"]
        current_user["guid"] = "user-a"
        save_online_favorites("user-a", [])
        after_delete = client.get(base, params=params).json()["data"]["list"]
    assert user_a[0]["isFavorite"] is True
    assert user_a[1]["isFavorite"] is False
    assert user_b[0]["isFavorite"] is False
    assert all(track["isFavorite"] is False for track in after_delete)
    assert all(track["isFavorite"] is False for track in pubpl.cached_tracks(playlist_guid))


def test_upstream_failure_does_not_block_official_list():
    handler = _wire("down")
    with TestClient(app) as client:
        resp = client.get("/music/api/v1/playlist/list")
        assert resp.status_code == 200
        assert [row["guid"] for row in resp.json()["data"]["list"]] == ["official"]
        assert resp.json()["data"]["total"] == 1
    assert handler.state["calls"] == 1


def test_disk_summary_and_tracks_survive_restart():
    _wire()
    with TestClient(app) as client:
        client.get("/music/api/v1/playlist/list")
        client.get("/music/api/v1/track/playlist-detail/list", params={
            "playlistGUID": pubpl.playlist_guid(SELECTION[0]), "size": -1,
        })
        track_fake = fake_official_guid("online:netease:101")
    pubpl.reset_for_test()
    _wire("down")
    assert pubpl.cached_card(pubpl.playlist_guid(SELECTION[0]))["name"] == "[网易] 热歌榜"
    assert len(pubpl.cached_tracks(pubpl.playlist_guid(SELECTION[0]))) == 2
    assert resolve_real_guid(track_fake) == "online:netease:101"


def test_foreground_track_list_retries_through_cooldown_without_disk_snapshot():
    calls = {"tracks": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/public-playlists/3778678":
            return httpx.Response(200, json={"ok": True, "data": SUMMARY})
        if request.url.path == "/api/v1/public-playlists/3778678/tracks":
            calls["tracks"] += 1
            if calls["tracks"] == 1:
                return httpx.Response(503, json={"ok": False, "detail": "服务器忙碌，请稍后再试！"})
            return httpx.Response(200, json={"ok": True, "data": TRACKS, "total": 2, "truncated": False})
        return httpx.Response(404)

    app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(_upstream()), base_url="http://unix")
    app.state.musicbox_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://musicbox")

    guid = pubpl.playlist_guid(SELECTION[0])
    with TestClient(app) as client:
        first = client.get("/music/api/v1/track/playlist-detail/list", params={"playlistGUID": guid})
        assert first.json()["code"] == -1
        second = client.get("/music/api/v1/track/playlist-detail/list", params={"playlistGUID": guid})
        assert second.json()["code"] == 0
        assert len(second.json()["data"]["list"]) == 2
    assert calls["tracks"] == 2


LX_SELECTION = [{"provider": "lx", "source": "kg", "kind": "chart", "id": "8888"}]
LX_SUMMARY = {"id": "8888", "kind": "chart", "source": "kg", "name": "TOP500",
              "cover_url": "", "track_count": 0, "author": "", "description": "", "updated_at": 0}
LX_IMG = b"\xFF\xD8\xFF\xE0" + b"\x00" * 40


def _lx_wire(cover_handler):
    """洛雪适配服务模拟：榜单摘要不带封面，/cover 交给用例自定义；返回调用计数。

    cover_handler 可以是普通函数或异步函数（模拟慢响应用异步函数）。"""
    calls = {"cover": 0, "summary": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/public-playlists/8888/cover":
            calls["cover"] += 1
            result = cover_handler(request)
            return await result if hasattr(result, "__await__") else result
        if path == "/api/v1/public-playlists/8888":
            calls["summary"] += 1
            return httpx.Response(200, json={"ok": True, "data": LX_SUMMARY})
        return httpx.Response(404)

    app.state.upstream_client = httpx.AsyncClient(transport=httpx.MockTransport(_upstream()), base_url="http://unix")
    app.state.lx_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8772")
    return calls


def _lx_chart_env(monkeypatch, tmp_path):
    """只选中一个洛雪酷狗榜单；封面图下载走模拟传输，直接返回 JPEG 字节。"""
    monkeypatch.setitem(CONF, "netease_enabled", False)
    monkeypatch.setitem(CONF, "lx_enabled", True)
    monkeypatch.setitem(CONF, "lx_sources", ["kg"])
    monkeypatch.setitem(CONF, "public_playlists_sync_all", True)
    monkeypatch.setitem(CONF, "public_playlists_selection", json.dumps(LX_SELECTION))
    monkeypatch.setitem(CONF, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.setattr(proxy_app_module, "_COVER_FETCH_ASYNC_TRANSPORT", httpx.MockTransport(
        lambda request: httpx.Response(200, content=LX_IMG, headers={"content-type": "image/jpeg"})))


def test_lx_chart_cover_resolves_without_cached_tracks(monkeypatch, tmp_path):
    """洛雪榜单摘要不带封面、曲目也未缓存：封面接口现场向洛雪适配服务解析并出图。"""
    _lx_chart_env(monkeypatch, tmp_path)
    calls = _lx_wire(lambda request: httpx.Response(
        200, json={"ok": True, "data": {"cover_url": "http://img.test/kg8888.jpg"}}))
    guid = pubpl.playlist_guid(LX_SELECTION[0])
    fake = fake_official_guid(guid)
    with TestClient(app) as client:
        resp = client.get("/music/api/v1/static/cover", params={"coverId": "track_" + fake}, follow_redirects=False)
        again = client.get("/music/api/v1/static/cover", params={"coverId": "track_" + fake}, follow_redirects=False)
    assert resp.status_code == 200 and resp.content == LX_IMG
    assert again.content == LX_IMG
    assert calls == {"cover": 1, "summary": 0}
    assert pubpl.cover_url_for(guid) == "http://img.test/kg8888.jpg"


def test_lx_chart_cover_resolve_wait_is_bounded(monkeypatch, tmp_path):
    """解析超过等待上限：本次先回占位图且不进入冷却；后台任务完成后地址留存，下次直接出图。"""
    _lx_chart_env(monkeypatch, tmp_path)
    monkeypatch.setattr(pubpl, "_COVER_RESOLVE_WAIT_S", 0.2)
    entry = LX_SELECTION[0]
    guid = pubpl.playlist_guid(entry)

    async def slow_cover(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.6)
        return httpx.Response(200, json={"ok": True, "data": {"cover_url": "http://img.test/slow.jpg"}})

    calls = _lx_wire(slow_cover)

    async def run() -> tuple:
        # 绕过 HTTP 层直接调用解析函数：在真实事件循环里验证等待上限、后台任务与冷却。
        first = await pubpl.resolve_chart_cover(app.state, guid, entry)
        cooldown = pubpl._cover_fail_until.get(guid, 0.0) > time.monotonic()
        inflight = len(pubpl._cover_tasks)
        await asyncio.sleep(0.8)
        remembered = pubpl.cover_url_for(guid)
        second = await pubpl.resolve_chart_cover(app.state, guid, entry)
        return first, cooldown, inflight, remembered, second

    first, cooldown, inflight, remembered, second = asyncio.run(run())
    assert (first, second, remembered) == ("", "http://img.test/slow.jpg", "http://img.test/slow.jpg")
    assert cooldown is False and inflight == 1
    assert calls["cover"] == 1


def test_chart_cover_resolve_failure_cools_down():
    """解析失败进入冷却：120 秒内再次解析不再请求洛雪适配服务。"""
    calls = _lx_wire(lambda request: httpx.Response(502, json={"ok": False, "error": "chart cover unavailable"}))
    entry = LX_SELECTION[0]
    guid = pubpl.playlist_guid(entry)

    async def run():
        first = await pubpl.resolve_chart_cover(app.state, guid, entry)
        second = await pubpl.resolve_chart_cover(app.state, guid, entry)
        return first, second

    assert asyncio.run(run()) == ("", "")
    assert calls["cover"] == 1


def test_chart_cover_background_failure_cools_down():
    calls = _lx_wire(lambda request: httpx.Response(502))
    entry = LX_SELECTION[0]
    guid = pubpl.playlist_guid(entry)

    async def run():
        assert await pubpl.resolve_chart_cover(app.state, guid, entry, wait_s=0) == ""
        await pubpl._cover_tasks[guid]
        assert await pubpl.resolve_chart_cover(app.state, guid, entry) == ""

    asyncio.run(run())
    assert calls["cover"] == 1


def test_resolved_chart_cover_survives_summary_refresh():
    """解析到的榜单封面不被上游空封面冲掉，并写回已存在的摘要快照供重启后使用。"""
    entry = LX_SELECTION[0]
    guid = pubpl.playlist_guid(entry)
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"ok": True, "data": LX_SUMMARY})), base_url="http://lx")

    async def run():
        try:
            first = await pubpl._fetch_summary(client, entry)
            changed = pubpl.remember_cover_url(guid, "http://img.test/kg8888.jpg")
            same = pubpl.remember_cover_url(guid, "http://img.test/kg8888.jpg")
            second = await pubpl._fetch_summary(client, entry)
            return first, changed, same, second
        finally:
            await client.aclose()

    first, changed, same, second = asyncio.run(run())
    assert first["cover_url"] == ""
    assert (changed, same) == (True, False)
    assert second["cover_url"] == "http://img.test/kg8888.jpg"
    disk = json.loads(Path(pubpl._summary_disk_path(guid)).read_text(encoding="utf-8"))
    assert disk["summary"]["cover_url"] == "http://img.test/kg8888.jpg"
    pubpl.reset_for_test()
    assert pubpl.cover_url_for(guid) == "http://img.test/kg8888.jpg"


@pytest.mark.anyio
async def test_load_summary_concurrent_waiters_respect_independent_show_source(monkeypatch):
    """共享单次上游拉取时，不同调用方各自按 show_source 渲染卡片名称。"""
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fake_fetch(client, entry):
        calls.append(entry["id"])
        entered.set()
        await release.wait()
        return dict(SUMMARY)

    monkeypatch.setattr(pubpl, "_fetch_summary", fake_fetch)
    monkeypatch.setattr(pubpl, "_provider_client", lambda *args: None)

    first = asyncio.create_task(pubpl.load_summary(app.state, SELECTION[0], show_source=True))
    await entered.wait()
    second = asyncio.create_task(pubpl.load_summary(app.state, SELECTION[0], show_source=False))
    await asyncio.sleep(0)
    release.set()

    card_with_tag, card_plain = await asyncio.gather(first, second)
    assert card_with_tag["name"] == "[网易] 热歌榜"
    assert card_plain["name"] == "热歌榜"
    assert len(calls) == 1
