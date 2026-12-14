"""lxmusic-service/lxserver_client.py
lxserver (XCQ0607/lxserver) HTTP API 客户端与数据映射层。

职责：
1. 与容器内本地运行的 lxserver (默认 http://127.0.0.1:8005) 通信；
2. 带 x-frontend-auth 头部鉴权访问管理端点；
3. 将 lxserver 的音乐对象映射为 fnmusic-ext 契约格式 (lx:<src>:<id>)；
4. 维护 songInfo 双向映射缓存，确保 track/url 与 track/info 解析高命中率；
5. 封装自定义音源管理接口 (import/upload/delete/toggle/list/validate)。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import wraps
import inspect
import json
import logging
import os
import re
import tempfile
import time
from typing import Any
import weakref

import httpx

logger = logging.getLogger("fnmusic.lxserver")

DEFAULT_LXSERVER_URL = os.environ.get("LXSERVER_URL", "http://127.0.0.1:8005").rstrip("/")
DEFAULT_ADMIN_PASSWORD = os.environ.get("LXSERVER_ADMIN_PASSWORD", "123456")

# 平台别名归一
_SOURCE_ALIASES = {
    "kugou": "kg",
    "kg": "kg",
    "netease": "wy",
    "163": "wy",
    "wy": "wy",
    "migu": "mg",
    "mg": "mg",
    "qq": "tx",
    "tencent": "tx",
    "tx": "tx",
    "kuwo": "kw",
    "kw": "kw",
}

# 支持的平台集合
SUPPORTED_PLATFORMS = ("kw", "kg", "tx", "wy", "mg")

# 仅分类调用内部 lxserver 时的 HTTP 通信异常，不包含本地文件 OSError。
# HTTP 500 也可能是脚本拒绝/执行失败，不能笼统归为服务不可用。
_LXSERVER_CONNECT_ERRORS = (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError)
_LXSERVER_UNAVAILABLE_STATUSES = (502, 503, 504)


class UnsafeVmRequired(RuntimeError):
    """脚本需要 lxserver 的不安全原生 VM 才能运行；本服务不自动授权。"""


# lxserver 拒绝“需要不安全 VM”的脚本时返回确认文案，这里识别常见措辞。
_UNSAFE_VM_HINT_RE = re.compile(
    r"(?i)requireUnsafe|allowUnsafeVM|unsafe\s*vm|native\s*vm|原生\s*VM|不安全的?\s*VM|沙箱"
)


def is_lxserver_unreachable(exc: BaseException) -> bool:
    """内部 lxserver 通信是否失败（调用方须确保异常来自内部 HTTP 请求）。"""
    return isinstance(exc, _LXSERVER_CONNECT_ERRORS) or (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code in _LXSERVER_UNAVAILABLE_STATUSES
    )


def log_lxserver_transport_errors(operation, *, timeout_attr="timeout"):
    """仅记录固定操作名、异常类型、耗时和预算；绝不读取异常 request/正文。"""
    def decorate(call):
        signature = inspect.signature(call)

        @wraps(call)
        async def logged(self, *args, **kwargs):
            budget = signature.bind(self, *args, **kwargs).arguments.get("request_timeout")
            if budget is None:
                budget = getattr(self, timeout_attr)
            started = time.monotonic()
            try:
                return await call(self, *args, **kwargs)
            except Exception as exc:
                if is_lxserver_unreachable(exc):
                    result_unknown = (operation in ("import", "upload", "toggle")
                                      and isinstance(exc, _LXSERVER_CONNECT_ERRORS))
                    if result_unknown:
                        # 原异常实例上提供机器可读标记；通信失败不能证明写入未生效。
                        exc.result_unknown = True
                    logger.error(
                        "lxserver request failed: operation=%s error=%s elapsed_s=%.3f budget_s=%.3f result_unknown=%s",
                        operation, type(exc).__name__, time.monotonic() - started, budget,
                        result_unknown,
                    )
                raise
        return logged
    return decorate


class SourceOperationBusy(RuntimeError):
    """另一任务正在修改或校验音源；调用方可映射为 HTTP 409。"""


_SOURCE_OPERATION_WAIT_S = 0.1


class _SourceManagementLock:
    """当前事件循环内共享、按 Task 身份重入的管理锁。

    不使用 ContextVar 记录 owner：新建 Task 会继承上下文，但不应继承锁权限。
    """

    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    async def acquire(self) -> bool:
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("source management requires an asyncio task")
        if self._owner is task:
            self._depth += 1
            return True
        try:
            # 在原 Task 中等待，保持 owner 身份；超时/取消不会遗留占锁任务。
            async with asyncio.timeout(_SOURCE_OPERATION_WAIT_S):
                await self._lock.acquire()
        except TimeoutError as exc:
            raise SourceOperationBusy("音源管理或校验正在进行，请稍后重试") from exc
        self._owner = task
        self._depth = 1
        return True

    def release(self) -> None:
        if self._owner is not asyncio.current_task():
            raise RuntimeError("source management lock can only be released by its owner")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.release()


# 弱引用同时避免 loop -> lock -> asyncio.Lock._loop 的保活环。
# 上下文/调用栈在持锁和等待期间持有锁的强引用，空闲锁可安全回收。
_MANAGEMENT_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _management_lock() -> _SourceManagementLock:
    loop = asyncio.get_running_loop()
    ref = _MANAGEMENT_LOCKS.get(loop)
    lock = ref() if ref is not None else None
    if lock is None:
        lock = _SourceManagementLock()
        _MANAGEMENT_LOCKS[loop] = weakref.ref(lock)
    return lock


@asynccontextmanager
async def management_operation():
    """串行化一次完整管理操作（含嵌套客户端调用和最终恢复）。"""
    async with _management_lock():
        yield


def serialize_source_operation(operation):
    """为 async 管理入口提供与客户端相同的 task 可重入锁域。"""
    @wraps(operation)
    async def serialized(*args, **kwargs):
        async with management_operation():
            return await operation(*args, **kwargs)

    # FastAPI 会在 wrapper 的模块中解析字符串注解；提前在原函数作用域解析，
    # 避免 app.Request 等类型只在 app 中导入时注册路由失败。
    serialized.__signature__ = inspect.signature(operation, eval_str=True)
    return serialized


def normalize_source(src: str | None) -> str:
    if not src:
        return ""
    return _SOURCE_ALIASES.get(src.strip().lower(), "")


def parse_interval_to_seconds(interval: str | int | float | None) -> int:
    """解析 "05:24" 或 324 -> 324 秒。"""
    if interval is None:
        return 0
    if isinstance(interval, (int, float)):
        return max(0, int(interval))
    text = str(interval).strip()
    if not text:
        return 0
    if ":" in text:
        parts = text.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60 + int(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        except ValueError:
            return 0
    try:
        return max(0, int(float(text)))
    except ValueError:
        return 0


_SIZE_UNITS = {"": 1, "B": 1, "K": 1024, "KB": 1024,
               "M": 1024 ** 2, "MB": 1024 ** 2, "G": 1024 ** 3, "GB": 1024 ** 3}
_SIZE_RE = re.compile(r"^([0-9]+(?:[.,][0-9]+)?)\s*([A-Za-z]{0,2})$")


def parse_size_bytes(value: Any) -> int:
    """把 lx 的 size 解析成字节。

    lxserver 的 types[].size 既有纯数字字节，也有 "4.5 MB" / "30MB" / "4500KB"
    这类带单位文本（真实脚本两种都出现过）。按 1024 进制换算；解析不了记 0
    表示未知——绝不按码率估算，估算值会被上层当成真实文件大小展示。
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        try:
            return max(0, int(value))
        except (ValueError, OverflowError):
            return 0
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return 0
    match = _SIZE_RE.match(text)
    if not match:
        return 0
    unit = match.group(2).upper()
    if unit not in _SIZE_UNITS:
        return 0
    try:
        return max(0, int(float(match.group(1).replace(",", ".")) * _SIZE_UNITS[unit]))
    except (ValueError, OverflowError):
        return 0


