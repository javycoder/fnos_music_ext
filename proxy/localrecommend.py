"""Account-local recommendations from read-only library data."""
from __future__ import annotations

import asyncio
import hashlib
import json
import inspect
import logging
import math
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from collections import Counter
from uuid import uuid4

import httpx

try:
    from . import recommend as rec
    from . import llm_prompts
except ImportError:
    import recommend as rec
    import llm_prompts


logger = logging.getLogger("fnmusic_proxy.localrecommend")
PLAYLIST_SIZE = 20
CACHE_SECONDS = 1800
FEATURE_WEIGHTS = {"artist": .45, "genre": .20, "album": .15, "decade": .10, "language": .10}
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _features(row: dict) -> dict[str, tuple[str, ...]]:
    def split_values(value: str) -> tuple[str, ...]:
        return tuple(sorted({part.strip().casefold() for part in value.split("\x1f") if part.strip()}))

    language = rec.infer_language(row.get("title", ""), row.get("artist", ""), row.get("album", ""))
    year = row.get("year")
    try:
        decade = str(int(year) // 10 * 10) if int(year) > 0 else ""
    except (ValueError, TypeError):
        decade = ""
    album = str(row.get("album") or "").strip().casefold()
    return {
        "artist": split_values(row.get("artist_values", "")),
        "genre": split_values(row.get("genre_values", "")),
        "album": (album,) if album else (),
        "decade": (decade,) if decade else (),
        "language": (language,) if language != "未知" else (),
    }


def read_library(db_path: str, user_guid: str) -> list[dict]:
    with rec._music_db(db_path) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        user = con.execute("SELECT id FROM user WHERE guid = ?", (user_guid,)).fetchone()
        if user is None:
            raise ValueError("unknown library user")
        rows = con.execute("""
            SELECT t.guid, t.title, t.year, t.disc_no, t.track_no, t.isrc,
                   t.duration_ms, t.is_cue, t.cover_guid,
                   af.path, af.suffix, af.size, af.bitrate, af.sample_rate,
                   af.bit_depth, af.channel, af.container, af.codec,
                   al.guid AS album_guid, al.name AS album, al.release_date,
                   (SELECT GROUP_CONCAT(a.name, char(31))
                      FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                     WHERE ta.track_id = t.id) AS artist_values,
                   (SELECT GROUP_CONCAT(a.guid, '/')
                      FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                     WHERE ta.track_id = t.id) AS artist_guids,
                   (SELECT GROUP_CONCAT(g.name, char(31))
                      FROM track_genre tg JOIN genre g ON g.id = tg.genre_id
                     WHERE tg.track_id = t.id) AS genre_values,
                   ph.play_count, ph.last_played_at,
                   EXISTS(SELECT 1 FROM favorite_track ft
                           WHERE ft.track_id = t.id AND ft.user_id = ?) AS favorite,
                   (t.is_audio_file_deleted = 0 AND t.is_admin_deleted = 0
                    AND af.is_physical_file_deleted = 0) AS valid
              FROM track t
              LEFT JOIN audio_file af ON af.id = t.audio_file_id
              LEFT JOIN album al ON al.id = t.album_id
              LEFT JOIN (SELECT track_id, SUM(play_count) AS play_count,
                                MAX(updated_at) AS last_played_at
                           FROM play_history WHERE user_id = ? GROUP BY track_id) ph
                     ON ph.track_id = t.id
             ORDER BY t.guid
        """, (user["id"], user["id"])).fetchall()
        result = []
        for raw in rows:
            row = dict(raw)
            row["artist_values"] = row["artist_values"] or ""
            row["genre_values"] = row["genre_values"] or ""
            row["artist"] = row["artist_values"].replace("\x1f", "/")
            row["title"] = row["title"] or ""
            row["album"] = row["album"] or ""
            row["features"] = _features(row)
            result.append(row)
        return result


def _age_days(timestamp, now: float) -> float:
    played_at = rec._coerce_ts(timestamp)
    return max(0, (now - played_at) / 86400) if played_at else 36500


def _history_weight(play_count: int, timestamp, now: float) -> float:
    return (1 + math.log1p(min(max(play_count, 0), 50))) * (
        .35 + .65 * 2 ** (-_age_days(timestamp, now) / 30)
    )


def build_profile(rows: list[dict], online: list[dict], now: float) -> dict[str, dict[str, float]]:
    profile = {feature: Counter() for feature in FEATURE_WEIGHTS}

    def add(features: dict, weight: float) -> None:
        for feature, values in features.items():
            for value in values:
                profile[feature][value] += weight / len(values)

    for row in rows:
        count = int(row.get("play_count") or 0)
        weight = _history_weight(count, row["last_played_at"], now) if count > 0 else 0
        weight += 3 if row["favorite"] else 0
        if weight:
            add(row["features"], weight)
    for seed in online:
        row = dict(seed)
        row["artist_values"] = row.get("artist", "").replace("/", "\x1f")
        row["genre_values"] = row.get("genre", "").replace("/", "\x1f")
        add(_features(row), _history_weight(1, row.get("playedAt"), now))
    result = {}
    for feature, values in profile.items():
        if not values:
            result[feature] = {}
            continue
        max_weight = max(values.values())
        result[feature] = {
            value: (weight / max_weight if max_weight > 0 else 0.0)
            for value, weight in values.items()
        }
    return result


def score_track(row: dict, profile: dict, user_guid: str, generation: str, now: float) -> float:
    numerator = 0.0
    denominator = 0.0
    for feature, values in row["features"].items():
        if not values or not profile[feature]:
            continue
        weight = FEATURE_WEIGHTS[feature]
        numerator += weight * sum(profile[feature].get(value, 0) for value in values) / len(values)
        denominator += weight
    affinity = numerator / denominator if denominator else 0
    age = _age_days(row["last_played_at"], now)
    freshness = min(1, age / 30)
    digest = hashlib.sha256(f"{user_guid}:{row['guid']}:{generation}".encode()).digest()
    variation = int.from_bytes(digest[:8], "big") / (2 ** 64 - 1)
    score = .7 * affinity + .2 * freshness + .1 * variation
    return score * (.2 if age < 1 else .6 if age < 7 else 1)


def select_tracks(
    candidates: list[dict], profile: dict, user_guid: str, generation: str, now: float,
    limit: int = PLAYLIST_SIZE,
) -> list[dict]:
    remaining = {row["guid"]: row for row in candidates}
    scores = {guid: score_track(row, profile, user_guid, generation, now) for guid, row in remaining.items()}
    artists = Counter()
    albums = Counter()
    selected = []

    def adjusted(row: dict) -> float:
        features = row["features"]
        return (scores[row["guid"]]
                - .12 * sum(artists[value] for value in features["artist"])
                - .08 * sum(albums[value] for value in features["album"]))

    wanted = max(0, min(limit, len(remaining)))
    explore_from = max(0, wanted - max(1, int(wanted * .2)))
    for index in range(wanted):
        if index < explore_from:
            chosen = max(remaining.values(), key=lambda row: (adjusted(row), row["guid"]))
        else:
            chosen = max(remaining.values(), key=lambda row: (
                not bool(row["last_played_at"]),
                _age_days(row["last_played_at"], now),
                adjusted(row),
                row["guid"],
            ))
        del remaining[chosen["guid"]]
        artists.update(chosen["features"]["artist"])
        albums.update(chosen["features"]["album"])
        track = rec.build_local_track(chosen)
        # coverId 沿用 build_local_track 的 album_ 前缀形态（官方惯例），
        # 不再回写裸 cover_guid
        track["genres"] = list(chosen["features"]["genre"])
        track["recommendDimension"] = "explore" if index >= 16 else "preference"
        track["recommendReason"] = "发现本地曲库中少听的歌曲" if index >= 16 else "根据你的收听与收藏偏好推荐"
        selected.append(track)
    return selected


def _validate_cached_tracks(db_path: str, user_guid: str, guids: list[str]) -> bool:
    if len(guids) != PLAYLIST_SIZE or len(set(guids)) != PLAYLIST_SIZE:
        return False
    with rec._music_db(db_path) as con:
        con.execute("BEGIN")
        user = con.execute("SELECT id FROM user WHERE guid = ?", (user_guid,)).fetchone()
        if user is None:
            return False
        user_id = user[0]
        placeholders = ",".join("?" for _ in guids)
        query = f"""
            SELECT t.guid
              FROM track t
              LEFT JOIN audio_file af ON af.id = t.audio_file_id
             WHERE t.guid IN ({placeholders})
               AND t.is_audio_file_deleted = 0
               AND t.is_admin_deleted = 0
               AND af.is_physical_file_deleted = 0
               AND NOT EXISTS (
                   SELECT 1 FROM favorite_track ft
                    WHERE ft.track_id = t.id AND ft.user_id = ?
               )
        """
        rows = con.execute(query, (*guids, user_id)).fetchall()
        valid_guids = {row[0] for row in rows}
        return len(valid_guids) == PLAYLIST_SIZE and valid_guids == set(guids)


def _load_or_build(user_guid: str, db_path: str) -> dict:
    empty = rec.empty_daily_bundle(user_guid, "liked")
    if not user_guid.strip() or user_guid == "shared":
        return empty
    user_key = hashlib.sha256(user_guid.encode()).hexdigest()
    path = os.path.join(rec.recommend_cache_dir(), user_key, "liked.json")
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(path, threading.Lock())
    with lock:
        try:
            now = time.time()
            try:
                with open(path, encoding="utf-8") as cache_file:
                    cached = json.load(cache_file)
                tracks = cached.get("tracks") or []
                track_guids = [track.get("guid") for track in tracks if isinstance(track, dict) and track.get("guid")]
                if (cached.get("guid") == empty["guid"] and cached.get("user") == user_guid
                        and 0 <= now - cached.get("builtAt", 0) < CACHE_SECONDS
                        and cached.get("engine", "local") == "local"
                        and not cached.get("configFingerprint")
                        and len(tracks) == PLAYLIST_SIZE
                        and len(set(track_guids)) == PLAYLIST_SIZE):
                    if _validate_cached_tracks(db_path, user_guid, track_guids):
                        return cached
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                pass
            # 缓存缺失/过期/有曲目失效走全量重建路径
            # 已知可接受取舍：曲库总量骤降到 20 以下但缓存 20 首仍有效时继续供缓存
            rows = read_library(db_path, user_guid)
            candidates = [row for row in rows if row["valid"] and not row["favorite"] and row["guid"]]
            if len(candidates) < PLAYLIST_SIZE:
                return empty
            profile = build_profile(rows, rec.seeds_from_online_history(user_guid), now)
            tracks = select_tracks(candidates, profile, user_guid, uuid4().hex, now, PLAYLIST_SIZE)
            bundle = {
                **empty, "tracks": tracks, "builtAt": now, "user": user_guid,
                "playlist": rec.build_playlist_record(
                    empty["guid"], "猜你喜欢", empty["guid"], len(tracks), int(now),
                ),
            }
            rec._atomic_write_json(path, bundle)
            return bundle
        except Exception as error:
            logger.warning("local recommendations unavailable: %s", error)
            return empty


# Persisted LLM batches are explicitly distinct from the fixed-size local engine.
_LLM_ENGINE = "llm-liked-v2"
_GENERATION = 0
_BUILD_TOKENS: dict[str, str] = {}

# 线上补歌的搜索节流。逐首串行，相邻两次上游请求（搜索、可播校验都算）至少间隔
# ONLINE_SEARCH_INTERVAL_S；连续搜不到多半是被限流，连续 ONLINE_MAX_CONSECUTIVE_MISSES
# 首就停；单次构建补歌总时长不超过 ONLINE_RESOLVE_BUDGET_S。
ONLINE_SEARCH_INTERVAL_S = 1.5
ONLINE_MAX_CONSECUTIVE_MISSES = 5
ONLINE_RESOLVE_BUDGET_S = 120.0
# 同一账号 12 小时内搜过的歌（歌名+歌手）复用结果，不重复搜索。
ONLINE_CACHE_SECONDS = 12 * 3600
ONLINE_CACHE_LIMIT = 500
_ONLINE_REASON = "根据你的口味从网上找到的歌"
_ONLINE_REASONS = {"preference": "根据你的常听口味筛选", "explore": "拓展你的听歌边界"}
_ARTIST_SEPARATOR = re.compile(r"\s*[/、,，&＆;；|]\s*")
_PACER: tuple[object, object] | None = None
_PACER_NEXT_AT = 0.0


def online_attempt_cap(need: int) -> int:
    """一次构建最多搜多少首：缺得越多备选越多，但封顶 40。"""
    return min(need * 2, need + 10, 40) if need > 0 else 0


async def _pace(interval: float) -> None:
    """进程级节流：持有者睡到下一个可用时刻再放行，后来者排在它后面。

    多个账号排队构建时共用这一条队列，上游不会同时收到两路请求。"""
    global _PACER, _PACER_NEXT_AT
    loop = asyncio.get_running_loop()
    if _PACER is None or _PACER[0] is not loop:
        _PACER = (loop, asyncio.Lock())
    async with _PACER[1]:
        delay = _PACER_NEXT_AT - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        _PACER_NEXT_AT = time.monotonic() + max(0.0, interval)


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).casefold()


