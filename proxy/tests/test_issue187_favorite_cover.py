"""issue #187：先试听再收藏时，滚动缓存转正必须带上封面地址并内嵌。"""
import json
import os

import pytest

from proxy import app as p
from proxy import recommend as dailyrec


GUID = "online:lx:kg:475038d9ed70ff036b75769e25b1937b"
COVER = "http://imge.kugou.com/stdmusic/1000/20261102/20261102165205729834.jpg"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in ("cache_dir", "library_dir", "fav_dir", "plt_dir"):
        monkeypatch.setitem(p.CONF, key, str(tmp_path / key))
        os.makedirs(p.CONF[key], exist_ok=True)
    monkeypatch.setenv("FNMUSIC_PLAY_HISTORY_DIR", str(tmp_path / "play_history"))
    monkeypatch.setenv("FNMUSIC_RECOMMEND_DIR", str(tmp_path / "recommend_cache"))
    monkeypatch.setenv("FNMUSIC_NM_PLAYLISTS_DIR", str(tmp_path / "nm_playlists"))
    os.makedirs(tmp_path / "play_history", exist_ok=True)
    monkeypatch.setitem(p.CONF, "tee_save_dir", str(tmp_path / "library"))
    monkeypatch.setitem(p.CONF, "auto_cover", True)
    monkeypatch.setitem(p.CONF, "music_db", str(tmp_path / "missing.db"))
    p._ONLINE_META.clear()
    p._COVER_GUID_URL_MEM.clear()
    yield
    p._ONLINE_META.clear()
    p._COVER_GUID_URL_MEM.clear()


def _write_history_without_cover():
    dailyrec.record_online_play("user-a", GUID, {
        "guid": GUID,
        "title": "岩滩火山 (大提琴纯音乐)",
        "artist": "花知音",
        "album": "知道不知道（养心纯音乐）",
        "source": "lx",
        "duration_s": 180.0,
    })


def test_fallback_reads_cover_from_online_meta_when_history_has_none():
    """播放历史只有标题时，兜底仍要从搜索登记取出封面地址。"""
    _write_history_without_cover()
    p.register_online_meta_one(
        GUID, "岩滩火山 (大提琴纯音乐)", "花知音",
        "知道不知道（养心纯音乐）", 180, COVER,
    )
    src = {}
    title, artist, album = p._tee_metadata_fallback(GUID, "", "", "", src)
    assert (title, artist, album) == (
        "岩滩火山 (大提琴纯音乐)", "花知音", "知道不知道（养心纯音乐）",
    )
    assert src.get("cover_url") == COVER


def test_snapshot_lookup_merges_cover_from_later_favorite():
    """播放历史没有封面时，不能挡住后面收藏快照里的封面地址。"""
    _write_history_without_cover()
    fav_path = os.path.join(p.CONF["fav_dir"], "user-a.json")
    with open(fav_path, "w", encoding="utf-8") as fh:
        json.dump({"items": [{
            "guid": GUID,
            "createdAt": 1,
            "track": {
                "guid": GUID,
                "title": "岩滩火山 (大提琴纯音乐)",
                "artist": "花知音",
                "album": {"name": "知道不知道（养心纯音乐）", "coverId": GUID},
                "cover_url": COVER,
            },
        }]}, fh)
    snap = p._lookup_online_snapshot(GUID)
    assert snap["title"] == "岩滩火山 (大提琴纯音乐)"
    assert p._cover_url_of(snap) == COVER


def test_favorite_track_obj_keeps_cover_url():
    obj = p.build_favorite_track_obj(GUID, {
        "title": "岩滩火山 (大提琴纯音乐)",
        "artist": "花知音",
        "album": "知道不知道（养心纯音乐）",
        "cover_url": COVER,
        "duration_s": 180,
    })
    assert obj.get("cover_url") == COVER
    assert obj.get("coverUrl") == COVER


@pytest.mark.anyio
async def test_best_effort_info_fills_cover_from_online_meta(monkeypatch):
    p.register_online_meta_one(
        GUID, "岩滩火山 (大提琴纯音乐)", "花知音",
        "知道不知道（养心纯音乐）", 180, COVER,
    )

    async def no_info(request, guid, include_lyric=True):
        return None

    monkeypatch.setattr(p, "_online_info", no_info)
    request = p.Request({"type": "http", "headers": [], "app": p.app})
    info = await p._best_effort_online_info(request, GUID)
    assert info.get("cover_url") == COVER


def test_history_snapshot_cover_prefers_online_meta():
    p.register_online_meta_one(
        GUID, "岩滩火山 (大提琴纯音乐)", "花知音",
        "知道不知道（养心纯音乐）", 180, COVER,
    )
    assert p._history_snapshot_cover(GUID, payload={}, retained=None) == COVER


def test_prepare_library_audio_uses_online_meta_cover(monkeypatch, tmp_path):
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"ID3fake")
    p.register_online_meta_one(GUID, "岩滩火山", "花知音", "专辑", 180, COVER)
    fetched = []
    embedded = []
    monkeypatch.setattr(p, "write_audio_tags", lambda *a, **k: None)
    monkeypatch.setattr(p, "download_cover_bytes", lambda url: fetched.append(url) or (b"\xff\xd8\xff", "image/jpeg"))
    monkeypatch.setattr(p, "embed_audio_cover", lambda path, data, mime: embedded.append(path) or True)
    p._prepare_library_audio(str(audio), GUID, "岩滩火山", "花知音", "专辑", {})
    assert fetched == [COVER]
    assert embedded == [str(audio)]


