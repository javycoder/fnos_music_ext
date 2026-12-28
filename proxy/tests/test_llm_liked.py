"""Deterministic LLM-liked contracts; all network and clocks are controlled."""
import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

import httpx
import pytest

from proxy import localrecommend as lr
from proxy import recommend as rec
from proxy.tests.test_recommend import _make_local_db

@pytest.fixture
def setup(tmp_path, monkeypatch):
    db = tmp_path / "music.db"
    _make_local_db(db, n_tracks=150)
    for key, value in {
        "FNMUSIC_RECOMMEND_DIR": str(tmp_path / "cache"),
        "FNMUSIC_PLAY_HISTORY_DIR": str(tmp_path / "history"),
        "FNMUSIC_MUSIC_DB": str(db),
        "FNMUSIC_LLM_BASE_URL": "https://model.invalid/v1",
        "FNMUSIC_LLM_API_KEY": "secret",
        "FNMUSIC_LLM_LIKED_ENABLED": "true",
        "FNMUSIC_LIKED_SIZE": "20",
        "FNMUSIC_LIKED_REFRESH_HOURS": "0.5",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("FNMUSIC_MUSICDL_ENABLED", "FNMUSIC_NETEASE_ENABLED", "FNMUSIC_LX_ENABLED",
                "FNMUSIC_ONLINE_SOURCES", "LX_SOURCES", "FNMUSIC_LLM_LIKED_PROMPT_ENABLED",
                "FNMUSIC_LLM_LIKED_PROMPT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(lr, "_BUILD_TOKENS", {})
    monkeypatch.setattr(lr, "_GENERATION", 0)
    # 节流默认 1.5 秒；测试里缩短，并清掉上一个用例留下的下一个可用时刻
    monkeypatch.setattr(lr, "ONLINE_SEARCH_INTERVAL_S", 0.02)
    monkeypatch.setattr(lr, "_PACER_NEXT_AT", 0.0)
    clock = [100000.0]
    monkeypatch.setattr(lr.time, "time", lambda: clock[0])

    async def model(client, prompt):
        ids = prompt_ids(prompt)
        cut = len(ids) - max(1, len(ids) // 5)
        return {"preference": list(reversed(ids[:cut])), "explore": list(reversed(ids[cut:]))}

    monkeypatch.setattr(rec, "call_llm_json", model)
    return db, clock


def prompt_candidates(prompt):
    """【本地候选】段的 JSON 行，按出现顺序。"""
    lines = []
    for line in prompt.split("【本地候选】")[1].splitlines()[1:]:
        if not line.startswith('{"id":'):
            break
        lines.append(json.loads(line))
    return lines


def prompt_ids(prompt):
    return [candidate["id"] for candidate in prompt_candidates(prompt)]


def edit(db, sql, parameters=()):
    with sqlite3.connect(db) as con:
        con.execute(sql, parameters)


def online(item):
    return {"guid": f"online:{item['id']}", "title": item["title"], "artist": item["artist"]}


async def build(setup, **kwargs):
    db, _ = setup
    return await lr.build_llm_bundle("u1", str(db), None, online, **kwargs)


def shrink_library(db, available):
    edit(db, "UPDATE track SET is_admin_deleted = 1 WHERE id > ?", (available,))


def record_history(*tracks):
    """给账号 u1 落盘线上收听记录：是否无从判断口味、发布校验读的都是这份文件。"""
    for index, (title, artist) in enumerate(tracks):
        rec.record_online_play("u1", f"online:netease:h{index}", {"title": title, "artist": artist})


def stub_search(monkeypatch, catalog, calls=None):
    """替换线上搜索：catalog 是「歌名」→ 搜索结果；带 calls 时记录每次上游请求的时刻。"""
    loop = asyncio.get_running_loop()

    async def search(keyword, source, *args):
        if calls is not None:
            calls.append((keyword, source, loop.time()))
        title = next((name for name in catalog if keyword.endswith(" " + name)), "")
        return [dict(item) for item in catalog.get(title, [])]

    monkeypatch.setattr(lr, "_search_source", search)
    return search


def proposal(number):
    return {"title": f"Song {number}", "artist": f"Artist {number}", "reason": f"理由 {number}"}


def hit(number, source="netease"):
    """搜索结果条目，id 形态与真实音源一致：网易 netease:<id>，洛雪 lx:<平台>:<id>。"""
    identifier = f"lx:kw:{number}" if source == "lx" else f"netease:{number}"
    return {"id": identifier, "source": source, "title": f"Song {number}", "artist": f"Artist {number}",
            "cover_url": f"https://cover.invalid/{number}", "duration_s": 213.5, "ext": "flac"}


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 1, 2, 4, 5, 7, 19, 20, 21, 99, 100])
async def test_sizes_and_reader_roundtrip(setup, monkeypatch, size):
    monkeypatch.setenv("FNMUSIC_LIKED_SIZE", str(size))
    result = await build(setup)
    assert len(result["tracks"]) == size
    if size:
        assert lr.load_llm_bundle("u1", db_path=str(setup[0])) == result
        assert await lr.get_bundle("u1", str(setup[0])) == result
    else:
        assert not Path(lr._liked_path("u1")).exists()
        assert lr.load_llm_bundle("u1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [1, 3, 19, 20])
async def test_no_library_threshold_local_songs_come_first(setup, monkeypatch, available):
    """本地不够 20 首也生成：没开线上音源时歌单就是这些本地歌，模型照常调用。"""
    shrink_library(setup[0], available)
    calls = []

    async def model(client, prompt):
        calls.append(prompt)
        return {"preference": list(reversed(prompt_ids(prompt))), "explore": [], "online": []}

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await build(setup)
    assert len(result["tracks"]) == available
    assert all(track["guid"].startswith("lt") for track in result["tracks"])
    assert len(calls) == 1
    assert f"本次需要线上补足 {20 - available} 首" in calls[0]


@pytest.mark.asyncio
async def test_local_sufficient_playlist_is_all_local_and_candidates_listed_once(setup, monkeypatch):
    prompts = []

    async def model(client, prompt):
        prompts.append(prompt)
        ids = prompt_ids(prompt)
        # 点名排在候选末尾的歌：模型的取舍必须真的生效，而不是只把固定名单重新排序
        return {"preference": ids[-16:], "explore": ids[:4], "online": [proposal(1)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    searches = []
    stub_search(monkeypatch, {"Song 1": [hit(1)]}, searches)
    result = await build(setup, netease_enabled=True, verify_playable=lambda track: True)
    assert len(prompts[0].split("【本地候选】")[1].splitlines()) >= 61
    ids = prompt_ids(prompts[0])
    assert len(ids) == len(set(ids))
    assert "本次需要线上补足 0 首" in prompts[0] and "不需要线上推荐" in prompts[0]
    dimensions = Counter(track["recommendDimension"] for track in result["tracks"])
    assert dimensions == {"preference": 16, "explore": 4}
    assert len(result["tracks"]) == len({track["guid"] for track in result["tracks"]}) == 20
    assert all(track["guid"].startswith("lt") for track in result["tracks"])
    assert searches == []  # 本地够数就不去网上搜


@pytest.mark.asyncio
async def test_online_fill_is_serial_paced_cached_and_local_first(setup, monkeypatch):
    shrink_library(setup[0], 3)
    catalog = {"Song 1": [hit(1)], "Song 2": [hit(2, "lx")], "Song 3": [hit(3)], "Song 4": [hit(4)]}
    seen = []

    async def model(client, prompt):
        seen.append(prompt)
        return {"preference": prompt_ids(prompt), "explore": [], "online": [proposal(n) for n in range(1, 6)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    calls = []
    stub_search(monkeypatch, catalog, calls)
    verified = []

    def verify(track):
        verified.append((track["guid"], asyncio.get_running_loop().time()))
        return track["guid"] != "online:netease:4"

    result = await lr.build_llm_bundle(
        "u1", str(setup[0]), None, online, netease_enabled=True, lx_enabled=True,
        verify_playable=verify)
    stamps = sorted([stamp for _, _, stamp in calls] + [stamp for _, stamp in verified])
    assert all(later - earlier >= 0.02 - 1e-6 for earlier, later in zip(stamps, stamps[1:]))
    guids = [track["guid"] for track in result["tracks"]]
    assert guids[:3] == [guid for guid in guids[:3] if guid.startswith("lt")] and len(guids) == 6
    assert Counter(guid for guid, _ in verified) == {
        "online:netease:1": 1, "online:lx:kw:2": 1, "online:netease:3": 1, "online:netease:4": 1}
    assert [track["recommendReason"] for track in result["tracks"][3:]] == ["理由 1", "理由 2", "理由 3"]
    assert all(track["recommendDimension"] == "new" for track in result["tracks"][3:])
    # 同一账号 12 小时内再生成：搜到的歌复用结果不再搜索（可播校验照做）；上次没搜到的才会再搜一次
    calls.clear()
    verified.clear()
    second = await lr.build_llm_bundle(
        "u1", str(setup[0]), None, online, netease_enabled=True, lx_enabled=True,
        verify_playable=lambda track: True)
    assert [keyword for keyword, _, _ in calls] == ["Artist 5 Song 5", "Artist 5 Song 5"]
    assert [source for _, source, _ in calls] == ["netease", "lx"]  # 上次没搜到的才会再搜，网易云没有就问洛雪
    assert len(second["tracks"]) == 7
    assert f"本次需要线上补足 {20 - 3} 首" in seen[0]


@pytest.mark.asyncio
async def test_online_fill_searches_new_source_after_switch(setup, monkeypatch):
    shrink_library(setup[0], 0)
    record_history(("H", "X"))

    async def model(client, prompt):
        return {"online": [proposal(1)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    catalog = {"Song 1": [hit(1)]}
    calls = []
    stub_search(monkeypatch, catalog, calls)
    first = await build(setup, netease_enabled=True, verify_playable=lambda track: True)
    assert [track["guid"] for track in first["tracks"]] == ["online:netease:1"]
    catalog["Song 1"] = [hit(1, "lx")]
    second = await build(setup, lx_enabled=True, lx_sources=["kw"], verify_playable=lambda track: True)
    assert [source for _, source, _ in calls] == ["netease", "lx"]
    assert [track["guid"] for track in second["tracks"]] == ["online:lx:kw:1"]


@pytest.mark.asyncio
async def test_online_sources_are_asked_one_at_a_time_and_never_musicdl(setup, monkeypatch):
    shrink_library(setup[0], 0)
    record_history(("H", "X"))
    calls = []
    original = rec._search_keyword

    async def spy(keyword, musicdl, musicbox, netease_enabled, *rest):
        calls.append((keyword, musicdl, musicbox, netease_enabled, rest))
        return await original(keyword, musicdl, musicbox, netease_enabled, *rest)

    monkeypatch.setattr(rec, "_search_keyword", spy)
    transport_calls = []

    async def model(client, prompt):
        return {"preference": [], "explore": [], "online": [proposal(7)]}

    monkeypatch.setattr(rec, "call_llm_json", model)

    def handler(request):
        transport_calls.append(request.url.path)
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json={"data": [{"id": "7", "title": "Song 7", "artist": "Artist 7",
                                                       "duration": 200}]})
        return httpx.Response(200, json={"data": {"url": "https://audio.invalid/7.mp3"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://s") as client:
        result = await lr.build_llm_bundle(
            "u1", str(setup[0]), None, online, netease_client=client, lx_client=client,
            netease_enabled=True, lx_enabled=True)
    assert [track["guid"] for track in result["tracks"]] == ["online:netease:7"]
    assert all(musicdl is None for _, musicdl, _, _, _ in calls)
    assert [(musicbox is client, netease) for _, _, musicbox, netease, _ in calls] == [(True, True)]
    assert transport_calls == ["/api/v1/search", "/api/v1/song/7/url"]


@pytest.mark.asyncio
async def test_second_source_is_only_asked_when_first_returns_nothing(setup, monkeypatch):
    shrink_library(setup[0], 0)
    record_history(("H", "X"))
    calls = []
    async def first_empty(keyword, source, *args):
        calls.append((keyword, source, asyncio.get_running_loop().time()))
        if source == "netease":
            return [{"id": "netease:wrong", "source": "netease", "title": "Other", "artist": "Artist 8"}]
        return [hit(8, "lx")]

    async def empty(keyword, source, *args):
        calls.append((keyword, source, asyncio.get_running_loop().time()))
        return [] if source == "netease" else [hit(9, "lx")]

    monkeypatch.setattr(lr, "_search_source", first_empty)

    async def model(client, prompt):
        return {"preference": [], "explore": [], "online": [proposal(8), proposal(9)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    kwargs = dict(netease_enabled=True, lx_enabled=True, verify_playable=lambda track: True)
    result = await lr.build_llm_bundle("u1", str(setup[0]), None, online, **kwargs)
    assert not result["tracks"]  # 第一个源有结果但对不上歌名：不再问第二个源
    assert [source for _, source, _ in calls] == ["netease", "netease"]
    calls.clear()
    monkeypatch.setattr(lr, "_search_source", empty)
    result = await lr.build_llm_bundle("u1", str(setup[0]), None, online, **kwargs)
    assert [track["guid"] for track in result["tracks"]] == ["online:lx:kw:9"]
    assert [source for _, source, _ in calls] == ["netease", "lx", "netease", "lx"]


@pytest.mark.asyncio
async def test_online_stops_on_consecutive_misses_attempt_cap_and_budget(setup, monkeypatch):
    shrink_library(setup[0], 0)
    record_history(("H", "X"))

    async def model(client, prompt):
        return {"preference": [], "explore": [], "online": [proposal(n) for n in range(1, 31)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    kwargs = dict(netease_enabled=True, verify_playable=lambda track: True)
    calls = []
    stub_search(monkeypatch, {}, calls)
    monkeypatch.setattr(lr, "ONLINE_MAX_CONSECUTIVE_MISSES", 3)
    assert not (await lr.build_llm_bundle("u1", str(setup[0]), None, online, **kwargs))["tracks"]
    assert len(calls) == 3
    assert lr.online_attempt_cap(2) == 4 and lr.online_attempt_cap(17) == 27 and lr.online_attempt_cap(100) == 40
    monkeypatch.setenv("FNMUSIC_LIKED_SIZE", "2")
    monkeypatch.setattr(lr, "ONLINE_MAX_CONSECUTIVE_MISSES", 50)
    calls.clear()
    assert not (await lr.build_llm_bundle("u1", str(setup[0]), None, online, **kwargs))["tracks"]
    assert len(calls) == 4  # 缺 2 首：最多试 need×2 首
    calls.clear()
    monkeypatch.setattr(lr, "ONLINE_RESOLVE_BUDGET_S", 0.0)
    assert not (await lr.build_llm_bundle("u1", str(setup[0]), None, online, **kwargs))["tracks"]
    assert calls == []


@pytest.mark.asyncio
async def test_pick_result_requires_title_and_artist_match():
    exact = {"id": "n:1", "title": "海阔天空", "artist": "Beyond"}
    live = {"id": "n:2", "title": "海阔天空 (Live)", "artist": "Beyond"}
    cover = {"id": "n:3", "title": "海阔天空", "artist": "信乐团"}
    duo = {"id": "n:4", "title": "海阔天空", "artist": "Beyond / 黄家驹"}
    other = {"id": "n:5", "title": "海阔天空之光辉岁月", "artist": "Beyond"}
    assert lr._pick_result([cover, other, live, exact], "海阔天空", "Beyond")["id"] == "n:1"
    assert lr._pick_result([cover, other, live], "海阔天空", "Beyond")["id"] == "n:2"
    assert lr._pick_result([cover, other], "海阔天空", "Beyond") is None
    assert lr._pick_result([duo], "海阔天空", "黄家驹、Beyond")["id"] == "n:4"
    assert lr._pick_result([exact], "海阔天空", "")["id"] == "n:1"  # 缺歌手信息时不拦截
    assert lr._pick_result([exact], "光辉岁月", "Beyond") is None


@pytest.mark.asyncio
async def test_online_skips_songs_the_user_already_has(setup, monkeypatch):
    edit(setup[0], "UPDATE track SET is_admin_deleted = 1 WHERE id > 2")
    calls = []
    stub_search(monkeypatch, {"Song 4": [hit(4)], "Song 5": [hit(5)]}, calls)

    async def model(client, prompt):
        assert "《本地歌1》 - 歌手1" in prompt
        return {"preference": [], "explore": [], "online": [
            {"title": "本地歌1", "artist": "歌手1"},
            {"title": "My Favorite", "artist": "Online Favorite"},
            proposal(4), proposal(5)]}

    monkeypatch.setattr(rec, "call_llm_json", model)

    def builder(item):
        # 搜到的歌被构建成曲库里已有的「歌名+歌手」：同样不补
        track = online(item)
        if item["id"] == "netease:4":
            track.update(title="本地歌2", artist="歌手2")
        return track

    result = await lr.build_llm_bundle(
        "u1", str(setup[0]), None, builder, netease_enabled=True, verify_playable=lambda track: True,
        online_favorites=lambda user: [{"track": {"title": "My Favorite", "artist": "Online Favorite"}}])
    guids = [track["guid"] for track in result["tracks"]]
    assert "online:netease:5" in guids and "online:netease:4" not in guids
    assert [keyword for keyword, _, _ in calls] == ["Artist 4 Song 4", "Artist 5 Song 5"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, {}, {"preference": ["L999"]}, {"online": "bad"}, "bad",
                                     RuntimeError("down")])
async def test_model_failure_uses_local_fallback(setup, monkeypatch, failure):
    calls = []
    stub_search(monkeypatch, {"Song 1": [hit(1)]}, calls)

    async def model(*args):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await build(setup, netease_enabled=True, verify_playable=lambda track: True)
    assert len(result["tracks"]) == 20
    assert all(track["guid"].startswith("lt") for track in result["tracks"])
    assert calls == []  # 模型没给线上推荐就不去网上搜


@pytest.mark.asyncio
async def test_bad_online_candidates_are_rejected(setup, monkeypatch):
    shrink_library(setup[0], 0)
    record_history(("H", "X"))
    catalog = {f"Song {n}": [hit(n)] for n in range(1, 9)}
    catalog["Song 9"] = [{"id": "netease:9", "title": "Song 9", "artist": "Artist 9", "source": "musicdl"}]
    stub_search(monkeypatch, catalog)
    live = {"netease:2": True, "netease:4": True}
    seen = []

    async def model(client, prompt):
        return {"preference": [], "explore": [], "online": [proposal(n) for n in range(1, 10)]}

    monkeypatch.setattr(rec, "call_llm_json", model)

    def builder(item):
        if item["id"] == "netease:1":
            return {"guid": "online:musicdl:smuggled"}
        if item["id"] == "netease:3":
            raise ValueError("invalid build")
        if item["id"] == "netease:6":
            return {**online(item), "title": ""}
        return online(item)

    def verify(track):
        seen.append(track["guid"])
        live["netease:2"] = False  # 校验期间音源被停用
        return track["guid"] != "online:netease:5"

    result = await lr.build_llm_bundle(
        "u1", str(setup[0]), None, builder, netease_enabled=True, verify_playable=verify,
        source_enabled=lambda track: live.get(track["guid"].split(":", 1)[1], True))
    guids = {track["guid"] for track in result["tracks"]}
    assert guids == {"online:netease:4", "online:netease:7", "online:netease:8"}
    assert "online:netease:1" not in seen and "online:netease:3" not in seen
    assert "online:netease:6" not in seen and "online:netease:9" not in seen


@pytest.mark.asyncio
async def test_default_playable_verifier_is_used(setup, monkeypatch):
    shrink_library(setup[0], 0)
    stub_search(monkeypatch, {"Song 1": [hit(1)], "Song 2": [hit(2)]})
    client = object()
    seen = []

    async def verify(track, musicdl, musicbox, lx):
        assert musicdl is None and musicbox is client and lx is None
        seen.append(track["guid"])
        return False

    async def model(client, prompt):
        return {"preference": [], "explore": [], "online": [proposal(1), proposal(2)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    monkeypatch.setattr(rec, "verify_track_playable", verify)
    result = await lr.build_llm_bundle(
        "u1", str(setup[0]), None, online, musicbox_client=client, netease_enabled=True,
        online_history=[{"title": "H", "artist": "X", "playedAt": 99999}])
    assert seen == ["online:netease:1", "online:netease:2"]
    assert result["tracks"] == []


@pytest.mark.asyncio
async def test_profiles_include_local_history_favorites_and_optional_online(setup, monkeypatch):
    edit(setup[0], "INSERT INTO favorite_track(user_id,track_id) VALUES(1,1)")
    edit(setup[0], "INSERT INTO play_history(user_id,track_id,play_count,updated_at) VALUES(1,2,5,100000)")
    captured = []
    original = lr.build_profile

    def profile(rows, seeds, now):
        result = original(rows, seeds, now)
        captured.append(result)
        return result

    async def favorites(user):
        assert user == "u1"
        return [{"track": {"title": "Favorite", "artist": "Online Favorite"}}]

    monkeypatch.setattr(lr, "build_profile", profile)
    result = await build(setup, online_favorites=favorites,
                         online_history=[{"title": "History", "artist": "Online History", "playedAt": 99999}])
    assert {"歌手1", "歌手2", "online favorite", "online history"} <= set(captured[0]["artist"])
    assert "lt1" not in {track["guid"] for track in result["tracks"]}


@pytest.mark.asyncio
async def test_account_with_nothing_to_go_on_skips_the_model(setup, monkeypatch):
    shrink_library(setup[0], 0)
    calls = []

    async def model(*args):
        calls.append(True)
        return {"preference": [], "explore": [], "online": [proposal(1)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    searches = []
    stub_search(monkeypatch, {"Song 1": [hit(1)]}, searches)
    assert not (await build(setup, netease_enabled=True, verify_playable=lambda track: True))["tracks"]
    assert calls == [] and searches == []
    assert not lr.llm_build_due("u1", lr.liked_config_fingerprint(), setup[1][0])
    assert not lr.has_recommend_material(str(setup[0]), "u1")
    # 只有收听记录、曲库里没有可推荐的歌：照样生成，全部从线上补
    edit(setup[0], "INSERT INTO play_history(user_id,track_id,play_count,updated_at) VALUES(1,2,5,100000)")
    assert lr.has_recommend_material(str(setup[0]), "u1")
    result = await build(setup, netease_enabled=True, verify_playable=lambda track: True)
    assert [track["guid"] for track in result["tracks"]] == ["online:netease:1"]
    assert lr.load_llm_bundle("u1", db_path=str(setup[0])) == result


@pytest.mark.asyncio
async def test_persistent_first_fetch_refresh_retry_and_stale_ack(setup, monkeypatch):
    db, clock = setup
    first = await build(setup)
    fingerprint = lr.liked_config_fingerprint()
    clock[0] += 100000
    assert not lr.llm_build_due("u1", fingerprint, clock[0])  # never fetched, no refresh
    assert not lr.mark_llm_bundle_fetched("u1")
    assert lr.mark_llm_bundle_fetched("u1", first["batchId"])
    fetched = clock[0]
    clock[0] += 1799
    assert not lr.mark_llm_bundle_fetched("u1", first["batchId"])
    assert not lr.llm_build_due("u1", fingerprint, clock[0])
    clock[0] += 1
    assert lr.llm_build_due("u1", fingerprint, clock[0])
    lr.record_llm_failure("u1", clock[0], fingerprint)
    lr._LOCKS.clear()  # process memory is irrelevant to persisted deadlines
    assert not lr.llm_build_due("u1", fingerprint, clock[0] + 299)
    assert lr.llm_build_due("u1", fingerprint, clock[0] + 300)
    second = await build(setup)
    assert second["batchId"] != first["batchId"]
    assert not Path(lr._liked_state_path("u1")).exists()
    assert not lr.mark_llm_bundle_fetched("u1", first["batchId"])
    assert lr.load_llm_bundle("u1")["firstFetchedAt"] is None
    assert lr.mark_llm_bundle_fetched("u1", second["batchId"], now=0)
    assert lr.load_llm_bundle("u1")["firstFetchedAt"] == 0
    assert lr.llm_build_due("u1", fingerprint, fetched)
    assert Path(lr._liked_path("u1")).parent.name == hashlib.sha256(b"u1").hexdigest()
    assert "secret" not in Path(lr._liked_path("u1")).read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("key,value", [
    ("FNMUSIC_LLM_MODEL", "other"), ("FNMUSIC_LLM_API_KEY", "other-key"),
    ("FNMUSIC_LLM_BASE_URL", "https://other.invalid"), ("FNMUSIC_LIKED_SIZE", "7"),
    ("LX_SOURCES", "kw"), ("FNMUSIC_NETEASE_ENABLED", "true"),
    ("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "true"),
])
async def test_fingerprint_changes_invalidate_reader_and_old_retry(setup, monkeypatch, key, value):
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", json.dumps("自定义的推荐要求 {target} 首", ensure_ascii=False))
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "true")
    await build(setup)
    old = lr.liked_config_fingerprint()
    lr.record_llm_failure("u1", setup[1][0], old)
    if key != "FNMUSIC_LLM_LIKED_PROMPT_ENABLED":
        monkeypatch.setenv(key, value)
    else:
        monkeypatch.setenv(key, "false")
    assert lr.liked_config_fingerprint() != old
    assert lr.load_llm_bundle("u1") is None
    assert lr.llm_build_due("u1", lr.liked_config_fingerprint(), setup[1][0])


@pytest.mark.asyncio
async def test_custom_prompt_replaces_instructions_only(setup, monkeypatch):
    seen = []

    async def model(client, prompt):
        seen.append(prompt)
        return {"preference": prompt_ids(prompt), "explore": [], "online": []}

    monkeypatch.setattr(rec, "call_llm_json", model)
    await build(setup)
    default = seen[0]
    assert default.startswith(lr.llm_prompts.LIKED_PROMPT.splitlines()[0].format(target=20, online_need=0))
    assert "【口味画像】" in default and "【本地候选】" in default and "【输出格式】" in default
    custom = '只推老歌 {"target": 1} 首给我，线上补 {online_need} 首；未知 {foo} 保留\n第二行'
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", json.dumps(custom, ensure_ascii=False))
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "true")
    result = await build(setup)
    head, rest = seen[1].split("\n\n", 1)
    assert head == "只推老歌 {\"target\": 1} 首给我，线上补 0 首；未知 {foo} 保留\n第二行"
    # 换的只是推荐要求：其余各段与默认提示词相同（本地候选的先后顺序每次生成都可能不同，只比数量）
    default_rest = default.split("\n\n", 1)[1]
    assert rest.split("【本地候选】")[0] == default_rest.split("【本地候选】")[0]
    assert rest.split("【输出格式】")[1] == default_rest.split("【输出格式】")[1]
    assert len(prompt_candidates(seen[1])) == len(prompt_candidates(default)) > 0
    assert len(result["tracks"]) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["favorite", "deleted", "shrink", "account"])
async def test_reads_revalidate_local_rows_and_independent_threshold(setup, monkeypatch, mutation):
    monkeypatch.setenv("FNMUSIC_LIKED_SIZE", "1")
    result = await build(setup)
    guid = result["tracks"][0]["guid"]
    if mutation == "favorite":
        edit(setup[0], "INSERT INTO favorite_track(user_id,track_id) SELECT 1,id FROM track WHERE guid=?", (guid,))
    elif mutation == "deleted":
        edit(setup[0], "UPDATE audio_file SET is_physical_file_deleted=1 WHERE id=(SELECT audio_file_id FROM track WHERE guid=?)", (guid,))
    elif mutation == "shrink":
        # 曲库缩到不足 20 首不再让缓存失效：那首歌仍然有效
        edit(setup[0], "UPDATE track SET is_admin_deleted=1 WHERE guid!=? AND id>1", (guid,))
    else:
        edit(setup[0], "DELETE FROM user WHERE guid='u1'")
    if mutation == "shrink":
        assert lr.load_llm_bundle("u1", db_path=str(setup[0])) == result
        return
    assert lr.load_llm_bundle("u1", db_path=str(setup[0])) is None
    assert not Path(lr._liked_path("u1")).exists()
    if mutation == "account":
        assert not lr.llm_build_due("u1", lr.liked_config_fingerprint(), setup[1][0])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disabled", "zero", "size", "source", "model", "epoch", "invalidate",
                                    "account", "prompt"])
async def test_publication_rejects_state_changed_during_await(setup, monkeypatch, change):
    generation = [1]
    original_source = lr.current_source_fingerprint()

    async def model(*args):
        if change == "disabled":
            monkeypatch.setenv("FNMUSIC_LLM_LIKED_ENABLED", "false")
        elif change == "zero":
            monkeypatch.setenv("FNMUSIC_LIKED_SIZE", "0")
        elif change == "size":
            monkeypatch.setenv("FNMUSIC_LIKED_SIZE", "7")
        elif change == "source":
            monkeypatch.setenv("LX_SOURCES", "kw")
        elif change == "model":
            monkeypatch.setenv("FNMUSIC_LLM_MODEL", "other")
        elif change == "epoch":
            generation[0] += 1
        elif change == "invalidate":
            lr.invalidate_llm_bundles()
        elif change == "account":
            edit(setup[0], "DELETE FROM user WHERE guid='u1'")
        else:
            monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT_ENABLED", "true")
            monkeypatch.setenv("FNMUSIC_LLM_LIKED_PROMPT", json.dumps("换个要求"))
        return {"preference": ["L1"]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await build(setup, source_fingerprint=original_source,
                         publication_guard=lambda: generation[0] == 1)
    assert not result["tracks"]
    assert not Path(lr._liked_path("u1")).exists()


@pytest.mark.asyncio
async def test_app_live_source_callback_rejects_custom_fingerprint_change(setup, monkeypatch):
    live = ["initial"]

    async def model(*args):
        live[0] = "replacement"
        return {"preference": ["L1"]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    assert not (await build(setup, source_fingerprint="initial",
                            get_source_fingerprint=lambda: live[0]))["tracks"]


@pytest.mark.asyncio
async def test_local_favorited_during_model_is_replaced_not_published(setup, monkeypatch):
    chosen = []

    async def model(client, prompt):
        candidates = prompt_candidates(prompt)
        first, second = candidates[0], candidates[1]
        chosen.extend([first, second])
        edit(setup[0], "INSERT INTO favorite_track(user_id,track_id) SELECT 1,id FROM track WHERE title=?", (first["title"],))
        edit(setup[0], "UPDATE track SET title='Updated title' WHERE title=?", (second["title"],))
        return {"preference": [first["id"], second["id"], "L999", second["id"]]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await build(setup)
    assert len(result["tracks"]) == 20
    assert chosen[0]["title"] not in {t["title"] for t in result["tracks"]}
    assert result["tracks"][0]["title"] == "Updated title"


@pytest.mark.asyncio
async def test_overlapping_old_builder_cannot_replace_new_batch(setup, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = [0]

    async def model(*args):
        calls[0] += 1
        if calls[0] == 1:
            entered.set()
            await release.wait()
        return {"preference": ["L1"]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    older = asyncio.create_task(build(setup))
    await entered.wait()
    newer = await build(setup)
    release.set()
    assert not (await older)["tracks"]
    assert lr.load_llm_bundle("u1") == newer


@pytest.mark.asyncio
async def test_cancelled_builder_never_publishes(setup, monkeypatch):
    entered = asyncio.Event()

    async def model(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(rec, "call_llm_json", model)
    task = asyncio.create_task(build(setup))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not Path(lr._liked_path("u1")).exists()


@pytest.mark.asyncio
async def test_engines_never_interpret_each_others_cache(setup, monkeypatch):
    local = lr._load_or_build("u1", str(setup[0]))
    assert local["tracks"]
    assert lr.load_llm_bundle("u1") is None
    llm = await build(setup)
    assert llm["engine"] == lr._LLM_ENGINE
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_ENABLED", "false")
    rebuilt = lr._load_or_build("u1", str(setup[0]))
    assert not rebuilt.get("batchId")
    assert not rebuilt.get("configFingerprint")
    monkeypatch.setenv("FNMUSIC_LLM_LIKED_ENABLED", "true")
    assert lr.load_llm_bundle("u1") is None


@pytest.mark.asyncio
async def test_atomic_failure_keeps_previous_batch(setup, monkeypatch):
    first = await build(setup)
    original = rec.os.replace

    def fail(source, destination):
        if destination == lr._liked_path("u1"):
            raise OSError("full disk")
        return original(source, destination)

    monkeypatch.setattr(rec.os, "replace", fail)
    assert not (await build(setup))["tracks"]
    assert lr.load_llm_bundle("u1") == first
    assert not list(Path(lr._liked_path("u1")).parent.glob("*.part"))


@pytest.mark.asyncio
async def test_transient_db_error_keeps_cached_llm_batch(setup, monkeypatch):
    """瞬时 SQLite 错误（checkpoint/恢复窗口）不得删除有效 LLM 批次缓存。"""
    first = await build(setup)
    flaky = {"fail": True}
    original = lr._eligible_guids

    def unavailable(*args, **kwargs):
        if flaky["fail"]:
            raise sqlite3.OperationalError("database is locked")
        return original(*args, **kwargs)

    monkeypatch.setattr(lr, "_eligible_guids", unavailable)
    assert lr.load_llm_bundle("u1") is None
    assert Path(lr._liked_path("u1")).exists()
    assert not lr.llm_build_due("u1", lr.liked_config_fingerprint(), setup[1][0])
    flaky["fail"] = False
    assert lr.load_llm_bundle("u1") == first


@pytest.mark.asyncio
async def test_all_database_connections_are_read_only(setup, monkeypatch):
    original = sqlite3.connect
    connections = []

    def connect(path, **kwargs):
        assert path.endswith("?mode=ro") and kwargs["uri"] is True
        connections.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(lr.sqlite3, "connect", connect)
    result = await build(setup)
    assert lr.load_llm_bundle("u1") == result
    assert lr.mark_llm_bundle_fetched("u1", result["batchId"])
    assert not lr.llm_build_due("u1", lr.liked_config_fingerprint(), setup[1][0])
    assert lr.list_user_guids(str(setup[0])) == ["u1", "u2"]
    assert len(connections) >= 7


@pytest.mark.asyncio
async def test_unknown_shared_accounts_and_account_isolation(setup):
    for user in ("", "shared", "unknown"):
        assert not (await lr.build_llm_bundle(user, str(setup[0]), None, online))["tracks"]
        assert lr.load_llm_bundle(user) is None
    first = await build(setup)
    second = await lr.build_llm_bundle("u2", str(setup[0]), None, online)
    assert first["guid"] != second["guid"]
    assert lr.load_llm_bundle("u1") == first
    assert lr.load_llm_bundle("u2") == second


@pytest.mark.asyncio
async def test_batch_and_retry_survive_fresh_python_process(setup):
    result = await build(setup)
    assert lr.mark_llm_bundle_fetched("u1", result["batchId"])
    lr.record_llm_failure("u1", setup[1][0])
    script = """
import json
from proxy import localrecommend as lr
bundle = lr.load_llm_bundle('u1')
print(json.dumps({'batch': bundle['batchId'], 'first': bundle['firstFetchedAt'],
                  'retry': lr.llm_build_due('u1', lr.liked_config_fingerprint(), 100001),
                  'due': lr.llm_build_due('u1', lr.liked_config_fingerprint(), 101800)}))
"""
    output = subprocess.check_output([sys.executable, "-c", script],
                                     cwd=str(Path(__file__).resolve().parents[2]), text=True)
    state = json.loads(output)
    assert state == {"batch": result["batchId"], "first": setup[1][0], "retry": False, "due": True}


@pytest.mark.asyncio
async def test_unknown_model_ids_and_duplicates_do_not_invent_tracks(setup, monkeypatch):
    seen = []

    async def model(client, prompt):
        candidates = prompt_candidates(prompt)
        seen.append(candidates)
        chosen = candidates[-1]["id"]
        return {"preference": ["L999", chosen, chosen, {"id": chosen}, None],
                "explore": ["new:invented"], "online": [{"title": "  "}, "junk", {"title": "Song 1"}]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await build(setup)
    assert len(result["tracks"]) == len({track["guid"] for track in result["tracks"]}) == 20
    assert result["tracks"][0]["title"] == seen[0][-1]["title"]
    assert all(track["guid"].startswith("lt") for track in result["tracks"])


@pytest.mark.asyncio
async def test_quotes_in_real_candidate_metadata_are_valid_json_lines(setup, monkeypatch):
    edit(setup[0], "UPDATE track SET title=?", ('A "quoted" title\\nwith newline',))
    seen = []

    async def model(client, prompt):
        seen.append(prompt_candidates(prompt))
        return {"preference": [candidate["id"] for candidate in seen[0][:2]]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await build(setup)
    assert len(seen[0]) >= 60 and seen[0][0]["title"] == 'A "quoted" title\\nwith newline'
    assert result["tracks"]


@pytest.mark.asyncio
async def test_real_builder_preserves_canonical_metadata(setup, monkeypatch):
    from proxy.app import build_online_track

    shrink_library(setup[0], 3)
    stub_search(monkeypatch, {f"Song {n}": [hit(n)] for n in range(1, 6)})

    async def model(client, prompt):
        return {"preference": prompt_ids(prompt), "explore": [], "online": [proposal(n) for n in range(1, 6)]}

    monkeypatch.setattr(rec, "call_llm_json", model)
    result = await lr.build_llm_bundle(
        "u1", str(setup[0]), None, build_online_track, netease_enabled=True,
        verify_playable=lambda track: True)
    selected = [track for track in result["tracks"] if track["guid"].startswith("online:")]
    assert len(selected) == 5 and len(result["tracks"]) == 8
    assert all(track["album"]["coverId"] == track["guid"] and track["audioSpec"]["duration"] == 213500
               and track["cover_url"] for track in selected)


@pytest.mark.asyncio
async def test_ineligible_account_invalidates_even_stale_fingerprint_cache(setup, monkeypatch):
    await build(setup)
    lr.record_llm_failure("u1", setup[1][0])
    monkeypatch.setenv("FNMUSIC_LLM_MODEL", "replacement")
    edit(setup[0], "DELETE FROM user WHERE guid='u1'")
    assert lr.load_llm_bundle("u1") is None
    assert not Path(lr._liked_path("u1")).exists()
    assert not Path(lr._liked_state_path("u1")).exists()


@pytest.mark.asyncio
async def test_pacer_spaces_concurrent_waiters():
    monkey_interval = 0.03
    stamps = []
    loop = asyncio.get_running_loop()

    async def worker():
        await lr._pace(monkey_interval)
        stamps.append(loop.time())

    before = lr._PACER_NEXT_AT
    try:
        lr._PACER_NEXT_AT = 0.0
        await asyncio.gather(*(worker() for _ in range(4)))
    finally:
        lr._PACER_NEXT_AT = before
    assert len(stamps) == 4
    assert all(later - earlier >= monkey_interval - 1e-6 for earlier, later in zip(stamps, stamps[1:]))
