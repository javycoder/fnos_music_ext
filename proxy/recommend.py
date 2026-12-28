"""推荐歌单：在线推荐与本地猜你喜欢的公共接口。

两个独立歌单，各自受开关门控（见 .env FNMUSIC_RECOMMEND_*）：
  - 每日推荐（daily，FNMUSIC_RECOMMEND_DAILY）：按账户隔离，逐级补齐至 PLAYLIST_SIZE 首：
      明确启用大模型用途且接口完整时，所有用户均跳过第 1 层，个人 LLM → 本地补齐。
      1. netease-daily  网易真·每日推荐（musicbox）。音源每天只有一份内容，
                        当天仅第一个构建的用户可用（占用"音源名额"，见 source-slot）
      2. llm            大模型候选 + 搜索匹配（接口完整且勾选每日推荐用途，种子按用户）
      3. local-random   本地曲库随机兜底（只读官方库；按账户播放历史选
                        "从未听过优先、最久未听补齐"的本地现存曲目，各账户不同）
  - 热门推荐（hot，FNMUSIC_RECOMMEND_HOT）：榜单原味（不排除已收藏/最近播放）：
      1. netease-charts 网易热歌榜（musicbox toplist，免登录）
      2. lx-charts      lxmusic 免登录榜单（kg TOP500 / kw 飙升榜 / wy 新歌速递）
猜你喜欢（liked）由 localrecommend 独立计算；可显式启用大模型，数量为 0 时隐藏。
歌单使用自身 ID 请求封面，封面接口从缓存曲目选取有限候选并提供占位回退。
密钥只从环境变量读取，绝不写入 CONF / 日志 / 缓存。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import zlib
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

try:
    from . import llm_usage
except ImportError:  # 直跑场景（非包导入）
    import llm_usage

try:
    from . import llm_prompts
except ImportError:  # 直跑场景（非包导入）
    import llm_prompts

try:
    from .fnlog import redact as _fnlog_redact
except ImportError:  # 直跑场景（非包导入）
    try:
        from fnlog import redact as _fnlog_redact  # type: ignore
    except ImportError:
        _fnlog_redact = None

logger = logging.getLogger("fnmusic_proxy.recommend")

DAILY_GUID_PREFIX = "online:playlist:daily:"
HOT_GUID_PREFIX = "online:playlist:hot:"
LIKED_GUID_PREFIX = "online:playlist:liked:"
# 酷我文本封面 host：该“封面 URL”实为含图片链接的文本页，不能当直链用（app.py 引用同一常量）
KW_TEXT_COVER_HOST = "artistpicserver.kuwo.cn"
DEFAULT_MODEL = "gpt-4o-mini"
SEED_LIMIT = 20
# issue #83：协议与输出预算可配，DeepSeek 等推理模型不再吃死 4096 上限
DEFAULT_PROTOCOL = "chat"
DEFAULT_MAX_TOKENS = 8192
DEFAULT_DAILY_TOKEN_LIMIT = 1_000_000


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, "") or default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(os.environ.get(name, "") or default)))
    except (TypeError, ValueError):
        return default


# issue #29：预算/候选数/超时全部可配（.env 热重载白名单同步放开）。
LLM_CANDIDATE_COUNT = _env_int("FNMUSIC_RECOMMEND_CANDIDATES", 36, 10, 60)
# issue #55：歌单曲目数可配（每日推荐/热门推荐两链同口径）
PLAYLIST_SIZE = _env_int("FNMUSIC_RECOMMEND_SIZE", 20, 5, 100)
RECOMMEND_COUNT = PLAYLIST_SIZE  # 兼容旧引用
# issue #182：单次请求超时上限 180 秒（默认 60）；管理页范围与测试通道超时与此同步
LLM_TIMEOUT_MAX_S = 180.0
LLM_TIMEOUT_S = _env_float("FNMUSIC_LLM_TIMEOUT_S", 60.0, 5.0, LLM_TIMEOUT_MAX_S)
BUILD_BUDGET_S = _env_float("FNMUSIC_RECOMMEND_BUDGET_S", 120.0, 10.0, 180.0)
# local-random 层候选池读取量：排除集（最近播放/收藏）在 SQL 后过滤，
# 池子放大几倍避免排除后不足 20 首；本地曲库本身很小时按库存返回
LOCAL_RANDOM_POOL = 200
# issue #23：推荐曲目逐首可播校验（解析直链 + 头部探活），默认开
VERIFY_PLAYABLE = (os.environ.get("FNMUSIC_RECOMMEND_VERIFY_PLAYABLE", "true").strip().lower()
                   in ("true", "1", "yes"))
VERIFY_TIMEOUT_S = _env_float("FNMUSIC_RECOMMEND_VERIFY_TIMEOUT_S", 8.0, 2.0, 20.0)
# 音源原生推荐抓取量（过滤已收藏/最近播放与不可播曲目后仍有余量）
NETEASE_DAILY_LIMIT = 40
NETEASE_TOPLIST_INDEX = 3  # 网易热歌榜（主榜：轮换榜拉取失败时的回退）
# issue #55：热门推荐网易榜单按日轮换——榜单自身不换血的日子里热门推荐也有
# 每日差异；轮换序号拉空（接口抖动/序号不存在）自动回退主榜热歌。
NETEASE_TOPLIST_ROTATION = (3, 1, 2)
CHART_FETCH_COUNT = 40


def _day_rotation_offset(day: str, salt: str, length: int) -> int:
    """按日确定性轮换偏移：同日同结果、跨日变化（crc32 离散），池长<=1 时为 0。"""
    if length <= 1:
        return 0
    return zlib.crc32(f"{salt}:{day}".encode("utf-8")) % length


def netease_chart_index_for_day(day: str) -> int:
    return NETEASE_TOPLIST_ROTATION[
        _day_rotation_offset(day, "nm-toplist", len(NETEASE_TOPLIST_ROTATION))
    ]


def day_shifted(items: list, day: str, salt: str) -> list:
    """候选池按日确定性轮转（采样窗口平移）：40 条候选每天取到不同子集。

    issue #55：上游榜单不变时，热门推荐 40 抽 20 的窗口每天平移，
    连续两天内容不再逐字相同。"""
    n = len(items)
    off = _day_rotation_offset(day, salt, n)
    return items[off:] + items[:off]
RECOMMEND_SEARCH_CONCURRENCY = _env_int("FNMUSIC_REC_SEARCH_CONCURRENCY", 2, 1, 6)
RECOMMEND_SEARCH_INTERVAL = _env_float("FNMUSIC_REC_SEARCH_INTERVAL", 0.15, 0.0, 5.0)


# ---- 运行期可调读取（app.py 的 .env 热重载只更新 os.environ，模块常量不会跟着变，
# 所以推荐链路内部一律走这些 getter，WebUI/.env 改完立即生效无需重启） ----

def build_budget_s() -> float:
    return _env_float("FNMUSIC_RECOMMEND_BUDGET_S", BUILD_BUDGET_S, 10.0, 180.0)


def llm_candidate_count() -> int:
    return _env_int("FNMUSIC_RECOMMEND_CANDIDATES", LLM_CANDIDATE_COUNT, 10, 60)


def llm_timeout_s() -> float:
    return _env_float("FNMUSIC_LLM_TIMEOUT_S", LLM_TIMEOUT_S, 5.0, LLM_TIMEOUT_MAX_S)


# issue #182：每日推荐中大模型层的时间片下限。单次超时调大后若仍受构建总预算约束，
# 模型还没返回就被截断（「大模型测试」却照常通过），故总预算不够时按「超时 + 搜歌余量」抬高。
LLM_TIER_SEARCH_MARGIN_S = 60.0


def llm_tier_budget_s() -> float:
    return max(build_budget_s(), llm_timeout_s() + LLM_TIER_SEARCH_MARGIN_S)


def llm_protocol() -> str:
    """接口协议：chat（OpenAI 兼容 /chat/completions，默认）或 responses（/responses）。"""
    raw = (os.environ.get("FNMUSIC_LLM_PROTOCOL") or DEFAULT_PROTOCOL).strip().lower()
    return raw if raw in ("chat", "responses") else DEFAULT_PROTOCOL


def llm_max_tokens() -> int:
    """单次输出上限（含推理 token）：默认 8192，范围 256-131072。"""
    return _env_int("FNMUSIC_LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS, 256, 131072)


def llm_daily_token_limit() -> int:
    """每日 token 总量上限：默认 100 万，0=不限制（记账见 llm_usage）。"""
    return llm_usage.daily_limit()


_EXTRA_BODY_WARNED = ""


def llm_extra_body() -> dict:
    """附加请求参数（JSON 对象，逐键合并进请求体顶层）。

    给服务商专属参数一个通用出口（如 DeepSeek 关思考 {"thinking":{"type":"disabled"}}），
    不对任何厂商硬编码。非法值告警一次并忽略，不阻断推荐。
    """
    global _EXTRA_BODY_WARNED
    raw = (os.environ.get("FNMUSIC_LLM_EXTRA_BODY") or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data:
            return data
    except ValueError:
        pass
    if _EXTRA_BODY_WARNED != raw:
        _EXTRA_BODY_WARNED = raw
        logger.warning("FNMUSIC_LLM_EXTRA_BODY 不是非空 JSON 对象，已忽略: %.120s", raw)
    return {}


def verify_playable_enabled() -> bool:
    return (os.environ.get("FNMUSIC_RECOMMEND_VERIFY_PLAYABLE", "true").strip().lower()
            in ("true", "1", "yes"))


def verify_timeout_s() -> float:
    return _env_float("FNMUSIC_RECOMMEND_VERIFY_TIMEOUT_S", VERIFY_TIMEOUT_S, 2.0, 20.0)


def search_concurrency() -> int:
    # issue #29 反馈者实测的参数：同样放开为运行期读取，.env 热重载立即生效
    return _env_int("FNMUSIC_REC_SEARCH_CONCURRENCY", RECOMMEND_SEARCH_CONCURRENCY, 1, 6)


def search_interval_s() -> float:
    return _env_float("FNMUSIC_REC_SEARCH_INTERVAL", RECOMMEND_SEARCH_INTERVAL, 0.0, 5.0)

_CJK = re.compile(r"[\u4e00-\u9fff]")
_HIRA_KATA = re.compile(r"[\u3040-\u30ff]")
_HANGUL = re.compile(r"[\uac00-\ud7af]")
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_LATIN = re.compile(r"[A-Za-z]")
_JSON_BLOCK = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_JSON_ARRAY = re.compile(r"\[[\s\S]*\]")


def home_dir() -> str:
    env = (os.environ.get("FNMUSIC_HOME") or "").strip()
    if env:
        return env
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def llm_api_key() -> str:
    return (os.environ.get("FNMUSIC_LLM_API_KEY") or "").strip()


def llm_base_url() -> str:
    return (os.environ.get("FNMUSIC_LLM_BASE_URL") or "").strip().rstrip("/")


def llm_model() -> str:
    return (os.environ.get("FNMUSIC_LLM_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def llm_enabled() -> bool:
    return bool(llm_base_url() and llm_api_key())


def llm_daily_enabled() -> bool:
    return llm_enabled() and (
        os.environ.get("FNMUSIC_LLM_DAILY_ENABLED", "false").strip().lower()
        in ("true", "1", "yes")
    )


def daily_strategy() -> str:
    """Daily cache compatibility key: LLM-personal or upstream-source."""
    return "llm-personal" if llm_daily_enabled() else "source"


def llm_liked_selected() -> bool:
    return (os.environ.get("FNMUSIC_LLM_LIKED_ENABLED", "false").strip().lower()
            in ("true", "1", "yes"))


def llm_liked_enabled() -> bool:
    return llm_enabled() and llm_liked_selected()


def llm_liked_size() -> int:
    try:
        value = int(os.environ.get("FNMUSIC_LIKED_SIZE", "20"))
    except (ValueError, TypeError):
        return 20
    return value if 0 <= value <= 100 else 20


def llm_liked_refresh_hours() -> float:
    try:
        value = float(os.environ.get("FNMUSIC_LIKED_REFRESH_HOURS", "0.5"))
    except (ValueError, TypeError):
        return 0.5
    return value if math.isfinite(value) and value >= 0.5 else 0.5


def llm_usage_summary(limit: int | None = None, history_limit: int = 0, history_offset: int = 0) -> dict:
    """当日 token 用量概览（healthz recommend 段与 WebUI 共用）。"""
    return llm_usage.summary(limit=limit, history_limit=history_limit, history_offset=history_offset)


def recommend_cache_dir() -> str:
    return os.environ.get("FNMUSIC_RECOMMEND_DIR") or os.path.join(home_dir(), "recommend_cache")


def play_history_dir() -> str:
    return os.environ.get("FNMUSIC_PLAY_HISTORY_DIR") or os.path.join(home_dir(), "play_history")


def music_db_path() -> str:
    return os.environ.get(
        "FNMUSIC_MUSIC_DB", "/usr/local/apps/@appdata/trim.music/db/music.db"
    )


@contextlib.contextmanager
def _music_db(db_path: str):
    """只读打开官方库；降权后的运行身份无 ACL，读取期间临时恢复 root。"""
    try:
        from . import musicdb
    except ImportError:
        import musicdb
    with musicdb.privileged_read():
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        try:
            yield con
        finally:
            con.close()


def today_key(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y%m%d")


def recommend_playlist_guid(kind: str, day: str | None = None, user_guid: str = "") -> str:
    if kind == "liked":
        return LIKED_GUID_PREFIX + hashlib.sha256(user_guid.encode("utf-8")).hexdigest()
    prefix = HOT_GUID_PREFIX if kind == "hot" else DAILY_GUID_PREFIX
    day = day or today_key()
    suffix = hashlib.sha256(user_guid.encode("utf-8")).hexdigest() if user_guid else ""
    if suffix:
        return f"{prefix}{day}:{suffix}"
    return f"{prefix}{day}"


def daily_playlist_guid(day: str | None = None, user_guid: str = "") -> str:
    return recommend_playlist_guid("daily", day, user_guid)


def hot_playlist_guid(day: str | None = None, user_guid: str = "") -> str:
    return recommend_playlist_guid("hot", day, user_guid)


def online_playlist_kind(guid: str | None) -> str:
    """解析推荐歌单 guid 的类型：daily / liked / hot，非推荐歌单返回空串。"""
    s = str(guid or "")
    if s.startswith(LIKED_GUID_PREFIX):
        return "liked"
    if s.startswith(DAILY_GUID_PREFIX):
        return "daily"
    if s.startswith(HOT_GUID_PREFIX):
        return "hot"
    return ""


def is_recommend_playlist_guid(guid: str | None) -> bool:
    return online_playlist_kind(guid) != ""


def is_daily_playlist_guid(guid: str | None) -> bool:
    return str(guid or "").startswith(DAILY_GUID_PREFIX)


def pick_playlist_cover_track(tracks: list[dict] | None) -> dict | None:
    """歌单封面取曲：优先第一个带可用封面直链的在线曲目；无在线封面时回落
    第一首带官方 coverId 的本地曲目（封面端点对真实官方 guid 透传官方）。

    跳过 cover_url 为空与酷我文本页假链接（KW_TEXT_COVER_HOST）的曲目；
    都没有返回 None，由调用方提供占位回退。
    """
    local_fallback = None
    for t in tracks or []:
        if not isinstance(t, dict):
            continue
        url = str(t.get("cover_url") or "")
        if url and KW_TEXT_COVER_HOST not in url:
            return t
        cover_id = str(t.get("coverId") or "")
        if local_fallback is None and cover_id and not cover_id.startswith("online:"):
            local_fallback = t
    return local_fallback


def infer_language(title: str = "", artist: str = "", album: str = "") -> str:
    text = f"{title} {artist} {album}"
    if _HIRA_KATA.search(text):
        return "日语"
    if _HANGUL.search(text):
        return "韩语"
    if _CYRILLIC.search(text):
        return "俄语"
    if _CJK.search(text):
        return "中文"
    if _LATIN.search(text):
        return "英语"
    return "未知"


def _safe_user_name(user_guid: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9\-_]", "_", str(user_guid or "").strip())
    return safe or "shared"


def _atomic_write_json(path: str, payload: Any) -> bool:
    parent = os.path.dirname(path) or "."
    part = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(part, path)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return True
    except Exception as e:
        logger.warning("failed to write %s: %s", path, e)
        if os.path.exists(part):
            try:
                os.remove(part)
            except Exception:
                pass
        return False


def load_online_play_history(user_guid: str) -> list[dict]:
    path = os.path.join(play_history_dir(), f"{_safe_user_name(user_guid)}.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [x for x in data["items"] if isinstance(x, dict)]
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except Exception as e:
        logger.warning("failed to load play history for %s: %s", user_guid, e)
    return []


def save_online_play_history(user_guid: str, items: list[dict]) -> bool:
    path = os.path.join(play_history_dir(), f"{_safe_user_name(user_guid)}.json")
    return _atomic_write_json(path, {"items": items[-500:]})


def record_online_play(user_guid: str, guid: str, track: dict | None = None) -> None:
    if not guid:
        return
    now = int(time.time())
    items = load_online_play_history(user_guid)
    items = [it for it in items if it.get("guid") != guid]
    snapshot = dict(track or {})
    snapshot.setdefault("guid", guid)
    items.append({"guid": guid, "playedAt": now, "track": snapshot})
    save_online_play_history(user_guid, items)


def remove_online_play(user_guid: str, guid: str) -> bool:
    """从在线播放历史删除一条（guid 精确匹配）。返回是否有条目被删除。"""
    if not guid:
        return False
    items = load_online_play_history(user_guid)
    kept = [it for it in items if it.get("guid") != guid]
    if len(kept) == len(items):
        return False
    return save_online_play_history(user_guid, kept)


def user_id_from_guid(db_path: str, user_guid: str) -> int | None:
    if not db_path or not user_guid:
        return None
    try:
        with _music_db(db_path) as con:
            row = con.execute("SELECT id FROM user WHERE guid = ? LIMIT 1", (user_guid,)).fetchone()
            return int(row[0]) if row else None
    except Exception as e:
        logger.warning("failed to map user guid: %s", e)
        return None


def read_local_recent_tracks(db_path: str, user_guid: str, limit: int = SEED_LIMIT) -> list[dict]:
    """只读飞牛 play_history，不写官方库。"""
    uid = user_id_from_guid(db_path, user_guid)
    if uid is None:
        return []
    sql = """
        SELECT t.guid, t.title, t.year,
               ph.play_count, ph.updated_at,
               (SELECT GROUP_CONCAT(a.name, '/')
                  FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                 WHERE ta.track_id = t.id) AS artists,
               (SELECT GROUP_CONCAT(g.name, '/')
                  FROM track_genre tg JOIN genre g ON g.id = tg.genre_id
                 WHERE tg.track_id = t.id) AS genres,
               al.name AS album
          FROM play_history ph
          JOIN track t ON t.id = ph.track_id
          JOIN audio_file af ON af.id = t.audio_file_id
          LEFT JOIN album al ON al.id = t.album_id
         WHERE ph.user_id = ? AND t.is_audio_file_deleted = 0
           AND t.is_admin_deleted = 0 AND af.is_physical_file_deleted = 0
         ORDER BY ph.updated_at DESC
         LIMIT ?
    """
    out: list[dict] = []
    try:
        with _music_db(db_path) as con:
            rows = con.execute(sql, (uid, limit)).fetchall()
    except Exception as e:
        logger.warning("failed to read local play_history: %s", e)
        return []
    for guid, title, year, play_count, updated_at, artists, genres, album in rows:
        artist = str(artists or "")
        title_s = str(title or "")
        album_s = str(album or "")
        genre_s = str(genres or "")
        out.append({
            "guid": str(guid or ""),
            "title": title_s,
            "artist": artist,
            "album": album_s,
            "genre": genre_s,
            "year": year,
            "language": infer_language(title_s, artist, album_s),
            "play_count": play_count or 1,
            "playedAt": _coerce_ts(updated_at),
            "source": "local",
        })
    return out


def read_local_favorite_tracks(db_path: str, user_guid: str, limit: int = 200) -> list[dict]:
    """只读飞牛 favorite_track，不写官方库。"""
    uid = user_id_from_guid(db_path, user_guid)
    if uid is None:
        return []
    sql = """
        SELECT t.guid, t.title,
               (SELECT GROUP_CONCAT(a.name, '/')
                  FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                 WHERE ta.track_id = t.id) AS artists,
               al.name AS album
          FROM favorite_track ft
          JOIN track t ON t.id = ft.track_id
          JOIN audio_file af ON af.id = t.audio_file_id
          LEFT JOIN album al ON al.id = t.album_id
         WHERE ft.user_id = ? AND t.is_audio_file_deleted = 0
           AND t.is_admin_deleted = 0 AND af.is_physical_file_deleted = 0
         ORDER BY ft.updated_at DESC
         LIMIT ?
    """
    out: list[dict] = []
    try:
        with _music_db(db_path) as con:
            rows = con.execute(sql, (uid, limit)).fetchall()
    except Exception as e:
        logger.warning("failed to read local favorite_track: %s", e)
        return []
    for guid, title, artists, album in rows:
        title_s = str(title or "")
        artist = str(artists or "")
        album_s = str(album or "")
        out.append({
            "guid": str(guid or ""),
            "title": title_s,
            "artist": artist,
            "album": album_s,
            "source": "favorite-local",
        })
    return out


def read_local_random_tracks(
    db_path: str,
    user_guid: str,
    limit: int = PLAYLIST_SIZE,
    exclude_guids: set[str] | None = None,
    exclude_ta: set[tuple[str, str]] | None = None,
) -> list[dict]:
    """本地曲库随机选曲（只读官方库，不写）。每日推荐 local-random 层数据源。

    选取口径：
      - 仅选本地文件真实存在的曲目（track/audio_file 三级软删除标记全为 0）
      - 按账户自己的 play_history 判定"最近没有听过"：
        从未听过优先随机，不足再按"最久未听"随机补齐（各账户天然不同）
      - 排除集（最近播放/收藏 guid 与 歌名+歌手 身份键）在 SQL 后过滤，
        候选池放大到 LOCAL_RANDOM_POOL 吸收排除损耗
    返回的行是 build_local_track 的输入形状（含 audio_file/artist/album 明细）。
    """
    uid = user_id_from_guid(db_path, user_guid)
    if uid is None:
        return []
    sql = """
        SELECT t.guid, t.title, t.year, t.disc_no, t.track_no, t.isrc,
               t.duration_ms, t.is_cue, t.cover_guid,
               af.path, af.suffix, af.size, af.bitrate, af.sample_rate,
               af.bit_depth, af.channel, af.container, af.codec,
               (SELECT GROUP_CONCAT(a.name, '/')
                  FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                 WHERE ta.track_id = t.id) AS artists,
               (SELECT GROUP_CONCAT(a.guid, '/')
                  FROM track_artist ta JOIN artist a ON a.id = ta.artist_id
                 WHERE ta.track_id = t.id) AS artist_guids,
               al.guid AS album_guid, al.name AS album, al.release_date,
               ph.updated_at AS last_played_at
          FROM track t
          JOIN audio_file af ON af.id = t.audio_file_id
          LEFT JOIN album al ON al.id = t.album_id
          LEFT JOIN play_history ph ON ph.track_id = t.id AND ph.user_id = ?
         WHERE t.is_audio_file_deleted = 0 AND t.is_admin_deleted = 0
           AND af.is_physical_file_deleted = 0
         ORDER BY (ph.id IS NULL) DESC, ph.updated_at ASC, RANDOM()
         LIMIT ?
    """
    try:
        with _music_db(db_path) as con:
            rows = con.execute(sql, (uid, LOCAL_RANDOM_POOL)).fetchall()
    except Exception as e:
        logger.warning("failed to read local random tracks: %s", e)
        return []
    skip_ids = set(exclude_guids or ())
    skip_ta = set(exclude_ta or ())
    out: list[dict] = []
    for (guid, title, year, disc_no, track_no, isrc, duration_ms, is_cue, cover_guid,
         af_path, suffix, size, bitrate, sample_rate, bit_depth, channel, container, codec,
         artists, artist_guids, album_guid, album, release_date, last_played_at) in rows:
        guid_s = str(guid or "")
        title_s = str(title or "")
        artist_s = str(artists or "")
        if not guid_s:
            continue
        if guid_s in skip_ids:
            continue
        key = identity_key(title_s, artist_s)
        if key != ("", "") and key in skip_ta:
            continue
        out.append({
            "guid": guid_s,
            "title": title_s,
            "artist": artist_s,
            "artist_guids": str(artist_guids or ""),
            "album": str(album or ""),
            "album_guid": str(album_guid or ""),
            "release_date": str(release_date or ""),
            "year": year,
            "disc_no": disc_no,
            "track_no": track_no,
            "isrc": str(isrc or ""),
            "duration_ms": int(duration_ms or 0),
            "is_cue": bool(is_cue),
            "cover_guid": str(cover_guid or ""),
            "path": str(af_path or ""),
            "suffix": str(suffix or ""),
            "size": int(size or 0),
            "bitrate": int(bitrate or 0),
            "sample_rate": int(sample_rate or 0),
            "bit_depth": int(bit_depth or 0) if bit_depth else 0,
            "channel": int(channel or 0),
            "container": str(container or ""),
            "codec": str(codec or ""),
            "last_played_at": str(last_played_at or ""),
            "source": "local",
        })
        if len(out) >= limit:
            break
    return out


def build_local_track(row: dict) -> dict:
    """官方库曲目行（read_local_random_tracks 输出）-> 客户端官方形态 track 对象。

    本地曲目 guid 是真实官方 32-hex：下发链路（disguise_client_json /
    resolve_real_guid / 播放端点）对非 online: guid 原样穿透，播放与封面走
    官方原生链路。字段形状对齐 app.py build_favorite_track_obj 的官方严格
    形状（App 反序列化严格：artists/album.name 永不为空、artist.coverId 为
    null、album 无 artists 键），audioSpec 用 DB 真实值。
    """
    guid = str(row.get("guid") or "")
    ts = int(time.time())
    title = str(row.get("title") or "").strip()
    artist_names = [n.strip() for n in str(row.get("artist") or "").split("/") if n.strip()]
    artist_guids = [g.strip() for g in str(row.get("artist_guids") or "").split("/") if g.strip()]
    artists_list = []
    for i, name in enumerate(artist_names or ["未知艺术家"]):
        artists_list.append({
            "guid": artist_guids[i] if i < len(artist_guids) else f"{guid}:artist",
            "name": name,
            "coverId": None,
            "createdAt": ts,
            "updatedAt": ts,
        })
    album_name = str(row.get("album") or "").strip() or "未知专辑"
    # 官方惯例：本地曲目封面引用 album_<cover_guid> 形态（与官方自建歌单一致）；
    # 代理封面端点对四种前缀统一剥除归一化，读取行为与裸 hex 完全相同
    cover_guid = f"album_{str(row.get('cover_guid') or '').strip()}" if str(row.get("cover_guid") or "").strip() else ""
    cover_guid = cover_guid or str(row.get("guid") or "")
    duration_ms = int(row.get("duration_ms") or 0)
    suffix = str(row.get("suffix") or "").lstrip(".").lower()
    fmt = suffix or "mp3"
    size = int(row.get("size") or 0)
    bitrate = int(row.get("bitrate") or 0)
    sample_rate = int(row.get("sample_rate") or 0)
    bit_depth = int(row.get("bit_depth") or 0)
    channel = int(row.get("channel") or 0)
    codec = str(row.get("codec") or "").strip() or fmt
    container = str(row.get("container") or "").strip() or fmt
    audio_spec = {
        "path": str(row.get("path") or ""),
        "format": fmt,
        "codec": codec,
        "container": container,
        "duration": duration_ms,
        "size": size,
        "channel": channel or 2,
        "sampleRate": sample_rate or 44100,
        "bitDepth": bit_depth if bit_depth else (16 if fmt in ("wav", "flac", "aiff") else None),
        "bitrate": bitrate or (1411000 if fmt in ("flac", "wav", "ape", "wv") else 320000),
    }
    audio_spec = {k: v for k, v in audio_spec.items() if v is not None}
    release_date = str(row.get("release_date") or "").strip()
    year = row.get("year")
    return {
        "guid": guid,
        "id": guid,
        "title": title,
        "name": title,
        "artist": "/".join(a["name"] for a in artists_list),
        "artists": artists_list,
        "album": {
            "guid": str(row.get("album_guid") or "") or f"{guid}:album",
            "name": album_name,
            "coverId": cover_guid or guid,
            "releaseDate": release_date or None,
            "barcode": None,
            "createdAt": ts,
            "updatedAt": ts,
        },
        "albumName": album_name,
        "audioSpec": audio_spec,
        "duration": duration_ms,
        "duration_ms": duration_ms,
        "durationMs": duration_ms,
        "duration_s": duration_ms / 1000.0,
        "codec": fmt,
        "codecName": fmt,
        "format": fmt,
        "ext": fmt,
        "size": size,
        "file_size": size,
        "coverId": cover_guid or guid,
        "cover_url": "",
        "source": "local",
        "is_local": True,
        "isFavorite": False,
        "isCue": bool(row.get("is_cue")),
        "hasLyric": True,
        "genres": [],
        "year": year,
        "discNo": row.get("disc_no"),
        "trackNo": row.get("track_no"),
        "isrc": str(row.get("isrc") or ""),
        "accessStatus": 0,
        "recommendDimension": "library",
        "recommendReason": "最近没有听过的本地曲目",
    }


# 官方封面引用的类型前缀（app.py _official_cover_file_response 同款口径）
_COVER_REF_PREFIXES = ("track_", "album_", "artist_", "playlist_")
_BARE_OFFICIAL_GUID = re.compile(r"[0-9a-f]{32}\Z", re.IGNORECASE)


def _normalize_bare_cover_ref(value: str, track_guid: str) -> str:
    """旧格式裸封面资源引用 → album_ 前缀形态；其余情况原样返回。

    只把“裸 32hex 且不等于曲目自身 guid”视为旧版本裸写的封面资源 guid
    （等于曲目 guid 的裸值是无封面回落形态，与官方自建歌单一致，不臆改）。
    """
    ref = str(value or "")
    if (not ref or ref.startswith(_COVER_REF_PREFIXES)
            or not _BARE_OFFICIAL_GUID.fullmatch(ref)):
        return ref
    if ref.lower() == track_guid.lower():
        return ref
    return "album_" + ref.lower()


def normalize_recommend_local_covers(tracks: list[dict]) -> list[dict]:
    """issue #138：推荐歌单本地曲目历史裸 coverId 的响应期归一化。

    旧版本 build_local_track 把封面资源 guid 裸写在 track.coverId /
    album.coverId；官方封面端点按类型前缀定位资源，裸 id 直读未命中后
    透传官方必失败。升级当日的每日推荐缓存/回退 bundle、猜你喜欢
    liked.json 与 LLM 持久批次都可能仍是旧格式，且各缓存有自己的生命周期，
    读取路径统一归一最稳。规则：仅处理“本地行 + 官方 32hex guid”的曲目，
    裸 32hex 封面引用补 album_ 前缀（track 与 album 两处）；在线伪装 id、
    官方前缀形态、空值、无封面回落形态一律原样。返回副本，不修改传入
    对象、不回写缓存。
    """
    out: list[dict] = []
    for t in tracks or []:
        if not isinstance(t, dict):
            out.append(t)
            continue
        guid = str(t.get("guid") or "")
        is_local_row = (str(t.get("source") or "") == "local") or (t.get("is_local") is True)
        if not (is_local_row and _BARE_OFFICIAL_GUID.fullmatch(guid)):
            out.append(t)
            continue
        cover = str(t.get("coverId") or "")
        new_cover = _normalize_bare_cover_ref(cover, guid)
        album = t.get("album")
        album_cover = str(album.get("coverId") or "") if isinstance(album, dict) else ""
        new_album_cover = _normalize_bare_cover_ref(album_cover, guid) if isinstance(album, dict) else ""
        if new_cover == cover and new_album_cover == album_cover:
            out.append(t)
            continue
        item = dict(t)
        if new_cover != cover:
            item["coverId"] = new_cover
        if new_album_cover != album_cover:
            item["album"] = {**album, "coverId": new_album_cover}
        out.append(item)
    return out


def _item_title_artist(item: dict) -> tuple[str, str]:
    track = item.get("track") if isinstance(item.get("track"), dict) else item
    title = str(track.get("title") or track.get("name") or "").strip()
    artist = str(track.get("artist") or "").strip()
    if not artist:
        artists = track.get("artists")
        if isinstance(artists, list) and artists:
            first = artists[0]
            artist = str(first.get("name") if isinstance(first, dict) else first).strip()
    return title, artist


def identity_key(title: str, artist: str) -> tuple[str, str]:
    return (title.strip().lower(), artist.strip().lower())


def collect_exclude_sets(*groups: list[dict] | None) -> tuple[set[str], set[tuple[str, str]]]:
    guids: set[str] = set()
    tas: set[tuple[str, str]] = set()
    for group in groups:
        for it in group or []:
            if not isinstance(it, dict):
                continue
            guid = str(it.get("guid") or "")
            if guid:
                guids.add(guid)
            nested = it.get("track") if isinstance(it.get("track"), dict) else None
            if nested:
                ng = str(nested.get("guid") or "")
                if ng:
                    guids.add(ng)
            title, artist = _item_title_artist(it)
            key = identity_key(title, artist)
            if key != ("", ""):
                tas.add(key)
    return guids, tas


def _coerce_ts(value: Any) -> int:
    if isinstance(value, (int, float)):
        n = int(value)
        return n // 1000 if n > 10_000_000_000 else n
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return int(float(text))
    except (TypeError, ValueError):
        pass
    try:
        normalized = text.replace("Z", "+00:00")
        if re.search(r"[+-]\d{2}:\d{2}$", normalized):
            pass
        elif re.search(r"[+-]\d{4}$", normalized):
            normalized = normalized[:-2] + ":" + normalized[-2:]
        return int(datetime.fromisoformat(normalized).timestamp())
    except Exception:
        return 0


def seeds_from_online_history(user_guid: str) -> list[dict]:
    items = load_online_play_history(user_guid)
    out: list[dict] = []
    for it in reversed(items):
        track = it.get("track") if isinstance(it.get("track"), dict) else {}
        title = str(track.get("title") or "")
        artist = str(track.get("artist") or "")
        if not artist:
            artists = track.get("artists")
            if isinstance(artists, list) and artists:
                first = artists[0]
                artist = str(first.get("name") if isinstance(first, dict) else first)
        album = str(track.get("albumName") or "")
        if not album and isinstance(track.get("album"), dict):
            album = str(track["album"].get("name") or "")
        genres = track.get("genres") if isinstance(track.get("genres"), list) else []
        genre = "/".join(str(g) for g in genres if g)
        out.append({
            "guid": str(it.get("guid") or track.get("guid") or ""),
            "title": title,
            "artist": artist,
            "album": album,
            "genre": genre,
            "language": infer_language(title, artist, album),
            "playedAt": int(it.get("playedAt") or 0),
            "source": "online",
        })
    return out


def merge_recent_seeds(
    local_seeds: list[dict],
    online_seeds: list[dict],
    extra: list[dict] | None = None,
    limit: int = SEED_LIMIT,
) -> list[dict]:
    merged = list(online_seeds) + list(local_seeds) + list(extra or [])
    merged.sort(key=lambda x: int(x.get("playedAt") or 0), reverse=True)
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for it in merged:
        key = (
            str(it.get("title") or "").strip().lower(),
            str(it.get("artist") or "").strip().lower(),
        )
        if key == ("", ""):
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= limit:
            break
    return out


def build_llm_prompt(
    play_seeds: list[dict],
    favorite_seeds: list[dict],
    count: int = LLM_CANDIDATE_COUNT,
) -> str:
    def _block(items: list[dict], empty: str) -> str:
        lines = []
        for i, s in enumerate(items, 1):
            lines.append(
                f"{i}. 《{s.get('title') or ''}》 / {s.get('artist') or '未知'} / "
                f"专辑:{s.get('album') or '-'} / "
                f"语言:{s.get('language') or infer_language(str(s.get('title') or ''), str(s.get('artist') or ''))} / "
                f"曲风:{s.get('genre') or '-'} / 来源:{s.get('source') or '-'}"
            )
        return "\n".join(lines) if lines else empty

    history_block = _block(play_seeds, "（暂无最近播放）")
    fav_block = _block(favorite_seeds, "（暂无收藏）")
    # 推荐要求可由用户自定义；收听/收藏数据始终由代码追加。默认模板拼出来的
    # 结果与改造前逐字相同，自定义时再补一句输出约定，保证还能解析。
    instruction, customized = llm_prompts.daily_instruction(count)
    prompt = f"""{instruction}

