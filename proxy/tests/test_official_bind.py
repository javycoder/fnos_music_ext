"""Tests for official bind (v2.5.2a)：下载落库后写官方收藏/歌单 + tee 切歌续传。

覆盖：
- 收藏/加歌单 → 文件已在库 → 轮询官方库命中 → 官方写入 → 本地映射删除（去重显示）
- 官方库未收录超时 → 本地映射保留（兜底），上游无写调用
- tee 流式下载进行中收藏不重复下载
- tee 切歌续传：断点追加成功 / 源不支持续传回退整轨 / 生成器中断交接 part
- 旧会话伪装 id 取消收藏/移出歌单 → 登记翻译转发官方删除
- 收藏列表读取触发 bind=pending 自愈重试
- 新增配置键热重载
"""
import asyncio
import json
import os
import pathlib
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy.app as appmod
from proxy.app import (
    CONF,
    app,
    apply_env_hot_reload,
    fake_official_guid,
)

FAKE_KUWO1 = "online:kuwo:228908"
PL_CUSTOM = "pl-custom-1"
OFFICIAL_GUID = "official-guid-1"


@pytest.fixture(autouse=True)
def setup_official_bind_env(tmp_path, monkeypatch):
    appmod._SEARCH_CACHE.clear()
    appmod._full_fetch_tasks.clear()
    appmod._full_fetch_failed.clear()
    appmod._bind_pending.clear()
    appmod._bind_tasks.clear()
    appmod._bind_retry_last.clear()
    appmod._bind_retry_cursor.clear()
    appmod._bind_retry_backoff.clear()
    appmod._bind_scan_last.clear()
    appmod._tee_active.clear()
    appmod._tee_handoff_active.clear()
    appmod._bind_registry.clear()
    monkeypatch.setattr(appmod, "_bind_registry_loaded", True)
    monkeypatch.setattr(appmod, "_REGISTRY_WARMED", False)
    appmod._FAKE_GUID_REVERSE.clear()
    # 官方绑定登记落 tmp，快照反查不扫真实数据目录
    monkeypatch.setattr(appmod, "_HOME", str(tmp_path))
    monkeypatch.setenv("FNMUSIC_PLAY_HISTORY_DIR", str(tmp_path / "play_history"))

    dirs = {}
    for key in ("playlist_tracks", "online_favorites", "cache", "library"):
        dirs[key] = str(tmp_path / key)
        os.makedirs(dirs[key], exist_ok=True)
    monkeypatch.setitem(CONF, "plt_dir", dirs["playlist_tracks"])
    monkeypatch.setitem(CONF, "fav_dir", dirs["online_favorites"])
    monkeypatch.setitem(CONF, "cache_dir", dirs["cache"])
    monkeypatch.setitem(CONF, "library_dir", dirs["library"])
    monkeypatch.setitem(CONF, "tee_save_dir", dirs["library"])
    monkeypatch.setitem(CONF, "musicdl_enabled", True)
    monkeypatch.setitem(CONF, "lyric_field", "data.lyric")
    monkeypatch.setitem(CONF, "fav_auto_bind", True)
    monkeypatch.setattr(appmod, "_BIND_POLL_INTERVAL_S", 0.05)

    db_path = str(tmp_path / "music.db")
    monkeypatch.setitem(CONF, "music_db", db_path)

    upstream_calls: list[dict] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except Exception:
                body = None
        upstream_calls.append({"method": request.method, "path": request.url.path, "json": body})
        if request.url.path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"guid": "user-a"}})
        if request.method == "GET" and request.url.path.endswith("/favorite-track/list"):
            return httpx.Response(200, json={"code": 0, "msg": "", "data": {"list": [], "total": 0}})
        return httpx.Response(200, json={"code": 0, "msg": "", "data": None})

    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream_handler),
        base_url="http://unix",
    )

    def musicdl_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info":
            return httpx.Response(200, json={
                "ok": True, "id": "kuwo:228908", "source": "kuwo",
                "title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                "duration_s": 269, "ext": "mp3",
            })
        return httpx.Response(404)

    app.state.musicdl_client = httpx.AsyncClient(
        transport=httpx.MockTransport(musicdl_handler),
        base_url="http://127.0.0.1:8768",
    )
    app.state.musicbox_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"ok": False})),
        base_url="http://127.0.0.1:8770",
    )
    app.state.lx_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"ok": False})),
        base_url="http://127.0.0.1:8772",
    )

    yield {"db_path": db_path, "upstream_calls": upstream_calls, "dirs": dirs}

    appmod._full_fetch_tasks.clear()
    appmod._full_fetch_failed.clear()
    appmod._bind_pending.clear()
    appmod._bind_tasks.clear()
    appmod._bind_retry_last.clear()
    appmod._bind_retry_cursor.clear()
    appmod._bind_retry_backoff.clear()
    appmod._bind_scan_last.clear()
    appmod._tee_active.clear()
    appmod._tee_handoff_active.clear()
    appmod._bind_registry.clear()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def env(setup_official_bind_env):
    return setup_official_bind_env


