"""v2.6.2 标准音质兼容专项：真转码会话、App 下载仿真、透传回归、.ref 标签自愈。

conftest 已全局禁用真 ffmpeg；需要转码路径的用例把 tc.FFMPEG_BIN 指到
tests 内置的假 ffmpeg 脚本（FAKE_FFMPEG_MODE 控制行为：ok/ok_delay/fail/hang）。
"""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy.app as appmod
from proxy import transcode as tc
from proxy.app import CONF, app

FAKE_KUWO = "online:kuwo:228908"
LOCAL_HEX = "abcdef0123456789abcdef0123456789"

# 假 ffmpeg：hls 模式按 -hls_segment_filename 产 init/分片；普通模式把
# 最后一个参数当输出文件写一段数据。行为由 FAKE_FFMPEG_MODE 控制。
FAKE_FFMPEG_SRC = '''#!/usr/bin/env python3
import os, sys, time
args = sys.argv[1:]
mode = os.environ.get("FAKE_FFMPEG_MODE", "ok")
if mode == "fail":
    sys.exit(1)
if mode == "hang":
    time.sleep(60)
    sys.exit(0)
if mode == "ok_delay":
    time.sleep(2.0)
# 解码校验调用（-f null -）：FAKE_FFMPEG_DECODE 控制成败；不落任何文件
if "-f" in args and "null" in args:
    if os.environ.get("FAKE_FFMPEG_DECODE") == "bad":
        sys.stderr.write("[flac] invalid sync code\\n")
        sys.exit(1)
    if os.environ.get("FAKE_FFMPEG_DECODE") == "warning":
        sys.stderr.write("[png @ 0x1234] chunk too big\\n")
        sys.exit(0)
    sys.exit(0)
if "-hls_segment_filename" in args:
    pattern = args[args.index("-hls_segment_filename") + 1]
    segdir = os.path.dirname(os.path.abspath(pattern))
    hls_time = float(args[args.index("-hls_time") + 1])
    os.makedirs(segdir, exist_ok=True)
    with open(os.path.join(segdir, "init.mp4"), "wb") as f:
        if mode == "init_partial_delay":
            f.write(b"ftyp")
            f.flush()
            time.sleep(1.0)
            f.write(b"init" + b"ftypinit" * 3)
        else:
            f.write(b"ftypinit" * 4)
    n = int(os.environ.get("FAKE_FFMPEG_SEGMENTS", "40"))
    for i in range(n):
        with open(os.path.join(segdir, "%05d.m4s" % i), "wb") as f:
            f.write(b"moofseg" + str(i).encode())
    with open(args[-1], "w") as f:
        f.write("#EXTM3U\\n")
        f.write("#EXT-X-VERSION:7\\n")
        f.write("#EXT-X-TARGETDURATION:%d\\n" % (int(hls_time) + 1))
        f.write("#EXT-X-PLAYLIST-TYPE:EVENT\\n")
        f.write('#EXT-X-MAP:URI="init.mp4"\\n')
        for i in range(n):
            f.write("#EXTINF:%.3f,\\n%05d.m4s\\n" % (hls_time, i))
        f.write("#EXT-X-ENDLIST\\n")
    sys.exit(0)
out = args[-1]
os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
with open(out, "wb") as f:
    f.write(b"M4ADATA" * 50)
sys.exit(0)
'''

SENTINEL = {"code": 0, "msg": "ok", "passthrough": True}


def wait_for(pred, timeout: float = 8.0):
    """轮询直到 pred() 为真；返回该真值，超时返回 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = pred()
        if result:
            return result
        time.sleep(0.05)
    return pred() or None


@pytest.fixture
def fake_ffmpeg(tmp_path, monkeypatch):
    """装一个假 ffmpeg；用 mode 参数控制脚本行为（默认 ok）。"""
    def _install(mode: str = "ok", segments: int = 40):
        if sys.platform == "win32":
            py_script = tmp_path / "fake_ffmpeg.py"
            py_script.write_text(FAKE_FFMPEG_SRC, encoding="utf-8")
            original_argv = tc._ffmpeg_argv
            real_create = asyncio.create_subprocess_exec
            real_run = subprocess.run

            def is_hls_command(argv):
                return "-hls_segment_filename" in argv

            def fake_argv(src, headers, sess, directory):
                return [sys.executable, str(py_script), *original_argv(
                    src, headers, sess, directory)[1:]]

            def fake_run(args, *pargs, **kwargs):
                argv = list(args)
                if (argv and os.path.normcase(os.path.abspath(str(argv[0])))
                        == os.path.normcase(os.path.abspath(sys.executable))
                        and not is_hls_command(argv)):
                    argv = [sys.executable, str(py_script), *argv[1:]]
                return real_run(argv, *pargs, **kwargs)

            async def fake_create(*args, **kwargs):
                argv = list(args)
                if (argv and os.path.normcase(os.path.abspath(str(argv[0])))
                        == os.path.normcase(os.path.abspath(sys.executable))
                        and not is_hls_command(argv)):
                    argv = [sys.executable, str(py_script), *argv[1:]]
                return await real_create(*argv, **kwargs)

            monkeypatch.setattr(tc, "FFMPEG_BIN", sys.executable)
            monkeypatch.setattr(tc, "_ffmpeg_argv", fake_argv)
            monkeypatch.setattr(subprocess, "run", fake_run)
            monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
            script = py_script
        else:
            script = tmp_path / "fake_ffmpeg"
            script.write_text(FAKE_FFMPEG_SRC, encoding="utf-8")
            script.chmod(0o755)
            monkeypatch.setattr(tc, "FFMPEG_BIN", str(script))
        monkeypatch.setenv("FAKE_FFMPEG_MODE", mode)
        monkeypatch.setenv("FAKE_FFMPEG_SEGMENTS", str(segments))
        return str(script)
    return _install


# 假 ffprobe：按探测目标（http 源 / 本地产出 playlist）回放环境变量时长
FAKE_FFPROBE_SRC = '''#!/usr/bin/env python3
import os, sys
target = sys.argv[-1]
if target.startswith(("http://", "https://")):
    print(os.environ.get("FAKE_FFPROBE_SRC_DUR", "0"))
else:
    print(os.environ.get("FAKE_FFPROBE_LOCAL_DUR", "0"))
'''


@pytest.fixture
def fake_ffprobe(tmp_path, monkeypatch):
    def _install(local_dur: float, src_dur: float):
        if sys.platform == "win32":
            py_script = tmp_path / "fake_ffprobe.py"
            py_script.write_text(FAKE_FFPROBE_SRC, encoding="utf-8")
            script = tmp_path / "fake_ffprobe.bat"
            script.write_text(f'@"{sys.executable}" "{py_script}" %*\n')
        else:
            script = tmp_path / "fake_ffprobe"
            script.write_text(FAKE_FFPROBE_SRC, encoding="utf-8")
            script.chmod(0o755)
        monkeypatch.setattr(tc, "FFPROBE_BIN", str(script))
        monkeypatch.setenv("FAKE_FFPROBE_LOCAL_DUR", str(local_dur))
        monkeypatch.setenv("FAKE_FFPROBE_SRC_DUR", str(src_dur))
        return str(script)
    return _install


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离目录 + 各源 mock 上游；upstream 记录往返供透传断言。"""
    appmod._SEARCH_CACHE.clear()
    appmod._full_fetch_tasks.clear()
    appmod._full_fetch_failed.clear()
    appmod._tee_active.clear()
    appmod._tee_handoff_active.clear()
    appmod._bind_pending.clear()
    appmod._bind_tasks.clear()
    appmod._bind_retry_last.clear()
    appmod._bind_retry_cursor.clear()
    appmod._bind_retry_backoff.clear()
    appmod._bind_scan_last.clear()
    appmod._FAKE_GUID_REVERSE.clear()
    appmod._DL_TASKS.clear()
    appmod._TAGS_LOOKUP_MISS.clear()

    dirs = {}
    for key in ("cache", "library", "online_favorites", "playlist_tracks", "play_history"):
        dirs[key] = str(tmp_path / key)
        os.makedirs(dirs[key], exist_ok=True)
    monkeypatch.setitem(CONF, "cache_dir", dirs["cache"])
    monkeypatch.setitem(CONF, "library_dir", dirs["library"])
    monkeypatch.setitem(CONF, "fav_dir", dirs["online_favorites"])
    monkeypatch.setitem(CONF, "plt_dir", dirs["playlist_tracks"])
    monkeypatch.setitem(CONF, "tee_save_dir", dirs["library"])
    monkeypatch.setitem(CONF, "music_db", str(tmp_path / "music.db"))
    monkeypatch.setitem(CONF, "musicdl_enabled", True)
    monkeypatch.setitem(CONF, "netease_enabled", True)
    monkeypatch.setitem(CONF, "lx_enabled", False)
    monkeypatch.setitem(CONF, "tee_save_enabled", False)
    monkeypatch.setitem(CONF, "tee_cache_max", 2)
    monkeypatch.setitem(CONF, "lyric_field", "data.lyric")
    monkeypatch.setitem(CONF, "search_list_path", "data.list")
    monkeypatch.setitem(CONF, "online_limit", 30)
    monkeypatch.setitem(CONF, "musicdl_url", "http://127.0.0.1:8768")
    monkeypatch.setitem(CONF, "transcode_enabled", True)
    monkeypatch.setitem(CONF, "transcode_bitrate", "128k")
    monkeypatch.setitem(CONF, "transcode_hls_time", 10.0)
    monkeypatch.setitem(CONF, "transcode_max_sessions", 2)
    monkeypatch.setitem(CONF, "transcode_ttl_s", 90.0)
    monkeypatch.setitem(CONF, "transcode_cache_max_mb", 512)
    monkeypatch.setitem(CONF, "transcode_dl_bitrate", "320k")
    monkeypatch.setitem(CONF, "dl_quality", "app")
    monkeypatch.setitem(CONF, "fav_auto_bind", False)
    monkeypatch.setitem(CONF, "trace_forward", False)
    monkeypatch.setenv("FNMUSIC_PLAY_HISTORY_DIR", dirs["play_history"])
    monkeypatch.setattr(appmod, "_HOME", str(tmp_path))

    upstream_calls: list[dict] = []

    def upstream_handler(request: httpx.Request) -> httpx.Response:
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except Exception:
                body = None
        upstream_calls.append({
            "method": request.method,
            "path": request.url.path,
            "query": str(request.url.query),
            "json": body,
        })
        return httpx.Response(200, json=SENTINEL)

    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(upstream_handler), base_url="http://unix")

    def musicdl_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/info":
            return httpx.Response(200, json={
                "ok": True, "id": "kuwo:228908", "source": "kuwo",
                "title": "晴天", "artist": "周杰伦", "album": "叶惠美",
                "duration_s": 269, "ext": "mp3",
            })
        return httpx.Response(404)

    app.state.musicdl_client = httpx.AsyncClient(
        transport=httpx.MockTransport(musicdl_handler), base_url="http://127.0.0.1:8768")
    app.state.musicbox_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"ok": False})),
        base_url="http://127.0.0.1:8770")
    app.state.lx_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"ok": False})),
        base_url="http://127.0.0.1:8772")

    yield {"dirs": dirs, "upstream_calls": upstream_calls, "tmp": str(tmp_path)}

    appmod._full_fetch_tasks.clear()
    appmod._full_fetch_failed.clear()
    appmod._tee_active.clear()
    appmod._tee_handoff_active.clear()
    appmod._bind_pending.clear()
    appmod._bind_tasks.clear()
    appmod._bind_retry_last.clear()
    appmod._bind_retry_cursor.clear()
    appmod._bind_retry_backoff.clear()
    appmod._bind_scan_last.clear()
    appmod._DL_TASKS.clear()
    appmod._TAGS_LOOKUP_MISS.clear()