最近收听：
{history_block}

收藏：
{fav_block}
"""
    if customized:
        prompt += (
            f"\n输出要求：只输出 JSON 数组，不要 markdown，不要解释；正好 {count} 项，"
            "每项字段：title, artist, album, language, genre, type, dimension, reason。"
        )
    return prompt


def parse_llm_recommendations(text: str) -> list[dict]:
    raw = (text or "").strip()
    if not raw:
        return []
    candidates: list[str] = []
    fenced = _JSON_BLOCK.search(raw)
    if fenced:
        candidates.append(fenced.group(1).strip())
    arr = _JSON_ARRAY.search(raw)
    if arr:
        candidates.append(arr.group(0))
    candidates.append(raw)
    data = None
    for c in candidates:
        try:
            data = json.loads(c)
            break
        except Exception:
            continue
    if isinstance(data, dict):
        for key in ("recommendations", "songs", "tracks", "items", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for it in data:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or it.get("name") or it.get("song") or "").strip()
        artist = str(it.get("artist") or it.get("singer") or it.get("singers") or "").strip()
        if not title:
            continue
        key = (title.lower(), artist.lower())
        if key in seen:
            continue
        seen.add(key)
        dim = str(it.get("dimension") or "").strip().lower()
        if dim not in ("artist", "language", "genre", "type"):
            dim = "genre"
        out.append({
            "title": title,
            "artist": artist,
            "album": str(it.get("album") or "").strip(),
            "language": str(it.get("language") or infer_language(title, artist)).strip(),
            "genre": str(it.get("genre") or "").strip(),
            "type": str(it.get("type") or "").strip(),
            "dimension": dim,
            "reason": str(it.get("reason") or "").strip(),
        })
    return out


class LLMFailure(Exception):
    """LLM 调用失败，携带稳定 reason 码（issue #83）。

    reason 进入 tierFailures（如 "llm:empty-content"）与 WebUI 用量面板的
    最近失败展示：token-limit / not-configured / no-provider / timeout /
    network / http-<status> / bad-response / empty-content / parse。
    code 是上游错误码（如 no_provider），用于短时抑制与面板提示，不进入
    reason 以免改变既有 tierFailures 文案。
    """

    def __init__(
        self,
        reason: str,
        detail: str = "",
        code: str = "",
        *,
        stage: str = "",
        elapsed_ms: int = 0,
        http_status: int | None = None,
        usage: dict | None = None,
        timeout_s: float = 0.0,
        content_chars: int = 0,
        finish_reason: str = "",
        status: str = "",
        json_valid: bool | None = None,
    ):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = (detail or reason)[:500]
        self.code = code
        self.stage = stage or reason
        self.elapsed_ms = elapsed_ms
        self.http_status = http_status
        self.usage = dict(usage) if isinstance(usage, dict) else None
        self.timeout_s = timeout_s
        self.content_chars = content_chars
        self.finish_reason = finish_reason
        self.status = status
        self.json_valid = json_valid


# 上游明确“无可用提供者”（HTTP 503 + error.code=no_provider）时，同配置在
# 冷却窗口内不再发出请求：这类失败与本次参数无关，重试只会连续产生未知用量。
# 进程内状态，不落盘、不跨重启；以凭据哈希为键，绝不保存密钥原文。
NO_PROVIDER_COOLDOWN_S = 300.0
_NO_PROVIDER_LOCK = threading.Lock()
_NO_PROVIDER_UNTIL: dict[str, float] = {}
_NO_PROVIDER_MAX_KEYS = 32


def _no_provider_key() -> str:
    """当前 LLM 配置指纹（Base URL/协议/模型/密钥哈希/附加参数）。"""
    material = json.dumps({
        "base": llm_base_url(),
        "protocol": llm_protocol(),
        "model": llm_model(),
        "key": hashlib.sha256(llm_api_key().encode("utf-8")).hexdigest(),
        "extra": llm_extra_body(),
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def no_provider_cooldown_remaining(key: str | None = None) -> float:
    """同配置剩余冷却秒数；0 表示可以正常发起请求。"""
    key = key or _no_provider_key()
    now = time.monotonic()
    with _NO_PROVIDER_LOCK:
        until = _NO_PROVIDER_UNTIL.get(key)
        if until is None:
            return 0.0
        if until <= now:
            _NO_PROVIDER_UNTIL.pop(key, None)
            return 0.0
        return until - now


def _mark_no_provider(key: str) -> None:
    now = time.monotonic()
    with _NO_PROVIDER_LOCK:
        for stale in [k for k, until in _NO_PROVIDER_UNTIL.items() if until <= now]:
            _NO_PROVIDER_UNTIL.pop(stale, None)
        if len(_NO_PROVIDER_UNTIL) >= _NO_PROVIDER_MAX_KEYS:
            _NO_PROVIDER_UNTIL.clear()
        _NO_PROVIDER_UNTIL[key] = now + NO_PROVIDER_COOLDOWN_S


def _clear_no_provider(key: str) -> None:
    with _NO_PROVIDER_LOCK:
        _NO_PROVIDER_UNTIL.pop(key, None)


def _llm_endpoint(base: str) -> tuple[str, str]:
    """按协议返回 (protocol, url)；base 已带对应路径后缀时不重复拼接。"""
    protocol = llm_protocol()
    suffix = "/responses" if protocol == "responses" else "/chat/completions"
    try:
        parts = urlsplit(base)
        path = parts.path.rstrip("/")
        if not path.endswith(suffix):
            path += suffix
        return protocol, parts._replace(path=path, fragment="").geturl()
    except ValueError:
        return protocol, base


_MAX_TOKEN_VALUE = 1_000_000_000
_KNOWN_LLM_ERROR_CODES = frozenset({
    "no_provider", "rate_limited", "rate_limit_exceeded", "insufficient_quota",
    "invalid_api_key", "model_not_found", "context_length_exceeded", "invalid_request_error",
})


def _as_token_int(value: object) -> int | None:
    """安全解析 token 计数：仅接受非负整数或十进制整数字符串。

    布尔、浮点、负数、非数字字符串与越界值一律视为无效并返回 None。
    旧实现直接 int() 会在第三方返回异常字段时抛 ValueError，导致整次调用
    连请求数都没记上——未知用量因此凭空消失。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= _MAX_TOKEN_VALUE else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdecimal():
            # 限制有效位数后再转换：Unicode 数字或超长数字不能让记账抛错。
            significant = text.lstrip("0") or "0"
            if len(significant) <= len(str(_MAX_TOKEN_VALUE)):
                number = int(significant)
                return number if number <= _MAX_TOKEN_VALUE else None
    return None