def make_official_db(db_path: str, with_track: bool = True):
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT, year INTEGER, album_id INTEGER,
                            audio_file_id INTEGER, is_audio_file_deleted INTEGER DEFAULT 0,
                            is_admin_deleted INTEGER DEFAULT 0, is_cue INTEGER DEFAULT 0);
        CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT, size INTEGER, suffix TEXT,
                                 is_physical_file_deleted INTEGER DEFAULT 0);
        CREATE TABLE artist (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER);
        CREATE TABLE album (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE user (id INTEGER PRIMARY KEY, guid TEXT);
        CREATE TABLE favorite_track (user_id INTEGER, track_id INTEGER, updated_at INTEGER);
    """)
    if with_track:
        con.execute("INSERT INTO album (id, name) VALUES (1, '叶惠美')")
        con.execute("INSERT INTO artist (id, name) VALUES (1, '周杰伦')")
        audio = os.path.join(os.path.dirname(db_path), "library", "f.mp3")
        os.makedirs(os.path.dirname(audio), exist_ok=True)
        with open(audio, "wb") as handle:
            handle.write(b"test-audio")
        con.execute("INSERT INTO audio_file VALUES (1, ?, 10, 'mp3', 0)", (audio,))
        con.execute(
            "INSERT INTO track (id, guid, title, year, album_id, audio_file_id) VALUES (10, ?, '晴天', 2003, 1, 1)",
            (OFFICIAL_GUID,),
        )
        con.execute("INSERT INTO track_artist (track_id, artist_id) VALUES (10, 1)")
    con.commit()
    con.close()


def wait_for(pred, timeout: float = 6.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def upstream_posts(calls: list[dict], path_suffix: str) -> list[dict]:
    return [c for c in calls if c["method"] == "POST" and c["path"].endswith(path_suffix)]


def _force_explicit_save_intent(monkeypatch):
    """把歌单意图判定固定为"用户显式保存"，用于验证 legacy 显式保存通路。

    默认判定返回 unknown（issue #120：自动播放列表与显式保存同协议无法
    区分，add-track 不再触发自动下载/绑定）；显式保存的端到端行为只在
    判定可证实时启用。
    """
    async def explicit_intent(request, user_guid, playlist_guid):
        return appmod.PLAYLIST_INTENT_EXPLICIT_SAVE

    monkeypatch.setattr(appmod, "_playlist_download_intent", explicit_intent)


def test_favorite_full_bind_writes_official_and_removes_local(env, monkeypatch):
    """收藏 → 文件已在库 + 官方库已收录 → 官方收藏写入成功，本地映射删除。"""
    make_official_db(env["db_path"], with_track=True)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/favorite-track/create",
            json={"trackGUID": FAKE_KUWO1},
            cookies={"music-token": "valid_token"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"code": 0, "msg": "", "data": None}
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/favorite-track/create"))

    posts = upstream_posts(env["upstream_calls"], "/favorite-track/create")
    assert posts[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    # 本地映射已删（官方列表唯一显示）；绑定登记记录 fav 标记
    assert appmod.load_online_favorites("user-a") == []
    entry = appmod.lookup_bind_entry("user-a", FAKE_KUWO1)
    assert entry and entry["fav"] is True and entry["official"] == OFFICIAL_GUID


def test_playlist_full_bind_writes_official_and_removes_local(env, monkeypatch):
    """（意图判定证实显式保存时）加入自建歌单 → 文件已在库 + 官方库已收录
    → 官方歌单写入成功，本地附加条目删除。"""
    _force_explicit_save_intent(monkeypatch)
    make_official_db(env["db_path"], with_track=True)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/playlist/add-track",
            json={"guid": PL_CUSTOM, "trackGUIDs": [fake_official_guid(FAKE_KUWO1)]},
        )
        assert resp.status_code == 200
        assert resp.json() == {"code": 0, "msg": "", "data": None}
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/playlist/add-track"))

    posts = upstream_posts(env["upstream_calls"], "/playlist/add-track")
    assert posts[0]["json"] == {"guid": PL_CUSTOM, "trackGUIDs": [OFFICIAL_GUID]}
    assert appmod.load_playlist_tracks("user-a") == {}
    entry = appmod.lookup_bind_entry("user-a", FAKE_KUWO1)
    assert entry and PL_CUSTOM in entry["playlists"]


def test_bind_timeout_keeps_local_mapping(env, monkeypatch):
    """官方库尚未收录（超时调短）→ 上游无写调用，本地映射保留兜底。"""
    make_official_db(env["db_path"], with_track=False)
    monkeypatch.setitem(CONF, "official_bind_timeout_s", 0.2)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/favorite-track/create",
            json={"trackGUID": FAKE_KUWO1},
            cookies={"music-token": "valid_token"},
        )
        assert resp.status_code == 200
        assert wait_for(lambda: not appmod._bind_tasks)
        time.sleep(0.2)

    assert upstream_posts(env["upstream_calls"], "/favorite-track/create") == []
    items = appmod.load_online_favorites("user-a")
    assert len(items) == 1 and items[0]["guid"] == FAKE_KUWO1 and items[0]["bind"] == "pending"


def test_favorite_during_active_tee_stream_no_duplicate_download(env, monkeypatch):
    """tee 流式下载同 guid 进行中：收藏只登记意图，不重复注册后台下载。"""
    make_official_db(env["db_path"], with_track=False)
    recorded = []

    async def fake_download(guid, headers, **_kwargs):
        recorded.append(guid)

    monkeypatch.setattr(appmod, "_full_fetch_download", fake_download)
    appmod._tee_active[FAKE_KUWO1] = 1

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/favorite-track/create",
            json={"trackGUID": FAKE_KUWO1},
            cookies={"music-token": "valid_token"},
        )
        assert resp.status_code == 200

    assert recorded == []
    intent = appmod._bind_pending.get(FAKE_KUWO1, {}).get("user-a")
    assert intent and intent["fav"] is True


def test_stale_fake_guid_unfavorite_forwards_official_delete(env):
    """官方绑定完成后的旧会话伪装 id 取消收藏 → 登记翻译成官方 guid 撤销官方收藏。"""
    appmod._record_bind("user-a", FAKE_KUWO1, OFFICIAL_GUID)

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/favorite-track/delete",
            json={"trackGUID": fake_official_guid(FAKE_KUWO1)},
        )
        assert resp.status_code == 200
        assert resp.json() == {"code": 0, "msg": "", "data": None}

    deletes = upstream_posts(env["upstream_calls"], "/favorite-track/delete")
    assert deletes and deletes[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    assert appmod.lookup_bind_entry("user-a", FAKE_KUWO1) is None


def test_playlist_remove_forwards_bound_official(env):
    """旧会话假 id 移出歌单：登记命中 → 并入官方 remove 批次。"""
    appmod._record_bind("user-a", FAKE_KUWO1, OFFICIAL_GUID, playlist_guid=PL_CUSTOM)

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/playlist/remove-track",
            json={"guid": PL_CUSTOM, "trackGUIDs": [fake_official_guid(FAKE_KUWO1)]},
        )
        assert resp.status_code == 200
        assert resp.json() == {"code": 0, "msg": "", "data": None}

    removes = upstream_posts(env["upstream_calls"], "/playlist/remove-track")
    assert removes and OFFICIAL_GUID in removes[0]["json"]["trackGUIDs"]
    # 该登记只剩歌单标记：移除转发后整条清空
    assert appmod.lookup_bind_entry("user-a", FAKE_KUWO1) is None


def test_favorite_list_view_retries_pending_bind(env, monkeypatch):
    """自愈：bind=pending 条目在收藏列表被查看时补发官方绑定（重启恢复场景）。"""
    make_official_db(env["db_path"], with_track=True)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_online_favorites("user-a", [{
        "guid": FAKE_KUWO1, "createdAt": 1, "bind": "pending", "track": snapshot,
    }])

    with TestClient(app) as client:
        resp = client.get("/music/api/v1/favorite-track/list", cookies={"music-token": "t"})
        assert resp.status_code == 200
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/favorite-track/create"))

    posts = upstream_posts(env["upstream_calls"], "/favorite-track/create")
    assert posts[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    assert appmod.load_online_favorites("user-a") == []


@pytest.mark.anyio
async def test_resume_part_download_appends_and_finalizes(tmp_path, monkeypatch):
    """续传：Range 从断点续拉追加进 part，完成后转正并调度官方绑定。"""
    part = tmp_path / "x.mp3"
    part.write_bytes(b"a" * 1024)
    calls: dict = {}
    tail = b"b" * 1024

    class FakeResp:
        status_code = 206
        headers = {"content-range": f"bytes 1024-{1024 + len(tail) - 1}/2048",
                   "content-type": "audio/mpeg"}

        async def aclose(self):
            calls["closed"] = True

    async def empty_chunks():
        return
        yield b"never"

    async def fake_open(request, guid, range_header, force_mp3=False):
        calls["range"] = range_header
        return (FakeResp(), None, "mp3", {"title": "晴天", "artist": "周杰伦"},
                empty_chunks(), tail)

    monkeypatch.setattr(appmod, "_open_online_stream", fake_open)

    def fake_finalize(part_, guid, ext, info, tee_enabled):
        calls["finalize"] = (guid, ext, tee_enabled)
        return {"dest": part_, "title": info["title"], "artist": info["artist"], "album": ""}

    monkeypatch.setattr(appmod, "_tee_finalize", fake_finalize)
    monkeypatch.setattr(appmod, "_schedule_library_scan", lambda h: calls.setdefault("scan", True))
    monkeypatch.setattr(appmod, "_dispatch_official_binding",
                        lambda g, h, m: calls.setdefault("dispatch", g))

    ok = await appmod._resume_part_download(FAKE_KUWO1, str(part), 1024, 2048, "mp3", {})
    assert ok is True
    assert calls["range"] == "bytes=1024-"
    assert part.read_bytes() == b"a" * 1024 + tail
    assert calls["finalize"] == (FAKE_KUWO1, "mp3", True)
    assert calls["dispatch"] == FAKE_KUWO1 and calls["closed"]


@pytest.mark.anyio
async def test_resume_part_download_returns_false_when_finalize_rejected(tmp_path, monkeypatch):
    """续传完成后若 _tee_finalize 拒绝（如坏无损流），返回 False 且不调度扫描与绑定。"""
    part = tmp_path / "x.flac"
    part.write_bytes(b"a" * 1024)
    calls: dict = {}
    tail = b"b" * 1024

    class FakeResp:
        status_code = 206
        headers = {"content-range": f"bytes 1024-{1024 + len(tail) - 1}/2048",
                   "content-type": "audio/flac"}

        async def aclose(self):
            calls["closed"] = True

    async def empty_chunks():
        return
        yield b"never"

    async def fake_open(request, guid, range_header, force_mp3=False):
        return (FakeResp(), None, "flac", {"title": "晴天", "artist": "周杰伦"},
                empty_chunks(), tail)

    monkeypatch.setattr(appmod, "_open_online_stream", fake_open)
    monkeypatch.setattr(appmod, "_tee_finalize", lambda *args, **kwargs: None)
    monkeypatch.setattr(appmod, "_schedule_library_scan", lambda h: calls.setdefault("scan", True))
    monkeypatch.setattr(appmod, "_dispatch_official_binding",
                        lambda g, h, m: calls.setdefault("dispatch", g))

    ok = await appmod._resume_part_download(FAKE_KUWO1, str(part), 1024, 2048, "flac", {})
    assert ok is False
    assert "scan" not in calls and "dispatch" not in calls
    assert calls.get("closed") is True


@pytest.mark.anyio
async def test_handoff_falls_back_to_full_download_on_no_range(tmp_path, monkeypatch):
    """源忽略 Range 返回 200：不可续传 → 删半截 part 回退整轨重下。"""
    part = tmp_path / "x.mp3"
    part.write_bytes(b"0123456789")
    calls: dict = {}

    class FakeResp:
        status_code = 200
        headers = {"content-type": "audio/mpeg"}

        async def aclose(self):
            pass

    async def fake_open(request, guid, range_header, force_mp3=False, fresh_url=False):
        return (FakeResp(), None, "mp3", {}, None, b"")

    monkeypatch.setattr(appmod, "_open_online_stream", fake_open)

    async def fake_full(guid, headers, force_mp3=False, fresh_url=False, **_kwargs):
        calls["full"] = (guid, fresh_url)

    monkeypatch.setattr(appmod, "_full_fetch_download", fake_full)

    await appmod._tee_handoff_download(FAKE_KUWO1, str(part), 10, 20, "mp3", {})
    assert calls["full"] == (FAKE_KUWO1, True)  # 续传失败回退整轨重下时旁路 lx 直链缓存
    assert not os.path.exists(part)


@pytest.mark.anyio
async def test_disconnect_mid_stream_hands_off_part(env, monkeypatch):
    """切歌（客户端断开）不中断下载：未写完的 part 交接给后台续传。"""
    handed: dict = {}

    def fake_register_handoff(guid, part, written, expected, ext, headers_factory):
        handed.update(guid=guid, part=part, written=written, expected=expected)

    monkeypatch.setattr(appmod, "_register_tee_handoff", fake_register_handoff)

    async def source():
        for _ in range(10):
            yield b"x" * 1024

    resp = httpx.Response(200, headers={"content-length": "10240"})
    response = appmod.stream_tee_response(
        resp, FAKE_KUWO1, None,
        chunks=source(), first_chunk=b"x" * 1024,
        pre_info={"title": "T", "artist": "A"},
    )
    gen = response.body_iterator
    await anext(gen)  # 拿到第一块
    await gen.aclose()  # 切歌：客户端断开
    parts = list(pathlib.Path(env["dirs"]["library"]).rglob("*.part"))
    assert len(parts) == 1
    assert handed["guid"] == FAKE_KUWO1
    assert handed["written"] == 1024 and handed["expected"] == 10240
    assert FAKE_KUWO1 not in appmod._tee_active


def test_env_hot_reload_new_keys(tmp_path, monkeypatch):
    """新增配置键纳入 .env 热重载。"""
    monkeypatch.delenv("FNMUSIC_OFFICIAL_BIND_TIMEOUT_S", raising=False)
    monkeypatch.delenv("FNMUSIC_TEE_HANDOFF_MAX", raising=False)
    env_file = str(tmp_path / ".env")
    with open(env_file, "w", encoding="utf-8") as f:
        f.write("FNMUSIC_OFFICIAL_BIND_TIMEOUT_S=300\nFNMUSIC_TEE_HANDOFF_MAX=5\n")
    try:
        changed = apply_env_hot_reload(env_file)
        assert "official_bind_timeout_s" in changed and "tee_handoff_max" in changed
        assert CONF["official_bind_timeout_s"] == 300.0
        assert CONF["tee_handoff_max"] == 5
    finally:
        os.environ.pop("FNMUSIC_OFFICIAL_BIND_TIMEOUT_S", None)
        os.environ.pop("FNMUSIC_TEE_HANDOFF_MAX", None)


# --------------------------------------------------------------------------
# #67 回归：列表读取绝不补下载（路由级）
# - pending 条目文件缺失时，反复读列表（跨节流窗口）+ 模拟代理重启（清空内存
#   意图后再读），都只补登记绑定意图，不注册任何后台下载；
# - 文件已存在的条目则照旧重试官方绑定。
# --------------------------------------------------------------------------

def _no_download_guards(monkeypatch):
    downloads = []
    monkeypatch.setattr(appmod, "_register_background_fetch", lambda *a, **k: downloads.append(a))
    return downloads


def test_favorite_list_route_never_downloads_missing_files(env, monkeypatch):
    """收藏列表：pending 且无缓存文件 -> 跨节流窗口/重启模拟反复读取，零下载注册。"""
    downloads = _no_download_guards(monkeypatch)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: None)
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_online_favorites("user-a", [{
        "guid": FAKE_KUWO1, "createdAt": 1, "bind": "pending", "track": snapshot,
    }])

    with TestClient(app) as client:
        for _ in range(3):
            resp = client.get("/music/api/v1/favorite-track/list", cookies={"music-token": "t"})
            assert resp.status_code == 200
            # 在线条目仍正常合入列表（列表渲染不受自愈节流影响）
            assert any(it.get("guid") == appmod.fake_official_guid(FAKE_KUWO1)
                       for it in resp.json()["data"]["list"])
            # 意图被（重新）登记（重启恢复场景），但从未派发下载
            assert FAKE_KUWO1 in appmod._bind_pending
            assert downloads == []
            appmod._bind_retry_last.clear()  # 跨节流窗口（>60s 后的等效读取）
            # 模拟代理重启：内存意图清空，重启后首次列表读取
            appmod._bind_pending.clear()
            appmod._bind_tasks.clear()

    assert downloads == []
    assert appmod._full_fetch_tasks == {}


def test_playlist_detail_route_never_downloads_missing_files(env, monkeypatch):
    """歌单详情：官方歌单的 pending 在线条目 -> 反复读取，零下载注册。"""
    downloads = _no_download_guards(monkeypatch)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: None)
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_playlist_tracks("user-a", {
        PL_CUSTOM: [{"guid": FAKE_KUWO1, "addedAt": 1, "bind": "pending", "track": snapshot}],
    })

    with TestClient(app) as client:
        for _ in range(3):
            resp = client.get(
                "/music/api/v1/track/playlist-detail/list",
                params={"playlistGUID": PL_CUSTOM, "page": 1, "size": 50},
                cookies={"music-token": "t"},
            )
            assert resp.status_code == 200
            assert any(it.get("guid") == appmod.fake_official_guid(FAKE_KUWO1)
                       for it in resp.json()["data"]["list"])
            appmod._bind_retry_last.clear()
            appmod._bind_pending.clear()
            appmod._bind_tasks.clear()

    assert downloads == []
    assert appmod._full_fetch_tasks == {}


def test_playlist_pending_not_restored_nor_bound_for_unknown_intent(env, monkeypatch):
    """issue #120：意图不可证实的歌单 pending 条目——列表读取不恢复绑定
    意图，已有文件也不写官方（升级前自动播放列表的存量意图保持休眠）。"""
    downloads = _no_download_guards(monkeypatch)
    make_official_db(env["db_path"], with_track=True)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_playlist_tracks("user-a", {
        PL_CUSTOM: [{"guid": FAKE_KUWO1, "addedAt": 1, "bind": "pending", "track": snapshot}],
    })

    with TestClient(app) as client:
        resp = client.get(
            "/music/api/v1/track/playlist-detail/list",
            params={"playlistGUID": PL_CUSTOM, "page": 1, "size": 50},
            cookies={"music-token": "t"},
        )
        assert resp.status_code == 200
        time.sleep(0.5)

    assert downloads == []
    assert upstream_posts(env["upstream_calls"], "/playlist/add-track") == []
    assert FAKE_KUWO1 not in appmod._bind_pending


@pytest.mark.anyio
async def test_playlist_inflight_bind_write_skipped_for_unknown_intent(env, monkeypatch):
    """issue #120：写官方前的意图复核——升级前已在途的"收藏+歌单"混合意图
    任务遇到 unknown 判定时歌单不写官方，收藏部分照常完成。"""
    make_official_db(env["db_path"], with_track=True)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_online_favorites("user-a", [
        {"guid": FAKE_KUWO1, "createdAt": 1, "bind": "pending", "track": snapshot},
    ])
    appmod.save_playlist_tracks("user-a", {
        PL_CUSTOM: [{"guid": FAKE_KUWO1, "addedAt": 1, "bind": "pending", "track": snapshot}],
    })
    appmod._register_bind_intent(FAKE_KUWO1, "user-a", {"cookie": "sid=t"}, None)
    appmod._register_bind_intent(FAKE_KUWO1, "user-a", {"cookie": "sid=t"}, PL_CUSTOM)

    await appmod._bind_official_task(FAKE_KUWO1, "user-a", None)

    # 收藏照常写官方；歌单写入被意图复核拦截
    fav_posts = upstream_posts(env["upstream_calls"], "/favorite-track/create")
    assert fav_posts and fav_posts[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    assert upstream_posts(env["upstream_calls"], "/playlist/add-track") == []


def test_playlist_detail_route_retries_bind_only_for_existing_files(env, monkeypatch):
    """（意图判定证实显式保存时）歌单详情：已有缓存文件的 pending 条目重试
    官方绑定（不下载），缺失条目不动。"""
    _force_explicit_save_intent(monkeypatch)
    downloads = _no_download_guards(monkeypatch)
    make_official_db(env["db_path"], with_track=True)
    existing = env["dirs"]["library"] + "/f.mp3"

    def fake_find(guid):
        return existing if guid == FAKE_KUWO1 else None

    monkeypatch.setattr(appmod, "find_cache_file", fake_find)
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    missing = appmod.build_favorite_track_obj(
        "online:kuwo:999999", {"title": "missing", "artist": "none",
                               "id": "999999", "source": "kuwo"}, created_at=1,
    )
    appmod.save_playlist_tracks("user-a", {
        PL_CUSTOM: [
            {"guid": FAKE_KUWO1, "addedAt": 1, "bind": "pending", "track": snapshot},
            {"guid": "online:kuwo:999999", "addedAt": 2, "bind": "pending", "track": missing},
        ],
    })

    with TestClient(app) as client:
        resp = client.get(
            "/music/api/v1/track/playlist-detail/list",
            params={"playlistGUID": PL_CUSTOM, "page": 1, "size": 50},
            cookies={"music-token": "t"},
        )
        assert resp.status_code == 200
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/playlist/add-track"))

    assert downloads == []
    adds = upstream_posts(env["upstream_calls"], "/playlist/add-track")
    assert adds and adds[0]["json"]["trackGUIDs"] == [OFFICIAL_GUID]


@pytest.mark.asyncio
async def test_bound_online_favorite_uses_current_official_state_per_user(env):
    make_official_db(env["db_path"])
    with sqlite3.connect(env["db_path"]) as con:
        con.execute("INSERT INTO user VALUES (1, 'user-a')")
        con.execute("INSERT INTO user VALUES (2, 'user-b')")
        con.execute("INSERT INTO favorite_track VALUES (1, 10, 1)")
    appmod._bind_registry.update({
        "user-a": {FAKE_KUWO1: {"official": OFFICIAL_GUID, "fav": True}},
        "user-b": {FAKE_KUWO1: {"official": OFFICIAL_GUID, "fav": True}},
    })
    assert FAKE_KUWO1 in await appmod._online_favorite_set_for_user("user-a")
    assert FAKE_KUWO1 not in await appmod._online_favorite_set_for_user("user-b")
    # The binding registry is historical; cancellation through official UI wins.
    with sqlite3.connect(env["db_path"]) as con:
        con.execute("DELETE FROM favorite_track")
    assert FAKE_KUWO1 not in await appmod._online_favorite_set_for_user("user-a")


def test_play_history_keeps_heart_after_online_favorite_is_bound(env):
    """绑定完成后本地收藏记录已删除，最近播放仍按官方收藏显示红心。"""
    import proxy.recommend as dailyrec

    make_official_db(env["db_path"])
    with sqlite3.connect(env["db_path"]) as con:
        con.execute("INSERT INTO user VALUES (1, 'user-a')")
        con.execute("INSERT INTO favorite_track VALUES (1, 10, 1)")
    appmod._bind_registry.update({
        "user-a": {FAKE_KUWO1: {"official": OFFICIAL_GUID, "fav": True}},
    })
    dailyrec.record_online_play("user-a", FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦"})

    with TestClient(app) as client:
        resp = client.get("/music/api/v1/play-history/list")
    assert resp.status_code == 200
    by_title = {item.get("title"): item for item in resp.json()["data"]["list"]}
    assert by_title["晴天"]["isFavorite"] is True


def _write_audio(path: str, size: int = 64) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"m" * size)
    return path


def make_scanned_library(db_path: str, tracks: list[dict]) -> None:
    """带 audio_file 的官方库，供按落盘路径反查。"""
    con = sqlite3.connect(db_path)
    con.executescript("""
        DROP TABLE IF EXISTS track;
        DROP TABLE IF EXISTS artist;
        DROP TABLE IF EXISTS track_artist;
        DROP TABLE IF EXISTS album;
        DROP TABLE IF EXISTS audio_file;
        DROP TABLE IF EXISTS user;
        DROP TABLE IF EXISTS favorite_track;
        CREATE TABLE track (
            id INTEGER PRIMARY KEY,
            guid TEXT,
            title TEXT,
            duration_ms INTEGER DEFAULT 0,
            year INTEGER,
            album_id INTEGER,
            audio_file_id INTEGER,
            is_audio_file_deleted INTEGER DEFAULT 0,
            is_admin_deleted INTEGER DEFAULT 0,
            is_cue INTEGER DEFAULT 0
        );
        CREATE TABLE artist (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER);
        CREATE TABLE album (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE audio_file (
            id INTEGER PRIMARY KEY,
            path TEXT,
            size INTEGER,
            suffix TEXT,
            is_physical_file_deleted INTEGER DEFAULT 0
        );
        CREATE TABLE user (id INTEGER PRIMARY KEY, guid TEXT);
        CREATE TABLE favorite_track (user_id INTEGER, track_id INTEGER, updated_at INTEGER);
    """)
    artist_ids: dict[str, int] = {}
    for index, track in enumerate(tracks, start=1):
        track_id = int(track.get("id") or index * 10)
        names = track.get("artists")
        if not isinstance(names, list):
            names = [str(track.get("artist") or "")]
        con.execute("INSERT INTO album (id, name) VALUES (?, ?)", (index, track.get("album") or ""))
        con.execute(
            "INSERT INTO audio_file (id, path, size, suffix, is_physical_file_deleted) VALUES (?, ?, ?, ?, ?)",
            (
                index,
                track["path"],
                int(track.get("size") or 0),
                "mp3",
                int(track.get("physical_deleted") or 0),
            ),
        )
        con.execute(
            """INSERT INTO track (
                   id, guid, title, duration_ms, year, album_id, audio_file_id,
                   is_audio_file_deleted, is_admin_deleted, is_cue
               ) VALUES (?, ?, ?, ?, 2003, ?, ?, ?, ?, ?)""",
            (
                track_id,
                track["guid"],
                track["title"],
                int(track.get("duration_ms") or 1000),
                index,
                index,
                int(track.get("deleted") or 0),
                int(track.get("admin_deleted") or 0),
                int(track.get("cue") or 0),
            ),
        )
        for name in names:
            artist_id = artist_ids.get(name)
            if artist_id is None:
                artist_id = len(artist_ids) + 1
                artist_ids[name] = artist_id
                con.execute("INSERT INTO artist (id, name) VALUES (?, ?)", (artist_id, name))
            con.execute(
                "INSERT INTO track_artist (track_id, artist_id) VALUES (?, ?)",
                (track_id, artist_id),
            )
    con.commit()
    con.close()


class _ServiceIdentity:
    """把进程有效身份做成可观察的降权/提权开关（Windows 测试机没有 seteuid）。"""

    def __init__(self):
        self.uid = 1000
        self.gid = 1001

    def install(self, monkeypatch):
        monkeypatch.setattr(os, "geteuid", lambda: self.uid, raising=False)
        monkeypatch.setattr(os, "getegid", lambda: self.gid, raising=False)
        monkeypatch.setattr(os, "seteuid", lambda uid: setattr(self, "uid", uid), raising=False)
        monkeypatch.setattr(os, "setegid", lambda gid: setattr(self, "gid", gid), raising=False)


def test_saved_path_binds_even_when_tags_differ(env):
    """洛雪标签和扫描结果不一致时，认本次落盘文件，不认另一首同名曲。"""
    saved = _write_audio(os.path.join(env["dirs"]["library"], "saved.mp3"), 80)
    other = _write_audio(os.path.join(env["dirs"]["library"], "other.mp3"), 80)
    make_scanned_library(env["db_path"], [
        {
            "guid": OFFICIAL_GUID, "title": "扫描标题", "artist": "扫描歌手",
            "album": "扫描专辑", "path": saved, "size": 80,
        },
        {
            "id": 20, "guid": "other-guid", "title": "晴天", "artist": "周杰伦",
            "album": "叶惠美", "path": other, "size": 80,
        },
    ])
    assert appmod.official_track_guid_by_tags("晴天", "周杰伦", "未知专辑", saved) == OFFICIAL_GUID


def test_saved_path_not_indexed_does_not_bind_same_title(env):
    """文件还没被扫进库时，不把另一条同名标签曲目写进歌单。"""
    pending = _write_audio(os.path.join(env["dirs"]["library"], "pending.mp3"), 70)
    other = _write_audio(os.path.join(env["dirs"]["library"], "already.mp3"), 70)
    make_scanned_library(env["db_path"], [{
        "guid": "other-guid", "title": "晴天", "artist": "周杰伦",
        "album": "叶惠美", "path": other, "size": 70,
    }])
    guid, reason = appmod._lookup_official_track_guid("晴天", "周杰伦", "叶惠美", pending)
    assert guid is None and reason == "path-not-indexed"


def test_ambiguous_basename_and_size_does_not_bind(env):
    saved = _write_audio(os.path.join(env["dirs"]["library"], "nested", "晴天.mp3"), 90)
    make_scanned_library(env["db_path"], [
        {
            "guid": "a", "title": "甲", "artist": "甲", "album": "",
            "path": os.path.join(env["dirs"]["library"], "one", "晴天.mp3"), "size": 90,
        },
        {
            "id": 20, "guid": "b", "title": "乙", "artist": "乙", "album": "",
            "path": os.path.join(env["dirs"]["library"], "two", "晴天.mp3"), "size": 90,
        },
    ])
    guid, reason = appmod._lookup_official_track_guid("晴天", "周杰伦", "", saved)
    assert guid is None and reason == "path-ambiguous"


def test_soft_deleted_saved_path_is_not_bound(env):
    saved = _write_audio(os.path.join(env["dirs"]["library"], "gone.mp3"), 40)
    other = _write_audio(os.path.join(env["dirs"]["library"], "live.mp3"), 40)
    make_scanned_library(env["db_path"], [
        {
            "guid": OFFICIAL_GUID, "title": "晴天", "artist": "周杰伦",
            "album": "叶惠美", "path": saved, "size": 40, "deleted": 1,
        },
        {
            "id": 20, "guid": "live-guid", "title": "晴天", "artist": "周杰伦",
            "album": "叶惠美", "path": other, "size": 40,
        },
    ])
    guid, reason = appmod._lookup_official_track_guid("晴天", "周杰伦", "叶惠美", saved)
    assert guid is None and reason == "path-not-indexed"


@pytest.mark.parametrize("flag", ["deleted", "admin_deleted", "physical_deleted"])
def test_deleted_rows_do_not_match_tags_or_favorite(env, flag):
    audio = _write_audio(os.path.join(env["dirs"]["library"], "removed.mp3"), 50)
    make_scanned_library(env["db_path"], [{
        "guid": OFFICIAL_GUID, "title": "晴天", "artist": "周杰伦",
        "album": "叶惠美", "path": audio, "size": 50, flag: 1,
    }])
    assert appmod.official_track_guid_by_tags("晴天", "周杰伦", "叶惠美") is None
    assert appmod.library_file_by_tags("晴天", "周杰伦", "叶惠美") is None
    with sqlite3.connect(env["db_path"]) as con:
        con.execute("INSERT INTO user VALUES (1, 'user-a')")
        con.execute("INSERT INTO favorite_track VALUES (1, 10, 1)")
    assert appmod._bound_favorite_guids("user-a", {FAKE_KUWO1: {"official": OFFICIAL_GUID}}) == set()


def test_normalized_tags_bind_split_artists_without_dest(env):
    """没有可靠路径时，洛雪的「A/B」歌手集合仍能唯一命中拆开的官方歌手。"""
    audio = _write_audio(os.path.join(env["dirs"]["library"], "split.mp3"), 50)
    make_scanned_library(env["db_path"], [{
        "guid": OFFICIAL_GUID, "title": "晴天", "artists": ["周杰伦", "方文山"],
        "album": "叶惠美", "path": audio, "size": 50,
    }])
    assert appmod.official_track_guid_by_tags("晴天", "周杰伦/方文山", "未知专辑", "") == OFFICIAL_GUID


def test_normalized_tags_skip_ambiguous_title_artist(env):
    first = _write_audio(os.path.join(env["dirs"]["library"], "one.mp3"), 50)
    second = _write_audio(os.path.join(env["dirs"]["library"], "two.mp3"), 50)
    make_scanned_library(env["db_path"], [
        {
            "guid": "a", "title": "晴天", "artist": "周杰伦",
            "album": "叶惠美", "path": first, "size": 50,
        },
        {
            "id": 20, "guid": "b", "title": "晴天", "artist": "周杰伦",
            "album": "十一月的萧邦", "path": second, "size": 50,
        },
    ])
    guid, reason = appmod._lookup_official_track_guid("晴天", "周杰伦", "未知专辑", "")
    assert guid is None and reason == "no-tag-match"


def test_playlist_readd_sets_pending_and_binds(env, monkeypatch):
    """（意图判定证实显式保存时）开关开启后再次加入已在歌单里的在线曲，
    要补 pending 并完成官方改绑（issue #117）。"""
    _force_explicit_save_intent(monkeypatch)
    make_official_db(env["db_path"], with_track=True)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: env["dirs"]["library"] + "/f.mp3")
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_playlist_tracks("user-a", {
        PL_CUSTOM: [{"guid": FAKE_KUWO1, "addedAt": 1, "track": snapshot}],
    })

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/playlist/add-track",
            json={"guid": PL_CUSTOM, "trackGUIDs": [fake_official_guid(FAKE_KUWO1)]},
        )
        assert resp.status_code == 200
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/playlist/add-track"))

    posts = upstream_posts(env["upstream_calls"], "/playlist/add-track")
    assert posts[0]["json"] == {"guid": PL_CUSTOM, "trackGUIDs": [OFFICIAL_GUID]}
    assert appmod.load_playlist_tracks("user-a") == {}


