"""试听与 HLS 缓存清理策略、回收器和播放保护测试。"""
from __future__ import annotations

import importlib
import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

pc = importlib.import_module("proxy.playback_cache")
policy = importlib.import_module("proxy.playback_cache_policy")


def test_policy_defaults_and_ranges():
    value = policy.parse_playback_cache_policy({})
    assert value.size_enabled is True
    assert value.age_enabled is True
    assert value.max_bytes == 512 * 1024 * 1024
    assert value.max_age_seconds == 14 * 86400

    value = policy.parse_playback_cache_policy({
        "FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED": "false",
        "FNMUSIC_PLAYBACK_CACHE_MAX_MB": "1",
        "FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED": "yes",
        "FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS": "3650",
    })
    assert value.size_enabled is False
    assert value.max_bytes == 1024 * 1024
    assert value.age_enabled is True
    assert value.max_age_seconds == 3650 * 86400


@pytest.mark.parametrize("values", [
    {"FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED": "false",
     "FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED": "false"},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_MB": "0"},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_MB": "102401"},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_MB": "512.5"},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_MB": True},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS": "0"},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS": "3660"},
    {"FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS": "14.0"},
    {"FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED": "maybe"},
])
def test_policy_rejects_invalid(values):
    with pytest.raises(ValueError):
        policy.parse_playback_cache_policy(values)


def test_policy_webui_schema_has_new_keys_and_defaults():
    keys = set(policy.WEBUI_SCHEMA)
    assert keys == {
        "FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED",
        "FNMUSIC_PLAYBACK_CACHE_MAX_MB",
        "FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED",
        "FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS",
    }
    assert policy.WEBUI_SCHEMA["FNMUSIC_PLAYBACK_CACHE_MAX_MB"]["default"] == "512"
    assert policy.WEBUI_SCHEMA["FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS"]["default"] == "14"


def _publish_rolling(root, name, size=1024, completed_ns=None, last_used_ns=None):
    path = root / name
    path.write_bytes(b"a" * size)
    pc.publish_rolling(str(root), str(path))
    if completed_ns is not None or last_used_ns is not None:
        record_path = pc._ensure_layout(str(root))[1] + "/" + pc._record_name(
            pc.ROLLING, name)
        record = json.loads(open(record_path, encoding="utf-8").read())
        if completed_ns is not None:
            record["completed_ns"] = completed_ns
        if last_used_ns is not None:
            record["last_used_ns"] = last_used_ns
        with open(record_path, "w", encoding="utf-8") as fp:
            json.dump(record, fp)
    return path


def _make_hls(root, name, segment_size=1024, completed_ns=None, last_used_ns=None,
              guid="online:kuwo:1", *, published=True):
    directory = root / "hls" / name
    directory.mkdir(parents=True)
    state = {
        "guid": guid,
        "status": "done",
        "duration_s": 10.0,
        "hls_time": 10.0,
        "declared_count": 1,
        "bitrate": "128k",
        "started_ts": 1.0,
        "done_ts": 2.0,
        "src_kind": "online",
        "rendition": "a" * 32,
        "source_fingerprint": {},
    }
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (directory / "preset.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:10\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-MEDIA-SEQUENCE:0\n"
        '#EXT-X-MAP:URI="init.mp4"\n#EXTINF:10.000,\n00000.m4s\n#EXT-X-ENDLIST\n',
        encoding="utf-8",
    )
    (directory / "init.mp4").write_bytes(b"i" * 16)
    (directory / "00000.m4s").write_bytes(b"m" * segment_size)
    if published:
        pc.publish_hls(str(root), str(directory))
    if completed_ns is not None or last_used_ns is not None:
        rel = "hls/" + name
        record_path = pc._ensure_layout(str(root))[1] + "/" + pc._record_name(pc.HLS, rel)
        record = json.loads(open(record_path, encoding="utf-8").read())
        if completed_ns is not None:
            record["completed_ns"] = completed_ns
        if last_used_ns is not None:
            record["last_used_ns"] = last_used_ns
        with open(record_path, "w", encoding="utf-8") as fp:
            json.dump(record, fp)
    return directory


def _policy(max_mb=512, age_days=14, size=True, age=True):
    return policy.PlaybackCachePolicy(
        size_enabled=size, max_bytes=max_mb * 1024 * 1024,
        age_enabled=age, max_age_seconds=age_days * 86400,
    )