def _llm_usage(protocol: str, body: dict) -> dict:
    """归一化 usage：chat 与 responses 两套字段名统一成 prompt/completion 口径。

    unknown=True 表示用量不完整：整段缺失、全部字段无效，或只有部分字段可证实。
    可证实的字段照常计入、其余不估算——既不把未知当成确定的 0，也不因为个别
    字段格式不对就丢弃整次调用的记账。合法的显式 0 不算未知。
    """
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict) or not usage:
        return {"prompt": 0, "completion": 0, "total": 0, "reasoning": 0, "unknown": True}
    prompt_raw = usage.get("prompt_tokens")
    if prompt_raw is None:
        prompt_raw = usage.get("input_tokens")
    completion_raw = usage.get("completion_tokens")
    if completion_raw is None:
        completion_raw = usage.get("output_tokens")
    prompt = _as_token_int(prompt_raw)
    completion = _as_token_int(completion_raw)
    total = _as_token_int(usage.get("total_tokens"))
    details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    reasoning = _as_token_int(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    if prompt is None and completion is None and total is None:
        return {"prompt": 0, "completion": 0, "total": 0, "reasoning": 0, "unknown": True}
    partial = False
    if total is None:
        if prompt is not None and completion is not None:
            total = prompt + completion
        else:
            # 只有一侧可证实：按可证实部分累计，同时标记用量不完整。
            total = (prompt or 0) + (completion or 0)
            partial = True
    elif prompt is None or completion is None:
        partial = True
    return {
        "prompt": prompt or 0,
        "completion": completion or 0,
        "total": total,
        "reasoning": reasoning or 0,
        "unknown": partial,
    }


def _llm_structure_ok(protocol: str, body: dict) -> bool:
    """响应是否具备该协议的正文字段结构（只用于区分失败原因分类）。"""
    if not isinstance(body, dict):
        return False
    if protocol == "responses":
        return isinstance(body.get("output"), list) or isinstance(body.get("output_text"), str)
    choices = body.get("choices")
    return (isinstance(choices, list) and bool(choices)
            and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict))