def test_playlist_retry_uses_remembered_path_without_download(env, monkeypatch):
    """（意图判定证实显式保存时）重启后只剩 .ref：打开歌单按落盘路径重试
    绑定，不重新下载（issue #117）。"""
    _force_explicit_save_intent(monkeypatch)
    downloads = _no_download_guards(monkeypatch)
    saved = _write_audio(os.path.join(env["dirs"]["library"], "lx-saved.mp3"), 60)
    make_scanned_library(env["db_path"], [{
        "guid": OFFICIAL_GUID, "title": "库内标题", "artist": "库内歌手",
        "album": "库内专辑", "path": saved, "size": 60,
    }])
    appmod.remember_media_path(FAKE_KUWO1, saved)
    snapshot = appmod.build_favorite_track_obj(
        FAKE_KUWO1, {"title": "晴天", "artist": "周杰伦", "album": "",
                     "id": "228908", "source": "kuwo"}, created_at=1,
    )
    appmod.save_playlist_tracks("user-a", {
        PL_CUSTOM: [{"guid": FAKE_KUWO1, "addedAt": 1, "bind": "pending", "track": snapshot}],
    })

    with TestClient(app) as client:
        resp = client.get(
            "/music/api/v1/track/playlist-detail/list",
            params={"playlistGUID": PL_CUSTOM, "page": 1, "size": 50},
            cookies={"music-token": "t"},
        )
        assert resp.status_code == 200
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/playlist/add-track"))

    assert downloads == []
    posts = upstream_posts(env["upstream_calls"], "/playlist/add-track")
    assert posts[0]["json"]["trackGUIDs"] == [OFFICIAL_GUID]
    assert appmod.load_playlist_tracks("user-a") == {}