def seed_cached_audio(guid: str, data: bytes = b"MP3DATA" * 200, ext: str = "mp3") -> str:
    """往测试曲库放一个已落库文件并记 .ref，模拟已下载完成的在线曲。"""
    path = os.path.join(CONF["library_dir"], f"周杰伦 - 晴天.{ext}")
    with open(path, "wb") as f:
        f.write(data)
    appmod.remember_media_path(guid, path)
    return path


def stub_online_download(monkeypatch, source_quality="lossless", ext="flac"):
    """提供独立在线源流，避免把本地曲库文件误当作待转码输入。"""
    class Response:
        status_code = 200
        headers = {"content-length": "2048"}

        async def aclose(self):
            return None

    async def local_none(*args, **kwargs):
        return None

    async def chunks():
        yield b"B" * 1024

    async def open_stream(*args, **kwargs):
        return Response(), None, ext, {}, chunks(), b"A" * 1024, source_quality

    monkeypatch.setattr(appmod, "resolve_local_play", local_none)
    monkeypatch.setattr(appmod, "_open_online_stream", open_stream)


# === transcode 模块：playlist 合成 ===

def test_playlist_text_ceil_count_and_tail():
    sess = tc.Session(guid="g", directory="/tmp/x", duration_s=269.9, hls_time=10.0, declared_count=27)
    text = tc.playlist_text(sess)
    assert "#EXT-X-VERSION:7" in text
    assert '#EXT-X-MAP:URI="init.mp4"' in text
    assert "#EXT-X-ENDLIST" in text
    assert text.count("#EXTINF:") == 27
    assert "00000.m4s" in text and "00025.m4s" in text
    assert "\ntail-00026.m4s\n" in text
    assert "\n00026.m4s\n" not in text
    assert "#EXTINF:9.900," in text
    assert "#EXT-X-TARGETDURATION:10" in text


def test_declared_count_edges():
    assert tc._declared_count(0, 10) == 1
    assert tc._declared_count(269.9, 10) == 27
    assert tc._declared_count(10, 10) == 1
    assert tc._declared_count(240, 10) == 24


def test_valid_segment_name():
    assert tc.valid_segment_name("init.mp4")
    assert tc.valid_segment_name("00000.m4s")
    assert tc.valid_segment_name("tail-00026.m4s")
    assert not tc.valid_segment_name("0000.m4s")
    assert not tc.valid_segment_name("00000.m4s.exe")
    assert not tc.valid_segment_name("preset.m3u8")
    assert not tc.valid_segment_name("../escape")
    assert tc.tail_start_index("tail-00026.m4s") == 26
    assert tc.tail_start_index("00026.m4s") is None


def test_read_output_playlist_validates_complete_contiguous_files(tmp_path):
    directory = str(tmp_path / "hls")
    os.makedirs(directory)
    with open(os.path.join(directory, tc.INIT_NAME), "wb") as f:
        f.write(b"init")
    for index in range(3):
        with open(os.path.join(directory, f"{index:05d}.m4s"), "wb") as f:
            f.write(f"seg{index}".encode())
    _write_complete_playlist(directory, 3)

    playlist = tc.read_output_playlist(directory)
    assert [segment.filename for segment in playlist] == [
        "00000.m4s", "00001.m4s", "00002.m4s"]
    assert [segment.duration_s for segment in playlist] == [10.0, 10.0, 10.0]

    playlist_path = os.path.join(directory, tc.PLAYLIST_NAME)
    with open(playlist_path, "w") as f:
        f.write(
            "#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n"
            "#EXTINF:10,\n00000.m4s\n#EXTINF:10,\n00002.m4s\n#EXT-X-ENDLIST\n"
        )
    assert tc.read_output_playlist(directory) is None

    _write_complete_playlist(directory, 3)
    os.unlink(os.path.join(directory, "00001.m4s"))
    assert tc.read_output_playlist(directory) is None

    with open(os.path.join(directory, "00001.m4s"), "wb"):
        pass
    assert tc.read_output_playlist(directory) is None


def test_wait_tail_segments_returns_contiguous_suffix(tmp_path):
    directory = str(tmp_path / "hls")
    os.makedirs(directory)
    with open(os.path.join(directory, tc.INIT_NAME), "wb") as f:
        f.write(b"init")
    for index in range(3):
        with open(os.path.join(directory, f"{index:05d}.m4s"), "wb") as f:
            f.write(f"seg{index}".encode())
    _write_complete_playlist(directory, 3)
    sess = tc.Session(
        guid="g", directory=directory, duration_s=30, hls_time=10,
        declared_count=3, status="done",
    )

    tail = asyncio.run(tc.wait_tail_segments(sess, 1, timeout=0.1))
    assert [segment.filename for segment in tail] == ["00001.m4s", "00002.m4s"]
    assert asyncio.run(tc.wait_tail_segments(sess, 3, timeout=0.1)) is None