@pytest.mark.anyio
async def test_sweep_capacity_combines_rolling_and_hls(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    old_rolling = _publish_rolling(
        root, "online_kuwo_1.mp3", size=8 * 1024 * 1024,
        completed_ns=1_000, last_used_ns=1_000)
    hls = _make_hls(root, "online_kuwo_2", segment_size=5 * 1024 * 1024,
                    completed_ns=2_000, last_used_ns=2_000,
                    guid="online:kuwo:2")
    old_size = old_rolling.stat().st_size
    result = await pc.sweep(str(root), _policy(max_mb=10), now_ns=10_000)
    assert result.removed_entries == 1
    assert result.reclaimed_bytes == old_size
    assert not old_rolling.exists()
    assert hls.exists() and (hls / "00000.m4s").exists()


@pytest.mark.anyio
async def test_sweep_age_deletes_but_replay_does_not_extend(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    expired = _publish_rolling(
        root, "online_kuwo_old.mp3", completed_ns=1_000, last_used_ns=9_000)
    fresh = _publish_rolling(
        root, "online_kuwo_new.mp3", completed_ns=1_000, last_used_ns=9_000)
    result = await pc.sweep(str(root), _policy(size=False, age_days=1),
                            now_ns=2 * 86400 * 1_000_000_000)
    # 完成时间相同且都过期；使用新时间不应把完成时间推迟。
    assert result.removed_entries == 2
    assert not expired.exists() and not fresh.exists()


@pytest.mark.anyio
async def test_sweep_age_only_does_not_enforce_size(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    keep = _publish_rolling(
        root, "online_kuwo_fresh.mp3", size=20 * 1024 * 1024,
        completed_ns=1_000, last_used_ns=9_000)
    result = await pc.sweep(str(root), _policy(max_mb=1, size=False), now_ns=2_000)
    assert result.removed_entries == 0
    assert keep.exists()


@pytest.mark.anyio
async def test_sweep_manual_ignores_age_and_size(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    rolling = _publish_rolling(
        root, "online_kuwo_1.mp3", size=1024, completed_ns=9_000, last_used_ns=9_000)
    hls = _make_hls(root, "online_kuwo_2", segment_size=1024,
                    completed_ns=9_000, last_used_ns=9_000, guid="online:kuwo:2")
    result = await pc.sweep(str(root), None, manual=True, now_ns=10_000)
    assert result.removed_entries == 2
    assert not rolling.exists()
    assert not hls.exists()


@pytest.mark.anyio
async def test_sweep_skips_protected_entry(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    keep = _publish_rolling(root, "online_kuwo_1.mp3")
    release = pc.pin("online_kuwo_1.mp3")
    result = await pc.sweep(str(root), None, manual=True)
    release()
    assert result.skipped_in_use == 1
    assert keep.exists()


@pytest.mark.anyio
async def test_sweep_excludes_library_retry_and_unknown_files(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    protected = [
        root / "online_kuwo_1.part",
        root / "online_kuwo_2.lrc",
        root / "online_kuwo_3.ref",
        root / "notes.txt",
        root / "dltrans" / "x.mp3",
    ]
    (root / "dltrans").mkdir(parents=True, exist_ok=True)
    for path in protected:
        path.write_bytes(b"keep")
    result = await pc.sweep(str(root), None, manual=True)
    assert result.removed_entries == 0
    assert all(path.exists() for path in protected)


@pytest.mark.anyio
async def test_sweep_refuses_root_overlapping_library(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    library = tmp_path / "library"
    library.mkdir()
    with pytest.raises(ValueError, match="overlaps"):
        await pc.sweep(str(cache), _policy(), manual=True,
                       forbidden_roots=[str(tmp_path)])
    with pytest.raises(ValueError, match="overlaps"):
        await pc.sweep(str(library), _policy(), manual=True, forbidden_roots=[str(tmp_path)])
    with pytest.raises(ValueError, match="overlaps"):
        await pc.sweep(str(library), _policy(), manual=True, forbidden_roots=[str(library)])


@pytest.mark.anyio
async def test_sweep_preserves_file_pinned_after_scan(tmp_path):
    media = _publish_rolling(tmp_path, "online_kuwo_1.mp3")
    releases = []

    def playback_started(candidate):
        if not releases:
            releases.append(pc.pin(candidate.rel))
        return False

    try:
        result = await pc.sweep(str(tmp_path), _policy(), manual=True, protected=playback_started)
        assert result.skipped_in_use == 1
        assert media.exists()
    finally:
        for release in releases:
            release()


@pytest.mark.anyio
async def test_sweep_keeps_legacy_rolling_until_official_state_known(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    legacy = root / "online_kuwo_legacy.mp3"
    legacy.write_bytes(b"legacy")
    result = await pc.sweep(str(root), None, manual=True)
    assert result.skipped_unsafe == 1
    assert legacy.exists()
    result = await pc.sweep(str(root), None, manual=True, official_paths_provider=lambda: set())
    assert result.removed_entries == 1
    assert not legacy.exists()


@pytest.mark.anyio
async def test_sweep_keeps_legacy_rolling_in_official_library(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    legacy = root / "online_kuwo_legacy.mp3"
    legacy.write_bytes(b"legacy")
    result = await pc.sweep(
        str(root), None, manual=True,
        official_paths_provider=lambda: {str(legacy)})
    assert result.skipped_unsafe == 1
    assert legacy.exists()


@pytest.mark.anyio
async def test_use_of_legacy_rolling_updates_lru_but_not_retention(tmp_path, monkeypatch):
    recent = tmp_path / "online_kuwo_legacy_replayed.mp3"
    recent.write_bytes(b"a" * (600 * 1024))
    os.utime(recent, ns=(1_000_000_000, 1_000_000_000))
    other = _publish_rolling(tmp_path, "online_kuwo_legacy_unused.mp3", size=600 * 1024,
                             completed_ns=2_000_000_000, last_used_ns=2_000_000_000)
    used_ns = 3_000_000_000
    monkeypatch.setattr(pc, "_now_ns", lambda: used_ns)
    pc.record_use(str(tmp_path), recent.name)
    used_ns = 4_000_000_000
    pc.record_use(str(tmp_path), recent.name)
    candidates = {candidate.path: candidate for candidate in pc._scan(str(tmp_path))}
    replayed = candidates[str(recent)]
    assert replayed.legacy
    assert replayed.completed_ns == 1_000_000_000
    assert replayed.last_used_ns == used_ns

    result = await pc.sweep(str(tmp_path), _policy(max_mb=1, age=False),
                            official_paths_provider=set)
    assert result.removed_entries == 1
    assert not other.exists() and recent.exists()

    result = await pc.sweep(str(tmp_path), _policy(size=False, age_days=1),
                            official_paths_provider=set,
                            now_ns=1_000_000_000 + 86400 * 1_000_000_000)
    assert result.removed_entries == 1
    assert not recent.exists()


@pytest.mark.anyio
async def test_use_of_legacy_hls_keeps_original_done_time_and_official_check(tmp_path, monkeypatch):
    hls = _make_hls(tmp_path, "online_kuwo_legacy_hls", guid="online:kuwo:legacy:hls",
                    published=False)
    monkeypatch.setattr(pc, "_now_ns", lambda: 3_000_000_000)
    pc.record_use(str(tmp_path), f"hls/{hls.name}")
    candidate, = pc._scan(str(tmp_path))
    assert candidate.legacy
    assert candidate.completed_ns == 2_000_000_000
    assert candidate.last_used_ns == 3_000_000_000
    result = await pc.sweep(str(tmp_path), None, manual=True)
    assert result.skipped_unsafe == 1 and hls.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("official_known", [False, True])
async def test_use_does_not_authorize_deletion_of_unverified_legacy_rolling(tmp_path, official_known):
    media = tmp_path / "online_kuwo_legacy_official.mp3"
    media.write_bytes(b"official")
    pc.record_use(str(tmp_path), media.name)
    result = await pc.sweep(
        str(tmp_path), None, manual=True,
        official_paths_provider=(lambda: {str(media)}) if official_known else None,
    )
    assert result.skipped_unsafe == 1
    assert media.read_bytes() == b"official"


def test_use_leaves_existing_identity_untouched_after_replacement(tmp_path):
    media = _publish_rolling(tmp_path, "online_kuwo_use_replaced.mp3")
    record_path = tmp_path / pc.GC_DIR / pc.META_DIR / pc._record_name(pc.ROLLING, media.name)
    original = record_path.read_bytes()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new bytes")
    replacement.replace(media)
    pc.record_use(str(tmp_path), media.name)
    assert record_path.read_bytes() == original
    candidate, = pc._scan(str(tmp_path))
    assert candidate.legacy
    assert candidate.last_used_ns == media.stat().st_mtime_ns


def test_use_refuses_unrecognized_cache_artifacts(tmp_path):
    media = tmp_path / "online_kuwo_legacy_referenced.mp3"
    media.write_bytes(b"referenced")
    (tmp_path / "saved.ref").write_text(str(media), encoding="utf-8")
    hls = _make_hls(tmp_path, "online_kuwo_legacy_unknown", guid="online:kuwo:legacy:unknown",
                    published=False)
    (hls / "notes.txt").write_text("not a cache member", encoding="utf-8")
    for rel in (media.name, f"hls/{hls.name}", "elsewhere/" + media.name):
        pc.record_use(str(tmp_path), rel)
    assert not (tmp_path / pc.GC_DIR).exists()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["replace", "ref", "unreadable_ref"])
async def test_sweep_rechecks_identity_and_refs_after_acquiring_library_lock(tmp_path, change):
    media = _publish_rolling(tmp_path, "online_kuwo_lock_recheck.mp3")
    held = False

    def acquire(*, blocking):
        nonlocal held
        assert blocking is False
        if change == "replace":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"new bytes")
            replacement.replace(media)
        elif change == "ref":
            (tmp_path / "saved.ref").write_text(str(media), encoding="utf-8")
        else:
            (tmp_path / "broken.ref").write_bytes(b"\xff")
        held = True
        return True

    def release():
        nonlocal held
        assert held
        held = False

    lock = SimpleNamespace(acquire=acquire, release=release)
    result = await pc.sweep(str(tmp_path), None, manual=True, library_lock=lock)
    assert result.skipped_unsafe == 1
    assert result.reclaimed_bytes == 0
    assert media.exists()
    assert not held


@pytest.mark.anyio
async def test_sweep_hls_unknown_member_is_kept(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    hls = _make_hls(root, "online_kuwo_1")
    (hls / "extra.txt").write_text("unknown", encoding="utf-8")
    result = await pc.sweep(str(root), None, manual=True)
    assert result.removed_entries == 0
    assert hls.exists()


@pytest.mark.anyio
async def test_sweep_hls_removes_whole_group(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    hls = _make_hls(root, "online_kuwo_1")
    result = await pc.sweep(str(root), None, manual=True)
    assert result.removed_entries == 1
    assert not hls.exists()


@pytest.mark.anyio
async def test_sweep_retries_verifiable_trash_manifest(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    hls = _make_hls(root, "online_kuwo_1")
    # 模拟改名成功、成员删除中断：把整组移进私有 trash 并留下 manifest。
    _, _, trash_dir = pc._ensure_layout(str(root))
    target = os.path.join(trash_dir, "partial")
    os.rename(str(hls), target)
    manifest = {
        "v": pc.RECORD_VERSION,
        "kind": pc.HLS,
        "members": [
            {"name": name, "identity": list(identity), "size": identity[4]}
            for name, identity in pc._hls_inventory(target, os.stat(target).st_dev)
        ],
    }
    with open(target + pc.TRASH_SUFFIX, "w", encoding="utf-8") as fp:
        json.dump(manifest, fp)
    result = await pc.sweep(str(root), None, manual=True)
    assert result.removed_entries >= 1
    assert not os.path.exists(target)


@pytest.mark.anyio
async def test_protect_response_marks_use_once_per_response(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    root.mkdir()
    path = _publish_rolling(root, "online_kuwo_1.mp3")
    calls = []
    monkeypatch.setattr(pc, "record_use", lambda *args: calls.append(args))

    class Response:
        def __aiter__(self):
            async def iterator():
                yield b"a"
                yield b""
                yield b"b"
            return iterator()
        body_iterator = None
        background = None

    response = Response()
    response.body_iterator = response.__aiter__()
    guarded = pc.protect_response(response, str(root), path.name)
    chunks = [chunk async for chunk in guarded.body_iterator]
    assert chunks == [b"a", b"", b"b"]
    assert len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("filename", ["00001.m4s", "tail-00001.m4s"])
async def test_hls_head_reports_range_without_touching_playback_cache(tmp_path, monkeypatch, filename):
    from proxy import app

    fragment = tmp_path / "00001.m4s"
    fragment.write_bytes(b"0123456789")
    session = SimpleNamespace(directory=str(tmp_path), rendition="legacy")
    monkeypatch.setattr(app, "_transcode_live", lambda _guid: session)
    monkeypatch.setattr(app.tc, "lease_playback", lambda *_: None)
    monkeypatch.setattr(app.tc, "wait_file", AsyncMock(return_value=str(fragment)))
    monkeypatch.setattr(app.tc, "wait_tail_segments", AsyncMock(
        return_value=[SimpleNamespace(filename=fragment.name)]))
    uses = []
    monkeypatch.setattr(pc, "record_use", lambda *args: uses.append(args))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.app), base_url="http://local.test",
    ) as client:
        path = f"/music/api/v1/track/hls/online:kuwo:1/legacy__{filename}"
        head = await client.head(path, headers={"Range": "bytes=2-4"})
        assert head.status_code == 206 and head.headers["content-range"] == "bytes 2-4/10"
        assert head.content == b"" and uses == []
        get = await client.get(path, headers={"Range": "bytes=2-4"})
        assert get.content == b"234" and len(uses) == 1


@pytest.mark.anyio
async def test_wakeup_reaches_scheduler_from_worker_thread():
    app = importlib.import_module("proxy.app")
    event = app._register_playback_cache_scheduler()
    try:
        app.request_playback_cache_sweep()
        assert event.is_set()
        event.clear()
        await asyncio.to_thread(app.request_playback_cache_sweep)
        await asyncio.sleep(0)
        assert event.is_set()
    finally:
        app._unregister_playback_cache_scheduler(event)


@pytest.mark.anyio
async def test_sweep_counts_bytes_of_partially_deleted_hls(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    root.mkdir()
    hls = _make_hls(root, "online_kuwo_1", segment_size=2048)
    expected = sum(
        (hls / name).stat().st_size
        for name in ("00000.m4s", "preset.m3u8", "state.json")
    )
    real_unlink = os.unlink

    def flaky_unlink(path, *args, **kwargs):
        if str(path) == "init.mp4" and kwargs.get("dir_fd") is not None:
            raise PermissionError("injected failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(pc.os, "unlink", flaky_unlink)
    result = await pc.sweep(str(root), None, manual=True)
    assert result.removed_entries == 0
    assert result.error_count == 1
    assert result.reclaimed_bytes == expected


@pytest.mark.anyio
async def test_hls_rename_aborted_when_manifest_write_fails(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    root.mkdir()
    hls = _make_hls(root, "online_kuwo_1")

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pc, "_atomic_write_json", fail)
    result = await pc.sweep(str(root), None, manual=True)
    assert result.error_count == 1
    assert hls.exists()
    trash_dir = root / pc.GC_DIR / pc.TRASH_DIR
    assert not any(trash_dir.iterdir())


@pytest.mark.anyio
async def test_hls_inventory_change_before_move_preserves_session(tmp_path, monkeypatch):
    hls = _make_hls(tmp_path, "online_kuwo_race_hls", guid="online:kuwo:race:hls")
    write_manifest = pc._atomic_write_json

    def add_unknown_member(path, data):
        write_manifest(path, data)
        (hls / "new.txt").write_text("do not move", encoding="utf-8")

    monkeypatch.setattr(pc, "_atomic_write_json", add_unknown_member)
    result = await pc.sweep(str(tmp_path), None, manual=True)
    assert result.skipped_unsafe == 1
    assert result.reclaimed_bytes == 0
    assert (hls / "new.txt").read_text(encoding="utf-8") == "do not move"
    assert not any((tmp_path / pc.GC_DIR / pc.TRASH_DIR).iterdir())


@pytest.mark.anyio
async def test_sweep_stops_when_root_changes(tmp_path):
    root = tmp_path / "cache"
    root.mkdir()
    path = _publish_rolling(root, "online_kuwo_1.mp3")
    calls = {"count": 0}

    def root_changed():
        calls["count"] += 1
        return calls["count"] < 2

    result = await pc.sweep(str(root), None, manual=True, should_continue=root_changed)
    assert result.removed_entries == 0
    assert path.exists()