def test_bind_reads_db_inside_privileged_lease(env, monkeypatch):
    """（意图判定证实显式保存时）降权身份打不开官方库；绑定必须在 root
    租约内打开，结束后降回（issue #117）。"""
    _force_explicit_save_intent(monkeypatch)
    saved = _write_audio(os.path.join(env["dirs"]["library"], "priv.mp3"), 48)
    make_scanned_library(env["db_path"], [{
        "guid": OFFICIAL_GUID, "title": "不是晴天", "artist": "不是周杰伦",
        "album": "不是叶惠美", "path": saved, "size": 48,
    }])
    identity = _ServiceIdentity()
    identity.install(monkeypatch)
    real_exists = os.path.exists
    db_path = env["db_path"]

    def exists(path):
        if os.path.normcase(str(path)) == os.path.normcase(db_path) and os.geteuid() != 0:
            return False
        return real_exists(path)

    real_connect = sqlite3.connect

    def connect(target, *args, **kwargs):
        text = target if isinstance(target, str) else ""
        if os.geteuid() != 0 and os.path.basename(db_path) in text:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(os.path, "exists", exists)
    monkeypatch.setattr(appmod.sqlite3, "connect", connect)
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: saved)

    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/playlist/add-track",
            json={"guid": PL_CUSTOM, "trackGUIDs": [fake_official_guid(FAKE_KUWO1)]},
        )
        assert resp.status_code == 200
        assert wait_for(lambda: upstream_posts(env["upstream_calls"], "/playlist/add-track"))
        assert wait_for(lambda: appmod.load_playlist_tracks("user-a") == {})
        # 关闭 TestClient 时 lifespan 会故意提回 root，身份断言必须放在那之前。
        assert os.geteuid() == 1000
        assert os.getegid() == 1001

    posts = upstream_posts(env["upstream_calls"], "/playlist/add-track")
    assert posts[0]["json"] == {"guid": PL_CUSTOM, "trackGUIDs": [OFFICIAL_GUID]}