def test_segment_sequence_range_spans_segment_files(tmp_path):
    first = tmp_path / "00000.m4s"
    second = tmp_path / "00001.m4s"
    first.write_bytes(b"abcde")
    second.write_bytes(b"fghij")
    response = appmod.serve_segment_sequence_with_range(
        [str(first), str(second)], "bytes=3-7", "video/iso.segment")

    async def consume():
        return b"".join([chunk async for chunk in response.body_iterator])

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 3-7/10"
    assert response.headers["content-length"] == "5"
    assert asyncio.run(consume()) == b"defgh"


# === transcode 模块：会话生命周期（假 ffmpeg） ===
# 会话 watcher/事件绑定首个事件循环，一条用例的异步步骤必须在同一个
# asyncio.run 里跑完，不能跨 run 复用 Session。

def test_ensure_session_completes_and_reuses_cache(tmp_path, fake_ffmpeg):
    fake_ffmpeg("ok")
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 269.9, root=root)
        assert sess is not None and sess.status in ("starting", "running")
        assert await _wait_event(sess)
        assert sess.status == "done"
        directory = sess.directory
        assert os.path.isfile(os.path.join(directory, "init.mp4"))
        assert json.load(open(os.path.join(directory, tc.STATE_NAME)))["status"] == "done"
        assert FAKE_KUWO not in tc._SESSIONS
        # 完整缓存复用：不再起新进程（proc 为 None 即未 spawn）
        again = await tc.ensure_session(FAKE_KUWO, src, 269.9, root=root)
        assert again is not None and again.status == "done"
        assert again.proc is None
        return directory, (await tc.ensure_session(FAKE_KUWO, src, 269.9, root=root)).directory

    first, third = asyncio.run(flow())
    assert first == third


def test_ensure_session_failure_cleans_directory(tmp_path, fake_ffmpeg):
    fake_ffmpeg("fail")
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 100.0, root=root)
        assert sess is not None
        assert await _wait_event(sess)
        assert sess.status == "failed"
        return sess.directory

    directory = asyncio.run(flow())
    assert not os.path.exists(directory)


def test_ensure_session_without_ffmpeg_returns_none(tmp_path):
    # conftest 默认 FFMPEG_BIN=None：回落单分片桩，不炸
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    assert asyncio.run(tc.ensure_session(FAKE_KUWO, src, 100.0, root=str(tmp_path))) is None


# === issue #50：源站断流时 ffmpeg rc=0 的半成品不得转正 ===

def test_truncated_stream_discards_cache(tmp_path, fake_ffmpeg, fake_ffprobe):
    """传输中途截断（音源时长≈元数据、产出不足）：半成品绝不转正，清目录。

    复现链路：源站谎报 Content-Length 半途断连 → ffmpeg "Stream ends
    prematurely" 仍 rc=0 → 产出 12/26 片。旧逻辑转正后 playlist 仍声明 26
    片，客户端播到 120s 起分片 404 跳歌、seek 到结尾必 404，且残缺缓存被
    永久复用（每次播放都在同一位置断）。
    """
    fake_ffmpeg("ok", segments=12)
    fake_ffprobe(local_dur=120.0, src_dur=269.0)   # 音源其实是全长的 → 判定传输截断
    src = "http://127.0.0.1:19999/full.mp3"
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 269.0, root=root)
        assert sess is not None
        assert await _wait_event(sess)
        return sess.status, sess.directory

    status, directory = asyncio.run(flow())
    assert status == "failed"
    assert not os.path.exists(directory)
    assert tc._usable_cache(directory) is None


def test_inflated_metadata_patches_declared_count(tmp_path, fake_ffmpeg, fake_ffprobe):
    """元数据时长虚高（音源真实≈产出）：按真实时长修正常量后转正。

    修正后重播的 playlist 只声明真实存在的分片，客户端自然播完跳下一首，
    不再吃到永不存在的尾部分片 404。
    """
    fake_ffmpeg("ok", segments=12)
    fake_ffprobe(local_dur=118.0, src_dur=119.0)   # 音源本来就只有 ~2 分钟
    src = "http://127.0.0.1:19999/short.mp3"
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 269.0, root=root)
        assert sess is not None
        assert await _wait_event(sess)
        assert sess.status == "done"
        # 磁盘 state 已按真实时长修正
        state = json.load(open(os.path.join(sess.directory, tc.STATE_NAME)))
        assert state["duration_s"] == 118.0
        assert state["declared_count"] == 12
        # 转正缓存可复用，且 playlist 声明与产出一致
        cached = tc.peek_cached(FAKE_KUWO, root)
        assert cached is not None and cached.declared_count == 12
        text = tc.playlist_text(cached)
        assert text.count("#EXTINF:") == 12
        assert "00011.m4s" in text and "00012.m4s" not in text

    asyncio.run(flow())


def test_truncated_without_ffprobe_discards(tmp_path, fake_ffmpeg):
    """ffprobe 不可用时无从仲裁：产出不足一律弃件（宁可重转不可带毒缓存）。"""
    fake_ffmpeg("ok", segments=12)
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 269.0, root=root)
        assert await _wait_event(sess)
        return sess.status, sess.directory

    status, directory = asyncio.run(flow())
    assert status == "failed"
    assert not os.path.exists(directory)


def test_usable_cache_rejects_short_segment_dir(tmp_path):
    """存量带毒缓存自愈：done 但分片不足的目录拒用，且被 reap 清扫。"""
    root = str(tmp_path / "cache")
    directory = tc.session_dir(root, FAKE_KUWO)
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, tc.INIT_NAME), "wb") as f:
        f.write(b"ftypinit")
    for i in range(3):
        with open(os.path.join(directory, f"{i:05d}.m4s"), "wb") as f:
            f.write(b"moofseg")
    # 历史毒缓存形态：断流时 ffmpeg 自然退出写出的"自洽"ENDLIST 清单
    # （编号 0..2 连续非空），但 state 的 declared_count=26 远大于实际分片。
    with open(os.path.join(directory, tc.PLAYLIST_NAME), "w") as f:
        f.write("#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:10\n"
                "#EXT-X-MAP:URI=\"init.mp4\"\n")
        for i in range(3):
            f.write(f"#EXTINF:10.0,\n{i:05d}.m4s\n")
        f.write("#EXT-X-ENDLIST\n")
    with open(os.path.join(directory, tc.STATE_NAME), "w") as f:
        json.dump({"guid": FAKE_KUWO, "status": "done", "duration_s": 269,
                   "hls_time": 10, "declared_count": 26, "bitrate": "128k",
                   "started_ts": 0, "done_ts": 0}, f)

    assert tc._usable_cache(directory) is None          # 分片 3 < 声明 26：拒用
    assert tc.peek_cached(FAKE_KUWO, root) is None
    assert tc._reap_expired(root=root, ttl_s=90) == 1   # 无主半成品被清走
    assert not os.path.exists(directory)


def test_wait_file_returns_path_and_none_on_failure(tmp_path, fake_ffmpeg):
    fake_ffmpeg("fail")
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    root = str(tmp_path / "cache")
    existing = str(tmp_path / "exists.bin")
    with open(existing, "wb") as f:
        f.write(b"1")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 100.0, root=root)
        assert await _wait_event(sess)
        missing = os.path.join(sess.directory, "00000.m4s")
        return await tc.wait_file(missing, sess, timeout=0.5), await tc.wait_file(existing, None, timeout=1)

    no, yes = asyncio.run(flow())
    assert no is None
    assert yes == existing


def test_wait_init_until_first_atomic_segment_is_ready(tmp_path):
    """ffmpeg 直接写 init.mp4，不能把文件存在当成初始化内容完整。"""
    init = tmp_path / tc.INIT_NAME
    init.write_bytes(b"ftyp")  # 模拟 init 已创建但尚未完整写入
    sess = tc.Session(guid=FAKE_KUWO, directory=str(tmp_path), duration_s=100,
                      hls_time=10, declared_count=10, status="running")

    async def flow():
        task = asyncio.create_task(tc.wait_file(str(init), sess, timeout=2))
        await asyncio.sleep(0.35)
        assert not task.done()
        init.write_bytes(b"ftypinit")
        (tmp_path / "00000.m4s").write_bytes(b"moofseg")
        assert await task == str(init)

    asyncio.run(flow())


@pytest.mark.parametrize("status", ["failed", "done"])
def test_wait_init_missing_first_segment_fails_closed(tmp_path, status):
    init = tmp_path / tc.INIT_NAME
    init.write_bytes(b"ftyp")
    sess = tc.Session(guid=FAKE_KUWO, directory=str(tmp_path), duration_s=100,
                      hls_time=10, declared_count=10, status=status)
    sess.exit_event.set()
    assert asyncio.run(tc.wait_file(str(init), sess, timeout=0.5)) is None