def _artist_tokens(artist: str) -> set[str]:
    return {token.strip() for token in _ARTIST_SEPARATOR.split(str(artist or "").casefold()) if token.strip()}


def _same_artist(left: str, right: str) -> bool:
    """两串歌手有交集即视为同一歌手：顺序、分隔符、合作歌手数量都可能不同。缺歌手时不拦截。"""
    tokens_left, tokens_right = _artist_tokens(left), _artist_tokens(right)
    if not tokens_left or not tokens_right:
        return True
    if tokens_left & tokens_right:
        return True
    return any(one in other or other in one for one in tokens_left for other in tokens_right)


class _OwnedSongs:
    """曲库里已有的歌与在线收藏，按歌名索引，用来排除「推荐了用户已有的歌」。"""

    def __init__(self) -> None:
        self._by_title: dict[str, list[str]] = {}

    def add(self, title: str, artist: str) -> None:
        key = _squash(title)
        if key:
            self._by_title.setdefault(key, []).append(str(artist or ""))

    def __call__(self, title: str, artist: str) -> bool:
        return any(_same_artist(artist, owned) for owned in self._by_title.get(_squash(title), ()))


async def get_bundle(user_guid: str, db_path: str) -> dict:
    if rec.llm_liked_enabled() and rec.llm_liked_size() == 0:
        return rec.empty_daily_bundle(user_guid, "liked")
    if not rec.llm_liked_enabled():
        return await asyncio.to_thread(_load_or_build, user_guid, db_path)
    return (await asyncio.to_thread(load_llm_bundle, user_guid, db_path=db_path)
            or rec.empty_daily_bundle(user_guid, "liked"))