# === issue #180：文件已落盘但官方迟迟未收录 ===
# 默认配置没有扫描路径：绑定任务只能空等到 path-not-indexed 超时，收藏一直是
# pending。修复后等过宽限期仍未入库，就用触发用户自己的登录态请求官方补扫一次。

_STUCK_SCAN = "/music/api/v1/shared-library/scan"


@pytest.fixture
def scan_env(env, monkeypatch):
    """补扫用例共用：扫描状态逐例隔离，等待参数调到测试节奏。"""
    appmod._scan_state_by_user.clear()
    monkeypatch.setitem(CONF, "scan_delay_s", 0.0)
    monkeypatch.setitem(CONF, "official_bind_timeout_s", 1.0)
    yield env
    for state in appmod._scan_state_by_user.values():
        task = state.get("task")
        if task is not None and not task.done():
            task.cancel()
    appmod._scan_state_by_user.clear()


def _recording_upstream(calls: list[dict], on_scan=None) -> None:
    """记录完整请求（含请求头）的上游；收到扫描请求时调用 on_scan。"""
    def handler(request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads(request.content) if request.content else None
        except Exception:
            body = request.content.decode("utf-8", "replace")
        calls.append({
            "method": request.method, "path": request.url.path, "json": body,
            "headers": {key.lower(): value for key, value in request.headers.items()},
            "at": time.monotonic(),
        })
        if request.url.path.endswith("/user/me"):
            return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"guid": "user-a"}})
        if request.url.path.endswith("/scan"):
            if on_scan is not None:
                on_scan()
            return httpx.Response(200, json={"code": 0, "msg": "", "data": None})
        return httpx.Response(200, json={"code": 0, "msg": "", "data": None})

    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://unix")


