"""公共平台歌单：发现结果由管理页预选，音乐页注入只读虚拟歌单。

职责：
1. 解析 FNMUSIC_PUBLIC_PLAYLISTS_SELECTION，保留管理员选择顺序；
2. 按已选平台 ID 拉摘要/曲目，统一稳定 guid 与缓存策略；
3. 摘要只读不扫发现池，曲目缓存失败回落 24h 磁盘快照。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from urllib.parse import quote, unquote
from uuid import uuid4

import httpx

logger = logging.getLogger("proxy.publicplaylists")

PUBLIC_GUID_PREFIX = "online:playlist:public:"
_SUMMARY_TTL_S = 30 * 60.0
_DISK_TTL_S = 24 * 3600.0
_FAIL_COOLDOWN_S = 120.0
_TRACKS_TTL_S = 10 * 60.0
_TRACKS_LRU_MAX = 8
_TRACKS_FETCH_TIMEOUT_S = 60.0
# 榜单封面解析：封面请求最多等待后台解析这么久（超时先回占位图，后台任务继续）；
# 单次解析请求的超时。解析失败后的冷却沿用 _FAIL_COOLDOWN_S。
_COVER_RESOLVE_WAIT_S = 4.0
_COVER_FETCH_TIMEOUT_S = 30.0
_MAX_TRACKS = 1000
_MAX_SELECTION = 50

_summary_cache: dict[str, tuple[dict, float]] = {}
_summary_fail_until: dict[str, float] = {}
_summary_tasks: dict[str, asyncio.Task] = {}
_tracks_cache: dict[str, tuple[list, float]] = {}
_tracks_fail_until: dict[str, float] = {}
_tracks_order: list[str] = []
_tracks_tasks: dict[str, asyncio.Task] = {}
_cover_urls: dict[str, str] = {}
_cover_tasks: dict[str, asyncio.Task] = {}
_cover_fail_until: dict[str, float] = {}
_prefetch_tasks: set[asyncio.Task] = set()

_DEFAULT_NETEASE = [
    {"provider": "netease", "source": "netease", "kind": "chart", "id": "3778678"},
    {"provider": "netease", "source": "netease", "kind": "chart", "id": "3779629"},
    {"provider": "netease", "source": "netease", "kind": "chart", "id": "19723756"},
    {"provider": "netease", "source": "netease", "kind": "chart", "id": "2884035"},
]
def home_dir() -> str:
    env = (os.environ.get("FNMUSIC_HOME") or "").strip()
    return env or os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def cache_dir() -> str:
    return os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_DIR") or os.path.join(home_dir(), "public_playlists_cache")


def _atomic_write_json(path: str, payload: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        part = f"{path}.{uuid4().hex[:8]}.part"
        with open(part, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(part, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception as exc:
        logger.warning("public playlist cache write %s failed: %s", path, exc)


def _load_json(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return None
        saved = data.get("savedAt")
        if not isinstance(saved, (int, float)) or time.time() - saved >= _DISK_TTL_S:
            return None
        return data
    except Exception:
        return None


def _entry_key(entry: dict) -> str:
    prov = "netease" if entry.get("provider") in ("netease", "musicbox") else str(entry.get("provider") or "")
    return "|".join([prov, str(entry.get("source") or ""), str(entry.get("kind") or ""), str(entry.get("id") or "")])


def playlist_guid(entry: dict) -> str:
    provider = str(entry.get("provider") or "")
    source = str(entry.get("source") or "")
    kind = str(entry.get("kind") or "playlist")
    encoded = quote(str(entry.get("id") or ""), safe="")
    return f"{PUBLIC_GUID_PREFIX}{provider}:{source}:{kind}:{encoded}"


def entry_from_guid(guid: str) -> dict | None:
    raw = str(guid or "")
    if not raw.startswith(PUBLIC_GUID_PREFIX):
        return None
    tail = raw[len(PUBLIC_GUID_PREFIX):]
    parts = tail.split(":", 3)
    if len(parts) != 4 or not all(parts[:3]):
        return None
    provider, source, kind, encoded = parts
    identifier = unquote(encoded)
    if not identifier or kind not in ("playlist", "chart"):
        return None
    return {"provider": provider, "source": source, "kind": kind, "id": identifier}


def is_public_playlist_guid(guid: str | None) -> bool:
    return entry_from_guid(str(guid or "")) is not None


def fake_guid(real_guid: str) -> str:
    return hashlib.md5(f"fnmusic-ext::{real_guid}".encode()).hexdigest()


def parse_selection(raw: object, conf: dict | None = None, default_provider: str = "") -> list[dict]:
    conf = conf or {}
    text = str(raw if raw is not None else os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_SELECTION", ""))
    text = text.strip()
    if not text:
        if default_provider == "lx":
            rows = []
        else:
            rows = _DEFAULT_NETEASE
    else:
        try:
            rows = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("invalid public playlist selection, fallback empty")
            return []
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        entry = {
            "provider": str(row.get("provider") or "").strip(),
            "source": str(row.get("source") or "").strip(),
            "kind": str(row.get("kind") or "playlist").strip(),
            "id": str(row.get("id") or "").strip(),
        }
        if entry["provider"] not in ("netease", "musicbox", "lx"):
            continue
        if entry["kind"] not in ("playlist", "chart") or not entry["source"] or not entry["id"]:
            continue
        key = _entry_key({**entry, "kind": "playlist"}) if entry["provider"] in ("netease", "musicbox") else _entry_key(entry)
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
        if len(out) >= _MAX_SELECTION:
            break
    return out


def parse_user_selections(raw: object) -> dict[str, list[dict]]:
    """Parse and normalize the GUID -> selection mapping used for per-user playlists."""
    if raw is None or str(raw).strip() == "":
        return {}
    try:
        rows = json.loads(str(raw))
    except json.JSONDecodeError:
        logger.warning("invalid per-user public playlist selection")
        return {}
    if not isinstance(rows, dict):
        return {}
    result: dict[str, list[dict]] = {}
    for user_guid, selection in rows.items():
        guid = str(user_guid or "").strip()
        if not guid or guid == "shared" or not isinstance(selection, list):
            continue
        normalized = parse_selection(json.dumps(selection, ensure_ascii=False))
        result[guid] = normalized
    return result


def user_selections(conf: dict) -> dict[str, list[dict]]:
    if conf.get("public_playlists_sync_all"):
        return {"__shared__": shared_selection(conf)}
    mapping = parse_user_selections(conf.get("public_playlists_by_user"))
    if str(conf.get("public_playlists_by_user") or "").strip():
        return mapping
    return {}


def shared_selection(conf: dict) -> list[dict]:
    raw = str(conf.get("public_playlists_selection") or "").strip()
    return parse_selection(raw or "[]", conf)


def configured_selection(conf: dict, user_guid: str | None = None) -> list[dict]:
    if not conf.get("public_playlists_enabled"):
        return []
    if user_guid is not None:
        guid = str(user_guid).strip()
        if not guid or guid == "shared":
            return []
        if conf.get("public_playlists_sync_all"):
            return shared_selection(conf)
        mapping = parse_user_selections(conf.get("public_playlists_by_user"))
        return mapping.get(guid, [])
    if conf.get("public_playlists_sync_all"):
        return shared_selection(conf)
    return parse_selection(conf.get("public_playlists_selection"), conf)


def all_configured_selections(conf: dict) -> list[dict]:
    if not conf.get("public_playlists_enabled"):
        return []
    entries: list[dict] = []
    seen: set[str] = set()
    for selection in user_selections(conf).values():
        for entry in selection:
            if _selection_runtime_usable(entry, conf):
                key = _entry_key(entry)
                if key not in seen:
                    seen.add(key)
                    entries.append(entry)
    return entries


def selection_allows(conf: dict, user_guid: str, entry: dict) -> bool:
    if not user_guid or user_guid == "shared":
        return False
    return any(playlist_guid(item) == playlist_guid(entry)
               for item in configured_selection(conf, user_guid))


def validate_user_selections(raw: object) -> dict[str, list[dict]]:
    try:
        mapping = json.loads(str(raw))
    except (ValueError, TypeError) as exc:
        raise ValueError("用户公共歌单配置必须是 JSON 对象") from exc
    if not isinstance(mapping, dict):
        raise ValueError("用户公共歌单配置必须是 JSON 对象")
    for user_guid, selection in mapping.items():
        if (not user_guid.strip() or user_guid != user_guid.strip()
                or user_guid == "shared" or len(user_guid) > 256):
            raise ValueError("公共歌单用户 GUID 无效")
        if not isinstance(selection, list) or len(selection) > _MAX_SELECTION:
            raise ValueError("每位用户的公共歌单必须是数组且最多选择 50 份")
        for entry in selection:
            if (not isinstance(entry, dict) or entry.get("provider") not in ("netease", "musicbox", "lx")
                    or entry.get("kind") not in ("playlist", "chart")
                    or not str(entry.get("source") or "").strip()
                    or not str(entry.get("id") or "").strip()):
                raise ValueError("公共歌单条目无效")
    return parse_user_selections(json.dumps(mapping, ensure_ascii=False))


def _selection_runtime_usable(entry: dict, conf: dict) -> bool:
    if entry["provider"] in ("netease", "musicbox"):
        return bool(conf.get("netease_enabled") or conf.get("netease_playlist_resident"))
    if not conf.get("lx_enabled"):
        return False
    selected = conf.get("lx_sources") or []
    return entry["source"] in selected


def _provider_client(app_state, entry: dict) -> httpx.AsyncClient:
    if entry["provider"] in ("netease", "musicbox"):
        client = getattr(app_state, "musicbox_client", None) or getattr(app_state, "netease_client", None)
        if client is None:
            url = os.environ.get("FNMUSIC_NETEASE_URL") or os.environ.get("FNMUSIC_MUSICBOX_URL", "http://127.0.0.1:8770")
            client = httpx.AsyncClient(base_url=url, timeout=20.0)
            app_state.netease_client = client
            app_state.musicbox_client = client
        return client
    client = getattr(app_state, "lx_client", None)
    if client is None:
        client = httpx.AsyncClient(base_url=os.environ.get("FNMUSIC_LX_URL", "http://127.0.0.1:8772"), timeout=25.0)
        app_state.lx_client = client
    return client


def _source_label(source: str) -> str:
    return {
        "netease": "网易",
        "wy": "网易",
        "kw": "酷我",
        "kg": "酷狗",
        "tx": "QQ",
        "mg": "咪咕",
    }.get(source, source.upper())


def format_card_name(entry: dict, summary: dict, *, show_source: bool = True) -> str:
    """按开关格式化歌单展示名称；原始 summary 始终保持无前缀。"""
    raw_name = str(summary.get("name") or entry["id"])
    if not show_source:
        return raw_name
    return f"[{_source_label(entry['source'])}] {raw_name}"


def _card_from_summary(entry: dict, summary: dict, *, show_source: bool = True) -> dict:
    guid = playlist_guid(entry)
    cover_url = str(summary.get("cover_url") or "")
    if cover_url:
        _cover_urls[guid] = cover_url
    try:
        count = int(summary.get("track_count") or 0)
        updated = int(summary.get("updated_at") or 0)
    except (TypeError, ValueError):
        count, updated = 0, 0
    loaded = cached_tracks(guid)
    if loaded is not None:
        count = len(loaded)
    return {
        "guid": guid,
        "name": format_card_name(entry, summary, show_source=show_source),
        "coverId": "track_" + fake_guid(guid),
        "createdAt": updated or int(time.time()),
        "updatedAt": updated or int(time.time()),
        "trackCount": count,
        "isDaily": True,
    }


def remember_discovery_summary(entry: dict, summary: dict, *, show_source: bool = True) -> dict | None:
    """把搜索发现的公开摘要放进内存缓存。只用于展示，不授予访问权。"""
    if not isinstance(entry, dict) or not isinstance(summary, dict):
        return None
    provider = str(entry.get("provider") or "")
    source = str(entry.get("source") or "").strip()
    kind = str(entry.get("kind") or "")
    identifier = str(entry.get("id") or "").strip()
    name = str(summary.get("name") or "").strip()
    if provider not in ("netease", "musicbox", "lx") or kind not in ("playlist", "chart"):
        return None
    if not source or not identifier or not name:
        return None
    try:
        count = max(0, int(summary.get("track_count") or 0))
        updated = max(0, int(summary.get("updated_at") or 0))
    except (TypeError, ValueError):
        count, updated = 0, 0
    clean = {
        "provider": provider,
        "source": source,
        "kind": kind,
        "id": identifier,
    }
    payload = {"name": name, "cover_url": str(summary.get("cover_url") or ""), "track_count": count, "updated_at": updated}
    guid = playlist_guid(clean)
    _summary_cache[guid] = (payload, time.monotonic() + _SUMMARY_TTL_S)
    return _card_from_summary(clean, payload, show_source=show_source)


def _summary_disk_path(guid: str) -> str:
    digest = hashlib.sha256(guid.encode()).hexdigest()[:24]
    return os.path.join(cache_dir(), f"summary-{digest}.json")


def _load_disk_summary(guid: str) -> "tuple[dict, dict] | None":
    data = _load_json(_summary_disk_path(guid))
    if not data:
        return None
    entry = entry_from_guid(str(data.get("guid") or guid))
    summary = data.get("summary")
    if entry is None or not isinstance(summary, dict):
        return None
    cover = str(summary.get("cover_url") or "")
    if cover:
        _cover_urls.setdefault(guid, cover)
    return entry, summary


async def _fetch_summary(client: httpx.AsyncClient, entry: dict) -> dict:
    guid = playlist_guid(entry)
    response = await client.get(
        f"/api/v1/public-playlists/{quote(entry['id'], safe='')}",
        params={"source": entry["source"], "kind": entry["kind"]},
        timeout=10.0,
    )
    if response.status_code != 200:
        raise RuntimeError(f"summary http {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("data"), dict):
        raise RuntimeError("invalid summary payload")
    summary = dict(payload["data"])
    # 上游摘要不带封面时（洛雪榜单列表只有 id/name/bangid）沿用已留存的封面地址，
    # 避免每次刷新摘要都把解析到的榜单封面冲掉。
    if not str(summary.get("cover_url") or "") and _cover_urls.get(guid):
        summary["cover_url"] = _cover_urls[guid]
    _summary_cache[guid] = (summary, time.monotonic() + _SUMMARY_TTL_S)
    _atomic_write_json(_summary_disk_path(guid), {
        "version": 1, "savedAt": int(time.time()), "guid": guid, "summary": summary,
    })
    return summary


async def load_summary(app_state, entry: dict, *, show_source: bool = True) -> "dict | None":
    guid = playlist_guid(entry)
    hit = _summary_cache.get(guid)
    if hit and time.monotonic() < hit[1]:
        return _card_from_summary(entry, hit[0], show_source=show_source)
    if time.monotonic() < _summary_fail_until.get(guid, 0.0):
        disk = _load_disk_summary(guid)
        return _card_from_summary(entry, disk[1], show_source=show_source) if disk else None
    existing = _summary_tasks.get(guid)
    if existing is not None and not existing.done():
        summary = await asyncio.shield(existing)
        return _card_from_summary(entry, summary, show_source=show_source) if summary is not None else None

    async def run() -> "dict | None":
        # 共享任务只拉取干净 summary，再由各自调用方按 show_source 渲染，避免并发调用相互覆盖
        try:
            summary = await _fetch_summary(_provider_client(app_state, entry), entry)
            _summary_fail_until.pop(guid, None)
            return summary
        except Exception as exc:
            _summary_fail_until[guid] = time.monotonic() + _FAIL_COOLDOWN_S
            disk = _load_disk_summary(guid)
            if disk is None:
                logger.info("public playlist summary failed (%s): %s", guid, exc)
                raise
            return disk[1]

    task = asyncio.get_running_loop().create_task(run())
    _summary_tasks[guid] = task
    task.add_done_callback(lambda done: _finish_shared(_summary_tasks, guid, done))
    summary = await asyncio.shield(task)
    return _card_from_summary(entry, summary, show_source=show_source) if summary is not None else None


async def peek_cards(app_state, conf: dict, build_track, user_guid: str = "") -> list[dict]:
    entries = [entry for entry in configured_selection(conf, user_guid)
               if _selection_runtime_usable(entry, conf)]
    if not entries:
        return []
    tasks = [asyncio.create_task(load_summary(app_state, entry)) for entry in entries]
    done, pending = await asyncio.wait(tasks, timeout=2.0)
    # 后台请求继续完成，慢摘要不会让已经缓存的其他歌单消失。
    for task in pending:
        task.add_done_callback(lambda completed: completed.exception() if not completed.cancelled() else None)
    cards: list[dict] = []
    for entry, task in zip(entries, tasks):
        result = task.result() if task in done and not task.cancelled() and task.exception() is None else cached_card(playlist_guid(entry))
        if isinstance(result, dict):
            cards.append(result)
        else:
            logger.debug("public playlist list card failed: %s", result)
    if cards:
        schedule_prefetch(app_state, conf, cards, build_track, user_guid)
    return cards


def cached_card(guid: str, *, show_source: bool = True) -> "dict | None":
    hit = _summary_cache.get(guid)
    if hit and time.monotonic() < hit[1]:
        entry = entry_from_guid(guid)
        return _card_from_summary(entry, hit[0], show_source=show_source) if entry else None
    disk = _load_disk_summary(guid)
    return _card_from_summary(entry_from_guid(guid), disk[1], show_source=show_source) if disk and disk[0] else None


def cover_url_for(guid: str) -> str:
    if guid in _cover_urls:
        return _cover_urls[guid]
    disk = _load_disk_summary(guid)
    return _cover_urls.get(guid, "") if disk else ""


def remember_cover_url(guid: str, url: str) -> bool:
    """留存歌单封面地址，返回地址是否发生变化。

    地址写入内存映射；磁盘上已有该歌单的摘要快照时同步更新其中的 cover_url，
    重启后不必重新解析。只更新已存在的快照，不为此新写文件。"""
    url = str(url or "").strip()
    if not guid or not url:
        return False
    changed = _cover_urls.get(guid) != url
    _cover_urls[guid] = url
    path = _summary_disk_path(guid)
    disk = _load_json(path)
    if disk and isinstance(disk.get("summary"), dict):
        disk["summary"]["cover_url"] = url
        _atomic_write_json(path, disk)
    return changed


def is_lx_chart(entry: "dict | None") -> bool:
    """是否洛雪音源的排行榜条目。只有这类摘要不带封面，需要单独解析。"""
    return isinstance(entry, dict) and entry.get("provider") == "lx" and entry.get("kind") == "chart"


async def _fetch_chart_cover(app_state, guid: str, entry: dict) -> str:
    """向洛雪适配服务查询榜单封面地址；取到后立即留存（内存 + 已存在的摘要快照）。"""
    client = _provider_client(app_state, entry)
    response = await client.get(
        f"/api/v1/public-playlists/{quote(entry['id'], safe='')}/cover",
        params={"source": entry["source"], "kind": entry["kind"]},
        timeout=_COVER_FETCH_TIMEOUT_S,
    )
    if response.status_code != 200:
        logger.info("public chart cover http %s (%s)", response.status_code, guid)
        return ""
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    cover = str(data.get("cover_url") or "").strip() if isinstance(data, dict) else ""
    if cover:
        remember_cover_url(guid, cover)
    return cover


def _cover_task(app_state, guid: str, entry: dict) -> asyncio.Task:
    """guid 对应的共享封面解析任务；没有或已结束就新建。必须在事件循环内调用。"""
    existing = _cover_tasks.get(guid)
    if existing is not None and not existing.done():
        return existing

    async def run() -> str:
        try:
            cover = await _fetch_chart_cover(app_state, guid, entry)
        except Exception as exc:
            logger.info("public chart cover failed (%s): %s", guid, exc)
            cover = ""
        if not cover:
            _cover_fail_until[guid] = time.monotonic() + _FAIL_COOLDOWN_S
        return cover

    task = asyncio.get_running_loop().create_task(run())
    _cover_tasks[guid] = task
    task.add_done_callback(lambda done: _finish_shared(_cover_tasks, guid, done))
    return task


async def resolve_chart_cover(app_state, guid: str, entry: "dict | None", *,
                              wait_s: float | None = None) -> str:
    """洛雪榜单的封面地址：等共享的解析任务最多 wait_s 秒，取不到返回空串。

    wait_s 缺省取 _COVER_RESOLVE_WAIT_S；传 0 表示只启动任务、不等待。等待超时后
    后台任务继续执行并留存结果，下次封面请求直接命中。解析失败进入
    _FAIL_COOLDOWN_S 冷却，期间不再请求洛雪适配服务。"""
    cached = _cover_urls.get(guid)
    if cached:
        return cached
    if not is_lx_chart(entry):
        return ""
    if time.monotonic() < _cover_fail_until.get(guid, 0.0):
        return ""
    if wait_s is None:
        wait_s = _COVER_RESOLVE_WAIT_S
    task = _cover_task(app_state, guid, entry)
    if wait_s <= 0:
        return ""
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait_s)
    except TimeoutError:
        return ""


def _netease_item(row: dict) -> dict:
    return {
        "id": f"netease:{row.get('song_id') or row.get('id')}",
        "source": "netease",
        "title": row.get("name") or row.get("song_name"),
        "artist": row.get("artist"),
        "album": row.get("album_name"),
        "duration_ms": row.get("duration_ms") or row.get("duration") or 0,
        "cover_url": row.get("album_pic_url") or row.get("cover_url"),
        "has_sq": row.get("has_sq"),
        "needs_vip": row.get("needs_vip"),
    }


_musicbox_item = _netease_item


def _tracks_disk_path(guid: str) -> str:
    digest = hashlib.sha256(guid.encode()).hexdigest()[:24]
    return os.path.join(cache_dir(), f"tracks-{digest}.json")


def _load_disk_tracks(guid: str) -> "list | None":
    data = _load_json(_tracks_disk_path(guid))
    tracks = data.get("tracks") if isinstance(data, dict) else None
    card = data.get("card") if isinstance(data, dict) else None
    if isinstance(card, dict) and card.get("cover_url"):
        _cover_urls.setdefault(guid, str(card["cover_url"]))
    return [dict(track) for track in tracks] if isinstance(tracks, list) else None


async def _fetch_tracks(app_state, entry: dict, build_track) -> list:
    guid = playlist_guid(entry)
    client = _provider_client(app_state, entry)
    response = await asyncio.wait_for(client.get(
        f"/api/v1/public-playlists/{quote(entry['id'], safe='')}/tracks",
        params={"source": entry["source"], "kind": entry["kind"]},
        timeout=_TRACKS_FETCH_TIMEOUT_S,
    ), timeout=_TRACKS_FETCH_TIMEOUT_S)
    if response.status_code != 200:
        raise RuntimeError(f"tracks http {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("data"), list):
        raise RuntimeError("invalid tracks payload")
    tracks: list[dict] = []
    for row in payload["data"][:_MAX_TRACKS]:
        if not isinstance(row, dict):
            continue
        item = _netease_item(row) if entry["provider"] in ("netease", "musicbox") else row
        track = build_track(item)
        if isinstance(track, dict) and track.get("guid"):
            tracks.append(track)
    _tracks_cache[guid] = (tracks, time.monotonic() + _TRACKS_TTL_S)
    if guid in _tracks_order:
        _tracks_order.remove(guid)
    _tracks_order.append(guid)
    while len(_tracks_order) > _TRACKS_LRU_MAX:
        _tracks_cache.pop(_tracks_order.pop(0), None)
    card = _summary_cache.get(guid, ({}, 0))[0]
    _atomic_write_json(_tracks_disk_path(guid), {
        "version": 1, "savedAt": int(time.time()), "guid": guid,
        "card": {**card, "cover_url": _cover_urls.get(guid, "")}, "tracks": tracks,
    })
    return [dict(track) for track in tracks]


async def load_tracks(app_state, entry: dict, build_track, *, allow_cooldown: bool = True) -> list:
    guid = playlist_guid(entry)
    hit = _tracks_cache.get(guid)
    if hit and time.monotonic() < hit[1]:
        return [dict(track) for track in hit[0]]
    if time.monotonic() < _tracks_fail_until.get(guid, 0.0):
        disk = _load_disk_tracks(guid)
        if disk is not None:
            return disk
        if allow_cooldown:
            raise RuntimeError("public playlist tracks recently failed")
    existing = _tracks_tasks.get(guid)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def run() -> list:
        try:
            tracks = await _fetch_tracks(app_state, entry, build_track)
            _summary_fail_until.pop(guid, None)
            _tracks_fail_until.pop(guid, None)
            return tracks
        except Exception as exc:
            _tracks_fail_until[guid] = time.monotonic() + _FAIL_COOLDOWN_S
            disk = _load_disk_tracks(guid)
            if disk is None:
                logger.warning("public playlist tracks failed (%s): %s", guid, exc)
                raise
            logger.info("public playlist tracks fallback to disk (%s): %s", guid, exc)
            return disk

    task = asyncio.get_running_loop().create_task(run())
    _tracks_tasks[guid] = task
    task.add_done_callback(lambda done: _finish_shared(_tracks_tasks, guid, done))
    return await asyncio.shield(task)


def _finish_shared(registry: dict, guid: str, task: asyncio.Task) -> None:
    if registry.get(guid) is task:
        registry.pop(guid, None)
    if not task.cancelled():
        task.exception()


async def shutdown() -> None:
    tasks = set(_summary_tasks.values()) | set(_tracks_tasks.values()) | set(_cover_tasks.values()) | _prefetch_tasks
    tasks = {task for task in tasks if task.get_loop() is asyncio.get_running_loop()}
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def cached_tracks(guid: str) -> "list | None":
    hit = _tracks_cache.get(guid)
    if hit and time.monotonic() < hit[1]:
        return [dict(track) for track in hit[0]]
    return _load_disk_tracks(guid)


def schedule_prefetch(app_state, conf: dict, cards: list[dict], build_track,
                      user_guid: str = "") -> None:
    if any(not task.done() for task in _prefetch_tasks):
        return
    selections = all_configured_selections(conf)
    available = {_entry_key(entry) for entry in selections}
    pending = []
    now = time.monotonic()
    for card in cards or []:
        entry = entry_from_guid(str(card.get("guid") or ""))
        if not entry or _entry_key(entry) not in available:
            continue
        guid = playlist_guid(entry)
        hit = _tracks_cache.get(guid)
        if hit and now < hit[1]:
            continue
        if now < _tracks_fail_until.get(guid, 0.0):
            continue
        if guid not in pending:
            pending.append(guid)
        if len(pending) >= 4:
            break
    if not pending:
        return
    by_guid = {playlist_guid(entry): entry for entry in selections}

    async def runner() -> None:
        for guid in pending:
            entry = by_guid.get(guid)
            if entry is None:
                continue
            try:
                await load_tracks(app_state, entry, build_track)
            except Exception as exc:
                logger.debug("public playlist prefetch failed (%s): %s", guid, exc)

    try:
        task = asyncio.get_running_loop().create_task(runner())
    except RuntimeError:
        return
    _prefetch_tasks.add(task)
    task.add_done_callback(_prefetch_tasks.discard)


def reset_for_test() -> None:
    _summary_cache.clear()
    _summary_fail_until.clear()
    _tracks_cache.clear()
    _tracks_fail_until.clear()
    _tracks_order.clear()
    _cover_urls.clear()
    _cover_fail_until.clear()
    for task in (*_summary_tasks.values(), *_tracks_tasks.values(), *_cover_tasks.values(), *_prefetch_tasks):
        if not task.done():
            task.cancel()
    _summary_tasks.clear()
    _tracks_tasks.clear()
    _cover_tasks.clear()
    _prefetch_tasks.clear()