def test_quit_session_kills_and_removes_halfway(tmp_path, fake_ffmpeg):
    fake_ffmpeg("hang")
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 100.0, root=root)
        assert sess is not None and sess.status == "running"
        await tc.quit_session(FAKE_KUWO)
        assert await _wait_event(sess)
        assert sess.status == "aborted"
        return sess.directory

    directory = asyncio.run(flow())
    assert not os.path.exists(directory)


def test_ttl_reap_kills_expired_and_sweeps_orphans(tmp_path, fake_ffmpeg):
    fake_ffmpeg("hang")
    src = str(tmp_path / "in.mp3")
    with open(src, "wb") as f:
        f.write(b"x" * 64)
    root = str(tmp_path / "cache")

    async def flow():
        sess = await tc.ensure_session(FAKE_KUWO, src, 100.0, root=root)
        sess.last_beat = time.monotonic() - 99999
        tc._reap_expired(root=root, ttl_s=90)   # TTL 杀进程；目录由 watcher 清理
        assert await _wait_event(sess)
        assert sess.status == "aborted"
        return sess.directory

    directory = asyncio.run(flow())
    assert not os.path.exists(directory)
    # 无主半成品目录（模拟崩溃残留）也被清掉
    orphan = os.path.join(root, "hls", "online_kuwo_orphan")
    os.makedirs(orphan, exist_ok=True)
    with open(os.path.join(orphan, "00000.m4s.tmp"), "wb") as f:
        f.write(b"half")
    assert tc._reap_expired(root=root, ttl_s=90) >= 1
    assert not os.path.exists(orphan)


def _write_complete_playlist(directory: str, count: int, duration_s: float = 10.0) -> None:
    with open(os.path.join(directory, tc.PLAYLIST_NAME), "w") as f:
        f.write("#EXTM3U\n")
        f.write("#EXT-X-VERSION:7\n")
        f.write(f"#EXT-X-TARGETDURATION:{int(duration_s) + 1}\n")
        f.write("#EXT-X-PLAYLIST-TYPE:EVENT\n")
        f.write('#EXT-X-MAP:URI="init.mp4"\n')
        for index in range(count):
            f.write(f"#EXTINF:{duration_s:.3f},\n{index:05d}.m4s\n")
        f.write("#EXT-X-ENDLIST\n")


def _mk_done_cache(root: str, guid: str, size: int, age_s: float) -> str:
    directory = tc.session_dir(root, guid)
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, tc.INIT_NAME), "wb") as f:
        f.write(b"i" * min(size, 16))
    # 与 state 声明数一致：usable 校验要求分片覆盖声明清单
    for i in range(10):
        with open(os.path.join(directory, f"{i:05d}.m4s"), "wb") as f:
            f.write(b"s" * max(0, (size - 16) // 10))
    _write_complete_playlist(directory, 10)
    state = {"guid": guid, "status": "done", "duration_s": 100, "hls_time": 10,
             "declared_count": 10, "bitrate": "128k", "started_ts": 0, "done_ts": 0}
    spath = os.path.join(directory, tc.STATE_NAME)
    with open(spath, "w") as f:
        json.dump(state, f)
    old = time.time() - age_s
    os.utime(spath, (old, old))
    return directory


def test_maintain_keeps_complete_cache(tmp_path):
    root = str(tmp_path / "cache")
    old = _mk_done_cache(root, "g-old", 10000, age_s=3600)
    mid = _mk_done_cache(root, "g-mid", 10000, age_s=600)
    new = _mk_done_cache(root, "g-new", 10000, age_s=60)
    # 完整缓存只由统一回收器按容量/存活时间处理，转码维护不再独立淘汰。
    asyncio.run(tc.maintain(root=root, ttl_s=1))
    assert os.path.exists(old)
    assert os.path.exists(mid) and os.path.exists(new)


async def _wait_event(sess: tc.Session, timeout: float = 8.0) -> bool:
    try:
        await asyncio.wait_for(sess.exit_event.wait(), timeout)
        return True
    except asyncio.TimeoutError:
        return False


# === App 播放侧：真转码 HLS ===

def test_hls_transcode_full_flow(env, fake_ffmpeg):
    fake_ffmpeg("ok_delay", segments=27)
    with TestClient(app) as client:
        resp = client.post("/music/api/v1/track/transcode", json={"guid": FAKE_KUWO})
        assert resp.status_code == 200
        assert resp.json()["status"] == "success"

        body = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/preset.m3u8").text
        assert "#EXT-X-VERSION:7" in body
        import re
        token = re.search(r'URI="([a-f0-9]{32})__init.mp4"', body)[1]
        assert "00000.m4s" in body and "#EXT-X-ENDLIST" in body
        assert "00025.m4s" in body
        assert f"{token}__tail-00026.m4s" in body
        assert "\n" + token + "__00026.m4s\n" not in body

        init = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/{token}__init.mp4")
        assert init.status_code == 200
        assert init.content.startswith(b"ftypinit")
        assert init.headers["content-type"].startswith("audio/mp4")
        assert init.headers["x-accel-buffering"] == "no"

        seg = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/{token}__00000.m4s")
        assert seg.status_code == 200
        assert seg.headers["content-type"].startswith("video/iso.segment")
        assert seg.headers["x-accel-buffering"] == "no"

        tail_url = f"/music/api/v1/track/hls/{FAKE_KUWO}/{token}__tail-00026.m4s"
        tail = client.get(tail_url)
        assert tail.status_code == 200
        assert tail.content == b"moofseg26"
        head = client.head(tail_url)
        assert head.status_code == 200
        assert head.headers["content-length"] == str(len(b"moofseg26"))
        rng = client.get(tail_url, headers={"Range": "bytes=2-5"})
        assert rng.status_code == 206
        assert rng.content == b"ofse"

        assert client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/evil.mp4").status_code == 404

        hb = client.post("/music/api/v1/track/transcode/heartbeat", json={"guid": FAKE_KUWO})
        assert hb.status_code == 200 and hb.json()["code"] == 0
        assert wait_for(lambda: FAKE_KUWO not in tc._SESSIONS)  # 假 ffmpeg 退出转正
        complete = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/preset.m3u8").text
        assert complete.count("#EXTINF:") == 27
        assert f"{token}__00026.m4s" in complete
        assert "tail-" not in complete
        quit_resp = client.post("/music/api/v1/track/transcode/quit", json={"guid": FAKE_KUWO})
        assert quit_resp.status_code == 200


def test_hls_init_waits_for_complete_header(env, fake_ffmpeg):
    fake_ffmpeg("init_partial_delay", segments=27)
    with TestClient(app) as client:
        resp = client.post("/music/api/v1/track/transcode", json={"guid": FAKE_KUWO})
        assert resp.status_code == 200
        body = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/preset.m3u8").text
        import re
        token = re.search(r'URI="([a-f0-9]{32})__init.mp4"', body)[1]
        init = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/{token}__init.mp4")
        assert init.status_code == 200
        assert init.content == b"ftypinit" * 4


def test_hls_stub_fallback_without_ffmpeg(env):
    with TestClient(app) as client:
        playlist = client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/preset.m3u8")
        body = playlist.text
        assert "track/stream" in body and "#EXT-X-ENDLIST" in body
        assert playlist.headers["x-accel-buffering"] == "no"
        assert client.get(f"/music/api/v1/track/hls/{FAKE_KUWO}/00000.m4s").status_code == 404
        resp = client.post("/music/api/v1/track/transcode", json={"guid": FAKE_KUWO})
        assert resp.json()["status"] == "success"


# === App 下载侧：prepare → status → file → delete（协议形状对齐官方实测） ===

def test_download_standard_transcode_flow(monkeypatch, env, fake_ffmpeg):
    fake_ffmpeg("ok")
    stub_online_download(monkeypatch)
    with TestClient(app) as client:
        prep = client.post("/music/api/v1/download/track/transcode/prepare",
                           json={"trackGUID": FAKE_KUWO, "quality": "standard"})
        assert prep.status_code == 200
        data = prep.json()["data"]
        assert data["status"] == "success" and data["downloadId"]  # 官方形状：downloadId

        did = data["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        st = wait_for(_ready)
        assert st is not None
        assert st["percent"] == 100 and st["downloadId"] == did

        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.status_code == 200
        assert file_resp.content.startswith(b"M4ADATA")          # 假 ffmpeg 的产物
        assert file_resp.headers["content-type"].startswith("audio/mpeg")

        head = client.head("/music/api/v1/download/track/transcode/file",
                           params={"downloadId": did})
        assert head.status_code == 200

        rng = client.get("/music/api/v1/download/track/transcode/file",
                         params={"downloadId": did}, headers={"Range": "bytes=0-6"})
        assert rng.status_code == 206
        assert len(rng.content) == 7

        dele = client.post("/music/api/v1/download/track/transcode/delete",
                           json={"downloadId": did})
        assert dele.json()["data"] == {"downloadId": did, "deleted": True}
        # 任务已删：同 downloadId 再问 → 透传官方（sentinel）
        st2 = client.get("/music/api/v1/download/track/transcode/status",
                         params={"downloadId": did})
        assert st2.json() == SENTINEL


def test_download_standard_mp3_source_served_as_is(env, fake_ffmpeg):
    """源已是 mp3：标准档不做无意义重编码，直接供原文件（内容零损失）。"""
    fake_ffmpeg("fail")   # 假 ffmpeg fail——一旦被调用测试即失败
    payload = b"ID3MP3SRC" * 200
    seed_cached_audio(FAKE_KUWO, payload, ext="mp3")
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO, "quality": "standard"}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        assert wait_for(_ready)
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.content == payload
        assert file_resp.headers["content-type"].startswith("audio/mpeg")


def test_download_original_serves_cached_file(env, fake_ffmpeg):
    fake_ffmpeg("ok")
    payload = b"ORIGINALBYTES" * 100
    seed_cached_audio(FAKE_KUWO, payload, ext="flac")
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO, "quality": "original"}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        assert wait_for(_ready)
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.content == payload      # 原始档：不转码，直接供原文件


def test_download_missing_quality_serves_original(env):
    """缺省 quality 一律交付原文件：有损转码必须 App 显式请求"标准"档（2.8.0 修复）。

    2.6.3-2.7.0 缺省=standard，App 无损偏好下发的值落到缺省被转成 MP3；
    现在缺省走 original，无 ffmpeg 也能直接交付已落库文件。
    """
    payload = b"FLACDATA" * 500
    seed_cached_audio(FAKE_KUWO, payload, ext="flac")
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        st = wait_for(_ready)
        assert st is not None and st["percent"] == 100
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.content == payload
        # 原始档按真实扩展名交付：flac 不再错标 audio/mp4
        assert file_resp.headers["content-type"].startswith("audio/flac")


def test_download_unknown_quality_word_serves_original(env, fake_ffmpeg):
    """App 无损偏好下发的未知档位词（lossless 等）不再落缺省转码：交付原文件。"""
    fake_ffmpeg("fail")   # 一旦走到转码即失败——原文件路径不应碰 ffmpeg
    payload = b"FLACDATA" * 300
    seed_cached_audio(FAKE_KUWO, payload, ext="flac")
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO, "quality": "lossless"}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        st = wait_for(_ready)
        assert st is not None
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.content == payload