def _llm_error_code(body: object) -> str:
    """只保留已知上游错误码，不把形似错误码的任意字符串存入诊断。"""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    candidates: list[object] = []
    if isinstance(error, dict):
        candidates.extend([error.get("code"), error.get("type")])
    candidates.append(body.get("code"))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip() in _KNOWN_LLM_ERROR_CODES:
            return candidate.strip()
    return ""


def _extract_llm_text(protocol: str, body: dict) -> tuple[str, str, str]:
    """提取正文，返回 (content, finish_reason, status)。

    chat：choices[0].message.content；responses：output[] 中 message 项的
    content[].output_text 拼接（兼容 output_text 直出与 text 部分）。
    """
    status = str(body.get("status") or "") if protocol == "responses" else ""
    if protocol == "responses":
        texts: list[str] = []
        output = body.get("output")
        if isinstance(output, list):
            for item in output:
                if not isinstance(item, dict):
                    continue
                if item.get("type") and item.get("type") != "message":
                    continue  # reasoning 等非正文项
                content = item.get("content")
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                            texts.append(str(part.get("text") or ""))
                elif isinstance(content, str):
                    texts.append(content)
        if not texts and isinstance(body.get("output_text"), str):
            texts.append(body["output_text"])
        return "".join(texts), "", status
    choices = body.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        finish = str(choices[0].get("finish_reason") or "")
        msg = choices[0].get("message")
        return str(msg.get("content") or "") if isinstance(msg, dict) else "", finish, status
    return "", "", status


def _empty_content_detail(protocol: str, finish: str, status: str, usage: dict) -> str:
    parts = []
    if protocol == "responses":
        if status and status != "completed":
            parts.append(f"status={status}")
    elif finish and finish != "stop":
        parts.append(f"finish_reason={finish}")
    if usage.get("reasoning"):
        parts.append(f"reasoning_tokens={usage['reasoning']}")
    parts.append(f"completion_tokens={usage.get('completion', 0)}")
    if finish == "length" or status == "incomplete" or usage.get("reasoning"):
        hint = ("推理/长度耗尽输出预算：可换非推理模型、调大 FNMUSIC_LLM_MAX_TOKENS，"
                "或用 FNMUSIC_LLM_EXTRA_BODY 关闭思考（如 DeepSeek {\"thinking\":{\"type\":\"disabled\"}}）")
    else:
        hint = "模型未返回正文"
    return f"{'; '.join(parts)}（{hint}）"


_TIMEOUT_PHASE_MAP = (
    (httpx.ConnectTimeout, "connect_timeout", "连接"),
    (httpx.ReadTimeout, "read_timeout", "读取响应"),
    (httpx.WriteTimeout, "write_timeout", "发送请求"),
    (httpx.PoolTimeout, "pool_timeout", "等待连接池"),
)

_LLM_STAGE_LABELS = {
    "ok": "完整链路通过",
    "config": "配置未完整",
    "quota": "已达每日 Token 上限",
    "no-provider": "服务商无可用提供者（冷却中）",
    "connect_timeout": "连接超时",
    "read_timeout": "读取响应超时",
    "write_timeout": "发送请求超时",
    "pool_timeout": "等待连接池超时",
    "total_timeout": "超过请求总时限",
    "timeout": "请求超时",
    "network": "网络请求异常",
    "http": "HTTP 错误",
    "response": "响应格式无效",
    "empty": "模型返回空正文",
    "parse": "推荐 JSON 解析失败",
    "error": "测试执行异常",
}

# 手工连通测试使用的固定无隐私曲目种子（模拟真实每日推荐结构，避免暴露个人听歌历史）
_LLM_TEST_PLAY_SEEDS = [
    {"title": "晴天", "artist": "周杰伦", "album": "叶惠美", "language": "中文", "genre": "流行", "source": "local"},
    {"title": "Shape of You", "artist": "Ed Sheeran", "album": "÷", "language": "英文", "genre": "Pop", "source": "local"},
    {"title": "Lemon", "artist": "米津玄师", "album": "STRAY SHEEP", "language": "日语", "genre": "J-Pop", "source": "local"},
]
_LLM_TEST_FAV_SEEDS = [
    {"title": "海阔天空", "artist": "Beyond", "album": "乐与怒", "language": "中文", "genre": "摇滚", "source": "favorite"},
    {"title": "平凡之路", "artist": "朴树", "album": "猎户星座", "language": "中文", "genre": "民谣", "source": "favorite"},
    {"title": "夜空中最亮的星", "artist": "逃跑计划", "album": "世界", "language": "中文", "genre": "摇滚", "source": "favorite"},
]


def _redact_text(text: object, limit: int = 300) -> str:
    """脱敏并压平换行后截断文本，供 LLM 日志与诊断回执安全使用。"""
    raw = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if not raw:
        return ""
    sanitized = llm_usage._sanitize_failure_text(raw)
    if _fnlog_redact is not None:
        sanitized = _fnlog_redact(sanitized)
    return sanitized[:limit]


def _llm_diagnostic_origin(url: str) -> str:
    """网关路径、查询参数和用户信息都可能包含凭据，诊断只保留协议、主机和端口。"""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
        if parts.scheme not in ("http", "https") or not host:
            return "(无效地址)"
        if ":" in host:
            host = f"[{host}]"
        return _redact_text(f"{parts.scheme}://{host}" + (f":{port}" if port is not None else ""))
    except ValueError:
        return "(无效地址)"


def _elapsed_ms(started_monotonic: float) -> int:
    return max(0, int((time.monotonic() - started_monotonic) * 1000))


def _is_valid_json_text(text: str) -> bool:
    """判断模型正文（含常见 ```json 围栏）是否为合法 JSON。"""
    raw = (text or "").strip()
    if not raw:
        return False
    fenced = _JSON_BLOCK.search(raw)
    candidates = [fenced.group(1).strip()] if fenced else []
    candidates.append(raw)
    for item in candidates:
        try:
            json.loads(item)
            return True
        except Exception:
            continue
    return False