def _liked_path(user_guid: str) -> str:
    return os.path.join(rec.recommend_cache_dir(), hashlib.sha256(user_guid.encode()).hexdigest(), "liked.json")


def _liked_state_path(user_guid: str) -> str:
    return _liked_path(user_guid) + ".state"


def _lock_for(path: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path, threading.Lock())


def _account(user_guid: str) -> bool:
    return bool(user_guid.strip() and user_guid != "shared")


def list_user_guids(db_path: str) -> list[str]:
    try:
        with rec._music_db(db_path) as con:
            return [str(row[0]) for row in con.execute("SELECT guid FROM user ORDER BY id")
                    if row[0] and _account(str(row[0]))]
    except sqlite3.Error as error:
        logger.warning("liked user discovery failed: %s", error)
        return []


def current_source_fingerprint(conf: dict | None = None) -> str:
    """Same normalized material for app CONF and default environment-only readers."""
    fields = {
        "musicdl_enabled": ("FNMUSIC_MUSICDL_ENABLED", False),
        "netease_enabled": ("FNMUSIC_NETEASE_ENABLED", False),
        "lx_enabled": ("FNMUSIC_LX_ENABLED", False),
        "online_sources": ("FNMUSIC_ONLINE_SOURCES", "KuwoMusicClient,MiguMusicClient"),
        "lx_sources": ("LX_SOURCES", ""),
        "lx_source_url": ("LX_SOURCE_URL", ""),
        "lx_source_list": ("LX_SOURCE_LIST", "[]"),
    }
    aliases = {"kugou": "kg", "kuwo": "kw", "netease": "wy", "163": "wy",
               "migu": "mg", "qq": "tx", "tencent": "tx"}
    material = {}
    for key, (env, default) in fields.items():
        value = conf.get(key, default) if conf is not None else os.environ.get(env, default)
        if isinstance(default, bool):
            value = value is True or str(value).strip().lower() in ("true", "1", "yes")
        elif key in ("online_sources", "lx_sources"):
            parts = value if isinstance(value, list) else str(value).split(",")
            value = sorted({str(part).strip() for part in parts if str(part).strip()})
            if key == "lx_sources":
                value = sorted({aliases.get(part.lower(), part.lower()) for part in value}
                               & {"kg", "kw", "wy", "mg", "tx"})
        elif key == "lx_source_list":
            try:
                value = json.loads(value) if isinstance(value, str) else value
            except (ValueError, TypeError):
                value = str(value)
        else:
            value = str(value).strip()
        material[key] = value
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def liked_config_fingerprint(source_fingerprint: str | None = None) -> str:
    material = json.dumps({
        "engine": _LLM_ENGINE, "enabled": rec.llm_liked_enabled(), "base": rec.llm_base_url(),
        "key": hashlib.sha256(rec.llm_api_key().encode()).hexdigest(),
        "model": rec.llm_model(), "size": rec.llm_liked_size(),
        "prompt": llm_prompts.active_fingerprint_material()["liked"],
        "source": current_source_fingerprint() if source_fingerprint is None else source_fingerprint,
    }, sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _unlink(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _eligible_guids(db_path: str, user_guid: str) -> set[str]:
    """Read-only snapshot: account existence and currently recommendable local guids."""
    with rec._music_db(db_path) as con:
        con.execute("BEGIN")
        user = con.execute("SELECT id FROM user WHERE guid = ?", (user_guid,)).fetchone()
        if user is None or not _account(user_guid):
            return set()
        return {str(row[0]) for row in con.execute("""
            SELECT t.guid FROM track t JOIN audio_file af ON af.id = t.audio_file_id
             WHERE t.guid IS NOT NULL AND t.guid != ''
               AND t.is_audio_file_deleted = 0 AND t.is_admin_deleted = 0
               AND af.is_physical_file_deleted = 0
               AND NOT EXISTS (SELECT 1 FROM favorite_track ft
                                WHERE ft.track_id = t.id AND ft.user_id = ?)
        """, (user[0],))}


def has_recommend_material(db_path: str, user_guid: str) -> bool:
    """账号存在，且曲库里有可推荐的本地歌，或有任何收听/收藏记录。

    生成猜你喜欢只看这一条，不再要求本地未收藏歌曲满多少首：什么都没有的账号
    无从判断口味，也不值得调用模型；本地不够的名额由线上歌曲补足。"""
    if not _account(user_guid):
        return False
    with rec._music_db(db_path) as con:
        con.execute("BEGIN")
        user = con.execute("SELECT id FROM user WHERE guid = ?", (user_guid,)).fetchone()
        if user is None:
            return False
        if con.execute("""
            SELECT 1 FROM track t JOIN audio_file af ON af.id = t.audio_file_id
             WHERE t.guid IS NOT NULL AND t.guid != ''
               AND t.is_audio_file_deleted = 0 AND t.is_admin_deleted = 0
               AND af.is_physical_file_deleted = 0
               AND NOT EXISTS (SELECT 1 FROM favorite_track ft
                                WHERE ft.track_id = t.id AND ft.user_id = ?)
             LIMIT 1
        """, (user[0],)).fetchone():
            return True
        if con.execute("SELECT 1 FROM play_history WHERE user_id = ? LIMIT 1", (user[0],)).fetchone():
            return True
        if con.execute("SELECT 1 FROM favorite_track WHERE user_id = ? LIMIT 1", (user[0],)).fetchone():
            return True
    return bool(rec.seeds_from_online_history(user_guid))


def _valid_batch(cached: dict | None, user_guid: str, fingerprint: str, db_path: str, *,
                 material: bool | None = None) -> bool:
    if (not cached or cached.get("engine") != _LLM_ENGINE
            or cached.get("user") != user_guid or not cached.get("batchId")
            or cached.get("guid") != rec.empty_daily_bundle(user_guid, "liked")["guid"]
            or cached.get("configFingerprint") != fingerprint):
        return False
    tracks = cached.get("tracks")
    if not isinstance(tracks, list) or not tracks or len(tracks) > rec.llm_liked_size():
        return False
    if material is None:
        material = has_recommend_material(db_path, user_guid)
    if not material:
        return False
    eligible = _eligible_guids(db_path, user_guid)
    ids, identities = set(), set()
    for track in tracks:
        if not isinstance(track, dict):
            return False
        guid = str(track.get("guid") or "")
        key = rec.identity_key(str(track.get("title") or ""), str(track.get("artist") or ""))
        if not guid or guid in ids or (key != ("", "") and key in identities):
            return False
        if guid.startswith("online:"):
            if not guid.startswith(("online:netease:", "online:lx:")):
                return False
        elif guid not in eligible:
            return False
        ids.add(guid)
        identities.add(key)
    return True


def load_llm_bundle(user_guid: str, source_fingerprint: str | None = None, *,
                    db_path: str | None = None) -> dict | None:
    """Validate arbitrary LLM batch lengths, never the local engine's fixed 20.

    Any account with something to go on (local songs, listens or favorites) qualifies;
    whatever the local library cannot cover is filled from online."""
    if not _account(user_guid) or not rec.llm_liked_enabled() or rec.llm_liked_size() == 0:
        return None
    path = _liked_path(user_guid)
    with _lock_for(path):
        cached = _read_json(path)
        fingerprint = liked_config_fingerprint(source_fingerprint)
        try:
            material = has_recommend_material(db_path or rec.music_db_path(), user_guid)
            if not material:
                if cached and cached.get("engine") == _LLM_ENGINE:
                    _unlink(path)
                _unlink(_liked_state_path(user_guid))
                return None
            if _valid_batch(cached, user_guid, fingerprint, db_path or rec.music_db_path(),
                            material=material):
                return cached
        except sqlite3.Error:
            # 瞬时库读失败（checkpoint/恢复窗口）：保留缓存，待库恢复后再校验。
            return None
        except (ValueError, TypeError):
            if cached and cached.get("engine") == _LLM_ENGINE:
                _unlink(path)
            return None
        # Never erase a newer configuration's batch or the other engine's cache.
        if cached and cached.get("engine") == _LLM_ENGINE and cached.get("configFingerprint") == fingerprint:
            _unlink(path)
        return None


def mark_llm_bundle_fetched(user_guid: str, batch_id: str | None = None, *,
                            source_fingerprint: str | None = None, db_path: str | None = None,
                            now: float | None = None) -> bool:
    """Pass the response's batchId; absent IDs deliberately acknowledge nothing."""
    if not batch_id or not _account(user_guid) or not rec.llm_liked_enabled() or rec.llm_liked_size() == 0:
        return False
    path = _liked_path(user_guid)
    with _lock_for(path):
        cached = _read_json(path)
        try:
            if (not _valid_batch(cached, user_guid, liked_config_fingerprint(source_fingerprint),
                                 db_path or rec.music_db_path())
                    or cached.get("batchId") != batch_id or cached.get("firstFetchedAt") is not None):
                return False
        except (sqlite3.Error, ValueError, TypeError):
            return False
        cached["firstFetchedAt"] = time.time() if now is None else now
        return rec._atomic_write_json(path, cached)


def llm_build_due(user_guid: str, fingerprint: str, now: float, *, db_path: str | None = None) -> bool:
    if not _account(user_guid) or not rec.llm_liked_enabled() or rec.llm_liked_size() == 0:
        return False
    path = _liked_path(user_guid)
    with _lock_for(path):
        cached = _read_json(path)
        try:
            material = has_recommend_material(db_path or rec.music_db_path(), user_guid)
            if not material:
                if cached and cached.get("engine") == _LLM_ENGINE:
                    _unlink(path)
                _unlink(_liked_state_path(user_guid))
                return False
            valid = _valid_batch(cached, user_guid, fingerprint, db_path or rec.music_db_path(),
                                 material=material)
        except sqlite3.Error:
            # 瞬时库读失败：保留缓存，不触发重建，待库恢复后再校验。
            return False
        except (ValueError, TypeError):
            if cached and cached.get("engine") == _LLM_ENGINE:
                _unlink(path)
            return False
        state = _read_json(_liked_state_path(user_guid)) or {}
        try:
            if state.get("configFingerprint") == fingerprint and float(state.get("nextRetryAt", 0)) > now:
                return False
            if not valid:
                return True
            first = cached.get("firstFetchedAt")
            return first is not None and now - float(first) >= rec.llm_liked_refresh_hours() * 3600
        except (ValueError, TypeError):
            return True


def record_llm_failure(user_guid: str, now: float, fingerprint: str | None = None, *,
                       batch_id: str | None = None) -> None:
    if not _account(user_guid) or not rec.llm_liked_enabled() or rec.llm_liked_size() == 0:
        return
    path = _liked_path(user_guid)
    with _lock_for(path):
        cached = _read_json(path) or {}
        if batch_id is not None and cached.get("batchId") != batch_id:
            return
        rec._atomic_write_json(_liked_state_path(user_guid), {
            "configFingerprint": fingerprint or liked_config_fingerprint(),
            "failedAt": now, "nextRetryAt": now + 300,
        })


def invalidate_llm_bundles() -> int:
    global _GENERATION
    with _LOCKS_GUARD:
        _GENERATION += 1
        _BUILD_TOKENS.clear()
    removed = 0
    root = Path(rec.recommend_cache_dir())
    try:
        for folder in root.iterdir() if root.exists() else []:
            if not folder.is_dir():
                continue
            path = str(folder / "liked.json")
            with _lock_for(path):
                cached = _read_json(path)
                if cached and (cached.get("engine") == _LLM_ENGINE or cached.get("configFingerprint")):
                    _unlink(path)
                    removed += 1
                _unlink(path + ".state")
    except OSError as error:
        logger.warning("liked cache invalidation failed: %s", error)
    return removed


def clear_llm_failure_state() -> int:
    """只清理失败重试冷却状态文件（liked.json.state），保留已生成成功的批次。"""
    cleared = 0
    root = Path(rec.recommend_cache_dir())
    try:
        for folder in root.iterdir() if root.exists() else []:
            if not folder.is_dir():
                continue
            path = str(folder / "liked.json")
            state_path = path + ".state"
            with _lock_for(path):
                if os.path.exists(state_path):
                    _unlink(state_path)
                    cleared += 1
    except OSError as error:
        logger.warning("liked failure state cleanup failed: %s", error)
    return cleared


async def _await_value(value):
    return await value if inspect.isawaitable(value) else value


def _local_track(row: dict) -> dict:
    # coverId 沿用 build_local_track 的 album_ 前缀形态（官方惯例）
    return {**rec.build_local_track(row), "genres": list(row["features"]["genre"])}


def _parse_selection(payload: object, local_ids: dict[str, dict], *, online_cap: int) -> dict:
    """宽松解析模型输出：认识的本地编号才收，线上推荐只要有歌名；其余一律当没给。"""
    def _ids(items) -> list[str]:
        out: list[str] = []
        for item in items if isinstance(items, list) else []:
            identifier = (item if isinstance(item, str)
                          else str(item.get("id") or "") if isinstance(item, dict) else "").strip()
            if identifier in local_ids and identifier not in out:
                out.append(identifier)
        return out

    result: dict = {"preference": [], "explore": [], "online": []}
    if isinstance(payload, list):
        result["preference"] = _ids(payload)  # 只回了编号数组：全部当作偏好
        return result
    if not isinstance(payload, dict):
        return result
    result["preference"] = _ids(payload.get("preference"))
    result["explore"] = [identifier for identifier in _ids(payload.get("explore"))
                         if identifier not in result["preference"]]
    for item in payload.get("online") if isinstance(payload.get("online"), list) else []:
        if not isinstance(item, dict) or len(result["online"]) >= online_cap:
            continue
        title = str(item.get("title") or "").strip()
        if title:
            result["online"].append({
                "title": title[:200], "artist": str(item.get("artist") or "").strip()[:200],
                "reason": re.sub(r"[\x00-\x1f\x7f]+", " ", str(item.get("reason") or "")).strip()[:80],
            })
    return result


def _online_cache_path(user_guid: str) -> str:
    return _liked_path(user_guid) + ".online"


def _cache_key(title: str, artist: str) -> str:
    return f"{_squash(title)}\x1f{str(artist or '').casefold()}"


def _load_online_cache(path: str) -> dict[str, dict]:
    payload = _read_json(path)
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, dict):
        return {}
    now = time.time()
    out: dict[str, dict] = {}
    for key, entry in entries.items():
        try:
            fresh = isinstance(entry, dict) and isinstance(entry.get("item"), dict) and (
                0 <= now - float(entry.get("at") or 0) < ONLINE_CACHE_SECONDS)
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            out[str(key)] = entry
    return out


def _save_online_cache(path: str, entries: dict[str, dict]) -> None:
    def newest(pair) -> float:
        try:
            return float(pair[1].get("at") or 0)
        except (AttributeError, TypeError, ValueError):
            return 0.0
    keep = sorted(entries.items(), key=newest, reverse=True)[:ONLINE_CACHE_LIMIT]
    rec._atomic_write_json(path, {"entries": dict(keep)})


def _pick_result(items: list[dict], title: str, artist: str) -> dict | None:
    """搜索结果里挑出这首歌：歌名必须一致，歌手要对得上。精确歌名优先，其次带后缀的版本。"""
    want = _squash(title)

    def rank(item: dict) -> tuple:
        got = _squash(item.get("title") or item.get("name") or "")
        exact = got == want
        variant = (got.startswith(want) and len(got) > len(want)
                   and got[len(want)] in "(（-—[【")
        return (exact or variant, exact, _same_artist(item.get("artist") or "", artist),
                rec._match_score(item, title, artist))

    for item in sorted((item for item in items if isinstance(item, dict)), key=rank, reverse=True):
        matched = rank(item)
        if matched[0] and matched[2]:
            return item
    return None


async def _search_source(keyword: str, source: str, netease_client, netease_enabled: bool,
                         lx_client, lx_enabled: bool, lx_sources: list[str] | None) -> list[dict]:
    """一次只问一个源（沿用 recommend 的搜索与归一化），不并发打到各音源。"""
    if source == "netease":
        return await rec._search_keyword(keyword, None, netease_client, bool(netease_enabled),
                                         None, False, None, netease_client)
    return await rec._search_keyword(keyword, None, None, False, lx_client, bool(lx_enabled),
                                     lx_sources, None)


async def _resolve_online(
    proposals: list[dict], need: int, *, user_guid: str, netease_client, netease_enabled: bool,
    lx_client, lx_enabled: bool, lx_sources: list[str] | None, build_track, verify_playable,
    allowed, owned: _OwnedSongs, current, source_fingerprint: str,
) -> list[dict]:
    """把模型凭自身知识给出的歌，逐首搜成可播的在线 Track。

    - 严格串行；相邻两次上游请求（搜索、可播校验）至少间隔 ONLINE_SEARCH_INTERVAL_S，
      节流是进程级的，多个账号排队构建也不会叠成突发请求。
    - 补够即停；连续 ONLINE_MAX_CONSECUTIVE_MISSES 首搜不到（多半是被限流）即停；
      总时长不超过 ONLINE_RESOLVE_BUDGET_S，尝试次数不超过 online_attempt_cap(need)。
    - 只搜网易云与洛雪；同一账号、同一音源配置下，12 小时内搜过的歌复用结果。
    - 歌名与歌手都要对得上，曲库里已有的歌不补，入列前做可播校验。
    """
    resolved: list[dict] = []
    # 与 build_llm_bundle.allowed 同一口径：音源启用，且有客户端或调用方自带可播校验
    sources = [source for source, enabled, client in (
        ("netease", netease_enabled, netease_client), ("lx", lx_enabled, lx_client))
        if enabled and (client is not None or verify_playable is not None)]
    if need <= 0 or not proposals or not sources:
        return resolved
    interval = ONLINE_SEARCH_INTERVAL_S
    budget = ONLINE_RESOLVE_BUDGET_S
    cap = online_attempt_cap(need)
    cache_path = _online_cache_path(user_guid)
    cache = _load_online_cache(cache_path)
    # 切换音源、洛雪脚本或子平台后，同名歌曲需要用新配置重新搜索。
    scope = [source_fingerprint, sources, sorted(lx_sources) if lx_sources is not None else None]
    cache_scope = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    cache_changed = False
    started = time.monotonic()
    attempted = misses = 0
    seen: set[str] = set()

    def register_miss() -> bool:
        """记一次落空；连续落空到了上限就返回 True，调用方据此收工。"""
        nonlocal misses
        misses += 1
        return misses >= ONLINE_MAX_CONSECUTIVE_MISSES

    for proposal in proposals:
        if len(resolved) >= need or not current() or time.monotonic() - started >= budget:
            break
        title = str(proposal.get("title") or "").strip()
        artist = str(proposal.get("artist") or "").strip()
        key = f"{cache_scope}:{_cache_key(title, artist)}"
        if not title or key in seen or owned(title, artist):
            continue  # 曲库里已有的歌不补
        seen.add(key)
        cached = cache.get(key)
        item = cached["item"] if cached is not None else None
        if cached is None:
            if attempted >= cap:
                break
            keyword = f"{artist} {title}".strip()
            for index, source in enumerate(sources):
                await _pace(interval)
                items = await _search_source(keyword, source, netease_client, netease_enabled,
                                             lx_client, lx_enabled, lx_sources) or []
                item = _pick_result(items, title, artist)
                # 第一个源有结果但对不上歌名就不再问第二个源：多半是这首歌搜不到
                if item is not None or (index == 0 and items):
                    break
            attempted += 1
            if item is None:
                if register_miss():
                    break
                continue
        try:
            built = await _await_value(build_track(dict(item)))
        except Exception as error:  # 单首构建失败只跳过这一首
            logger.info("[llm] liked_online_build_failed user=%s title=%s exc=%s",
                        user_guid, title, type(error).__name__)
            built = None
        track = {**item, **built} if isinstance(built, dict) else {}
        if (not str(track.get("guid") or "").startswith("online:") or not allowed(track)
                or not str(track.get("title") or "").strip()
                or owned(track.get("title") or "", track.get("artist") or "")):
            if register_miss():
                break
            continue
        # 搜索结果记下来：之后 12 小时内再遇到这首歌就不用再搜（可播校验每次照做）
        if cached is None:
            cache[key] = {"at": time.time(), "item": item}
            cache_changed = True
        # 可播校验同样是一次上游请求，照样过节流
        await _pace(interval)
        if verify_playable is not None:
            playable = bool(await _await_value(verify_playable(track)))
        else:
            playable = bool(await rec.verify_track_playable(track, None, netease_client, lx_client))
        if not playable or not current():
            if register_miss():
                break
            continue
        if not allowed(track):  # 校验期间音源可能被停用
            continue
        misses = 0
        resolved.append({**track, "recommendDimension": "new",
                         "recommendReason": proposal.get("reason") or _ONLINE_REASON})
    if cache_changed and current():
        _save_online_cache(cache_path, cache)
    logger.info(
        "[llm] liked_online_done user=%s found=%d attempted=%d misses=%d elapsed_ms=%d",
        user_guid, len(resolved), attempted, misses,
        max(0, int((time.monotonic() - started) * 1000)),
    )
    return resolved


async def build_llm_bundle(
    user_guid: str, db_path: str, llm_http: httpx.AsyncClient, build_track,
    musicbox_client=None, netease_enabled: bool = False,
    lx_client=None, lx_enabled: bool = False, lx_sources: list[str] | None = None,
    source_fingerprint: str | None = None, *, publication_guard=None,
    get_source_fingerprint=None, source_enabled=None, verify_playable=None,
    online_favorites=None, online_history: list[dict] | None = None,
    netease_client=None,
) -> dict:
    """Build privately, then publish under the account lock without an intervening await.

    Local songs come first and fill as many slots as the library can cover; the model
    proposes online songs for the rest from its own knowledge, and those are searched
    one at a time under the process-wide throttle (_resolve_online).

    publication_guard() synchronously checks the app's captured generation epoch/task.
    get_source_fingerprint() returns the live source fingerprint synchronously.
    source_enabled(track) is synchronous; verify_playable(track) and
    online_favorites(user_guid) may be sync or async. No app globals are imported.
    Internal generation/tokens also reject invalidated and overlapping builders.
    """
    active_netease = netease_client if netease_client is not None else musicbox_client
    empty = rec.empty_daily_bundle(user_guid, "liked")
    target = rec.llm_liked_size()
    if not _account(user_guid) or not rec.llm_liked_enabled() or target == 0:
        return empty
    path = _liked_path(user_guid)
    token = uuid4().hex
    with _lock_for(path):
        epoch = _GENERATION
        _BUILD_TOKENS[path] = token
    source_reader = get_source_fingerprint or current_source_fingerprint
    source_at_start = source_reader() if source_fingerprint is None else source_fingerprint
    env_at_start = current_source_fingerprint()
    fingerprint = liked_config_fingerprint(source_at_start)

    def current() -> bool:
        return (rec.llm_liked_enabled() and rec.llm_liked_size() == target and target > 0
                and epoch == _GENERATION and _BUILD_TOKENS.get(path) == token
                and current_source_fingerprint() == env_at_start
                and (get_source_fingerprint is None or source_reader() == source_at_start)
                and liked_config_fingerprint(source_at_start) == fingerprint
                and (publication_guard is None or publication_guard() is True))

    try:
        rows = await asyncio.to_thread(read_library, db_path, user_guid)
    except (sqlite3.Error, ValueError) as error:
        logger.warning("liked library unavailable: %s", error)
        rows = []
    eligible = {row["guid"]: row for row in rows if row["valid"] and not row["favorite"] and row["guid"]}

    def discard_ineligible() -> None:
        with _lock_for(path):
            if current():
                cached = _read_json(path)
                if cached and cached.get("engine") == _LLM_ENGINE:
                    _unlink(path)
                _unlink(_liked_state_path(user_guid))

    history = rec.seeds_from_online_history(user_guid) if online_history is None else online_history
    favorites = []
    if online_favorites is not None:
        try:
            favorites = await _await_value(online_favorites(user_guid)) or []
        except Exception as error:
            logger.warning("liked online favorites unavailable: %s", error)
    seeds = list(history)
    for item in favorites:
        if isinstance(item, dict):
            track = item.get("track") if isinstance(item.get("track"), dict) else item
            seeds.extend([dict(track, playedAt=time.time())] * 3)
    now = time.time()
    profile = build_profile(rows, seeds, now)
    if not eligible and not any(profile.values()):
        # 曲库里没有可推荐的歌，也没有任何收听/收藏记录：无从判断口味，不调用模型
        discard_ineligible()
        return empty
    generation = uuid4().hex
    ranked = sorted(eligible.values(), key=lambda row: (
        score_track(row, profile, user_guid, generation, now), row["guid"]), reverse=True)
    explore = sorted(eligible.values(), key=lambda row: (
        not bool(row["last_played_at"]), _age_days(row["last_played_at"], now),
        -score_track(row, profile, user_guid, generation, now), row["guid"]), reverse=True)
    # 本地候选每首只列一次：按口味打分取前若干，再补上少听的歌；编号从 L1 起，省 token
    pool_size = min(300, max(60, target * 3))
    pool = list(ranked[:pool_size])
    pooled = {row["guid"] for row in pool}
    for row in explore:
        if len(pool) >= pool_size + target:
            break
        if row["guid"] not in pooled:
            pool.append(row)
            pooled.add(row["guid"])
    local_ids = {f"L{index}": row for index, row in enumerate(pool, 1)}
    ranked_ids = list(local_ids)
    explore_rank = {row["guid"]: index for index, row in enumerate(explore)}
    explore_ids = sorted(local_ids, key=lambda identifier: explore_rank.get(
        local_ids[identifier]["guid"], len(explore)))
    local_total = min(len(pool), target)
    explore_quota = local_total // 5
    preference_quota = local_total - explore_quota
    online_need = target - local_total
    proposals_cap = online_attempt_cap(online_need)
    owned = _OwnedSongs()
    for row in rows:
        owned.add(row["title"], row["artist"])
    owned_lines: list[str] = []
    for item in favorites:
        if isinstance(item, dict):
            title, artist = rec._item_title_artist(item)
            owned.add(title, artist)
            owned_lines.append(f"《{title}》 - {artist or '未知'}")
    for row in sorted(rows, key=lambda row: -int(row.get("play_count") or 0)):
        owned_lines.append(f"《{row['title']}》 - {row['artist'] or '未知'}")
    # 已有的歌可能很多：只带前面这些（收藏在前、常听的在后），免得提示词过长
    owned_block = "\n".join(list(dict.fromkeys(owned_lines))[:120]) or "（无）"
    recent_lines: list[str] = []
    for seed in sorted(seeds, key=lambda seed: int(seed.get("playedAt") or 0), reverse=True):
        line = f"《{seed.get('title') or ''}》 - {seed.get('artist') or '未知'}"
        if seed.get("title") and line not in recent_lines:
            recent_lines.append(line)
    instruction, _ = llm_prompts.liked_instruction(target, online_need)
    prompt = instruction + "\n\n"
    prompt += f"【线上补足要求】\n本地候选只能覆盖 {local_total} 首，本次需要线上补足 {online_need} 首。"
    if online_need > 0:
        prompt += (f"请凭你自己的音乐知识给出最多 {proposals_cap} 首备选：按用户的歌手、曲风、年代、语种等口味挑选，"
                   "优先选知名、网上容易搜到发行版的歌，不要与本地候选、曲库里已有的歌重复。\n")
    else:
        prompt += "不需要线上推荐，online 返回空数组。\n"
    prompt += f"【口味画像】{json.dumps(profile, ensure_ascii=False)[:6000]}\n"
    prompt += f"【曲库里已有的歌】\n{owned_block}\n"
    prompt += "【最近常听】\n" + ("\n".join(recent_lines[:30]) if recent_lines else "（无）") + "\n"
    prompt += "【本地候选】每行一首：\n" + "\n".join(json.dumps({
        "id": identifier, "title": row["title"], "artist": row["artist"],
        "genre": "/".join(row["features"]["genre"]), "year": row.get("year") or "",
        "plays": int(row.get("play_count") or 0),
    }, ensure_ascii=False) for identifier, row in local_ids.items()) + "\n"
    prompt += ('【输出格式】只输出一个 JSON 对象：{"preference":[候选编号,...],"explore":[候选编号,...],'
               '"online":[{"title":"歌名","artist":"歌手","reason":"推荐理由"}]}。'
               f"preference 与 explore 都从候选编号里选、不重复，合计不超过 {local_total} 首"
               f"（preference 约 {preference_quota} 首，explore 约 {explore_quota} 首留给少听的本地歌）。")
    started = time.monotonic()
    logger.info(
        "[llm] liked_build_start user=%s target=%d local=%d online_need=%d pref=%d explore=%d prompt_chars=%d",
        user_guid, target, local_total, online_need, preference_quota, explore_quota, len(prompt),
    )
    try:
        selections = _parse_selection(
            await rec.call_llm_json(llm_http, prompt), local_ids, online_cap=proposals_cap)
    except Exception as error:
        reason = getattr(error, "reason", type(error).__name__)
        code = getattr(error, "code", "")
        elapsed_ms = int(getattr(error, "elapsed_ms", 0) or max(0, int((time.monotonic() - started) * 1000)))
        detail = rec._redact_text(getattr(error, "detail", str(error)), 240)
        logger.warning(
            "[llm] liked_model_failed user=%s reason=%s code=%s elapsed_ms=%d detail=%s; using local fallback",
            user_guid, reason, code or "-", elapsed_ms, detail or "-",
        )
        selections = {"preference": [], "explore": [], "online": []}
    model_ok = any(selections.values())
    if model_ok:
        logger.info(
            "[llm] liked_model_ok user=%s selected_pref=%d selected_explore=%d online=%d",
            user_guid, len(selections["preference"]), len(selections["explore"]), len(selections["online"]),
        )

    def allowed(track: dict) -> bool:
        guid = str(track.get("guid") or "")
        if guid.startswith("online:netease:"):
            enabled = (bool(guid[len("online:netease:"):]) and netease_enabled
                       and track.get("source", "netease") == "netease"
                       and (active_netease is not None or verify_playable is not None))
        elif guid.startswith("online:lx:"):
            parts = guid.split(":")
            platform = parts[2] if len(parts) >= 4 and parts[3] else ""
            enabled = (lx_enabled and bool(platform) and track.get("source", "lx") == "lx"
                       and (lx_sources is None or platform in lx_sources)
                       and (lx_client is not None or verify_playable is not None))
        else:
            return False  # Never use musicdl or arbitrary external identifiers.
        return bool(enabled and (source_enabled is None or source_enabled(track) is True))

    online_tracks: list[dict] = []
    if not current():
        return empty
    try:
        online_tracks = await _resolve_online(
            selections["online"], online_need, user_guid=user_guid, netease_client=active_netease,
            netease_enabled=netease_enabled, lx_client=lx_client, lx_enabled=lx_enabled,
            lx_sources=lx_sources, build_track=build_track, verify_playable=verify_playable,
            allowed=allowed, owned=owned, current=current, source_fingerprint=source_at_start)
    except Exception as error:
        logger.warning("[llm] liked_online_failed user=%s exc=%s", user_guid, type(error).__name__)
        online_tracks = []
    # All asynchronous work is over. Re-read current metadata, favorites and deletion flags.
    try:
        fresh = read_library(db_path, user_guid)
        fresh_rows = {row["guid"]: row for row in fresh if row["valid"] and not row["favorite"] and row["guid"]}
    except (sqlite3.Error, ValueError):
        fresh_rows = {}
    tracks, used_keys = [], set()

    def take_local(identifiers: list[str], quota: int, dimension: str) -> int:
        added = 0
        for identifier in identifiers:
            if added >= quota:
                break
            row = fresh_rows.get(local_ids[identifier]["guid"]) if identifier in local_ids else None
            if row is None:
                continue
            key = rec.identity_key(row["title"], row["artist"])
            if key in used_keys:
                continue
            used_keys.add(key)
            tracks.append({**_local_track(row), "recommendDimension": dimension,
                           "recommendReason": _ONLINE_REASONS[dimension]})
            added += 1
        return added

    # 1) 模型点名的本地歌；2) 名额没填满的按口味打分顺序补——本地优先，本地能给的名额都给本地
    preference = take_local(selections["preference"], preference_quota, "preference")
    explore_taken = take_local(selections["explore"], explore_quota, "explore")
    preference += take_local(ranked_ids, preference_quota - preference, "preference")
    explore_taken += take_local(explore_ids, explore_quota - explore_taken, "explore")
    preference += take_local(ranked_ids, local_total - preference - explore_taken, "preference")
    # 3) 本地覆盖不了的名额给线上补到的歌
    for track in online_tracks:
        if len(tracks) >= target:
            break
        key = rec.identity_key(str(track.get("title") or ""), str(track.get("artist") or ""))
        if key != ("", "") and key in used_keys:
            continue
        if key != ("", ""):
            used_keys.add(key)
        tracks.append(track)
    if not tracks:
        return empty
    published = time.time()
    bundle = {**empty, "engine": _LLM_ENGINE, "user": user_guid, "tracks": tracks,
              "builtAt": published, "publishedAt": published, "firstFetchedAt": None,
              "batchId": uuid4().hex, "configFingerprint": fingerprint, "sourceFingerprint": source_at_start,
              "playlist": rec.build_playlist_record(empty["guid"], "猜你喜欢", empty["guid"], len(tracks), int(published))}
    with _lock_for(path):
        if not current():
            return empty
        try:
            if not _valid_batch(bundle, user_guid, fingerprint, db_path) or not current():
                return empty
        except (sqlite3.Error, ValueError, TypeError):
            return empty
        if not rec._atomic_write_json(path, bundle):
            return empty
        _unlink(_liked_state_path(user_guid))
    logger.info(
        "[llm] liked_build_done user=%s model_ok=%s tracks=%d online=%d elapsed_ms=%d",
        user_guid, model_ok, len(tracks),
        sum(1 for track in tracks if str(track.get("guid") or "").startswith("online:")),
        max(0, int((time.monotonic() - started) * 1000)),
    )
    return bundle
