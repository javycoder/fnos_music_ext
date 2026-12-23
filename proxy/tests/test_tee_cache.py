"""边听边存开关 / 保存路径回退 / 滚动缓存与 restore 清理行为测试。"""
import asyncio
import importlib
import logging
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

p = importlib.import_module("proxy.app")
gc = importlib.import_module("proxy.cache_gc")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in ("cache_dir", "library_dir", "fav_dir"):
        monkeypatch.setitem(p.CONF, key, str(tmp_path / key))
    monkeypatch.setitem(p.CONF, "music_db", str(tmp_path / "missing.db"))
    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    monkeypatch.setitem(p.CONF, "tee_save_dir", "")
    monkeypatch.setitem(p.CONF, "tee_save_mode", "auto")
    monkeypatch.setitem(p.CONF, "download_layout", "flat")
    monkeypatch.setenv("FNMUSIC_TEE_SAVE_MODE", "auto")
    monkeypatch.setattr(p, "_TEE_STAGED_CACHE", {})
    monkeypatch.setitem(p.CONF, "tee_cache_max", 2)
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", False)
    monkeypatch.setattr(p, "_TEE_SAVE_DIR_WARNED", False)
    p._full_fetch_tasks.clear()
    p._full_fetch_failed.clear()
    p._scan_last_attempt = 0.0
    p._scan_task = None
    if hasattr(p, "_scan_pending_headers"):
        p._scan_pending_headers = None
    monkeypatch.setitem(p.CONF, "library_scan_path", "")
    os.makedirs(p.CONF["library_dir"], exist_ok=True)
    yield
    p._full_fetch_tasks.clear()
    p._full_fetch_failed.clear()
    if p._scan_task is not None and not p._scan_task.done():
        p._scan_task.cancel()
    p._scan_last_attempt = 0.0
    if hasattr(p, "_scan_pending_headers"):
        p._scan_pending_headers = None


class Audio(httpx.AsyncByteStream):
    def __init__(self, payload=b"A" * 4096):
        self.payload = payload
        self.closed = False

    async def __aiter__(self):
        yield self.payload

    async def aclose(self):
        self.closed = True


@pytest.fixture
def listen(asgi_audio):
    async def play(guid, title="晴天", artist="周杰伦", ext="flac", range_header=None,
                   info=None, post_finalize=None, response=None, retained_factory=None):
        """完整试听并等待 ASGI 响应结束后的入库。"""
        if info is None:
            info = {"title": title, "artist": artist, "album": "叶惠美", "lyric": "[00:00.00]测试歌词"}
        if response is None:
            response = httpx.Response(200, stream=Audio())
        tee_response = p.stream_tee_response(
            response, guid, range_header,
            pre_info=info, resolved_ext=ext, post_finalize=post_finalize,
            retained_factory=retained_factory,
        )
        assert await asgi_audio(tee_response) == getattr(response.stream, "payload", b"A" * 4096)

    return play


def audio_files(directory):
    if not os.path.isdir(directory):
        return []
    return sorted(
        f for f in os.listdir(directory)
        if os.path.splitext(f)[1].lstrip(".").lower() in gc.AUDIO_EXTS
    )


@pytest.mark.anyio
async def test_tee_off_only_caches_into_cache_dir(monkeypatch, listen):
    """开关关：文件以 online_源_id 命名落 cache 目录，不进曲库，回放可命中；
    滚动缓存不属于"自动下载音乐"，无论歌词开关如何都不写歌词。"""
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    await listen("online:netease:186016")
    cache_dir, library_dir = p.CONF["cache_dir"], p.CONF["library_dir"]
    cached = os.path.join(cache_dir, "online_netease_186016.flac")
    assert os.path.isfile(cached)
    with open(cached, "rb") as f:
        assert f.read() == b"A" * 4096
    assert not os.path.exists(os.path.join(cache_dir, "online_netease_186016.lrc"))
    assert audio_files(library_dir) == []
    assert p.find_cache_file("online:netease:186016") == cached


@pytest.mark.anyio
async def test_tee_off_keeps_rolling_until_unified_cleanup(monkeypatch, listen):
    """开关关：试听音频登记到统一回收器，不再按曲数立即淘汰。"""
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    for i, guid in enumerate(["online:kuwo:1", "online:kuwo:2", "online:kuwo:3"]):
        await listen(guid, title=f"歌{i}")
        safe = p.cache_safe_guid(guid)
        os.utime(os.path.join(p.CONF["cache_dir"], f"{safe}.flac"), (1000 + i, 1000 + i))
    cache_dir = p.CONF["cache_dir"]
    assert sorted(f for f in os.listdir(cache_dir) if f.endswith(".flac")) == [
        "online_kuwo_1.flac", "online_kuwo_2.flac", "online_kuwo_3.flac",
    ]
    meta = os.path.join(cache_dir, ".fnmusic-playback-gc", "meta")
    assert len([name for name in os.listdir(meta) if name.endswith(".json")]) == 3
    assert audio_files(p.CONF["library_dir"]) == []


@pytest.mark.anyio
async def test_tee_on_ignores_cache_max(monkeypatch, listen):
    """开关开：tee_cache_max 不生效，全部永久保存且不滚动清理。"""
    monkeypatch.setitem(p.CONF, "tee_cache_max", 2)
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    await listen("online:kuwo:1", title="晴天")
    await listen("online:kuwo:2", title="七里香")
    await listen("online:kuwo:3", title="稻香")
    assert audio_files(p.CONF["library_dir"]) == [
        "周杰伦 - 七里香.flac", "周杰伦 - 晴天.flac", "周杰伦 - 稻香.flac",
    ]
    assert [f for f in os.listdir(p.CONF["cache_dir"]) if f.endswith((".flac", ".mp3"))] == []
    # 自动下载歌词开启：每首歌旁都有同名 .lrc
    library_dir = p.CONF["library_dir"]
    assert sorted(f for f in os.listdir(library_dir) if f.endswith(".lrc")) == [
        "周杰伦 - 七里香.lrc", "周杰伦 - 晴天.lrc", "周杰伦 - 稻香.lrc",
    ]


@pytest.mark.anyio
async def test_tee_save_dir_custom_path_used(monkeypatch, tmp_path, listen):
    """配置可用保存路径：文件落配置目录并写标签/歌词，ref 指向该文件。"""
    custom = str(tmp_path / "my-music")
    monkeypatch.setitem(p.CONF, "tee_save_dir", custom)
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    await listen("online:netease:186016")
    dest = os.path.join(custom, "周杰伦 - 晴天.flac")
    assert os.path.isfile(dest)
    assert os.path.isfile(os.path.join(custom, "周杰伦 - 晴天.lrc"))
    assert audio_files(p.CONF["library_dir"]) == []
    assert p.find_cache_file("online:netease:186016") == dest