def test_download_is_original_truthy_string(env):
    """isOriginal 兼容字符串 "true"/"1"（官方请求体可能不传布尔）。"""
    payload = b"ORIGINALBYTES" * 100
    seed_cached_audio(FAKE_KUWO, payload, ext="flac")
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO, "quality": "standard",
                                "isOriginal": "true"}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        assert wait_for(_ready)
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.content == payload


def test_download_dl_quality_force_original_overrides_standard(monkeypatch, env):
    """dl_quality=original：App 显式要"标准"档也交付原文件（整体强制覆盖）。"""
    monkeypatch.setitem(CONF, "download_quality", None)
    monkeypatch.setitem(CONF, "dl_quality", "original")
    payload = b"FLACDATA" * 200
    seed_cached_audio(FAKE_KUWO, payload, ext="flac")
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO, "quality": "standard"}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        assert wait_for(_ready)
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.content == payload
        assert file_resp.headers["content-type"].startswith("audio/flac")


def test_download_dl_quality_standard_missing_quality_transcodes(monkeypatch, env, fake_ffmpeg):
    """dl_quality=standard：缺省 quality 也按官方"标准"档转码 MP3 320k（回归 2.6.3 行为）。"""
    monkeypatch.setitem(CONF, "download_quality", None)
    monkeypatch.setitem(CONF, "dl_quality", "standard")
    fake_ffmpeg("ok")
    stub_online_download(monkeypatch)
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": FAKE_KUWO}).json()["data"]["downloadId"]

        def _ready():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "ready" else None
        st = wait_for(_ready)
        assert st is not None
        file_resp = client.get("/music/api/v1/download/track/transcode/file",
                               params={"downloadId": did})
        assert file_resp.headers["content-type"].startswith("audio/mpeg")


def test_download_fails_when_source_dead_and_no_cache(env, fake_ffmpeg):
    fake_ffmpeg("ok")
    guid = "online:migu:600902000006889366"   # musicdl mock 只答 /info，流 404
    with TestClient(app) as client:
        did = client.post("/music/api/v1/download/track/transcode/prepare",
                          json={"guid": guid}).json()["data"]["downloadId"]

        def _failed():
            st = client.get("/music/api/v1/download/track/transcode/status",
                            params={"downloadId": did}).json()["data"]
            return st if st["status"] == "failed" else None
        assert wait_for(_failed, timeout=15)


# === 透传回归：本地/未知 guid 一律原样转发官方 ===

def test_local_and_unknown_guid_passthrough(env):
    calls = env["upstream_calls"]
    with TestClient(app) as client:
        # 本地 guid（32-hex，官方曲目）
        assert client.get(f"/music/api/v1/track/hls/{LOCAL_HEX}/preset.m3u8").json() == SENTINEL
        assert client.get(f"/music/api/v1/track/hls/{LOCAL_HEX}/00000.m4s").json() == SENTINEL
        assert client.post("/music/api/v1/track/transcode", json={"guid": LOCAL_HEX}).json() == SENTINEL
        assert client.post("/music/api/v1/track/transcode/heartbeat",
                           json={"guid": LOCAL_HEX}).json() == SENTINEL
        # 下载端点：本地 guid prepare / 未知 taskGuid 全部透传
        assert client.get("/music/api/v1/download/track/transcode/prepare",
                          params={"guid": LOCAL_HEX}).json() == SENTINEL
        assert client.post("/music/api/v1/download/track/transcode/status",
                           json={"taskGuid": "unknown-task"}).json() == SENTINEL
        assert client.get("/music/api/v1/download/track/transcode/file",
                          params={"taskGuid": "unknown-task"}).json() == SENTINEL
        assert client.post("/music/api/v1/download/track/transcode/delete",
                           json={"taskGuid": "unknown-task"}).json() == SENTINEL

    seen = {(c["method"], c["path"]) for c in calls}
    assert ("GET", "/music/api/v1/track/hls/" + LOCAL_HEX + "/preset.m3u8") in seen
    assert ("GET", "/music/api/v1/track/hls/" + LOCAL_HEX + "/00000.m4s") in seen
    assert ("POST", "/music/api/v1/track/transcode") in seen
    assert ("POST", "/music/api/v1/track/transcode/heartbeat") in seen
    assert ("GET", "/music/api/v1/download/track/transcode/prepare") in seen
    assert ("POST", "/music/api/v1/download/track/transcode/status") in seen
    assert ("GET", "/music/api/v1/download/track/transcode/file") in seen
    assert ("POST", "/music/api/v1/download/track/transcode/delete") in seen
    # query 原样保留
    prep_call = next(c for c in calls if c["path"].endswith("/download/track/transcode/prepare"))
    assert "guid=" + LOCAL_HEX in prep_call["query"]


def test_forward_get_retries_on_connection_error(env, monkeypatch):
    attempts = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("stale uds connection")
        return httpx.Response(200, json=SENTINEL)

    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(flaky), base_url="http://unix")
    with TestClient(app) as client:
        resp = client.get(f"/music/api/v1/track/hls/{LOCAL_HEX}/preset.m3u8")
        assert resp.status_code == 200
        assert resp.json() == SENTINEL
    assert attempts["n"] == 2      # 连接级失败重试一次后成功


def test_forward_post_does_not_retry(env):
    attempts = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        raise httpx.ConnectError("boom")

    app.state.upstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(flaky), base_url="http://unix")
    with TestClient(app) as client:
        with pytest.raises(httpx.ConnectError):
            client.post("/music/api/v1/track/transcode", json={"guid": LOCAL_HEX})
    assert attempts["n"] == 1      # 非幂等方法不重试