def extract_track_identifier(song: dict, source: str) -> str:
    """提取平台主键 identifier：保持与现有契约一致。
    kg: hash (或 songmid)
    kw: songmid (即 rid)
    wy: songmid (即 id)
    tx: songmid
    mg: copyrightId (或 songmid)
    """
    source = normalize_source(source or song.get("source"))
    # 酷狗优先用 hash
    if source == "kg":
        # 寻找最高音质的 hash 或顶层 hash
        for key in ("hash", "hash_flac", "hash_320k", "hash_128k"):
            val = song.get(key)
            if val:
                return str(val).lower()
        types = song.get("types") or []
        for t in types:
            if isinstance(t, dict) and t.get("hash"):
                return str(t["hash"]).lower()
    # 咪咕优先用 copyrightId
    if source == "mg":
        cid = song.get("copyrightId")
        if cid:
            return str(cid)
    # 默认用 songmid 或 id
    mid = song.get("songmid") or song.get("id") or song.get("rid")
    if mid:
        return str(mid)
    return ""


def map_lxserver_song(song: dict, fallback_source: str = "") -> dict:
    """将 lxserver song 对象映射为 fnmusic-ext 标准条目。"""
    source = normalize_source(song.get("source") or fallback_source)
    identifier = extract_track_identifier(song, source)
    if not identifier:
        identifier = str(song.get("songmid") or song.get("id") or int(time.time() * 1000))

    track_id = f"lx:{source}:{identifier}"
    duration_s = parse_interval_to_seconds(song.get("interval"))
    title = str(song.get("name") or song.get("title") or "未知曲目").strip()
    artist = str(song.get("singer") or song.get("artist") or "未知歌手").strip()
    album = str(song.get("albumName") or song.get("album") or "").strip()
    cover_url = str(song.get("img") or song.get("pic") or song.get("picUrl") or "").strip()

    # 提取音质与文件扩展名
    types_list = []
    types_raw = song.get("types")
    if isinstance(types_raw, list):
        for t in types_raw:
            if isinstance(t, dict) and t.get("type"):
                types_list.append(str(t["type"]))
            elif isinstance(t, str):
                types_list.append(t)
    elif isinstance(types_raw, dict):
        types_list = list(types_raw.keys())

    ext = "mp3"
    if "flac" in types_list or "flac24bit" in types_list or "hires" in types_list:
        ext = "flac"

    # issue #116：搜索行要显示文件大小。types 的 size 可能是 "4.5 MB" 这类文本，
    # 按当前展示的容器挑对应档；取不到就留 0（未知），不跨档借用别档位大小。
    size_by_type: dict[str, int] = {}
    if isinstance(types_raw, list):
        for t in types_raw:
            if isinstance(t, dict) and t.get("type"):
                size_by_type[str(t["type"]).strip().lower()] = parse_size_bytes(t.get("size"))
    elif isinstance(types_raw, dict):
        for key, t in types_raw.items():
            size_by_type[str(key).strip().lower()] = parse_size_bytes(
                t.get("size") if isinstance(t, dict) else t)
    file_size = 0
    for tier in (("flac24bit", "hires", "flac") if ext == "flac"
                 else ("320k", "192k", "128k")):
        if size_by_type.get(tier):
            file_size = size_by_type[tier]
            break

    item: dict[str, Any] = {
        "id": track_id,
        "lx_source": source,
        "title": title,
        "artist": artist,
        "album": album,
        "duration_s": duration_s,
        "ext": ext,
        "file_size": file_size,
        "cover_url": cover_url,
        "types": types_list,
        # 兼容旧搜索器字段
        "songmid": str(song.get("songmid") or identifier),
        "album_id": str(song.get("albumId") or ""),
        "artists": song.get("artists") if isinstance(song.get("artists"), list) else [],
        "artist_id": str(song.get("artistId") or song.get("singerId") or ""),
    }

    # 针对酷狗保留 hash 映射
    if source == "kg":
        item["hash"] = identifier
        if isinstance(song.get("types"), list):
            for t in song["types"]:
                if isinstance(t, dict) and t.get("hash"):
                    q = t.get("type", "")
                    if q == "128k":
                        item["hash_128k"] = t["hash"]
                    elif q == "320k":
                        item["hash_320k"] = t["hash"]
                    elif "flac" in q:
                        item["hash_flac"] = t["hash"]

    # 针对咪咕保留 copyrightId
    if source == "mg":
        item["copyrightId"] = str(song.get("copyrightId") or identifier)

    return item