def test_prepare_library_audio_logs_missing_cover(monkeypatch, tmp_path, caplog):
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"ID3fake")
    monkeypatch.setattr(p, "write_audio_tags", lambda *a, **k: None)
    with caplog.at_level("INFO", logger="fnmusic_proxy"):
        p._prepare_library_audio(str(audio), GUID, "岩滩火山", "花知音", "专辑", {})
    assert any("cover embed skipped" in rec.getMessage() and GUID in rec.getMessage() for rec in caplog.records)
    assert COVER not in caplog.text


def _write_rolling_cache(guid, ext="flac"):
    path = os.path.join(p.CONF["cache_dir"], f"{p.cache_safe_guid(guid)}.{ext}")
    with open(path, "wb") as fh:
        fh.write(b"A" * 4096)
    return path


@pytest.mark.anyio
async def test_rolling_promote_embeds_cover_from_online_meta(monkeypatch):
    _write_history_without_cover()
    p.register_online_meta_one(
        GUID, "岩滩火山 (大提琴纯音乐)", "花知音",
        "知道不知道（养心纯音乐）", 180, COVER,
    )
    cached = _write_rolling_cache(GUID)
    installed = {}

    def install(part, guid, ext, title, artist, album, src, **kwargs):
        installed["src"] = dict(src)
        dest = os.path.join(p.CONF["library_dir"], "花知音 - 岩滩火山.flac")
        os.makedirs(p.CONF["library_dir"], exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(b"A" * 4096)
        return dest, False

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(p, "_install_library_audio", install)
    monkeypatch.setattr(p, "_auto_lyric_after_finalize", noop)
    monkeypatch.setattr(p, "_schedule_library_scan", lambda *a, **k: None)
    monkeypatch.setattr(p, "_dispatch_official_binding", lambda *a, **k: None)
    await p._promote_rolling_cache(GUID, {"cookie": "sid=test"}, cached)
    assert installed["src"].get("cover_url") == COVER


@pytest.mark.anyio
async def test_user_copy_passes_cover_url_into_finalize(monkeypatch):
    _write_history_without_cover()
    p.register_online_meta_one(
        GUID, "岩滩火山 (大提琴纯音乐)", "花知音",
        "知道不知道（养心纯音乐）", 180, COVER,
    )
    source = _write_rolling_cache(GUID)
    seen = {}

    def finalize(part, guid, ext, info, tee_enabled, *args, **kwargs):
        seen["info"] = dict(info or {})
        return {"dest": part, "title": "岩滩火山 (大提琴纯音乐)", "artist": "花知音", "album": "知道不知道（养心纯音乐）"}

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(p, "_tee_finalize", finalize)
    monkeypatch.setattr(p, "_auto_lyric_after_finalize", noop)
    monkeypatch.setattr(p, "_schedule_library_scan", lambda *a, **k: None)
    monkeypatch.setattr(p, "_dispatch_official_binding", lambda *a, **k: None)
    await p._copy_saved_audio_for_user(GUID, "user-a", source, {"cookie": "sid=test"}, info={})
    assert seen["info"].get("cover_url") == COVER


@pytest.mark.anyio
async def test_ensure_src_cover_url_fetches_online_info_when_local_empty(monkeypatch):
    async def fake_info(request, guid, include_lyric=True):
        assert guid == GUID
        return {"title": "岩滩火山", "artist": "花知音", "cover_url": COVER}

    monkeypatch.setattr(p, "_online_info", fake_info)
    src = {"title": "岩滩火山", "artist": "花知音"}
    request = p.Request({"type": "http", "headers": [], "app": p.app})
    await p._ensure_src_cover_url(request, GUID, src)
    assert src["cover_url"] == COVER


@pytest.mark.anyio
async def test_rolling_promote_fetches_cover_when_meta_and_history_missing(monkeypatch):
    _write_history_without_cover()
    cached = _write_rolling_cache(GUID)
    installed = {}

    async def fake_info(request, guid, include_lyric=True):
        return {"title": "岩滩火山 (大提琴纯音乐)", "artist": "花知音", "cover_url": COVER}

    def install(part, guid, ext, title, artist, album, src, **kwargs):
        installed["src"] = dict(src)
        dest = os.path.join(p.CONF["library_dir"], "花知音 - 岩滩火山.flac")
        os.makedirs(p.CONF["library_dir"], exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(b"A" * 4096)
        return dest, False

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(p, "_online_info", fake_info)
    monkeypatch.setattr(p, "_install_library_audio", install)
    monkeypatch.setattr(p, "_auto_lyric_after_finalize", noop)
    monkeypatch.setattr(p, "_schedule_library_scan", lambda *a, **k: None)
    monkeypatch.setattr(p, "_dispatch_official_binding", lambda *a, **k: None)
    await p._promote_rolling_cache(GUID, {"cookie": "sid=test"}, cached)
    assert installed["src"].get("cover_url") == COVER


@pytest.mark.anyio
async def test_static_cover_uses_online_meta_before_detail(monkeypatch):
    p.register_online_meta_one(
        GUID, "岩滩火山 (大提琴纯音乐)", "花知音",
        "知道不知道（养心纯音乐）", 180, COVER,
    )
    delivered = []

    async def fake_delivery(url, guid):
        delivered.append(url)
        return p.Response(content=b"img", media_type="image/jpeg")

    async def no_info(*args, **kwargs):
        raise AssertionError("search meta cover should be used before detail fetch")

    monkeypatch.setattr(p, "_cover_guid_url_lookup", lambda guid: "")
    monkeypatch.setattr(p, "_online_cover_delivery", fake_delivery)
    monkeypatch.setattr(p, "_online_info", no_info)
    request = p.Request({
        "type": "http",
        "method": "GET",
        "path": "/music/api/v1/static/cover",
        "headers": [],
        "query_string": f"coverId={GUID}".encode(),
        "app": p.app,
    })
    resp = await p.static_cover(request)
    assert resp.status_code == 200
    assert delivered == [COVER]