# === .ref 自愈：已落库优先（标签查 music.db） ===

def make_library_db(db_path: str, tracks: list[dict]) -> None:
    con = sqlite3.connect(db_path)
    con.executescript("""
        DROP TABLE IF EXISTS track; DROP TABLE IF EXISTS artist;
        DROP TABLE IF EXISTS track_artist; DROP TABLE IF EXISTS album;
        DROP TABLE IF EXISTS audio_file;
        CREATE TABLE track (id INTEGER PRIMARY KEY, guid TEXT, title TEXT,
                            year INTEGER, album_id INTEGER, audio_file_id INTEGER,
                            is_audio_file_deleted INTEGER DEFAULT 0,
                            is_admin_deleted INTEGER DEFAULT 0);
        CREATE TABLE artist (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER);
        CREATE TABLE album (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE audio_file (id INTEGER PRIMARY KEY, path TEXT,
                                 is_physical_file_deleted INTEGER DEFAULT 0);
    """)
    for t in tracks:
        con.execute("INSERT OR IGNORE INTO artist (id, name) VALUES (?, ?)", (t["artist_id"], t["artist"]))
        con.execute("INSERT OR IGNORE INTO album (id, name) VALUES (?, ?)", (t["album_id"], t["album"]))
        con.execute("INSERT INTO audio_file (id, path) VALUES (?, ?)", (t["file_id"], t["path"]))
        con.execute(
            "INSERT INTO track (id, guid, title, year, album_id, audio_file_id)"
            " VALUES (?, ?, ?, 2020, ?, ?)",
            (t["id"], t["guid"], t["title"], t["album_id"], t["file_id"]))
        con.execute("INSERT INTO track_artist (track_id, artist_id) VALUES (?, ?)",
                    (t["id"], t["artist_id"]))
    con.commit()
    con.close()


def write_play_snapshot(guid: str, title: str, artist: str, album: str = "") -> None:
    path = os.path.join(os.environ["FNMUSIC_PLAY_HISTORY_DIR"], "user-a.json")
    snap = {"guid": guid, "title": title, "artist": artist}
    if album:
        snap["album"] = {"name": album}
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"items": [{"guid": guid, "track": snap}]}, f, ensure_ascii=False)


def test_find_cache_file_self_heals_ref_via_tags(env):
    audio = os.path.join(env["dirs"]["library"], "周杰伦 - 晴天.mp3")
    with open(audio, "wb") as f:
        f.write(b"MP3DATA" * 100)
    make_library_db(str(env["tmp"]) + "/music.db", [{
        "id": 10, "guid": "official-1", "title": "晴天", "artist": "周杰伦",
        "artist_id": 1, "album": "叶惠美", "album_id": 1, "file_id": 7, "path": audio,
    }])
    write_play_snapshot(FAKE_KUWO, "晴天", "周杰伦", "叶惠美")

    # .ref 缺失（根因场景）：标签兜底找回并自愈 .ref
    assert appmod.find_cache_file(FAKE_KUWO) == audio
    assert os.path.exists(appmod.media_ref_path(FAKE_KUWO))
    # 自愈后走 recall，路径不变
    assert appmod.find_cache_file(FAKE_KUWO) == audio


def test_find_cache_file_ignores_guid_without_snapshot(env):
    audio = os.path.join(env["dirs"]["library"], "路人甲 - 无关歌曲.flac")
    with open(audio, "wb") as f:
        f.write(b"F" * 64)
    make_library_db(str(env["tmp"]) + "/music.db", [{
        "id": 11, "guid": "official-2", "title": "无关歌曲", "artist": "路人甲",
        "artist_id": 2, "album": "", "album_id": 2, "file_id": 8, "path": audio,
    }])
    # 库里有歌但没有该 guid 的播放快照 → 不误配
    assert appmod.find_cache_file(FAKE_KUWO) is None
    assert appmod.find_cache_file(FAKE_KUWO) is None   # 阴性缓存下重复调用稳定


def test_library_file_by_tags_matching_rules(env):
    a = os.path.join(env["dirs"]["library"], "a.mp3")
    b = os.path.join(env["dirs"]["library"], "b.mp3")
    for p in (a, b):
        with open(p, "wb") as f:
            f.write(b"X" * 64)
    make_library_db(str(env["tmp"]) + "/music.db", [
        {"id": 20, "guid": "o-a", "title": "Sunny Day", "artist": "Artist A",
         "artist_id": 10, "album": "AlbumA", "album_id": 10, "file_id": 20, "path": a},
        {"id": 21, "guid": "o-b", "title": "sunny day", "artist": "artist a",
         "artist_id": 10, "album": "AlbumB", "album_id": 11, "file_id": 21, "path": b},
    ])
    # 精确未命中 → NOCASE 兜底命中；album 参与收紧
    assert appmod.library_file_by_tags("Sunny Day", "Artist A", "AlbumB") == b
    assert appmod.library_file_by_tags("sunny day", "artist a") == b      # 最新一条优先
    assert appmod.library_file_by_tags("Sunny Day", "别的歌手") is None
    assert appmod.library_file_by_tags("", "Artist A") is None            # 缺 title 不查

    # 磁盘文件不存在的悬空记录不算命中
    make_library_db(str(env["tmp"]) + "/music.db", [
        {"id": 22, "guid": "o-c", "title": "Gone", "artist": "Artist A",
         "artist_id": 10, "album": "", "album_id": 10, "file_id": 22, "path": "/nonexistent/x.mp3"},
    ])
    assert appmod.library_file_by_tags("Gone", "Artist A") is None


def test_remember_media_path_roundtrip(env):
    audio = os.path.join(env["dirs"]["library"], "歌 - 曲.flac")
    with open(audio, "wb") as f:
        f.write(b"F" * 32)
    appmod.remember_media_path(FAKE_KUWO, audio)
    stem = appmod.recalled_media_stem(FAKE_KUWO)
    assert stem == audio[:-len(".flac")]       # 记词干不记扩展名


# === 损坏流防护：无损入库前解码校验 + mp3 档自动降级（2026-09-29 kuwo 实测） ===

class _Whole(httpx.AsyncByteStream):
    def __init__(self, payload):
        self.payload = payload

    async def __aiter__(self):
        yield self.payload

    async def aclose(self):
        pass


class _Done(httpx.AsyncByteStream):
    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self):
        pass


def _mk_part(path, size):
    with open(path, "wb") as f:
        f.write(b"fLaC" + b"X" * (size - 4))
    return str(path)


@pytest.mark.anyio
async def test_full_fetch_corrupt_lossless_retries_mp3(env, fake_ffmpeg, monkeypatch):
    """无损流解码不过：拒入曲库、拉黑 guid、自动改要 mp3 档重试成功。"""
    fake_ffmpeg("ok")
    monkeypatch.setenv("FAKE_FFMPEG_DECODE", "bad")
    monkeypatch.setitem(CONF, "tee_save_enabled", True)
    guid = "online:kuwo:99001"
    flac, mp3 = b"fLaC" + b"F" * 9000, b"ID3" + b"M" * 8000
    opens = []

    async def fake_open(request, g, range_header, force_mp3=False, fresh_url=False):
        opens.append((force_mp3, fresh_url))
        data = mp3 if force_mp3 else flac
        info = {"title": "测试曲", "artist": "测试人",
                "ext": "mp3" if force_mp3 else "flac"}
        resp = httpx.Response(200, stream=_Whole(data),
                              headers={"content-length": str(len(data))})
        return (resp, None, info["ext"], info, _Done(), data)

    monkeypatch.setattr(appmod, "_open_online_stream", fake_open)
    appmod._LOSSLESS_BAD.clear()
    await appmod._full_fetch_download(guid, {"cookie": "sid=t"})
    assert opens == [(False, False), (True, True)]      # 先无损后 mp3；坏流重试旁路 lx 直链缓存
    assert appmod._lossless_is_blacklisted(guid)        # 无损档已拉黑
    dest = os.path.join(env["dirs"]["library"], "测试人 - 测试曲.mp3")
    assert os.path.isfile(dest)                         # mp3 档入库
    assert not any(n.endswith(".flac") for n in os.listdir(env["dirs"]["library"]))
    assert guid not in appmod._full_fetch_failed