def _catalog_artist_count(*values: Any) -> int | None:
    for value in values:
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
            return int(value)
    return None


def normalize_catalog_artist(row: dict, source: str) -> dict | None:
    """lxserver 歌手搜索/详情行 → 统一歌手对象。"""
    src = normalize_source(source or row.get("source"))
    if src not in ("tx", "wy"):
        return None
    artist_id = str(row.get("id") or row.get("mid") or "").strip()
    name = str(row.get("name") or "").strip()
    if not artist_id or not name:
        return None
    alias = row.get("alias") if isinstance(row.get("alias"), list) else []
    return {
        "source": "lx",
        "lx_source": src,
        "id": artist_id,
        "name": name,
        "pic_url": str(row.get("picUrl") or row.get("avatar") or ""),
        "alias": [str(value) for value in alias if value],
        "album_count": _catalog_artist_count(row.get("albumSize"), row.get("albumCount")),
        "track_count": _catalog_artist_count(row.get("musicSize"), row.get("trackCount")),
    }


def normalize_catalog_album(row: dict, source: str) -> dict | None:
    """lxserver 专辑搜索/歌手专辑行 → 统一专辑对象。"""
    src = normalize_source(source or row.get("source"))
    if src not in ("tx", "wy"):
        return None
    album_id = str(row.get("id") or row.get("mid") or "").strip()
    name = str(row.get("name") or "").strip()
    if not album_id or not name:
        return None
    artist = str(row.get("artistName") or row.get("singer") or "").strip()
    return {
        "source": "lx",
        "lx_source": src,
        "id": album_id,
        "name": name,
        "pic_url": str(row.get("picUrl") or row.get("img") or ""),
        "artist": artist,
        "artist_id": str(row.get("artistId") or ""),
        "track_count": int(row.get("size") or row.get("total") or 0),
        "publish_time": row.get("publishTime") or "",
    }


