"""Tests for NAS cloud auto-sync, backfill scanning, background queue, and gateway bridge."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from proxy import app as proxy_app
from proxy import manual_save_cloud_sync as cloud
from proxy import webui_gateway as gw


def _make_sample_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript("""
            CREATE TABLE album (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE artist (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE audio_file (
                id INTEGER PRIMARY KEY,
                path TEXT,
                suffix TEXT,
                codec TEXT,
                bitrate INTEGER,
                sample_rate INTEGER,
                bit_depth INTEGER,
                is_physical_file_deleted INTEGER DEFAULT 0
            );
            CREATE TABLE track (
                id INTEGER PRIMARY KEY,
                guid TEXT,
                audio_file_id INTEGER,
                album_id INTEGER,
                title TEXT,
                is_audio_file_deleted INTEGER DEFAULT 0,
                is_admin_deleted INTEGER DEFAULT 0,
                is_cue INTEGER DEFAULT 0
            );
            CREATE TABLE track_artist (track_id INTEGER, artist_id INTEGER);

            INSERT INTO album VALUES (1, 'Amore Single');
            INSERT INTO artist VALUES (1, 'ReoNa'), (2, 'Yoasobi'), (3, 'Ikura'), (4, '西川貴教');

            INSERT INTO audio_file VALUES
                (1, '/vol1/1000/music/ReoNa - Amore.flac', 'flac', 'flac', 5758000, 192000, 24, 0),
                (2, '/vol1/1000/music/Yoasobi、Ikura - Collaborate.flac', 'flac', 'flac', 3200000, 96000, 24, 0),
                (3, '/vol1/1000/music/西川貴教 - INVOKE (TV opening version).flac', 'flac', 'flac', 6365000, 192000, 24, 0);

            INSERT INTO track VALUES
                (1, 'g1', 1, 1, 'Amore', 0, 0, 0),
                (2, 'g2', 2, 1, 'Collaborate', 0, 0, 0),
                (3, 'g3', 3, 1, 'INVOKE (TV opening version)', 0, 0, 0);

            INSERT INTO track_artist VALUES (1, 1), (2, 2), (2, 3), (3, 4);
        """)
        con.commit()
    finally:
        con.close()


def _item(song_id: int, title: str, artist: str, playable: str = "ok") -> dict:
    return {
        "song_id": song_id,
        "title": title,
        "artist": artist,
        "album": "Album",
        "max_quality": "jymaster",
        "playable_status": playable,
        "fee": 0,
        "has_sq": True,
        "has_hr": True,
        "has_jm": True,
        "has_sky": False,
        "duration": 210000,
    }


def test_load_library_and_classify_backfill(tmp_path: Path) -> None:
    db_file = tmp_path / "music.db"
    _make_sample_db(db_file)
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    # A recently written file not yet scanned into trim.music db
    (music_dir / "Blue - Alive.flac").write_bytes(b"fLaC-stub")

    records, total = cloud.load_nas_library_records(music_db_path=db_file, target_dir=music_dir)
    assert total == 4

    playlist_tracks = [
        _item(10, "　Ａｍｏｒｅ ", "ReoNa"),
        _item(11, "Collaborate", "Ikura / Yoasobi"),
        _item(12, "Alive", "Blue"),
        _item(13, "INVOKE", "西川貴教"),
        _item(14, "Lost Song", "Someone", playable="copyright"),
    ]
    res = cloud.classify_playlist_backfill(888, playlist_tracks, records)
    assert res["present_count"] == 3
    assert res["missing_count"] == 1
    assert res["unavailable_count"] == 1
    assert [x["status"] for x in res["items"]] == [
        "present",
        "present",
        "present",
        "missing",
        "unavailable",
    ]
    assert res["items"][0]["nas_match"]["sample_rate"] == 192000


def test_cloud_sync_service_baseline_incremental_and_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "cloud-sync.json"
    saved_calls: list[tuple[int, str | None]] = []
    playlist_state = {
        "tracks": [_item(100, "Existing Song", "ReoNa")]
    }

    def fetch_tracks(pid: int):
        assert pid == 77
        return list(playlist_state["tracks"]), False

    def save_track(song_id: int, quality: str | None) -> dict:
        saved_calls.append((song_id, quality))
        return {
            "ok": True,
            "code": "ok",
            "data": {
                "quality_actual": "jymaster",
                "quality_actual_status": "reported",
                "format": "flac",
                "sr": 192000,
                "br": 5500000,
            },
        }

    svc = cloud.CloudSyncService(
        state_path=state_file,
        fetch_playlist_tracks=fetch_tracks,
        save_track_fn=save_track,
        load_library_fn=lambda: ([], 0),
    )
    svc.set_config(enabled=True, interval_min=10)
    st = svc.subscribe(77, name="收藏夹", baseline_only=True)
    assert len(st["subscriptions"]) == 1
    assert saved_calls == []

    # Add a new track to the playlist and run one sync pass
    playlist_state["tracks"].append(_item(200, "Brand New", "Uru"))
    st2 = svc.sync_pass_blocking(77)
    assert saved_calls == [(200, None)]
    assert st2["subscriptions"][0]["synced_count"] == 1
    assert st2["subscriptions"][0]["last_status"] == "synced"

    # Reload service from disk and verify subscriptions & config survive restarts
    reloaded = cloud.CloudSyncService(
        state_path=state_file,
        fetch_playlist_tracks=fetch_tracks,
        save_track_fn=save_track,
        load_library_fn=lambda: ([], 0),
    )
    st_reloaded = reloaded.get_state()
    assert st_reloaded["enabled"] is True
    assert st_reloaded["interval_min"] == 10
    assert st_reloaded["subscriptions"][0]["synced_count"] == 1
    reloaded.sync_pass_blocking(77)
    assert saved_calls == [(200, None)]


def test_cloud_backfill_background_queue_and_quality_overrides(tmp_path: Path) -> None:
    state_file = tmp_path / "cloud-sync.json"
    calls: list[tuple[int, str | None]] = []

    def fetch_tracks(_pid: int):
        return [
            _item(1, "Already There", "ReoNa"),
            _item(2, "Missing One", "Aimer"),
            _item(3, "Missing Two", "Uru"),
        ], False

    def save_track(song_id: int, quality: str | None) -> dict:
        calls.append((song_id, quality))
        return {
            "ok": True,
            "code": "ok",
            "data": {
                "quality_actual": quality or "jymaster",
                "quality_actual_status": "reported",
                "format": "flac",
                "sr": 192000,
                "br": 5400000,
            },
        }

    records = [
        cloud.NasMatchRecord("g1", "Already There", "ReoNa", "Al", "flac", 24, 192000, 5000000, "/a.flac")
    ]
    svc = cloud.CloudSyncService(
        state_path=state_file,
        fetch_playlist_tracks=fetch_tracks,
        save_track_fn=save_track,
        load_library_fn=lambda: (records, 1),
    )

    out = svc.start_backfill(
        99,
        playlist_name="测试歌单",
        quality="auto",
        quality_map={3: "hires"},
    )
    assert out["started"] is True

    # Wait for daemon worker completion without client driving it
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        cur = svc.get_state()
        if not cur["backfill"]["running"] and cur["backfill"]["done"] == 2:
            break
        time.sleep(0.02)

    final_state = svc.get_state()["backfill"]
    assert final_state["running"] is False
    assert final_state["published"] == 2
    assert final_state["done"] == 2
    assert calls == [(2, None), (3, "hires")]
    assert final_state["items_status"]["3"]["state"] == "saved"


def test_app_bridge_routes_include_cloud_endpoints() -> None:
    expected = {
        "cloud/sync/state": "GET",
        "cloud/sync/config": "POST",
        "cloud/sync/subscribe": "POST",
        "cloud/sync/unsubscribe": "POST",
        "cloud/sync/run": "POST",
        "cloud/sync/clear-logs": "POST",
        "cloud/backfill/scan": "GET",
        "cloud/backfill/start": "POST",
        "cloud/backfill/stop": "POST",
    }
    for key, method in expected.items():
        assert key in proxy_app._MANUAL_SAVE_BRIDGE_ROUTES
        assert proxy_app._MANUAL_SAVE_BRIDGE_ROUTES[key][0] == method


def test_gateway_cloud_handlers_enforce_auth_and_dispatch(tmp_path: Path, monkeypatch) -> None:
    import socket

    svc = cloud.CloudSyncService(
        state_path=tmp_path / "gw-sync.json",
        fetch_playlist_tracks=lambda pid: ([_item(11, "Need Fill", "ArtistX")], False),
        save_track_fn=lambda sid, q: {"ok": True, "code": "ok", "data": {"format": "flac", "sr": 192000, "br": 5200000}},
        load_library_fn=lambda: ([], 0),
    )
    monkeypatch.setattr(gw, "_get_cloud_sync_service", lambda: svc)

    class _EnabledEngine:
        @staticmethod
        def status():
            return {"ok": True, "data": {"enabled": True, "target_dir": str(tmp_path), "staging_dir": str(tmp_path)}}

    def call_handler(kind: str, raw_request: bytes) -> tuple[int, dict]:
        a, b = socket.socketpair()
        try:
            handler = gw._make_cloud_handler(kind, service=svc)
            t = threading.Thread(target=handler, args=(b, raw_request), kwargs={"engine": _EnabledEngine()})
            t.start()
            chunks = []
            while True:
                data = a.recv(4096)
                if not data:
                    break
                chunks.append(data)
            t.join(timeout=2)
            raw_resp = b"".join(chunks).decode("utf-8")
            head_part, _, body_part = raw_resp.partition("\r\n\r\n")
            status_code = int(head_part.split()[1])
            return status_code, json.loads(body_part)
        finally:
            a.close()
            try:
                b.close()
            except OSError:
                pass

    # Missing admin headers must be rejected
    code_unauth, _ = call_handler(
        "cloud_sync_state",
        b"GET /app/fnmusic-ext/api/manual-save/cloud/sync/state HTTP/1.1\r\nHost: localhost\r\nx-fnmusic-save: 1\r\n\r\n",
    )
    assert code_unauth == 403

    # Authorized backfill scan
    req_scan = (
        b"GET /app/fnmusic-ext/api/manual-save/cloud/backfill/scan?playlist_id=123 HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"x-fnmusic-save: 1\r\n"
        b"x-trim-isadmin: true\r\n"
        b"x-trim-userid: 1000\r\n\r\n"
    )
    code_scan, body_scan = call_handler("cloud_backfill_scan", req_scan)
    assert code_scan == 200
    assert body_scan["ok"] is True
    assert body_scan["data"]["missing_count"] == 1

    # Authorized POST subscribe & unsubscribe with JSON integer playlist_id (11-digit NetEase ID)
    sub_body = json.dumps({"playlist_id": 13283668114, "name": "我喜欢的音乐", "baseline_only": True}).encode("utf-8")
    req_sub = (
        b"POST /app/fnmusic-ext/api/manual-save/cloud/sync/subscribe HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"x-fnmusic-save: 1\r\n"
        b"x-trim-isadmin: true\r\n"
        b"x-trim-userid: 1000\r\n"
        + f"Content-Length: {len(sub_body)}\r\n\r\n".encode("ascii")
        + sub_body
    )
    code_sub, body_sub = call_handler("cloud_sync_subscribe", req_sub)
    assert code_sub == 200
    assert body_sub["ok"] is True
    assert body_sub["data"]["subscriptions"][0]["playlist_id"] == 13283668114

    start_body = json.dumps({"playlist_id": 13283668114, "quality": "auto"}).encode("utf-8")
    req_start = (
        b"POST /app/fnmusic-ext/api/manual-save/cloud/backfill/start HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"x-fnmusic-save: 1\r\n"
        b"x-trim-isadmin: true\r\n"
        b"x-trim-userid: 1000\r\n"
        + f"Content-Length: {len(start_body)}\r\n\r\n".encode("ascii")
        + start_body
    )
    code_start, body_start = call_handler("cloud_backfill_start", req_start)
    assert code_start == 200
    assert body_start["ok"] is True


def test_start_backfill_toctou_blocks_concurrent_scan_and_worker(tmp_path):
    entered_scan = threading.Event()
    release_scan = threading.Event()
    save_calls = []

    def slow_fetch(_pid):
        entered_scan.set()
        release_scan.wait(timeout=2.0)
        return ([{"song_id": 101, "title": "Song 101", "artist": "Art"}], False)

    svc = cloud.CloudSyncService(
        state_path=tmp_path / "toctou.json",
        fetch_playlist_tracks=slow_fetch,
        save_track_fn=lambda sid, q: (save_calls.append(sid), {"ok": True, "code": "ok", "data": {"format": "flac"}})[1],
        load_library_fn=lambda: ([], 0),
    )

    first_result = {}

    def run_first():
        first_result["res"] = svc.start_backfill(123, quality="lossless")

    t1 = threading.Thread(target=run_first)
    t1.start()
    assert entered_scan.wait(timeout=2.0)

    second = svc.start_backfill(123, quality="lossless")
    assert second["started"] is False
    assert second["code"] == "busy"

    release_scan.set()
    t1.join(timeout=2.0)
    assert first_result["res"]["started"] is True
    if svc._backfill_thread is not None:
        svc._backfill_thread.join(timeout=2.0)
    svc.stop()
    assert save_calls == [101]


def test_start_scheduler_runs_targeted_pending_playlist_only(tmp_path):
    fetched = []
    done = threading.Event()

    def fetch(pid):
        fetched.append(pid)
        if pid == 1001:
            done.set()
        return ([], False)

    svc = cloud.CloudSyncService(
        state_path=tmp_path / "targeted.json",
        fetch_playlist_tracks=fetch,
        save_track_fn=lambda sid, q: {"ok": True, "code": "ok", "data": {}},
        load_library_fn=lambda: ([], 0),
    )
    svc.subscribe(1001, name="Target", baseline_only=True)
    svc.subscribe(2002, name="Other", baseline_only=True)
    svc.set_config(enabled=True, interval_min=1440)
    with svc._state_lock:
        svc._state["next_run_at"] = svc._now_ms() + 86_400_000
        svc._state["subscriptions"]["1001"]["last_status"] = "up-to-date"
        svc._state["subscriptions"]["2002"]["last_status"] = "up-to-date"
    fetched.clear()
    done.clear()
    with svc._state_lock:
        svc._enqueue_sync(1001)

    stop_evt = threading.Event()
    try:
        svc.start_scheduler(stop_event=stop_evt)
        assert done.wait(timeout=2.0)
        time.sleep(0.1)
    finally:
        stop_evt.set()
        svc.stop()
    assert fetched == [1001]