@pytest.mark.anyio
async def test_full_fetch_corrupt_even_at_mp3_fails_clean(env, fake_ffmpeg, monkeypatch):
    """mp3 档同样声称无损且解码不过：两次失败后放弃，曲库零写入。"""
    fake_ffmpeg("ok")
    monkeypatch.setenv("FAKE_FFMPEG_DECODE", "bad")
    monkeypatch.setitem(CONF, "tee_save_enabled", True)
    guid = "online:kuwo:99002"
    opens = []

    async def fake_open(request, g, range_header, force_mp3=False, fresh_url=False):
        opens.append((force_mp3, fresh_url))
        data = b"fLaC" + b"F" * 9000
        resp = httpx.Response(200, stream=_Whole(data),
                              headers={"content-length": str(len(data))})
        return (resp, None, "flac", {"title": "测试曲2", "artist": "测试人"}, _Done(), data)

    monkeypatch.setattr(appmod, "_open_online_stream", fake_open)
    appmod._LOSSLESS_BAD.clear()
    await appmod._full_fetch_download(guid, {"cookie": "sid=t"})
    assert opens == [(False, False), (True, True)]      # 两次尝试均记录；重试旁路 lx 直链缓存
    assert guid in appmod._full_fetch_failed             # 明确失败
    assert os.listdir(env["dirs"]["library"]) == []      # 曲库零写入


def test_tee_finalize_rejects_corrupt_lossless(env, fake_ffmpeg, monkeypatch, tmp_path):
    fake_ffmpeg("ok")
    monkeypatch.setenv("FAKE_FFMPEG_DECODE", "bad")
    guid = "online:kuwo:99003"
    appmod._LOSSLESS_BAD.clear()
    part = _mk_part(tmp_path / "a.part", 2048)
    meta = appmod._tee_finalize(part, guid, "flac", {"title": "t", "artist": "a"}, True)
    assert meta is None                                  # 拒绝转正
    assert not os.path.exists(part)                      # 临时件已清
    assert appmod._lossless_is_blacklisted(guid)


def test_tee_finalize_accepts_lossless_when_decode_ok(env, fake_ffmpeg, monkeypatch, tmp_path):
    fake_ffmpeg("ok")                                    # FAKE_FFMPEG_DECODE 未设 → 解码通过
    appmod._LOSSLESS_BAD.clear()
    part = _mk_part(tmp_path / "b.part", 2048)
    meta = appmod._tee_finalize(part, "online:kuwo:99004", "flac",
                                {"title": "好曲", "artist": "好人"}, True)
    assert meta is not None and os.path.isfile(meta["dest"])


def test_open_stream_blacklisted_guid_requests_mp3(env):
    """拉黑曲目的取流请求带 quality=mp3（且续传请求不切档）。"""
    appmod._LOSSLESS_BAD.clear()
    captured = {}

    class _FakeClient:
        def build_request(self, method, url, params=None, headers=None):
            captured["params"] = params
            resp = httpx.Response(200, stream=_Whole(b"ID3xyz"),
                                  headers={"content-length": "6",
                                           "content-type": "audio/mpeg"})
            return resp

        async def send(self, req, stream=False):
            import io
            return httpx.Response(200, stream=_Whole(b"ID3xyz"),
                                  headers={"content-length": "6",
                                           "content-type": "audio/mpeg"})

    class _FakeApp:
        state = type("S", (), {"musicdl_client": _FakeClient()})()

    def _fake_get(app):
        return _FakeClient()

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(appmod, "get_musicdl_client", _fake_get)
    appmod._lossless_blacklist("online:kuwo:99005")

    async def _run():
        req = appmod.Request({"type": "http", "headers": [], "app": _FakeApp()})
        return await appmod._open_online_stream(req, "online:kuwo:99005", None)

    opened = asyncio.run(_run())
    assert captured["params"].get("quality") == "mp3"
    assert opened is not None and opened[2] == "mp3"     # content-type 修正扩展名
    monkeypatch.undo()


def test_open_stream_blacklisted_guid_lx_requests_320k_mp3(env, monkeypatch):
    """拉黑曲目的 LX 取流请求按共享映射使用 320k 首档，扩展名修正为 mp3。"""
    guid = "online:lx:kw:99006"
    appmod._LOSSLESS_BAD.clear()
    appmod._lossless_blacklist(guid)
    recorded_requests = []

    def lx_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/track/url":
            recorded_requests.append(dict(request.url.params))
            return httpx.Response(200, json={
                "ok": True,
                "data": {
                    "id": "lx:kw:99006",
                    "url": "http://audio.test/99006.mp3",
                    "ext": "mp3",
                    "actual_tier": "high",
                }
            })
        return httpx.Response(200, json={"ok": True, "data": {"id": "lx:kw:99006", "title": "曲", "artist": "人"}})

    app.state.lx_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lx_handler), base_url="http://127.0.0.1:8772")

    orig_client = httpx.AsyncClient

    def mock_client_factory(**kwargs):
        def media_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"ID3" + b"M" * 1000,
                                  headers={"content-type": "audio/mpeg", "content-length": "1003"})
        return orig_client(transport=httpx.MockTransport(media_handler), **kwargs)

    monkeypatch.setattr(appmod.httpx, "AsyncClient", mock_client_factory)

    async def _run():
        req = appmod.Request({"type": "http", "headers": [], "app": app})
        return await appmod._open_online_stream(req, guid, None)

    opened = asyncio.run(_run())
    assert opened is not None
    assert opened[2] == "mp3"
    assert len(recorded_requests) == 1
    assert recorded_requests[0].get("quality") == "320k"


@pytest.mark.asyncio
async def test_corrupt_stream_tee_retries_only_after_writer_released(env, monkeypatch, asgi_audio):
    guid = "online:kuwo:99009"
    monkeypatch.setitem(CONF, "tee_save_enabled", True)
    monkeypatch.setattr(appmod, "_check_audio_file", lambda path: (False, "decode_error"))
    appmod._LOSSLESS_BAD.clear()
    registrations = []
    def register(request, track_guid, reason):
        registrations.append((track_guid, track_guid in appmod._tee_active, reason))
        return True
    monkeypatch.setattr(appmod, "_register_background_fetch", register)
    data = b"fLaC" + b"bad" * 1000
    response = httpx.Response(200, stream=_Whole(data), headers={
        "content-type": "audio/flac", "content-length": str(len(data))})
    streamed = appmod.stream_tee_response(response, guid, None, resolved_ext="flac",
                                          pre_info={"title": "t", "artist": "a"})
    body = await asgi_audio(streamed)
    assert body == data
    assert appmod._lossless_is_blacklisted(guid)
    assert registrations == [(guid, False, "tee_save_enabled")]


@pytest.mark.asyncio
async def test_netease_downgrade_octet_stream_does_not_read_lx_resolution(env, monkeypatch):
    guid = "online:netease:99010"
    monkeypatch.setattr(appmod, "_retained_track", lambda *a: ({"ext": "flac"}, None))
    async def resolve(*args, **kwargs):
        assert kwargs["max_quality"] == "exhigh"
        return "http://audio.test/99010"
    monkeypatch.setattr(appmod, "resolve_netease_url", resolve)
    original = httpx.AsyncClient
    def factory(**kwargs):
        return original(transport=httpx.MockTransport(lambda r: httpx.Response(
            200, content=b"ID3mp3data", headers={"content-type": "application/octet-stream"})), **kwargs)
    monkeypatch.setattr(appmod.httpx, "AsyncClient", factory)
    request = appmod.Request({"type": "http", "headers": [], "app": app})
    opened = await appmod._open_online_stream(request, guid, None, force_mp3=True)
    assert opened and opened[2] == "mp3"
    await opened[0].aclose()
    await opened[1].aclose()