class LxServerClient:
    """与本地 lxserver 通信的 HTTP 客户端。"""

    def __init__(
        self,
        base_url: str = DEFAULT_LXSERVER_URL,
        admin_password: str = DEFAULT_ADMIN_PASSWORD,
        timeout: float = 20.0,
        store_path: str = "",
    ):
        self.base_url = base_url.rstrip("/")
        self.admin_password = admin_password
        self.timeout = timeout
        # 导入/上传包含下载与脚本初始化，不能继承播放解析的短预算（默认 8s）。
        # 保留客户端原默认 20s，低于 WebUI 上传 HTTP 的 30s 外层预算。
        self.management_timeout = 20.0
        self._client: httpx.AsyncClient | None = None
        # songInfo 反查缓存: track_id -> songInfo dict
        self._song_info_cache: dict[str, dict] = {}
        self._cache_max = 2000
        self._song_list_locks: dict[str, asyncio.Lock] = {}
        # songInfo 磁盘持久化（issue #49）：热门歌单按天落盘而 songInfo 只在内存，
        # 服务重启后榜单曲目反查只能合成"未知曲目/未知歌手"，关键词型源脚本按
        # 歌名歌手取链必然失败——榜单播不了、搜索后能播。存储启用时启动加载、
        # 写入脏标记 + 短延迟合并落盘，条目顺序即新旧顺序（淘汰与落盘共用）。
        self._store_path = str(store_path or "").strip()
        self._store_dirty = False
        self._store_flush_task: asyncio.Task | None = None
        self._store_load()

    # ---------------------------------------------------------- songInfo 存储 --
    def _store_load(self) -> None:
        """启动时把磁盘 songInfo 载入内存缓存（文件序 = 最旧在前）。损坏/缺失静默重置。"""
        if not self._store_path:
            return
        try:
            with open(self._store_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, dict):
                return
            loaded = 0
            for track_id, raw in items.items():
                if not isinstance(track_id, str) or not isinstance(raw, dict) or loaded >= self._cache_max:
                    break
                self._song_info_cache[track_id] = raw
                loaded += 1
            if loaded:
                logger.info("songInfo store loaded %d entries from %s", loaded, self._store_path)
        except FileNotFoundError:
            pass
        except Exception as exc:
            logger.warning("songInfo store load failed (%s): reset to empty", exc)
            self._song_info_cache.clear()

    def _store_flush_now(self) -> None:
        """同步落盘：tmp + rename 原子替换；目录缺失自动创建；失败仅留脏标记。"""
        if not self._store_path:
            return
        path = self._store_path
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            payload = {"version": 1, "items": self._song_info_cache}
            fd, tmp = tempfile.mkstemp(prefix=".songinfo-", dir=os.path.dirname(path) or ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            self._store_dirty = False
        except Exception as exc:
            logger.warning("songInfo store flush failed: %s", exc)

    def _store_schedule_flush(self) -> None:
        """脏标记 + 短延迟合并落盘：榜单/搜索单次批量写入几十条，避免逐条 fsync。
        无运行事件循环（同步上下文）时只留脏标记，下次写入或 close 时补写。"""
        if not self._store_path or self._store_flush_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _flush():
            try:
                await asyncio.sleep(2.0)
                self._store_flush_now()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._store_flush_task = None

        self._store_flush_task = loop.create_task(_flush())

    def _store_trim(self) -> None:
        if len(self._song_info_cache) >= self._cache_max:
            for k in list(self._song_info_cache.keys())[: self._cache_max // 4]:
                self._song_info_cache.pop(k, None)

    @property
    def mgmt_lock(self) -> _SourceManagementLock:
        # 不缓存到实例：同一客户端可在多个 pytest/服务事件循环中复用。
        return _management_lock()

    def song_list_lock(self, source: str) -> asyncio.Lock:
        src = normalize_source(source)
        if not src:
            raise ValueError("unsupported source")
        lock = self._song_list_locks.setdefault(src, asyncio.Lock())
        return lock

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(self.timeout, connect=5.0),
                headers={
                    "User-Agent": "fnmusic-lxserver-client/1.0",
                    "x-frontend-auth": self.admin_password,
                },
            )
        return self._client

    async def close(self) -> None:
        if self._store_flush_task is not None:
            self._store_flush_task.cancel()
            self._store_flush_task = None
        self.flush_song_info_store()
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def cache_song_info(self, track_id: str, song_info: dict) -> None:
        if not track_id or not song_info:
            return
        self._store_trim()
        self._song_info_cache[track_id] = song_info
        if self._store_path:
            self._store_dirty = True
            self._store_schedule_flush()

    def get_cached_song_info(self, track_id: str) -> dict | None:
        return self._song_info_cache.get(track_id)

    def flush_song_info_store(self) -> None:
        """对外同步落盘入口（close 与测试用）：有脏数据才写。"""
        if self._store_path and self._store_dirty:
            self._store_flush_now()

    def synthesize_song_info(self, track_id: str, fallback_meta: dict | None = None) -> dict:
        """从 track_id 及元数据合成一个合法的洛雪 songInfo 对象。"""
        # 优先读取缓存
        cached = self.get_cached_song_info(track_id)
        if cached:
            return cached

        parts = track_id.split(":", 2)
        if len(parts) == 3 and parts[0] == "lx":
            source = normalize_source(parts[1])
            identifier = parts[2]
        elif len(parts) == 2:
            source = normalize_source(parts[0])
            identifier = parts[1]
        else:
            source = "kw"
            identifier = track_id

        meta = fallback_meta or {}
        name = meta.get("title") or meta.get("name") or "未知曲目"
        singer = meta.get("artist") or meta.get("singer") or "未知歌手"
        album_name = meta.get("album") or meta.get("albumName") or ""

        info: dict[str, Any] = {
            "name": name,
            "singer": singer,
            "source": source,
            "songmid": identifier,
            "albumName": album_name,
            "interval": meta.get("duration_s") or 0,
            "img": meta.get("cover_url") or "",
        }

        if source == "kg":
            info["hash"] = identifier
            info["albumId"] = meta.get("album_id") or ""
        elif source == "mg":
            info["copyrightId"] = identifier
        elif source == "kw":
            info["rid"] = identifier
            info["albumId"] = meta.get("album_id") or ""

        return info

    # ------------------------------------------------------------- 状态端点 --
    async def get_status(self) -> dict | None:
        """获取 lxserver 状态信息。"""
        try:
            client = await self.get_client()
            resp = await client.get("/api/status", timeout=3.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            logger.debug("lxserver /api/status failed: %s", exc)
        return None

    async def is_alive(self) -> bool:
        status = await self.get_status()
        return status is not None

    # ------------------------------------------------------------- 搜索端点 --
    @log_lxserver_transport_errors("search")
    async def search(
        self,
        keyword: str,
        source: str = "kw",
        page: int = 1,
        pages: int = 1,
        limit: int = 20,
    ) -> list[dict]:
        """单平台搜索。返回已映射的标准 item 列表。"""
        src = normalize_source(source)
        if not src:
            return []
        client = await self.get_client()
        params = {
            "name": keyword,
            "source": src,
            "page": page,
            "pages": pages,
            "limit": limit,
        }
        resp = await client.get("/api/music/search", params=params, timeout=self.timeout)
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            logger.warning("lxserver search error %s for %s (%s)", resp.status_code, keyword, src)
            return []
        data = resp.json()
        if isinstance(data, dict):
            # lxserver v2.2.0 起搜索响应是分页对象 {list, total, allPage, ...}；
            # 直接按数组断言会把真实结果静默丢成空列表（2026-11-16 NAS 实机
            # 3.0.0-1 验证发现）。旧版本/兼容实现直接返回数组，两种形态都接受。
            data = data.get("list") or []
        if not isinstance(data, list):
            return []

        results = []
        for raw in data:
            if not isinstance(raw, dict):
                continue
            item = map_lxserver_song(raw, fallback_source=src)
            track_id = item["id"]
            # 记录完整原始 songInfo 供后续反查解析
            self.cache_song_info(track_id, raw)
            results.append(item)
            if len(results) >= limit:
                break
        return results

    # --------------------------------------------------------- 歌手/专辑目录 --
    async def search_catalog(
        self,
        keyword: str,
        kind: str,
        source: str,
        page: int = 1,
        limit: int = 20,
    ) -> dict:
        """lxserver 原生歌手/专辑搜索（仅 tx/wy 实现）。"""
        src = normalize_source(source)
        search_type = {"artist": "singer", "album": "album"}.get(kind)
        if src not in ("tx", "wy") or not search_type:
            raise ValueError("unsupported catalog source or type")
        params = {
            "name": keyword,
            "source": src,
            "type": search_type,
            "page": max(1, int(page or 1)),
            "limit": max(1, int(limit or 20)),
        }
        client = await self.get_client()
        resp = await client.get("/api/music/search", params=params, timeout=self.timeout)
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver catalog search error {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("lxserver catalog search returned invalid payload")
        return data

    async def get_artist_detail(self, source: str, artist_id: str) -> dict:
        src = normalize_source(source)
        if src not in ("tx", "wy") or not artist_id:
            raise ValueError("unsupported catalog source or artist id")
        client = await self.get_client()
        resp = await client.get(
            "/api/music/artistDetail",
            params={"source": src, "id": artist_id},
            timeout=self.timeout,
        )
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver artist detail error {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not data.get("id"):
            raise RuntimeError("lxserver artist detail returned invalid payload")
        return data

    async def get_artist_songs(self, source: str, artist_id: str, order: str = "hot") -> list[dict]:
        src = normalize_source(source)
        if src not in ("tx", "wy") or not artist_id:
            raise ValueError("unsupported catalog source or artist id")
        client = await self.get_client()
        resp = await client.get(
            "/api/music/artistSongs",
            params={"source": src, "id": artist_id, "order": order or "hot"},
            timeout=max(self.timeout, 25.0),
        )
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver artist songs error {resp.status_code}")
        data = resp.json()
        if not isinstance(data, list):
            raise RuntimeError("lxserver artist songs returned invalid payload")
        return data

    async def get_artist_albums(self, source: str, artist_id: str, page: int = 1) -> dict:
        src = normalize_source(source)
        if src not in ("tx", "wy") or not artist_id:
            raise ValueError("unsupported catalog source or artist id")
        client = await self.get_client()
        resp = await client.get(
            "/api/music/artistAlbums",
            params={"source": src, "id": artist_id, "page": max(1, int(page or 1))},
            timeout=self.timeout,
        )
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver artist albums error {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("lxserver artist albums returned invalid payload")
        return data

    async def get_album_songs(self, source: str, album_id: str) -> dict:
        src = normalize_source(source)
        if src not in ("tx", "wy") or not album_id:
            raise ValueError("unsupported catalog source or album id")
        client = await self.get_client()
        resp = await client.get(
            "/api/music/albumSongs",
            params={"source": src, "id": album_id},
            timeout=max(self.timeout, 25.0),
        )
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver album songs error {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("lxserver album songs returned invalid payload")
        return data

    # ------------------------------------------------------------- 播放链接解析 --
    @log_lxserver_transport_errors("resolve")
    async def get_music_url(
        self,
        song_info: dict,
        quality: str = "128k",
        exclude_api_sources: list[str] | None = None,
        request_timeout: float | None = None,
        auto_switch_api_source: bool = True,
    ) -> dict | None:
        """调用 lxserver /api/music/url 解析直链。

        返回格式:
        {"url": "...", "type": "128k", "sourceName": "...", "sourceId": "...", ...}
        200 但无 url（脚本"成功"却拿不出直链，如平台未激活的静默空返回）时同样
        返回完整响应（url 为空串/缺失，含 attempts 供换源排除）。
        服务不可用状态上浮；其他非 200 返回 None。

        ``auto_switch_api_source`` 默认 True，保持既有行为（上游可在多个脚本间
        自动接力）。播放策略自己按脚本顺序编排时传 False，并用
        ``exclude_api_sources`` 排除其他脚本，把本次请求固定在一个脚本上；
        上游返回的 ``sourceId`` 必须等于该脚本 ID，调用方据此确认来源。
        """
        client = await self.get_client()
        body = {
            "songInfo": song_info,
            "quality": quality,
            "enableAutoSwitchApiSource": bool(auto_switch_api_source),
        }
        if exclude_api_sources:
            body["excludeApiSources"] = exclude_api_sources
        resp = await client.post(
            "/api/music/url", json=body,
            timeout=self.timeout if request_timeout is None else request_timeout,
        )
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        if resp.status_code != 200:
            logger.warning("lxserver get_music_url error %s: %.150s", resp.status_code, resp.text)
            return None
        data = resp.json()
        if isinstance(data, dict):
            return data
        return None

    # ------------------------------------------------------------- 歌词端点 --
    async def get_lyric(self, song_info: dict) -> dict | None:
        """调用 lxserver /api/music/lyric 获取歌词。"""
        client = await self.get_client()
        source = song_info.get("source") or ""
        songmid = song_info.get("songmid") or song_info.get("id") or ""
        params = {
            "source": source,
            "songmid": songmid,
            "name": song_info.get("name") or "",
            "singer": song_info.get("singer") or "",
            "hash": song_info.get("hash") or "",
            "interval": song_info.get("interval") or "",
            "copyrightId": song_info.get("copyrightId") or "",
        }
        try:
            resp = await client.get("/api/music/lyric", params=params, timeout=self.timeout)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and (data.get("lyric") or data.get("lrc")):
                    return data
        except Exception:
            pass

        # 降级尝试 POST 接口
        body = {"songInfo": song_info}
        resp = await client.post("/api/music/lyric", json=body, timeout=self.timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, dict):
            if "promise" in data and isinstance(data["promise"], dict):
                return data["promise"]
            return data
        return None

    # ------------------------------------------------------------- 榜单端点 --
    async def get_leaderboard_boards(self, source: str = "kg") -> list[dict]:
        """获取平台的可用榜单列表。"""
        src = normalize_source(source) or "kg"
        async with self.song_list_lock(src):
            client = await self.get_client()
            resp = await client.get("/api/music/leaderboard/boards", params={"source": src}, timeout=self.timeout)
        if resp.status_code != 200:
            logger.warning(
                "lxserver leaderboard boards error %s for %s: %.150s", resp.status_code, src, resp.text,
            )
            return []
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            return data["list"]
        if isinstance(data, list):
            return data
        return []

    async def get_song_list_tags(self, source: str) -> dict:
        src = normalize_source(source)
        if not src:
            raise ValueError("unsupported source")
        async with self.song_list_lock(src):
            client = await self.get_client()
            resp = await client.get("/api/music/songList/tags", params={"source": src}, timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver tags error {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        if not isinstance(data, dict):
            raise RuntimeError("lxserver tags returned invalid payload")
        return data

    async def get_song_lists(
        self, source: str, tag_id: str = "", sort_id: str = "", page: int = 1
    ) -> dict:
        src = normalize_source(source)
        if not src:
            raise ValueError("unsupported source")
        params = {"source": src, "tagId": tag_id or "", "sortId": sort_id or "", "page": max(1, int(page or 1))}
        async with self.song_list_lock(src):
            client = await self.get_client()
            resp = await client.get("/api/music/songList/list", params=params, timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver song lists error {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("lxserver song lists returned invalid payload")
        return data

    async def get_song_list_search(
        self, source: str, text: str, page: int = 1, *, timeout: float | None = None,
    ) -> dict:
        """歌单关键词搜索（lxserver 原生 /api/music/songList/search，v2.1.2 起自带）。

        上游 SDK 固定页大小（默认 20），不透传 limit；返回 {list, limit, total, source}。
        timeout 同时限制排队等锁和上游请求，避免慢源占住锁后拖过调用方预算。
        """
        src = normalize_source(source)
        keyword = str(text or "").strip()
        if not src:
            raise ValueError("unsupported source")
        if not keyword:
            raise ValueError("empty search keyword")
        params = {"source": src, "text": keyword, "page": max(1, int(page or 1))}

        if timeout is None:
            async with self.song_list_lock(src):
                client = await self.get_client()
                resp = await client.get("/api/music/songList/search", params=params, timeout=self.timeout)
        else:
            deadline = time.monotonic() + timeout
            async with asyncio.timeout(timeout):
                async with self.song_list_lock(src):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("song list search budget exhausted")
                    client = await self.get_client()
                    resp = await client.get(
                        "/api/music/songList/search", params=params, timeout=remaining,
                    )
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver song list search error {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("lxserver song list search returned invalid payload")
        return data

    async def get_song_list_detail(self, source: str, playlist_id: str, page: int = 1) -> dict:
        src = normalize_source(source)
        raw_id = str(playlist_id or "")
        if not src or not raw_id:
            raise ValueError("invalid source or playlist id")
        params = {"source": src, "id": raw_id, "page": max(1, int(page or 1))}
        async with self.song_list_lock(src):
            client = await self.get_client()
            resp = await client.get("/api/music/songList/detail", params=params, timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"lxserver song detail error {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("lxserver song detail returned invalid payload")
        return data

    @staticmethod
    def normalize_public_playlist(row: dict, source: str, kind: str = "playlist") -> dict:
        src = normalize_source(source)
        raw_id = str(
            (row.get("bangid") if kind == "chart" else None) or row.get("id") or row.get("specialId")
            or row.get("dissid") or row.get("playlist_id") or ""
        ).strip()
        name = str(row.get("name") or row.get("title") or "").strip()
        cover = str(row.get("img") or row.get("image") or row.get("pic") or row.get("cover") or "").strip()
        try:
            track_count = int(row.get("total") or row.get("songnum") or row.get("song_count") or 0)
        except (TypeError, ValueError):
            track_count = 0
        return {
            "id": raw_id,
            "kind": kind,
            "source": src,
            "name": name,
            "cover_url": cover,
            "track_count": track_count,
            "author": str(row.get("author") or row.get("nickname") or "").strip(),
            "description": str(row.get("desc") or row.get("description") or "").strip(),
            "updated_at": 0,
        }

    async def get_leaderboard_list(self, source: str, board_id: str, page: int = 1, *, strict: bool = False) -> list[dict]:
        """获取指定榜单内的歌曲列表并做数据映射。"""
        src = normalize_source(source)
        async with self.song_list_lock(src):
            client = await self.get_client()
            # lxserver 契约：榜单歌曲接口的参数名是 bangid（不是 id），缺失直接 400
            params = {"source": src, "bangid": board_id, "page": page}
            resp = await client.get("/api/music/leaderboard/list", params=params, timeout=self.timeout)
        if resp.status_code != 200:
            if strict:
                raise RuntimeError(f"lxserver leaderboard list error {resp.status_code}")
            logger.warning(
                "lxserver leaderboard list error %s for %s/%s: %.150s",
                resp.status_code, src, board_id, resp.text,
            )
            return []
        data = resp.json()
        raw_list = []
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            raw_list = data["list"]
        elif isinstance(data, list):
            raw_list = data
        elif strict:
            raise RuntimeError("lxserver leaderboard returned invalid payload")

        items = []
        for raw in raw_list:
            if not isinstance(raw, dict):
                continue
            item = map_lxserver_song(raw, fallback_source=src)
            self.cache_song_info(item["id"], raw)
            items.append(item)
        return items

    # ------------------------------------------------------------- 自定义音源管理 --
    @log_lxserver_transport_errors("list")
    async def list_custom_sources(self) -> list[dict]:
        """获取所有已导入的自定义音源列表。"""
        client = await self.get_client()
        resp = await client.get("/api/custom-source/list", timeout=self.timeout)
        # HTTP 故障不能伪装成空列表，否则激活时会误报源不存在。
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("sources"), list):
            return data["sources"]
        raise ValueError("lxserver custom-source/list returned invalid payload")

    async def _post_source_initialization(self, path: str, body: dict) -> httpx.Response:
        """管理写请求只发送一次；总超时不代表上游未保存/未执行，结果须再核对。"""
        client = await self.get_client()
        deadline = asyncio.timeout(self.management_timeout)
        try:
            async with deadline:
                return await client.post(path, json=body, timeout=self.management_timeout)
        except TimeoutError:
            if not deadline.expired():
                raise
            raise httpx.ReadTimeout("source management timed out; result unknown") from None

    @serialize_source_operation
    @log_lxserver_transport_errors("import", timeout_attr="management_timeout")
    async def import_custom_source(self, url: str, *, allow_unsafe_vm: bool = False) -> dict:
        """从 URL 导入自定义源。lxserver 端点期望 JSON {url}，成功返回 {success,id,metadata,...}。

        第三方脚本不受信任，本项目不再自动代答 lxserver 的“原生 VM 模式”
        （allowUnsafeVM）确认：默认显式 false，需要 VM 的脚本会拿到
        ``UnsafeVmRequired``，由上层明确报告“需要不安全运行环境、未做验证”，
        既不静默重试，也不伪装成普通脚本失败。
        """
        resp = await self._post_source_initialization(
            "/api/custom-source/import",
            {"url": url, "allowUnsafeVM": bool(allow_unsafe_vm)},
        )
        return self._parse_unsafe_aware(resp, "导入自定义源")

    @serialize_source_operation
    @log_lxserver_transport_errors("upload", timeout_attr="management_timeout")
    async def upload_custom_source(self, filename: str, script_content: str,
                                   *, allow_unsafe_vm: bool = False,
                                   replace_existing: bool = False) -> dict:
        """上传自定义源脚本文本。lxserver 端点期望 JSON {filename, content}，成功返回 {success,id,metadata,...}。

        与 import 同契约：默认显式 allowUnsafeVM=false，只在调用方明确要求时
        才允许；需要不安全 VM 的脚本抛 ``UnsafeVmRequired``，不做自动重放。
        ``replace_existing`` 仅为与 ManagedLxServerClient 的签名一致：lxserver
        HTTP 上传没有“同名更新”能力，同 ID 仍报“已存在”，由上层回退复用已有源。
        """
        resp = await self._post_source_initialization(
            "/api/custom-source/upload",
            {"filename": filename, "content": script_content,
             "allowUnsafeVM": bool(allow_unsafe_vm)},
        )
        return self._parse_unsafe_aware(resp, "上传自定义源")

    @serialize_source_operation
    @log_lxserver_transport_errors("toggle")
    async def toggle_custom_source(
        self, source_id: str, enable: bool, *, automatic: bool = False,
    ) -> bool:
        """启用或禁用某音源（lxserver 端点键名为 enabled）。

        ``automatic`` 只对运行时管理客户端有意义（启动恢复不重试已自动改为
        未激活的源）；直连 lxserver 时没有这项状态，照常切换。
        """
        client = await self.get_client()
        resp = await client.post(
            "/api/custom-source/toggle",
            json={"id": source_id, "enabled": bool(enable)},
            timeout=self.timeout,
        )
        data = self._parse_admin_resp(resp, f"切换自定义源 {source_id}")
        return bool(data.get("success", True))

    @serialize_source_operation
    async def delete_custom_source(self, source_id: str) -> bool:
        """删除某音源。"""
        client = await self.get_client()
        resp = await client.post("/api/custom-source/delete", json={"id": source_id}, timeout=self.timeout)
        data = self._parse_admin_resp(resp, f"删除自定义源 {source_id}")
        return bool(data.get("success", True))

    @serialize_source_operation
    async def reorder_custom_sources(self, source_ids: list[str]) -> dict:
        """调整激活脚本顺序（lxserver v2.1.2 原生端点）。

        上游契约：POST /api/custom-source/reorder，JSON 键为 sourceIds，沿用
        x-frontend-auth 管理认证；只改顺序，不改任何脚本的全局 enabled 状态。
        管理锁与 app 层共用同一 task 可重入锁域，排序请求之间不会交错。
        """
        ids = [str(item).strip() for item in (source_ids or []) if str(item).strip()]
        client = await self.get_client()
        resp = await client.post(
            "/api/custom-source/reorder",
            json={"sourceIds": ids},
            timeout=self.timeout,
        )
        # 上游若以 202/204 表示已接受/已生效（无响应体），不能按失败处理。
        if resp.status_code in (202, 204):
            return {"success": True}
        return self._parse_admin_resp(resp, "调整自定义源顺序")

    @staticmethod
    def _parse_admin_resp(resp: httpx.Response, action: str) -> dict:
        """lxserver 管理端点约定：HTTP 200 + {success: true} 才算成功，
        失败时（HTTP 500/403 或 success=false）抛 RuntimeError 带服务端错误文案。"""
        if resp.status_code in _LXSERVER_UNAVAILABLE_STATUSES:
            resp.raise_for_status()
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code == 200 and data.get("success") is not False:
            return data
        message = data.get("error") or data.get("message") or f"{action}失败 (HTTP {resp.status_code})"
        raise RuntimeError(message)

    def _parse_unsafe_aware(self, resp: httpx.Response, action: str) -> dict:
        """解析上传/导入响应；识别“需要不安全 VM”并抛专用异常，不重试。

        这类拒绝不是脚本语法或网络问题，重试没有意义，也不该被当成脚本永久
        失效；上层据此明确告知用户需要不安全运行环境、本次未做验证。
        """
        message = (f"{action}被拒绝：脚本需要 lxserver 的不安全原生 VM 运行环境；"
                   "本项目不自动授权、本次未做验证")
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        # 真实API以布尔字段请求确认，不能依赖错误文案或HTTP状态。
        if isinstance(payload, dict) and payload.get("requireUnsafe") is True:
            raise UnsafeVmRequired(message)
        try:
            return self._parse_admin_resp(resp, action)
        except RuntimeError as exc:
            if _UNSAFE_VM_HINT_RE.search(str(exc)):
                # 上游文案可能包含脚本密钥，不把原文嵌入公开异常。
                raise UnsafeVmRequired(message) from None
            raise

    async def set_source_enabled(
        self, target_id_or_name: str, enabled: bool, *, automatic: bool = False,
    ) -> bool:
        """设置单个源的启用状态（多源可同时启用）。若 target 不存在则直接返回 False，不触碰任何源。"""
        async with self.mgmt_lock:
            sources = await self.list_custom_sources()
            target = next(
                (
                    s
                    for s in sources
                    if str(s.get("id") or "") == target_id_or_name
                    or str(s.get("name") or "") == target_id_or_name
                ),
                None,
            )
            if not target:
                return False

            target_id = str(target.get("id") or "")
            if not target_id:
                return False
            # enabled 仅表示配置；failed/error 源即使 enabled 仍须显式重试初始化。
            if enabled and target.get("enabled") and target.get("status") == "success":
                return True
            if automatic:
                await self.toggle_custom_source(target_id, enabled, automatic=True)
            else:
                await self.toggle_custom_source(target_id, enabled)
            return True