def _scan_calls(calls: list[dict]) -> list[dict]:
    return [call for call in calls if call["path"].endswith("/scan")]


def _favorite_track(calls: list[dict]) -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/music/api/v1/favorite-track/create",
            json={"trackGUID": FAKE_KUWO1},
            cookies={"music-token": "valid_token"},
        )
        assert resp.status_code == 200
        assert wait_for(lambda: not appmod._bind_tasks)
        time.sleep(0.2)


def test_issue180_stuck_bind_requests_builtin_scan_then_binds(scan_env, monkeypatch):
    """文件已落盘、官方迟迟未收录 → 过宽限期后请求官方补扫 → 收录后完成绑定。

    补扫走内置接口、请求体 {"guid":""}，只带该用户自己的 cookie：不带 authx，
    也不走管理员会话。
    """
    saved = _write_audio(os.path.join(scan_env["dirs"]["library"], "stuck.mp3"), 80)
    make_scanned_library(scan_env["db_path"], [])
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: saved)
    monkeypatch.setattr(appmod, "_BIND_SCAN_GRACE_S", 0.3)
    calls: list[dict] = []

    def index_on_scan():
        # 官方补扫后把落盘文件收录进库
        make_scanned_library(scan_env["db_path"], [{
            "guid": OFFICIAL_GUID, "title": "晴天", "artist": "周杰伦",
            "album": "叶惠美", "path": saved, "size": 80,
        }])

    _recording_upstream(calls, on_scan=index_on_scan)
    _favorite_track(calls)

    scans = _scan_calls(calls)
    assert len(scans) == 1
    assert scans[0]["method"] == "POST"
    assert scans[0]["path"] == _STUCK_SCAN
    assert scans[0]["json"] == {"guid": ""}
    assert scans[0]["headers"]["cookie"] == "music-token=valid_token"
    assert scans[0]["headers"].get("content-type") == "application/json"
    assert "authx" not in scans[0]["headers"]
    # 宽限期内不催官方：落盘后先给官方文件事件留时间
    assert scans[0]["at"] - calls[0]["at"] >= appmod._BIND_SCAN_GRACE_S - 0.1
    assert not [call for call in calls if call["path"].endswith("/password-login")]
    assert upstream_posts(calls, "/favorite-track/create")[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    assert appmod.load_online_favorites("user-a") == []
    assert appmod._bind_retry_backoff == {}


def test_issue180_indexed_within_grace_needs_no_scan(scan_env, monkeypatch):
    """官方在宽限期内自行收录：照常绑定，不发补扫，也不记退避。"""
    saved = _write_audio(os.path.join(scan_env["dirs"]["library"], "quick.mp3"), 80)
    make_scanned_library(scan_env["db_path"], [{
        "guid": OFFICIAL_GUID, "title": "晴天", "artist": "周杰伦",
        "album": "叶惠美", "path": saved, "size": 80,
    }])
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: saved)
    monkeypatch.setattr(appmod, "_BIND_SCAN_GRACE_S", 30.0)
    real_lookup = appmod._lookup_official_track_guid
    lookups = []

    def lookup(*args, **kwargs):
        # 首次轮询时官方还没收录（文件事件稍后才到）
        lookups.append(1)
        if len(lookups) == 1:
            return None, "path-not-indexed"
        return real_lookup(*args, **kwargs)

    monkeypatch.setattr(appmod, "_lookup_official_track_guid", lookup)
    calls: list[dict] = []
    _recording_upstream(calls)
    _favorite_track(calls)

    assert _scan_calls(calls) == []
    assert upstream_posts(calls, "/favorite-track/create")[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    assert appmod.load_online_favorites("user-a") == []
    assert appmod._bind_retry_backoff == {}


@pytest.mark.parametrize("case", ["switch_off", "user_disabled", "file_missing"])
def test_issue180_no_builtin_scan_unless_enabled_and_file_present(scan_env, monkeypatch, case):
    """开关关闭 / 用户显式禁用 / 文件已不在盘上：不请求补扫，照旧超时保留本地映射。

    超时的条目记入退避，暂不占用自愈重试名额。
    """
    make_scanned_library(scan_env["db_path"], [])
    saved = os.path.join(scan_env["dirs"]["library"], "gone.mp3")
    if case != "file_missing":
        saved = _write_audio(saved, 80)
    if case == "switch_off":
        monkeypatch.setitem(CONF, "bind_scan_fallback", False)
    elif case == "user_disabled":
        monkeypatch.setitem(CONF, "library_scan_by_user", json.dumps({"user-a": ""}))
        assert appmod._scan_config("user-a", allow_default=True) == ("", "")
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: saved)
    monkeypatch.setattr(appmod, "_BIND_SCAN_GRACE_S", 0.2)
    calls: list[dict] = []
    _recording_upstream(calls)
    _favorite_track(calls)

    assert _scan_calls(calls) == []
    assert upstream_posts(calls, "/favorite-track/create") == []
    items = appmod.load_online_favorites("user-a")
    assert len(items) == 1 and items[0]["guid"] == FAKE_KUWO1 and items[0]["bind"] == "pending"
    assert appmod._bind_in_backoff("user-a", FAKE_KUWO1)