def test_check_audio_file_accepts_trailing_sync_error_after_full_decode(env, monkeypatch, tmp_path):
    """尾部多余字节让 -xerror 返回 183，但音轨已解完时必须保留文件。"""
    import subprocess

    def fake_run(*args, **kwargs):
        completed = subprocess.CompletedProcess(args[0], 183, "", """
Input #0, flac, from 'track.flac':
  Duration: 00:03:41.20, start: 0.000000, bitrate: 980 kb/s
[flac @ 0x1] invalid sync code
[flac @ 0x1] invalid frame header
[flac @ 0x1] decode_frame() failed
out_time=00:03:41.200000
progress=end
""")
        return completed

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tc, "FFMPEG_BIN", "/bin/ffmpeg")
    part = _mk_part(tmp_path / "tail.part", 2048)
    ok, reason = appmod._check_audio_file(part)
    assert ok is True
    assert reason == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("decoded_time, keep_flac", [
    ("00:03:41.200000", True),
    ("00:00:12.000000", False),
], ids=["trailing-error", "midstream-error"])
async def test_lx_stream_tee_decode_error_preserves_only_complete_audio(
    env, monkeypatch, tmp_path, decoded_time, keep_flac, asgi_audio,
):
    import subprocess

    guid = "online:lx:kw:38526274"
    data = b"fLaC" + b"F" * 4096 + b"ID3TRAIL"
    first_chunk = data[:1024]
    checked_parts = []
    registrations = []
    finalized = []
    monkeypatch.setitem(CONF, "tee_save_enabled", True)
    monkeypatch.setattr(appmod, "_LOSSLESS_BAD", {})
    monkeypatch.setattr(tc, "FFMPEG_BIN", "/bin/ffmpeg")
    monkeypatch.setattr(appmod, "write_audio_tags", lambda *args: None)
    monkeypatch.setattr(appmod, "_dispatch_official_binding", lambda *args: None)

    def fake_run(args, **kwargs):
        part = args[args.index("-i") + 1]
        with open(part, "rb") as f:
            assert f.read() == data
        checked_parts.append(part)
        return subprocess.CompletedProcess(args, 183, "", f"""
  Duration: 00:03:41.20, start: 0.000000, bitrate: 980 kb/s
[flac @ 0x1] invalid sync code
[flac @ 0x1] invalid frame header
[flac @ 0x1] decode_frame() failed
out_time={decoded_time}
progress=end
""")

    def register(request, track_guid, reason):
        registrations.append((track_guid, track_guid in appmod._tee_active, reason))
        assert checked_parts and not os.path.exists(checked_parts[0])
        return True

    async def post_finalize(meta):
        finalized.append(meta)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(appmod, "_register_background_fetch", register)
    response = httpx.Response(200, stream=_Whole(data[len(first_chunk):]), headers={
        "content-type": "audio/flac", "content-length": str(len(data))})
    streamed = appmod.stream_tee_response(
        response, guid, None, resolved_ext="flac",
        pre_info={"title": "t", "artist": "a"},
        first_chunk=first_chunk, chunks=response.aiter_bytes(chunk_size=1024),
        post_finalize=post_finalize,
    )
    body = await asgi_audio(streamed)

    assert body == data
    assert response.is_closed
    assert len(checked_parts) == 1
    assert not os.path.exists(checked_parts[0])
    assert guid not in appmod._tee_active
    assert not list(tmp_path.rglob("*.part"))
    assert appmod._lossless_is_blacklisted(guid) is not keep_flac
    library = tmp_path / "library"
    if keep_flac:
        dest = library / "a - t.flac"
        assert dest.read_bytes() == data
        assert list(library.iterdir()) == [dest]
        assert len(finalized) == 1 and finalized[0]["dest"] == str(dest)
        assert registrations == []
    else:
        assert list(library.iterdir()) == []
        assert finalized == []
        assert registrations == [(guid, False, "tee_save_enabled")]


def test_check_audio_file_rejects_midstream_decode_error(env, monkeypatch, tmp_path):
    """坏帧出现在中途、解出时长远短于容器时长时仍然拒绝。"""
    import subprocess

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 183, "", """
  Duration: 00:03:41.20, start: 0.000000, bitrate: 980 kb/s
[flac @ 0x1] invalid sync code
out_time=00:00:12.000000
progress=end
""")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tc, "FFMPEG_BIN", "/bin/ffmpeg")
    part = _mk_part(tmp_path / "mid.part", 2048)
    ok, reason = appmod._check_audio_file(part)
    assert ok is False
    assert reason == "decode_error"


def _ffmpeg_decode_exit(ffmpeg_path: str, path: str) -> int:
    import subprocess
    completed = subprocess.run(
        [ffmpeg_path, "-hide_banner", "-v", "info", "-nostdin", "-xerror", "-progress", "pipe:2",
         "-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn", "-f", "null", "-"],
        capture_output=True, text=True, timeout=60,
    )
    return completed.returncode


def test_real_ffmpeg_keeps_flac_with_trailing_bytes(env, monkeypatch, tmp_path):
    """尾部填充必须保留。中途损坏只在当前 ffmpeg 自己也失败时拒绝。

    Ubuntu 6 与飞牛自带的 ffmpeg 8 对同一段坏字节的退出码不同，
    不能把某一种退出码写死成唯一期望。
    """
    import shutil
    import subprocess

    ffmpeg_path = shutil.which("ffmpeg")
    if not ffmpeg_path:
        pytest.skip("宿主机无 ffmpeg")
    monkeypatch.setattr(tc, "FFMPEG_BIN", ffmpeg_path)
    good = tmp_path / "good.flac"
    subprocess.run(
        [ffmpeg_path, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:a", "flac", str(good)],
        check=True, timeout=60,
    )
    trailed = tmp_path / "trail.flac"
    trailed.write_bytes(good.read_bytes() + b"ID3TRAIL")
    ok, reason = appmod._check_audio_file(str(trailed))
    assert ok is True and reason == "ok"
    raw = good.read_bytes()
    broken = tmp_path / "mid.flac"
    broken.write_bytes(raw[: len(raw) // 2] + b"\x00" * 4000 + raw[len(raw) // 2 + 4000:])
    bad, bad_reason = appmod._check_audio_file(str(broken))
    if _ffmpeg_decode_exit(ffmpeg_path, str(broken)) == 0:
        assert bad is True and bad_reason == "ok"
    else:
        assert bad is False and bad_reason == "decode_error"


def test_check_audio_file_passes_when_stderr_has_warnings(env, fake_ffmpeg, monkeypatch, tmp_path):
    """解码校验音轨正常、stderr 存在警告（如封面损坏）时视为通过，不误杀。"""
    fake_ffmpeg("ok")
    monkeypatch.setenv("FAKE_FFMPEG_DECODE", "warning")
    part = _mk_part(tmp_path / "warn.part", 2048)
    ok, reason = appmod._check_audio_file(part)
    assert ok is True
    assert reason == "ok"


def test_check_audio_file_timeout_does_not_blacklist(env, fake_ffmpeg, monkeypatch, tmp_path):
    """解码校验超时仅标记超时，不拉黑歌曲为坏流；完整字节也绝不销毁。"""
    import subprocess
    guid = "online:kuwo:99007"
    appmod._LOSSLESS_BAD.clear()

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=300)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tc, "FFMPEG_BIN", "/bin/ffmpeg")
    part = _mk_part(tmp_path / "timeout.part", 2048)
    meta = appmod._tee_finalize(part, guid, "flac", {"title": "t", "artist": "a"}, True)
    assert meta is None
    assert not appmod._lossless_is_blacklisted(guid)
    # 超时不能证明内容损坏：长度已校验完整的 part 必须留在磁盘上
    assert os.path.exists(part)


def test_tee_finalize_skips_check_when_already_verified(env, fake_ffmpeg, monkeypatch, tmp_path):
    """already_verified=True 时跳过重复解码校验。"""
    called = {"n": 0}

    def count_check(path):
        called["n"] += 1
        return True, "ok"

    monkeypatch.setattr(appmod, "_check_audio_file", count_check)
    part = _mk_part(tmp_path / "fast.part", 2048)
    meta = appmod._tee_finalize(part, "online:kuwo:99008", "flac", {"title": "t", "artist": "a"}, True, already_verified=True)
    assert meta is not None
    assert called["n"] == 0


def test_filter_headers_sanitizes_unicode_content_disposition():
    """上游返回中文文件名时 filter_headers 规范化为 RFC 6266/5987，防止 Starlette latin-1 抛 500。"""
    raw_headers = {
        "content-type": "audio/mpeg",
        "content-disposition": 'attachment; filename="马頔 - 南山南.mp3"; filename*=UTF-8\'\'%E9%A9%AC%E9%A0%94%20-%20%E5%8D%97%E5%B1%B1%E5%8D%97.mp3',
        "x-custom-utf8": "中文说明",
    }
    filtered = appmod.filter_headers(raw_headers)
    # 所有 value 必须能被 latin-1 正常编码
    for k, v in filtered.items():
        v.encode("latin-1")
    assert "filename*=" in filtered["content-disposition"]
    assert "%E9%A9%AC%E9%A0%94" in filtered["content-disposition"]
    # 纯中文 filename 替换或 URL 编码，不保留裸中文
    assert "马頔" not in filtered["content-disposition"]