@pytest.mark.anyio
async def test_tee_save_dir_unusable_falls_back(monkeypatch, tmp_path, caplog, listen):
    """配置路径不可用（被同名文件占位）：回退默认曲库目录并告警。"""
    blocked = str(tmp_path / "blocked")
    with open(blocked, "w") as f:
        f.write("not a directory")
    monkeypatch.setitem(p.CONF, "tee_save_dir", blocked)
    with caplog.at_level(logging.WARNING, logger="fnmusic_proxy"):
        await listen("online:netease:186016")
    assert os.path.isfile(os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.flac"))
    assert any("FNMUSIC_TEE_SAVE_DIR" in r.getMessage() and "不可用" in r.getMessage()
               for r in caplog.records)


@pytest.mark.anyio
async def test_rolling_ref_does_not_trap_library_promotion(monkeypatch, listen):
    """开关关→开的切换：滚动缓存留下的 ref 不得把后续保存困在 cache 目录。"""
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    await listen("online:kuwo:1")
    assert os.path.isfile(os.path.join(p.CONF["cache_dir"], "online_kuwo_1.flac"))
    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    await listen("online:kuwo:1")
    library_dir = p.CONF["library_dir"]
    assert os.path.isfile(os.path.join(library_dir, "周杰伦 - 晴天.flac"))
    with open(p.media_ref_path("online:kuwo:1"), encoding="utf-8") as f:
        assert os.path.dirname(f.read().strip()) == library_dir


# === 自动下载歌词（FNMUSIC_LYRIC_AUTO_DL，默认关） ===


@pytest.mark.anyio
async def test_lyric_auto_dl_off_no_lrc(monkeypatch, listen):
    """开关关（默认）：即使源返回了歌词也不落 .lrc，下载即完成、无歌词文件。"""
    assert p.CONF["lyric_auto_dl"] is False
    await listen("online:netease:186016")
    assert os.path.isfile(os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.flac"))
    assert not os.path.exists(os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc"))
    assert p.find_lyric_file("online:netease:186016") is None


@pytest.mark.anyio
async def test_lyric_auto_dl_on_writes_sidecar(monkeypatch, listen):
    """开关开：音乐完整落库成功后，info 里的歌词写到音频旁同名 .lrc。"""
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    await listen("online:netease:186016")
    library_dir = p.CONF["library_dir"]
    assert os.path.isfile(os.path.join(library_dir, "周杰伦 - 晴天.flac"))
    sidecar = os.path.join(library_dir, "周杰伦 - 晴天.lrc")
    assert os.path.isfile(sidecar)
    with open(sidecar, encoding="utf-8") as f:
        assert "测试歌词" in f.read()


class Broken(httpx.AsyncByteStream):
    """上游中途断流的音频流。"""

    async def __aiter__(self):
        yield b"A" * 2048
        raise RuntimeError("upstream reset")

    async def aclose(self):
        pass


@pytest.mark.anyio
async def test_lyric_auto_dl_on_download_failure_no_pollution(monkeypatch):
    """开关开但音频下载失败：音频与歌词都不落盘，目录无污染。"""
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    guid = "online:netease:186016"
    response = p.stream_tee_response(
        httpx.Response(200, stream=Broken()), guid, None,
        pre_info={"title": "晴天", "artist": "周杰伦", "album": "叶惠美", "lyric": "[00:00.00]测试歌词"},
        resolved_ext="flac",
    )
    with pytest.raises(RuntimeError):
        _ = b"".join([chunk async for chunk in response.body_iterator])
    library_dir = p.CONF["library_dir"]
    assert audio_files(library_dir) == []
    assert [f for f in os.listdir(library_dir) if f.endswith(".lrc")] == []
    if os.path.isdir(p.CONF["cache_dir"]):
        assert [f for f in os.listdir(p.CONF["cache_dir"])
                if f.endswith((".flac", ".lrc", ".part"))] == []


@pytest.mark.anyio
async def test_auto_lyric_after_finalize_fetches_when_missing(monkeypatch, listen):
    """开关开 + info 未带歌词：finalize 后补拉源站歌词并落音频旁。"""
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    calls = []

    async def fake_resolve(request, guid):
        calls.append(guid)
        p.write_lyric_cache(guid, "[00:00.00]补拉歌词", title="晴天", artist="周杰伦")
        return "[00:00.00]补拉歌词"

    monkeypatch.setattr(p, "resolve_online_lyric", fake_resolve)
    guid = "online:netease:186016"

    async def post(meta):
        await p._auto_lyric_after_finalize(_fake_request(), guid, meta)

    await listen(guid, info={"title": "晴天", "artist": "周杰伦", "album": "叶惠美"},
                 post_finalize=post)
    assert calls == [guid]
    sidecar = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc")
    assert os.path.isfile(sidecar)
    with open(sidecar, encoding="utf-8") as f:
        assert "补拉歌词" in f.read()


@pytest.mark.anyio
async def test_auto_lyric_after_finalize_guards(monkeypatch):
    """开关关 / 滚动缓存产物 / 已有歌词：三种情况都不发补拉请求。"""
    calls = []

    async def fake_resolve(request, guid):
        calls.append(guid)
        return ""

    monkeypatch.setattr(p, "resolve_online_lyric", fake_resolve)
    req = _fake_request()

    # 开关关（默认）：直接返回
    await p._auto_lyric_after_finalize(req, "online:netease:186016", {"dest": "/x/周杰伦 - 晴天.flac"})
    assert calls == []

    # 边听边存关：落盘产物是滚动缓存命名，不补歌词
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    rolling_dest = os.path.join(
        p.CONF["cache_dir"], f"{p.cache_safe_guid('online:netease:186016')}.flac")
    await p._auto_lyric_after_finalize(req, "online:netease:186016", {"dest": rolling_dest})
    assert calls == []

    # 已有歌词（音频旁 sidecar 已就位）：零请求
    audio = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.flac")
    with open(audio, "wb") as f:
        f.write(b"audio")
    p.remember_media_path("online:netease:186016", audio)
    with open(os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc"), "w", encoding="utf-8") as f:
        f.write("已有歌词")
    await p._auto_lyric_after_finalize(req, "online:netease:186016", {"dest": audio})
    assert calls == []


def test_cache_gc_purges_all_rolling_and_dead_refs(tmp_path):
    """purge_rolling：清空滚动音频+歌词；指向曲库存活文件的 ref 保留，陈旧 ref 清理。"""
    cache_dir = tmp_path / "cache"
    library_dir = tmp_path / "library"
    cache_dir.mkdir()
    library_dir.mkdir()
    library_audio = library_dir / "周杰伦 - 晴天.flac"
    library_audio.write_bytes(b"lib")

    def touch(path, mtime, content=b""):
        path.write_bytes(content)
        os.utime(path, (mtime, mtime))

    touch(cache_dir / "online_kuwo_1.mp3", 100)
    touch(cache_dir / "online_kuwo_1.lrc", 100, b"[00:00.00]lrc")
    touch(cache_dir / "online_kuwo_2.mp3", 200)
    touch(cache_dir / "online_kuwo_2.lrc", 200, b"[00:00.00]lrc")
    touch(cache_dir / "online_kuwo_3.mp3", 300)
    (cache_dir / "online_kuwo_1.ref").write_text(str(cache_dir / "online_kuwo_1"), encoding="utf-8")
    (cache_dir / "online_kuwo_2.ref").write_text(str(cache_dir / "online_kuwo_2"), encoding="utf-8")
    # 指向曲库存活文件：必须保留；指向已消失目标：清理；无关文件：不动。
    (cache_dir / "online_kuwo_9.ref").write_text(str(library_audio), encoding="utf-8")
    (cache_dir / "online_kuwo_8.ref").write_text(str(library_dir / "已删除"), encoding="utf-8")
    (cache_dir / "notes.txt").write_text("keep me", encoding="utf-8")

    removed = gc.purge_rolling(str(cache_dir))

    assert sorted(f for f in os.listdir(cache_dir) if f.endswith(".mp3")) == []
    assert not (cache_dir / "online_kuwo_1.lrc").exists()
    assert not (cache_dir / "online_kuwo_1.ref").exists()
    assert not (cache_dir / "online_kuwo_2.ref").exists()
    assert (cache_dir / "online_kuwo_9.ref").exists()
    assert not (cache_dir / "online_kuwo_8.ref").exists()
    assert (cache_dir / "notes.txt").exists()
    assert str(cache_dir / "online_kuwo_1.mp3") in removed


def test_cache_gc_cli_reads_env_cache_dir(tmp_path, capsys):
    """restore.sh 依赖的 CLI：--base 从 .env 解析 FNMUSIC_CACHE_DIR，keep=0 全清。"""
    base = tmp_path / "proj"
    cache_dir = tmp_path / "custom-cache"
    base.mkdir()
    cache_dir.mkdir()
    (base / ".env").write_text(
        "FNMUSIC_HOME='" + str(base) + "'\nFNMUSIC_CACHE_DIR='" + str(cache_dir) + "'\n",
        encoding="utf-8",
    )
    (cache_dir / "online_migu_600929.mp3").write_bytes(b"x" * 10)
    (cache_dir / "online_migu_600929.lrc").write_text("lrc", encoding="utf-8")
    (cache_dir / "other.json").write_text("{}", encoding="utf-8")

    assert gc.main(["--base", str(base)]) == 0
    out = capsys.readouterr().out
    assert str(cache_dir) in out and "removed=2" in out
    assert os.listdir(cache_dir) == ["other.json"]


def test_cache_gc_missing_dir_is_noop(tmp_path):
    assert gc.purge_rolling(str(tmp_path / "nope")) == []


class Whole(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        yield self.payload

    async def aclose(self):
        pass


class Done(httpx.AsyncByteStream):
    """已耗尽的迭代器：载荷已作为首块交付（对齐真实 _open_online_stream 语义）。"""

    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self):
        pass


def _fake_request():
    return p.Request({"type": "http", "headers": [(b"cookie", b"sid=test")], "app": p.app})


@pytest.mark.anyio
async def test_full_fetch_saves_library_for_windowed_client(monkeypatch):
    """定长窗口客户端：本响应不落盘，后台整轨下载把完整文件写进曲库。"""
    guid = "online:netease:186016"
    full = b"F" * 8192
    info = {"title": "晴天", "artist": "周杰伦", "album": "叶惠美"}
    opens = []

    async def fake_open(request, g, range_header, force_mp3=False, fresh_url=False):
        opens.append(range_header)
        if range_header is None:
            resp = httpx.Response(200, stream=Whole(full), headers={"content-length": str(len(full))})
            return (resp, None, "flac", info, Done(), full)
        resp = httpx.Response(
            206, stream=Whole(full[:1024]),
            headers={"content-length": "1024", "content-range": f"bytes 0-1023/{len(full)}"},
        )
        return (resp, None, "flac", info, Done(), full[:1024])

    monkeypatch.setattr(p, "_open_online_stream", fake_open)
    p._register_full_fetch(_fake_request(), guid)
    await asyncio.wait_for(p._full_fetch_tasks[guid], timeout=5.0)
    # 整轨下载走的是无 Range 请求
    assert opens == [None]
    dest = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.flac")
    assert os.path.isfile(dest)
    with open(dest, "rb") as f:
        assert f.read() == full
    assert guid not in p._full_fetch_tasks


@pytest.mark.anyio
async def test_full_fetch_dedup_and_failure_cooldown(monkeypatch):
    """同 guid 去重；失败进入冷却期，冷却期内不再注册新任务。"""
    guid = "online:migu:7"
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_open(request, g, range_header, force_mp3=False, fresh_url=False):
        calls.append(g)
        started.set()
        await release.wait()
        return None  # 视为打开失败

    monkeypatch.setattr(p, "_open_online_stream", fake_open)
    p._register_full_fetch(_fake_request(), guid)
    p._register_full_fetch(_fake_request(), guid)  # 在途任务：去重
    await asyncio.wait_for(started.wait(), timeout=5.0)
    release.set()
    await asyncio.wait_for(asyncio.gather(*p._full_fetch_tasks.values()), timeout=5.0)
    assert calls == [guid]
    # 失败后冷却：不注册新任务
    p._register_full_fetch(_fake_request(), guid)
    assert guid not in p._full_fetch_tasks


@pytest.mark.anyio
async def test_full_fetch_skips_when_cached_or_tee_off(monkeypatch):
    """缓存已命中或边听边存关闭时不注册下载任务。"""
    called = []

    async def fake_open(request, g, range_header, force_mp3=False, fresh_url=False):
        called.append(g)
        return None

    monkeypatch.setattr(p, "_open_online_stream", fake_open)
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    p._register_full_fetch(_fake_request(), "online:kuwo:1")
    assert p._full_fetch_tasks == {}
    # 缓存命中：同样不注册
    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    os.makedirs(p.CONF["cache_dir"], exist_ok=True)
    cached = os.path.join(p.CONF["cache_dir"], "online_kuwo_2.flac")
    with open(cached, "wb") as f:
        f.write(b"x" * 2048)
    p._register_full_fetch(_fake_request(), "online:kuwo:2")
    assert p._full_fetch_tasks == {}
    assert called == []


@pytest.mark.anyio
@pytest.mark.parametrize("status_code,content_range,content_length,expect_cached,expect_bg_task", [
    # 完整 206 响应：当前流直接写盘缓存，不应再调度多余的后台整轨下载
    (206, "bytes 0-4095/4096", "4096", True, False),
    # 完整 200 响应：当前流直接写盘缓存，不应再调度多余的后台整轨下载
    (200, None, "4096", True, False),
    # 部分切片响应：当前流不写盘，由后台整轨下载兜底落库
    (206, "bytes 0-1023/4096", "1024", False, True),
])
async def test_stream_track_bounded_range_caching_and_full_fetch_coordination(
    status_code, content_range, content_length, expect_cached, expect_bg_task, monkeypatch, asgi_audio
):
    """带定长 Range 访问 stream_track：若单次响应已为整轨，直接入库且不重复触发后台下载；切片则交由后台兜底。"""
    guid = f"online:kuwo:coord_{status_code}_{expect_cached}"
    audio_bytes = b"M" * 4096
    info = {"title": "夜曲", "artist": "周杰伦", "album": "十一月的萧邦"}

    monkeypatch.setitem(p.CONF, "musicdl_enabled", True)
    monkeypatch.setitem(p.CONF, "online_sources", "kuwo")
    async def fake_open(request, g, range_header, force_mp3=False, fresh_url=False, **kwargs):
        headers = {"content-type": "audio/mpeg"}
        if content_range:
            headers["content-range"] = content_range
        if content_length:
            headers["content-length"] = content_length
        resp = httpx.Response(status_code, headers=headers)
        chunks = Audio(audio_bytes if status_code == 200 or content_length == "4096" else audio_bytes[:1024])
        first = b""
        return (resp, None, "mp3", info, chunks, first)

    monkeypatch.setattr(p, "_open_online_stream", fake_open)
    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    req = p.Request({
        "type": "http", "method": "GET", "path": "/music/api/v1/track/stream",
        "query_string": f"guid={guid}".encode(),
        "headers": [(b"range", b"bytes=0-4095"), (b"cookie", b"sid=test")],
        "app": p.app,
    })
    resp = await p.stream_track(req)
    assert resp.status_code == status_code
    body = await asgi_audio(resp)
    assert len(body) == (4096 if expect_cached else 1024)
    assert bool(p.find_cache_file(guid)) == expect_cached
    if expect_bg_task:
        assert guid in p._full_fetch_tasks
    else:
        assert guid not in p._full_fetch_tasks


@pytest.mark.anyio
async def test_library_scan_disabled_by_default():
    """路径未配置（默认禁用）：落盘后完全不发起扫描。"""
    p._schedule_library_scan({"cookie": "sid=x"})
    assert p._scan_task is None


def test_builtin_bind_scan_requires_explicit_nudge():
    """issue #180：内置补扫只在绑定等入库卡住时显式触发；落盘的常规扫描默认仍然关闭。"""
    assert p.CONF["library_scan_path"] == ""
    p._scan_state_by_user.pop("issue180-user", None)
    # 开关默认开，但落盘的常规调度不带补扫参数：照旧不发
    p._schedule_library_scan({"cookie": "sid=x"}, user_guid="issue180-user")
    assert "issue180-user" not in p._scan_state_by_user
    assert p._scan_config() == ("", "")
    assert p._scan_config("issue180-user") == ("", "")
    # 只有补扫入口才拿到内置接口
    assert p._scan_config("issue180-user", allow_default=True) == (
        p._ADMIN_SCAN_PATH, p._DEFAULT_SCAN_BODY)


@pytest.mark.anyio
async def test_builtin_bind_scan_rechecks_switch_when_sending(monkeypatch):
    """补扫排队期间开关被关：工作协程发送前再核一次，关闭后不发，也不改走别的接口。"""
    user = "issue180-user"
    p._scan_state_by_user.pop(user, None)
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0.0)
    posts = []

    def handle(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"code": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://unix") as client:
        monkeypatch.setattr(p, "get_upstream_client", lambda app: client)
        p._nudge_stuck_library_scan({"cookie": "sid=x"}, user, "")
        p._scan_state(user)["task"].cancel()
        monkeypatch.setitem(p.CONF, "bind_scan_fallback", False)
        await asyncio.wait_for(p._run_scan_worker(0.0, user), timeout=5.0)
    assert posts == []
    assert p._scan_state(user)["status"] == "disabled"
    p._scan_state_by_user.pop(user, None)


@pytest.mark.anyio
async def test_library_scan_debounce_and_ttl(monkeypatch):
    """合并窗口内多次落盘只发一次；冷却 TTL 内（含失败）不再重发。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/shared-library/scan")
    # 合并窗口保持非零以验证防抖，但不必等生产默认的 3 秒。
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0.2)
    posts = []

    class ScanTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append((request.method, request.url.path))
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=ScanTransport(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        p._schedule_library_scan({"cookie": "sid=x"})
        p._schedule_library_scan({"cookie": "sid=y"})  # 合并窗口内：并入同一任务
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert posts == [("POST", "/music/api/v1/shared-library/scan")]
        # TTL 内：不重发
        p._schedule_library_scan({"cookie": "sid=z"})
        await asyncio.sleep(0.1)
        assert posts == [("POST", "/music/api/v1/shared-library/scan")]
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_first_library_scan_does_not_wait_for_cooldown_after_boot(monkeypatch):
    """运行时间不足冷却窗口时，尚未扫描的初始值不能阻塞首次扫描。"""
    from types import SimpleNamespace

    real_clock = time.monotonic
    started = real_clock()
    monkeypatch.setattr(p, "time", SimpleNamespace(monotonic=lambda: 10 + real_clock() - started))
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/shared-library/scan")
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    monkeypatch.setitem(p.CONF, "scan_cooldown_s", 90)
    posts = []

    def handle(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"code": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://unix") as client:
        monkeypatch.setattr(p, "get_upstream_client", lambda app: client)
        p._schedule_library_scan({"cookie": "sid=first"})
        await asyncio.wait_for(p._scan_task, timeout=0.5)
    assert posts == ["/music/api/v1/shared-library/scan"]


# === issue #52：重复曲目与「未知歌手-未知曲目」 ===


@pytest.mark.anyio
async def test_tee_metadata_fallback_from_retained_session(monkeypatch, listen):
    """源站 info 缺失/残缺时，内存搜索会话（retained_factory）兜底命名落库，
    不再以 unknown 进曲库；标签照常写入。"""
    tag_calls = []
    monkeypatch.setattr(p, "write_audio_tags", lambda *a, **k: tag_calls.append(a[1:4]))
    await listen("online:netease:186016", info={},
                 retained_factory=lambda: {"title": "晴天", "artist": "周杰伦", "album": "叶惠美"})
    library_dir = p.CONF["library_dir"]
    dest = os.path.join(library_dir, "周杰伦 - 晴天.flac")
    assert os.path.isfile(dest)
    assert audio_files(library_dir) == ["周杰伦 - 晴天.flac"]
    assert tag_calls == [("晴天", "周杰伦", "叶惠美")]
    with open(p.media_ref_path("online:netease:186016"), encoding="utf-8") as f:
        assert os.path.dirname(f.read().strip()) == library_dir


@pytest.mark.anyio
async def test_tee_all_metadata_missing_stays_out_of_library(monkeypatch, caplog, listen):
    """元数据全缺（无 info、无会话、无快照）：绝不以 unknown 进曲库，
    暂存 cache 可秒开重播（.ref 指向暂存文件），并留档告警。"""
    with caplog.at_level(logging.WARNING, logger="fnmusic_proxy"):
        await listen("online:netease:186016", info={})
    library_dir = p.CONF["library_dir"]
    assert audio_files(library_dir) == []
    assert not os.path.exists(os.path.join(library_dir, "unknown.flac"))
    cached = os.path.join(p.CONF["cache_dir"], "online_netease_186016.flac")
    assert os.path.isfile(cached)
    assert p.find_cache_file("online:netease:186016") == cached
    assert p._is_deferred_cache_file("online:netease:186016", cached)
    assert any("暂存" in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_cross_guid_same_song_reuses_existing_file(monkeypatch, listen):
    """issue #52 重复曲目：同曲跨 guid（聚合多源条目）二次落盘复用已有文件，
    不产生「歌手 - 歌名 (2)」或跨格式重复，两个 guid 都命中本地同一文件。"""
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    library_dir = p.CONF["library_dir"]
    await listen("online:netease:1", title="万疆", artist="李玉刚",
                 response=httpx.Response(200, stream=Audio(b"F" * 4096)))
    await listen("online:kuwo:2", title="万疆", artist="李玉刚", ext="mp3",
                 response=httpx.Response(200, stream=Audio(b"K" * 4096)))
    assert audio_files(library_dir) == ["李玉刚 - 万疆.flac"]
    dest = os.path.join(library_dir, "李玉刚 - 万疆.flac")
    with open(dest, "rb") as f:
        assert f.read() == b"F" * 4096  # 已有文件绝不被第二次落盘覆盖
    assert sorted(f for f in os.listdir(library_dir) if f.endswith(".lrc")) == ["李玉刚 - 万疆.lrc"]
    assert p.find_cache_file("online:netease:1") == dest
    assert p.find_cache_file("online:kuwo:2") == dest


@pytest.mark.anyio
async def test_finalize_reused_skips_tag_rewrite(monkeypatch, listen):
    """复用已有曲库文件（含用户自有同名文件）时不改写标签/封面，字节不动。"""
    library_dir = p.CONF["library_dir"]
    dest = os.path.join(library_dir, "周杰伦 - 晴天.flac")
    with open(dest, "wb") as f:
        f.write(b"USER" * 64)
    calls = []
    monkeypatch.setattr(p, "write_audio_tags", lambda *a, **k: calls.append("tags"))
    monkeypatch.setattr(p, "embed_audio_cover", lambda *a, **k: calls.append("embed"))
    await listen("online:kuwo:2", response=httpx.Response(200, stream=Audio(b"K" * 4096)))
    assert calls == []
    with open(dest, "rb") as f:
        assert f.read() == b"USER" * 64
    assert audio_files(library_dir) == ["周杰伦 - 晴天.flac"]
    assert p.find_cache_file("online:kuwo:2") == dest


@pytest.mark.anyio
async def test_deferred_cache_promoted_on_replay(monkeypatch, listen):
    """暂存的元数据缺失曲目：重播时元数据可补齐（内存会话/快照）即转正进曲库，
    cache 暂存文件移走、.ref 改指曲库、歌词随迁、不再识别为暂存形态。"""
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)

    async def fake_resolve(request, g):
        p.write_lyric_cache(g, "[00:00.00]补拉歌词", title="晴天", artist="周杰伦")
        return "[00:00.00]补拉歌词"

    monkeypatch.setattr(p, "resolve_online_lyric", fake_resolve)
    guid = "online:netease:186016"
    await listen(guid, info={})  # 首播元数据全缺 → 暂存
    library_dir = p.CONF["library_dir"]
    cached = os.path.join(p.CONF["cache_dir"], "online_netease_186016.flac")
    assert audio_files(library_dir) == []
    assert p._is_deferred_cache_file(guid, cached)

    await p._promote_deferred_cache(
        {"cookie": "sid=x"}, guid, cached,
        retained={"title": "晴天", "artist": "周杰伦", "album": "叶惠美"})
    dest = os.path.join(library_dir, "周杰伦 - 晴天.flac")
    assert audio_files(library_dir) == ["周杰伦 - 晴天.flac"]
    assert os.path.isfile(os.path.join(library_dir, "周杰伦 - 晴天.lrc"))
    assert not os.path.exists(cached)
    assert not p._is_deferred_cache_file(guid, cached)
    assert p.find_cache_file(guid) == dest
    with open(p.media_ref_path(guid), encoding="utf-8") as f:
        assert os.path.dirname(f.read().strip()) == library_dir


@pytest.mark.anyio
async def test_tee_off_replay_keeps_deferred_cache_and_reference(monkeypatch, listen):
    guid = "online:netease:issue156-deferred"
    await listen(guid, info={})
    cached = Path(p.CONF["cache_dir"]) / f"{p.cache_safe_guid(guid)}.flac"
    ref = Path(p.media_ref_path(guid))
    original_ref = ref.read_bytes()
    assert p._is_deferred_cache_file(guid, str(cached))
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    monkeypatch.setitem(p.CONF, "tee_save_by_user", False)
    monkeypatch.setitem(p.CONF, "fav_auto_bind", True)
    monkeypatch.setitem(p.CONF, "netease_direct_play", False)
    monkeypatch.setattr(p, "resolve_local_play", AsyncMock(return_value=None))
    metadata = {"title": "晴天", "artist": "周杰伦", "album": "叶惠美"}
    monkeypatch.setattr(p, "_retained_track", lambda *args: (metadata, None))
    scan = Mock()
    binding = Mock()
    monkeypatch.setattr(p, "_schedule_library_scan", scan)
    monkeypatch.setattr(p, "_dispatch_official_binding", binding)
    request = p.Request({
        "type": "http", "method": "GET", "path": "/music/api/v1/track/stream",
        "query_string": f"guid={guid}".encode(), "headers": [(b"cookie", b"sid=test")], "app": p.app,
    })
    existing_tasks = asyncio.all_tasks()
    response = await p.stream_track(request)
    new_tasks = asyncio.all_tasks() - existing_tasks
    assert b"".join([chunk async for chunk in response.body_iterator]) == b"A" * 4096
    await asyncio.gather(*new_tasks)
    assert cached.is_file()
    assert ref.read_bytes() == original_ref
    assert audio_files(p.CONF["library_dir"]) == []
    assert not new_tasks
    scan.assert_not_called()
    binding.assert_not_called()

    monkeypatch.setitem(p.CONF, "tee_save_enabled", True)
    existing_tasks = asyncio.all_tasks()
    response = await p.stream_track(request)
    new_tasks = asyncio.all_tasks() - existing_tasks
    assert b"".join([chunk async for chunk in response.body_iterator]) == b"A" * 4096
    assert len(new_tasks) == 1
    await asyncio.gather(*new_tasks)
    assert not cached.exists()
    assert audio_files(p.CONF["library_dir"]) == ["周杰伦 - 晴天.flac"]
    scan.assert_called_once()
    binding.assert_called_once()


@pytest.mark.anyio
async def test_queued_deferred_promotion_rechecks_tee_before_writing(monkeypatch, listen):
    guid = "online:netease:issue156-queued-deferred"
    await listen(guid, info={})
    cached = p.find_cache_file(guid)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def wait_to_promote(delay):
        entered.set()
        await resume.wait()

    monkeypatch.setattr(p.asyncio, "sleep", wait_to_promote)
    task = asyncio.create_task(p._promote_deferred_cache(
        {"cookie": "sid=test"}, guid, cached, {"title": "晴天", "artist": "周杰伦"}))
    await asyncio.wait_for(entered.wait(), timeout=2)
    monkeypatch.setitem(p.CONF, "tee_save_enabled", False)
    resume.set()
    await asyncio.wait_for(task, timeout=2)
    assert os.path.isfile(cached)
    assert p._is_deferred_cache_file(guid, cached)
    assert os.path.basename(cached) not in p.pbc._PINS
    assert audio_files(p.CONF["library_dir"]) == []


@pytest.mark.anyio
async def test_deferred_cache_promotion_skipped_while_metadata_missing(monkeypatch, listen):
    """重播时元数据仍缺：保持暂存原样（文件留在 cache、不进曲库）。"""
    guid = "online:netease:186016"
    await listen(guid, info={})
    cached = os.path.join(p.CONF["cache_dir"], "online_netease_186016.flac")
    await p._promote_deferred_cache({"cookie": "sid=x"}, guid, cached, retained={"album": "叶惠美"})
    assert audio_files(p.CONF["library_dir"]) == []
    assert os.path.isfile(cached)
    assert p._is_deferred_cache_file(guid, cached)


@pytest.mark.anyio
async def test_deferred_promotion_yields_before_moving_file(monkeypatch, listen):
    """转正任务先让渡再动文件（issue #52 出流竞态回归锁）。

    stream_track 缓存命中出流时，响应体生成器在本任务启动之后才 open(cached)。
    _promote_deferred_cache 必须先让出事件循环（等待窗口）再 os.replace，保证
    open 抢在文件移动之前完成（fd 打开后 replace 不影响已打开句柄）。
    """
    guid = "online:netease:186016"
    await listen(guid, info={})
    cached = os.path.join(p.CONF["cache_dir"], "online_netease_186016.flac")
    assert p._is_deferred_cache_file(guid, cached)

    install_at: list[float] = []
    real_install = p._install_library_audio

    def spy_install(*args, **kwargs):
        install_at.append(time.monotonic())
        return real_install(*args, **kwargs)

    monkeypatch.setattr(p, "_install_library_audio", spy_install)
    t0 = time.monotonic()
    task = asyncio.create_task(p._promote_deferred_cache(
        {"cookie": "sid=x"}, guid, cached,
        retained={"title": "晴天", "artist": "周杰伦", "album": "叶惠美"}))
    # 首个事件循环切片内文件必须原位（等价于保障出流 open 的机会窗口）
    await asyncio.sleep(0)
    assert os.path.isfile(cached)
    await task
    assert install_at, "promotion should have installed the audio"
    assert install_at[0] - t0 >= 0.4, "promotion must yield to serving before touching files"
    assert not os.path.exists(cached)
    assert audio_files(p.CONF["library_dir"]) == ["周杰伦 - 晴天.flac"]


# ---------------------------------------------------------------- 歌词 staged 分流

def _audio_into_library(guid, title="晴天", artist="周杰伦", ext="flac"):
    """往曲库目录放一个音频文件并记住媒体路径，让 lyric_cache_path 走「音频旁」。"""
    dest = os.path.join(p.CONF["library_dir"], f"{artist} - {title}.{ext}")
    with open(dest, "wb") as f:
        f.write(b"A" * 64)
    p.remember_media_path(guid, dest)
    return dest


@pytest.mark.anyio
async def test_lyric_write_to_remote_library_leaves_no_part(monkeypatch):
    """staged 场景（tee_save_dir 判定远程）：歌词接口直写路径分流到本地成文
    单次上传，曲库目录零 .part 残件（issue：*.lrc.<hex>.part 残留）。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:2"
    _audio_into_library(guid)
    lrc = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc")

    p.write_lyric_cache(guid, "[00:00.00]测试歌词", title="晴天", artist="周杰伦")

    assert os.path.isfile(lrc)
    with open(lrc, encoding="utf-8") as f:
        assert f.read().strip() == "[00:00.00]测试歌词"
    leftovers = [n for n in os.listdir(p.CONF["library_dir"]) if n.endswith(".part")]
    assert leftovers == []
    # 上传成功后 guid 引用已刷新
    assert p.recalled_media_stem(guid) == os.path.splitext(lrc)[0]


@pytest.mark.anyio
async def test_lyric_write_remote_same_content_second_call_no_op(monkeypatch):
    """staged 场景同内容二次写入（模拟并发/短间隔重复请求）：不再产生任何
    远程 IO 与暂存副本，曲库目录零 .part。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:3"
    _audio_into_library(guid, title="晴天", artist="周杰伦")
    lrc = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc")

    for _ in range(3):
        p.write_lyric_cache(guid, "[00:00.00]测试歌词", title="晴天", artist="周杰伦")

    assert os.path.isfile(lrc)
    leftovers = [n for n in os.listdir(p.CONF["library_dir"]) if n.endswith(".part")]
    assert leftovers == []
    staged = os.listdir(os.path.join(p.CONF["cache_dir"], "staging"))
    assert staged == []


@pytest.mark.anyio
async def test_lyric_write_remote_never_overwrites_existing(monkeypatch):
    """staged 场景曲库已有不同内容歌词：绝不覆盖（与 _staged_write_lyric 语义
    一致，保护用户自有歌词）。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:4"
    dest = _audio_into_library(guid)
    lrc = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc")
    with open(lrc, "w", encoding="utf-8") as f:
        f.write("[00:00.00]用户自有歌词")

    p.write_lyric_cache(guid, "[00:00.00]线上歌词", title="晴天", artist="周杰伦")

    with open(lrc, encoding="utf-8") as f:
        assert f.read().strip() == "[00:00.00]用户自有歌词"
    assert os.path.getsize(dest) == 64  # 音频也不受影响


@pytest.mark.anyio
async def test_lyric_write_local_library_keeps_part_rename(monkeypatch):
    """本地盘（direct 判定）行为与修复前一致：.part + rename 原子写，
    覆盖更新语义保留。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "direct")
    guid = "online:kuwo:5"
    _audio_into_library(guid)
    lrc = os.path.join(p.CONF["library_dir"], "周杰伦 - 晴天.lrc")

    p.write_lyric_cache(guid, "[00:00.00]第一版", title="晴天", artist="周杰伦")
    assert os.path.isfile(lrc)
    p.write_lyric_cache(guid, "[00:00.00]第二版", title="晴天", artist="周杰伦")

    with open(lrc, encoding="utf-8") as f:
        assert f.read().strip() == "[00:00.00]第二版"
    leftovers = [n for n in os.listdir(p.CONF["library_dir"]) if n.endswith(".part")]
    assert leftovers == []


@pytest.mark.anyio
async def test_lyric_write_no_audio_falls_into_cache_without_staging(monkeypatch):
    """第三档（无音频落 cache）：cache_dir 内恒为本地直写，即使 mode=staged
    也不引入 staging 拷贝，文件以 guid 命名。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:6"

    p.write_lyric_cache(guid, "[00:00.00]影子歌词", title="晴天", artist="周杰伦")

    shadow = os.path.join(p.CONF["cache_dir"], f"{p.cache_safe_guid(guid)}.lrc")
    assert os.path.isfile(shadow)
    staged_dir = os.path.join(p.CONF["cache_dir"], "staging")
    assert not os.path.isdir(staged_dir) or os.listdir(staged_dir) == []


def test_lyric_part_cleanup_failure_is_logged(monkeypatch, tmp_path, caplog):
    """本地直写路径清理残件失败不再静默吞掉：warning 带残件路径。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "direct")
    monkeypatch.setitem(p.CONF, "tee_save_dir", str(tmp_path / "lib"))
    os.makedirs(p.CONF["tee_save_dir"], exist_ok=True)
    guid = "online:kuwo:7"
    monkeypatch.setattr(p, "read_lyric_cache", lambda g: "")
    monkeypatch.setattr(p, "lyric_cache_path",
                        lambda g, title="", artist="": str(tmp_path / "lib" / "x.lrc"))
    monkeypatch.setattr(p.os, "replace",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    monkeypatch.setattr(p.os.path, "exists", lambda pp: "part" in str(pp))
    monkeypatch.setattr(p.os, "remove",
                        lambda pp: (_ for _ in ()).throw(OSError("gone")))
    with caplog.at_level(logging.WARNING):
        p.write_lyric_cache(guid, "[00:00.00]词")
    assert any(".part" in r.getMessage() and "gone" in r.getMessage()
               for r in caplog.records)


def test_tee_save_mode_hot_reload_invalidates_judgment_cache(tmp_path, monkeypatch):
    """热重载改 FNMUSIC_TEE_SAVE_MODE 后：CONF 同步新值、staged 判定缓存清空
    （否则旧判定复用到重启，改 direct/staged 不生效）。"""
    import importlib as _il
    env_file = str(tmp_path / ".env")

    def _apply(mode):
        with open(env_file, "w", encoding="utf-8") as f:
            f.write(f"FNMUSIC_TEE_SAVE_MODE={mode}\n")
        return p.apply_env_hot_reload(env_file)

    p._TEE_STAGED_CACHE[("auto", "/some/remote/dir")] = True
    changed = _apply("direct")
    assert "tee_save_mode" in changed
    assert p.CONF["tee_save_mode"] == "direct"
    assert p.tee_save_mode() == "direct"
    assert ("auto", "/some/remote/dir") not in p._TEE_STAGED_CACHE  # 缓存已清

    # 非法值被校验器拒绝：CONF 不动、无变更报告
    p._TEE_STAGED_CACHE[("direct", "/x")] = False
    changed = _apply("ultra")
    assert changed == []
    assert p.CONF["tee_save_mode"] == "direct"
    assert p._TEE_STAGED_CACHE[("direct", "/x")] is False  # 未误清


def test_lyric_judgment_uses_lyric_target_dir_not_tee_dir(tmp_path, monkeypatch):
    """歌词 staged 判定以歌词落点目录为基准：tee_save_dir 是本地而歌词落点
    （音频旁）在别处时，按歌词落点自身判定，不跟 tee_save_dir 走。"""
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    other = tmp_path / "other_lib"
    (other).mkdir()
    lrc = os.path.join(str(other), "x.lrc")

    assert p._dir_is_remote_mount(os.path.dirname(lrc)) is True
    # cache_dir 内恒直写
    cache_lrc = os.path.join(p.CONF["cache_dir"], "a.lrc")
    assert p._dir_is_remote_mount(os.path.dirname(cache_lrc)) is False


@pytest.mark.anyio
async def test_staged_stream_downloads_only_into_local_staging(monkeypatch, listen):
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:staged-stream"

    class InspectAudio(Audio):
        async def __aiter__(self):
            remote_parts = [name for name in os.listdir(p.CONF["library_dir"])
                            if name.endswith(".part")]
            assert remote_parts == []
            stage = p.staged_dir()
            assert any(name.endswith(".part") for name in os.listdir(stage))
            yield self.payload

    await listen(guid, ext="mp3", response=httpx.Response(200, stream=InspectAudio()))
    dest = p.recalled_media_path(guid)
    assert dest and open(dest, "rb").read() == b"A" * 4096
    assert os.listdir(p.staged_dir()) == []


@pytest.mark.parametrize("interrupted", [False, True])
def test_staged_upload_cleans_partial_final_name(tmp_path, monkeypatch, interrupted):
    source, target = tmp_path / "source.mp3", tmp_path / "target.mp3"
    source.write_bytes(b"A" * 4096)

    def partial_copy(source_file, target_file):
        target_file.write(source_file.read(10))
        if interrupted:
            raise OSError("connection lost")

    monkeypatch.setattr(p.shutil, "copyfileobj", partial_copy)
    assert p._upload_staged_file(str(source), str(target)) is False
    assert not target.exists()
    assert source.read_bytes() == b"A" * 4096


def test_staged_upload_never_overwrites_racing_user_file(tmp_path, monkeypatch):
    import builtins

    source, target = tmp_path / "source.mp3", tmp_path / "target.mp3"
    source.write_bytes(b"A" * 4096)
    real_open = builtins.open

    def racing_open(path, mode="r", *args, **kwargs):
        if str(path) == str(target) and mode == "xb":
            target.write_bytes(b"user-owned")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(p, "open", racing_open, raising=False)
    assert p._upload_staged_file(str(source), str(target)) is False
    assert target.read_bytes() == b"user-owned"


@pytest.mark.anyio
async def test_staged_failure_retains_cache_and_retries_without_false_success(monkeypatch, listen):
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:retry-staged"
    metadata = {"title": "晴天", "artist": "周杰伦", "album": "叶惠美"}
    original_upload = p._upload_staged_file
    monkeypatch.setattr(p, "_upload_staged_file", lambda *args: False)
    scans, bindings, finalized = [], [], []
    monkeypatch.setattr(p, "_schedule_library_scan", lambda *a: scans.append(a))
    monkeypatch.setattr(p, "_dispatch_official_binding", lambda *a: bindings.append(a))

    async def post_finalize(meta):
        finalized.append(meta)

    await listen(guid, ext="mp3", info=metadata, post_finalize=post_finalize)
    cached = p.find_cache_file(guid)
    assert cached and open(cached, "rb").read() == b"A" * 4096
    assert p._is_deferred_cache_file(guid, cached)
    assert audio_files(p.CONF["library_dir"]) == []
    assert scans == bindings == finalized == []
    assert os.listdir(p.staged_dir()) == []

    monkeypatch.setattr(p, "_upload_staged_file", original_upload)
    monkeypatch.setattr(p, "_tee_metadata_fallback",
                        lambda *a, **kw: ("晴天", "周杰伦", "叶惠美"))
    await p._promote_deferred_cache({}, guid, cached)
    dest = p.recalled_media_path(guid)
    assert dest and dest != cached and open(dest, "rb").read() == b"A" * 4096
    assert not os.path.exists(cached)
    assert len(scans) == len(bindings) == 1


@pytest.mark.anyio
async def test_staged_background_upload_failure_enters_retry_cooldown(monkeypatch):
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    guid = "online:kuwo:background-failure"
    payload = b"F" * 4096

    async def fake_open(*args, **kwargs):
        resp = httpx.Response(200, stream=Whole(payload),
                              headers={"content-length": str(len(payload))})
        return resp, None, "mp3", {"title": "晴天", "artist": "周杰伦"}, Done(), payload

    monkeypatch.setattr(p, "_open_online_stream", fake_open)
    monkeypatch.setattr(p, "_upload_staged_file", lambda *args: False)
    monkeypatch.setattr(p, "_schedule_library_scan",
                        lambda *args: pytest.fail("failed upload must not trigger scan"))
    monkeypatch.setattr(p, "_dispatch_official_binding",
                        lambda *args: pytest.fail("failed upload must not bind"))
    await p._full_fetch_download(guid, {})
    assert guid in p._full_fetch_failed
    cached = p.find_cache_file(guid)
    assert cached and open(cached, "rb").read() == payload
    assert audio_files(p.CONF["library_dir"]) == []
    assert os.listdir(p.staged_dir()) == []


@pytest.mark.parametrize("layout", ["flat", "artist", "album", "artist_album"])
def test_staged_install_respects_download_layout_and_reuses_file(tmp_path, monkeypatch, layout):
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    monkeypatch.setitem(p.CONF, "download_layout", layout)
    parts = {
        "flat": (),
        "artist": ("周杰伦",),
        "album": ("叶惠美",),
        "artist_album": ("周杰伦", "叶惠美"),
    }
    original = tmp_path / "original.part"
    original.write_bytes(b"A" * 4096)
    dest, reused = p._install_library_audio(
        str(original), "online:kuwo:layout", "mp3", "晴天", "周杰伦", "叶惠美", {})
    assert dest == os.path.join(p.CONF["library_dir"], *parts[layout], "周杰伦 - 晴天.mp3")
    assert not reused
    assert not original.exists()
    original.write_bytes(b"B" * 8192)
    monkeypatch.setattr(p, "write_audio_tags",
                        lambda *args: pytest.fail("reused audio must not be retagged"))
    again, reused = p._install_library_audio(
        str(original), "online:netease:layout", "mp3", "晴天", "周杰伦", "叶惠美", {})
    assert again == dest and reused
    assert open(dest, "rb").read() == b"A" * 4096
    assert not original.exists()


def test_staged_tasks_use_independent_work_files_and_preserve_failed_source(tmp_path, monkeypatch):
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    first, second = tmp_path / "first.part", tmp_path / "second.part"
    first.write_bytes(b"A" * 4096)
    second.write_bytes(b"B" * 8192)
    staged_paths = []

    def overlapping_tags(path, *args):
        staged_paths.append(path)
        if len(staged_paths) == 1:
            p._install_library_audio(
                str(second), "online:kuwo:overlap", "mp3", "晴天", "周杰伦", "叶惠美", {})
            assert open(path, "rb").read() == b"A" * 4096

    monkeypatch.setattr(p, "write_audio_tags", overlapping_tags)
    with pytest.raises(p._StagedSaveError):
        p._install_library_audio(
            str(first), "online:netease:overlap", "mp3", "晴天", "周杰伦", "叶惠美", {})
    assert len(set(staged_paths)) == 2
    assert first.read_bytes() == b"A" * 4096
    assert not second.exists()
    assert os.listdir(p.staged_dir()) == []
    assert p.recalled_media_path("online:netease:overlap") is None


def test_staged_install_holds_organization_lock(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    original = tmp_path / "download.part"
    original.write_bytes(b"A" * 4096)

    def check_lock(*args):
        def probe():
            acquired = p._LIBRARY_FILE_LOCK.acquire(blocking=False)
            if acquired:
                p._LIBRARY_FILE_LOCK.release()
            return acquired
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(probe).result(timeout=3) is False

    monkeypatch.setattr(p, "write_audio_tags", check_lock)
    p._install_library_audio(
        str(original), "online:kuwo:locked", "mp3", "晴天", "周杰伦", "叶惠美", {})


def test_staged_reuse_promotes_shadow_lyric_without_touching_audio(tmp_path, monkeypatch):
    monkeypatch.setitem(p.CONF, "tee_save_mode", "staged")
    monkeypatch.setitem(p.CONF, "lyric_auto_dl", True)
    guid = "online:kuwo:shadow-reuse"
    dest = _audio_into_library(guid)
    os.makedirs(p.CONF["cache_dir"], exist_ok=True)
    shadow = os.path.join(p.CONF["cache_dir"], f"{p.cache_safe_guid(guid)}.lrc")
    with open(shadow, "w", encoding="utf-8") as f:
        f.write("[00:00.00]影子歌词")
    original = tmp_path / "download.part"
    original.write_bytes(b"B" * 4096)
    result, reused = p._install_library_audio(
        str(original), guid, "flac", "晴天", "周杰伦", "叶惠美", {})
    assert result == dest and reused
    assert open(dest, "rb").read() == b"A" * 64
    assert not os.path.exists(shadow)
    with open(os.path.splitext(dest)[0] + ".lrc", encoding="utf-8") as f:
        assert "影子歌词" in f.read()


@pytest.mark.anyio
async def test_library_scan_config_body_and_headers(monkeypatch):
    """「路径|JSON体」配置：请求带 JSON body 与 content-type；透传会话凭证（cookie），
    但绝不透传绑定特定路径的不可重放 authx 签名。"""
    monkeypatch.setitem(p.CONF, "library_scan_path",
                        '/music/api/v1/shared-library/scan|{"guid":"64d1b8ca"}')
    # 本用例只验请求形态，不需要防抖窗口。
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    posts = []

    class ScanTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append({
                "path": request.url.path,
                "body": request.content.decode("utf-8"),
                "ctype": request.headers.get("content-type"),
                "cookie": request.headers.get("cookie"),
                "authx": request.headers.get("authx"),
            })
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=ScanTransport(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        headers = {"cookie": "music-token=tok123", "authx": "nonce=1&timestamp=2&sign=abc"}
        p._schedule_library_scan(headers)
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert len(posts) == 1
        sent = posts[0]
        assert sent["path"] == "/music/api/v1/shared-library/scan"
        assert sent["body"] == '{"guid":"64d1b8ca"}'
        assert sent["ctype"] == "application/json"
        assert sent["cookie"] == "music-token=tok123"
        # 认证安全：不能假定 authx 可跨路径重放，必须剔除
        assert sent.get("authx") is None
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_library_scan_legacy_path_without_body(monkeypatch):
    """旧格式（纯路径无竖线）：POST 无 body，不设 content-type。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/shared-library/scan")
    # 本用例只验请求体形态，不需要防抖窗口。
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    posts = []

    class ScanTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append({"body": request.content, "ctype": request.headers.get("content-type")})
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=ScanTransport(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        p._schedule_library_scan({"cookie": "sid=x"})
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert posts[0]["body"] == b""
        assert posts[0]["ctype"] is None
    finally:
        await client.aclose()


def test_scan_config_parsing():
    """配置解析：三态（空/纯路径/路径|JSON），空白容错。"""
    monkey = p.CONF
    monkey["library_scan_path"] = ""
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = "/music/api/v1/x"
    assert p._scan_config() == ("/music/api/v1/x", "")
    monkey["library_scan_path"] = ' /music/api/v1/x | {"guid":"g1"} '
    assert p._scan_config() == ("/music/api/v1/x", '{"guid":"g1"}')
    monkey["library_scan_path"] = "/p|"
    assert p._scan_config() == ("/p", "")


def test_scan_config_security_rejects_external_and_malformed():
    """安全校验：禁止外部 URL、禁止控制字符、禁止相对路径、禁止非法 JSON。"""
    monkey = p.CONF
    # 外部 URL / scheme
    monkey["library_scan_path"] = "http://evil.com/scan"
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = "https://evil.com/scan"
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = "//evil.com/scan"
    assert p._scan_config() == ("", "")
    # 相对路径 / 遍历
    monkey["library_scan_path"] = "music/api/scan"
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = "../scan"
    assert p._scan_config() == ("", "")
    # 控制字符
    monkey["library_scan_path"] = "/music/api/scan\r\nHost: evil"
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = "/music/api/scan\x00"
    assert p._scan_config() == ("", "")
    # 非法 JSON 请求体
    monkey["library_scan_path"] = '/music/api/scan|not-a-json'
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = '/music/api/scan|{"guid": unfinished'
    assert p._scan_config() == ("", "")
    monkey["library_scan_path"] = '/music/api/scan|{"guid":"ok\x00"}'
    assert p._scan_config() == ("", "")


@pytest.mark.anyio
async def test_scan_delay_zero_fires_immediately(monkeypatch):
    """延迟 0=立即发（不等合并窗口）；冷却 0=仅本请求不重复。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/x|{}")
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    monkeypatch.setitem(p.CONF, "scan_cooldown_s", 0)
    posts = []

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append(request.url.path)
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=T(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        t0 = time.monotonic()
        p._schedule_library_scan({"cookie": "sid=x"})
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        elapsed = time.monotonic() - t0
        assert posts == ["/music/api/v1/x"]
        assert elapsed < 1.0  # 立即发，未等 3 秒默认延迟
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_scan_custom_delay_and_cooldown(monkeypatch):
    """自定义延迟与冷却窗口生效（热重载后的 CONF 值直接读取）。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/x")
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0.2)
    monkeypatch.setitem(p.CONF, "scan_cooldown_s", 5.0)
    posts = []

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append(request.url.path)
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=T(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        p._schedule_library_scan({"cookie": "sid=x"})
        t0 = time.monotonic()
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert time.monotonic() - t0 >= 0.15  # 等自定义延迟
        assert posts == ["/music/api/v1/x"]
        # 冷却 5 秒内不重发
        p._schedule_library_scan({"cookie": "sid=y"})
        await asyncio.sleep(0.1)
        assert posts == ["/music/api/v1/x"]
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_scan_cooldown_zero_allows_immediate_subsequent_scan(monkeypatch):
    """重点修复：冷却为 0 时不能被默认值 90 秒吞掉。第一次完成后，第二次可立即发起。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/scan")
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    monkeypatch.setitem(p.CONF, "scan_cooldown_s", 0)
    posts = []

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append(request.url.path)
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=T(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        p._schedule_library_scan({"cookie": "sid=1"})
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert len(posts) == 1

        # 第二次请求立即触发，不会被 90 秒冷却阻拦
        p._schedule_library_scan({"cookie": "sid=2"})
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert len(posts) == 2
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_scan_pending_tasks_trigger_after_cooldown(monkeypatch):
    """重点需求：冷却期间新增文件不能丢弃，待冷却窗口结束后自动触发重扫。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/scan")
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    monkeypatch.setitem(p.CONF, "scan_cooldown_s", 0.3)
    posts = []

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            posts.append({"cookie": request.headers.get("cookie")})
            return httpx.Response(200, json={"code": 0})

    client = httpx.AsyncClient(transport=T(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        # 第一次扫描
        p._schedule_library_scan({"cookie": "file1"})
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        assert len(posts) == 1
        assert posts[0]["cookie"] == "file1"

        # 冷却期内（0.1s），第二首歌落盘
        p._schedule_library_scan({"cookie": "file2"})
        assert len(posts) == 1  # 还在冷却中，未立即发出

        # 等待冷却结束并触发待扫任务
        await asyncio.sleep(0.5)
        if p._scan_task is not None and not p._scan_task.done():
            await asyncio.wait_for(p._scan_task, timeout=5.0)

        assert len(posts) == 2
        assert posts[1]["cookie"] == "file2"
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_scan_response_business_code_and_aclose(monkeypatch):
    """业务码检查与响应关闭：HTTP 200 但业务 code != 0 判定未成功；响应对象必须关闭。"""
    monkeypatch.setitem(p.CONF, "library_scan_path", "/music/api/v1/scan")
    monkeypatch.setitem(p.CONF, "scan_delay_s", 0)
    monkeypatch.setitem(p.CONF, "scan_cooldown_s", 0)
    response_closed = False

    class TrackingResponse(httpx.Response):
        async def aclose(self):
            nonlocal response_closed
            response_closed = True
            await super().aclose()

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return TrackingResponse(200, json={"code": -1, "message": "shared library busy"})

    client = httpx.AsyncClient(transport=T(), base_url="http://unix")
    monkeypatch.setattr(p, "get_upstream_client", lambda a: client)
    try:
        p._schedule_library_scan({"cookie": "sid=x"})
        await asyncio.wait_for(p._scan_task, timeout=5.0)
        # 响应必须关闭
        assert response_closed is True
    finally:
        await client.aclose()


def test_scan_number_defaults_on_invalid():
    """非法/越界时间窗回落默认（0 允许）。"""
    assert p._safe_scan_number("abc", 3.0, 0.0, 600.0) == 3.0
    assert p._safe_scan_number("-5", 3.0, 0.0, 600.0) == 3.0
    assert p._safe_scan_number("9999", 3.0, 0.0, 600.0) == 3.0
    assert p._safe_scan_number("0", 3.0, 0.0, 600.0) == 0.0
    assert p._safe_scan_number("45.5", 3.0, 0.0, 600.0) == 45.5
    # 热重载校验器同口径：delay 上限 600，cooldown 上限 3600
    assert p._env_watch_parse("0", "scan_delay") == 0.0
    assert p._env_watch_parse("700", "scan_delay") is None
    assert p._env_watch_parse("2.5", "scan_delay") == 2.5
    assert p._env_watch_parse("0", "scan_cooldown") == 0.0
    assert p._env_watch_parse("7200", "scan_cooldown") is None
    assert p._env_watch_parse("1800.5", "scan_cooldown") == 1800.5