def test_issue180_configured_scan_path_still_wins(scan_env, monkeypatch):
    """已配置扫描路径：落盘扫描与补扫都走配置的接口和请求体，内置接口不参与。"""
    saved = _write_audio(os.path.join(scan_env["dirs"]["library"], "configured.mp3"), 80)
    make_scanned_library(scan_env["db_path"], [])
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: saved)
    monkeypatch.setattr(appmod, "_BIND_SCAN_GRACE_S", 0.2)
    monkeypatch.setitem(CONF, "scan_cooldown_s", 0.0)
    monkeypatch.setitem(CONF, "library_scan_path", "/custom/scan|{\"lib\":\"mine\"}")
    calls: list[dict] = []
    _recording_upstream(calls)
    _favorite_track(calls)

    scans = _scan_calls(calls)
    assert scans
    assert {call["path"] for call in scans} == {"/custom/scan"}
    assert all(call["json"] == {"lib": "mine"} for call in scans)
    assert appmod.load_online_favorites("user-a")[0]["bind"] == "pending"


def test_issue180_nudge_body_targets_library_containing_the_file(scan_env):
    """官方客户端调扫描接口时带曲库 guid：按落盘文件所在曲库取，取不到退回空 guid。"""
    con = sqlite3.connect(scan_env["db_path"])
    con.executescript("""
        CREATE TABLE shared_library (id INTEGER PRIMARY KEY, guid TEXT, path TEXT);
    """)
    for guid, folder in (("lib-guid-1", scan_env["dirs"]["library"]),
                         ("lib-guid-2", scan_env["dirs"]["cache"])):
        con.execute("INSERT INTO shared_library VALUES (?, ?, ?)",
                    (guid[-1], guid, os.path.join(folder, "music")))
    con.commit()
    con.close()

    inside = _write_audio(os.path.join(scan_env["dirs"]["library"], "music", "周杰伦", "晴天.mp3"))
    assert json.loads(appmod._default_scan_body(inside)) == {"guid": "lib-guid-1"}
    assert json.loads(appmod._default_scan_body(
        os.path.join(scan_env["dirs"]["cache"], "music", "a.mp3"))) == {"guid": "lib-guid-2"}
    # 库目录之外、以及官方库读不了（文件不存在）时退回空 guid
    other = os.path.join(scan_env["dirs"]["playlist_tracks"], "music", "a.mp3")
    assert json.loads(appmod._default_scan_body(other)) == {"guid": ""}
    assert json.loads(appmod._default_scan_body("")) == {"guid": ""}
    monkey_db = os.path.join(scan_env["dirs"]["cache"], "missing.db")
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(CONF, "music_db", monkey_db)
        assert json.loads(appmod._default_scan_body(inside)) == {"guid": ""}