async def _llm_complete_with_meta(
    http_client: httpx.AsyncClient,
    prompt: str,
    *,
    temperature: float,
    system: str,
    caller: str = "recommend",
    ignore_no_provider_cooldown: bool = False,
) -> tuple[str, dict[str, Any]]:
    """chat/responses 双协议共享的请求、解析与诊断日志核心（issue #83 / #167）。

    返回 (content, meta)；失败抛 LLMFailure（携带稳定 reason 码与耗时、阶段、
    HTTP 状态与 usage 等诊断字段）。token 用量与失败都记入当日账本，
    达到每日上限时请求前即拦截。
    """
    base = llm_base_url()
    key = llm_api_key()
    model = llm_model()
    timeout_s = llm_timeout_s()
    max_tokens = llm_max_tokens()
    if not base or not key:
        logger.info(
            "[llm] skipped caller=%s reason=not-configured has_base=%s has_key=%s",
            caller, bool(base), bool(key),
        )
        raise LLMFailure("not-configured", stage="config", timeout_s=timeout_s)
    limit = llm_daily_token_limit()
    if not llm_usage.within_limit(limit):
        detail = f"当日 token 已达上限 {limit}，明日自动重置"
        llm_usage.record(None, "token-limit", detail, actual_request=False)
        logger.warning("[llm] blocked caller=%s reason=token-limit limit=%d", caller, limit)
        raise LLMFailure("token-limit", detail, stage="quota", timeout_s=timeout_s)
    cooldown_key = _no_provider_key()
    cooldown = no_provider_cooldown_remaining(cooldown_key)
    if cooldown > 0 and not ignore_no_provider_cooldown:
        # 上一轮已确认“无可用提供者”：冷却期内不发请求，也不增加请求计数。
        detail = (f"上游报告无可用提供者（no-provider），约 {int(cooldown) + 1} 秒内不再重试；"
                  "请核对模型名称、账号权限与服务商路由")
        logger.warning(
            "[llm] blocked caller=%s reason=no-provider cooldown_s=%.1f model=%s",
            caller, cooldown, model,
        )
        raise LLMFailure("no-provider", detail, code="no_provider", stage="no-provider", timeout_s=timeout_s)
    protocol, url = _llm_endpoint(base)
    payload: dict = {"model": model}
    if protocol == "responses":
        # 推理系模型（o 系/gpt-5 等）只接受默认 temperature，默认不发；
        # 确需控制时经 FNMUSIC_LLM_EXTRA_BODY 显式覆盖
        payload["input"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        payload["max_output_tokens"] = max_tokens
    else:
        payload["temperature"] = temperature
        payload["max_tokens"] = max_tokens
        payload["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
    extra = llm_extra_body()
    if extra:
        payload.update(extra)
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    safe_url = _llm_diagnostic_origin(url)
    extra_keys = ",".join(sorted(str(k) for k in extra.keys())) or "-"
    logger.info(
        "[llm] request caller=%s protocol=%s model=%s endpoint=%s timeout_s=%g max_tokens=%d extra_keys=%s prompt_chars=%d system_chars=%d",
        caller, protocol, model, safe_url, timeout_s, max_tokens, extra_keys, len(prompt), len(system),
    )
    started = time.monotonic()
    try:
        # HTTPX 的读超时针对单次读取，另设总时限，防止持续分段返回时越过配置值。
        async with asyncio.timeout(timeout_s):
            resp = await http_client.post(url, json=payload, headers=headers, timeout=timeout_s)
    except asyncio.CancelledError:
        # 请求已发出后被取消（配置变更/任务取消）：按实际尝试记一次账后原样抛出，
        # 绝不吞掉取消。取消不是模型失败，不覆盖“最近失败”原因。
        elapsed_ms = _elapsed_ms(started)
        llm_usage.record(None, actual_request=True, unknown_cause="transportError")
        logger.info(
            "[llm] cancelled caller=%s protocol=%s model=%s elapsed_ms=%d",
            caller, protocol, model, elapsed_ms,
        )
        raise
    except LLMFailure:
        raise
    except (httpx.TimeoutException, TimeoutError) as e:
        elapsed_ms = _elapsed_ms(started)
        if isinstance(e, TimeoutError):
            stage, detail = "total_timeout", f"超过请求总时限（配置 {timeout_s:g} 秒）"
        else:
            stage, phase = "timeout", "阶段未知"
            for exc_cls, stage_name, phase_label in _TIMEOUT_PHASE_MAP:
                if isinstance(e, exc_cls):
                    stage, phase = stage_name, phase_label
                    break
            detail = f"{phase}超时（配置 {timeout_s:g} 秒）"
        llm_usage.record(None, "timeout", detail, actual_request=True,
                         unknown_cause="transportError")
        logger.warning(
            "[llm] timeout caller=%s stage=%s configured_s=%g elapsed_ms=%d model=%s endpoint=%s",
            caller, stage, timeout_s, elapsed_ms, model, safe_url,
        )
        raise LLMFailure(
            "timeout", detail, stage=stage, elapsed_ms=elapsed_ms, timeout_s=timeout_s,
        ) from e
    except Exception as e:
        elapsed_ms = _elapsed_ms(started)
        safe_err = type(e).__name__
        llm_usage.record(None, "network", str(type(e).__name__), actual_request=True,
                         unknown_cause="transportError")
        logger.warning(
            "[llm] network_error caller=%s exc=%s elapsed_ms=%d model=%s endpoint=%s detail=%s",
            caller, type(e).__name__, elapsed_ms, model, safe_url, safe_err,
        )
        raise LLMFailure(
            "network", safe_err, stage="network", elapsed_ms=elapsed_ms, timeout_s=timeout_s,
        ) from e

    elapsed_ms = _elapsed_ms(started)
    if resp.status_code >= 400:
        # 网关错误正文可回显合成 URL 的路径/查询参数（其中可能有令牌或
        # 用户输入）。只解析正文中的结构化错误码和数字用量，正文永不进入
        # 日志、用量账本或 LLMFailure 诊断回执。
        error_body: object = None
        try:
            error_body = resp.json()
        except ValueError:
            error_body = None
        code = _llm_error_code(error_body)
        # 错误响应也可能带 usage（部分网关对已生成内容计费）：有就如实记入，
        # 拿不到才计入未知，绝不一律当成未知。
        usage = (_llm_usage(protocol, error_body) if isinstance(error_body, dict)
                 else {"prompt": 0, "completion": 0, "total": 0, "reasoning": 0, "unknown": True})
        is_unknown = bool(usage.get("unknown", False))
        detail = f"上游返回 HTTP {resp.status_code}"
        if code:
            detail += f"（错误码 {code}）"
        llm_usage.record(
            usage, f"http-{resp.status_code}", detail, actual_request=True,
            is_unknown_usage=is_unknown,
            unknown_cause="httpError" if is_unknown else None,
            failure_code=code,
        )
        if resp.status_code == 503 and code == "no_provider":
            _mark_no_provider(cooldown_key)
        logger.warning(
            "[llm] http_error caller=%s status=%d code=%s elapsed_ms=%d model=%s usage=%s",
            caller, resp.status_code, code or "-", elapsed_ms, model, usage,
        )
        raise LLMFailure(
            f"http-{resp.status_code}", detail, code=code,
            stage="http", elapsed_ms=elapsed_ms, http_status=resp.status_code,
            usage=usage, timeout_s=timeout_s,
        )
    _clear_no_provider(cooldown_key)
    try:
        body = resp.json()
    except ValueError:
        llm_usage.record(None, "bad-response", "响应不是合法 JSON", actual_request=True,
                         unknown_cause="invalidResponse")
        logger.warning(
            "[llm] bad_response caller=%s status=%d elapsed_ms=%d reason=invalid-json",
            caller, resp.status_code, elapsed_ms,
        )
        raise LLMFailure(
            "bad-response", "响应不是合法 JSON",
            stage="response", elapsed_ms=elapsed_ms, http_status=resp.status_code, timeout_s=timeout_s,
        ) from None
    if not isinstance(body, dict):
        llm_usage.record(None, "bad-response", "响应不是 JSON 对象", actual_request=True,
                         unknown_cause="invalidResponse")
        logger.warning(
            "[llm] bad_response caller=%s status=%d elapsed_ms=%d reason=non-object-json type=%s",
            caller, resp.status_code, elapsed_ms, type(body).__name__,
        )
        raise LLMFailure(
            "bad-response", "响应不是 JSON 对象",
            stage="response", elapsed_ms=elapsed_ms, http_status=resp.status_code, timeout_s=timeout_s,
        )
    usage = _llm_usage(protocol, body)
    is_unknown = bool(usage.get("unknown", False))
    # 结构损坏与“模型没输出正文”是两件事：前者归响应无效，后者归缺用量。
    missing_cause = "missingUsage" if _llm_structure_ok(protocol, body) else "invalidResponse"
    content, finish, status = _extract_llm_text(protocol, body)
    if not content.strip():
        # issue #83 核心：HTTP 200 但正文为空（推理 token 耗尽预算）必须显式失败，
        # 不能静默返回空列表让每日推荐无声退回本地。
        # empty-content 时 actual HTTP 尝试已发生，且消耗了 token，
        # 一次性记录 usage 与 failure，绝不重复记账 (actual_request=True)。
        detail = _empty_content_detail(protocol, finish, status, usage)
        llm_usage.record(usage, "empty-content", detail, actual_request=True,
                         is_unknown_usage=is_unknown,
                         unknown_cause=missing_cause if is_unknown else None)
        logger.warning(
            "[llm] empty_content caller=%s protocol=%s model=%s elapsed_ms=%d finish=%s status=%s usage=%s detail=%s",
            caller, protocol, model, elapsed_ms, finish or "-", status or "-", usage, _redact_text(detail, 240),
        )
        raise LLMFailure(
            "empty-content", detail,
            stage="empty", elapsed_ms=elapsed_ms, http_status=resp.status_code,
            usage=usage, timeout_s=timeout_s, finish_reason=finish, status=status,
        )
    llm_usage.record(usage, actual_request=True, is_unknown_usage=is_unknown,
                     unknown_cause=missing_cause if is_unknown else None)
    logger.info(
        "[llm] response_ok caller=%s protocol=%s model=%s elapsed_ms=%d finish=%s status=%s content_chars=%d prompt_tok=%d completion_tok=%d reasoning_tok=%d total_tok=%d unknown_usage=%s",
        caller, protocol, model, elapsed_ms, finish or "-", status or "-", len(content),
        usage.get("prompt", 0), usage.get("completion", 0), usage.get("reasoning", 0),
        usage.get("total", 0), is_unknown,
    )
    meta = {
        "protocol": protocol,
        "endpoint": safe_url,
        "model": model,
        "timeout_s": timeout_s,
        "max_tokens": max_tokens,
        "elapsed_ms": elapsed_ms,
        "http_status": resp.status_code,
        "usage": usage,
        "finish_reason": finish,
        "status": status,
        "content_chars": len(content),
    }
    return content, meta


async def _llm_complete(
    http_client: httpx.AsyncClient,
    prompt: str,
    *,
    temperature: float,
    system: str,
    caller: str = "recommend",
    ignore_no_provider_cooldown: bool = False,
) -> str:
    content, _ = await _llm_complete_with_meta(
        http_client, prompt, temperature=temperature, system=system,
        caller=caller, ignore_no_provider_cooldown=ignore_no_provider_cooldown,
    )
    return content


def _parse_daily_recommendations_or_raise(
    content: str, meta: dict[str, Any], caller: str,
) -> list[dict]:
    """统一解析推荐数组并记录诊断日志；失败补记 parse 原因并带完整元数据抛出。"""
    recs = parse_llm_recommendations(content)
    if not recs:
        detail = "正文未解析出候选歌曲"
        json_valid = _is_valid_json_text(content)
        # 正文已记账，这里只补充失败原因：不重复计数请求与 token。
        llm_usage.record(None, "parse", detail, actual_request=False)
        logger.warning(
            "[llm] parse_failed caller=%s kind=daily json_valid=%s content_chars=%d preview=%s",
            caller, json_valid, len(content), _redact_text(content, 180) or "-",
        )
        raise LLMFailure(
            "parse", detail,
            stage="parse",
            elapsed_ms=int(meta.get("elapsed_ms") or 0),
            http_status=meta.get("http_status"),
            usage=meta.get("usage"),
            timeout_s=float(meta.get("timeout_s") or 0.0),
            content_chars=len(content),
            finish_reason=str(meta.get("finish_reason") or ""),
            status=str(meta.get("status") or ""),
            json_valid=json_valid,
        )
    logger.info("[llm] parse_ok caller=%s kind=daily candidates=%d", caller, len(recs))
    return recs


async def call_llm(
    http_client: httpx.AsyncClient,
    prompt: str,
    *,
    caller: str = "daily",
    ignore_no_provider_cooldown: bool = False,
) -> list[dict]:
    content, meta = await _llm_complete_with_meta(
        http_client, prompt,
        temperature=0.8, system="你只输出合法 JSON 数组，不要 markdown。",
        caller=caller, ignore_no_provider_cooldown=ignore_no_provider_cooldown,
    )
    return _parse_daily_recommendations_or_raise(content, meta, caller)


async def call_llm_json(
    http_client: httpx.AsyncClient,
    prompt: str,
    *,
    caller: str = "liked",
) -> list | dict | None:
    content, meta = await _llm_complete_with_meta(
        http_client, prompt,
        temperature=0.2, system="你只输出合法 JSON，不要 markdown。",
        caller=caller,
    )
    stripped = content.strip()
    fenced = _JSON_BLOCK.search(stripped)
    if fenced:
        stripped = fenced.group(1).strip()
    try:
        parsed = json.loads(stripped)
    except ValueError as error:
        detail = f"正文不是合法 JSON: {error}"
        # 同 call_llm：正文已记账，这里只补充失败原因，不重复计数。
        llm_usage.record(None, "parse", detail, actual_request=False)
        logger.warning(
            "[llm] parse_failed caller=%s kind=json error=%s content_chars=%d preview=%s",
            caller, type(error).__name__, len(content), _redact_text(content, 180) or "-",
        )
        raise LLMFailure(
            "parse", detail,
            stage="parse",
            elapsed_ms=int(meta.get("elapsed_ms") or 0),
            http_status=meta.get("http_status"),
            usage=meta.get("usage"),
            timeout_s=float(meta.get("timeout_s") or 0.0),
            content_chars=len(content),
            finish_reason=str(meta.get("finish_reason") or ""),
            status=str(meta.get("status") or ""),
            json_valid=False,
        ) from error
    logger.info("[llm] parse_ok caller=%s kind=json type=%s", caller, type(parsed).__name__)
    return parsed


async def test_llm_config(http_client: httpx.AsyncClient) -> dict[str, Any]:
    """用当前已保存的大模型配置执行一次端到端推荐生成与 JSON 解析诊断。"""
    base = llm_base_url()
    protocol, endpoint = _llm_endpoint(base) if base else (llm_protocol(), "")
    timeout_s = llm_timeout_s()
    max_tokens = llm_max_tokens()
    daily_limit = llm_daily_token_limit()
    extra_keys = sorted(str(k) for k in llm_extra_body().keys())
    model = llm_model()
    budget_s = build_budget_s()
    budget_warning = (
        f"当前单次超时（{timeout_s:g} 秒）大于每日推荐默认总预算（{budget_s:g} 秒）；"
        f"用于每日推荐时，大模型层的可用时间会自动抬高到 {llm_tier_budget_s():g} 秒"
        "（单次超时 + 搜歌余量），无需调整 .env 中的 FNMUSIC_RECOMMEND_BUDGET_S。"
        if timeout_s > budget_s else ""
    )
    config_snapshot = {
        "protocol": protocol,
        "base_url": _llm_diagnostic_origin(base),
        "endpoint": _llm_diagnostic_origin(endpoint),
        "model": model,
        "timeout_s": timeout_s,
        "max_tokens": max_tokens,
        "daily_token_limit": daily_limit,
        "extra_body_keys": extra_keys,
    }
    prompt = build_llm_prompt(_LLM_TEST_PLAY_SEEDS, _LLM_TEST_FAV_SEEDS, count=10)
    started = time.monotonic()
    tested_at = time.time()
    try:
        content, meta = await _llm_complete_with_meta(
            http_client, prompt,
            temperature=0.8,
            system="你只输出合法 JSON 数组，不要 markdown。",
            caller="manual-test",
            ignore_no_provider_cooldown=True,
        )
        recs = _parse_daily_recommendations_or_raise(content, meta, "manual-test")
        elapsed_ms = int(meta.get("elapsed_ms") or _elapsed_ms(started))
        elapsed_s = round(elapsed_ms / 1000.0, 2)
        sample = [
            f"{item['title']} - {item['artist']}" if item.get("artist") else item["title"]
            for item in recs[:3]
        ]
        usage = meta.get("usage")
        logger.info(
            "[llm] manual_test_done ok=True stage=ok reason=ok within_timeout=True elapsed_ms=%d timeout_s=%g candidates=%d",
            elapsed_ms, timeout_s, len(recs),
        )
        return {
            "ok": True,
            "tested_at": tested_at,
            "elapsed_ms": elapsed_ms,
            "elapsed_s": elapsed_s,
            "timeout_s": timeout_s,
            "within_timeout": True,
            "stage": "ok",
            "phase_label": _LLM_STAGE_LABELS["ok"],
            "reason": "ok",
            "code": "",
            "http_status": meta.get("http_status"),
            "detail": "",
            "usage": usage,
            "parsed": {
                "json_valid": True,
                "candidate_count": len(recs),
                "sample": sample,
            },
            "config": config_snapshot,
            "budget_warning": budget_warning,
            "message": f"大模型测试通过：在 {elapsed_s:g} 秒内返回（超时上限 {timeout_s:g} 秒），解析出 {len(recs)} 首推荐候选",
        }
    except LLMFailure as exc:
        elapsed_ms = int(exc.elapsed_ms or _elapsed_ms(started))
        elapsed_s = round(elapsed_ms / 1000.0, 2)
        stage = exc.stage or exc.reason
        if exc.reason in ("not-configured", "token-limit", "no-provider"):
            within_timeout: bool | None = None
        elif exc.reason == "timeout":
            within_timeout = False
        else:
            within_timeout = True
        phase_label = (
            f"HTTP {exc.http_status} 错误"
            if stage == "http" and exc.http_status is not None
            else _LLM_STAGE_LABELS.get(stage, stage)
        )
        detail = _redact_text(exc.detail, 300)
        if exc.reason == "not-configured":
            detail = "Base URL 或 API Key 未保存完整，请填写并点击下方保存并生效后再测试"
        json_valid = bool(exc.json_valid) if exc.json_valid is not None else False
        logger.info(
            "[llm] manual_test_done ok=False stage=%s reason=%s within_timeout=%s elapsed_ms=%d timeout_s=%g candidates=0",
            stage, exc.reason, within_timeout, elapsed_ms, timeout_s,
        )
        return {
            "ok": False,
            "tested_at": tested_at,
            "elapsed_ms": elapsed_ms,
            "elapsed_s": elapsed_s,
            "timeout_s": timeout_s,
            "within_timeout": within_timeout,
            "stage": stage,
            "phase_label": phase_label,
            "reason": exc.reason,
            "code": exc.code,
            "http_status": exc.http_status,
            "detail": detail,
            "usage": exc.usage,
            "parsed": {
                "json_valid": json_valid,
                "candidate_count": 0,
                "sample": [],
            },
            "config": config_snapshot,
            "budget_warning": budget_warning,
            "message": f"大模型测试失败（{phase_label}）：{detail or exc.reason}",
        }
    except Exception as exc:
        elapsed_ms = _elapsed_ms(started)
        elapsed_s = round(elapsed_ms / 1000.0, 2)
        detail = _redact_text(str(exc), 300) or type(exc).__name__
        logger.warning(
            "[llm] manual_test_unexpected_error exc=%s elapsed_ms=%d detail=%s",
            type(exc).__name__, elapsed_ms, detail,
        )
        return {
            "ok": False,
            "tested_at": tested_at,
            "elapsed_ms": elapsed_ms,
            "elapsed_s": elapsed_s,
            "timeout_s": timeout_s,
            "within_timeout": True,
            "stage": "error",
            "phase_label": _LLM_STAGE_LABELS["error"],
            "reason": type(exc).__name__,
            "code": "",
            "http_status": None,
            "detail": detail,
            "usage": None,
            "parsed": {
                "json_valid": False,
                "candidate_count": 0,
                "sample": [],
            },
            "config": config_snapshot,
            "budget_warning": budget_warning,
            "message": f"大模型测试异常：{detail}",
        }


# ------------------------------------------------------- 音源原生推荐（平台 ID 直连） ---

def _netease_recommend_item(it: dict) -> dict:
    """netease 推荐/榜单详情行（batch_song_details 已过滤可播）-> 统一候选条目。"""
    sid = str(it.get("song_id") or it.get("id") or "")
    if not sid:
        return {}
    dur_ms = int(it.get("duration_ms") or 0)
    item = {
        "id": f"netease:{sid}",
        "source": "netease",
        "title": str(it.get("name") or it.get("song_name") or ""),
        "artist": str(it.get("artist") or ""),
        "album": str(it.get("album_name") or it.get("album") or ""),
        "duration_s": dur_ms / 1000.0,
        "ext": "flac" if (it.get("has_sq") or it.get("has_hr")) else "mp3",
        "cover_url": str(it.get("album_pic_url") or ""),
    }
    # issue #57：无 VIP 权益账号的 VIP 曲目行级标记（展示 [VIP] 前缀用）
    if it.get("needs_vip") is True:
        item["needs_vip"] = True
    return item


_musicbox_recommend_item = _netease_recommend_item


def _lx_recommend_item(it: dict) -> dict:
    """lxmusic 榜单条目 -> 统一候选条目（与 _search_keyword 的 lx 归一化一致）。"""
    tid = str(it.get("id") or "")
    if not tid:
        return {}
    return {
        "id": tid if tid.startswith("lx:") else f"lx:{tid}",
        "source": "lx",
        "title": str(it.get("title") or it.get("name") or ""),
        "artist": str(it.get("artist") or ""),
        "album": str(it.get("album") or ""),
        "duration_s": float(it.get("duration_s") or 0) or 0,
        "ext": str(it.get("ext") or "mp3") or "mp3",
        "cover_url": str(it.get("cover_url") or ""),
    }


def resolve_source_candidates(
    items: list[dict],
    build_track,
    limit: int = PLAYLIST_SIZE,
    exclude_guids: set[str] | None = None,
    exclude_ta: set[tuple[str, str]] | None = None,
) -> list[dict]:
    """音源原生推荐条目（已含平台 ID，无需搜索匹配）直转 Track，跳过排除项凑满 limit 首。"""
    skip_ids = set(exclude_guids or ())
    skip_ta = set(exclude_ta or ())
    out: list[dict] = []
    for pick in items:
        if len(out) >= limit:
            break
        if not isinstance(pick, dict):
            continue
        pid = str(pick.get("id") or "")
        guid = f"online:{pid}" if pid and not pid.startswith("online:") else pid
        ptitle = str(pick.get("title") or pick.get("name") or "")
        partist = str(pick.get("artist") or "")
        if (guid and guid in skip_ids) or (pid and pid in skip_ids):
            continue
        key = identity_key(ptitle, partist)
        if key != ("", "") and key in skip_ta:
            continue
        track = build_track(pick)
        tg = str(track.get("guid") or guid)
        tt, ta = str(track.get("title") or ptitle), str(track.get("artist") or partist)
        if tg and tg in skip_ids:
            continue
        tkey = identity_key(tt, ta)
        if tkey != ("", "") and tkey in skip_ta:
            continue
        track["recommendDimension"] = str(pick.get("dimension") or "")
        track["recommendReason"] = str(pick.get("reason") or "")
        out.append(track)
    return out


async def fetch_netease_recommend(
    client: httpx.AsyncClient, path: str, params: dict
) -> list[dict]:
    """调 netease 推荐端点，返回标准化候选；服务不可用/未登录/失败一律返回 []（跳级）。"""
    try:
        r = await client.get(path, params=params, timeout=15.0)
        if r.status_code != 200:
            logger.debug("netease %s http %s", path, r.status_code)
            return []
        data = r.json()
    except Exception as e:
        logger.debug("netease %s failed: %s", path, e)
        return []
    if not (isinstance(data, dict) and data.get("ok") is True):
        # 未登录/CLI 错误等结构化错误 -> 直接跳级
        logger.debug("netease %s not ok: %.120s", path, data)
        return []
    rows = data.get("data")
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    for it in rows:
        if isinstance(it, dict):
            item = _netease_recommend_item(it)
            if item:
                out.append(item)
    return out


fetch_musicbox_recommend = fetch_netease_recommend


async def fetch_lx_charts(client: httpx.AsyncClient, limit: int, sources: "list[str] | None" = None) -> list[dict]:
    """调 lxmusic 免登录榜单端点，返回标准化候选。

    sources：lx 平台白名单（None=不限制）。榜单仅支持 kg/wy/kw，
    与白名单交集为空时直接跳过 lx 榜单（不回退到全部平台）。
    """
    chart_sources: list[str] | None = None
    if sources is not None:
        chart_sources = [s for s in sources if s in ("kg", "wy", "kw")]
        if not chart_sources:
            return []
    params: dict = {"limit": limit}
    if chart_sources:
        params["sources"] = ",".join(chart_sources)
    try:
        r = await client.get("/api/v1/recommend", params=params, timeout=20.0)
        if r.status_code != 200:
            logger.debug("lx charts http %s", r.status_code)
            return []
        data = r.json()
    except Exception as e:
        logger.debug("lx charts failed: %s", e)
        return []
    rows = data.get("items") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    for it in rows:
        if isinstance(it, dict):
            item = _lx_recommend_item(it)
            if item:
                out.append(item)
    return out


def _match_score(item: dict, title: str, artist: str) -> int:
    it = str(item.get("title") or item.get("name") or "").strip().lower()
    ia = str(item.get("artist") or "").strip().lower()
    t = title.strip().lower()
    a = artist.strip().lower()
    score = 0
    if t and it == t:
        score += 12
    elif t and (t in it or it in t):
        score += 6
    if a and ia == a:
        score += 10
    elif a and (a in ia or ia in a):
        score += 5
    return score


async def _search_keyword(
    keyword: str,
    musicdl_client: httpx.AsyncClient | None,
    musicbox_client: httpx.AsyncClient | None,
    netease_enabled: bool,
    lx_client: httpx.AsyncClient | None = None,
    lx_enabled: bool = False,
    lx_sources: "list[str] | None" = None,
    netease_client: httpx.AsyncClient | None = None,
) -> list[dict]:
    active_netease = netease_client if netease_client is not None else musicbox_client
    async def _mb() -> list[dict]:
        if not (netease_enabled and active_netease):
            return []
        try:
            r = await active_netease.get(
                "/api/v1/search",
                params={"keyword": keyword, "limit": 5, "type": "song"},
                timeout=8.0,
            )
            if r.status_code != 200:
                return []
            data = r.json()
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return []
            out: list[dict] = []
            for it in rows:
                if not isinstance(it, dict):
                    continue
                sid = str(it.get("song_id") or it.get("id") or "")
                if not sid:
                    continue
                quality = str(it.get("quality") or "").upper()
                dur = float(it.get("duration") or 0) or 0
                if dur > 10_000:
                    dur = dur / 1000.0
                out.append({
                    "id": f"netease:{sid}",
                    "source": "netease",
                    "title": str(it.get("song_name") or it.get("title") or ""),
                    "artist": str(it.get("artist") or ""),
                    "album": str(it.get("album_name") or it.get("album") or ""),
                    "duration_s": dur,
                    "ext": "flac" if any(q in quality for q in ("SQ", "HR", "无损")) else "mp3",
                })
            return out
        except Exception as e:
            logger.debug("musicbox recommend search failed: %s", e)
            return []

    async def _mdl() -> list[dict]:
        if not musicdl_client:
            return []
        try:
            r = await musicdl_client.get(
                "/search",
                params={"keyword": keyword, "limit": 5},
                timeout=8.0,
            )
            if r.status_code != 200:
                return []
            data = r.json()
            rows = data.get("items") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return []
            return [x for x in rows if isinstance(x, dict)]
        except Exception as e:
            logger.debug("musicdl recommend search failed: %s", e)
            return []

    async def _lx() -> list[dict]:
        if not (lx_enabled and lx_client):
            return []
        try:
            params: dict = {"keyword": keyword, "limit": 5}
            if lx_sources:
                params["sources"] = ",".join(lx_sources)
            r = await lx_client.get(
                "/api/v1/search",
                params=params,
                timeout=8.0,
            )
            if r.status_code != 200:
                return []
            data = r.json()
            rows = data.get("items") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return []
            out: list[dict] = []
            for it in rows:
                if not isinstance(it, dict):
                    continue
                tid = str(it.get("id") or "")
                if not tid:
                    continue
                out.append({
                    "id": tid if tid.startswith("lx:") else f"lx:{tid}",
                    "source": "lx",
                    "title": str(it.get("title") or it.get("name") or ""),
                    "artist": str(it.get("artist") or ""),
                    "album": str(it.get("album") or ""),
                    "duration_s": float(it.get("duration_s") or 0) or 0,
                    "ext": str(it.get("ext") or "mp3") or "mp3",
                    "cover_url": str(it.get("cover_url") or ""),
                })
            return out
        except Exception as e:
            logger.debug("lxmusic recommend search failed: %s", e)
            return []

    jobs = [asyncio.create_task(coro) for coro in (_mb(), _mdl(), _lx())]
    try:
        for fut in asyncio.as_completed(jobs):
            try:
                items = await fut
            except Exception:
                continue
            if items:
                return items
        return []
    finally:
        for t in jobs:
            if not t.done():
                t.cancel()


async def verify_track_playable(
    track: dict,
    musicdl_client: httpx.AsyncClient | None,
    musicbox_client: httpx.AsyncClient | None,
    lx_client: httpx.AsyncClient | None,
    netease_client: httpx.AsyncClient | None = None,
) -> bool:
    """issue #23：推荐曲目入列前的逐首可播校验（短预算，只验存在性）。

    - netease：解析直链，data.url 非空即通过（quality 用最便宜的
      standard 档，实际播放仍走完整音质阶梯与降档）
    - lx：lxmusic /api/v1/track/url 解析直链；服务端解析成功即已含 Range
      探活（900s 探活缓存复用，后续正式播放反而更快）
    - musicdl：/stream Range 首 KB 头部探活（200/206 且非文本/JSON）
    任何源校验异常一律按"不可播"处理——推荐宁缺毋滥，播放失败自动跳歌的
    体验远差于列表少几首。
    """
    guid = str(track.get("guid") or "")
    parts = guid.split(":")
    if len(parts) < 3 or parts[0] != "online":
        return True  # 非在线条目（理论不会出现）不拦截
    src = parts[1]
    timeout = verify_timeout_s()
    active_netease = netease_client if netease_client is not None else musicbox_client
    try:
        if src == "netease":
            if active_netease is None:
                return True
            r = await active_netease.get(
                f"/api/v1/song/{parts[2]}/url",
                params={"quality": "standard"}, timeout=timeout,
            )
            if r.status_code != 200:
                return False
            body = r.json()
            data = body.get("data") if isinstance(body, dict) else None
            return bool(isinstance(data, dict) and data.get("url"))
        if src == "lx":
            if lx_client is None:
                return True
            r = await lx_client.get(
                "/api/v1/track/url",
                params={"id": ":".join(parts[2:]), "quality": "standard"},
                timeout=timeout,
            )
            if r.status_code != 200:
                return False
            body = r.json()
            data = body.get("data") if isinstance(body, dict) else None
            return bool(isinstance(data, dict) and data.get("url"))
        # musicdl 搜索编号本身带平台前缀，例如 migu:123；GUID 为 online:migu:123。
        # 服务端缓存键是完整编号。这里只去掉 online:，与播放路径一致。
        # 不从 proxy.app 导入 song_id_from_online_guid，避免 recommend 与 app 循环依赖。
        if musicdl_client is None:
            return True
        song_id = guid[len("online:"):]
        r = await musicdl_client.send(
            musicdl_client.build_request(
                "GET", "/stream",
                params={"id": song_id, "proxy": "true"},
                headers={"Range": "bytes=0-1023", "Accept-Encoding": "identity"},
            ),
            stream=True,
        )
        try:
            ctype = r.headers.get("content-type", "").lower()
            return r.status_code in (200, 206) and "text/" not in ctype and "json" not in ctype
        finally:
            await r.aclose()
    except Exception as e:
        logger.debug("verify playable failed for %s: %s", guid, e)
        return False


async def resolve_recommendations(
    recs: list[dict],
    musicdl_client: httpx.AsyncClient | None,
    musicbox_client: httpx.AsyncClient | None,
    netease_enabled: bool,
    build_track,
    limit: int = PLAYLIST_SIZE,
    exclude_guids: set[str] | None = None,
    exclude_ta: set[tuple[str, str]] | None = None,
    lx_client: httpx.AsyncClient | None = None,
    lx_enabled: bool = False,
    lx_sources: "list[str] | None" = None,
    on_track=None,
    should_stop=None,
) -> list[dict]:
    """把候选歌名检索成可播放的在线 Track，跳过已收藏，凑满 limit 首。

    issue #23：每首入列前做可播校验（verify_track_playable），失败换下一候选。
    issue #29：on_track(track) 每入列一首即回调（供上层渐进 checkpoint 落盘，
    超时中断不再整块丢弃已完成部分）；should_stop() 为真时停止消费后续候选。
    """
    skip_ids = set(exclude_guids or ())
    skip_ta = set(exclude_ta or ())
    verify = verify_playable_enabled()
    out: list[dict] = []
    seen_ids: set[str] = set()
    seen_ta: set[tuple[str, str]] = set()
    sem = asyncio.Semaphore(search_concurrency())

    def _excluded(guid: str, title: str, artist: str) -> bool:
        if guid and guid in skip_ids:
            return True
        key = identity_key(title, artist)
        return key != ("", "") and key in skip_ta

    async def one(rec: dict) -> list[dict]:
        title = rec.get("title") or ""
        artist = rec.get("artist") or ""
        keyword = " ".join(x for x in (artist, title) if x).strip() or title
        interval = search_interval_s()
        async with sem:
            if interval > 0:
                await asyncio.sleep(interval)
            items = await _search_keyword(
                keyword, musicdl_client, musicbox_client, netease_enabled,
                lx_client=lx_client, lx_enabled=lx_enabled, lx_sources=lx_sources,
            )
        if not items and artist:
            async with sem:
                if interval > 0:
                    await asyncio.sleep(interval)
                items = await _search_keyword(
                    artist, musicdl_client, musicbox_client, netease_enabled,
                    lx_client=lx_client, lx_enabled=lx_enabled, lx_sources=lx_sources,
                )
        if not items:
            return []
        ranked = sorted(items, key=lambda it: _match_score(it, title, artist), reverse=True)
        want = 1 if title else 3
        found: list[dict] = []
        for pick in ranked:
            if not isinstance(pick, dict):
                continue
            pid = str(pick.get("id") or "")
            guid = f"online:{pid}" if pid and not str(pid).startswith("online:") else pid
            ptitle = str(pick.get("title") or pick.get("name") or "")
            partist = str(pick.get("artist") or "")
            if _excluded(guid, ptitle, partist) or _excluded(pid, ptitle, partist):
                continue
            track = build_track(pick)
            tg = str(track.get("guid") or guid)
            tt, ta = str(track.get("title") or ptitle), str(track.get("artist") or partist)
            if _excluded(tg, tt, ta):
                continue
            if verify and not await verify_track_playable(
                track, musicdl_client, musicbox_client, lx_client,
            ):
                continue
            if rec.get("genre") and isinstance(track.get("genres"), list) and not track["genres"]:
                track["genres"] = [rec["genre"]]
            track["recommendDimension"] = rec.get("dimension") or ""
            track["recommendReason"] = rec.get("reason") or ""
            found.append(track)
            if len(found) >= want:
                break
        return found

    tasks = [asyncio.create_task(one(rec)) for rec in recs]
    try:
        for fut in asyncio.as_completed(tasks):
            if should_stop and should_stop():
                break
            try:
                tracks = await fut
            except Exception as e:
                logger.debug("resolve rec failed: %s", e)
                continue
            for track in tracks or []:
                guid = str(track.get("guid") or "")
                ta = identity_key(str(track.get("title") or ""), str(track.get("artist") or ""))
                if guid in seen_ids or guid in skip_ids:
                    continue
                if ta != ("", "") and (ta in seen_ta or ta in skip_ta):
                    continue
                seen_ids.add(guid)
                if ta != ("", ""):
                    seen_ta.add(ta)
                out.append(track)
                if on_track is not None:
                    try:
                        on_track(track)
                    except Exception as e:
                        logger.debug("on_track callback failed: %s", e)
                if len(out) >= limit:
                    break
            if len(out) >= limit:
                break
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
    return out


def stamp_playlist_tracks(tracks: list[dict], now: int | None = None) -> list[dict]:
    ts = int(now or time.time())
    out: list[dict] = []
    for t in tracks:
        item = dict(t)
        item.setdefault("createdAt", ts)
        item.setdefault("updatedAt", ts)
        item.setdefault("isFavorite", False)
        item.setdefault("isCue", False)
        item.setdefault("accessStatus", 0)
        item.setdefault("year", None)
        item.setdefault("discNo", None)
        item.setdefault("trackNo", None)
        item.setdefault("isrc", "")
        artists = item.get("artists")
        if isinstance(artists, list):
            shaped = []
            for a in artists:
                if not isinstance(a, dict):
                    continue
                aa = dict(a)
                aa.setdefault("guid", aa.get("guid") or f"{item.get('guid')}:artist")
                aa.setdefault("coverId", aa.get("guid"))
                aa.setdefault("createdAt", ts)
                aa.setdefault("updatedAt", ts)
                shaped.append(aa)
            item["artists"] = shaped
        album = item.get("album")
        if isinstance(album, dict):
            alb = dict(album)
            alb.setdefault("createdAt", ts)
            alb.setdefault("updatedAt", ts)
            alb.setdefault("releaseDate", "")
            alb.setdefault("barcode", "")
            item["album"] = alb
        out.append(item)
    return out


def _dedupe_extend(base: list[dict], extra: list[dict], limit: int) -> list[dict]:
    seen_ids = {str(t.get("guid") or "") for t in base}
    seen_ta = {identity_key(str(t.get("title") or ""), str(t.get("artist") or "")) for t in base}
    out = list(base)
    for track in extra:
        guid = str(track.get("guid") or "")
        ta = identity_key(str(track.get("title") or ""), str(track.get("artist") or ""))
        if guid and guid in seen_ids:
            continue
        if ta != ("", "") and ta in seen_ta:
            continue
        seen_ids.add(guid)
        if ta != ("", ""):
            seen_ta.add(ta)
        out.append(track)
        if len(out) >= limit:
            break
    return out[:limit]


def cache_path(user_guid: str, day: str, kind: str = "daily") -> str:
    kind = "hot" if kind == "hot" else "daily"
    return os.path.join(recommend_cache_dir(), _safe_user_name(user_guid), f"{kind}-{day}.json")


def fallback_cache_path(user_guid: str, day: str, kind: str = "daily") -> str:
    """issue #57 升级过渡兜底：版本变化失效当日缓存时重命名保留的旧 bundle。"""
    return cache_path(user_guid, day, kind)[:-len(".json")] + ".fallback.json"


def _load_bundle_file(path: str, day: str, expected_strategy: str | None = None) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        if str(data.get("day") or "") != day:
            return None
        if data.get("status") not in ("ready", "partial"):
            return None
        if (expected_strategy is not None
                and str(data.get("strategy") or "source") != expected_strategy):
            return None
        tracks = data.get("tracks")
        if not isinstance(tracks, list) or not tracks:
            return None
        return data
    except Exception as e:
        logger.warning("failed to load recommend cache: %s", e)
    return None


def load_daily_cache(user_guid: str, day: str, kind: str = "daily") -> dict | None:
    strategy = daily_strategy() if kind == "daily" else None
    data = _load_bundle_file(cache_path(user_guid, day, kind), day, strategy)
    if data and data.get("guid") and data["guid"] != recommend_playlist_guid(kind, day, user_guid):
        return None
    return data


def load_fallback_daily_cache(user_guid: str, day: str, kind: str = "daily") -> dict | None:
    """读取升级过渡兜底 bundle（新版当日缓存建成前的新旧衔接数据源）。"""
    strategy = daily_strategy() if kind == "daily" else None
    data = _load_bundle_file(fallback_cache_path(user_guid, day, kind), day, strategy)
    if data and data.get("guid") and data["guid"] != recommend_playlist_guid(kind, day, user_guid):
        return None
    return data


def save_daily_cache(user_guid: str, day: str, payload: dict, kind: str = "daily") -> None:
    _atomic_write_json(cache_path(user_guid, day, kind), payload)


def purge_stale_daily_cache(user_guid: str, keep_day: str) -> None:
    folder = os.path.join(recommend_cache_dir(), _safe_user_name(user_guid))
    if not os.path.isdir(folder):
        return
    keep = {f"daily-{keep_day}.json", f"hot-{keep_day}.json"}
    fallback_keep = {f"daily-{keep_day}.fallback.json", f"hot-{keep_day}.fallback.json"}
    for name in os.listdir(folder):
        if not name.endswith(".json") or name in keep or name == "liked.json":
            continue
        path = os.path.join(folder, name)
        # issue #57：当日 fallback 只在新版当日缓存已建成时清理（升级过渡兜底），
        # 否则保留——新 bundle 建成前它是推荐歌单不缺席的唯一数据源。
        if name in fallback_keep:
            fresh = name[: -len(".fallback.json")] + ".json"
            if not os.path.exists(os.path.join(folder, fresh)):
                continue
        try:
            os.remove(path)
            logger.info("purged stale daily recommend %s", path)
        except Exception as e:
            logger.warning("failed to purge %s: %s", path, e)


def invalidate_today_cache_all_users(keep_fallback: bool = False) -> int:
    """issue #22：音源集合变化后，清掉所有用户当日 daily/hot 推荐缓存。

    切换音源（网易↔洛雪等）后旧缓存里的曲目可能已不可播（音源禁用/白名单
    变化），当日缓存必须失效，下次打开歌单按新音源重建。返回删除的文件数。
    keep_fallback=True（issue #57 版本变化失效专用）：当日缓存不删除而是重命名
    为 .fallback.json 保留——升级重启后新歌单重建期间推荐歌单回退旧 bundle 过渡，
    不再空等空窗（曲目可播性不受版本影响，且下发时会重新登记标签焐热 songInfo）。
    """
    root = recommend_cache_dir()
    try:
        users = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
    except OSError:
        return 0
    day = today_key()
    removed = 0
    for user in users:
        folder = os.path.join(root, user)
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            targets = (f"daily-{day}.json", f"hot-{day}.json")
            if not keep_fallback:
                # 切源失效：同日升级 fallback 一并删除（旧曲目可能已不可播）
                targets = targets + (f"daily-{day}.fallback.json", f"hot-{day}.fallback.json")
            if name not in targets:
                continue
            path = os.path.join(folder, name)
            if keep_fallback:
                fallback = path[: -len(".json")] + ".fallback.json"
                try:
                    os.replace(path, fallback)
                    removed += 1
                    logger.info("invalidated recommend cache (kept as upgrade fallback): %s", fallback)
                    continue
                except OSError as e:
                    logger.warning("failed to keep fallback %s: %s", fallback, e)
            try:
                os.remove(path)
                removed += 1
                logger.info("invalidated recommend cache (source set changed): %s", path)
            except Exception as e:
                logger.warning("failed to invalidate %s: %s", path, e)
    # 音源名额一并释放：音源集合变了，"当天第一个用户"需要重新竞争
    slot = source_slot_path(day)
    try:
        if os.path.exists(slot):
            os.remove(slot)
            removed += 1
            logger.info("released daily source slot (source set changed): %s", slot)
    except Exception as e:
        logger.warning("failed to release source slot: %s", e)
    return removed


# ---- 每日推荐"音源名额"：网易日推每天只有一份内容，只允许当天第一个用户使用 ----
# 名额 marker 落盘（跨重启有效）：recommend_cache/_source-slot-<day>.json；
# 进程内 asyncio.Lock 收敛并发构建下"查名额→抓取→占名额"的竞态窗口。
_SOURCE_SLOT_LOCK = asyncio.Lock()


def source_slot_path(day: str | None = None) -> str:
    return os.path.join(recommend_cache_dir(), f"_source-slot-{day or today_key()}.json")


def read_source_slot(day: str | None = None) -> dict | None:
    path = source_slot_path(day)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and str(data.get("day") or "") == (day or today_key()):
            return data
    except Exception as e:
        logger.warning("failed to read daily source slot: %s", e)
    return None


def source_slot_claimed(day: str | None = None) -> bool:
    return read_source_slot(day) is not None


def claim_source_slot(day: str | None, user_guid: str) -> bool:
    """占用当日音源名额。已被占用返回 False（幂等，不覆盖先占者）。"""
    day = day or today_key()
    if source_slot_claimed(day):
        return False
    ok = _atomic_write_json(source_slot_path(day), {
        "day": day,
        "kind": "daily",
        "claimedBy": _safe_user_name(user_guid),
        "at": int(time.time()),
    })
    return ok


def purge_stale_source_slots(keep_day: str) -> None:
    """清掉非当日的音源名额 marker（与 purge_stale_daily_cache 同生命周期）。"""
    root = recommend_cache_dir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not (name.startswith("_source-slot-") and name.endswith(".json")):
            continue
        if name == f"_source-slot-{keep_day}.json":
            continue
        path = os.path.join(root, name)
        try:
            os.remove(path)
            logger.info("purged stale daily source slot %s", path)
        except Exception as e:
            logger.warning("failed to purge source slot %s: %s", path, e)


# 每用户最近一次推荐歌单构建结果（仅供 /_ext/healthz 观测，非持久化）
_LAST_DAILY_INFO: dict[str, dict] = {}


def _remember_daily_result(user_guid: str, payload: dict) -> None:
    kind = str(payload.get("kind") or "daily")
    _LAST_DAILY_INFO[f"{user_guid}:{kind}"] = {
        "user": user_guid,
        "kind": kind,
        "day": payload.get("day"),
        "status": payload.get("status"),
        "tiers": list(payload.get("tiers") or []),
        "tierFailures": list(payload.get("tierFailures") or []),
        "trackCount": len(payload.get("tracks") or []),
    }


def last_recommend_summary() -> dict:
    return {user: dict(info) for user, info in _LAST_DAILY_INFO.items()}


def build_playlist_record(
    guid: str,
    name: str,
    cover_id: str | None,
    track_count: int,
    created_at: int | None = None,
) -> dict:
    ts = created_at or int(time.time())
    return {
        "guid": guid,
        "name": name,
        "coverId": cover_id or guid,
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": track_count,
        "isDaily": True,
    }


def playlist_display_name(kind: str, day: str | None = None) -> str:
    if kind == "liked":
        return "猜你喜欢"
    if kind == "hot":
        return "热门推荐"
    day = day or today_key()
    return f"每日推荐 {day[4:6]}-{day[6:8]}"


def empty_daily_bundle(user_guid: str, kind: str = "daily") -> dict:
    kind = kind if kind in ("hot", "liked") else "daily"
    day = today_key()
    guid = recommend_playlist_guid(kind, day, user_guid)
    playlist = build_playlist_record(
        guid=guid,
        name=playlist_display_name(kind, day),
        cover_id=guid,
        track_count=0,
    )
    return {
        "day": day,
        "kind": kind,
        "guid": guid,
        "playlist": playlist,
        "tracks": [],
        "seedCount": 0,
        "builtAt": int(time.time()),
    }


async def get_or_build_daily(
    user_guid: str,
    musicdl_client: httpx.AsyncClient | None,
    musicbox_client: httpx.AsyncClient | None,
    llm_http: httpx.AsyncClient | None,
    build_track,
    netease_enabled: bool,
    extra_seeds: list[dict] | None = None,
    favorite_items: list[dict] | None = None,
    lx_client: httpx.AsyncClient | None = None,
    lx_enabled: bool = False,
    lx_sources: "list[str] | None" = None,
    recommend_hot: bool = True,
    recommend_daily: bool = True,
    kind: str = "daily",
    publication_guard=None,
    netease_client: httpx.AsyncClient | None = None,
) -> dict:
    active_netease = netease_client if netease_client is not None else musicbox_client
    kind = "hot" if kind == "hot" else "daily"
    day = today_key()
    guid = recommend_playlist_guid(kind, day, user_guid)

    strategy = daily_strategy()

    def current() -> bool:
        return ((kind != "daily" or daily_strategy() == strategy)
                and (publication_guard is None or publication_guard() is True))

    if not current():
        return empty_daily_bundle(user_guid, kind)
    purge_stale_daily_cache(user_guid, day)
    if kind == "daily":
        purge_stale_source_slots(day)
    cached = load_daily_cache(user_guid, day, kind)
    existing = list(cached.get("tracks") or []) if cached else []
    if len(existing) >= PLAYLIST_SIZE:
        _remember_daily_result(user_guid, cached)
        return cached

    if kind == "hot":
        # 热门歌单：榜单原味，不排除已收藏/最近播放，也不用种子（不走 llm/fallback）
        play_seeds: list[dict] = []
        fav_seeds: list[dict] = []
        exclude_guids, exclude_ta = set(), set()
    else:
        local_seeds = read_local_recent_tracks(music_db_path(), user_guid, SEED_LIMIT)
        online_seeds = seeds_from_online_history(user_guid)
        local_favs = read_local_favorite_tracks(music_db_path(), user_guid)
        online_favs = [x for x in (favorite_items or []) if isinstance(x, dict)]
        fav_seeds = []
        for it in online_favs + local_favs:
            title, artist = _item_title_artist(it)
            album = ""
            track = it.get("track") if isinstance(it.get("track"), dict) else it
            if isinstance(track.get("album"), dict):
                album = str(track["album"].get("name") or "")
            elif track.get("albumName"):
                album = str(track.get("albumName") or "")
            elif track.get("album"):
                album = str(track.get("album") or "")
            fav_seeds.append({
                "guid": str(it.get("guid") or track.get("guid") or ""),
                "title": title,
                "artist": artist,
                "album": album,
                "genre": "",
                "language": infer_language(title, artist, album),
                "playedAt": int(it.get("createdAt") or it.get("playedAt") or 0),
                "source": "favorite",
            })
        play_seeds = merge_recent_seeds(local_seeds, online_seeds, extra_seeds, SEED_LIMIT)
        exclude_guids, exclude_ta = collect_exclude_sets(play_seeds, fav_seeds, extra_seeds, online_favs, local_favs)
    if existing:
        exclude_guids = exclude_guids | {str(t.get("guid") or "") for t in existing}
        exclude_ta = exclude_ta | {
            identity_key(str(t.get("title") or ""), str(t.get("artist") or "")) for t in existing
        }

    async def from_netease_daily(on_track=None, should_stop=None) -> list[dict]:
        # 网易每日推荐每天只有一份内容：仅当天第一个构建的用户可用（占用"音源
        # 名额"），其余用户由 llm / local-random 生成各自不同的每日推荐。
        # 锁内二次检查名额，抓取成功即占名额（列表已生成过一次，即便被当前
        # 用户的排除集过滤空也不再给后来用户重复使用）。
        if not (recommend_daily and netease_enabled and active_netease):
            return []
        if source_slot_claimed(day):
            return []
        async with _SOURCE_SLOT_LOCK:
            if source_slot_claimed(day):
                return []
            items = await fetch_netease_recommend(
                active_netease, "/api/v1/recommend/songs", {"limit": NETEASE_DAILY_LIMIT}
            )
            if not current():
                return []
            if items and claim_source_slot(day, user_guid):
                logger.info(
                    "daily source slot claimed by %s (%d candidates)", user_guid, len(items)
                )
        if not items:
            return []
        return resolve_source_candidates(items, build_track, PLAYLIST_SIZE, exclude_guids, exclude_ta)

    async def from_netease_charts(on_track=None, should_stop=None) -> list[dict]:
        if not (recommend_hot and netease_enabled and active_netease):
            return []
        # issue #55：网易榜单按日轮换（热歌/新歌/飙升），拉空回退主榜热歌
        idx = netease_chart_index_for_day(day)
        items = await fetch_netease_recommend(
            active_netease, "/api/v1/toplist",
            {"index": idx, "limit": CHART_FETCH_COUNT},
        )
        if not items and idx != NETEASE_TOPLIST_INDEX:
            items = await fetch_netease_recommend(
                active_netease, "/api/v1/toplist",
                {"index": NETEASE_TOPLIST_INDEX, "limit": CHART_FETCH_COUNT},
            )
        if not items:
            return []
        return resolve_source_candidates(
            day_shifted(items, day, "nm-charts"), build_track, PLAYLIST_SIZE, exclude_guids, exclude_ta)

    async def from_lx_charts(on_track=None, should_stop=None) -> list[dict]:
        if not (recommend_hot and lx_enabled and lx_client):
            return []
        items = await fetch_lx_charts(lx_client, CHART_FETCH_COUNT, sources=lx_sources)
        if not items:
            return []
        return resolve_source_candidates(
            day_shifted(items, day, "lx-charts"), build_track, PLAYLIST_SIZE, exclude_guids, exclude_ta)

    async def from_llm(on_track=None, should_stop=None) -> list[dict]:
        # 明确启用时所有用户的第一优先级；否则作为网易日推不可用后的个人化补充。
        if llm_http is None or not llm_daily_enabled() or not recommend_daily:
            return []
        started = time.monotonic()
        recs = await call_llm(
            llm_http, build_llm_prompt(play_seeds, fav_seeds[:40], llm_candidate_count())
        )
        if not recs or not current():
            return []
        resolved = await resolve_recommendations(
            recs, musicdl_client, musicbox_client, netease_enabled, build_track,
            PLAYLIST_SIZE, exclude_guids, exclude_ta,
            lx_client=lx_client, lx_enabled=lx_enabled, lx_sources=lx_sources,
            on_track=on_track, should_stop=should_stop,
        )
        logger.info(
            "[llm] daily_tier_done user=%s play_seeds=%d fav_seeds=%d candidates=%d resolved=%d elapsed_ms=%d",
            user_guid, len(play_seeds), len(fav_seeds[:40]), len(recs), len(resolved), _elapsed_ms(started),
        )
        return resolved

    async def from_local_random(on_track=None, should_stop=None) -> list[dict]:
        # 本地曲库兜底：无需网络，只读官方库按账户播放历史随机选"最近没听过"
        # 的本地现存曲目；音源与大模型都不可用（或不足 20 首）时保证仍有内容
        if not recommend_daily:
            return []
        rows = read_local_random_tracks(
            music_db_path(), user_guid, PLAYLIST_SIZE, exclude_guids, exclude_ta
        )
        return [build_local_track(r) for r in rows]

    tracks = list(existing)
    t0 = time.monotonic()
    contributing: list[str] = []
    # issue #29：tier 中断原因（timeout/异常）随 payload 落盘并进 healthz，
    # 不再静默空列表；空结果时用户能在 /_ext/healthz 里看到是谁断了
    tier_failures: list[str] = []

    def _save_checkpoint() -> None:
        if not current() or not tracks:
            return
        stamped = stamp_playlist_tracks(tracks[:PLAYLIST_SIZE])
        cover_id = guid
        pl = build_playlist_record(
            guid=guid,
            name=playlist_display_name(kind, day),
            cover_id=cover_id,
            track_count=len(stamped),
        )
        cp = {
            "day": day,
            "kind": kind,
            "guid": guid,
            "status": "ready" if len(stamped) >= PLAYLIST_SIZE else "partial",
            "playlist": pl,
            "tracks": stamped,
            "tiers": list(contributing),
            "tierFailures": list(tier_failures),
            "seedCount": len(play_seeds),
            "favoriteCount": len(fav_seeds),
            "builtAt": int(time.time()),
            "strategy": strategy if kind == "daily" else None,
        }
        save_daily_cache(user_guid, day, cp, kind)

    last_progress_cp = 0.0

    def _save_checkpoint_throttled() -> None:
        # 渐进落盘节流：至少间隔 2s，避免每首歌刷一次磁盘
        nonlocal last_progress_cp
        now = time.monotonic()
        if now - last_progress_cp >= 2.0:
            last_progress_cp = now
            _save_checkpoint()

    def _cur_keys() -> tuple[set[str], set[tuple[str, str]]]:
        guids = {str(t.get("guid") or "") for t in tracks}
        tas = {identity_key(str(t.get("title") or ""), str(t.get("artist") or "")) for t in tracks}
        return guids, tas

    async def run_tier(name: str, tier_factory) -> None:
        """执行单层构建。issue #29 重构：

        - 渐进：llm 层逐首经 _emit 入列并节流 checkpoint，wait_for 超时
          只中断"后续候选"，已完成部分不丢；
        - 可见：层失败 debug→warning，原因记入 tier_failures 落盘 + healthz。
        """
        nonlocal tracks
        if not current() or len(tracks) >= PLAYLIST_SIZE:
            return
        # issue #182：大模型层至少分到「单次超时 + 搜歌余量」，总预算不够时自动抬高
        budget = llm_tier_budget_s() if name == "llm" else build_budget_s()
        remaining = budget - (time.monotonic() - t0)
        if remaining <= 0:
            tier_failures.append(f"{name}:no-budget")
            logger.warning("daily recommend tier %s skipped: no budget left (budget=%.1fs)", name, budget)
            return
        # 本层截止时间：保护预算扩展的是这一层的可用时间，should_stop 也必须对齐它，
        # 否则 fallback 层一启动就因"全局预算已耗尽"立即自停（保护预算形同虚设）
        tier_deadline = time.monotonic() + remaining
        added = 0

        def _emit(track: dict) -> None:
            nonlocal added
            if not current() or len(tracks) >= PLAYLIST_SIZE:
                return
            cur_guids, cur_ta = _cur_keys()
            tg = str(track.get("guid") or "")
            tta = identity_key(str(track.get("title") or ""), str(track.get("artist") or ""))
            if tg and tg in cur_guids:
                return
            if tta != ("", "") and tta in cur_ta:
                return
            tracks.append(track)
            added += 1
            if name not in contributing:
                contributing.append(name)
            _save_checkpoint_throttled()

        def _should_stop() -> bool:
            return not current() or len(tracks) >= PLAYLIST_SIZE or time.monotonic() >= tier_deadline

        try:
            # Python 3.13 wait_for may execute a coroutine inline. A tier that
            # completes synchronously can then publish before its call_soon
            # config-reload callback invalidates this generation. Give the tier
            # its own task so queued invalidation runs before we consume its
            # result; current() below still rejects cancellation races.
            tier_task = asyncio.create_task(
                tier_factory(on_track=_emit, should_stop=_should_stop)
            )
            chunk = await asyncio.wait_for(tier_task, timeout=remaining)
        except asyncio.TimeoutError:
            tier_failures.append(f"{name}:timeout")
            logger.warning(
                "daily recommend tier %s timeout (remaining=%.1fs, 已渐进入列 %d 首)", name, remaining, added,
            )
            if added:
                _save_checkpoint()
            return
        except LLMFailure as e:
            # issue #83：LLM 失败不再静默，稳定原因码进入 tierFailures 落盘 + healthz
            tier_failures.append(f"{name}:{e.reason}")
            logger.warning("daily recommend tier %s llm failure %s: %s（已渐进入列 %d 首）",
                           name, e.reason, e.detail, added)
            if added:
                _save_checkpoint()
            return
        except Exception as e:
            tier_failures.append(f"{name}:{type(e).__name__}")
            logger.warning("daily recommend tier %s failed (已渐进入列 %d 首): %s", name, added, e)
            if added:
                _save_checkpoint()
            return
        if not current():
            return
        if chunk:
            before = len(tracks)
            tracks = _dedupe_extend(tracks, chunk, PLAYLIST_SIZE)
            if len(tracks) > before:
                if name not in contributing:
                    contributing.append(name)
                _save_checkpoint()

    # 每日推荐链（按账户隔离）：LLM 明确启用且接口完整时所有用户优先生成个人
    # 推荐；否则网易真每日推荐（每天仅第一个用户，占用音源名额）-> LLM ->
    # 本地曲库随机兜底（最近没听过优先）；
    # 热门推荐链：网易热歌榜 -> lx 免登录榜单。每级不足 20 首由下一级补齐。
    # FNMUSIC_RECOMMEND_DAILY / FNMUSIC_RECOMMEND_HOT 分别门控两条链的构建。
    if kind == "hot":
        await run_tier("netease-charts", from_netease_charts)
        await run_tier("lx-charts", from_lx_charts)
    elif recommend_daily:
        if strategy != "llm-personal" and not source_slot_claimed(day):
            await run_tier("netease-daily", from_netease_daily)
        await run_tier("llm", from_llm)
        if current() and len(tracks) < PLAYLIST_SIZE:
            # local-random 兜底：纯本地只读查询（毫秒级、无网络开销），不占构建
            # 总预算——上层超时/全挂也保证歌单有内容（延续"每日推荐永不为空"）
            try:
                chunk = await from_local_random()
                if chunk:
                    before = len(tracks)
                    tracks = _dedupe_extend(tracks, chunk, PLAYLIST_SIZE)
                    if len(tracks) > before:
                        contributing.append("local-random")
                        _save_checkpoint()
            except Exception as e:
                tier_failures.append(f"local-random:{type(e).__name__}")
                logger.warning("daily recommend tier local-random failed: %s", e)

    if not current():
        return empty_daily_bundle(user_guid, kind)
    tracks = stamp_playlist_tracks(tracks[:PLAYLIST_SIZE])
    cover_id = guid
    playlist = build_playlist_record(
        guid=guid,
        name=playlist_display_name(kind, day),
        cover_id=cover_id,
        track_count=len(tracks),
    )
    payload = {
        "day": day,
        "kind": kind,
        "guid": guid,
        "status": "ready" if len(tracks) >= PLAYLIST_SIZE else "partial",
        "playlist": playlist,
        "tracks": tracks,
        "tiers": contributing,
        "tierFailures": list(tier_failures),
        "strategy": strategy if kind == "daily" else None,
        "seedCount": len(play_seeds),
        "favoriteCount": len(fav_seeds),
        "builtAt": int(time.time()),
    }
    if tracks:
        save_daily_cache(user_guid, day, payload, kind)
        logger.info(
            "%s recommend %s tracks=%s status=%s tiers=%s",
            kind, guid, len(tracks), payload["status"], ",".join(contributing) or "-",
        )
    _remember_daily_result(user_guid, payload)
    return payload