@pytest.mark.anyio
async def test_issue180_nudge_at_most_once_per_user_window(scan_env, monkeypatch):
    """同一用户 300 秒内至多补扫一次；不同用户互不影响。"""
    posts: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append((request.headers.get("cookie", ""), request.url.path, request.content.decode()))
        return httpx.Response(200, json={"code": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://unix") as client:
        monkeypatch.setattr(appmod, "get_upstream_client", lambda app: client)
        appmod._nudge_stuck_library_scan({"cookie": "music-token=a"}, "user-a", "")
        appmod._nudge_stuck_library_scan({"cookie": "music-token=a"}, "user-a", "")
        appmod._nudge_stuck_library_scan({"cookie": "music-token=b"}, "user-b", "")
        tasks = [state["task"] for state in appmod._scan_state_by_user.values() if state.get("task")]
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)
    assert sorted(posts) == [("music-token=a", _STUCK_SCAN, '{"guid":""}'),
                             ("music-token=b", _STUCK_SCAN, '{"guid":""}')]

    # 未配置扫描路径且开关关闭：不发补扫，只等官方自行扫描
    monkeypatch.setitem(CONF, "bind_scan_fallback", False)
    appmod._nudge_stuck_library_scan({"cookie": "music-token=c"}, "user-c", "")
    assert "user-c" not in appmod._scan_state_by_user
    # 已配置扫描路径时与开关无关，照旧走配置
    monkeypatch.setitem(CONF, "library_scan_path", "/custom/scan|{}")
    appmod._nudge_stuck_library_scan({"cookie": "music-token=c"}, "user-c", "")
    assert appmod._scan_state_by_user["user-c"]["pending_headers"] == {"cookie": "music-token=c"}


def test_issue180_nudge_still_happens_when_bind_timeout_is_short(scan_env, monkeypatch):
    """等待入库的上限不到两个宽限期（FNMUSIC_OFFICIAL_BIND_TIMEOUT_S 最低 10 秒）时，
    宽限期缩到上限的一半：补扫照常发出并来得及生效，不会因为先超时而永远轮不到。"""
    saved = _write_audio(os.path.join(scan_env["dirs"]["library"], "short.mp3"), 80)
    make_scanned_library(scan_env["db_path"], [])
    monkeypatch.setattr(appmod, "find_cache_file", lambda guid: saved)
    monkeypatch.setitem(CONF, "official_bind_timeout_s", 10)
    assert appmod._BIND_SCAN_GRACE_S == 15.0
    calls: list[dict] = []

    def index_on_scan():
        make_scanned_library(scan_env["db_path"], [{
            "guid": OFFICIAL_GUID, "title": "晴天", "artist": "周杰伦",
            "album": "叶惠美", "path": saved, "size": 80,
        }])

    _recording_upstream(calls, on_scan=index_on_scan)
    started = time.monotonic()
    _favorite_track(calls)

    scans = _scan_calls(calls)
    assert len(scans) == 1 and scans[0]["path"] == _STUCK_SCAN
    assert calls[0]["at"] + 2.0 <= scans[0]["at"] <= calls[0]["at"] + 7.5, "约在上限一半处补扫"
    assert upstream_posts(calls, "/favorite-track/create")[0]["json"] == {"trackGUID": OFFICIAL_GUID}
    assert appmod.load_online_favorites("user-a") == []
    assert appmod._bind_retry_backoff == {}
    assert time.monotonic() - started < 9.5, "补扫后在上限内完成绑定，没有等到超时"


@pytest.mark.anyio
async def test_shared_library_bind_keeps_each_users_own_headers(monkeypatch):
    """共享曲库下一首歌对应多个用户的收藏意图：派发时只刷新触发者自己的登录态。

    其他用户沿用各自登记时的登录态——不能拿别人的 cookie 去写对方的官方收藏或请求补扫。
    """
    monkeypatch.setitem(CONF, "fav_auto_bind", True)
    monkeypatch.setitem(CONF, "tee_save_by_user", False)
    seen: dict[str, dict] = {}

    async def record(guid, user_guid, meta):
        intent = (appmod._bind_pending.get(guid) or {}).get(user_guid) or {}
        seen[user_guid] = dict(intent.get("headers") or {})

    monkeypatch.setattr(appmod, "_bind_official_task", record)

    def register():
        seen.clear()
        appmod._register_bind_intent(FAKE_KUWO1, "user-b", {"cookie": "music-token=b"})
        appmod._register_bind_intent(FAKE_KUWO1, "user-a", {"cookie": "music-token=old"})

    own = {"user-a": {"cookie": "music-token=old"}, "user-b": {"cookie": "music-token=b"}}
    register()
    # 触发者不明（转存完成等路径不带 user_guid）：谁也不刷新
    appmod._dispatch_official_binding(FAKE_KUWO1, {"cookie": "music-token=a"}, None)
    await asyncio.gather(*appmod._bind_tasks.values())
    assert seen == own

    register()
    # 触发者是 A：只刷新 A 的意图
    appmod._dispatch_official_binding(FAKE_KUWO1, {"cookie": "music-token=a-new"}, {"user_guid": "user-a"})
    await asyncio.gather(*appmod._bind_tasks.values())
    assert seen == {"user-a": {"cookie": "music-token=a-new"}, "user-b": {"cookie": "music-token=b"}}

    register()
    # 按用户目录模式照旧：同样只刷新触发者自己的
    monkeypatch.setitem(CONF, "tee_save_by_user", True)
    appmod._dispatch_official_binding(FAKE_KUWO1, {"cookie": "music-token=a-new"}, {"user_guid": "user-a"})
    await asyncio.gather(*appmod._bind_tasks.values())
    assert seen == {"user-a": {"cookie": "music-token=a-new"}, "user-b": {"cookie": "music-token=b"}}
