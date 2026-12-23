"""fnmusic-ext 拦截代理 (FastAPI + httpx).

功能：
1. 通用透传：所有非拦截路径原样转发到 trim-music unix socket
2. 搜索合并：GET /music/api/v1/search/track* （兼容 q/keyword，并行 musicdl）
3. 在线播放：stream + HLS 兜底 + transcode 空操作 + tee 缓存回放（音频与歌词 sidecar）
4. 在线元数据/歌词/封面
5. GET /_ext/healthz
"""
from __future__ import annotations

import asyncio
import bisect
import errno
import glob
import hashlib
import math
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import contextlib
import threading
import weakref
from collections import OrderedDict
from contextlib import asynccontextmanager, closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import Any, AsyncGenerator, Callable, Coroutine, NamedTuple
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
import anyio

# 预导入后端：安装/升级期间 venv 里的包可能被整目录原子替换，Python 3.11 的
# FileFinder 只按秒级 mtime 判断目录缓存，替换发生在同一秒内会留下缺子包/坏 .pyc
# 的旧视图——请求期惰性导入 anyio._backends 时便会 No module named。启动期显式
# 导入一次，之后运行期不再触发惰性查找（失败也在这里暴露，而非首个请求崩溃）。
try:
    import anyio._backends._asyncio  # noqa: F401
except Exception:  # noqa: BLE001
    pass
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse

try:  # 飞牛卷本地/远程判定：staged 落盘与远程目录迁移跳过的开关依据
    from .tee_save_mode import is_remote_mount as _is_remote_mount, should_stage as _should_stage
except ImportError:  # 兼容脚本式启动（无包上下文）
    from tee_save_mode import is_remote_mount as _is_remote_mount, should_stage as _should_stage

try:
    from . import recommend as dailyrec
    from .direct_play import DirectMediaTarget, DirectTargetBindings, FileTargetBindings
    from .scan_auth import ScanAdminSession, ScanAuthError, authx_header
    from . import localrecommend as localrec
    from . import localmatch
    from . import artist_identity
    from . import music_compat
    from .organize import target_dir as layout_target_dir, safe_part as safe_layout_part
    from .userstorage import (
        auto_user_root, effective_user_root, is_auto_user_dir_name, load_user_dir_names,
        merge_user_map, migrate_user_dirs, parse_user_map, set_user_dir_names,
        user_ref_name, validate_effective_roots,
    )
    from .organize import _ensure_target_dir as ensure_layout_dir
    from .media_url import hostname_for_log, validate_media_url
    from . import nmplaylists as nmpl
    from . import publicplaylists as pubpl
    from . import playlistsearch
    from . import transcode as tc
    from . import playback_cache as pbc
    from . import playback_cache_policy as pbc_policy
    from . import quality_policy as qp
    from .cache_gc import sweep_orphan_lyrics
    from .env_merge import (
        NETEASE_PLAYLIST_RECIPIENTS_KEY, env_file_lock, parse_env_file, parse_netease_playlist_recipient_guids,
        render_env, resolve_musicdl_official_search, write_env_atomic,
    )
    from .fnlog import diag as fn_diag
    from .fnlog import env_snapshot_lines, purge_stale, redact, setup_logging, write_env_snapshot
    from .fscheck import probe_dir_writable as _probe_dir_writable
    from .version import get_version
except ImportError:  # uvicorn --app-dir proxy
    import recommend as dailyrec  # type: ignore
    from direct_play import DirectMediaTarget, DirectTargetBindings, FileTargetBindings  # type: ignore
    from scan_auth import ScanAdminSession, ScanAuthError, authx_header  # type: ignore
    import localrecommend as localrec
    import localmatch  # type: ignore
    import artist_identity  # type: ignore
    import music_compat  # type: ignore
    from organize import target_dir as layout_target_dir, safe_part as safe_layout_part
    from userstorage import (  # type: ignore
        auto_user_root, effective_user_root, is_auto_user_dir_name, load_user_dir_names,
        merge_user_map, migrate_user_dirs, parse_user_map, set_user_dir_names,
        user_ref_name, validate_effective_roots,
    )
    from organize import _ensure_target_dir as ensure_layout_dir
    from media_url import hostname_for_log, validate_media_url  # type: ignore
    import nmplaylists as nmpl  # type: ignore
    import publicplaylists as pubpl  # type: ignore
    import playlistsearch  # type: ignore
    import transcode as tc  # type: ignore
    import playback_cache as pbc  # type: ignore
    import playback_cache_policy as pbc_policy  # type: ignore
    import quality_policy as qp  # type: ignore
    from cache_gc import sweep_orphan_lyrics  # type: ignore
    from env_merge import (  # type: ignore
        NETEASE_PLAYLIST_RECIPIENTS_KEY, env_file_lock, parse_env_file, parse_netease_playlist_recipient_guids,
        render_env, resolve_musicdl_official_search, write_env_atomic,
    )
    from fnlog import diag as fn_diag  # type: ignore
    from fnlog import env_snapshot_lines, purge_stale, redact, setup_logging, write_env_snapshot  # type: ignore
    from fscheck import probe_dir_writable as _probe_dir_writable  # type: ignore
    from version import get_version  # type: ignore

logger = logging.getLogger("fnmusic_proxy")
_SEARCH_DIAG_ID: ContextVar[str] = ContextVar("search_diagnostic_id", default="-")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
# httpx INFO 包含完整签名 URL；播放诊断仅记录歌曲、耗时和状态。
logging.getLogger("httpx").setLevel(logging.WARNING)
# 本地文件日志（logs/proxy.log，按天滚动保留 3 天）；失败静默降级为仅 stdout
setup_logging("fnmusic_proxy", "proxy")

_scan_admin_session = ScanAdminSession()

_HOME = dailyrec.home_dir()
DOWNLOAD_LAYOUTS = ("flat", "artist", "album", "artist_album")


class UserStorageError(RuntimeError):
    """Raised when an isolated per-user save cannot prove its owner."""

# lx 平台别名 → 规范代码（与 lxmusic-service/app.py 的 _SOURCE_ALIASES 保持一致）
_LX_ALIASES = {
    "kg": "kg",
    "kugou": "kg",
    "wy": "wy",
    "netease": "wy",
    "163": "wy",
    "mg": "mg",
    "migu": "mg",
    "tx": "tx",
    "qq": "tx",
    "tencent": "tx",
    "kw": "kw",
    "kuwo": "kw",
}
_LIBRARY_FILE_LOCK = threading.RLock()


def _initial_playback_cache_policy():
    values = {key: value for key, value in os.environ.items() if key in pbc_policy.WEBUI_SCHEMA}
    try:
        return pbc_policy.parse_playback_cache_policy(values), ""
    except ValueError as exc:
        return None, str(exc)


_INITIAL_PLAYBACK_CACHE_POLICY, _INITIAL_PLAYBACK_CACHE_ERROR = _initial_playback_cache_policy()


def _normalize_lx_sources(raw: str) -> list[str]:
    """LX_SOURCES 环境变量 → 规范平台代码列表；空 = 不限制（跟随 lx 服务配置）。"""
    out: list[str] = []
    for part in (raw or "").split(","):
        code = _LX_ALIASES.get(part.strip().lower(), "")
        if code and code not in out:
            out.append(code)
    return out


def _safe_liked_number(raw: str, default: float | int, *, integer: bool = False):
    """Invalid persisted settings must not prevent the proxy from starting."""
    try:
        value = int(raw) if integer else float(raw)
        if not math.isfinite(value):
            return default
        if integer:
            return value if 0 <= value <= 100 else default
        return value if value >= 0.5 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_scan_number(raw: str, default: float, lo: float, hi: float):
    """扫描时间窗配置的安全解析：非法/越界回落默认（0 允许，语义=不等待）。"""
    try:
        value = float(raw)
        if not math.isfinite(value) or value < lo or value > hi:
            return default
        return value
    except (TypeError, ValueError, OverflowError):
        return default


def _web_search_limit_from_env(raw: str | None, default: int = 50) -> int:
    """FNMUSIC_WEB_SEARCH_RESULT_LIMIT 安全解析：缺失/非法/越界回落默认 50。"""
    try:
        value = int(str(raw or "").strip())
    except (TypeError, ValueError, OverflowError):
        return default
    return value if 1 <= value <= 200 else default


def _parse_bool_default_true(raw: str | None) -> "bool | None":
    """解析默认为 true 的布尔开关；空值回退 True，非法拼写返回 None。"""
    text = str(raw or "").strip().lower()
    if not text or text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return None


def _initial_musicdl_official_search() -> bool:
    """musicdl 官方聚合搜索开关的启动初值（仅诊断展示用，真正选引擎的是
    musicdl 服务每次请求实时读 .env）。缺键时按统一规则判定：存量部署且已
    启用 musicdl → 旧版；否则新版。"""
    env: dict = {}
    file_ok = False
    try:
        path = os.environ.get("FNMUSIC_ENV_FILE") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", ".env")
        env = dict(parse_env_file(path)[0])
        # parse_env_file 对缺失文件不抛异常而返回空表：存在性必须单独判定
        file_ok = os.path.exists(path)
    except Exception:
        env = {}
    for key in ("FNMUSIC_MUSICDL_OFFICIAL_SEARCH", "FNMUSIC_MUSICDL_ENABLED"):
        if not str(env.get(key) or "").strip() and os.environ.get(key):
            env[key] = os.environ[key]
    return resolve_musicdl_official_search(
        env, env_file_exists=file_ok or "FNMUSIC_MUSICDL_ENABLED" in os.environ)


def _netease_recipient_guids_from_config(raw: str | None) -> tuple[str, ...] | None:
    if raw is None:
        return None
    try:
        return parse_netease_playlist_recipient_guids(raw)
    except ValueError:
        return ()


CONF = {
    "musicdl_url": os.environ.get("FNMUSIC_MUSICDL_URL", "http://127.0.0.1:8768"),
    "netease_url": os.environ.get("FNMUSIC_NETEASE_URL") or os.environ.get("FNMUSIC_MUSICBOX_URL", "http://127.0.0.1:8770"),
    "musicbox_url": os.environ.get("FNMUSIC_NETEASE_URL") or os.environ.get("FNMUSIC_MUSICBOX_URL", "http://127.0.0.1:8770"),
    "lx_url": os.environ.get("FNMUSIC_LX_URL", "http://127.0.0.1:8772"),
    "musicdl_enabled": os.environ.get("FNMUSIC_MUSICDL_ENABLED", "false").strip().lower() in ("true", "1", "yes"),
    "netease_enabled": os.environ.get("FNMUSIC_NETEASE_ENABLED", "false").strip().lower() in ("true", "1", "yes"),
    "lx_enabled": os.environ.get("FNMUSIC_LX_ENABLED", "false").strip().lower() in ("true", "1", "yes"),
    "netease_direct_play": os.environ.get("FNMUSIC_NETEASE_DIRECT_PLAY", "false").strip().lower() in ("true", "1", "yes", "on"),
    "musicdl_direct_play": os.environ.get("FNMUSIC_MUSICDL_DIRECT_PLAY", "false").strip().lower() in ("true", "1", "yes", "on"),
    # 实验开关：新版 musicdl 官方聚合搜索。代理只按它清搜索缓存，不改请求目标。
    "musicdl_official_search": _initial_musicdl_official_search(),
    "lx_direct_play": os.environ.get("FNMUSIC_LX_DIRECT_PLAY", "false").strip().lower() in ("true", "1", "yes", "on"),
    # 「允许 HTTP」：播放直连是否允许下发 http 直链。默认关闭，http 直链改走 NAS 中转。
    "direct_allow_http": os.environ.get("FNMUSIC_DIRECT_ALLOW_HTTP", "false").strip().lower() in ("true", "1", "yes", "on"),
    "lx_search_limit": int(os.environ.get("FNMUSIC_LX_SEARCH_LIMIT", "20")),
    "lx_quality": os.environ.get("FNMUSIC_LX_QUALITY", "lossless"),
    "netease_wait_s": float(os.environ.get("FNMUSIC_NETEASE_WAIT_S", "3.0")),
    # 输入停满这么久才向音源发起搜索。窗口内的新词会替换旧词并重新计时。
    "search_debounce_s": float(os.environ.get("FNMUSIC_SEARCH_DEBOUNCE_S", "1.0")),
    # 搜索深分页：本地优先布局不变，翻页越过在线首屏池时向音源增量取下一页
    # 把本页在线段填满（直到上游取尽或 deep_max_pages 封顶）。musicdl 库无
    # 分页参数，深分页只作用于网易/洛雪。
    "search_deep_page": os.environ.get("FNMUSIC_SEARCH_DEEP_PAGE", "true").lower() in ("true", "1", "yes"),
    "search_deep_max_pages": max(1, int(os.environ.get("FNMUSIC_SEARCH_DEEP_MAX_PAGES", "10"))),
    # 网页版单曲搜索一次返回的合计上限（issue #139）：官方网页单曲不翻页，
    # 只能控制单次响应数量；1-200，默认 50。显式分页请求与 App 不受它影响。
    "web_search_result_limit": _web_search_limit_from_env(
        os.environ.get("FNMUSIC_WEB_SEARCH_RESULT_LIMIT")),
    # 搜索结果显示来源前缀（热重载，管理页可改）：默认开；关闭后隐藏单曲与歌单搜索结果前缀
    "search_show_source": _parse_bool_default_true(os.environ.get("FNMUSIC_SEARCH_SHOW_SOURCE")) is not False,
    "netease_quality": os.environ.get("FNMUSIC_NETEASE_QUALITY", "lossless"),
    "netease_search_limit": int(os.environ.get("FNMUSIC_NETEASE_SEARCH_LIMIT", "50")),
    "upstream_sock": os.environ.get("FNMUSIC_UPSTREAM_SOCK", "/var/run/trim_music_upstream.socket"),
    "online_limit": int(os.environ.get("FNMUSIC_ONLINE_LIMIT", "30")),
    "search_list_path": os.environ.get("FNMUSIC_SEARCH_LIST_PATH", "data.list"),
    # 空串同样回退默认：WebUI 允许把该键清空（恢复默认），热重载也走这条回退
    "cache_dir": os.environ.get("FNMUSIC_CACHE_DIR") or os.path.join(_HOME, "cache"),
    # 空=从飞牛 shared_library.path 自动探测；测试可覆盖到临时目录
    "library_dir": os.environ.get("FNMUSIC_LIBRARY_DIR", ""),
    "cover_dir": os.environ.get("FNMUSIC_COVER_DIR", ""),
    "music_db": os.environ.get(
        "FNMUSIC_MUSIC_DB", "/usr/local/apps/@appdata/trim.music/db/music.db"
    ),
    # 边听边存：默认开；保存路径空=自动探测飞牛共享曲库，不可用自动回退
    "tee_save_enabled": os.environ.get("FNMUSIC_TEE_SAVE_ENABLED", "true").lower() in ("true", "1", "yes"),
    "tee_save_dir": os.environ.get("FNMUSIC_TEE_SAVE_DIR", ""),
    "tee_save_by_user": os.environ.get("FNMUSIC_TEE_SAVE_BY_USER", "false").lower() in ("true", "1", "yes"),
    "tee_save_dir_by_user": os.environ.get("FNMUSIC_TEE_SAVE_DIR_BY_USER", "{}"),
    "download_layout": os.environ.get("FNMUSIC_DOWNLOAD_LAYOUT", "flat")
        if os.environ.get("FNMUSIC_DOWNLOAD_LAYOUT", "flat") in
        ("flat", "artist", "album", "artist_album") else "flat",
    # 落盘方式（WebUI「目录设置」可改）：auto 按目标目录自动判定，direct 直写，
    # staged 本地中转；非法值回落 auto（tee_save_mode() 内兜底）
    "tee_save_mode": os.environ.get("FNMUSIC_TEE_SAVE_MODE", "auto").strip().lower(),
    "playback_cache_policy": _INITIAL_PLAYBACK_CACHE_POLICY,
    "playback_cache_policy_error": _INITIAL_PLAYBACK_CACHE_ERROR,
    # 收藏/加入歌单自动绑定本地：默认关；在线歌曲收藏后后台自动整轨下载并绑定本地文件，
    # 官方曲库收录后再把收藏/歌单写进官方（成功后删本地映射，避免双列表重复显示）
    "fav_auto_bind": os.environ.get("FNMUSIC_FAV_AUTO_BIND", "false").lower() in ("true", "1", "yes"),
    # 官方绑定轮询窗口（秒）：下载落库后等待官方扫入库并完成官方写入的时间上限
    "official_bind_timeout_s": float(os.environ.get("FNMUSIC_OFFICIAL_BIND_TIMEOUT_S", "120")),
    # 绑定等待中发现文件已落盘却迟迟未被官方收录（issue #180）：未配置扫描路径时，
    # 用触发用户自己的登录态请求官方曲库补扫一次。默认开；关闭后只等官方自行扫描。
    "bind_scan_fallback": os.environ.get("FNMUSIC_BIND_SCAN_FALLBACK", "true").lower() in ("true", "1", "yes"),
    # 边听边存切歌续传：允许并行完成的续传任务上限（防快速跳歌时的下载洪泛；0=关闭续传）
    "tee_handoff_max": int(os.environ.get("FNMUSIC_TEE_HANDOFF_MAX", "3")),
    # 曲库文件命名模板（issue #47）：占位符 {artist}/{title}/{source}，
    # 默认"歌手 - 歌名"（与历史行为一致）；非法路径字符逐段清洗
    "library_name_pattern": os.environ.get("FNMUSIC_LIBRARY_NAME_PATTERN", "{artist} - {title}"),
    # 自动下载封面：自动下载的音乐完整落库后，把源站封面内嵌进音频文件。
    # 飞牛扫描器只认内嵌图（dhowden/tag，无外置 cover.jpg 能力），这是官方
    # App 显示下载歌曲封面的唯一途径；封面在音乐落库成功后才处理，不存在
    # 音乐失败、封面先落污染目录的情况
    "auto_cover": os.environ.get("FNMUSIC_AUTO_COVER", "true").lower() in ("true", "1", "yes"),
    # 自动下载歌词（2.6.0）：默认关；仅边听边存开启时生效——音乐完整落库
    # 成功后才下载同名 .lrc 到歌曲所在目录（飞牛扫描入库即带歌词），音乐
    # 下载失败不产生任何歌词文件，不存在歌词先落污染目录的情况
    "lyric_auto_dl": os.environ.get("FNMUSIC_LYRIC_AUTO_DL", "false").lower() in ("true", "1", "yes"),
    # 在线取流 Range 探针：记录每条在线 /track/stream 的 Range 形态与落盘资格，
    # 用于真机确认手机播放器是否按定长窗口取流（那样边听边存永不触发）
    "stream_probe": os.environ.get("FNMUSIC_STREAM_PROBE", "true").lower() in ("true", "1", "yes"),
    # 标准音质转码（App 音质偏好=标准时走 HLS 转码而非直拉原文件）：
    # ffmpeg 输出 AAC fMP4 分片；宿主机无 ffmpeg 自动回落单分片桩
    "transcode_enabled": os.environ.get("FNMUSIC_TRANSCODE_ENABLED", "true").lower() in ("true", "1", "yes"),
    "transcode_bitrate": os.environ.get("FNMUSIC_TRANSCODE_BITRATE", "128k"),
    "transcode_hls_time": float(os.environ.get("FNMUSIC_TRANSCODE_HLS_TIME", "10")),
    "transcode_max_sessions": int(os.environ.get("FNMUSIC_TRANSCODE_MAX_SESSIONS", "2")),
    "transcode_ttl_s": float(os.environ.get("FNMUSIC_TRANSCODE_TTL_S", "90")),
    # 下载"标准"档目标码率：官方实测 MP3 320k（prepare quality=standard, FLAC 源 → 320067bps）
    "transcode_dl_bitrate": os.environ.get("FNMUSIC_TRANSCODE_DL_BITRATE", "320k"),
    # 落盘进曲库后通知官方重扫的接口路径（POST）；空=禁用。官方无公开文档，
    # 真机在官方 App 手动点一次扫描、从代理请求日志捕获真实路径后填入启用。
    # 支持「路径|JSON体」形态（如 /music/api/v1/shared-library/scan|{"guid":"..."}）
    "library_scan_path": (os.environ.get("FNMUSIC_LIBRARY_SCAN_PATH", "") or "").strip(),
    "library_scan_by_user": (os.environ.get("FNMUSIC_LIBRARY_SCAN_BY_USER", "{}") or "{}"),
    "scan_admin_username": (os.environ.get("FNMUSIC_SCAN_ADMIN_USERNAME", "") or "").strip(),
    "scan_admin_password": (os.environ.get("FNMUSIC_SCAN_ADMIN_PASSWORD", "") or "").strip(),
    "scan_admin_device_id": (os.environ.get("FNMUSIC_SCAN_ADMIN_DEVICE_ID", "") or "").strip(),
    # 落盘后延迟触发扫库的合并窗口（秒）：连续落盘多首合并为一次扫描，0=立即发
    "scan_delay_s": _safe_scan_number(os.environ.get("FNMUSIC_SCAN_DELAY_S", "3"), 3.0, 0.0, 600.0),
    # 扫库冷却窗口（秒）：触发一次后 N 秒内不再触发（成功失败都算），0=仅合并窗口兜底
    "scan_cooldown_s": _safe_scan_number(os.environ.get("FNMUSIC_SCAN_COOLDOWN_S", "90"), 90.0, 0.0, 3600.0),
    "merge_suggest": os.environ.get("FNMUSIC_MERGE_SUGGEST", "false").lower() in ("true", "1", "yes"),
    "online_sources": os.environ.get("FNMUSIC_ONLINE_SOURCES", "KuwoMusicClient,MiguMusicClient"),
    # lx 平台白名单（同 .env 的 LX_SOURCES；install.sh --sources lx-<平台> 写入）；
    # 空 = 不限制。GUID 第 3 段携带平台（online:lx:kg:xxx），据此过滤与透传 ?sources=
    "lx_sources": _normalize_lx_sources(os.environ.get("LX_SOURCES", "")),
    # 洛雪多源管理（WebUI 维护）：当前激活源地址与源列表 JSON，搜索结果来源标记用
    "lx_source_url": (os.environ.get("LX_SOURCE_URL") or "").strip(),
    "lx_source_list": os.environ.get("LX_SOURCE_LIST", "[]"),
    "lx_url_timeout": float(os.environ.get("LX_URL_TIMEOUT", "15.0")),
    "lx_resolver_timeout": float(os.environ.get("LX_RESOLVER_TIMEOUT", "8.0")),
    "lx_probe_timeout": float(os.environ.get("LX_PROBE_TIMEOUT", "3.0")),
    "lyric_field": os.environ.get("FNMUSIC_LYRIC_FIELD", "data.lyric"),
    "search_timeout": float(os.environ.get("FNMUSIC_SEARCH_TIMEOUT", "30")),
    "search_empty_retry": int(os.environ.get("FNMUSIC_SEARCH_EMPTY_RETRY", "1")),
    "search_empty_retry_delay": float(os.environ.get("FNMUSIC_SEARCH_EMPTY_RETRY_DELAY", "1.2")),
    "search_cache_ttl": float(os.environ.get("FNMUSIC_SEARCH_CACHE_TTL", "604800")),
    "late_page_wait_s": float(os.environ.get("FNMUSIC_LATE_PAGE_WAIT_S", "5.0")),
    "fav_dir": os.environ.get(
        "FNMUSIC_FAV_DIR", os.path.join(_HOME, "online_favorites")
    ),
    # 官方歌单内在线附加条目的存储目录（同 fav_dir 按用户分文件）
    "plt_dir": os.environ.get(
        "FNMUSIC_PLT_DIR", os.path.join(_HOME, "playlist_tracks")
    ),
    "llm_base_url": (os.environ.get("FNMUSIC_LLM_BASE_URL") or "").strip().rstrip("/"),
    "llm_model": (os.environ.get("FNMUSIC_LLM_MODEL") or "gpt-4o-mini").strip() or "gpt-4o-mini",
    "llm_daily_enabled": os.environ.get("FNMUSIC_LLM_DAILY_ENABLED", "false").strip().lower() in ("true", "1", "yes"),
    "llm_liked_enabled": os.environ.get("FNMUSIC_LLM_LIKED_ENABLED", "false").strip().lower() in ("true", "1", "yes"),
    "liked_refresh_hours": _safe_liked_number(os.environ.get("FNMUSIC_LIKED_REFRESH_HOURS", "0.5"), 0.5),
    "liked_size": _safe_liked_number(os.environ.get("FNMUSIC_LIKED_SIZE", "20"), 20, integer=True),
    # 统一官方七档播放与下载配置；未显式设置时为 None，由兼容策略从旧配置计算首档
    "play_quality": os.environ.get("FNMUSIC_PLAY_QUALITY") or None,
    "download_quality": os.environ.get("FNMUSIC_DOWNLOAD_QUALITY") or None,
    # v2.0.0：音质模式 high|balanced|smooth（档序见 quality_order，只影响在线取源）；
    # 推荐双开关 / 封面补全 / .env 热重载默认开，均可被 .env 覆盖
    "quality_mode": (os.environ.get("FNMUSIC_QUALITY_MODE") or "high").strip().lower(),
    # App 下载档（2.8.0）：app=跟随 App 显式请求，未知/缺省一律原文件（不擅自有损
    # 转码）；original=强制原文件；standard=强制 MP3 320k（官方"标准"档语义）
    "dl_quality": (os.environ.get("FNMUSIC_DL_QUALITY") or "app").strip().lower(),
    "recommend_hot": os.environ.get("FNMUSIC_RECOMMEND_HOT", "true").lower() in ("true", "1", "yes"),
    "recommend_daily": os.environ.get("FNMUSIC_RECOMMEND_DAILY", "true").lower() in ("true", "1", "yes"),
    "public_playlists_enabled": os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_ENABLED", "false").lower() in ("true", "1", "yes"),
    "public_playlists_sync_all": os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL", "false").lower() in ("true", "1", "yes"),
    "public_playlists_selection": os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_SELECTION", ""),
    "public_playlists_by_user": os.environ.get("FNMUSIC_PUBLIC_PLAYLISTS_BY_USER", ""),
    # 网易账号歌单注入（2.6.0）：默认关；需网易盒子启用并扫码登录，
    # 音乐页在热门推荐与官方歌单之间展示账号自建歌单（只读，不回写网易）
    "netease_my_playlists": os.environ.get("FNMUSIC_NETEASE_MY_PLAYLISTS", "false").lower() in ("true", "1", "yes"),
    "netease_playlist_user_guids": _netease_recipient_guids_from_config(
        os.environ.get(NETEASE_PLAYLIST_RECIPIENTS_KEY)),
    # 网易云歌单常驻（issue #38）：默认关；勾选后即使当前音源不是网易盒子，
    # 网易账号歌单仍注入且其曲目可播放（musicbox 进程由 webui 对账常驻保活）。
    # 只放宽歌单/播放链路；搜索仍仅在网易盒子为当前音源时使用网易结果
    "netease_playlist_resident": os.environ.get("FNMUSIC_NETEASE_PLAYLIST_RESIDENT", "false").lower() in ("true", "1", "yes"),
    "cover_enrich": os.environ.get("FNMUSIC_COVER_ENRICH", "true").lower() in ("true", "1", "yes"),
    # 在线封面出口（issue #48）：proxy=同源直出字节（官方手机 App 不跟随跨域
    # 302，直出是它在 App 内显示的唯一可靠形态）；redirect=保留旧 302 外链行为
    "cover_mode": (os.environ.get("FNMUSIC_COVER_MODE") or "proxy").strip().lower(),
    "env_watch": os.environ.get("FNMUSIC_ENV_WATCH", "true").lower() in ("true", "1", "yes"),
    # 官方端点取证：未拦截的 /music/api 请求首见 INFO、之后每 50 次采样一条；
    # =detail 时逐条记录。官方 App 更新引入新端点时（如 2.5.0 前的 download/*），
    # 日志可直接看到客户端在调什么，避免"Unknown 元数据"类问题无迹可循
    "trace_forward": os.environ.get("FNMUSIC_TRACE_FORWARD", "").strip().lower() in ("detail", "1", "true", "yes"),
}

_REDACT_KEY_PARTS = ("api_key", "apikey", "token", "secret", "password")

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

CACHE_EXTS = ("mp3", "flac", "wav", "ogg", "opus", "m4a", "aac", "ape", "wv", "dsf", "dff", "tta")

# 飞牛 Kl() 归一化：mpeg/mp3→mp3，wav/pcm→wav，m4a/aac/mp4→m4a，其余小写原样（flac/ogg/ape/wv…）
_FORMAT_ALIASES = {
    "mp3": "mp3",
    "mpeg": "mp3",
    "mpga": "mp3",
    "flac": "flac",
    "wav": "wav",
    "wave": "wav",
    "pcm": "wav",
    "lpcm": "wav",
    "ogg": "ogg",
    "vorbis": "ogg",
    "opus": "opus",
    "m4a": "m4a",
    "mp4": "m4a",
    "mp4a": "m4a",
    "aac": "m4a",
    "alac": "m4a",
    "ape": "ape",
    "wv": "wv",
    "wavpack": "wv",
    "dsf": "dsf",
    "dff": "dff",
    "dsd": "dsd",
    "tta": "tta",
    "tak": "tak",
    "wma": "wma",
    "aiff": "aiff",
    "aif": "aiff",
}


# 模块级搜索缓存
_SEARCH_CACHE: dict[str, dict] = {}
# 每个登录用户当前要搜的词。换词时作废这个用户其余关键词的缓存，不刷新 ts。
_USER_SEARCH_GEN: dict[str, int] = {}
_USER_SEARCH_WORD: dict[str, str] = {}
# 每个用户正在等待的输入窗口。新词到达时 set，让上一词立刻结束等待。
_SEARCH_DEBOUNCE: dict[str, asyncio.Event] = {}
# fetch_* 读这个范围：搜索框用凭证哈希，补链加 ":play"，联想加 ":suggest"。
_FETCH_SCOPE: ContextVar[str] = ContextVar("fnmusic_fetch_scope", default="")
_SCOPE_HEADER = "X-Fnmusic-Scope"


class _SupersededSearch:
    """同一用户的更新关键词替换了这次搜索。"""


_SUPERSEDED = _SupersededSearch()


class SourceSearchGate:
    """一个音源同时只跑一个关键词。每个用户在队列里只留最新词。

    cancellable 时，同一用户的新词取消正在跑的搜索并立刻开始。
    否则等当前请求自然结束，丢掉响应，再搜新词。其他用户按到达顺序排在后面。
    """

    def __init__(self, cancellable: bool):
        self.cancellable = cancellable
        self._epoch = 0
        self._running: dict | None = None
        self._queue: list[dict] = []

    def reset(self) -> None:
        self._epoch += 1
        job = self._running
        self._running = None
        queued = self._queue
        self._queue = []
        if job and job.get("task") and not job["task"].done():
            job["task"].cancel()
        for slot in queued:
            _resolve_waiters(slot, _SUPERSEDED)
        if job:
            _resolve_waiters(job, _SUPERSEDED)

    async def run(self, scope: str, keyword: str, factory):
        fut = asyncio.get_running_loop().create_future()
        self._admit(scope, keyword, factory, fut)
        self._pump()
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            self._detach(fut)
            raise

    def _admit(self, scope: str, keyword: str, factory, fut) -> None:
        running = self._running
        if running and running["scope"] == scope and running["keyword"] == keyword and not running.get("superseded"):
            running["waiters"].append(fut)
            return
        if running and running["scope"] == scope and running["keyword"] != keyword:
            running["superseded"] = True
            _resolve_waiters(running, _SUPERSEDED)
            if self.cancellable:
                task = running.get("task")
                if task and not task.done():
                    task.cancel()
            self._upsert(scope, keyword, factory, fut, front=True)
            return
        self._upsert(scope, keyword, factory, fut, front=False)

    def _upsert(self, scope: str, keyword: str, factory, fut, front: bool) -> None:
        for slot in self._queue:
            if slot["scope"] != scope:
                continue
            if slot["keyword"] != keyword:
                _resolve_waiters(slot, _SUPERSEDED)
                slot["keyword"] = keyword
                slot["factory"] = factory
                slot["waiters"] = [fut]
            else:
                slot["waiters"].append(fut)
            if front:
                self._queue.remove(slot)
                self._queue.insert(0, slot)
            return
        slot = {"scope": scope, "keyword": keyword, "factory": factory, "waiters": [fut]}
        if front:
            self._queue.insert(0, slot)
        else:
            self._queue.append(slot)

    def _detach(self, fut) -> None:
        running = self._running
        if running and fut in running["waiters"]:
            running["waiters"].remove(fut)
            if not running["waiters"]:
                # 无等待者的请求不再占预算；重试不复用它，也不等取消收尾。
                running["superseded"] = True
                self._running = None
                task = running.get("task")
                if task and not task.done():
                    task.cancel()
                self._pump()
            return
        for slot in list(self._queue):
            if fut in slot["waiters"]:
                slot["waiters"].remove(fut)
                if not slot["waiters"]:
                    self._queue.remove(slot)
                return

    def _pump(self) -> None:
        if self._running is not None or not self._queue:
            return
        slot = self._queue.pop(0)
        job = {
            "scope": slot["scope"],
            "keyword": slot["keyword"],
            "factory": slot["factory"],
            "waiters": slot["waiters"],
            "superseded": False,
            "task": None,
        }
        job["epoch"] = self._epoch
        self._running = job
        job["task"] = asyncio.get_running_loop().create_task(self._execute(job))

    async def _execute(self, job: dict) -> None:
        result = _SUPERSEDED
        try:
            result = await job["factory"]()
        except asyncio.CancelledError:
            result = _SUPERSEDED
        except Exception as exc:
            result = exc
        # 取消之后不能再 await，否则事件循环会把清理和下一词一起丢掉。
        self._finish(job, result)

    def _finish(self, job: dict, result) -> None:
        if job.get("epoch") != self._epoch:
            _resolve_waiters(job, _SUPERSEDED)
            return
        if self._running is job:
            self._running = None
        if job.get("superseded") or result is _SUPERSEDED:
            _resolve_waiters(job, _SUPERSEDED)
        elif isinstance(result, Exception):
            _resolve_waiters(job, result, error=True)
        else:
            _resolve_waiters(job, result)
        self._pump()


def _resolve_waiters(job: dict, result, error: bool = False) -> None:
    for fut in job.get("waiters", []):
        if fut.done():
            continue
        if error:
            fut.set_exception(result)
        else:
            fut.set_result(result)


def _note_user_keyword(scope: str, keyword: str) -> int:
    """记下这个用户正在搜的词。换词时清掉该用户其他词的缓存，ts 归零而不是续期。"""
    if _USER_SEARCH_WORD.get(scope) != keyword:
        _USER_SEARCH_GEN[scope] = _USER_SEARCH_GEN.get(scope, 0) + 1
        _USER_SEARCH_WORD[scope] = keyword
        for entry in _SEARCH_CACHE.values():
            if entry.get("credentials") == scope and entry.get("keyword") != keyword:
                entry["superseded"] = True
                entry["items"] = []
                entry["ts"] = 0
        pending = _SEARCH_DEBOUNCE.get(scope)
        if pending is not None:
            pending.set()
    return _USER_SEARCH_GEN.get(scope, 1)


async def _wait_search_debounce(scope: str) -> asyncio.Event | None:
    """停手满 search_debounce_s 才返回当前窗口。0 表示不延迟。"""
    delay = float(CONF.get("search_debounce_s") or 0)
    if delay <= 0:
        return None
    event = asyncio.Event()
    _SEARCH_DEBOUNCE[scope] = event
    try:
        await asyncio.wait_for(event.wait(), timeout=delay)
    except asyncio.TimeoutError:
        pass
    return event


def _user_search_stale(entry: dict, scope: str) -> bool:
    return bool(entry.get("superseded")) or entry.get("gen") != _USER_SEARCH_GEN.get(scope)


def reset_source_search_gates() -> None:
    for gate in (_LX_SEARCH_GATE, _MUSICDL_SEARCH_GATE, _MUSICBOX_SEARCH_GATE):
        gate.reset()
    _USER_SEARCH_GEN.clear()
    _USER_SEARCH_WORD.clear()
    _SEARCH_DEBOUNCE.clear()


_LX_SEARCH_GATE = SourceSearchGate(cancellable=True)
_MUSICDL_SEARCH_GATE = SourceSearchGate(cancellable=False)
_NETEASE_SEARCH_GATE = SourceSearchGate(cancellable=False)
_MUSICBOX_SEARCH_GATE = _NETEASE_SEARCH_GATE


def _search_ttl(entry: dict) -> float:
    # Backend IDs/URLs are memory scoped; positive results revalidate in 5m.
    # 超时交回的空列表也是 partial。先看有没有歌，避免把 0 条缓存半分钟，
    # 用户紧接着再搜同词还是空的。
    if not entry.get("items"):
        return 10.0
    if entry.get("partial"):
        return 30.0
    return min(float(CONF.get("search_cache_ttl", 604800)), 300.0)


def _clean_search_cache() -> None:
    now = time.time()
    try:
        expired = [k for k, v in _SEARCH_CACHE.items() if now - v.get("accessed", v.get("ts", 0)) >= 900]
        if len(_SEARCH_CACHE) > 2000:
            expired += sorted(_SEARCH_CACHE,
                              key=lambda k: _SEARCH_CACHE.get(k, {}).get("accessed", 0))[:1000]
    except RuntimeError:
        # 本地优先匹配的工作线程会经回查链并发触碰同一缓存（asyncio.to_thread），
        # 迭代竞态时放弃本轮机会性清理即可，无需重试。
        return
    for key in expired:
        entry = _SEARCH_CACHE.pop(key, {})
        task = entry.get("task")
        if task and not task.done():
            task.cancel()
        ext = entry.get("extend_task")
        if ext and not ext.done():
            ext.cancel()


def _set_search_cache(keyword: str, entry: dict) -> None:
    _clean_search_cache()
    _SEARCH_CACHE[keyword] = entry


# === .env 热重载（FNMUSIC_ENV_WATCH=1 默认开） ===
# WebUI 切源 / 手工编辑 .env 后无需重启 proxy：白名单键同步进 CONF 与
# os.environ（recommend 的 LLM 配置直接读环境变量），并清空搜索缓存让
# 新选音源立即生效。储存目录两键（FNMUSIC_TEE_SAVE_DIR/FNMUSIC_CACHE_DIR）
# 已白名单化热重载；其余路径/端口类配置不在白名单，仍需重启。
_ENV_WATCH_KEYS: dict[str, tuple[str, str]] = {
    "FNMUSIC_MUSICDL_ENABLED": ("musicdl_enabled", "bool"),
    "FNMUSIC_NETEASE_ENABLED": ("netease_enabled", "bool"),
    "FNMUSIC_LX_ENABLED": ("lx_enabled", "bool"),
    "FNMUSIC_NETEASE_DIRECT_PLAY": ("netease_direct_play", "direct_bool"),
    "FNMUSIC_MUSICDL_DIRECT_PLAY": ("musicdl_direct_play", "direct_bool"),
    "FNMUSIC_MUSICDL_OFFICIAL_SEARCH": ("musicdl_official_search", "bool"),
    "FNMUSIC_LX_DIRECT_PLAY": ("lx_direct_play", "direct_bool"),
    "FNMUSIC_DIRECT_ALLOW_HTTP": ("direct_allow_http", "direct_bool"),
    "FNMUSIC_ONLINE_SOURCES": ("online_sources", "str"),
    "LX_SOURCES": ("lx_sources", "lx_sources"),
    "LX_SOURCE_URL": ("lx_source_url", "str"),
    "LX_SOURCE_LIST": ("lx_source_list", "str"),
    "LX_URL_TIMEOUT": ("lx_url_timeout", "lx_timeout"),
    "LX_RESOLVER_TIMEOUT": ("lx_resolver_timeout", "lx_timeout"),
    "LX_PROBE_TIMEOUT": ("lx_probe_timeout", "lx_timeout"),
    "FNMUSIC_SEARCH_DEEP_PAGE": ("search_deep_page", "bool"),
    "FNMUSIC_SEARCH_DEEP_MAX_PAGES": ("search_deep_max_pages", "deep_pages"),
    "FNMUSIC_WEB_SEARCH_RESULT_LIMIT": ("web_search_result_limit", "web_search_limit"),
    "FNMUSIC_SEARCH_SHOW_SOURCE": ("search_show_source", "strict_bool_default_true"),
    "FNMUSIC_PLAY_QUALITY": ("play_quality", "play_quality"),
    "FNMUSIC_DOWNLOAD_QUALITY": ("download_quality", "download_quality"),
    "FNMUSIC_QUALITY_MODE": ("quality_mode", "quality_mode"),
    "FNMUSIC_NETEASE_QUALITY": ("netease_quality", "netease_quality"),
    "FNMUSIC_DL_QUALITY": ("dl_quality", "dl_quality"),
    "FNMUSIC_TEE_SAVE_ENABLED": ("tee_save_enabled", "bool"),
    "FNMUSIC_TEE_SAVE_DIR": ("tee_save_dir", "str"),
    "FNMUSIC_TEE_SAVE_BY_USER": ("tee_save_by_user", "bool"),
    "FNMUSIC_TEE_SAVE_DIR_BY_USER": ("tee_save_dir_by_user", "str"),
    "FNMUSIC_DOWNLOAD_LAYOUT": ("download_layout", "download_layout"),
    "FNMUSIC_TEE_SAVE_MODE": ("tee_save_mode", "tee_save_mode"),
    "FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED": ("", "str"),
    "FNMUSIC_PLAYBACK_CACHE_MAX_MB": ("", "str"),
    "FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED": ("", "str"),
    "FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS": ("", "str"),
    # 歌曲缓存目录（WebUI「储存 → 目录设置」可改）：变更时把已落库歌曲的
    # .ref 去重标记迁到新目录，避免换目录后同一首歌重新出网、曲库重复
    "FNMUSIC_CACHE_DIR": ("cache_dir", "cache_dir"),
    "FNMUSIC_FAV_AUTO_BIND": ("fav_auto_bind", "bool"),
    "FNMUSIC_OFFICIAL_BIND_TIMEOUT_S": ("official_bind_timeout_s", "bind_timeout"),
    "FNMUSIC_BIND_SCAN_FALLBACK": ("bind_scan_fallback", "bool"),
    "FNMUSIC_TEE_HANDOFF_MAX": ("tee_handoff_max", "tee_handoff_max"),
    "FNMUSIC_AUTO_COVER": ("auto_cover", "bool"),
    "FNMUSIC_LYRIC_AUTO_DL": ("lyric_auto_dl", "bool"),
    "FNMUSIC_LIBRARY_SCAN_PATH": ("library_scan_path", "str"),
    "FNMUSIC_LIBRARY_SCAN_BY_USER": ("library_scan_by_user", "str"),
    "FNMUSIC_SCAN_ADMIN_USERNAME": ("scan_admin_username", "str"),
    "FNMUSIC_SCAN_ADMIN_PASSWORD": ("scan_admin_password", "str"),
    "FNMUSIC_SCAN_ADMIN_DEVICE_ID": ("scan_admin_device_id", "str"),
    "FNMUSIC_SCAN_DELAY_S": ("scan_delay_s", "scan_delay"),
    "FNMUSIC_SCAN_COOLDOWN_S": ("scan_cooldown_s", "scan_cooldown"),
    "FNMUSIC_RECOMMEND_HOT": ("recommend_hot", "bool"),
    "FNMUSIC_RECOMMEND_DAILY": ("recommend_daily", "bool"),
    "FNMUSIC_PUBLIC_PLAYLISTS_ENABLED": ("public_playlists_enabled", "bool"),
    "FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL": ("public_playlists_sync_all", "bool"),
    "FNMUSIC_PUBLIC_PLAYLISTS_SELECTION": ("public_playlists_selection", "str"),
    "FNMUSIC_PUBLIC_PLAYLISTS_BY_USER": ("public_playlists_by_user", "str"),
    "FNMUSIC_NETEASE_MY_PLAYLISTS": ("netease_my_playlists", "bool"),
    NETEASE_PLAYLIST_RECIPIENTS_KEY: ("netease_playlist_user_guids", "netease_playlist_guids"),
    "FNMUSIC_NETEASE_PLAYLIST_RESIDENT": ("netease_playlist_resident", "bool"),
    "FNMUSIC_COVER_DIR": ("cover_dir", "str"),
    "FNMUSIC_COVER_ENRICH": ("cover_enrich", "bool"),
    "FNMUSIC_COVER_MODE": ("cover_mode", "str"),
    "FNMUSIC_TRACE_FORWARD": ("trace_forward", "bool"),
    "FNMUSIC_TRANSCODE_ENABLED": ("transcode_enabled", "bool"),
    "FNMUSIC_TRANSCODE_BITRATE": ("transcode_bitrate", "str"),
    "FNMUSIC_TRANSCODE_HLS_TIME": ("transcode_hls_time", "seconds"),
    "FNMUSIC_TRANSCODE_MAX_SESSIONS": ("transcode_max_sessions", "session_limit"),
    "FNMUSIC_TRANSCODE_TTL_S": ("transcode_ttl_s", "ttl_seconds"),
    "FNMUSIC_TRANSCODE_DL_BITRATE": ("transcode_dl_bitrate", "str"),
    "FNMUSIC_LLM_BASE_URL": ("llm_base_url", "llm_url"),
    "FNMUSIC_LLM_API_KEY": ("", "str"),
    "FNMUSIC_LLM_MODEL": ("llm_model", "llm_model"),
    # issue #83：协议/输出上限/每日限额/附加参数运行期读取，热重载即生效
    "FNMUSIC_LLM_PROTOCOL": ("", "str"),
    "FNMUSIC_LLM_MAX_TOKENS": ("", "runtime_int"),
    "FNMUSIC_LLM_DAILY_TOKEN_LIMIT": ("", "runtime_int"),
    "FNMUSIC_LLM_EXTRA_BODY": ("", "str"),
    "FNMUSIC_LLM_DAILY_ENABLED": ("llm_daily_enabled", "strict_bool"),
    "FNMUSIC_LLM_LIKED_ENABLED": ("llm_liked_enabled", "strict_bool"),
    "FNMUSIC_LIKED_REFRESH_HOURS": ("liked_refresh_hours", "liked_hours"),
    "FNMUSIC_LIKED_SIZE": ("liked_size", "liked_size"),
    "FNMUSIC_SEARCH_TIMEOUT": ("search_timeout", "seconds"),
    # issue #29：推荐构建预算/候选数/逐首校验运行期可调（recommend.py 动态读 os.environ）
    "FNMUSIC_RECOMMEND_BUDGET_S": ("", "runtime_float"),
    "FNMUSIC_RECOMMEND_CANDIDATES": ("", "runtime_int"),
    "FNMUSIC_LLM_TIMEOUT_S": ("", "runtime_float"),
    "FNMUSIC_RECOMMEND_VERIFY_PLAYABLE": ("", "bool"),
    "FNMUSIC_RECOMMEND_VERIFY_TIMEOUT_S": ("", "runtime_float"),
    "FNMUSIC_REC_SEARCH_CONCURRENCY": ("", "runtime_int"),
    "FNMUSIC_REC_SEARCH_INTERVAL": ("", "runtime_float"),
}
_ENV_WATCH_INTERVAL_S = 2.0
_ENV_WATCH_DEBOUNCE_S = 0.5


def _env_watch_path() -> str:
    return os.environ.get("FNMUSIC_ENV_FILE") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", ".env"
    )


def _env_watch_parse(raw: str, kind: str):
    if kind == "netease_playlist_guids":
        return _netease_recipient_guids_from_config(raw)
    raw = str(raw or "").strip()
    if kind == "direct_bool":
        return raw.lower() in ("true", "1", "yes", "on")
    if kind == "strict_bool_default_true":
        return _parse_bool_default_true(raw)
    if kind in ("bool", "strict_bool"):
        if kind == "strict_bool" and raw.lower() not in ("true", "1", "yes", "false", "0", "no", ""):
            return None
        return raw.lower() in ("true", "1", "yes")
    if kind in ("runtime_float", "runtime_int"):
        if not raw:
            return raw  # Empty restores the getter's default.
        try:
            value = int(raw) if kind == "runtime_int" else float(raw)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            return None
    if kind in ("liked_hours", "seconds", "bind_timeout", "ttl_seconds"):
        try:
            if not math.isfinite(float(raw)):
                return None
        except (TypeError, ValueError, OverflowError):
            return None
    if kind == "cache_dir":
        # 空值=恢复默认（<home>/cache）；不要用旧环境变量兜底
        return raw or os.path.join(dailyrec.home_dir(), "cache")
    if kind == "download_layout":
        return raw if raw in DOWNLOAD_LAYOUTS else None
    if kind == "session_limit":
        try:
            return max(1, min(100, int(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "play_quality":
        try:
            return qp.normalize_quality(raw, default=None)
        except ValueError:
            return None
    if kind == "download_quality":
        raw_clean = raw.lower()
        if raw_clean == "app":
            return "app"
        try:
            return qp.normalize_quality(raw, default=None)
        except ValueError:
            return None
    if kind == "quality_mode":
        return raw.lower() if raw.lower() in ("high", "balanced", "smooth") else None
    if kind == "tee_save_mode":
        return raw.lower() if raw.lower() in ("auto", "direct", "staged") else None
    if kind == "dl_quality":
        return raw.lower() if raw.lower() in ("app", "original", "standard") else None
    if kind == "netease_quality":
        return raw.lower() if raw.lower() in _NETEASE_QUALITY_LADDER else None
    if kind == "lx_sources":
        return _normalize_lx_sources(raw)
    if kind == "llm_url":
        return raw.rstrip("/")
    if kind == "llm_model":
        return raw or "gpt-4o-mini"
    if kind == "liked_hours":
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if value >= 0.5 else None
    if kind == "liked_size":
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if 0 <= value <= 100 else None
    if kind == "seconds":
        try:
            return max(1.0, min(60.0, float(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "lx_timeout":
        try:
            value = float(raw)
            return value if 1.0 <= value <= 300.0 else None
        except (TypeError, ValueError):
            return None
    if kind == "bind_timeout":
        try:
            return max(10.0, min(3600.0, float(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "scan_delay":
        try:
            value = float(raw)
            return value if math.isfinite(value) and 0.0 <= value <= 600.0 else None
        except (TypeError, ValueError):
            return None
    if kind == "scan_cooldown":
        try:
            value = float(raw)
            return value if math.isfinite(value) and 0.0 <= value <= 3600.0 else None
        except (TypeError, ValueError):
            return None
    if kind == "scan_number":
        # 兼容旧调用或通用测试
        try:
            value = float(raw)
            return value if math.isfinite(value) and 0 <= value <= 3600.0 else None
        except (TypeError, ValueError):
            return None
    if kind == "ttl_seconds":
        try:
            return max(10.0, min(3600.0, float(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "mb_int":
        try:
            return max(1, min(102400, int(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "tee_handoff_max":
        try:
            return max(0, min(20, int(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "deep_pages":
        try:
            return max(1, min(50, int(raw)))
        except (TypeError, ValueError):
            return None
    if kind == "web_search_limit":
        # 空串=恢复默认 50；非法/越界返回 None，保持上次有效值
        if not raw:
            return 50
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if 1 <= value <= 200 else None
    return raw


def _migrate_media_refs(old_dir: str, new_dir: str) -> int:
    """cache_dir 变更后把旧目录的 *.ref 去重标记复制到新目录（不删原件）。

    .ref 记录已落库歌曲的文件词干，丢了会让同一首歌重新出网、曲库出现重复
    文件；用复制而非搬移，迁移失败（旧目录不可读等）只告警不阻断热重载。
    """
    if not old_dir or not new_dir or old_dir == new_dir:
        return 0
    try:
        names = os.listdir(old_dir)
    except OSError:
        return 0
    try:
        os.makedirs(new_dir, exist_ok=True)
    except OSError as exc:
        logger.warning("cache_dir 迁移：无法创建 %s: %s", new_dir, exc)
        return 0
    moved = 0
    for name in names:
        if not name.endswith(".ref"):
            continue
        dst = os.path.join(new_dir, name)
        if os.path.exists(dst):
            moved += 1
            continue
        try:
            shutil.copyfile(os.path.join(old_dir, name), dst)
            moved += 1
        except OSError as exc:
            logger.warning("cache_dir 迁移：%s 复制失败: %s", name, exc)
    if moved:
        logger.info("cache_dir 变更：已迁移 %d 个 .ref 去重标记到 %s", moved, new_dir)
    return moved


def apply_env_hot_reload(env_path: "str | None" = None) -> list[str]:
    # Cache-root changes must move .ref records after an in-flight organization
    # group has published its new paths, never halfway through that group.
    with _LIBRARY_FILE_LOCK:
        return _apply_env_hot_reload(env_path)


def _apply_env_hot_reload(env_path: "str | None" = None) -> list[str]:
    """解析 .env 应用白名单键；返回变化的 CONF 键（仅环境项返回环境键）。

    先验证再同步环境原始字符串；recommend 等模块直接读 os.environ。
    下载任务使用代号固定配置快照，重载后旧任务只能写旧身份路径。
    """
    global _DL_CONFIG_GENERATION
    path = env_path or _env_watch_path()
    kv = dict(parse_env_file(path)[0])
    for env_key, kind in (
        ("FNMUSIC_TEE_SAVE_DIR_BY_USER", "下载目录映射"),
        ("FNMUSIC_LIBRARY_SCAN_BY_USER", "曲库重扫映射"),
    ):
        if env_key in kv:
            parse_user_map(kv[env_key], kind=kind)
    candidate = dict(CONF)
    for env_key, (conf_key, _kind) in _ENV_WATCH_KEYS.items():
        if env_key in kv:
            candidate[conf_key] = kv[env_key]
    try:
        directory_map = parse_user_map(candidate.get("tee_save_dir_by_user"), kind="下载目录映射")
        if directory_map:
            global_root = str(candidate.get("tee_save_dir") or "").strip() or detect_library_dir()
            validate_effective_roots(candidate, directory_map, global_root)
    except ValueError as exc:
        raise ValueError(f"下载目录映射无效: {exc}") from exc
    changed: list[str] = []
    old_cache_dir = CONF.get("cache_dir")
    for env_key, (conf_key, kind) in _ENV_WATCH_KEYS.items():
        if env_key not in kv:
            continue
        value = _env_watch_parse(kv[env_key], kind)
        if value is None:
            continue
        previous = os.environ.get(env_key, "")
        os.environ[env_key] = str(kv[env_key])
        if conf_key and CONF.get(conf_key) != value:
            CONF[conf_key] = value
            changed.append(conf_key)
        elif not conf_key and _env_watch_parse(previous, kind) != value:
            # API keys and runtime budgets are not stored in CONF. They still
            # need to reach the reload handler, even in an otherwise unchanged save.
            changed.append(env_key)
    try:
        playback_policy = pbc_policy.parse_playback_cache_policy(kv)
    except ValueError as exc:
        # 手改 .env 产生非法策略时保留上一组有效设置；没有上一组时暂停自动回收。
        playback_policy_error = str(exc)
        if CONF.get("playback_cache_policy_error") != playback_policy_error:
            CONF["playback_cache_policy_error"] = playback_policy_error
            changed.append("playback_cache_policy_error")
        logger.warning("Invalid playback cache policy in %s: %s", path, playback_policy_error)
    else:
        if CONF.get("playback_cache_policy") != playback_policy:
            CONF["playback_cache_policy"] = playback_policy
            changed.append("playback_cache_policy")
        if CONF.get("playback_cache_policy_error"):
            CONF["playback_cache_policy_error"] = ""
            changed.append("playback_cache_policy_error")
    if "cache_dir" in changed:
        _migrate_media_refs(old_cache_dir or "", CONF["cache_dir"])
    if set(changed) & {"tee_save_mode", "cache_dir", "tee_save_dir", "tee_save_by_user", "tee_save_dir_by_user"}:
        # 落盘方式/目标目录/缓存目录任一变化，此前的 staged 判定全部作废，
        # 不清空的话旧判定会一直复用到重启
        _TEE_STAGED_CACHE.clear()
    if set(changed) & {"playback_cache_policy", "cache_dir"}:
        request_playback_cache_sweep()
    if set(changed) & {"scan_admin_username", "scan_admin_password", "scan_admin_device_id"}:
        _scan_admin_session.invalidate()
    if set(changed) & _DL_CONFIG_KEYS:
        _DL_CONFIG_GENERATION += 1
    if set(changed) & {"quality_mode", "netease_quality", "play_quality"}:
        _sync_netease_quality()
    if set(changed) & _LX_CONFIG_KEYS:
        _sync_lx_config_epoch()
    if set(changed) & {"lx_url_timeout", "lx_resolver_timeout", "lx_probe_timeout"}:
        # New callers must not join a task still using the previous timeout budget.
        global _LX_RESOLVE_EPOCH
        _LX_RESOLVE_EPOCH += 1
        _LX_FRESH_COOLDOWN.clear()
    # 「允许 HTTP」对三个音源同时生效：切换后旧直链绑定全部作废，重新起播按新策略执行
    for provider, conf_name in _DIRECT_PLAY_CONF_KEYS.items():
        if conf_name in changed or "direct_allow_http" in changed or set(changed) & (
                _SOURCE_CONF_KEYS | {"quality_mode", "netease_quality", "lx_quality", "play_quality", "netease_playlist_resident"}):
            _DIRECT_PLAY_GENERATIONS[provider] += 1
            _DIRECT_TARGET_BINDINGS.invalidate_source(provider, _DIRECT_PLAY_GENERATIONS[provider])
    return changed


def _reset_search_cache() -> None:
    tasks = [
        t for entry in _SEARCH_CACHE.values()
        for t in (entry.get("task"), entry.get("extend_task"))
        if t and not t.done()
    ]
    for task in tasks:
        task.cancel()
    _SEARCH_CACHE.clear()


def _env_watch_stat(path: "str | None" = None):
    try:
        st = os.stat(path or _env_watch_path())
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


# 音源集合相关的 CONF 键：任一变化意味着推荐缓存里的旧源曲目可能不可播（issue #22）
# issue #75：洛雪解析身份相关配置（音质/音源/开关）。任一变化都让在途解析与钉链
# 失效，避免旧音质配置的解析结果写回新配置下的首播。
_LX_CONFIG_KEYS = {"lx_enabled", "lx_quality", "play_quality", "quality_mode", "lx_sources", "lx_source_url", "lx_source_list"}
_DL_CONFIG_KEYS = {
    "play_quality", "download_quality", "quality_mode", "dl_quality",
    "netease_quality", "lx_quality", "lx_enabled", "netease_enabled", "musicdl_enabled",
    "online_sources", "lx_sources", "lx_source_url", "lx_source_list",
}


def effective_play_quality_conf() -> str:
    """当前生效的播放档位：优先新配置；未配置时从旧 CONF 动态计算首档兼容。"""
    explicit = CONF.get("play_quality")
    if explicit:
        try:
            return qp.normalize_quality(explicit)
        except ValueError:
            pass
    values = {
        "FNMUSIC_PLAY_QUALITY": CONF.get("play_quality") or "",
        "FNMUSIC_QUALITY_MODE": CONF.get("quality_mode") or "high",
        "FNMUSIC_LX_ENABLED": "1" if CONF.get("lx_enabled") else "0",
        "FNMUSIC_LX_QUALITY": CONF.get("lx_quality") or "lossless",
        "FNMUSIC_NETEASE_QUALITY": CONF.get("netease_quality") or "lossless",
    }
    return qp.effective_play_quality(values)


def effective_download_quality_conf() -> str:
    """当前生效的下载档位：优先新配置；未配置时旧 standard 迁移为 exhigh (320k)。"""
    explicit = CONF.get("download_quality")
    if explicit:
        if str(explicit).strip().lower() == "app":
            return "app"
        try:
            return qp.normalize_quality(explicit)
        except ValueError:
            pass
    values = {
        "FNMUSIC_DOWNLOAD_QUALITY": CONF.get("download_quality") or "",
        "FNMUSIC_DL_QUALITY": CONF.get("dl_quality") or "app",
    }
    return qp.effective_download_quality(values)
_SOURCE_CONF_KEYS = {
    "musicdl_enabled", "netease_enabled", "lx_enabled", "online_sources", "lx_sources",
    "lx_source_url", "lx_source_list",
}
_DIRECT_PLAY_CONF_KEYS = {
    "netease": "netease_direct_play",
    "musicdl": "musicdl_direct_play",
    "lx": "lx_direct_play",
}
_DIRECT_PLAY_GENERATIONS = {provider: 0 for provider in _DIRECT_PLAY_CONF_KEYS}
_DIRECT_TARGET_BINDINGS = DirectTargetBindings()
_DIRECT_FILE_BINDINGS = FileTargetBindings()
# 「允许 HTTP」关闭时被改走 NAS 中转的登记：键为凭据作用域摘要与歌曲 GUID，
# 值为主机单调时钟下的过期时间。只存摘要与 GUID，不保存直链地址。
# 直连开关仍开启时，登记命中的非零 Range 请求按「直连关闭」处理。
_DIRECT_POLICY_RELAY_TTL_S = 3600.0
_DIRECT_POLICY_RELAY_MAX = 512
_DIRECT_POLICY_RELAY: OrderedDict[str, float] = OrderedDict()


def _remember_direct_policy_relay(scope: str, guid: str) -> None:
    """登记一次策略改道并刷新有效期；超出上限时淘汰最旧的条目。"""
    key = f"{scope}\0{guid}"
    _DIRECT_POLICY_RELAY.pop(key, None)
    _DIRECT_POLICY_RELAY[key] = time.monotonic() + _DIRECT_POLICY_RELAY_TTL_S
    while len(_DIRECT_POLICY_RELAY) > _DIRECT_POLICY_RELAY_MAX:
        _DIRECT_POLICY_RELAY.popitem(last=False)


def _direct_policy_relayed(scope: str, guid: str) -> bool:
    """判断该客户端作用域下的这首歌是否处于策略改道状态；命中即续期，过期即清除。"""
    key = f"{scope}\0{guid}"
    deadline = _DIRECT_POLICY_RELAY.get(key)
    if deadline is None:
        return False
    if deadline <= time.monotonic():
        _DIRECT_POLICY_RELAY.pop(key, None)
        return False
    _remember_direct_policy_relay(scope, guid)
    return True

_LIKED_TASKS: dict[str, asyncio.Task] = {}
_LIKED_WAKEUP: asyncio.Event | None = None
_LIKED_BUILD_LOCK: asyncio.Lock | None = None
_LIKED_EPOCH = 0
_DAILY_EPOCHS = {"daily": 0, "hot": 0}


def _cancel_daily_tasks(kinds: set[str] | None = None) -> None:
    # Cancellation can race a completed wait_for child; invalidate publication
    # synchronously as well, without disturbing the other recommendation kind.
    for kind in kinds if kinds is not None else _DAILY_EPOCHS:
        _DAILY_EPOCHS[kind] = _DAILY_EPOCHS.get(kind, 0) + 1
    for key in list(_DAILY_TASKS):
        if kinds is not None and str(key).rsplit(":", 2)[-2] not in kinds:
            continue
        old = _DAILY_TASKS.pop(key, None)
        if old is not None and not old.done():
            old.cancel()
    for key in list(_EMPTY_BUILD_COOLDOWN):
        if kinds is None or str(key).rsplit(":", 2)[-2] in kinds:
            _EMPTY_BUILD_COOLDOWN.pop(key, None)


def _wake_liked_scheduler() -> None:
    if _LIKED_WAKEUP is not None:
        _LIKED_WAKEUP.set()


def _liked_source_fingerprint() -> str:
    return localrec.current_source_fingerprint(CONF)


def _liked_runtime_usable() -> bool:
    return dailyrec.llm_liked_enabled() and dailyrec.llm_liked_size() > 0


def _liked_generation_current(epoch: int, fingerprint: str) -> bool:
    return (epoch == _LIKED_EPOCH and _liked_runtime_usable()
            and fingerprint == localrec.liked_config_fingerprint(_liked_source_fingerprint()))


async def _run_liked_build(
    fastapi_app: FastAPI, user_guid: str, fingerprint: str, epoch: int,
) -> None:
    global _LIKED_BUILD_LOCK
    if _LIKED_BUILD_LOCK is None:
        _LIKED_BUILD_LOCK = asyncio.Lock()
    try:
        # Includes queued accounts, not just concurrent model calls: one global
        # generation at a time, with a fresh epoch check after acquiring the lock.
        async with _LIKED_BUILD_LOCK:
            if not _liked_generation_current(epoch, fingerprint):
                return
            # Discovery can finish after another build published a fresh batch.
            # Recheck persisted due state when this queued account gets its turn.
            due = await asyncio.to_thread(
                localrec.llm_build_due, user_guid, fingerprint, time.time(),
                db_path=str(CONF.get("music_db") or dailyrec.music_db_path()),
            )
            if not due or not _liked_generation_current(epoch, fingerprint):
                return
            bundle = await localrec.build_llm_bundle(
                user_guid=user_guid,
                db_path=str(CONF.get("music_db") or dailyrec.music_db_path()),
                llm_http=get_llm_client(fastapi_app),
                build_track=build_online_track,
                netease_client=get_netease_client(fastapi_app) if CONF["netease_enabled"] else None,
                musicbox_client=get_musicbox_client(fastapi_app) if CONF["netease_enabled"] else None,
                netease_enabled=CONF["netease_enabled"],
                lx_client=get_lx_client(fastapi_app) if CONF.get("lx_enabled") else None,
                lx_enabled=bool(CONF.get("lx_enabled")),
                lx_sources=CONF.get("lx_sources") or None,
                source_fingerprint=_liked_source_fingerprint(),
                publication_guard=lambda: _liked_generation_current(epoch, fingerprint),
                get_source_fingerprint=_liked_source_fingerprint,
                source_enabled=lambda track: _source_enabled(str(track.get("guid") or "")),
                online_favorites=load_online_favorites,
            )
            if _liked_generation_current(epoch, fingerprint) and not bundle.get("tracks"):
                logger.info("[llm] liked_build_empty user=%s", user_guid)
                localrec.record_llm_failure(user_guid, time.time(), fingerprint)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(
            "[llm] liked_build_failed user=%s exc=%s detail=%s",
            user_guid, type(error).__name__, redact(str(error)),
        )
        if _liked_generation_current(epoch, fingerprint):
            localrec.record_llm_failure(user_guid, time.time(), fingerprint)
    finally:
        # A cancelled old generation can finish after a replacement was queued.
        if _LIKED_TASKS.get(user_guid) is asyncio.current_task():
            _LIKED_TASKS.pop(user_guid, None)


def _due_liked_accounts(db_path: str, fingerprint: str, now: float) -> list[str]:
    """SQLite discovery, eligibility and persisted state reads stay off the loop."""
    due = []
    for user_guid in dict.fromkeys(localrec.list_user_guids(db_path)):
        if not user_guid.strip() or user_guid == "shared":
            continue
        if not localrec.llm_build_due(user_guid, fingerprint, now, db_path=db_path):
            continue
        rows = localrec.read_library(db_path, user_guid)
        if sum(bool(row.get("valid") and not row.get("favorite") and row.get("guid"))
               for row in rows) >= 20:
            due.append(user_guid)
    return due


async def _schedule_liked_builds(fastapi_app: FastAPI) -> None:
    if not _liked_runtime_usable():
        return
    epoch = _LIKED_EPOCH
    fingerprint = localrec.liked_config_fingerprint(_liked_source_fingerprint())
    db_path = str(CONF.get("music_db") or dailyrec.music_db_path())
    users = await asyncio.to_thread(_due_liked_accounts, db_path, fingerprint, time.time())
    if not _liked_generation_current(epoch, fingerprint):
        return
    for user_guid in users:
        if user_guid in _LIKED_TASKS:
            continue
        _LIKED_TASKS[user_guid] = asyncio.create_task(
            _run_liked_build(fastapi_app, user_guid, fingerprint, epoch)
        )


async def _liked_scheduler_loop(fastapi_app: FastAPI) -> None:
    global _LIKED_WAKEUP, _LIKED_BUILD_LOCK
    _LIKED_WAKEUP = asyncio.Event()
    _LIKED_BUILD_LOCK = asyncio.Lock()
    try:
        while True:
            # Clear before enumeration: a reload while the worker is reading
            # SQLite must trigger another pass rather than lose its wakeup.
            _LIKED_WAKEUP.clear()
            try:
                await _schedule_liked_builds(fastapi_app)
            except Exception as error:
                logger.debug("liked scheduler pass failed: %s", error)
            delay = min(30.0, max(1.0, dailyrec.llm_liked_refresh_hours() * 1800.0))
            try:
                await asyncio.wait_for(_LIKED_WAKEUP.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
    finally:
        _LIKED_WAKEUP = None


async def _log_retention_loop() -> None:
    """日志保留独立于配置监听开关，按小时检查三天期限。"""
    while True:
        try:
            await asyncio.to_thread(purge_stale)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("log retention failed: %s", type(exc).__name__)
        await asyncio.sleep(3600)


def _invalidate_daily_llm_cache() -> int:
    """Invalidate daily bundles only, retaining hot charts and Netease ownership.

    The general source-change invalidator intentionally releases the source
    slot, so usage/LLM connection reloads cannot use it.
    """
    day = dailyrec.today_key()
    removed = 0
    for suffix in (".json", ".fallback.json"):
        pattern = os.path.join(dailyrec.recommend_cache_dir(), "*", f"daily-{day}{suffix}")
        for path in glob.glob(pattern):
            try:
                os.remove(path)
                removed += 1
            except OSError as error:
                logger.warning("failed to invalidate daily LLM cache %s: %s", path, error)
    return removed


def _refresh_recommend_config(changed: list[str] | set[str]) -> None:
    """Apply recommendation side effects independently of the file watcher.

    apply_env_hot_reload reports environment-only keys too, so rotating an API
    key without changing a CONF value follows exactly the same path.
    """
    global _LIKED_EPOCH
    changes = set(changed)
    source_changed = bool(_SOURCE_CONF_KEYS & changes)
    connection_changed = bool({"llm_base_url", "llm_model", "FNMUSIC_LLM_API_KEY",
                               "FNMUSIC_LLM_PROTOCOL", "FNMUSIC_LLM_EXTRA_BODY"} & changes)
    liked_changed = source_changed or connection_changed or bool(
        {"llm_liked_enabled", "liked_size"} & changes
    )
    if source_changed:
        removed = dailyrec.invalidate_today_cache_all_users()
        _cancel_daily_tasks()
        logger.info("音源配置变化(%s)：已失效当日推荐缓存 %d 个",
                    ",".join(sorted(_SOURCE_CONF_KEYS & changes)), removed)
    elif ("llm_daily_enabled" in changes
          or (connection_changed and CONF.get("llm_daily_enabled"))):
        # LLM usage/connection changes affect daily only. A public hot chart
        # and today's Netease source-slot owner are unrelated and must survive.
        removed = _invalidate_daily_llm_cache()
        _cancel_daily_tasks({"daily"})
        logger.info("大模型每日推荐用途/连接变化：已失效每日推荐缓存 %d 个", removed)
    if liked_changed:
        _LIKED_EPOCH += 1
        tasks = list(_LIKED_TASKS.values())
        _LIKED_TASKS.clear()
        for task in tasks:
            task.cancel()
        removed = localrec.invalidate_llm_bundles()
        logger.info("大模型猜你喜欢配置/音源变化：已失效缓存 %d 个", removed)
    budget_or_timeout_changed = bool({"FNMUSIC_LLM_TIMEOUT_S", "FNMUSIC_LLM_MAX_TOKENS"} & changes)
    cleared_liked_failures = 0
    if budget_or_timeout_changed:
        for cooldown_key in [k for k in list(_EMPTY_BUILD_COOLDOWN) if str(k).rsplit(":", 2)[-2] == "daily"]:
            _EMPTY_BUILD_COOLDOWN.pop(cooldown_key, None)
        cleared_liked_failures = localrec.clear_llm_failure_state()
    llm_keys_changed = sorted(
        k for k in changes
        if k.startswith(("llm_", "FNMUSIC_LLM_", "liked_"))
    )
    if llm_keys_changed:
        logger.info(
            "[llm] config_reloaded changed=%s enabled=%s daily=%s liked=%s protocol=%s model=%s timeout_s=%g max_tokens=%d daily_limit=%d cleared_liked_cooldown=%d",
            ",".join(llm_keys_changed),
            dailyrec.llm_enabled(),
            dailyrec.llm_daily_enabled(),
            dailyrec.llm_liked_enabled(),
            dailyrec.llm_protocol(),
            dailyrec.llm_model(),
            dailyrec.llm_timeout_s(),
            dailyrec.llm_max_tokens(),
            dailyrec.llm_daily_token_limit(),
            cleared_liked_failures,
        )
    if liked_changed or "liked_refresh_hours" in changes or cleared_liked_failures > 0:
        # An interval-only save keeps the batch and its first-fetch timestamp;
        # the scheduler simply reevaluates the new deadline.
        _wake_liked_scheduler()


async def _env_watch_loop() -> None:
    last = _env_watch_stat()
    migration_retry_at = 0.0
    netease_init_retry_at = 0.0
    while True:
        try:
            await asyncio.sleep(_ENV_WATCH_INTERVAL_S)
            if CONF.get("netease_playlist_user_guids") is None and time.monotonic() >= netease_init_retry_at:
                netease_init_retry_at = time.monotonic() + 30
                try:
                    await asyncio.to_thread(initialize_netease_playlist_users)
                except (ValueError, OSError):
                    logger.warning("网易账号歌单用户名单未初始化，将重试")
            if not CONF.get("public_playlists_by_user") and time.monotonic() >= migration_retry_at:
                migration_retry_at = time.monotonic() + 30
                try:
                    await asyncio.to_thread(migrate_public_playlist_users)
                except Exception as exc:
                    logger.debug("public playlist migration pending: %s", exc)
            cur = _env_watch_stat()
            if cur is None or cur == last:
                last = cur
                continue
            await asyncio.sleep(_ENV_WATCH_DEBOUNCE_S)
            settled = _env_watch_stat()
            if settled != cur:
                continue  # 仍在写入，下一轮再看
            # A large audio copy must not block the event loop while waiting
            # for its thread lock. Retry this same file revision next tick.
            if not _LIBRARY_FILE_LOCK.acquire(blocking=False):
                continue
            try:
                changed = apply_env_hot_reload()
                last = settled
            finally:
                _LIBRARY_FILE_LOCK.release()
            if changed:
                if "tee_save_dir" in changed or "library_dir" in changed:
                    _reevaluate_privileges()
                _reset_search_cache()
                _refresh_recommend_config(changed)
                logger.info(".env 热重载生效: %s", ",".join(sorted(changed)))
                for key in sorted(changed):
                    logger.info("[cfg] %s", redact(f"{key}={_conf_log_value(key, CONF.get(key))}"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("env watch loop error: %s", e)


def _source_config() -> dict:
    return {k: v for k, v in CONF.items() if k.endswith(("_enabled", "_url", "_limit", "_quality", "_sources")) or k == "online_sources"}


def _search_scope(request: Request) -> str:
    auth = [request.headers.get(k, "") for k in ("cookie", "authorization", "x-trim-music-temp-token")]
    config = _source_config()
    filters = sorted((k, v) for k, v in request.query_params.multi_items() if k not in ("page", "q", "query", "keyword"))
    return hashlib.sha256(json.dumps([auth, config, filters, request.url.path], sort_keys=True).encode()).hexdigest()


def _netease_runtime_usable() -> bool:
    """网易盒子歌单/播放运行期链路可用性：当前音源是网易盒子，或网易云歌单常驻生效。

    只覆盖歌单注入、已登记网易曲目，以及客户端歌单搜索；
    歌曲搜索聚合（_aggregate_search/深分页/专辑搜索）仍只看 netease_enabled。
    常驻模式不把网易混进歌曲搜索（issue #38 需求 1）。
    """
    return bool(CONF.get("netease_enabled")) or bool(CONF.get("netease_playlist_resident"))


def _source_enabled(guid: str) -> bool:
    source = source_from_online_guid(guid)
    if source == "netease":
        if not _netease_runtime_usable():
            return False
    elif not CONF.get({"lx": "lx_enabled"}.get(source, "musicdl_enabled")):
        return False
    if source == "lx":
        # lx 平台白名单（online:lx:<platform>:<id>）；未配置 = 跟随 lx 服务全部已启用平台
        selected = CONF.get("lx_sources") or []
        if selected:
            parts = guid.split(":")
            return len(parts) >= 4 and parts[2] in selected
        return True
    if source != "netease" and CONF.get("online_sources"):
        selected = {name.strip().lower().removesuffix("musicclient") for name in str(CONF["online_sources"]).split(",")}
        return source.lower() in selected
    return True


ONLINE_TRIAL_MARKERS = (
    "(试听)",
    "（试听）",
    "试听片段",
    "片段试听",
    "试听版",
    "[试听]",
    "【试听】",
    "- 试听",
    " - 试听",
)


def is_playable_online_track(item: dict, require_id: bool = False, allow_paywall: bool = False) -> bool:
    """最终防线校验：过滤无音频流或试听标记的不可播曲目。"""
    if not isinstance(item, dict):
        return False

    title = str(item.get("title") or item.get("name") or item.get("song_name") or "").strip()
    if not title:
        return False

    if require_id:
        sid = str(item.get("id") or item.get("song_id") or item.get("guid") or "").strip()
        if not sid:
            return False

    # 1. 标题含试听标记
    if any(marker in title for marker in ONLINE_TRIAL_MARKERS):
        return False

    # 2. 字段试听标记
    if item.get("is_trial") is True or item.get("freeTrialInfo") or item.get("freeTrialPrivilege"):
        return False
    if int(item.get("is_free_part") or 0) != 0 or int(item.get("fail_process") or 0) == 4:
        return False

    # 3. 收费/VIP 拦截；第三方搜索候选由调用方按需放行，播放时仍会重新解析校验
    if not allow_paywall and item.get("verified") is not True:
        if int(item.get("pay_type") or 0) != 0:
            return False
        if int(item.get("pkg_price") or 0) != 0 or int(item.get("price") or 0) != 0:
            return False
        fee = item.get("fee")
        if fee is not None:
            try:
                if int(fee) not in (0, 8):
                    return False
            except (ValueError, TypeError):
                pass

    # 4. 显式不可播/无流标记
    if item.get("unplayable") is True or item.get("playable") is False:
        return False
    if item.get("has_stream") is False:
        return False

    # 5. 音频流直链校验：若带有 download_url 或 url 键，则必须合法可用，绝不能是空串或 404
    if "download_url" in item:
        d_url = str(item.get("download_url") or "").strip()
        if not d_url or not d_url.startswith(("http://", "https://")) or "404/error.html" in d_url or "error.html" in d_url:
            return False
    if "url" in item:
        u = str(item.get("url") or "").strip()
        if not u or "404/error.html" in u or "error.html" in u:
            return False

    # 6. 片段时长校验（<=35s 且带有试听迹象）
    duration = item.get("duration_s") or (item.get("duration") or 0)
    try:
        duration_s = float(duration)
        if 0 < duration_s <= 35 and ("试听" in title or item.get("is_trial")):
            return False
    except (ValueError, TypeError):
        pass

    return True


def _same_recording(left: dict, right: dict) -> bool:
    """Conservative identity: never strip live/remix/version markers."""
    for key in ("title", "artist", "version"):
        a, b = (str(x.get(key) or "").strip().casefold() for x in (left, right))
        if a != b or (key != "version" and not a):
            return False
    try:
        a, b = float(left.get("duration_s") or 0), float(right.get("duration_s") or 0)
        return math.isfinite(a) and math.isfinite(b) and a > 0 and b > 0 and abs(a - b) <= 2.0
    except (TypeError, ValueError):
        return False


def deduplicate_online_items(items: list[dict]) -> list[dict]:
    """Keep the published representative and strict recording alternatives."""
    result: list[dict] = []
    seen = set()
    for item in items:
        if not is_playable_online_track(item):
            continue
        guid = online_guid_from_item(item)
        if guid in seen:
            continue
        seen.add(guid)
        representative = next((x for x in result if _same_recording(x, item)), None)
        if representative is None:
            representative = dict(item)
            representative["_alternatives"] = list(item.get("_alternatives", []))
            result.append(representative)
        else:
            alternatives = representative.setdefault("_alternatives", [])
            if guid not in {online_guid_from_item(x) for x in alternatives}:
                alternatives.append({k: v for k, v in item.items() if k != "_alternatives"})
    return result


def play_format_from_ext(ext: str | None) -> str:
    raw = (ext or "mp3").strip().lower().lstrip(".")
    if raw.startswith("audio/"):
        raw = raw.split("/", 1)[-1]
    return _FORMAT_ALIASES.get(raw, raw or "mp3")


def _sanitize_content_disposition(value: str) -> str:
    """把 Content-Disposition 里的非 latin-1 文件名规范化为 RFC 6266/5987 格式。

    上游（官方 trim-music）在交付转码/下载文件时会在 filename="..." 填入原始中文歌名，
    同时在 filename*=UTF-8''... 填入 URL 编码的歌名。Starlette 要求所有响应头
    必须能被 latin-1 编码，否则抛出 UnicodeEncodeError 导致 500 报错。
    本函数将 filename="..." 中的非 ASCII 字符替换为安全字符，并确保 filename*= 存在。
    """
    m_star = re.search(r"filename\*=([^;]+)", value, re.IGNORECASE)
    m_plain = re.search(r'filename="([^"]+)"', value, re.IGNORECASE)
    if not m_plain:
        m_plain = re.search(r'filename=([^; ]+)', value, re.IGNORECASE)

    raw_fn = m_plain.group(1) if m_plain else "track"
    ext = "." + raw_fn.rsplit(".", 1)[-1] if "." in raw_fn else ""
    ascii_fn = re.sub(r'[^\x20-\x7e]', '_', raw_fn)
    if not ascii_fn.strip() or ascii_fn == ext:
        ascii_fn = f"track{ext}"

    if m_star:
        star_part = f"filename*={m_star.group(1).strip()}"
    else:
        quoted = quote(raw_fn, encoding="utf-8")
        star_part = f"filename*=UTF-8''{quoted}"

    disposition = value.split(";")[0].strip() or "attachment"
    return f'{disposition}; filename="{ascii_fn}"; {star_part}'


def filter_headers(headers: Any, exclude_keys: set | None = None) -> dict:
    exclude = HOP_BY_HOP | {k.lower() for k in (exclude_keys or set())}
    out = {}
    for k, v in headers.items():
        if k.lower() in exclude:
            continue
        try:
            str(v).encode("latin-1")
            out[k] = v
        except UnicodeEncodeError:
            if k.lower() == "content-disposition":
                out[k] = _sanitize_content_disposition(str(v))
            else:
                out[k] = str(v).encode("latin-1", errors="replace").decode("latin-1")
    return out


def copy_incoming_headers(request: Request) -> dict:
    """透传鉴权 Cookie / Token。Starlette 头名为小写，需显式回填以免丢失 music-token。

    authx 为新版官方前端登录后的逐请求签名头（含时间戳与随机数），
    原样转发给上游即可通过校验；切勿缓存或复用其值。"""
    headers = filter_headers(request.headers, exclude_keys={"host", "content-length"})
    headers["accept-encoding"] = "identity"
    for key in ("cookie", "authorization", "x-trim-music-temp-token", "authx"):
        val = request.headers.get(key)
        if val:
            headers[key] = val
    return headers


def get_by_path(d: Any, path: str) -> Any:
    curr = d
    for p in path.split("."):
        if isinstance(curr, dict) and p in curr:
            curr = curr[p]
        else:
            return None
    return curr


def set_by_path(d: dict, path: str, val: Any):
    parts = path.split(".")
    curr = d
    for p in parts[:-1]:
        if p not in curr or not isinstance(curr[p], dict):
            curr[p] = {}
        curr = curr[p]
    curr[parts[-1]] = val


def extract_keyword(request: Request) -> str:
    """前端打包用 q，部分调用/验收用 keyword。"""
    params = request.query_params
    return (params.get("keyword") or params.get("q") or params.get("query") or "").strip()


_WEB_BROWSER_UA_RE = re.compile(r"Mozilla/", re.IGNORECASE)


def _is_unpaged_web_track_search(request: Request) -> bool:
    """识别「官方网页版单曲搜索且未显式分页」的请求（issue #139）。

    官方网页（1.1.19 实测 bundle）单曲搜索只发一次 GET /search/track?q=…，
    不带 page/size，也不会请求第二页；这类请求的返回窗口改由
    FNMUSIC_WEB_SEARCH_RESULT_LIMIT 控制。识别结论只用于响应窗口选择，
    不作为鉴权或安全边界：
      - 排除原生 App（Dart/Flutter UA）与任何显式 page/size 参数；
      - 首选 Fetch Metadata（浏览器 fetch 必带 Sec-Fetch-*，非浏览器客户端不带）；
      - 无 Fetch Metadata 时要求浏览器 UA 且 Referer 指向官方 /music 页面，
        反代丢头或证据不足一律走原有默认，不猜测。
    """
    path = request.url.path
    if path != "/music/api/v1/search/track" and not path.startswith("/music/api/v1/search/track/"):
        return False
    if request.method.upper() not in ("GET", "HEAD"):
        return False
    if "page" in request.query_params or "size" in request.query_params:
        return False
    ua = (request.headers.get("user-agent") or "").strip()
    ua_lower = ua.lower()
    if "dart" in ua_lower or "flutter" in ua_lower:
        return False
    if request.headers.get("sec-fetch-dest") or request.headers.get("sec-fetch-mode"):
        return True
    if not _WEB_BROWSER_UA_RE.search(ua):
        return False
    referer = request.headers.get("referer") or ""
    referer_path = urlsplit(referer).path if referer else ""
    return referer_path.startswith("/music")


def _cap_official_search_echo(upstream_json: dict, size: int) -> None:
    """把官方回声列表截到窗口内（网页无参单曲被新关键词取代时仍受上限约束）。"""
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        return
    lst = data.get("list")
    if isinstance(lst, list) and len(lst) > size:
        lst[:] = lst[:size]


def online_guid_from_item(item: dict) -> str:
    raw_id = str(item.get("id") or "")
    src = str(item.get("source") or "")
    if raw_id.startswith("online:"):
        return raw_id
    if ":" in raw_id:
        return f"online:{raw_id}"
    return f"online:{src}:{raw_id}"


def song_id_from_online_guid(guid: str) -> str:
    if guid.startswith("online:"):
        return guid[len("online:") :]
    return guid


def is_online_guid(guid: str) -> bool:
    return bool(guid) and guid.startswith("online:")


def source_from_online_guid(guid: str) -> str:
    parts = (guid or "").split(":")
    return parts[1] if len(parts) >= 3 else ""


# 搜索结果在线条目的来源标记（仅显示，不入库不影响业务逻辑）：
# 网易盒子→[music box]，musicdl→[dl]，洛雪→逐曲 [脚本名-平台]（如 [墨澜-kg]）；
# 多源同时激活且平台无法唯一归属某脚本时脚本名退 "lx"；平台未知回退备注名/[lx]
_SOURCE_TAG_NETEASE = "[music box] "
_SOURCE_TAG_MUSICDL = "[dl] "
_SOURCE_TAG_LX_FALLBACK = "[lx] "
# issue #57：无 VIP 权益账号的网易 VIP 曲目展示标记（点播只有试听，给用户预期）。
# 独立于来源标记：所有出口的 VO 都可携带；入库/收藏命名前经 strip_source_tag 剥离。
_SOURCE_TAG_VIP = "[VIP] "

# lx 搜索固定走平台官方接口（lxserver 内置 musicSdk），自定义源脚本仅参与播放链接解析，
# 故逐曲归属 = 平台（item["lx_source"] / id "lx:<平台>:"）+ 脚本名（该平台唯一归属的
# 激活脚本，按 lxmusic /api/v1/source 的 sources[].platforms 声明判定；多个脚本声明
# 同一平台时无法归属，脚本名落 "lx"）。
_LX_PLATFORMS = ("kw", "kg", "tx", "wy", "mg")


def lx_platform_from_item(item: dict | None) -> str:
    """lx 条目的平台码（kw/kg/tx/wy/mg）；非 lx 条目或平台未知返回空。

    优先取 item["lx_source"]（lxmusic 搜索逐曲携带），回退解析 id/guid 第 3 段。"""
    if not isinstance(item, dict):
        return ""
    platform = str(item.get("lx_source") or "").strip().lower()
    if platform in _LX_PLATFORMS:
        return platform
    raw_id = str(item.get("id") or "")
    if raw_id.startswith("online:"):
        raw_id = raw_id[len("online:"):]
    parts = raw_id.split(":")
    if len(parts) >= 2 and parts[0] == "lx":
        platform = parts[1].strip().lower()
        if platform in _LX_PLATFORMS:
            return platform
    return ""


# 平台→激活脚本名 映射缓存：lx 搜索时异步刷新（TTL 内复用），同步标记路径只读；
# 不在搜索缓存条目上固化标签，以便后续响应使用最新映射。
_LX_SCRIPT_MAP_CACHE: dict = {"ts": -1.0, "by_platform": {}}
_LX_SCRIPT_MAP_TTL = 60.0
_LX_SCRIPT_MAP_STALE_S = 300.0
_LX_SCRIPT_MAP_TASK: asyncio.Task | None = None
_LX_DISPLAY_TAGS: dict[str, None] = {}


def _lx_source_entries() -> list[dict]:
    try:
        entries = json.loads(CONF.get("lx_source_list") or "[]")
    except (TypeError, ValueError):
        return []
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _lx_source_remark() -> str:
    """当前洛雪源在 LX_SOURCE_LIST 里的备注名；未匹配或未备注返回空。

    仅单激活源可归属（多源/无备注返回空），作为脚本名与平台未知条目的回退标记。"""
    entries = _lx_source_entries()
    active = [e for e in entries if e.get("active")]
    if active:
        return str(active[0].get("name") or "").strip() if len(active) == 1 else ""
    url = str(CONF.get("lx_source_url") or "").strip()
    if not url:
        return ""
    for entry in entries:
        if str(entry.get("url") or "").strip() == url:
            return str(entry.get("name") or "").strip()
    return ""


async def refresh_lx_script_map(client: httpx.AsyncClient) -> dict[str, str]:
    """构建 平台→激活脚本名 映射并刷新缓存；返回该映射（TTL 内直接复用缓存）。

    归属规则：仅 1 个激活脚本 → 全平台归属它；多脚本时仅"该平台的声明脚本唯一"
    才归属（A 声明 kg、B 声明 wy → kg→A、wy→B；A/B 都声明 kg → kg 不归属）。
    描述接口不可用（lxmusic 未启用/超时）时回退 LX_SOURCE_LIST 单激活备注。"""
    if _LX_SCRIPT_MAP_CACHE["ts"] >= 0 and time.monotonic() - _LX_SCRIPT_MAP_CACHE["ts"] < _LX_SCRIPT_MAP_TTL:
        return dict(_LX_SCRIPT_MAP_CACHE["by_platform"])
    by_platform: dict[str, str] = {}
    sources: "list[dict] | None" = None
    try:
        r = await client.get("/api/v1/source?read_only=true", timeout=5.0)
        if r.status_code == 200:
            data = r.json()
            raw = data.get("data") if isinstance(data, dict) else None
            raw = raw.get("sources") if isinstance(raw, dict) else None
            if isinstance(raw, list):
                sources = [s for s in raw if isinstance(s, dict)]
    except Exception:
        sources = None
    if sources is None:
        remark = _lx_source_remark()
        if remark:
            by_platform = dict.fromkeys(_LX_PLATFORMS, remark)
    else:
        # 脚本名优先用管理台备注名（按 URL 对齐），无匹配再用脚本自带名
        remarks_by_url = {
            str(e.get("url") or "").strip(): str(e.get("name") or "").strip()
            for e in _lx_source_entries()
        }
        scripts: list[tuple[str, set[str]]] = []
        for s in sources:
            name = remarks_by_url.get(str(s.get("url") or "").strip()) or str(s.get("name") or "").strip()
            raw_platforms = s.get("platforms")
            platforms = {
                p for p in raw_platforms if isinstance(p, str) and p in _LX_PLATFORMS
            } if isinstance(raw_platforms, list) else set()
            # 未声明/畸形平台按全平台处理；无名脚本也计入归属，不能让另一源冒领。
            scripts.append((name, platforms or set(_LX_PLATFORMS)))
        if len(scripts) == 1 and scripts[0][0]:
            by_platform = dict.fromkeys(_LX_PLATFORMS, scripts[0][0])
        else:
            for p in _LX_PLATFORMS:
                owners = [n for n, ps in scripts if p in ps]
                if len(owners) == 1 and owners[0]:
                    by_platform[p] = owners[0]
    _LX_SCRIPT_MAP_CACHE["ts"] = time.monotonic()
    _LX_SCRIPT_MAP_CACHE["by_platform"] = by_platform
    return by_platform


def _schedule_lx_script_map_refresh(client: httpx.AsyncClient) -> None:
    global _LX_SCRIPT_MAP_TASK
    if _LX_SCRIPT_MAP_CACHE["ts"] >= 0 and time.monotonic() - _LX_SCRIPT_MAP_CACHE["ts"] < _LX_SCRIPT_MAP_TTL:
        return
    loop = asyncio.get_running_loop()
    if (_LX_SCRIPT_MAP_TASK is not None and not _LX_SCRIPT_MAP_TASK.done()
            and _LX_SCRIPT_MAP_TASK.get_loop() is loop):
        return
    _LX_SCRIPT_MAP_TASK = loop.create_task(refresh_lx_script_map(client))
    _LX_SCRIPT_MAP_TASK.add_done_callback(_finish_lx_script_map_refresh)


def _finish_lx_script_map_refresh(task: asyncio.Task) -> None:
    """回收 single-flight 引用并取出异常，后台标签刷新失败不影响搜索。"""
    global _LX_SCRIPT_MAP_TASK
    if _LX_SCRIPT_MAP_TASK is task:
        _LX_SCRIPT_MAP_TASK = None
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            logger.debug("lx script map refresh failed: %s", type(exc).__name__)


def _lx_script_for_platform(platform: str) -> str:
    """同步侧解析脚本名：条目未注记 lx_script 时用映射缓存（容忍过期）→ 单激活备注。"""
    if time.monotonic() - _LX_SCRIPT_MAP_CACHE["ts"] <= _LX_SCRIPT_MAP_STALE_S:
        name = _LX_SCRIPT_MAP_CACHE["by_platform"].get(platform)
        if name:
            return name
    return _lx_source_remark()


def source_display_prefix(src: str, item: dict | None = None) -> str:
    """在线条目来源标记前缀：netease→[music box]，lx→逐曲 [脚本名-平台]
    （如 [墨澜-kg]；脚本无法归属落 lx，平台未知回退备注名或 [lx]），其余→[dl]。"""
    s = str(src or "").strip()
    if s == "netease":
        return _SOURCE_TAG_NETEASE
    if s == "lx":
        platform = lx_platform_from_item(item)
        if platform:
            script = ""
            if isinstance(item, dict):
                script = str(item.get("lx_script") or "").strip()
            script = script or _lx_script_for_platform(platform)
            return f"[{script or 'lx'}-{platform}] "
        remark = _lx_source_remark()
        return f"[{remark}] " if remark else _SOURCE_TAG_LX_FALLBACK
    if s:
        return _SOURCE_TAG_MUSICDL
    return ""


def strip_source_tag(title: str) -> str:
    """剥离来源/VIP 标记前缀。仅精确匹配已知标记（含 [脚本名-平台] 全部变体与
    列表里全部洛雪备注名），不用泛化正则，避免误伤本身以方括号开头的歌名。

    有界循环剥离（最多 3 层）：[VIP] 与来源标记可叠加（如 "[music box] [VIP] x"），
    业务命名前必须剥净。"""
    t = str(title or "")
    candidates = [_SOURCE_TAG_NETEASE, _SOURCE_TAG_MUSICDL, _SOURCE_TAG_LX_FALLBACK,
                  _SOURCE_TAG_VIP, *_LX_DISPLAY_TAGS]
    script_parts = {"lx", *_LX_SCRIPT_MAP_CACHE["by_platform"].values()}
    for entry in _lx_source_entries():
        name = str(entry.get("name") or "").strip()
        if name:
            candidates.append(f"[{name}] ")
            script_parts.add(name)
    for name in script_parts:
        candidates.extend(f"[{name}-{p}] " for p in _LX_PLATFORMS)
    # 优先匹配最长标记，避免前缀部分命中短备注名
    candidates.sort(key=len, reverse=True)
    for _ in range(3):
        stripped = t
        for tag in candidates:
            if t.startswith(tag):
                stripped = t[len(tag):]
                break
        if stripped == t:
            break
        t = stripped
    return t


def _track_artist_list(item: dict, guid: str, src: str, artist: str, album: str) -> list[dict]:
    """构造曲目 artists[]：有原生歌手 ID 时登记可反解身份，单曲入口按需 pending。"""
    platform = str(item.get("lx_source") or lx_platform_from_item(item) or "").strip().lower()
    raw_artists = item.get("artists") if isinstance(item.get("artists"), list) else []
    out: list[dict] = []
    for raw in raw_artists:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        native_id = str(raw.get("id") or "").strip()
        if native_id not in ("", "0", "None") and (src == "netease" or (src == "lx" and platform in ("tx", "wy"))):
            real = artist_real_guid(src, platform, native_id)
            fake = register_fake_artist(
                real, source=src, platform=platform, artist_id=native_id, name=name,
            )
        else:
            fake = fake_official_guid(f"{guid}:artist:{len(out)}")
        out.append({"guid": fake, "name": name, "coverId": None})
    if out:
        return out
    if not artist:
        return []
    native_id = str(item.get("artist_id") or "").strip()
    if native_id not in ("", "0", "None") and (src == "netease" or (src == "lx" and platform in ("tx", "wy"))):
        real = artist_real_guid(src, platform, native_id)
        fake = register_fake_artist(
            real, source=src, platform=platform, artist_id=native_id, name=artist,
        )
        return [{"guid": fake, "name": artist, "coverId": None}]
    track_native_id = str(item.get("songmid") or "").strip()
    album_id = str(item.get("album_id") or "").strip()
    if (src == "lx" and platform in ("tx", "wy") and album_id and track_native_id
            and len(localmatch.split_artist_set(artist)) == 1):
        real = f"online:lx:{platform}:artist:track:{track_native_id}"
        fake = register_fake_artist(
            real, source=src, platform=platform, name=artist,
            cover_url=str(item.get("cover_url") or ""), track_guid=guid,
            album_id=album_id, album_name=album, pending=True,
        )
        return [{"guid": fake, "name": artist, "coverId": None}]
    # 无可靠身份：保留原有可点击壳，详情不可证明时由详情端点明确拒绝。
    return [{"guid": fake_official_guid(f"{guid}:artist"), "name": artist, "coverId": None}]


def build_online_track(item: dict, mark_source: bool = False) -> dict:
    """对齐飞牛前端 ZQ 解构 / _h() 期望：artists、album 对象、genres 数组、audioSpec、duration 毫秒。

    mark_source=True 时在 title/name 前加来源标记（仅搜索结果列表用）；
    收藏/历史/元数据等其余出口保持干净标题，业务逻辑一律不受标记影响。
    """
    guid = online_guid_from_item(item)
    src = str(item.get("source") or source_from_online_guid(guid) or "")
    title = str(item.get("title") or item.get("name") or "")
    if item.get("needs_vip") is True and title and not title.startswith(_SOURCE_TAG_VIP):
        # issue #57：无 VIP 权益账号的 VIP 曲目展示标记（与来源标记独立，所有出口
        # 可见；曲库命名/客户端上报归一前由 strip_source_tag 剥离，业务不受影响）
        title = _SOURCE_TAG_VIP + title
    if mark_source and title:
        prefix = source_display_prefix(src, item)
        if prefix:
            if src == "lx":
                _LX_DISPLAY_TAGS[prefix] = None
                if len(_LX_DISPLAY_TAGS) > 4096:
                    _LX_DISPLAY_TAGS.pop(next(iter(_LX_DISPLAY_TAGS)))
            title = prefix + title
    artist = str(item.get("artist") or "")
    album = str(item.get("album") or "")
    duration_s = item.get("duration_s") or 0
    try:
        duration_s = float(duration_s)
    except (TypeError, ValueError):
        duration_s = 0
    duration_ms = int(duration_s * 1000)
    ext = str(item.get("ext") or "mp3") or "mp3"
    play_format = play_format_from_ext(ext)
    file_size = item.get("file_size") or 0
    try:
        file_size = int(file_size or 0)
    except (TypeError, ValueError):
        file_size = 0
    cover = str(item.get("cover_url") or "")
    # 虚拟文件不是曲库目录：保留格式后缀，但不暴露斜杠，避免 1.1.19
    # 将其父路径误认为可在文件夹视图中定位的真实目录。
    spec_path = f"{hashlib.sha256(guid.encode('utf-8')).hexdigest()}.{play_format}"

    artists_list = _track_artist_list(item, guid, src, artist, album)
    album_obj = {
        "name": album,
        "guid": f"{guid}:album",
        "artists": artists_list,
        "coverId": guid,
    }
    # 专辑伪装 guid 同步登记（issue #22）：客户端点击专辑时按 fake 反解分源适配详情
    register_fake_album(guid, album, item)
    audio_spec = {
        "path": spec_path,
        "format": play_format,
        "codec": play_format,
        "container": play_format,
        "duration": duration_ms,
        "size": file_size,
    }
    audio_spec.update(item.get("audio_spec") or {})
    # A catalog audioSpec may describe another representation. Its path and
    # container must always agree with this response's selected format.
    audio_spec.update(path=spec_path, format=play_format, codec=play_format, container=play_format)
    audio_spec = {k: v for k, v in audio_spec.items() if v is not None}

    return {
        "guid": guid,
        "id": guid,
        "title": title,
        "name": title,
        "artist": artist,
        "artists": artists_list,
        "album": album_obj,
        "albumName": album,
        "audioSpec": audio_spec,
        "duration": duration_ms,
        "duration_ms": duration_ms,
        "durationMs": duration_ms,
        "duration_s": duration_s,
        "codec": play_format,
        "codecName": play_format,
        "format": play_format,
        "ext": ext,
        "size": file_size,
        "file_size": file_size,
        "coverId": guid,
        "cover_url": cover,
        "coverUrl": cover,
        "coverURL": cover,
        "source": src,
        "is_online": True,
        "isFavorite": False,
        "isCue": False,
        # issue #57：在线曲目歌词按需可拉（resolve_online_lyric 会兜底请求源站并
        # 落盘缓存），快照/推荐行没有 lyric 字段也默认展示歌词入口——否则推荐、
        # 收藏、最近播放里的在线新歌一律显示"无歌词"。真无词时端点返回空串。
        "hasLyric": True,
        "genres": [],
        "accessStatus": 0,
    }


def artist_from_track(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    a = item.get("artist") or item.get("singer") or item.get("singers") or ""
    if isinstance(a, list):
        names = []
        for x in a:
            if isinstance(x, dict):
                names.append(str(x.get("name") or ""))
            else:
                names.append(str(x))
        return " ".join(n for n in names if n).strip().lower()
    if isinstance(a, dict):
        return str(a.get("name") or "").strip().lower()
    return str(a).strip().lower()


def title_from_track(item: dict) -> str:
    if not isinstance(item, dict):
        return ""
    return str(item.get("title") or item.get("name") or "").strip().lower()


# issue #75：在线曲目首播总预算。lxmusic 端点总预算（LX_URL_TIMEOUT）默认 15s，
# 网易/洛雪之外的音源维持原有 12s。单次尝试不再另设 6s 上限，冷播放等待解析结果
# 而不提前放弃——App 首播失败的核心成因即"音源还在解析，代理已经超时放弃"。
_LX_STREAM_STARTUP_SLACK_S = 5.0
_LX_URL_REQUEST_SLACK_S = 1.0
_STREAM_STARTUP_S = 12.0
# 单次取链尝试上限：留出换源重试的时间窗，又不能吃满整个首播预算。
_STREAM_ATTEMPT_S = 6.0


def _lx_url_request_timeout_s() -> float:
    return max(1.0, float(CONF.get("lx_url_timeout") or 15.0)) + _LX_URL_REQUEST_SLACK_S


def _lx_stream_startup_timeout_s() -> float:
    return max(1.0, float(CONF.get("lx_url_timeout") or 15.0)) + _LX_STREAM_STARTUP_SLACK_S


def should_cache(range_header: str | None) -> bool:
    """完整拉取才落盘：无 Range，或 bytes=0-（开区间）。Safari bytes=0-1 探测不落盘。"""
    if not range_header:
        return True
    r = range_header.strip().lower()
    return bool(re.match(r"^bytes=0-$", r))


def is_range_from_zero_or_none(range_header: str | None) -> bool:
    return should_cache(range_header)


def log_stream_probe(method: str, guid: str, range_header: str | None, cached: bool) -> None:
    """在线取流探针：一行记录 Range 形态与落盘资格，供真机确认播放器取流行为。"""
    if CONF.get("stream_probe"):
        logger.info(
            "stream probe: %s %s range=%r cached=%s tee_eligible=%s",
            method, guid, range_header, cached, should_cache(range_header),
        )


def _media_stream_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Headers shared by proxy-generated streaming media responses."""
    base = {"Accept-Ranges": "bytes", "X-Accel-Buffering": "no"}
    base.update(headers or {})
    return base


def _range_kind(range_header: str | None) -> str:
    if not range_header:
        return "none"
    value = range_header.strip().lower()
    if value == "bytes=0-":
        return "open"
    if value.startswith("bytes=-"):
        return "suffix"
    if re.fullmatch(r"bytes=\d+-\d*", value):
        return "partial"
    return "invalid"


def _log_stream_delivery(kind: str, guid: str, range_header: str | None, outcome: str,
                         sent: int, expected: int | None, first_ms: int | None,
                         total_ms: int) -> None:
    fn_diag(
        logger,
        "stream_delivery",
        kind=kind,
        guid=guid[:80],
        range=_range_kind(range_header),
        outcome=outcome,
        bytes=sent,
        expected=expected if expected is not None else -1,
        first_ms=first_ms if first_ms is not None else -1,
        total_ms=total_ms,
    )


def cache_safe_guid(guid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", guid)


def online_file_id(guid: str) -> str:
    """online:migu:600929… → 600929…，仅用于查找旧文件，不再写进文件名。"""
    return song_id_from_online_guid(guid).rsplit(":", 1)[-1]


def safe_basename_title(title: str) -> str:
    t = re.sub(r'[/\\:\0]', "_", (title or "").strip()) or "unknown"
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t[:120]


def library_basename(title: str, artist: str = "", source: str = "") -> str:
    """曲库文件名：默认"歌手 - 歌名"（无源站 id）。飞牛无标签时会用文件名当标题。

    issue #47：命名规则可经 FNMUSIC_LIBRARY_NAME_PATTERN 自定义，占位符
    {artist}/{title}/{source}；无可用歌手（缺失/unknown/与歌名相同）时占位符
    与相邻分隔符一并去除，退化为仅歌名——与默认行为一致，不出悬空" - 歌名"。"""
    title_s = safe_basename_title(title)
    artist_s = safe_basename_title(artist) if (artist or "").strip() else ""
    usable_artist = bool(artist_s and artist_s.lower() != title_s.lower() and artist_s != "unknown")
    pattern = str(CONF.get("library_name_pattern") or "").strip() or "{artist} - {title}"
    if "{artist}" in pattern and not usable_artist:
        pattern = pattern.replace("{artist}", "")
        pattern = re.sub(r"^[\s\-—|,.·]+", "", pattern)
        pattern = re.sub(r"[\s\-—|,.·]+$", "", pattern)
    name = (pattern
            .replace("{artist}", artist_s if usable_artist else "")
            .replace("{title}", title_s)
            .replace("{source}", safe_basename_title(source) if (source or "").strip() else "online"))
    # 模板字面量里的路径分隔符/控制字符统一清洗，绝不产生子目录或异常文件名
    name = re.sub(r"[/\\:\0]", "_", name)
    name = re.sub(r"\s+", " ", name).strip().strip(" .")
    return name[:200] or title_s or "unknown"


def media_ref_path(guid: str, *, user_guid: str = "") -> str:
    name = (user_ref_name(user_guid, cache_safe_guid(guid))
            if user_guid and user_guid != "shared" else f"{cache_safe_guid(guid)}.ref")
    return os.path.join(CONF["cache_dir"], name)


def _path_stem(path: str) -> str:
    root, ext = os.path.splitext(path)
    known = set(CACHE_EXTS) | {"lrc", "part"}
    if ext.lstrip(".").lower() in known:
        return root
    return path


def remember_media_path(guid: str, media_path: str, *, user_guid: str = "") -> None:
    """记住曲库里的文件词干（不含扩展名），音频和 .lrc 共用。"""
    with _LIBRARY_FILE_LOCK:
        _remember_media_path_locked(guid, media_path, user_guid=user_guid)


def _remember_media_path_locked(guid: str, media_path: str, *, user_guid: str = "") -> None:
    stem = _path_stem(media_path)
    try:
        os.makedirs(CONF["cache_dir"], exist_ok=True)
        with open(media_ref_path(guid, user_guid=user_guid), "w", encoding="utf-8") as f:
            f.write(stem)
        # .ref 静默写丢会让已落库的歌重新出网、曲库出现重复文件，写后读回校验
        with open(media_ref_path(guid, user_guid=user_guid), encoding="utf-8") as f:
            if f.read().strip() != stem:
                raise OSError("read-back mismatch")
    except Exception as e:
        logger.warning("Failed to remember media path for %s: %s", guid, e)


def recalled_media_stem(guid: str, *, user_guid: str = "") -> str | None:
    ref = media_ref_path(guid, user_guid=user_guid)
    if not os.path.exists(ref):
        return None
    try:
        with open(ref, encoding="utf-8") as f:
            stem = _path_stem(f.read().strip())
        if stem:
            return stem
    except Exception:
        return None
    return None


def recalled_media_path(guid: str, *, user_guid: str = "") -> str | None:
    stem = recalled_media_stem(guid, user_guid=user_guid)
    if not stem:
        return None
    for ext in CACHE_EXTS:
        path = f"{stem}.{ext}"
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
    return None


def find_saved_user_file(guid: str, user_guid: str) -> str | None:
    if not CONF.get("tee_save_by_user") or not user_guid or user_guid == "shared":
        return None
    try:
        path = recalled_media_path(guid, user_guid=user_guid)
        root = tee_save_dir(user_guid=user_guid)
    except (OSError, UserStorageError, ValueError):
        return None
    if not path or os.path.getsize(path) <= 0:
        return None
    return path if _within_dir(path, root) else None


def unique_library_path(directory: str, basename: str, ext: str) -> str:
    dest = os.path.join(directory, f"{basename}.{ext}")
    if not os.path.exists(dest):
        return dest
    n = 2
    while os.path.exists(os.path.join(directory, f"{basename} ({n}).{ext}")):
        n += 1
    return os.path.join(directory, f"{basename} ({n}).{ext}")


def write_audio_tags(path: str, title: str, artist: str = "", album: Any = "") -> None:
    """写入 title/artist/album，飞牛扫描后用标签而不是文件名显示。

    album 可能是前端曲目对象 {name, guid, ...}；先归一成纯字符串再写入，
    避免把整个对象的文本写进专辑标签。
    """
    title, artist, album = _tag_fields({"title": title, "artist": artist, "album": album})
    if not title and not artist:
        return
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(path, easy=True)
        if audio is None:
            return
        if getattr(audio, "tags", None) is None:
            try:
                audio.add_tags()
            except Exception:
                pass
        if title:
            audio["title"] = title
        if artist:
            audio["artist"] = artist
        if album:
            audio["album"] = album
        audio.save()
    except Exception as e:
        logger.warning("Failed to write audio tags for %s: %s", path, e)


_COVER_FETCH_TRANSPORT: "httpx.SyncBaseTransport | None" = None
_COVER_FETCH_MAX_BYTES = 10 * 1024 * 1024


def _sniff_image_mime(data: bytes) -> str:
    """魔数嗅探图片类型；非图片返回空串（Content-Type 会说谎，字节不会）。"""
    if data.startswith(b"\xFF\xD8\xFF"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def download_cover_bytes(url: str) -> "tuple[bytes, str] | None":
    """下载封面图字节（内嵌用）。非图片/超限/酷我文本假图/网络失败一律返回 None。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    if _KW_TEXT_COVER_HOST in url:
        return None
    try:
        kwargs: dict = {"timeout": 8.0, "follow_redirects": True}
        if _COVER_FETCH_TRANSPORT is not None:
            kwargs["transport"] = _COVER_FETCH_TRANSPORT
        with httpx.Client(**kwargs) as client:
            r = client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        data = r.content or b""
        if not data or len(data) > _COVER_FETCH_MAX_BYTES:
            return None
        mime = _sniff_image_mime(data)
        if not mime:
            return None
        return data, mime
    except Exception as e:
        logger.debug("cover fetch failed for %s: %s", url, type(e).__name__)
        return None


# 取图诊断限频：同一个“桶”在间隔内只写一条 [diag] 日志，默认 10 分钟；取图失败按
# 图片主机 60 秒一条。日志只记主机名、原因、耗时与状态码，不记完整封面地址
# （封面地址常带签名参数）。
_DIAG_RATE: dict[str, float] = {}
_DIAG_RATE_S = 600.0
_DIAG_RATE_MAX = 4096
_COVER_FETCH_DIAG_INTERVAL_S = 60.0
# 单张封面直出耗时达到这个毫秒数就记一条“取图慢”诊断。
_COVER_FETCH_SLOW_MS = 1500


def _diag_due(bucket: str, interval_s: float | None = None) -> bool:
    """限频判断：同一桶距上次记录不足 interval_s 秒返回 False，否则记下时间并返回 True。"""
    now = time.monotonic()
    last = _DIAG_RATE.get(bucket)
    if last is not None and now - last < (_DIAG_RATE_S if interval_s is None else interval_s):
        return False
    if len(_DIAG_RATE) >= _DIAG_RATE_MAX:
        _DIAG_RATE.clear()
    _DIAG_RATE[bucket] = now
    return True


def _cover_host(url: str) -> str:
    """封面地址里的主机名（不含路径与查询串），供诊断日志使用。"""
    try:
        return (urlsplit(str(url or "")).hostname or "")[:80]
    except ValueError:
        return ""


def _exc_chain(exc: BaseException) -> str:
    """异常链上的类型名（外层>内层，最多 4 个），不输出异常文本。"""
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(names) < 4:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    return ">".join(names)


class _CoverTrace:
    """记录一次取图各阶段的耗时（httpx 官方 trace 扩展，不修改任何库代码）。

    关注三个阶段的完整事件名：connection.connect_tcp.started 是建连，
    connection.start_tls.started 是 TLS 握手，http11.receive_response_headers.started
    是等待源站首字节。另外记下实际连到的地址族（ipv4/ipv6/代理），用来判断是否
    走了 IPv6 或系统代理。"""

    # 事件名 → 诊断里用的短名
    STAGES = {
        "connection.connect_tcp.started": "tcp",
        "connection.start_tls.started": "tls",
        "http11.receive_response_headers.started": "ttfb",
    }

    def __init__(self):
        self.started = time.monotonic()
        self.marks: list[tuple[str, float]] = []
        self.addr = ""
        self._pending_addr = ""

    async def __call__(self, name: str, info: dict) -> None:
        # 建连完成才认定地址族：没连上（DNS 失败、建连超时）时地址不可信。
        if name == "connection.connect_tcp.complete":
            self.addr = self._pending_addr
            return
        stage = self.STAGES.get(name)
        if stage is None:
            return
        if stage == "tcp":
            # 走系统代理时这里连的是代理地址（通常是本机回环地址），据此标记走了代理。
            host = str((info or {}).get("host") or "")
            port = (info or {}).get("port")
            if host in ("127.0.0.1", "localhost", "::1") and port:
                self._pending_addr = "proxy"
            elif ":" in host:
                self._pending_addr = "ipv6"
            else:
                self._pending_addr = "ipv4"
        self.marks.append((stage, time.monotonic()))

    def summary(self) -> str:
        """各阶段耗时及地址族，例如 ipv4 tcp=1200 ttfb=2000。

        地址族为空表示没有建立连接（DNS 失败或建连超时），记为 unreached。"""
        spent: list[str] = []
        last = self.started
        for stage, at in self.marks:
            spent.append(f"{stage}={round((at - last) * 1000)}")
            last = at
        return " ".join([self.addr or "unreached", *spent])


def _diag_cover_fetch_failure(url: str, reason: str, ms: int, status: int = 0,
                              exc: BaseException | None = None, trace: str = "") -> None:
    """记录一次取图失败：主机、原因、耗时与状态码；同一图片主机 60 秒内只记一条。"""
    host = _cover_host(url)
    if not _diag_due(f"cover_fetch:{host}", _COVER_FETCH_DIAG_INTERVAL_S):
        return
    fields: dict = {"host": host or "-", "reason": reason, "ms": ms}
    if status:
        fields["status"] = status
    if exc is not None:
        fields["exc"] = _exc_chain(exc)
    if trace:
        fields["net"] = trace
    fn_diag(logger, "cover_fetch_fail", **fields)


_COVER_FETCH_ASYNC_TRANSPORT: "httpx.AsyncBaseTransport | None" = None


async def _fetch_cover_bytes_async(url: str) -> "tuple[bytes, str] | None":
    """异步下载封面图字节（代理直出用，issue #48）。失败/非图片一律 None。

    每个失败出口都写 cover_fetch_fail 诊断（主机名 + 原因 + 耗时 + 网络阶段），
    用来区分 DNS 或建连失败、TLS 握手失败、等待源站首字节超时、源站拒绝
    （403 等）、空响应与拿到非图片内容。"""
    started = time.monotonic()
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        _diag_cover_fetch_failure(url, "non_http_url", 0)
        return None
    if _KW_TEXT_COVER_HOST in url:
        return None
    trace = _CoverTrace()
    try:
        kwargs: dict = {"timeout": 8.0, "follow_redirects": True}
        if _COVER_FETCH_ASYNC_TRANSPORT is not None:
            kwargs["transport"] = _COVER_FETCH_ASYNC_TRANSPORT
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"},
                                 extensions={"trace": trace})
        ms = int((time.monotonic() - started) * 1000)
        if r.status_code != 200:
            _diag_cover_fetch_failure(url, "http_status", ms, status=r.status_code, trace=trace.summary())
            return None
        data = r.content or b""
        if not data:
            _diag_cover_fetch_failure(url, "empty_body", ms, trace=trace.summary())
            return None
        if len(data) > _COVER_FETCH_MAX_BYTES:
            _diag_cover_fetch_failure(url, "oversize", ms)
            return None
        mime = _sniff_image_mime(data)
        if not mime:
            _diag_cover_fetch_failure(url, "non_image", ms, trace=trace.summary())
            return None
        return data, mime
    except Exception as e:
        # 诊断：只记异常类型链（如 ReadTimeout>ReadError），不记可能带签名参数的地址。
        logger.debug("cover proxy fetch failed for %s: %s", url, type(e).__name__)
        _diag_cover_fetch_failure(url, "exception", int((time.monotonic() - started) * 1000),
                                  exc=e, trace=trace.summary())
        return None


_COVER_DISK_DIR = "covers"
_COVER_DISK_TTL_S = 7 * 86400
_COVER_DISK_MAX_FILES = 2000
_COVER_DISK_MAX_BYTES = 256 * 1024 * 1024
_COVER_DISK_CLEAN_MIN_INTERVAL_S = 300.0
_cover_disk_last_clean = 0.0
_COVER_DISK_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _cover_disk_path(url: str, mime: str = "") -> str:
    digest = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()
    ext = _COVER_DISK_EXT_BY_MIME.get(mime, ".jpg")
    return os.path.join(CONF["cache_dir"], _COVER_DISK_DIR, f"{digest}{ext}")


def _cover_disk_gc() -> None:
    """封面磁盘缓存惰性清理：TTL 过期剔除；总量超限按最旧删除（进程级节流）。"""
    global _cover_disk_last_clean
    now = time.time()
    if now - _cover_disk_last_clean < _COVER_DISK_CLEAN_MIN_INTERVAL_S:
        return
    _cover_disk_last_clean = now
    d = os.path.join(CONF["cache_dir"], _COVER_DISK_DIR)
    try:
        entries: list[tuple[float, float, str]] = []
        total = 0
        for fname in os.listdir(d):
            fpath = os.path.join(d, fname)
            is_url = re.fullmatch(r"g_[0-9a-f]{40}\.url", fname) is not None
            if not is_url and not re.fullmatch(r"[0-9a-f]{40}\.(jpg|png|webp|gif)", fname):
                continue
            if os.path.islink(fpath):
                continue
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            if not os.path.isfile(fpath):
                continue
            if is_url:
                if now - st.st_mtime > _COVER_GUID_URL_TTL_S:
                    with contextlib.suppress(OSError):
                        os.unlink(fpath)
                continue
            total += st.st_size
            if now - st.st_mtime > _COVER_DISK_TTL_S:
                with contextlib.suppress(OSError):
                    os.unlink(fpath)
                total -= st.st_size
                continue
            entries.append((st.st_mtime, st.st_size, fpath))
        if total <= _COVER_DISK_MAX_BYTES and len(entries) <= _COVER_DISK_MAX_FILES:
            return
        entries.sort()
        removed_bytes = 0
        target = max(total - _COVER_DISK_MAX_BYTES, 0)
        removed = 0
        for mtime, size, fpath in entries:
            if removed_bytes >= target and len(entries) - removed <= _COVER_DISK_MAX_FILES:
                break
            with contextlib.suppress(OSError):
                os.unlink(fpath)
            removed_bytes += size
            removed += 1
    except OSError as e:
        logger.debug("cover disk gc failed: %s", type(e).__name__)


def _cover_disk_read(url: str) -> "tuple[bytes, str] | None":
    fpath = ""
    for mime, ext in _COVER_DISK_EXT_BY_MIME.items():
        cand = os.path.join(CONF["cache_dir"], _COVER_DISK_DIR, f"{hashlib.sha1(url.encode('utf-8', 'replace')).hexdigest()}{ext}")
        try:
            if os.path.isfile(cand) and time.time() - os.stat(cand).st_mtime <= _COVER_DISK_TTL_S:
                fpath = cand
                break
        except OSError:
            continue
    if not fpath:
        return None
    try:
        with open(fpath, "rb") as f:
            data = f.read()
    except OSError:
        return None
    mime = _sniff_image_mime(data[:16])
    return (data, mime or "image/jpeg")


def _cover_disk_write(url: str, data: bytes, mime: str) -> None:
    d = os.path.join(CONF["cache_dir"], _COVER_DISK_DIR)
    fpath = _cover_disk_path(url, mime)
    tmp = ""
    try:
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, fpath)
    except OSError as e:
        logger.debug("cover disk write failed: %s", type(e).__name__)
        with contextlib.suppress(OSError):
            if tmp:
                os.unlink(tmp)
        return
    _cover_disk_gc()


async def _proxied_cover_response(url: str) -> Response | None:
    """封面同源直出（issue #48）：官方手机 App 不跟随跨域 302，直接返回图片字节。

    磁盘缓存命中优先，未命中代拉源站 CDN 后落盘；失败返回 None 由调用方走
    既有回退链（网易补全/内嵌图/占位图），行为不劣于原 302 外链。
    """
    url = str(url or "").strip()
    if not url or _KW_TEXT_COVER_HOST in url:
        return None
    cached = await asyncio.to_thread(_cover_disk_read, url)
    if cached:
        data, mime = cached
    else:
        fetched = await _fetch_cover_bytes_async(url)
        if not fetched:
            return None
        data, mime = fetched
        await asyncio.to_thread(_cover_disk_write, url, data, mime)
    digest = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()
    return Response(
        content=data,
        media_type=mime,
        headers={
            "Cache-Control": "public, max-age=86400",
            "ETag": f'"{digest}"',
        },
    )


# guid → 封面直链映射（issue #48）：info 接口受网易登录态/风控抖动影响，
# App 每次刷列表都重查 info 会在抖动窗口整屏落占位图。成功直出过的封面
# 记住直链，后续请求直接走字节缓存出图，info 抖动不再影响已成功过的封面。
_COVER_GUID_URL_TTL_S = 14 * 86400
_COVER_GUID_URL_MEM: dict[str, tuple[float, str]] = {}
_COVER_GUID_URL_MEM_MAX = 8192


def _cover_guid_url_file(guid: str) -> str:
    digest = hashlib.sha1(str(guid or "").encode("utf-8", "replace")).hexdigest()
    return os.path.join(CONF["cache_dir"], _COVER_DISK_DIR, f"g_{digest}.url")


def _cover_guid_url_remember(guid: str, url: str) -> None:
    guid = str(guid or "").strip()
    url = str(url or "").strip()
    if not guid or not url.startswith(("http://", "https://")):
        return
    _COVER_GUID_URL_MEM[guid] = (time.time(), url)
    if len(_COVER_GUID_URL_MEM) > _COVER_GUID_URL_MEM_MAX:
        for k in sorted(_COVER_GUID_URL_MEM, key=lambda k: _COVER_GUID_URL_MEM[k][0])[:1024]:
            _COVER_GUID_URL_MEM.pop(k, None)


def _cover_guid_url_lookup(guid: str) -> str:
    guid = str(guid or "").strip()
    if not guid:
        return ""
    hit = _COVER_GUID_URL_MEM.get(guid)
    if hit and time.time() - hit[0] <= _COVER_GUID_URL_TTL_S:
        return hit[1]
    try:
        fpath = _cover_guid_url_file(guid)
        if time.time() - os.stat(fpath).st_mtime > _COVER_GUID_URL_TTL_S:
            return ""
        with open(fpath, "r", encoding="utf-8") as f:
            url = f.read().strip()
    except OSError:
        return ""
    if not url.startswith(("http://", "https://")):
        return ""
    _COVER_GUID_URL_MEM[guid] = (time.time(), url)
    return url


def _cover_guid_url_persist(guid: str, url: str) -> None:
    _cover_guid_url_remember(guid, url)
    fpath = _cover_guid_url_file(guid)
    tmp = ""
    try:
        os.makedirs(os.path.dirname(fpath), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(fpath), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(url)
        os.replace(tmp, fpath)
    except OSError as e:
        logger.debug("cover guid-url persist failed: %s", type(e).__name__)
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _has_embedded_cover(path: str) -> bool:
    try:
        from mutagen import File as MutagenFile

        mf = MutagenFile(path)
        tags = getattr(mf, "tags", None)
        if tags is None:
            return False
        if hasattr(tags, "pictures"):  # FLAC/APE
            return bool(tags.pictures)
        if hasattr(tags, "getall"):  # ID3
            return bool(tags.getall("APIC"))
        return bool(tags.get("covr") or tags.get("METADATA_BLOCK_PICTURE"))  # MP4/OGG
    except Exception:
        return False


def embed_audio_cover(path: str, data: bytes, mime: str) -> bool:
    """把封面字节内嵌进音频文件（MP3 APIC / FLAC Picture / MP4 covr / OGG）。

    飞牛扫描器（dhowden/tag）只认内嵌图，不读外置 cover 图片文件，内嵌是
    官方 App 显示封面的唯一途径。文件已有内嵌图（源站自带）则跳过；不支持的
    格式（wav 等）返回 False。
    """
    try:
        import base64

        from mutagen import File as MutagenFile
        from mutagen.flac import Picture
        from mutagen.id3 import APIC, ID3
        from mutagen.mp4 import MP4Cover

        audio = MutagenFile(path)
        if audio is None or _has_embedded_cover(path):
            return False
        cls = audio.__class__.__name__
        if cls == "MP3":
            try:
                id3 = ID3(path)
            except Exception:
                id3 = ID3()
            id3.delall("APIC")
            id3.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
            id3.save(path, v2_version=3)
            return True
        if getattr(audio, "tags", None) is None:
            try:
                audio.add_tags()
            except Exception:
                return False
        if cls == "MP4":
            if mime not in ("image/jpeg", "image/png"):
                return False
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(data, imageformat=fmt)]
            audio.save()
            return True
        if cls == "FLAC":
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = data
            audio.add_picture(pic)
            audio.save()
            return True
        if cls in ("OggVorbis", "OggOpus", "OggSpeex"):
            pic = Picture()
            pic.type = 3
            pic.mime = mime
            pic.desc = "Cover"
            pic.data = data
            audio["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
            audio.save()
            return True
        return False
    except Exception as e:
        logger.debug("cover embed failed for %s: %s", path, e)
        return False


_DETECTED_LIBRARY_DIR = ""
_LIBRARY_DIR_EXPIRES = 0.0
_LIBRARY_DIR_GENERATION = 0
_LIBRARY_DIR_LOCK = threading.Lock()
_LIBRARY_DIR_TTL = 60.0


def invalidate_library_dir() -> None:
    global _DETECTED_LIBRARY_DIR, _LIBRARY_DIR_EXPIRES, _LIBRARY_DIR_GENERATION
    with _LIBRARY_DIR_LOCK:
        _DETECTED_LIBRARY_DIR = ""
        _LIBRARY_DIR_EXPIRES = 0.0
        _LIBRARY_DIR_GENERATION += 1


def detect_library_dir() -> str:
    """尊重显式配置；自动探测采用有限缓存和代数保护。"""
    global _DETECTED_LIBRARY_DIR, _LIBRARY_DIR_EXPIRES
    for _attempt in range(3):
        explicit = str(CONF.get("library_dir") or "").strip()
        if explicit:
            return explicit
        with _LIBRARY_DIR_LOCK:
            if _DETECTED_LIBRARY_DIR and time.monotonic() < _LIBRARY_DIR_EXPIRES:
                return _DETECTED_LIBRARY_DIR
            generation = _LIBRARY_DIR_GENERATION
        db = str(CONF.get("music_db") or "")
        if not db:
            break
        try:
            from . import musicdb
        except ImportError:
            import musicdb
        try:
            with musicdb.privileged_read():
                with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)) as con:
                    rows = con.execute("SELECT path FROM shared_library ORDER BY id").fetchall()
            path = next((value for (value,) in rows if value and os.path.isdir(value)), None)
            with _LIBRARY_DIR_LOCK:
                if generation != _LIBRARY_DIR_GENERATION:
                    continue
                if path:
                    _DETECTED_LIBRARY_DIR = path
                    _LIBRARY_DIR_EXPIRES = time.monotonic() + _LIBRARY_DIR_TTL
                    return path
                break
        except Exception as e:
            logger.warning("Failed to read shared_library path: %s", type(e).__name__)
            break
    return CONF["cache_dir"]


_TEE_SAVE_DIR_WARNED = False


def tee_save_dir(*, user_guid: str = "") -> str:
    """边听边存落盘目录：配置路径可用则用，否则回退自动探测的曲库目录。"""
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    if not explicit:
        root = detect_library_dir()
    else:
        usable = False
        try:
            os.makedirs(explicit, exist_ok=True)
            usable = os.path.isdir(explicit) and os.access(explicit, os.W_OK)
        except Exception:
            usable = False
        if usable:
            root = explicit
        else:
            global _TEE_SAVE_DIR_WARNED
            if not _TEE_SAVE_DIR_WARNED:
                _TEE_SAVE_DIR_WARNED = True
                logger.warning(
                    "FNMUSIC_TEE_SAVE_DIR=%s 不可用（无法创建或不可写），边听边存回退到 %s",
                    explicit, detect_library_dir(),
                )
            root = detect_library_dir()
    if not user_guid or not CONF.get("tee_save_by_user"):
        return root
    if user_guid == "shared":
        raise UserStorageError("cannot save isolated file for shared user")
    try:
        directory_map = parse_user_map(CONF.get("tee_save_dir_by_user"), kind="下载目录映射")
        validate_effective_roots(CONF, directory_map, root)
        target = effective_user_root(CONF, user_guid, root)
        validate_effective_roots(CONF, {**directory_map, user_guid: target})
        os.makedirs(target, exist_ok=True)
        if not os.path.isdir(target) or not os.access(target, os.W_OK):
            raise OSError("user download directory is not writable")
        return target
    except UserStorageError:
        raise
    except Exception as exc:
        raise UserStorageError(type(exc).__name__) from exc


def iter_media_dirs() -> list[str]:
    dirs: list[str] = []
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    candidates = [explicit] if explicit else []
    try:
        candidates.extend(str(path) for path in
                          parse_user_map(CONF.get("tee_save_dir_by_user"), kind="下载目录映射").values())
    except ValueError:
        pass
    for d in (candidates + [detect_library_dir(), CONF["cache_dir"]]):
        if d and d not in dirs:
            dirs.append(d)
    return dirs


def iter_cleanup_media_dirs() -> list[str]:
    """多用户开启时只遍历可确认的用户根，不从公共父目录递归进入所有用户。"""
    if not CONF.get("tee_save_by_user"):
        return iter_media_dirs()
    dirs: list[str] = []
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    global_root = explicit or detect_library_dir()
    try:
        for path in parse_user_map(CONF.get("tee_save_dir_by_user"), kind="下载目录映射").values():
            if path and path not in dirs:
                dirs.append(str(path))
    except ValueError:
        pass
    users_dir = os.path.join(global_root, "users")
    if not os.path.islink(users_dir) and os.path.isdir(users_dir):
        try:
            names = os.listdir(users_dir)
        except OSError:
            names = []
        for name in names:
            # 旧版的完整摘要目录与新版「用户名.归属码」目录都是可确认的用户根
            if is_auto_user_dir_name(name):
                path = os.path.join(users_dir, name)
                if not os.path.islink(path) and os.path.isdir(path) and path not in dirs:
                    dirs.append(path)
    return dirs


def _get_repo_root():
    try:
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        return os.getcwd()


_REPO_ROOT = _get_repo_root()

# 进程启动时的身份（root）；成功降权后记录实际运行身份，供配置热重载时回退。
# Windows 开发机没有 geteuid/getegid（离线测试套件需要可导入），按无特权 (-1) 处理。
_PRIV_STATE = [os.geteuid() if hasattr(os, "geteuid") else -1,
               os.getegid() if hasattr(os, "getegid") else -1]


def _posix_euid() -> int:
    """当前有效 uid；Windows 开发机无 geteuid，返回 -1 表示无权限切换语义。"""
    return os.geteuid() if hasattr(os, "geteuid") else -1


def _staged_socket_path():
    import sys
    argv = sys.argv
    for index, arg in enumerate(argv):
        if arg.startswith('--uds='):
            return arg.split('=', 1)[1]
        if arg == '--uds' and index + 1 < len(argv):
            return argv[index + 1]
    return ''


def _drop_privileges(fallback=None):
    """root-only 初始化完成后降权到曲库属主；失败即退出（fail closed）。

    uvicorn 0.54 在 lifespan 结束后才 bind --uds，因此先由本函数把暂存
    socket 目录 chown/chmod 给目标用户，再 seteuid，bind 才能成功。
    """
    euid = _posix_euid()
    if euid != 0:
        return euid, (os.getegid() if hasattr(os, "getegid") else -1)
    # socket 的0660限制访问者；父目录必须可遍历，即使本次保留root身份。
    run_dir = '/run/fnmusic-ext'
    if os.path.isdir(run_dir):
        try:
            os.chmod(run_dir, 0o711)
        except OSError as exc:
            logger.warning('could not make %s traversable: %s', run_dir, exc)
    primary_uid = primary_gid = 0
    for candidate in (tee_save_dir(), str(CONF.get('cache_dir') or '')):
        if not candidate:
            continue
        try:
            os.makedirs(candidate, exist_ok=True)
            st = os.stat(candidate)
            if st.st_uid:
                primary_uid, primary_gid = st.st_uid, st.st_gid
                break
        except OSError:
            continue
    if not primary_uid:
        if fallback and fallback[0]:
            primary_uid, primary_gid = int(fallback[0]), int(fallback[1])
            logger.info(
                'no non-root library owner detected; keeping previous uid=%d gid=%d',
                primary_uid, primary_gid)
        else:
            logger.info('privileges retained: uid=0 gid=0 (no non-root library owner detected)')
            return 0, 0
    venv_dir = os.path.join(_REPO_ROOT, '.venv-proxy')
    if os.path.isdir(venv_dir):
        try:
            for root, dirs, files in os.walk(venv_dir):
                try:
                    os.chown(root, primary_uid, primary_gid)
                except OSError:
                    pass
                for name in files:
                    try:
                        os.chown(os.path.join(root, name), primary_uid, primary_gid)
                    except OSError:
                        pass
        except OSError as exc:
            logger.warning('could not prepare proxy venv %s: %s', venv_dir, exc)
    staged = _staged_socket_path()
    if staged:
        staged_dir = os.path.dirname(staged)
        if staged_dir and os.path.isdir(staged_dir):
            try:
                os.chown(staged_dir, primary_uid, primary_gid)
                os.chmod(staged_dir, 0o700)
            except OSError as exc:
                logger.warning('could not prepare staged socket directory %s: %s', staged_dir, exc)
    repo_gid = 0
    try:
        repo_gid = os.stat(_REPO_ROOT).st_gid
    except OSError:
        repo_gid = 0
    groups = [primary_gid]
    if repo_gid and repo_gid not in (0, primary_gid):
        groups.append(repo_gid)
    try:
        os.setgroups(groups)
    except OSError as exc:
        logger.warning('could not set supplementary groups %s: %s', groups, exc)
    try:
        os.setegid(primary_gid)
        os.seteuid(primary_uid)
    except Exception as exc:
        logger.error('privilege drop failed: %s', exc)
        raise SystemExit(1)
    logger.info('privileges dropped to uid=%d gid=%d groups=%s', primary_uid, primary_gid, groups)
    _PRIV_STATE[0], _PRIV_STATE[1] = primary_uid, primary_gid
    return primary_uid, primary_gid


def _reevaluate_privileges():
    """tee_save_dir/library_dir 变化后重新探测属主并降权。

    以 root 身份重新探测（music.db 可能仅 root 可读）；若新路径属于 root
    或其他不可用属主，则回退到当前运行身份，绝不永久提权。
    """
    if not hasattr(os, "seteuid"):
        return  # Windows 开发机无权限切换语义，无可重估
    if os.geteuid() != 0:
        try:
            os.setegid(0)
            os.seteuid(0)
        except OSError as exc:
            logger.warning('could not re-raise for config change: %s', exc)
            return
    invalidate_library_dir()
    try:
        detect_library_dir()
    except Exception as exc:  # noqa: BLE001
        logger.debug('library dir re-detect failed: %s', exc)
    try:
        _drop_privileges(tuple(_PRIV_STATE))
    except SystemExit:
        raise


def _re_raise_and_drop():
    if not hasattr(os, "seteuid"):
        return
    if _posix_euid() == 0:
        try:
            _drop_privileges()
        except SystemExit:
            raise
        return
    try:
        os.setegid(0)
        os.seteuid(0)
    except OSError as exc:
        logger.warning('could not re-raise privileges: %s', exc)
        return
    try:
        _drop_privileges()
    except SystemExit:
        raise


def find_cache_file(guid: str, *, playback: bool = False) -> str | None:
    recalled = recalled_media_path(guid)
    if recalled and (not playback or _playback_cache_allowed(guid, recalled)):
        return recalled
    safe = cache_safe_guid(guid)
    for d in iter_media_dirs():
        if not os.path.isdir(d):
            continue
        for ext in CACHE_EXTS:
            exact = os.path.join(d, f"{safe}.{ext}")
            if os.path.exists(exact) and os.path.getsize(exact) > 0:
                if not playback or _playback_cache_allowed(guid, exact):
                    return exact
    return None if playback else _find_file_by_snapshot_tags(guid)


def _playback_cache_allowed(guid: str, path: str) -> bool:
    fingerprint = localmatch._readable_audio_file(path)
    if fingerprint is None:
        return False
    match = {"path": path, "size": fingerprint[0], "mtime": fingerprint[1]}
    if localmatch.fault_active(guid, match):
        return False
    db = str(CONF.get("music_db") or dailyrec.music_db_path())
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2) as con:
            rows = con.execute("""SELECT t.is_audio_file_deleted, t.is_admin_deleted,
                t.is_cue, af.is_physical_file_deleted FROM track t
                JOIN audio_file af ON af.id=t.audio_file_id WHERE af.path=?""", (path,)).fetchall()
        return not rows or any(not any(row) for row in rows)
    except sqlite3.Error:
        # Explicit GUID-named files/.refs remain usable when the library is offline.
        return True


# 标签兜底查库的阴性缓存：确认不在曲库的 guid 短期内不再反复扫快照/查库
_TAGS_LOOKUP_MISS: dict[str, float] = {}
_TAGS_MISS_TTL_S = 300.0


def _find_file_by_snapshot_tags(guid: str) -> "str | None":
    """.ref 与精确名都 miss 时的自愈兜底：按快照标签在官方曲库反查文件。

    命中说明歌已落库只是 .ref 丢了（或本就有同名同曲的本地文件），
    remember_media_path 自愈后下次直接走 recall。必须 title+artist 双条件
    才可能命中（album 有则再收紧），查库只在 miss 时发生。
    """
    now = time.monotonic()
    miss_at = _TAGS_LOOKUP_MISS.get(guid)
    if miss_at is not None and now - miss_at < _TAGS_MISS_TTL_S:
        return None
    snap = _lookup_online_snapshot(guid)
    title = artist = album = ""
    if snap:
        title, artist, album = _tag_fields(snap)
    path = library_file_by_tags(title, artist, album) if title and artist else None
    if not path:
        if len(_TAGS_LOOKUP_MISS) > 1024:
            _TAGS_LOOKUP_MISS.clear()
        _TAGS_LOOKUP_MISS[guid] = now
        return None
    remember_media_path(guid, path)
    logger.info("Recalled library file for %s via tags: %s", guid, path)
    return path


def promote_cache_hit(guid: str, audio_path: str) -> str:
    """旧 cache/ 音频：若曲库已有对应文件或歌词，则对齐过去。"""
    recalled = recalled_media_path(guid)
    if recalled:
        return recalled
    lib = detect_library_dir()
    try:
        if os.path.abspath(os.path.dirname(audio_path)) == os.path.abspath(lib):
            remember_media_path(guid, audio_path)
            return audio_path
    except Exception:
        return audio_path
    # Bare legacy IDs cannot prove source/track identity.
    return audio_path


def _is_rolling_cache_stem(path: str, guid: str) -> bool:
    """是否为 cache 目录下该 guid 的滚动缓存产物（cache_safe_guid 命名）。"""
    rolling = os.path.join(CONF["cache_dir"], cache_safe_guid(guid))
    try:
        return os.path.abspath(os.path.splitext(path)[0]) == os.path.abspath(rolling)
    except Exception:
        return False


def _existing_library_file(directory: str, basename: str) -> str | None:
    """同名（跨扩展名）曲库文件：同曲二次落盘时复用已有文件，不产生重复。"""
    for ext in CACHE_EXTS:
        candidate = os.path.join(directory, f"{basename}.{ext}")
        if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            return candidate
    return None


def download_layout() -> str:
    layout = str(CONF.get("download_layout") or "flat").strip()
    return layout if layout in DOWNLOAD_LAYOUTS else "flat"


def download_subdir(root: str, artist: str = "", album: str = "") -> str:
    """下载和整理共用同一套目录计算及符号链接检查。"""
    root_abs = os.path.realpath(os.path.abspath(root))
    target = layout_target_dir(root_abs, download_layout(), artist, album)
    ensure_layout_dir(root_abs, target, create_root=True)
    return target


def _find_reusable_library_file(root: str, basename: str) -> str | None:
    """同曲已有文件保持原位复用，切换存放方式不制造重复副本。"""
    if not os.path.isdir(root):
        return None
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if not os.path.islink(os.path.join(base, name)))
        for ext in CACHE_EXTS:
            candidate = os.path.join(base, f"{basename}.{ext}")
            if (os.path.basename(candidate) in files and not os.path.islink(candidate)
                    and os.path.getsize(candidate) > 0):
                return candidate
    return None


def _within_dir(path: str, root: str) -> bool:
    """path 是否位于 root 目录之内（realpath + 大小写规整；两侧不存在亦可判定）。"""
    try:
        rp = os.path.normcase(os.path.realpath(path))
        rr = os.path.normcase(os.path.realpath(root))
        return bool(rr) and (rp == rr or rp.startswith(rr + os.sep))
    except (OSError, ValueError):
        return False


def _current_save_roots() -> list[str]:
    """当前有效的曲库保存根目录（排除不可写的 tee_save_dir 与纯滚动缓存目录）。"""
    roots: list[str] = []
    for d in (tee_save_dir(), detect_library_dir()):
        if d and d not in roots:
            roots.append(d)
    return roots


def _stem_in_current_roots(stem: str) -> bool:
    """旧 .ref 词干是否仍落在当前任一有效保存根之内。

    用户切换保存目录（tee_save_dir / 曲库目录）后，指向旧目录或不可写目录的词干属
    过期引用；沿用它会把实际落点带离当前配置目录，staged 判定随之错配。仅当词干目录
    仍在 _current_save_roots() 任一根内（换音质/改布局等同根场景）才继续沿旧词干新建。
    """
    stem_dir = os.path.dirname(stem)
    if not stem_dir:
        return False
    return any(_within_dir(stem_dir, root) for root in _current_save_roots())


def library_media_path(guid: str, title: str, ext: str, artist: str = "", album: str = "",
                       directory: str | None = None, *, user_guid: str = "") -> str:
    lib = directory or detect_library_dir()
    if user_guid and user_guid != "shared":
        download_root = os.path.abspath(directory or tee_save_dir(user_guid=user_guid))
        recalled = recalled_media_path(guid, user_guid=user_guid)
        if recalled and _within_dir(recalled, download_root):
            return recalled
        stem = recalled_media_stem(guid, user_guid=user_guid)
        if stem and _within_dir(f"{stem}.{ext}", download_root):
            return f"{stem}.{ext}"
        download_root = os.path.abspath(directory or tee_save_dir(user_guid=user_guid))
        lib = download_subdir(download_root, artist, album)
        os.makedirs(lib, exist_ok=True)
        basename = library_basename(title, artist, source_from_online_guid(guid) or "")
        if basename.lower() != "unknown":
            existing = _existing_library_file(lib, basename) or _find_reusable_library_file(download_root, basename)
            if existing:
                return existing
        return unique_library_path(lib, basename, ext)
    recalled = recalled_media_path(guid)
    if recalled and not _is_rolling_cache_stem(recalled, guid):
        return recalled
    stem = recalled_media_stem(guid)
    if stem and not _is_rolling_cache_stem(stem, guid):
        dest = f"{stem}.{ext}"
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            return dest
        # 同 guid 换档位重落盘（扩展名变化）：曲库已有该词干音频则复用，
        # 避免 mp3/flac 两个同名词干并存成重复曲目
        existing = _existing_library_file(os.path.dirname(stem), os.path.basename(stem))
        if existing:
            return existing
        # 词干文件已不存在：仅当词干目录仍在当前保存根内才沿旧词干新建（换音质/
        # 改布局的同根场景）。切过保存目录的旧词干是过期引用——继续返回旧目录
        # 会让实际落点脱离 staged 判定基准，在旧（远程）目录重现 .part 与改名。
        if _stem_in_current_roots(stem):
            return dest
        logger.info(
            "stale media ref for %s ignored: %s outside current save roots, fall back to %s",
            guid, stem, lib,
        )
    download_root = os.path.abspath(directory or detect_library_dir())
    lib = download_subdir(download_root, artist, album)
    os.makedirs(lib, exist_ok=True)
    basename = library_basename(title, artist, source_from_online_guid(guid) or "")
    if basename.lower() != "unknown":
        # issue #52 重复曲目：同曲（同"歌手 - 歌名"）跨 guid 二次落盘直接复用
        # 已有文件，聚合搜索多源条目/跨平台候选切换不再各存一份
        existing = _existing_library_file(lib, basename) or _find_reusable_library_file(download_root, basename)
        if existing:
            return existing
    return unique_library_path(lib, basename, ext)


def find_lyric_file(guid: str) -> str | None:
    stem = recalled_media_stem(guid)
    if stem:
        sibling = f"{stem}.lrc"
        if os.path.exists(sibling) and os.path.getsize(sibling) > 0:
            return sibling
    audio = find_cache_file(guid)
    if audio:
        sibling = os.path.splitext(audio)[0] + ".lrc"
        if os.path.exists(sibling) and os.path.getsize(sibling) > 0:
            return sibling
    safe = cache_safe_guid(guid)
    for d in iter_media_dirs():
        if not os.path.isdir(d):
            continue
        exact = os.path.join(d, f"{safe}.lrc")
        if os.path.exists(exact) and os.path.getsize(exact) > 0:
            return exact
    return None


def lyric_cache_path(guid: str, title: str = "", artist: str = "") -> str:
    """歌词三档归属（音频到哪，歌词到哪）：已有歌词复用原位；有音频落在音频旁；
    无音频只落 cache（guid 命名）。绝不把曲库目录当无音频时的兜底——那会制造
    只有歌词没有音频的孤儿 .lrc（曲库在云盘上时还会产生上传流量）。
    """
    found = find_lyric_file(guid)
    if found:
        return found
    audio = find_cache_file(guid)
    if audio:
        return os.path.splitext(audio)[0] + ".lrc"
    return os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.lrc")


def read_lyric_cache(guid: str) -> str:
    path = find_lyric_file(guid)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except Exception as e:
        logger.warning("Failed to read lyric cache %s: %s", path, e)
        return ""


def write_lyric_cache(guid: str, text: str, title: str = "", artist: str = "") -> None:
    text = (text or "").strip()
    if not text:
        return
    if text == read_lyric_cache(guid):
        return
    with _LIBRARY_FILE_LOCK:
        path = lyric_cache_path(guid, title=title, artist=artist)
        if _dir_is_remote_mount(os.path.dirname(path)):
            if _staged_write_lyric(path, text):
                remember_media_path(guid, path)
            return
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        part_path = f"{path}.{uuid4().hex[:8]}.part"
        try:
            with open(part_path, "w", encoding="utf-8") as f:
                f.write(text)
                f.write("\n")
            os.replace(part_path, path)
            remember_media_path(guid, path)
        except Exception as e:
            logger.warning("Failed to write lyric cache %s: %s", path, e)
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except Exception as e2:
                    logger.warning("Failed to remove lyric .part %s: %s", part_path, e2)


def promote_shadow_lyric(guid: str, audio_path: str) -> None:
    """音频落曲库后，把 cache 里的影子歌词（无音频时代的 guid 命名副本）提升为
    音频旁 sidecar，词曲贴身；曲库已有 sidecar 时不覆盖。跨文件系统时退化为复制；
    落点目录判定为远程挂载时改走 staged 单次写入——不在远程目录写 .part、
    不在远程改名（与 write_lyric_cache 的目录分流策略一致）。
    """
    dest = os.path.splitext(audio_path)[0] + ".lrc"
    if os.path.exists(dest):
        return
    shadow = os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.lrc")
    try:
        with open(shadow, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return
    if not text.strip():
        _remove_quiet(shadow)
        return
    if _dir_is_remote_mount(os.path.dirname(audio_path) or "."):
        if _staged_write_lyric(audio_path, text):
            _remove_quiet(shadow)
        return
    try:
        os.replace(shadow, dest)
    except OSError:
        try:
            shutil.copyfile(shadow, dest)
            os.remove(shadow)
        except Exception as e:
            logger.warning("shadow lyric promote failed for %s: %s", guid, e)
            return


async def cache_lyrics_from_musicdl(musicdl_client: httpx.AsyncClient, guid: str) -> dict | None:
    """与音频 tee 并行：把 musicdl /info 里的 LRC 落到曲库同目录 sidecar。"""
    song_id = song_id_from_online_guid(guid)
    try:
        r = await musicdl_client.get("/info", params={"id": song_id}, timeout=10.0)
        if r.status_code != 200:
            return None
        data = r.json()
        if not (isinstance(data, dict) and data.get("ok") is not False):
            return None
        await asyncio.to_thread(write_lyric_cache,
            guid,
            str(data.get("lyric") or ""),
            title=str(data.get("title") or ""),
            artist=str(data.get("artist") or ""),
        )
        return data
    except Exception as e:
        logger.warning("lyric sidecar fetch failed for %s: %s", guid, e)
        return None


async def resolve_online_lyric(request: Request, guid: str) -> str:
    """本地 .lrc 优先；没有再向源站要，拿到就落盘。"""
    cached = read_lyric_cache(guid)
    if cached:
        return cached

    if not _source_enabled(guid):
        return ""
    src = source_from_online_guid(guid)
    if src == "netease":
        netease_client = get_netease_client(request.app)
        raw_song_id = song_id_from_online_guid(guid)
        song_id = raw_song_id.split(":")[-1]
        try:
            r = await netease_client.get(f"/api/v1/song/{song_id}/lyric", timeout=10.0)
            if r.status_code == 200:
                res_data = r.json()
                if isinstance(res_data, dict) and res_data.get("ok") is not False:
                    l_data = res_data.get("data")
                    if isinstance(l_data, dict):
                        lyric_text = str(l_data.get("lyric") or "").strip()
                        if lyric_text:
                            info = await _online_info(request, guid)
                            await asyncio.to_thread(write_lyric_cache,
                                guid,
                                lyric_text,
                                title=str((info or {}).get("title") or ""),
                                artist=str((info or {}).get("artist") or ""),
                            )
                            return lyric_text
        except Exception as e:
            logger.warning("netease lyric fetch failed for %s: %s", guid, e)
        return ""

    data = await _online_info(request, guid)
    text = str((data or {}).get("lyric") or "").strip()
    if text:
        await asyncio.to_thread(write_lyric_cache,
            guid,
            text,
            title=str((data or {}).get("title") or ""),
            artist=str((data or {}).get("artist") or ""),
        )
    return text


def media_type_for_ext(ext: str) -> str:
    return {
        "mp3": "audio/mpeg",
        "flac": "audio/flac",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "opus": "audio/ogg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ape": "audio/x-ape",
        "wv": "audio/x-wavpack",
        "dsf": "audio/x-dsd",
        "dff": "audio/x-dff",
        "tta": "audio/x-tta",
        "wma": "audio/x-ms-wma",
        "aiff": "audio/aiff",
    }.get(ext.lower(), "application/octet-stream")


def ext_from_content_type(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "flac" in ct:
        return "flac"
    if "wavpack" in ct or "x-wv" in ct:
        return "wv"
    if "wav" in ct or "wave" in ct:
        return "wav"
    if "opus" in ct:
        return "opus"
    if "ogg" in ct:
        return "ogg"
    if "ape" in ct:
        return "ape"
    if "aiff" in ct:
        return "aiff"
    if "mp4" in ct or "m4a" in ct:
        return "m4a"
    if "aac" in ct:
        return "aac"
    if "mpeg" in ct or "mp3" in ct:
        return "mp3"
    return play_format_from_ext(ct.split("/")[-1] if "/" in ct else "mp3")


def _sniff_audio_ext(first: bytes) -> "str | None":
    """Identify a container only at byte zero; MIME headers may be incorrect."""
    if not first:
        return None
    if first[:4] == b"fLaC":
        return "flac"
    if first[:4] == b"OggS":
        return "ogg"
    if first[:4] == b"RIFF" and first[8:12] == b"WAVE":
        return "wav"
    if len(first) >= 12 and first[4:8] == b"ftyp":
        return "m4a"
    if len(first) >= 2 and first[0] == 0xFF and (first[1] & 0xF6) == 0xF0:
        return "aac"
    if first[:3] == b"ID3":
        return "mp3"
    if len(first) >= 2 and first[0] == 0xFF and (first[1] & 0xE0) == 0xE0:
        return "mp3"
    return None


def parse_http_range(range_header: str | None, file_size: int) -> tuple[int, int] | None:
    if not range_header:
        return None
    m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip(), re.I)
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return None
    if start_s == "":
        suffix = int(end_s)
        start = max(file_size - suffix, 0)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
    end = min(end, file_size - 1)
    if start < 0 or start >= file_size or start > end:
        return None
    return start, end


def serve_file_with_range(path: str, range_header: str | None, media_type: str,
                          extra_headers: dict | None = None, delivery_kind: str | None = None,
                          delivery_guid: str | None = None,
                          error_hook: "Callable[[], None] | None" = None,
                          opened_file=None, first_chunk: bytes = b"") -> Response:
    file_size = os.fstat(opened_file.fileno()).st_size if opened_file else os.path.getsize(path)
    rng = parse_http_range(range_header, file_size)

    def iter_file(offset: int, length: int) -> AsyncGenerator[bytes, None]:
        async def gen() -> AsyncGenerator[bytes, None]:
            started = time.monotonic()
            first_ms = None
            sent = 0
            outcome = "complete"
            try:
                remaining = length
                with opened_file if opened_file is not None else open(path, "rb") as fp:
                    if opened_file is None:
                        fp.seek(offset)
                    if first_chunk:
                        remaining -= len(first_chunk)
                        sent += len(first_chunk)
                        first_ms = int((time.monotonic() - started) * 1000)
                        yield first_chunk
                    while remaining > 0:
                        chunk = fp.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        if first_ms is None:
                            first_ms = int((time.monotonic() - started) * 1000)
                        sent += len(chunk)
                        yield chunk
            except (GeneratorExit, asyncio.CancelledError):
                outcome = "client_closed"
                raise
            except Exception:
                outcome = "error"
                raise
            finally:
                total_ms = int((time.monotonic() - started) * 1000)
                if delivery_kind:
                    _log_stream_delivery(delivery_kind, delivery_guid or "unknown", range_header,
                                         outcome, sent, length, first_ms, total_ms)
                # 中途读错或未送满即断（文件收缩）：供本地优先路径记故障指纹
                if error_hook is not None and (outcome == "error" or (outcome == "complete" and sent < length)):
                    try:
                        error_hook()
                    except Exception:  # noqa: BLE001
                        pass

        return gen()

    extra = extra_headers or {}
    if rng is None:
        headers = _media_stream_headers(
            {
                "Content-Type": media_type,
                "Content-Length": str(file_size),
            }
        )
        headers.update(extra)
        return StreamingResponse(
            iter_file(0, file_size),
            status_code=200,
            headers=headers,
        )

    start, end = rng
    length = end - start + 1
    headers = _media_stream_headers(
        {
            "Content-Type": media_type,
            "Content-Length": str(length),
            "Content-Range": f"bytes {start}-{end}/{file_size}",
        }
    )
    headers.update(extra)
    return StreamingResponse(
        iter_file(start, length),
        status_code=206,
        headers=headers,
    )


def serve_segment_sequence_with_range(paths: list[str], range_header: str | None,
                                      media_type: str) -> Response:
    """把连续 fMP4 分片作为一个逻辑资源交付，支持跨片 Range。"""
    sizes = [os.path.getsize(path) for path in paths]
    total_size = sum(sizes)
    if total_size <= 0:
        raise OSError("empty segment sequence")
    rng = parse_http_range(range_header, total_size)

    def iter_segments(offset: int, length: int) -> AsyncGenerator[bytes, None]:
        async def gen() -> AsyncGenerator[bytes, None]:
            remaining = length
            skip = offset
            for path, size in zip(paths, sizes):
                if remaining <= 0:
                    break
                if skip >= size:
                    skip -= size
                    continue
                with open(path, "rb") as fp:
                    fp.seek(skip)
                    skip = 0
                    while remaining > 0:
                        chunk = fp.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk
        return gen()

    if rng is None:
        headers = _media_stream_headers({
            "Content-Type": media_type,
            "Content-Length": str(total_size),
        })
        return StreamingResponse(
            iter_segments(0, total_size),
            status_code=200,
            headers=headers,
        )

    start, end = rng
    length = end - start + 1
    headers = _media_stream_headers({
        "Content-Type": media_type,
        "Content-Length": str(length),
        "Content-Range": f"bytes {start}-{end}/{total_size}",
    })
    return StreamingResponse(
        iter_segments(start, length),
        status_code=206,
        headers=headers,
    )


def get_upstream_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "upstream_client", None)
    if client is None:
        transport = httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"])
        client = httpx.AsyncClient(transport=transport, base_url="http://unix", timeout=30.0)
        fastapi_app.state.upstream_client = client
    return client


def get_musicdl_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "musicdl_client", None)
    if client is None:
        client = httpx.AsyncClient(base_url=CONF["musicdl_url"], timeout=45.0)
        fastapi_app.state.musicdl_client = client
    return client


def get_netease_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    fn = globals().get("get_musicbox_client")
    if fn is not None and fn is not get_netease_client:
        return fn(fastapi_app)
    mb_client = getattr(fastapi_app.state, "musicbox_client", None)
    ne_client = getattr(fastapi_app.state, "netease_client", None)
    client = mb_client if mb_client is not None else ne_client
    if client is None or client.is_closed:
        base_url = CONF.get("netease_url") or CONF.get("musicbox_url", "http://127.0.0.1:8770")
        client = httpx.AsyncClient(base_url=base_url, timeout=20.0)
    fastapi_app.state.netease_client = client
    fastapi_app.state.musicbox_client = client
    return client


get_musicbox_client = get_netease_client


def get_lx_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "lx_client", None)
    if client is None:
        client = httpx.AsyncClient(base_url=CONF["lx_url"], timeout=25.0)
        fastapi_app.state.lx_client = client
    return client


def get_llm_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "llm_client", None)
    if client is None:
        client = httpx.AsyncClient(timeout=dailyrec.LLM_TIMEOUT_S)
        fastapi_app.state.llm_client = client
    return client


async def forward_to_upstream(request: Request, client: httpx.AsyncClient) -> Response:
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"

    headers = copy_incoming_headers(request)
    body = await request.body()

    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    # 幂等方法在"连接还没换来任何响应"的失败（官方服务重启窗口的陈旧连接 /
    # uds 瞬断）上重试一次：响应已开始流式传输后的失败不重试（无法安全回放）。
    resp = None
    attempts = 2 if request.method.upper() in ("GET", "HEAD") else 1
    for attempt in range(attempts):
        try:
            resp = await client.send(req, stream=True)
            break
        except (httpx.TransportError, httpx.RemoteProtocolError):
            if attempt + 1 >= attempts:
                raise
            logger.info("upstream forward retry (%s %s): connection-level failure",
                        request.method, request.url.path)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    # 上游请求强制 accept-encoding: identity，其 Content-Length 即精确字节数；原样
    # 透传可让依赖总长度的播放内核走定长帧（对齐官方直连行为）。无 body 的状态
    # 码不能带；上游无视 identity 仍压缩时长度描述的是编码体，透传必错位，弃用。
    content_length = resp.headers.get("content-length")
    content_encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if (content_length and content_encoding in ("", "identity")
            and resp.status_code >= 200 and resp.status_code not in (204, 304)):
        resp_headers["content-length"] = content_length

    async def body_stream() -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        body_stream(),
        status_code=resp.status_code,
        headers=resp_headers,
    )


async def fetch_upstream_envelope(request: Request, client: httpx.AsyncClient) -> Response | dict:
    """透传上游并解析 JSON 信封。失败时返回 Response，成功返回 dict。"""
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)
    body = await request.body()
    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    if not isinstance(payload, dict):
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    payload["_ext_headers"] = resp_headers
    return payload


async def fetch_musicdl_search(client: httpx.AsyncClient, keyword: str, limit: int, sources: str | None = None) -> dict | None:
    if not keyword:
        return None
    scope = _FETCH_SCOPE.get()

    async def _fetch_once(params: dict[str, Any], timeout: float) -> dict | None:
        try:
            r = await client.get("/search", params=params, timeout=timeout)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict):
                    raw_items = data.get("items")
                    if isinstance(raw_items, list):
                        data["items"] = [it for it in raw_items if is_playable_online_track(it)]
                    errors = data.get("errors")
                    if isinstance(errors, dict):
                        # “skipped (fast return/grace elapsed)” 是已经拿到结果后
                        # 主动不等慢源，不是失败；混进 errors 会让聚合层误判为
                        # 部分失败而拒绝缓存。总预算耗尽的 skipped (deadline)
                        # 必须保留，否则尚未完成的源会被误当成完整搜索并缓存。
                        data["errors"] = {k: v for k, v in errors.items()
                                          if not str(v).startswith((
                                              "skipped (fast return)", "skipped (grace elapsed)"))}
                    return data
            fn_diag(logger, "search_transport", id=_SEARCH_DIAG_ID.get(),
                    source="musicdl", http_status=r.status_code)
        except Exception as e:
            fn_diag(logger, "search_transport", id=_SEARCH_DIAG_ID.get(),
                    source="musicdl", error=type(e).__name__)
        return None

    async def _query():
        params: dict[str, Any] = {"keyword": keyword, "limit": limit}
        selected_sources = CONF["online_sources"] if sources is None else sources
        if selected_sources:
            params["sources"] = selected_sources
        timeout = max(1.0, float(CONF.get("search_timeout") or 15))
        # 空结果重试统一在聚合层（_aggregate_search，最多一次、计入原搜索预算、
        # 取消/换词后不重试）；这里不再内嵌第二轮，避免两层重试叠加拖穿预算。
        data = await _fetch_once(params, timeout)
        if isinstance(data, dict) and data.get("errors"):
            # 第三方错误正文可能包含签名 URL、Cookie 或查询词，只记数量。
            errors = data["errors"]
            fn_diag(logger, "search_partial", id=_SEARCH_DIAG_ID.get(),
                    source="musicdl", errors=len(errors) if isinstance(errors, (dict, list)) else 1)
        return data

    return await _MUSICDL_SEARCH_GATE.run(scope, keyword, _query)


async def fetch_netease_search(client: httpx.AsyncClient, keyword: str, limit: int, offset: int = 0) -> list[dict] | None:
    fn = globals().get("fetch_musicbox_search")
    if fn is not None and fn is not fetch_netease_search:
        try:
            return await fn(client, keyword, limit, offset=offset)
        except TypeError:
            return await fn(client, keyword, limit)
    if not keyword:
        return None
    scope = _FETCH_SCOPE.get()

    async def _query():
        return await _netease_search_request(client, keyword, limit, offset)

    return await _NETEASE_SEARCH_GATE.run(scope, keyword, _query)


fetch_musicbox_search = fetch_netease_search


async def _netease_search_request(client: httpx.AsyncClient, keyword: str, limit: int, offset: int = 0) -> list[dict] | None:
    fn = globals().get("_musicbox_search_request")
    if fn is not None and fn is not _netease_search_request:
        try:
            return await fn(client, keyword, limit, offset=offset)
        except TypeError:
            return await fn(client, keyword, limit)
    params: dict[str, Any] = {"keyword": keyword, "limit": limit, "type": "song"}
    if offset > 0:
        params["offset"] = offset
    # 整页共用同一个下载目标档：展示格式/大小要与实际下载一致（issue #116）
    delivery_target = _netease_delivery_target()
    try:
        r = await client.get(
            "/api/v1/search",
            params=params,
            timeout=20.0,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, dict) or data.get("ok") is False:
            return None
        raw_list = data.get("data")
        if not isinstance(raw_list, list):
            return None
        items = []
        song_ids = []
        for it in raw_list:
            if not isinstance(it, dict):
                continue
            if not is_playable_online_track(it):
                continue
            sid = str(it.get("song_id") or it.get("id") or "")
            if not sid:
                continue
            title = str(it.get("song_name") or it.get("title") or it.get("name") or "")
            artist = str(it.get("artist") or "")
            album = str(it.get("album_name") or it.get("album") or "")
            duration = it.get("duration") or 0
            try:
                duration_s = float(duration)
            except (TypeError, ValueError):
                duration_s = 0.0
            quality = str(it.get("quality") or "").upper()
            ext = "flac" if any(q in quality for q in ("SQ", "HR", "无损")) else "mp3"
            items.append({
                "id": f"netease:{sid}",
                "source": "netease",
                "title": title,
                "version": str(it.get("version") or ""),
                "artist": artist,
                "artists": it.get("artists") if isinstance(it.get("artists"), list) else [],
                "artist_id": str(it.get("artist_id") or ""),
                "album": album,
                "album_id": str(it.get("album_id") or ""),
                "duration_s": duration_s,
                "ext": ext,
                # /songs/detail 补全后按实际下载档覆盖；无详情时保持 0 表示未知
                "file_size": 0,
                # 主接口被风控走 web 兜底时行内自带封面；正常路径仍由 /songs/detail 补全覆盖
                "cover_url": str(it.get("album_pic_url") or it.get("cover_url") or ""),
                "lyric": "",
            })
            song_ids.append(sid)

        if song_ids:
            try:
                detail_resp = await client.get(
                    "/api/v1/songs/detail",
                    params={"ids": ",".join(song_ids)},
                    timeout=15.0,
                )
                if detail_resp.status_code == 200:
                    detail_json = detail_resp.json()
                    if isinstance(detail_json, dict) and detail_json.get("ok") is not False:
                        detail_list = detail_json.get("data")
                        if isinstance(detail_list, list):
                            detail_map = {}
                            for d_item in detail_list:
                                if isinstance(d_item, dict):
                                    d_sid = str(d_item.get("song_id") or d_item.get("id") or "")
                                    if d_sid:
                                        detail_map[d_sid] = d_item
                            for item in items:
                                raw_sid = item["id"].split(":", 1)[-1]
                                d_info = detail_map.get(raw_sid)
                                if d_info:
                                    pic_url = str(d_info.get("album_pic_url") or "")
                                    if pic_url:
                                        item["cover_url"] = pic_url
                                    # issue #116：展示格式与大小取自「本次会下载的
                                    # 表示」，而不是曲库里有没有无损——后者在账号
                                    # 无权益或下载档为有损时与落盘格式矛盾。
                                    display = _netease_catalog_delivery(d_info, delivery_target)
                                    if display is not None:
                                        item["ext"], item["file_size"] = display
                                    elif d_info.get("qualities"):
                                        # 已有声明却无可用档位，格式保持未知；SQ 只说明
                                        # 曲目存在无损版本，不能证明本次目标允许交付。
                                        item["ext"], item["file_size"] = "", 0
                                    elif d_info.get("has_sq") or d_info.get("has_hr"):
                                        # 详情没有档位声明（旧服务）：退回原启发式
                                        item["ext"] = "flac"
            except Exception as detail_err:
                logger.warning("Failed to fetch songs detail for %s: %s", keyword, detail_err)

        return [it for it in items if is_playable_online_track(it)]
    except Exception as e:
        logger.warning("Failed to fetch netease search: %s", e)
        return None


_musicbox_search_request = _netease_search_request


class _SearchItems(list):
    """List-compatible normalized results with source degradation metadata."""
    def __init__(self, items, partial=False):
        super().__init__(items)
        self.partial = partial


async def fetch_lx_search(client: httpx.AsyncClient, keyword: str, limit: int, sources: "list[str] | str | None" = None, page: int = 1) -> list[dict]:
    """洛雪音乐源搜索：返回统一 item（id = "lx:<source>:<identifier>"）。

    sources：平台白名单（列表或逗号串），None = 用 CONF["lx_sources"]；空 = 跟随 lx 服务配置。
    page：深分页页号（1 = 首屏），透传给 lx 服务的各平台上游分页参数。
    """
    if not keyword:
        return None  # type: ignore[return-value]
    scope = _FETCH_SCOPE.get()

    async def _query():
        return await _lx_search_request(client, keyword, limit, sources, scope, page)

    return await _LX_SEARCH_GATE.run(scope, keyword, _query)


async def _lx_search_request(client: httpx.AsyncClient, keyword: str, limit: int, sources, scope: str, page: int = 1) -> list[dict]:
    params: dict[str, Any] = {
        "keyword": keyword,
        "limit": limit,
    }
    if page > 1:
        params["page"] = page
    selected = CONF.get("lx_sources") if sources is None else sources
    if isinstance(selected, str):
        selected = [s.strip() for s in selected.split(",") if s.strip()]
    if selected:
        params["sources"] = ",".join(selected)
    timeout = max(1.0, float(CONF.get("search_timeout") or 15))
    headers = {_SCOPE_HEADER: scope} if scope else None
    try:
        r = await client.get(
            "/api/v1/search",
            params=params,
            headers=headers,
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, dict) or data.get("ok") is False:
            return None
        raw_list = data.get("items")
        if not isinstance(raw_list, list):
            return None
        items = []
        for it in raw_list:
            if not isinstance(it, dict):
                continue
            if not is_playable_online_track(it, allow_paywall=True):
                continue
            tid = str(it.get("id") or "")
            if not tid:
                continue
            duration = it.get("duration_s") or 0
            try:
                duration_s = float(duration)
            except (TypeError, ValueError):
                duration_s = 0.0
            try:
                file_size = int(it.get("file_size") or 0)
            except (TypeError, ValueError):
                file_size = 0
            items.append({
                "id": tid,
                "source": "lx",
                "lx_source": str(it.get("lx_source") or ""),
                "version": str(it.get("version") or ""),
                "title": str(it.get("title") or it.get("name") or ""),
                "artist": str(it.get("artist") or ""),
                "artists": it.get("artists") if isinstance(it.get("artists"), list) else [],
                "artist_id": str(it.get("artist_id") or ""),
                "album": str(it.get("album") or ""),
                "album_id": str(it.get("album_id") or ""),
                "songmid": str(it.get("songmid") or ""),
                "duration_s": duration_s,
                "ext": str(it.get("ext") or "mp3") or "mp3",
                "cover_url": str(it.get("cover_url") or ""),
                "file_size": file_size,
                "lyric": "",
                "verified": it.get("verified") is True,
            })
        # 显示标签刷新不能占用搜索预算；响应渲染时读取最新映射。
        _schedule_lx_script_map_refresh(client)
        return _SearchItems([it for it in items if is_playable_online_track(it, allow_paywall=True)], partial=bool(data.get("errors")))
    except Exception as e:
        logger.warning("Failed to fetch online search from lxmusic: %s", e)
        return None


# 音质档（从低到高）：旧网易 6 档保留仅用于 quality_order 旧兼容；
# 新统一七档阶梯由 quality_policy 模块维护。
_NETEASE_QUALITY_LADDER = ["standard", "higher", "exhigh", "lossless", "hires", "jymaster"]
_LX_QUALITY_LADDER = ["standard", "high", "lossless"]


def _lx_target_quality(max_quality: str | None = None,
                       quality_override: str | None = None) -> str:
    """统一计算洛雪首档；有明确下载目标时不读取全局播放配置。"""
    target = qp.normalize_quality(
        quality_override if quality_override is not None else effective_play_quality_conf(),
        default=None,
    )
    cap = "standard" if max_quality == "standard" else (
        "exhigh" if max_quality in ("high", "mp3") else None)
    if cap and qp.QUALITY_LEVELS.index(target) > qp.QUALITY_LEVELS.index(cap):
        target = cap
    return target


def _lx_url_cache_key(song_id: str, target: str, purpose: str,
                      generation: int | None, max_quality: str | None) -> object:
    if purpose == "playback" and generation is None and max_quality is None:
        return str(song_id)
    return (str(purpose), str(song_id), str(target),
            _DL_CONFIG_GENERATION if generation is None else int(generation))


def quality_order(ladder: "list[str] | tuple[str, ...]", mode: "str | None", primary: "str | None" = None) -> list[str]:
    """按音质模式排档序（ladder 从低到高）。

    high（默认）：锚定 primary（缺省取最高档）向下逐级，失败逐级降档；
    balanced：取中间档（偶数档取中间偏高），失败先向下再向上；
    smooth：从低到高，优先最省流量的档。
    """
    seq = [q for q in ladder if q]
    if not seq:
        return []
    mode = str(mode or "high").strip().lower()
    if mode == "smooth":
        return list(seq)
    if mode == "balanced":
        mid = len(seq) // 2
        return [seq[mid]] + list(reversed(seq[:mid])) + seq[mid + 1:]
    if primary in seq:
        idx = seq.index(primary)
    else:
        idx = len(seq) - 1
    return [seq[idx]] + list(reversed(seq[:idx]))


# issue IKS5FW：网易取链响应的容器声明（type）与档位（level）→ 扩展名映射。
_NETEASE_MEDIA_TYPE_EXTS = {
    "flac": "flac", "mp3": "mp3", "aac": "aac", "m4a": "m4a", "wav": "wav",
    "ape": "ape", "ogg": "ogg", "opus": "opus",
}


def _ext_from_netease_media(inner: dict) -> "str | None":
    """从网易取链响应行推导实际交付格式（issue IKS5FW）。

    只认权威字段：type 是网易 API 对该直链的容器声明；缺失时按 level 推断
    （无损档 lossless/hires/jymaster 等按 flac 交付，有损档按 mp3）。均缺失
    返回 None，不做请求档位猜测，由 info 启发式/首字节魔数/Content-Type 兜底。
    """
    media_type = str((inner or {}).get("type") or "").strip().lower()
    if media_type in _NETEASE_MEDIA_TYPE_EXTS:
        return _NETEASE_MEDIA_TYPE_EXTS[media_type]
    level = str((inner or {}).get("level") or "").strip().lower()
    if level in ("lossless", "hires", "hr", "jymaster", "sky", "master"):
        return "flac"
    if level in ("standard", "higher", "exhigh", "mp3"):
        return "mp3"
    return None


# issue #116：档位名义码率，只用于按账号 privilege.maxbr 判断该档是否可用；
# 无损及以上无法从码率区分，统一按「高于 320k」对待。
_NETEASE_TIER_NOMINAL_BR = {
    "standard": 128000, "higher": 192000, "exhigh": 320000,
    "lossless": 999000, "hires": 999000, "jymaster": 999000, "sky": 999000,
}
# 与 musicbox_service.netease_ext._QUALITY_SLOTS 同构。/song/{id}/info 返回 weapi
# 原始对象（字段仍是 l/m/h/sq/hr），不能直接复用已映射的搜索行。
_NETEASE_RAW_QUALITY_SLOTS = (
    ("l", "standard", "mp3", 128000),
    ("m", "higher", "mp3", 192000),
    ("h", "exhigh", "mp3", 320000),
    ("sq", "lossless", "flac", 999000),
    ("hr", "hires", "flac", 999000),
)


def _netease_raw_qualities(raw: dict | None) -> dict[str, dict]:
    """weapi 原始详情对象 → 与搜索行同构的 qualities。"""
    out: dict[str, dict] = {}
    src = raw if isinstance(raw, dict) else {}
    for field, tier, ext, nominal_br in _NETEASE_RAW_QUALITY_SLOTS:
        slot = src.get(field)
        if not isinstance(slot, dict) or not slot:
            continue
        try:
            size = int(slot.get("size") or 0)
        except (TypeError, ValueError, OverflowError):
            size = 0
        try:
            br = max(0, int(slot.get("br") or 0))
        except (TypeError, ValueError, OverflowError):
            br = 0
        out[tier] = {"ext": ext, "file_size": max(0, size), "br": br or nominal_br}
    return out


def _netease_delivery_target() -> str:
    """搜索展示用的网易目标档：与下载任务同一套规则（app 跟随播放档）。"""
    target = effective_download_quality_conf()
    if str(target or "").strip().lower() == "app":
        return effective_play_quality_conf()
    return qp.normalize_quality(target, default="lossless")


def _netease_delivery_of(entry: dict) -> tuple[str, int]:
    """把某个档位的元数据投影成 (容器, 字节数)；大小缺失记 0（未知）。"""
    ext = str(entry.get("ext") or "").strip().lower() or "mp3"
    try:
        size = int(entry.get("file_size") or 0)
    except (TypeError, ValueError, OverflowError):
        size = 0
    return ext, max(0, size)


def _netease_catalog_delivery(detail: dict | None,
                              target: str | None = None) -> tuple[str, int] | None:
    """按目标档从曲目各档元数据里挑出「本次会下载的表示」→ (ext, file_size)。

    issue #116：搜索列表此前一律按「曲库有没有 SQ/HR」标 flac，实际下载走
    下载档，无损无权限时还会降成 mp3，于是列表格式和落盘格式对不上。这里改为
    「当前下载配置 + 曲目自身声明的档位」推导，详情面板与搜索列表共用同一判据。

    返回 None 表示这份详情没有任何可用档位声明（旧服务/详情缺字段）：调用方
    必须保留自己原有的启发式，不能凭空把有损曲目标成 flac。搜索阶段不取链，
    账号权益导致的二次降级只有取链才知道，这里不猜；一个可选档都没有时也不按
    名义码率估算字节数。
    """
    tier = qp.normalize_quality(
        target if target is not None else _netease_delivery_target(), default="lossless")
    src = detail if isinstance(detail, dict) else {}
    qualities = src.get("qualities")
    qualities = qualities if isinstance(qualities, dict) else {}
    try:
        maxbr = int(src.get("maxbr") or 0)
    except (TypeError, ValueError, OverflowError):
        maxbr = 0
    usable: dict[str, dict] = {}
    for level, entry in qualities.items():
        if not isinstance(entry, dict) or level not in qp.QUALITY_LEVELS:
            continue
        # 账号对该曲的最高码率低于该档名义码率时，取链必然降级，展示也不能按它算
        if maxbr > 0 and _NETEASE_TIER_NOMINAL_BR.get(level, 0) > maxbr:
            continue
        usable[level] = entry
    if not usable:
        return None
    for level in qp.quality_ladder(tier):
        if level in usable:
            return _netease_delivery_of(usable[level])
    # 只有目标档以上的声明时，不能把升档当作降档，也不能借用高档文件大小。
    return None


async def resolve_lx_url(client: httpx.AsyncClient, song_id: str, fresh: bool = False,
                         meta: "dict | None" = None, max_quality: "str | None" = None,
                         quality_override: str | None = None, purpose: str = "playback",
                         generation: int | None = None) -> "dict | None":
    """洛雪音乐源直链解析，显式下载目标不会读取全局播放档位。"""
    key = str(song_id)
    target_quality = _lx_target_quality(max_quality, quality_override)
    cache_key = _lx_url_cache_key(song_id, target_quality, purpose, generation, max_quality)
    epoch = _LX_RESOLVE_EPOCH
    deadline = time.monotonic() + _lx_url_request_timeout_s()
    # 不同用途与目标档使用独立冷却及钉链，避免下载失败影响播放解析。
    if fresh and _lx_fresh_cooldown_active(cache_key):
        fn_diag(logger, "lx_fresh_cooldown", guid=key[:80])
        return None
    if not fresh:
        pin = _LX_URL_PIN.get(cache_key)
        if pin:
            if time.monotonic() < pin[1]:
                pinned = pin[0]
                pinned_ext = str((pinned or {}).get("ext") or "").lower()
                pinned_tier = str((pinned or {}).get("actual_tier") or (pinned or {}).get("quality") or "").lower()
                is_lossless = pinned_ext in _LOSSLESS_EXTS or pinned_tier in ("lossless", "flac")
                if not (max_quality in ("high", "standard", "mp3") and is_lossless):
                    fn_diag(logger, "lx_pin_hit", guid=key[:80], purpose=purpose)
                    return dict(pinned)
            _LX_URL_PIN.pop(cache_key, None)
    # LX 服务收到一个明确首档后负责向下选择，代理不再执行第二层档位循环。
    qualities = [qp.to_lx_quality(target_quality)]

    extra: dict[str, str] = {}
    if meta:
        duration = meta.get("duration_s") or meta.get("duration") or 0
        try:
            duration = float(duration)
        except (TypeError, ValueError):
            duration = 0
        for k, v in (("title", meta.get("title")), ("artist", meta.get("artist")),
                     ("album", meta.get("album")), ("duration", duration),
                     ("cover", meta.get("cover_url") or meta.get("cover"))):
            if isinstance(v, str):
                v = v.strip()
                if v:
                    extra[k] = v
            elif isinstance(v, (int, float)) and v:
                extra[k] = f"{v:g}"

    for q in qualities:
        try:
            params = {"id": song_id, "quality": q}
            if purpose != "playback" or quality_override is not None:
                params["purpose"] = purpose
            if fresh:
                params["fresh"] = "1"
            if extra:
                params.update(extra)
            r = await client.get(
                "/api/v1/track/url",
                params=params,
                # 略高于 lxmusic 端点总预算（LX_URL_TIMEOUT，默认 15s）：让端点自己
                # 返回 404/502 完成降档缓存，而不是在 proxy 侧掐断后反复重解析
                timeout=_lx_url_request_timeout_s(),
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict) and inner.get("url"):
                        tier = str(inner.get("actual_tier") or inner.get("quality") or "").lower()
                        ext = str(inner.get("ext") or "").lower()
                        if max_quality in ("high", "standard", "mp3") and (tier in ("lossless", "flac") or ext in _LOSSLESS_EXTS):
                            continue
                        if epoch != _LX_RESOLVE_EPOCH or time.monotonic() >= deadline:
                            return None
                        _lx_url_pin_store(cache_key, inner)
                        return dict(inner)
        except Exception as e:
            logger.warning("resolve_lx_url error for %s (quality=%s): %s", song_id, q, e)
    return None


# issue #75: cancelled mobile HEAD/GET windows must not restart cold LX resolution.
_LX_URL_INFLIGHT: dict[tuple, asyncio.Task] = {}
_LX_URL_PREFETCH: set[asyncio.Task] = set()
_LX_CONFIG_SIG: tuple | None = None
_LX_RESOLVE_EPOCH = 0


def _cancel_lx_resolutions() -> list[asyncio.Task]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Synchronous configuration validation has no tasks owned by its thread.
        return []
    tasks = set(_LX_URL_PREFETCH) | set(_LX_URL_INFLIGHT.values())
    ours = [task for task in tasks if task.get_loop() is loop]
    for key, task in list(_LX_URL_INFLIGHT.items()):
        if task in ours:
            _LX_URL_INFLIGHT.pop(key, None)
    _LX_URL_PREFETCH.difference_update(ours)
    for task in ours:
        if not task.done():
            task.cancel()
    return ours


def _sync_lx_config_epoch() -> None:
    global _LX_CONFIG_SIG, _LX_RESOLVE_EPOCH
    signature = tuple(str(CONF.get(key)) for key in (
        "lx_enabled", "lx_quality", "play_quality", "quality_mode", "lx_sources", "lx_source_url", "lx_source_list"))
    if signature == _LX_CONFIG_SIG:
        return
    previous, _LX_CONFIG_SIG = _LX_CONFIG_SIG, signature
    if previous is not None:
        _LX_RESOLVE_EPOCH += 1
        _LX_URL_PIN.clear()
        _LX_FRESH_COOLDOWN.clear()
        for task in _cancel_lx_resolutions():
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())


async def resolve_lx_url_shared(client: httpx.AsyncClient, song_id: str, fresh: bool = False,
                                meta: dict | None = None, max_quality: str | None = None,
                                quality_override: str | None = None, purpose: str = "playback",
                                generation: int | None = None) -> dict | None:
    _sync_lx_config_epoch()
    loop = asyncio.get_running_loop()
    epoch = _LX_RESOLVE_EPOCH
    target = _lx_target_quality(max_quality, quality_override)
    context_generation = generation if generation is not None else (
        _DL_CONFIG_GENERATION if purpose != "playback" else None)
    key = (loop, str(song_id), str(purpose), target, context_generation,
           max_quality or "", epoch, bool(fresh))
    task = _LX_URL_INFLIGHT.get(key)
    if task is None or task.done():
        if sum(not task.done() for task in _LX_URL_INFLIGHT.values()) >= 16:
            return None

        async def resolve():
            try:
                result = await asyncio.wait_for(
                    resolve_lx_url(
                        client, song_id, fresh=fresh, meta=meta, max_quality=max_quality,
                        quality_override=quality_override, purpose=purpose,
                        generation=context_generation,
                    ),
                    _lx_stream_startup_timeout_s())
            except TimeoutError:
                return None
            return result if epoch == _LX_RESOLVE_EPOCH else None

        task = asyncio.create_task(resolve())
        _LX_URL_INFLIGHT[key] = task

        def finish(done):
            if _LX_URL_INFLIGHT.get(key) is done:
                _LX_URL_INFLIGHT.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
    return await asyncio.shield(task)


def _prefetch_lx(request: Request, guid: str) -> None:
    if not _source_enabled(guid) or find_cache_file(guid):
        return
    _sync_lx_config_epoch()
    song_id = song_id_from_online_guid(guid)
    max_quality = "high" if _lossless_is_blacklisted(guid) else None
    target = _lx_target_quality(max_quality)
    cache_key = _lx_url_cache_key(song_id, target, "playback", None, max_quality)
    pin = _LX_URL_PIN.get(cache_key)
    if pin and time.monotonic() < pin[1]:
        pinned = pin[0] or {}
        if not max_quality or (str(pinned.get("ext") or "").lower() not in _LOSSLESS_EXTS
                               and str(pinned.get("actual_tier") or "").lower() != "lossless"):
            return
    if _lx_fresh_cooldown_active(cache_key):
        return
    key = (asyncio.get_running_loop(), song_id, "playback", target, None,
           max_quality or "", _LX_RESOLVE_EPOCH, False)
    if key in _LX_URL_INFLIGHT or len(_LX_URL_PREFETCH) >= 2 or len(_LX_URL_INFLIGHT) >= 16:
        return

    async def warm():
        await resolve_lx_url_shared(get_lx_client(request.app), song_id,
                                    meta=_online_meta_for_request(request, guid), max_quality=max_quality)

    task = asyncio.create_task(warm())
    _LX_URL_PREFETCH.add(task)

    def finish(done):
        _LX_URL_PREFETCH.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finish)


# 洛雪直链钉住（2.8.0j）：与网易钉链同构。窗口型播放内核按 1MB 窗口续拉，
# 每个窗口各自重解析；lxmusic 虽有 600s 成功缓存 + 到期探活续期，但缓存边界
# 后旧链失效重解析时，同曲可能换 rendition（实测同曲 lossless 档可从 320k MP3
# 换成 48k AAC，字节布局完全不同），带偏移的续拉即错位断流，表象仍为"播到
# 一半跳歌"。有效期内钉住同一条解析结果，取流/续传/转码各调用点自动一致。
_LX_URL_PIN: "dict[object, tuple[dict, float]]" = {}
_LX_URL_PIN_MAX = 1024
# 与 lxmusic LX_URL_CACHE_TTL 默认值对齐：钉链到期时 lxmusic 缓存同样到期，
# 由其探活续期保持同链或重解析，proxy 侧不自行强制 fresh
_LX_URL_PIN_TTL_S = 600.0


def _lx_url_pin_valid(song_id: str) -> bool:
    pin = _LX_URL_PIN.get(str(song_id))
    return bool(pin and time.monotonic() < pin[1])


def _lx_url_pin_drop(song_id: object, reason: str = "") -> None:
    """直链打不开/首字节失败即弃对应用途的钉链。"""
    dropped = _LX_URL_PIN.pop(song_id, None)
    if dropped and reason:
        fn_diag(logger, "lx_pin_drop", guid=str(song_id)[:80], reason=reason)


def _lx_url_pin_store(song_id: object, resolved: dict) -> None:
    """写入钉链并做容量治理：先清已过期项，仍满则淘汰最早过期者。"""
    if not CONF.get("lx_enabled", True):
        return
    now = time.monotonic()
    if len(_LX_URL_PIN) >= _LX_URL_PIN_MAX:
        for k in [k for k, v in _LX_URL_PIN.items() if v[1] <= now]:
            _LX_URL_PIN.pop(k, None)
        if len(_LX_URL_PIN) >= _LX_URL_PIN_MAX:
            oldest = min(_LX_URL_PIN, key=lambda k: _LX_URL_PIN[k][1])
            _LX_URL_PIN.pop(oldest, None)
    remaining = min(_LX_URL_PIN_TTL_S, max(0.0, float(resolved.get("reuse_for_s", _LX_URL_PIN_TTL_S))))
    _LX_URL_PIN[song_id] = (resolved, now + remaining)


# issue #54：UA 敏感 CDN（如酷我）按 User-Agent 放行/拒绝——lxmusic 探活统一用
# Chrome PC UA 验链，实际取流必须带同一 UA，否则探活通过、播放 403。与
# lxmusic-service 的 UA_PC 保持一致；旧版解析结果 headers 可能为空，统一兜底。
_LX_MEDIA_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")


def _lx_media_headers(resolved: "dict | None") -> dict[str, str]:
    """洛雪直链取流请求头：白名单透传解析结果 Referer/UA 并兜底探活同款 UA。

    出流/后台整轨下载/断点续传/转码各调用点共用，保证与探活一致的请求上下文。"""
    headers: dict[str, str] = {}
    for key, value in ((resolved or {}).get("headers") or {}).items():
        if key.lower() in ("referer", "user-agent"):
            headers[key] = str(value)
    headers.setdefault("User-Agent", _LX_MEDIA_UA)
    return headers


# issue #56：播放/转码/下载统一 Chrome PC UA，减少默认 httpx UA 的
# CDN 兼容性风险；报告者首播跳歌是否涉及 UA 仍需实机日志确认。
_MEDIA_UA_PC = _LX_MEDIA_UA


# issue #54：fresh 强制刷新冷却。UA 敏感 CDN 拒掉的实际播放会被重试路径当作
# 直链失效反复 fresh 重解析，而 lxmusic 端 fresh 不与其成功缓存合并，每次都
# 真实出网消耗解析额度。同曲 fresh 冷却窗内快速失败，额度消耗有界化；
# 非 fresh 路径（钉链/成功缓存）不受影响，网络抖动恢复后照常播出。
_LX_FRESH_COOLDOWN: "dict[object, float]" = {}
_LX_FRESH_COOLDOWN_S = 60.0
_LX_FRESH_COOLDOWN_MAX = 1024


def _lx_fresh_cooldown_mark(song_id: object) -> None:
    """fresh 取到的直链仍打不开时标记冷却：额度有限，冷却窗内不再重复重解析。"""
    now = time.monotonic()
    if len(_LX_FRESH_COOLDOWN) >= _LX_FRESH_COOLDOWN_MAX:
        for k in [k for k, v in _LX_FRESH_COOLDOWN.items() if v <= now]:
            _LX_FRESH_COOLDOWN.pop(k, None)
        if len(_LX_FRESH_COOLDOWN) >= _LX_FRESH_COOLDOWN_MAX:
            oldest = min(_LX_FRESH_COOLDOWN, key=lambda k: _LX_FRESH_COOLDOWN[k])
            _LX_FRESH_COOLDOWN.pop(oldest, None)
    _LX_FRESH_COOLDOWN[song_id] = now + _LX_FRESH_COOLDOWN_S


def _lx_fresh_cooldown_active(song_id: object) -> bool:
    until = _LX_FRESH_COOLDOWN.get(song_id)
    if until is None:
        return False
    if time.monotonic() >= until:
        _LX_FRESH_COOLDOWN.pop(song_id, None)
        return False
    return True


# --- 在线曲目元数据 LRU（issue #49）----------------------------------------
# 搜索会话（_SEARCH_CACHE）只覆盖"搜索结果点播"；热门/每日推荐歌单、收藏、
# 播放历史没有搜索会话，重启后洛雪曲目在 lxmusic 侧 songInfo 反查全冷时只能
# 合成"未知曲目/未知歌手"，关键词型源脚本按歌名歌手取链必然解析失败。App 点播
# 前必先拉列表，所有批量下发在线曲目的出口把标题/歌手登记进本 LRU，播放与
# 转码取流时随解析请求透传，兜底合成拿到真实标签。
_ONLINE_META_MAX = 2048
_ONLINE_META: "OrderedDict[str, dict]" = OrderedDict()
_ONLINE_META_UNKNOWN_TITLES = {"未知曲目", "未知歌曲", "未知音乐"}


def _online_meta_worthy(guid: str, title: str, artist: str) -> bool:
    return bool(
        guid.startswith("online:")
        and str(title or "").strip()
        and str(title).strip() not in _ONLINE_META_UNKNOWN_TITLES
    )


def register_online_meta(items) -> int:
    """批量登记下发条目的 guid→元数据（返回新增数）；非在线/无标题条目跳过。

    条目可能是统一 item（album 为字符串）也可能是 track/favorite VO（album 为
    对象），统一走 _tag_fields 提取；VO 的 duration 字段是毫秒，仅在没有
    duration_s 时换算兜底。"""
    added = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        guid = str(it.get("guid") or "")
        if not is_online_guid(guid):
            guid = online_guid_from_item(it)
        title, artist, album = _tag_fields(it)
        if not _online_meta_worthy(guid, title, artist):
            continue
        duration_s = it.get("duration_s")
        if not duration_s:
            ms = it.get("duration")
            if isinstance(ms, (int, float)) and ms > 1000:
                duration_s = ms / 1000.0
        register_online_meta_one(guid, title, artist, album, duration_s,
                                 it.get("cover_url") or it.get("coverUrl") or it.get("coverURL"),
                                 media=it)
        if not it.get("artist") and isinstance(it.get("artists"), list):
            names = [_person_name(value) for value in it["artists"]]
            _ONLINE_META[guid]["match_artist"] = "\x1f".join(name for name in names if name)
        added += 1
    return added


def register_online_meta_one(guid: str, title: str, artist: str, album: str = "",
                             duration_s=None, cover: str = "", *, media: dict | None = None) -> None:
    try:
        duration = float(duration_s or 0)
    except (TypeError, ValueError):
        duration = 0
    previous = _ONLINE_META.pop(guid, {})  # move-to-end 语义
    _ONLINE_META[guid] = {
        **_online_media_fields(previous),
        **_online_media_fields(media or {}),
        "title": str(title).strip(),
        "artist": str(artist).strip(),
        "album": str(album or "").strip(),
        "duration_s": duration,
        "cover_url": str(cover or "").strip(),
    }
    while len(_ONLINE_META) > _ONLINE_META_MAX:
        _ONLINE_META.popitem(last=False)
    # 本地优先匹配按 guid 失效：登记新元数据后立即重查曲库（新入库歌曲可见）
    localmatch.invalidate(guid)


def _online_meta_get(guid: str) -> "dict | None":
    meta = _ONLINE_META.get(str(guid))
    if meta is None:
        return None
    _ONLINE_META.move_to_end(str(guid))
    return dict(meta)


def _online_media_fields(item: dict) -> dict:
    spec = item.get("audio_spec") or item.get("audioSpec")
    spec = spec if isinstance(spec, dict) else {}
    result = {}
    ext = item.get("ext") or item.get("format")
    if ext:
        result["ext"] = str(ext).lower().lstrip(".")
    size = item.get("file_size") or spec.get("size")
    if size:
        result["file_size"] = size
    if spec:
        result["audio_spec"] = dict(spec)
    return result


def _selected_media_metadata(data: dict | None, selected: dict | None) -> dict:
    result = dict(data or {})
    if selected and selected.get("ext"):
        # Catalog specs describe available files, not this selected stream.
        result.pop("audio_spec", None)
        result.pop("file_size", None)
        result.update(_online_media_fields(selected))
        result.setdefault("audio_spec", {})
    return result


def _online_meta_for_request(request: Request, guid: str) -> "dict | None":
    """播放元数据兜底链：内存搜索会话在前（数据最新），LRU 在后（覆盖无会话场景）。"""
    retained, _entry = _retained_track(request, guid)
    if retained is not None:
        title, artist, album = _tag_fields(retained)
        if _online_meta_worthy(str(guid), title, artist):
            return {
                **_online_media_fields(_online_meta_get(guid) or {}),
                **_online_media_fields(retained),
                "title": title, "artist": artist, "album": album,
                "match_artist": ("\x1f".join(_person_name(value) for value in retained["artists"]
                                             if _person_name(value))
                                 if not retained.get("artist") and isinstance(retained.get("artists"), list)
                                 else artist),
                "duration_s": retained.get("duration_s") or 0,
                "cover_url": str(retained.get("cover_url") or ""),
            }
    return _online_meta_get(guid)


# 网易直链钉住（2.8.0）：song_id -> (url, 过期时刻单调钟)。窗口型播放内核
# seek/暂停续播、后台整轨、断点续传、转码会各自重新解析；musicbox 对取链结果
# 缓存 600s，缓存边界后重解析可能因音质阶梯降档拿到不同 rendition——新旧文件
# 字节布局不同，带偏移的续拉会 416/错位断流，表象即"播到一半跳歌"。同一首歌
# 在直链有效期内钉住同一条 CDN URL，全部调用点自动一致。
# 第三位 meta（issue IKS5FW）：{"ext","type","level"} 为取链实际交付格式，
# 供取流/直连路径决定扩展名（网易 CDN 会把 flac 错报 audio/mpeg）；
# 旧代码/测试注入的二元组仍按"无 meta"兼容。
_NETEASE_URL_PIN: "dict[str, tuple[str, float, dict]]" = {}
# 钉链表容量上限：过期是惰性清理（同 key 再查才剔），必须配硬顶防进程
# 生命周期内无限增长（与洛雪取链缓存同思路）
_NETEASE_URL_PIN_MAX = 1024
_NETEASE_URL_INFLIGHT: dict = {}
_NETEASE_URL_BUDGET_S = 30.0
_NETEASE_URL_TIMEOUT_S = 13.0
_NETEASE_URL_CONFIG = None
_NETEASE_PREFETCH: set = set()
_NETEASE_PREHEATED_PINS: dict = {}
# App 下载使用独立解析缓存，身份包含用途、目标档与 prepare 时捕获的配置代号。
_NETEASE_DOWNLOAD_CACHE: dict[tuple, tuple[dict, float]] = {}
_NETEASE_DOWNLOAD_INFLIGHT: dict[tuple, asyncio.Task] = {}
_NETEASE_DOWNLOAD_FAILED: dict[tuple, float] = {}
_NETEASE_DOWNLOAD_FAIL_TTL_S = 5.0


def _netease_quality_evidence(payload: dict) -> str:
    """只从服务端明确返回的音质字段取证；缺少证据时保留 unknown。"""
    # LX响应quality是请求档，不是实际档；明确unknown不能回退到请求标签。
    actual_fields = ("actual_quality", "actual_tier")
    fields = actual_fields if any(field in payload for field in actual_fields) else ("level",)
    for field in fields:
        value = payload.get(field)
        if value:
            try:
                return qp.normalize_quality(value, default=None)
            except ValueError:
                continue
    for field in ("bitrate", "br", "kbps"):
        value = payload.get(field)
        try:
            bitrate = float(value or 0)
        except (TypeError, ValueError):
            continue
        if bitrate >= 1000:
            bitrate /= 1000
        if bitrate > 0:
            if bitrate <= 160:
                return "standard"
            if bitrate <= 240:
                return "higher"
            if bitrate <= 400:
                return "exhigh"
    return "unknown"


def _netease_download_cache_key(song_id: str, quality: str, purpose: str,
                                generation: int) -> tuple:
    return (str(purpose), str(song_id), str(quality), int(generation))


def _netease_download_cache_drop(song_id: str, quality: str, purpose: str,
                                 generation: int, reason: str) -> None:
    """只失效发生错误的下载用途和目标档 URL，并短暂抑制相同失败重试。"""
    key = _netease_download_cache_key(song_id, quality, purpose, generation)
    _NETEASE_DOWNLOAD_CACHE.pop(key, None)
    _NETEASE_DOWNLOAD_FAILED[key] = time.monotonic()
    if len(_NETEASE_DOWNLOAD_FAILED) > _NETEASE_URL_PIN_MAX:
        cutoff = time.monotonic() - _NETEASE_DOWNLOAD_FAIL_TTL_S
        for failed_key, failed_at in list(_NETEASE_DOWNLOAD_FAILED.items()):
            if failed_at < cutoff:
                _NETEASE_DOWNLOAD_FAILED.pop(failed_key, None)
        if len(_NETEASE_DOWNLOAD_FAILED) > _NETEASE_URL_PIN_MAX:
            oldest = min(_NETEASE_DOWNLOAD_FAILED, key=_NETEASE_DOWNLOAD_FAILED.get)
            _NETEASE_DOWNLOAD_FAILED.pop(oldest, None)
    fn_diag(logger, "netease_download_cache_drop", song_id=str(song_id),
            quality=quality, purpose=purpose, generation=generation, reason=reason)


def _netease_url_pin_drop(song_id: str, reason: str = "invalid_response") -> None:
    key = str(song_id)
    pin = _NETEASE_URL_PIN.get(key)
    if pin:
        # 保留有界的失效标记，让后台普通调用也旁路旧成功缓存；不是负缓存。
        # meta 随失效标记保留：URL 虽已不可信，格式判定仍可复用（同 rendition）。
        _NETEASE_URL_PIN[key] = (pin[0], 0.0, pin[2] if len(pin) > 2 else {})
        _NETEASE_PREHEATED_PINS.pop(key, None)
        fn_diag(logger, "netease_pin_invalid", song_id=key, reason=reason)


def _netease_url_pin_store(song_id: str, url: str, ttl: float, meta: "dict | None" = None) -> None:
    """写入钉链并做容量治理：先清已过期项，仍满则淘汰最早过期者。"""
    now = time.monotonic()
    if len(_NETEASE_URL_PIN) >= _NETEASE_URL_PIN_MAX:
        for k in [k for k, v in _NETEASE_URL_PIN.items() if v[1] <= now]:
            _NETEASE_URL_PIN.pop(k, None)
            _NETEASE_PREHEATED_PINS.pop(k, None)
        if len(_NETEASE_URL_PIN) >= _NETEASE_URL_PIN_MAX:
            oldest = min(_NETEASE_URL_PIN, key=lambda k: _NETEASE_URL_PIN[k][1])
            _NETEASE_URL_PIN.pop(oldest, None)
            _NETEASE_PREHEATED_PINS.pop(oldest, None)
    _NETEASE_URL_PIN[str(song_id)] = (url, now + ttl, dict(meta or {}))


def _netease_pin_media(song_id: str) -> dict:
    """读取网易钉链携带的实际交付格式元数据（issue IKS5FW）。

    兼容旧形态/测试注入的二元组：无 meta 时返回空 dict，调用方回落旧链路。
    """
    pin = _NETEASE_URL_PIN.get(str(song_id))
    if not pin or len(pin) < 3:
        return {}
    meta = pin[2]
    return meta if isinstance(meta, dict) else {}


def _sync_netease_quality() -> None:
    global _NETEASE_URL_CONFIG
    # 新七档配置也参与预热失效；活动播放钉链继续保留，避免破坏 Range 续传。
    config = (CONF.get("netease_quality"), CONF.get("quality_mode"), CONF.get("play_quality"))
    if _NETEASE_URL_CONFIG != config:
        if _NETEASE_URL_CONFIG is not None:
            _cancel_netease_resolutions()
            for song_id, pin in _NETEASE_PREHEATED_PINS.items():
                if _NETEASE_URL_PIN.get(song_id) is pin:
                    _NETEASE_URL_PIN.pop(song_id, None)
            _NETEASE_PREHEATED_PINS.clear()
        _NETEASE_URL_CONFIG = config


async def resolve_netease_url(client: httpx.AsyncClient, song_id: str, refresh: bool = False,
                              prefetch: bool = False, max_quality: str | None = None) -> str | None:
    _sync_netease_quality()
    key = str(song_id)
    if not prefetch:
        _NETEASE_PREHEATED_PINS.pop(key, None)
    gate_key = (asyncio.get_running_loop(), f"{key}:{max_quality or ''}")
    task = _NETEASE_URL_INFLIGHT.get(gate_key)
    if task is not None and not task.done():
        started = time.monotonic()
        result = await asyncio.shield(task)
        if not prefetch:
            _NETEASE_PREHEATED_PINS.pop(key, None)
        fn_diag(logger, "netease_resolve_wait", song_id=key, ms=int((time.monotonic()-started)*1000))
        return result
    observed_pin = _NETEASE_URL_PIN.get(key)
    if not refresh and observed_pin and time.monotonic() < observed_pin[1] and not max_quality:
        fn_diag(logger, "netease_pin_hit", song_id=key)
        return observed_pin[0]
    fresh = refresh or observed_pin is not None or bool(max_quality)

    async def resolve():
        try:
            result = await asyncio.wait_for(
                _resolve_netease_url_uncached(client, key, fresh, max_quality=max_quality), _NETEASE_URL_BUDGET_S)
            if result and prefetch:
                pin = _NETEASE_URL_PIN.get(key)
                if pin:
                    _NETEASE_PREHEATED_PINS[key] = pin
            return result
        except asyncio.TimeoutError:
            fn_diag(logger, "netease_resolve_timeout", song_id=key)
            return None

    task = asyncio.create_task(resolve())
    _NETEASE_URL_INFLIGHT[gate_key] = task

    def finish(done):
        if _NETEASE_URL_INFLIGHT.get(gate_key) is done:
            _NETEASE_URL_INFLIGHT.pop(gate_key, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finish)
    return await asyncio.shield(task)


async def _resolve_netease_download_media(client: httpx.AsyncClient, song_id: str, quality: str,
                                          *, purpose: str = "download",
                                          generation: int | None = None) -> dict | None:
    """按 prepare 快照解析网易下载媒体，缓存身份隔离用途、目标档与配置代号。"""
    target = qp.normalize_quality(quality, default=None)
    context_generation = _DL_CONFIG_GENERATION if generation is None else int(generation)
    cache_key = _netease_download_cache_key(song_id, target, purpose, context_generation)
    now = time.monotonic()
    cached = _NETEASE_DOWNLOAD_CACHE.get(cache_key)
    if cached and cached[1] > now:
        return dict(cached[0])
    _NETEASE_DOWNLOAD_CACHE.pop(cache_key, None)
    failed_at = _NETEASE_DOWNLOAD_FAILED.get(cache_key)
    if failed_at is not None and now - failed_at < _NETEASE_DOWNLOAD_FAIL_TTL_S:
        return None

    task = _NETEASE_DOWNLOAD_INFLIGHT.get(cache_key)
    if task is None or task.done():
        if sum(not item.done() for item in _NETEASE_DOWNLOAD_INFLIGHT.values()) >= 16:
            return None

        async def resolve() -> dict | None:
            try:
                result = await asyncio.wait_for(
                    _resolve_netease_url_uncached(
                        client, str(song_id), False, quality_override=target,
                        purpose=purpose, generation=context_generation, return_details=True,
                    ), _NETEASE_URL_BUDGET_S,
                )
            except asyncio.TimeoutError:
                result = None
            if result:
                ttl = max(0.0, float(result.get("reuse_for_s", 300.0)))
                if len(_NETEASE_DOWNLOAD_CACHE) >= _NETEASE_URL_PIN_MAX:
                    oldest = min(_NETEASE_DOWNLOAD_CACHE, key=lambda key: _NETEASE_DOWNLOAD_CACHE[key][1])
                    _NETEASE_DOWNLOAD_CACHE.pop(oldest, None)
                # 旧代任务只写旧代键，新配置不会读取或覆盖这条结果。
                _NETEASE_DOWNLOAD_CACHE[cache_key] = (dict(result), time.monotonic() + ttl)
                _NETEASE_DOWNLOAD_FAILED.pop(cache_key, None)
            else:
                _NETEASE_DOWNLOAD_FAILED[cache_key] = time.monotonic()
            return result

        task = asyncio.create_task(resolve())
        _NETEASE_DOWNLOAD_INFLIGHT[cache_key] = task

        def finish(done):
            if _NETEASE_DOWNLOAD_INFLIGHT.get(cache_key) is done:
                _NETEASE_DOWNLOAD_INFLIGHT.pop(cache_key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finish)
    return await asyncio.shield(task)


def _cancel_netease_resolutions() -> list:
    tasks = list(_NETEASE_URL_INFLIGHT.values()) + list(_NETEASE_PREFETCH)
    for task in tasks:
        if not task.done() and not task.get_loop().is_closed():
            task.get_loop().call_soon_threadsafe(task.cancel)
    _NETEASE_URL_INFLIGHT.clear()
    _NETEASE_PREFETCH.clear()
    return tasks


def _prefetch_netease(request: Request, guid: str) -> None:
    _sync_netease_quality()
    if source_from_online_guid(guid) != "netease" or not _source_enabled(guid) or find_cache_file(guid):
        return
    song_id = song_id_from_online_guid(guid).split(":")[-1]
    pin = _NETEASE_URL_PIN.get(song_id)
    if pin and pin[1] > time.monotonic():
        return
    if (asyncio.get_running_loop(), song_id) in _NETEASE_URL_INFLIGHT:
        return
    if len(_NETEASE_PREFETCH) >= 2 or len(_NETEASE_URL_INFLIGHT) >= 16:
        return
    async def warm():
        # 调度后可能有实际播放抢先登记，启动前再核对登记上限。
        if len(_NETEASE_URL_INFLIGHT) >= 16:
            return
        await resolve_netease_url(get_netease_client(request.app), song_id, prefetch=True)

    task = asyncio.create_task(warm())
    _NETEASE_PREFETCH.add(task)

    def finish(done):
        _NETEASE_PREFETCH.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finish)
    fn_diag(logger, "netease_prefetch", guid=guid)


async def _resolve_netease_url_uncached(client: httpx.AsyncClient, song_id: str, fresh: bool,
                                        max_quality: str | None = None,
                                        quality_override: str | None = None,
                                        purpose: str = "playback",
                                        generation: int | None = None,
                                        return_details: bool = False) -> str | dict | None:
    key = str(song_id)
    # 新旧配置都先归一为一个目标，再使用同一严格向下阶梯；不能恢复旧版回升路径。
    target = (qp.normalize_quality(quality_override, default=None)
              if quality_override is not None else effective_play_quality_conf())
    if max_quality is not None:
        try:
            cap = qp.normalize_quality(max_quality, default=None)
        except ValueError:
            cap = None
        if cap is not None and qp.QUALITY_LEVELS.index(cap) < qp.QUALITY_LEVELS.index(target):
            target = cap
    qualities = qp.quality_ladder(target)

    mode = CONF.get("quality_mode")
    primary = str(CONF.get("netease_quality") or "lossless").strip()
    configured_play_q = CONF.get("play_quality")
    for q in qualities:
        started = time.monotonic()
        try:
            params = {"quality": q}
            if quality_override is not None or purpose != "playback":
                params["purpose"] = purpose
                if generation is not None:
                    params["generation"] = str(generation)
            if fresh:
                # 仅明确刷新、过期/失效钉链旁路；普通冷请求保留 musicbox 负缓存。
                params["fresh"] = "1"
            r = await asyncio.wait_for(
                client.get(f"/api/v1/song/{song_id}/url", params=params, timeout=_NETEASE_URL_TIMEOUT_S),
                _NETEASE_URL_TIMEOUT_S)
            if r.status_code != 200:
                fn_diag(logger, "netease_resolve_error", song_id=key, quality=q, status=r.status_code)
                return None
            if r.status_code == 200:
                data = r.json()
                if not isinstance(data, dict) or data.get("ok") is False or not isinstance(data.get("data"), dict):
                    return None
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict):
                        code = inner.get("code")
                        url = inner.get("url")
                        if code not in (200, 404):
                            return None
                        if code == 200 and url:
                            url = str(url)
                            if not url.startswith(("http://", "https://")):
                                return None
                            if quality_override is None:
                                if configured_play_q is not None:
                                    if CONF.get("play_quality") != configured_play_q:
                                        return None
                                elif (str(CONF.get("netease_quality") or "lossless").strip(), CONF.get("quality_mode")) != (primary, mode):
                                    return None
                            # TTL 以服务端 expi（秒）为准，预留 60s 网络余量；上限 30min，
                            # 无 expi 时保守 5min。未返回实际档位时只记录 unknown。
                            try:
                                expi = float(inner.get("expi") or 0)
                            except (TypeError, ValueError):
                                expi = 0.0
                            ttl = min(max(expi - 60.0, 1.0), 1800.0) if expi > 0 else 300.0
                            if inner.get("reuse_for_s") is not None:
                                ttl = min(ttl, max(0.0, float(inner["reuse_for_s"])))
                            # issue IKS5FW：随钉链/解析详情携带实际交付格式（type/level
                            # 权威）——网易 CDN 会把 flac 错报为 audio/mpeg，Content-Type
                            # 不可作判据；网易行无 ext 字段，由 type/level 推导，缺失时
                            # 回落旧 ext 字段，仍无则交由既有兜底链（info/魔数/CT）。
                            media_meta = {
                                "ext": _ext_from_netease_media(inner),
                                "type": str(inner.get("type") or ""),
                                "level": str(inner.get("level") or ""),
                            }
                            result = {
                                "url": url,
                                "ext": str(media_meta["ext"] or inner.get("ext") or "").lower(),
                                "actual_quality": _netease_quality_evidence(inner),
                                "requested_quality": q, "reuse_for_s": ttl,
                            }
                            if quality_override is None and purpose == "playback":
                                _netease_url_pin_store(key, url, ttl, media_meta)
                            fn_diag(logger, "netease_resolved", song_id=key, quality=q,
                                    ext=media_meta["ext"] or "?", media_type=media_meta["type"] or "?",
                                    ms=int((time.monotonic()-started)*1000), fresh=fresh, purpose=purpose)
                            return result if return_details else url
        except Exception as e:
            fn_diag(logger, "netease_resolve_error", song_id=key, quality=q, reason=type(e).__name__)
            return None
        fn_diag(logger, "netease_quality_unavailable", song_id=key, quality=q,
                ms=int((time.monotonic()-started)*1000))
    if quality_override is None and purpose == "playback":
        _NETEASE_URL_PIN.pop(key, None)
    return None


def ensure_search_list(upstream_json: dict) -> list:
    """保证 data.list 存在，本地 0 条时仍能追加在线条目。"""
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        data = {}
        upstream_json["data"] = data
    target = get_by_path(upstream_json, CONF["search_list_path"])
    if isinstance(target, list):
        return target
    for key in ("list", "items", "tracks", "records"):
        if isinstance(data.get(key), list):
            if key != "list":
                data["list"] = data[key]
            return data["list"]
    data["list"] = []
    if "total" not in data:
        data["total"] = 0
    return data["list"]


def merge_online_tracks(
    upstream_json: dict,
    online_data: list[dict] | dict | None,
    page: int = 1,
    size: int = 50,
    selected: bool = False,
) -> dict:
    target_list = ensure_search_list(upstream_json)
    if not online_data:
        return upstream_json

    if isinstance(online_data, dict):
        raw_items = online_data.get("items", [])
    elif isinstance(online_data, list):
        raw_items = online_data
    else:
        raw_items = []

    if not raw_items:
        return upstream_json

    existing_keys = set()
    for item in target_list:
        t = title_from_track(item)
        a = artist_from_track(item)
        if t and a:
            existing_keys.add((t, a))

    online_limit = CONF["online_limit"]
    if not selected:
        start = 0 if page == 1 else online_limit + (page - 2) * size
        raw_page = raw_items[start:start + (online_limit if page == 1 else size)]
    else:
        raw_page = raw_items
    filtered_online = []
    for online_item in raw_page:
        if not is_playable_online_track(online_item, require_id=True):
            continue
        ot = str(online_item.get("title") or online_item.get("name") or "").strip().lower()
        oa = str(online_item.get("artist") or "").strip().lower()
        if ot and oa and (ot, oa) in existing_keys:
            continue
        filtered_online.append(online_item)

    page_online = filtered_online

    show_source = bool(CONF.get("search_show_source", True))
    for it in page_online:
        # 搜索结果在线条目按配置决定是否加来源标记；merge_online_tracks 仅被 search_track 调用
        target_list.append(build_online_track(it, mark_source=show_source))

    parts = CONF["search_list_path"].split(".")
    parent = upstream_json
    for p in parts[:-1]:
        if isinstance(parent, dict) and p in parent:
            parent = parent[p]
    if isinstance(parent, dict):
        orig_total = parent.get("total")
        if not isinstance(orig_total, int):
            orig_total = len(target_list) - len(page_online)
        parent["total"] = orig_total + sum(1 for item in raw_items if is_playable_online_track(item, require_id=True) and (title_from_track(item), artist_from_track(item)) not in existing_keys)

    return upstream_json


_FAKE_GUID_REVERSE: dict[str, str] = {}
_REGISTRY_WARMED = False
_ONLINE_ID_RE = re.compile(r"online:[A-Za-z0-9_:\-]+")


def fake_official_guid(real_guid: str) -> str:
    """在线 guid 确定性映射为官方 32-hex 形态。

    官方 App 会按 id 格式过滤条目（非 32-hex 的 online: 前缀 id 整条被丢弃，
    症状为收藏/播放历史列表空白或条目消失），且要求收藏/播放回读的 guid 与
    客户端自身持有的一致，因此所有下发的在线 id 必须统一伪装成官方形态。
    """
    fake = hashlib.md5(f"fnmusic-ext::{real_guid}".encode()).hexdigest()
    _FAKE_GUID_REVERSE.setdefault(fake, real_guid)
    return fake


# 专辑伪装 guid 登记表（issue #22）：fake 32-hex → 专辑元信息。
# 与 _FAKE_GUID_REVERSE 同生命周期（内存 + ensure_registry_warm 磁盘重建）；
# /search/album 的在线专辑锚点额外落盘持久化（这类锚点不存在于任何快照存储，
# 重启后 warm 重建不到，见 _persist_album_registry/_load_album_registry_persisted）。
_FAKE_ALBUM_REGISTRY: dict[str, dict] = {}
_ALBUM_REGISTRY_PATH = (
    os.environ.get("FNMUSIC_ALBUM_REGISTRY", "").strip()
    or os.path.join(_HOME, "album_registry.json")
)
_ALBUM_REGISTRY_PERSIST_MAX = 256
_ALBUM_REGISTRY_TTL_S = 14 * 86400
_ALBUM_PERSIST_MIN_INTERVAL_S = 5.0
_ALBUM_PERSIST_LAST = 0.0

# 歌手伪装 guid 登记表（issue #141）：fake 32-hex → 音源/平台/原生歌手 ID。
# 搜索结果与单曲 artists[].guid 共用这张表；单曲入口在缺少原生 ID 时以
# pending 条目登记，点击详情时再用同平台专辑曲目核验身份，绝不按名字猜 ID。
_FAKE_ARTIST_REGISTRY: dict[str, dict] = {}
_ARTIST_REGISTRY_MAX = 4096
_ARTIST_REGISTRY_TTL_S = 3600.0
_ARTIST_SEARCH_REGISTRY_PATH = os.path.join(_HOME, "cache", "artist_search_registry.json")
_ARTIST_SEARCH_REGISTRY_MAX = 512
_ARTIST_SEARCH_REGISTRY_TTL_S = 14 * 86400
_ARTIST_SEARCH_REGISTRY: dict[str, dict] | None = None


def _album_name_from_obj(track_obj: dict) -> str:
    """从曲目对象（VO 快照或 info 形状）提取专辑名。"""
    album = track_obj.get("album")
    if isinstance(album, dict):
        return str(album.get("name") or "").strip()
    return str(track_obj.get("albumName") or track_obj.get("album") or "").strip()


def _person_name(value: Any) -> str:
    """歌手字段：字符串原样，对象取 name，列表取第一个有名字的成员。"""
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    if isinstance(value, list):
        for item in value:
            name = _person_name(item)
            if name:
                return name
        return ""
    return str(value or "").strip()


def _tag_fields(info: dict | None) -> tuple[str, str, str]:
    """落盘/历史用的标题、歌手、专辑。恒为纯字符串。

    推荐歌单等前端曲目里 album 是 {name, guid, artists, coverId}，
    不能 str() 整个对象。对象 name 为空时再看 albumName。
    """
    src = info if isinstance(info, dict) else {}
    title_raw = src.get("title")
    if isinstance(title_raw, dict) or not str(title_raw or "").strip():
        title = _person_name(title_raw) or _person_name(src.get("name"))
    else:
        title = str(title_raw).strip()
    artist = _person_name(src.get("artist")) or _person_name(src.get("artists"))
    album = _album_name_from_obj(src) or str(src.get("albumName") or "").strip()
    return title, artist, album


def _cover_url_of(info: dict | None) -> str:
    src = info if isinstance(info, dict) else {}
    return str(src.get("cover_url") or src.get("coverUrl") or src.get("coverURL") or "").strip()


def _item_meta_richness(it: dict) -> int:
    """条目元数据丰富度：title/album 各 1 分。用于"更全的快照覆盖残缺的"合并。"""
    it = it if isinstance(it, dict) else {}
    return int(bool(str(it.get("title") or "").strip())) + int(bool(str(it.get("album") or "").strip()))


def _persist_album_registry(force: bool = False) -> None:
    """把内存专辑登记表落盘（节流 + 上限 + TTL），供重启后 ensure_registry_warm 恢复。

    只持久化 persist=True 的登记（/search/album 的在线专辑锚点与聚合代表曲目），
    而非全部曲目衍生登记——后者可从收藏/历史/推荐缓存重建，落盘只会膨胀。
    """
    global _ALBUM_PERSIST_LAST
    now = time.monotonic()
    if not force and now - _ALBUM_PERSIST_LAST < _ALBUM_PERSIST_MIN_INTERVAL_S:
        return
    _ALBUM_PERSIST_LAST = now
    try:
        os.makedirs(os.path.dirname(_ALBUM_REGISTRY_PATH) or ".", exist_ok=True)
        now_ts = int(time.time())
        entries = []
        for entry in _FAKE_ALBUM_REGISTRY.values():
            if not entry.get("persist"):
                continue
            entries.append({
                "track_guid": str(entry.get("track_guid") or ""),
                "source": str(entry.get("source") or ""),
                "album": str(entry.get("album") or ""),
                "album_id": str(entry.get("album_id") or ""),
                "item": entry.get("item") if isinstance(entry.get("item"), dict) else {},
                "saved_at": now_ts,
            })
        payload = {"version": 1, "savedAt": now_ts, "entries": entries[-_ALBUM_REGISTRY_PERSIST_MAX:]}
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(_ALBUM_REGISTRY_PATH) or ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, _ALBUM_REGISTRY_PATH)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    except Exception as e:
        logger.debug("album registry persist failed: %s", type(e).__name__)


def _load_album_registry_persisted() -> int:
    """重启后从磁盘恢复 /search/album 登记的在线专辑（跨会话可反解，消除
    "重启后点旧搜索结果进专辑回落官方无此专辑"的窗口）。返回恢复条数。"""
    try:
        with open(_ALBUM_REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return 0
    cutoff = time.time() - _ALBUM_REGISTRY_TTL_S
    restored = 0
    for row in entries:
        if not isinstance(row, dict):
            continue
        track_guid = str(row.get("track_guid") or "")
        saved_at = row.get("saved_at")
        if not track_guid or (isinstance(saved_at, (int, float)) and saved_at < cutoff):
            continue
        fake = fake_official_guid(f"{track_guid}:album")
        if fake in _FAKE_ALBUM_REGISTRY:
            continue
        _FAKE_ALBUM_REGISTRY[fake] = {
            "source": str(row.get("source") or source_from_online_guid(track_guid)),
            "album": str(row.get("album") or ""),
            "track_guid": track_guid,
            "item": row.get("item") if isinstance(row.get("item"), dict) else {},
            "album_id": str(row.get("album_id") or ""),
            "persist": True,
        }
        restored += 1
    return restored


def register_fake_album(
    track_guid: str, album_name: str, item: dict | None = None, album_id: str = "", persist: bool = False
) -> None:
    """登记专辑伪装 guid → (source, 专辑名, 所属曲目条目)，供专辑详情拦截反解。

    曲目 VO 构造时同步登记（build_online_track 统一挂接，搜索/推荐/收藏/历史
    全路径覆盖）；假 id 是确定性 md5，重启后由 ensure_registry_warm 从收藏/
    历史/歌单附加/推荐缓存重建时同样登记，保证跨会话可反解。
    album_id：netease 真实专辑 id（/search/album 在线专辑直达详情用，可空）。
    persist：/search/album 的在线专辑登记传 True——这类锚点不落在任何持久快照里，
    重启后无法由 warm 重建，必须落盘（其余曲目衍生登记不需要，避免写放大）。
    """
    src = source_from_online_guid(track_guid)
    if not src:
        return
    fake = fake_official_guid(f"{track_guid}:album")
    entry = _FAKE_ALBUM_REGISTRY.get(fake)
    if entry is None:
        _FAKE_ALBUM_REGISTRY[fake] = {
            "source": src,
            "album": str(album_name or "").strip(),
            "track_guid": track_guid,
            "item": dict(item) if isinstance(item, dict) and item else {},
            "album_id": str(album_id or ""),
            "persist": bool(persist),
        }
        if persist:
            _persist_album_registry()
        return
    # 已登记：残缺快照可被更全的后到登记覆盖——首次解析失败时 build_metadata_payload
    # 会用 stub（仅 id/source，issue #28 真机复现）先占位，若"首个非空即终"，
    # 之后的全量信息永远进不来，专辑合成/封面/命名全部拿到残缺条目。
    if album_name and not entry.get("album"):
        entry["album"] = str(album_name).strip()
    if album_id and not entry.get("album_id"):
        entry["album_id"] = str(album_id)
    if isinstance(item, dict) and item:
        cur = entry.get("item") if isinstance(entry.get("item"), dict) else {}
        if _item_meta_richness(item) > _item_meta_richness(cur):
            entry["item"] = dict(item)
    if persist:
        # 更新路径同样尝试落盘（节流 5s/次；更全的专辑名/album_id/item 需要跟着持久化）
        if not entry.get("persist"):
            entry["persist"] = True
        _persist_album_registry()


def resolve_fake_album(candidate: str) -> dict | None:
    """客户端回传的专辑伪装 guid → 登记条目；非伪装专辑（含官方 guid）返回 None。"""
    if not candidate:
        return None
    fake = candidate[6:] if candidate.startswith("track_") else candidate
    if not re.fullmatch(r"[0-9a-f]{32}", fake or ""):
        return None
    ensure_registry_warm()
    entry = _FAKE_ALBUM_REGISTRY.get(fake)
    if entry is None:
        # 专辑登记丢失（如旧会话仅命中曲目反查表）：按确定性映射重建最小条目
        real = _FAKE_GUID_REVERSE.get(fake) or ""
        if real.endswith(":album") and is_online_guid(real):
            track_guid = real[: -len(":album")]
            entry = {
                "source": source_from_online_guid(track_guid),
                "album": "",
                "track_guid": track_guid,
                "item": {},
            }
            _FAKE_ALBUM_REGISTRY[fake] = entry
    return entry or None


def album_entry_from_real_guid(real_guid: str) -> "dict | None":
    """真实形态专辑 guid（"online:...:album"）→ 登记条目；封面拦截按 cover_url 直出用。"""
    raw = str(real_guid or "")
    if not raw.endswith(":album"):
        return None
    fake = fake_official_guid(raw)
    return _FAKE_ALBUM_REGISTRY.get(fake)


def artist_real_guid(source: str, platform: str, artist_id: str) -> str:
    """原生歌手身份 → 内部真实 guid（客户端只看到其确定性 32-hex 伪装）。"""
    src = str(source or "").strip().lower()
    native_id = str(artist_id or "").strip()
    if src == "lx":
        return f"online:lx:{platform}:artist:{native_id}"
    return f"online:{src}:artist:{native_id}"


def register_fake_artist(
    real_guid: str,
    *,
    source: str,
    platform: str = "",
    artist_id: str = "",
    name: str = "",
    cover_url: str = "",
    track_guid: str = "",
    album_id: str = "",
    album_name: str = "",
    pending: bool = False,
) -> str:
    """登记歌手伪装 guid；返回客户端可见的 32-hex。"""
    fake = fake_official_guid(real_guid)
    now = time.time()
    entry = _FAKE_ARTIST_REGISTRY.get(fake)
    if entry is None:
        _FAKE_ARTIST_REGISTRY[fake] = {
            "real_guid": real_guid,
            "source": str(source or ""),
            "platform": str(platform or ""),
            "artist_id": str(artist_id or ""),
            "name": str(name or ""),
            "cover_url": str(cover_url or ""),
            "track_guid": str(track_guid or ""),
            "album_id": str(album_id or ""),
            "album": str(album_name or ""),
            "pending": bool(pending),
            "expires": now + _ARTIST_REGISTRY_TTL_S,
        }
    else:
        for key, value in (
            ("artist_id", artist_id), ("name", name), ("cover_url", cover_url),
            ("track_guid", track_guid), ("album_id", album_id), ("album", album_name),
        ):
            if value and not entry.get(key):
                entry[key] = str(value)
        if not pending:
            entry["pending"] = False
        entry["expires"] = now + _ARTIST_REGISTRY_TTL_S
    while len(_FAKE_ARTIST_REGISTRY) > _ARTIST_REGISTRY_MAX:
        oldest = min(_FAKE_ARTIST_REGISTRY, key=lambda key: _FAKE_ARTIST_REGISTRY[key].get("expires", 0))
        _FAKE_ARTIST_REGISTRY.pop(oldest, None)
    return fake


def _load_searched_artists() -> dict[str, dict]:
    global _ARTIST_SEARCH_REGISTRY
    if _ARTIST_SEARCH_REGISTRY is not None:
        return _ARTIST_SEARCH_REGISTRY
    _ARTIST_SEARCH_REGISTRY = {}
    try:
        with open(_ARTIST_SEARCH_REGISTRY_PATH, encoding="utf-8") as file:
            payload = json.load(file)
    except (OSError, ValueError):
        return _ARTIST_SEARCH_REGISTRY
    if not isinstance(payload, dict):
        return _ARTIST_SEARCH_REGISTRY
    now = time.time()
    for guid, entry in list(payload.items())[-_ARTIST_SEARCH_REGISTRY_MAX:]:
        if not isinstance(entry, dict):
            continue
        expires = entry.get("expires")
        source, platform, artist_id = (entry.get(key) for key in ("source", "platform", "artist_id"))
        if type(expires) is not int or not now < expires <= now + _ARTIST_SEARCH_REGISTRY_TTL_S:
            continue
        if (source, platform) not in (("netease", ""), ("lx", "tx"), ("lx", "wy")):
            continue
        if not isinstance(artist_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", artist_id):
            continue
        real_guid = artist_real_guid(source, platform, artist_id)
        if fake_official_guid(real_guid) != guid:
            continue
        _ARTIST_SEARCH_REGISTRY[guid] = {
            "real_guid": real_guid, "source": source, "platform": platform, "artist_id": artist_id,
            "name": str(entry.get("name") or ""), "cover_url": str(entry.get("cover_url") or ""),
            "expires": expires,
        }
    return _ARTIST_SEARCH_REGISTRY


def _remember_searched_artists(rows: list[dict]) -> None:
    """Persist only canonical identities exposed by artist search, not per-track aliases."""
    if not rows:
        return
    registry = _load_searched_artists()
    now = int(time.time())
    for row in rows:
        guid = row["guid"]
        entry = _FAKE_ARTIST_REGISTRY.get(guid)
        if entry is not None:
            registry.pop(guid, None)
            registry[guid] = {
                key: entry[key] for key in ("real_guid", "source", "platform", "artist_id", "name", "cover_url")
            }
            registry[guid]["expires"] = now + _ARTIST_SEARCH_REGISTRY_TTL_S
    snapshot = {guid: entry for guid, entry in
                list(registry.items())[-_ARTIST_SEARCH_REGISTRY_MAX:] if entry["expires"] > now}
    registry.clear()
    registry.update(snapshot)
    directory = os.path.dirname(_ARTIST_SEARCH_REGISTRY_PATH)
    temp_path = None
    try:
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=directory, suffix=".tmp", encoding="utf-8", delete=False) as file:
            temp_path = file.name
            json.dump(snapshot, file, ensure_ascii=False)
        os.replace(temp_path, _ARTIST_SEARCH_REGISTRY_PATH)
    except OSError as error:
        logger.debug("artist search registry persist failed: %s", type(error).__name__)
    finally:
        if temp_path and os.path.exists(temp_path):
            with contextlib.suppress(OSError):
                os.unlink(temp_path)


def resolve_fake_artist(candidate: str) -> dict | None:
    """客户端回传的歌手伪装 guid → 登记条目；本地/官方 guid 返回 None。"""
    raw = str(candidate or "").strip()
    fake = raw[len("artist_"):] if raw.startswith("artist_") else raw
    if not re.fullmatch(r"[0-9a-f]{32}", fake or "", re.IGNORECASE):
        return None
    fake = fake.lower()
    entry = _FAKE_ARTIST_REGISTRY.get(fake)
    now = time.time()
    if entry is not None:
        if entry["expires"] > now:
            return entry
        _FAKE_ARTIST_REGISTRY.pop(fake, None)
    registry = _load_searched_artists()
    entry = registry.get(fake)
    if entry is not None:
        if entry["expires"] > now:
            return entry
        registry.pop(fake, None)
    return None


def artist_entry_from_real_guid(real_guid: str) -> "dict | None":
    raw = str(real_guid or "")
    if ":artist:" not in raw:
        return None
    return resolve_fake_artist(fake_official_guid(raw))


def _register_fakes_from_items(items) -> None:
    for it in items or []:
        if not isinstance(it, dict):
            continue
        g = str(it.get("guid") or "")
        nested = it.get("track") if isinstance(it.get("track"), dict) else None
        if is_online_guid(g):
            fake_official_guid(g)
            # 专辑假 id 一并登记（issue #22）：收藏/历史/歌单附加/推荐缓存里的
            # 快照带专辑名，重建时保住专辑详情的反解依据
            src_obj = nested if nested is not None else it
            register_fake_album(g, _album_name_from_obj(src_obj), _snapshot_to_info(src_obj))
        elif nested is not None:
            _register_fakes_from_items([nested])


def _iter_registry_jsons(directory: str):
    """列出目录下的 json 文件（含一层子目录，兼容 recommend_cache/<user>/x.json）。"""
    try:
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if name.endswith(".json") and os.path.isfile(path):
                yield path
            elif os.path.isdir(path):
                for sub in sorted(os.listdir(path)):
                    if sub.endswith(".json"):
                        yield os.path.join(path, sub)
    except Exception:
        return


def _register_fakes_from_recommend_bundle(data) -> None:
    if not isinstance(data, dict):
        return
    _register_fakes_from_items(data.get("tracks"))
    playlist = data.get("playlist")
    if isinstance(playlist, dict):
        for key in ("guid", "coverId"):
            g = str(playlist.get(key) or "")
            if is_online_guid(g):
                fake_official_guid(g)


def _register_fakes_from_plt(data) -> bool:
    """playlist_tracks 存储：items 是 {歌单guid: [条目]} 字典形状，逐桶注册曲目假 id。"""
    if isinstance(data, dict) and isinstance(data.get("items"), dict):
        for bucket in data["items"].values():
            _register_fakes_from_items(bucket)
        return True
    return False

def _register_fakes_from_public(data) -> bool:
    if not isinstance(data, dict) or "guid" not in data:
        return False
    _register_fakes_from_items(data.get("tracks"))
    cover = data.get("card") if isinstance(data.get("card"), dict) else {}
    for key in ("guid", "coverId"):
        raw = str(data.get(key) or cover.get(key) or "")
        if is_online_guid(raw):
            fake_official_guid(raw)
    return True


def ensure_registry_warm() -> None:
    """从收藏/历史/歌单附加/推荐缓存重建 fake→real 映射（假 id 是确定性 md5，可完整重建）。

    服务重启后内存注册表为空，而客户端仍持有重启前学到的假 id；此时上报的
    播放/收藏事件若反解失败会被当作官方事件透传而丢失。收藏与历史存储里
    出现过的 guid 覆盖客户端会回传的曲目假 id；歌单附加条目同理；推荐缓存
    里的歌单/曲目 guid 覆盖客户端会回传的歌单封面假 id（歌单 coverId 也走伪装下发）。
    """
    global _REGISTRY_WARMED
    if _REGISTRY_WARMED:
        return
    _REGISTRY_WARMED = True
    for directory in (CONF.get("fav_dir") or os.path.join(_HOME, "online_favorites"),
                      CONF.get("plt_dir") or os.path.join(_HOME, "playlist_tracks"),
                      dailyrec.play_history_dir(),
                      dailyrec.recommend_cache_dir(),
                      nmpl.cache_dir(),
                      pubpl.cache_dir()):
        for path in _iter_registry_jsons(directory):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if _register_fakes_from_public(data):
                continue
            if isinstance(data, dict) and data.get("tracks") is not None:
                _register_fakes_from_recommend_bundle(data)
                continue
            if _register_fakes_from_plt(data):
                continue
            _register_fakes_from_items(data.get("items") if isinstance(data, dict) else data)
    # /search/album 的在线专辑锚点（不在任何快照存储里）从落盘登记恢复
    try:
        _load_album_registry_persisted()
    except Exception as e:
        logger.debug("album registry restore failed: %s", type(e).__name__)
    try:
        playlistsearch.restore_discovered(fake_official_guid)
    except Exception as e:
        logger.debug("playlist discovery restore failed: %s", type(e).__name__)


def resolve_real_guid(candidate: str) -> str:
    if not candidate:
        return candidate
    if candidate in _FAKE_GUID_REVERSE:
        return _FAKE_GUID_REVERSE[candidate]
    if candidate.startswith("track_") and len(candidate) > 6:
        stripped = candidate[6:]
        if stripped in _FAKE_GUID_REVERSE:
            return _FAKE_GUID_REVERSE[stripped]
        if re.fullmatch(r"[0-9a-f]{32}", stripped):
            ensure_registry_warm()
            if stripped in _FAKE_GUID_REVERSE:
                return _FAKE_GUID_REVERSE[stripped]
    if re.fullmatch(r"[0-9a-f]{32}", candidate or ""):
        ensure_registry_warm()
        if candidate in _FAKE_GUID_REVERSE:
            return _FAKE_GUID_REVERSE[candidate]
    return candidate


def disguise_client_json(obj):
    """递归把客户端可见数据里的 online: 前缀 id 全部替换为官方 32-hex 形态。

    所有下发出口（搜索/元数据/歌词/收藏/历史/每日推荐曲目）统一伪装；
    入口（extract_guid/create/delete/event）经 resolve_real_guid 反解回真实 guid。
    coverId 按官方惯例带 track_ 前缀；字符串内嵌的 guid（如 audioSpec.path）
    一并替换。纯内存变换，不落盘、不触碰官方库，restore 后自然消失。
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, str) and v.startswith("online:"):
                if k in ("coverId", "cover_id"):
                    out[k] = "track_" + fake_official_guid(v)
                else:
                    out[k] = fake_official_guid(v)
            else:
                out[k] = disguise_client_json(v)
        return out
    if isinstance(obj, list):
        return [disguise_client_json(x) for x in obj]
    if isinstance(obj, str):
        return _ONLINE_ID_RE.sub(lambda m: fake_official_guid(m.group(0)), obj)
    return obj


def extract_guid(request: Request, path_guid: str | None = None) -> str:
    if path_guid:
        return resolve_real_guid(path_guid)
    return resolve_real_guid(
        request.query_params.get("guid")
        or request.query_params.get("trackGUID")
        or request.query_params.get("trackGuid")
        or request.query_params.get("coverId")
        or request.query_params.get("id")
        or request.query_params.get("trackId")
        or ""
    )


async def extract_guid_from_body(request: Request) -> str:
    guid = extract_guid(request)
    if guid:
        return guid
    try:
        body = await request.json()
    except Exception:
        return ""
    if isinstance(body, dict):
        return resolve_real_guid(str(
            body.get("guid")
            or body.get("trackGUID")
            or body.get("trackGuid")
            or body.get("id")
            or body.get("trackId")
            or ""
        ))
    return ""


def empty_ok() -> JSONResponse:
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {}})


def build_lyric_list_payload(guid: str, lyric_text: str) -> dict:
    """对齐飞牛 $n.lyric.list → xr(list, preferred)。

    每条需有非空 content；source=2 表示 EXTERNAL_LRC（非内嵌，不强制 offset）。
    """
    text = (lyric_text or "").strip()
    if not text:
        return {"code": 0, "msg": "ok", "data": {"list": [], "preferred": ""}}
    lyric_guid = f"{guid}:lyric"
    now = int(time.time())
    item = {
        "guid": lyric_guid,
        "content": text,
        "source": 2,
        "isLRC": True,
        "offset": 0,
        "createdAt": now,
        "updatedAt": now,
    }
    return {
        "code": 0,
        "msg": "ok",
        "data": {"list": [item], "preferred": lyric_guid},
    }


def stub_online_info(guid: str) -> dict:
    song_id = song_id_from_online_guid(guid)
    return {
        "id": song_id,
        "source": source_from_online_guid(guid),
        "title": "",
        "artist": "",
        "album": "",
        "duration_s": 0,
        "ext": "mp3",
        "file_size": 0,
        "cover_url": "",
        "lyric": "",
    }


def build_metadata_payload(guid: str, data: dict | None) -> dict:
    """飞牛 resolveTrackPlayback._h() 会无防护读取 data.track.genres.join / album / artists。

    缺 genres 或 album 不是对象时直接抛错，播放器跳过且不会请求 stream。
    """
    info = dict(data or {})
    info.setdefault("id", song_id_from_online_guid(guid))
    info.setdefault("source", source_from_online_guid(guid))
    vo = build_online_track(info)
    album_obj = vo["album"] if isinstance(vo.get("album"), dict) else {
        "name": str(vo.get("album") or ""),
        "guid": f"{guid}:album",
        "artists": vo.get("artists") or [],
        "coverId": guid,
    }
    track = {
        "guid": guid,
        "id": guid,
        "title": vo.get("title") or "",
        "artists": vo.get("artists") or [],
        "album": album_obj,
        "genres": list(vo.get("genres") or []),
        "duration": vo.get("duration") or 0,
        "coverId": guid,
        "coverUrl": vo.get("coverUrl") or "",
        "format": vo.get("format") or "mp3",
        "hasLyric": bool(vo.get("hasLyric") or info.get("lyric")),
        "isFavorite": False,
        "isCue": False,
        "accessStatus": 0,
        "audioSpec": vo["audioSpec"],
    }
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            **vo,
            "guid": guid,
            "id": guid,
            "album": album_obj,
            "audioSpec": vo["audioSpec"],
            "track": track,
        },
    }


def _conf_log_value(key: str, value: Any) -> Any:
    if key == "netease_playlist_user_guids":
        return "未初始化" if value is None else f"{len(value)} 位用户"
    lowered = key.lower()
    if any(part in lowered for part in _REDACT_KEY_PARTS):
        return "***" if value else ""
    return value


def _background_jobs_enabled() -> bool:
    """后台任务只在真实服务环境启用（takeover 注入 FNMUSIC_BACKGROUND_JOBS=1）；
    默认关闭，单元测试与手动导入 app 永不触发，避免误扫真实曲库目录。
    """
    return os.environ.get("FNMUSIC_BACKGROUND_JOBS", "").lower() in ("1", "true", "yes")


async def _lyric_orphan_sweeper() -> None:
    """启动即清一次、之后每 30 分钟复扫：清掉本插件写进曲库、音频已消失的孤儿
    .lrc（安全边界见 cache_gc.sweep_orphan_lyrics，用户自有歌词永不触碰）。
    """
    while True:
        try:
            dirs: list[str] = []
            for d in (tee_save_dir(), detect_library_dir()):
                if d and d not in dirs and d != CONF["cache_dir"]:
                    dirs.append(d)
            def sweep_locked():
                with _LIBRARY_FILE_LOCK:
                    return sweep_orphan_lyrics(CONF["cache_dir"], dirs)
            removed = await asyncio.to_thread(sweep_locked)
            if removed:
                logger.info("orphan lyric sweep removed %d file(s): %s", len(removed), removed)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("orphan lyric sweep failed: %s", e)
        await asyncio.sleep(1800)


_maintenance_jobs: dict[str, dict] = {}
_maintenance_task: asyncio.Task | None = None
_organize_jobs: dict[str, dict] = {}
_organize_task: asyncio.Task | None = None
_last_organize_job: dict | None = None
_playback_cache_jobs: dict[str, dict] = {}
_playback_cache_manual_task: asyncio.Task | None = None
_playback_cache_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)
_playback_cache_wakeup_lock = threading.Lock()
_playback_cache_wakeup_loop: asyncio.AbstractEventLoop | None = None
_playback_cache_wakeup_event: asyncio.Event | None = None


def _playback_cache_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _playback_cache_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _playback_cache_locks[loop] = lock
    return lock


def _register_playback_cache_scheduler() -> asyncio.Event:
    """登记清理循环的事件，供工作线程安全唤醒。"""
    global _playback_cache_wakeup_loop, _playback_cache_wakeup_event
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    with _playback_cache_wakeup_lock:
        _playback_cache_wakeup_loop = loop
        _playback_cache_wakeup_event = event
    return event


def _unregister_playback_cache_scheduler(event: asyncio.Event) -> None:
    global _playback_cache_wakeup_loop, _playback_cache_wakeup_event
    with _playback_cache_wakeup_lock:
        if _playback_cache_wakeup_event is event:
            _playback_cache_wakeup_loop = None
            _playback_cache_wakeup_event = None


def request_playback_cache_sweep() -> None:
    """合并触发一次自动清理；允许从工作线程调用。"""
    with _playback_cache_wakeup_lock:
        loop = _playback_cache_wakeup_loop
        event = _playback_cache_wakeup_event
    if loop is None or event is None:
        return
    try:
        if asyncio.get_running_loop() is loop:
            event.set()
            return
    except RuntimeError:
        pass
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass


def _publish_hls_to_playback_cache(directory: str, guid: str) -> None:
    """完整 HLS 会话发布到统一回收器；失败不影响播放。"""
    try:
        pbc.publish_hls(CONF["cache_dir"], directory)
    except Exception:  # noqa: BLE001
        logger.warning("playback cache publish failed for hls %s", guid, exc_info=True)
    request_playback_cache_sweep()


tc.set_completion_hook(_publish_hls_to_playback_cache)
pbc.set_release_hook(request_playback_cache_sweep)


def list_music_users(db_path: str = "") -> list[dict]:
    """Read active users from the official music database without mutating it."""
    path = db_path or str(CONF.get("music_db") or dailyrec.music_db_path())
    if not path:
        raise ValueError(f"飞牛音乐数据库不可用: {path}")
    try:
        from . import musicdb
    except ImportError:
        import musicdb
    try:
        # 官方库目录按用户 ACL 授权，降权后的运行身份无法遍历；读取期间临时
        # 恢复 root 有效身份。exists() 会把权限拒绝误报成文件缺失，故改为在
        # 提权后打开，由异常区分缺失与权限问题。
        with musicdb.privileged_read():
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as con:
                rows = con.execute(
                    """SELECT guid, name, role
                         FROM user
                        WHERE status != 'deleted' AND TRIM(guid) != ''
                        ORDER BY id"""
                ).fetchall()
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "unable to open" in message or "not a database" in message:
            raise ValueError(f"飞牛音乐数据库不可用: {path}") from exc
        raise ValueError(f"读取飞牛音乐用户失败: {exc}") from exc
    except sqlite3.Error as exc:
        raise ValueError(f"读取飞牛音乐用户失败: {exc}") from exc
    users = [
        {"guid": str(row[0]), "name": str(row[1] or ""), "role": str(row[2] or "")}
        for row in rows
    ]
    return users


def initialize_netease_playlist_users() -> None:
    path = _env_watch_path()
    if not os.path.isfile(path):
        return
    key = NETEASE_PLAYLIST_RECIPIENTS_KEY
    if key in dict(parse_env_file(path, strict=True)[0]):
        return
    users = list_music_users()
    guids = parse_netease_playlist_recipient_guids(json.dumps(
        [user["guid"] for user in users if user["guid"] != "shared"], ensure_ascii=False))
    with env_file_lock(path):
        existing, comments = parse_env_file(path, strict=True)
        # 用户查询在锁外执行；不能覆盖查询期间已保存的名单（包括空名单）。
        if not os.path.isfile(path) or key in dict(existing):
            return
        raw = json.dumps(guids, ensure_ascii=False, separators=(",", ":"))
        write_env_atomic(path, render_env([*existing, (key, raw)], trailing=comments))


def migrate_public_playlist_users(users: list[dict] | None = None) -> None:
    path = _env_watch_path()
    if not os.path.isfile(path):
        return
    with env_file_lock(path):
        existing, comments = parse_env_file(path, strict=True)
        values = dict(existing)
        if str(values.get("FNMUSIC_PUBLIC_PLAYLISTS_BY_USER") or "").strip():
            pubpl.validate_user_selections(values["FNMUSIC_PUBLIC_PLAYLISTS_BY_USER"])
            return
        if "FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL" in values:
            mapping = {}
        else:
            users = list_music_users() if users is None else users
            selection = pubpl.parse_selection(values.get("FNMUSIC_PUBLIC_PLAYLISTS_SELECTION", ""))
            mapping = {user["guid"]: selection for user in users}
        raw = json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))
        updated = [(key, value) for key, value in existing if key != "FNMUSIC_PUBLIC_PLAYLISTS_BY_USER"]
        updated.append(("FNMUSIC_PUBLIC_PLAYLISTS_BY_USER", raw))
        write_env_atomic(path, render_env(updated, trailing=comments))


# 最近一次启动时的用户目录改名结果，供管理页展示；每次启动覆盖。
_USER_DIR_MIGRATION: dict = {}
_USER_DIR_MIGRATION_LOCK = threading.Lock()
# 仅保护正在等待官方曲库确认改名的单个用户目录，不阻塞主事件循环与其它用户
_MIGRATING_USER_EVENTS: dict[str, threading.Event] = {}


@contextmanager
def _hold_migrating_user(user_guid: str):
    """在单用户改名与等待官方曲库跟随期间占位，防止同一用户并发落盘写入冲突。"""
    event = threading.Event()
    with _USER_DIR_MIGRATION_LOCK:
        _MIGRATING_USER_EVENTS[user_guid] = event
    try:
        yield
    finally:
        with _USER_DIR_MIGRATION_LOCK:
            if _MIGRATING_USER_EVENTS.get(user_guid) is event:
                _MIGRATING_USER_EVENTS.pop(user_guid, None)
        event.set()


def _wait_migrating_user(user_guid: str) -> None:
    """供工作线程等待正在改名确认中的目标用户完成（绝不在异步事件循环直接调用）。"""
    if not user_guid or user_guid == "shared":
        return
    while True:
        with _USER_DIR_MIGRATION_LOCK:
            event = _MIGRATING_USER_EVENTS.get(user_guid)
        if event is None:
            return
        event.wait()


def _is_user_migrating(user_guid: str) -> bool:
    """非阻塞检查该用户是否正处于目录改名与官方曲库确认窗口。"""
    if not user_guid or user_guid == "shared":
        return False
    with _USER_DIR_MIGRATION_LOCK:
        return user_guid in _MIGRATING_USER_EVENTS


@contextmanager
def _library_write_for_user(user_guid: str):
    while True:
        _wait_migrating_user(user_guid)
        with _LIBRARY_FILE_LOCK:
            # 等待文件锁期间可能刚开始迁移；不能持着文件锁等待确认或回退。
            if _is_user_migrating(user_guid):
                continue
            yield
            return


def _user_dir_migration_log_path() -> str:
    """迁移记录文件：与歌单、收藏同在扩展主目录，不随缓存目录被清理。"""
    return os.path.join(_HOME, "user_dir_migration.json")


def _save_user_dir_migration(result: dict) -> None:
    """把本次改名记录追加到主目录记录文件；本次没有冲突时清空冲突清单。

    记录只用于事后核对哪些目录被改了名，读取或写入失败只记日志，不影响已完成的改名。
    """
    path = _user_dir_migration_log_path()
    data: dict = {}
    try:
        with open(path, encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}
    records = [item for item in data.get("records") or [] if isinstance(item, dict)][-200:]
    now = time.time()
    records.extend(dict(item, at=now) for item in result.get("migrated") or [])
    payload = {
        "records": records,
        "conflicts": [{"at": now, "path": item} for item in result.get("conflicts") or []],
        "deferred": [{"at": now, "path": item} for item in result.get("deferred") or []],
        "skipped_remote": [{"at": now, "path": item} for item in result.get("skipped_remote") or []],
        "rewritten_refs": int(result.get("rewritten_refs") or 0),
        "updated_at": now,
    }
    temporary = f"{path}.{uuid4().hex[:8]}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        _remove_quiet(temporary)
        logger.warning("用户目录改名记录未能写入: %s", type(exc).__name__)


def _official_music_reachable() -> bool:
    """飞牛音乐服务此刻是否在监听。

    扩展转发请求用的就是这个套接字，连得上说明服务在运行。目录改名后由飞牛音乐的
    目录监听更新曲库登记；服务没运行时改名，登记会留在旧路径。
    """
    sock_path = str(CONF.get("upstream_sock") or "").strip()
    if not sock_path:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(sock_path)
    except OSError:
        return False
    return True


def _official_audio_bindings(old_name: str, new_name: str = "") -> tuple[
        set[tuple[str, int, int | None]], set[tuple[str, int, int | None]]]:
    """读取目录内的相对路径、文件编号和曲目编号；同一只读查询覆盖新旧位置。"""
    path = str(CONF.get("music_db") or dailyrec.music_db_path())
    if not path:
        raise ValueError("飞牛音乐数据库不可用")
    try:
        from . import musicdb
    except ImportError:
        import musicdb
    old_prefix = f"/users/{old_name}/"
    new_prefix = f"/users/{new_name}/" if new_name else ""
    with musicdb.privileged_read():
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as con:
            rows = con.execute(
                """SELECT af.path, af.id, track.id
                     FROM audio_file af
                     LEFT JOIN track ON track.audio_file_id = af.id AND track.is_audio_file_deleted = 0
                    WHERE af.is_physical_file_deleted = 0
                      AND (instr(af.path, ?) > 0 OR (? != '' AND instr(af.path, ?) > 0))""",
                (old_prefix, new_prefix, new_prefix)).fetchall()
    old, new = set(), set()
    for audio_path, file_id, track_id in rows:
        if old_prefix in audio_path:
            old.add((audio_path.split(old_prefix, 1)[1], file_id, track_id))
        if new_prefix and new_prefix in audio_path:
            new.add((audio_path.split(new_prefix, 1)[1], file_id, track_id))
    return old, new


class _OfficialLibraryBindings:
    """改名前后核对飞牛音乐官方曲库，保护收藏、歌单与曲目的关联。

    旧目录的歌在官方曲库里有登记时：飞牛音乐没运行就不改名，等服务运行后下次启动
    再做；改名后等官方库把登记换到新路径，超时仍留在旧路径就把目录改回原名，并且
    本次启动不再尝试其它有登记的目录。官方库读不了或查询出错时一律按无法确认处理，
    宁可不改名。
    """

    def __init__(self, *, wait_s: float = 20.0, stop_event: threading.Event | None = None) -> None:
        self._wait_s = max(float(wait_s), 0.0)
        self._stop_event = stop_event
        self._following = True  # 本次启动里官方库是否一直跟随改名
        self._snapshot: tuple[str, set[tuple[str, int, int | None]]] | None = None

    def can_rename(self, old_path: str) -> bool:
        """官方曲库没有这个目录的登记时随时可改；有登记时要求飞牛音乐正在运行且仍在跟随。"""
        self._snapshot = None
        if self._stop_event is not None and self._stop_event.is_set():
            return False
        try:
            old, _ = _official_audio_bindings(os.path.basename(old_path))
        except Exception:
            return False
        if old and not (self._following and _official_music_reachable()):
            return False
        self._snapshot = (old_path, old)
        return True

    def followed(self, old_path: str, new_path: str) -> bool:
        """等待官方库把登记从旧目录换到新目录，返回是否换完；支持停服信号立即唤醒。"""
        old_name = os.path.basename(old_path)
        new_name = os.path.basename(new_path)
        snapshot, self._snapshot = self._snapshot, None
        if snapshot is None or snapshot[0] != old_path:
            return False
        before = snapshot[1]
        if not before:
            return True
        deadline = time.monotonic() + self._wait_s
        while True:
            if self._stop_event is not None and self._stop_event.is_set():
                self._following = False
                return False
            try:
                remaining, moved = _official_audio_bindings(old_name, new_name)
            except Exception:
                self._following = False
                return False
            # 必须是同一批原登记；仅数量相同可能是扫描新建的曲目。
            if not remaining and moved == before:
                return True
            if time.monotonic() >= deadline:
                self._following = False
                return False
            if self._stop_event is not None:
                if self._stop_event.wait(0.5):
                    self._following = False
                    return False
            else:
                time.sleep(0.5)


def _run_user_dir_migration(
    users: list[dict],
    *,
    stop_event: threading.Event | None = None,
    official=None,
) -> dict:
    """在后台线程里执行的改名主体：仅在原子改名与引用更新阶段持文件锁，避免长时间阻塞业务。"""
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    global_root = explicit or detect_library_dir()
    try:
        custom_map = parse_user_map(CONF.get("tee_save_dir_by_user"), kind="下载目录映射")
    except ValueError:
        custom_map = {}
    if official is None:
        official = _OfficialLibraryBindings(stop_event=stop_event) if stop_event is not None else _OfficialLibraryBindings()
    result = migrate_user_dirs(
        global_root,
        CONF["cache_dir"],
        users,
        official=official,
        custom_user_guids=set(custom_map),
        is_remote=lambda path: _is_remote_mount(path)[0],
        file_lock=_LIBRARY_FILE_LOCK,
        pending_user=_hold_migrating_user,
    )
    _save_user_dir_migration(result)
    return result


async def _migrate_user_dirs_on_startup(
    users: list[dict],
    *,
    stop_event: threading.Event | None = None,
) -> None:
    """启动就绪后在后台把旧自动用户目录改名为「用户名.归属码」，并同步歌曲引用。

    不阻塞 uvicorn 绑定套接字与健康检查；跳过网络挂载及已配置自定义目录的用户。
    本地目录的歌在飞牛音乐里有登记时，由 _OfficialLibraryBindings 在锁外轮询确认
    官方库已换到新路径；同一时间只通过单用户门控保护当前改名用户，没跟上则改回原名。
    """
    global _USER_DIR_MIGRATION
    if not users:
        _USER_DIR_MIGRATION = {}
        return
    _USER_DIR_MIGRATION = {
        "running": True, "at": time.time(),
        "migrated": [], "conflicts": [], "deferred": [], "skipped_remote": [],
        "rewritten_refs": 0, "scan_requested": False,
    }
    try:
        result = await asyncio.to_thread(_run_user_dir_migration, users, stop_event=stop_event)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # 改名是启动的附属步骤，任何失败都不能挡住服务启动
        _USER_DIR_MIGRATION = {}
        logger.warning("用户目录改名未完成，保留原目录: %s", type(exc).__name__)
        return
    migrated = list(result.get("migrated") or [])
    conflicts = list(result.get("conflicts") or [])
    deferred = list(result.get("deferred") or [])
    skipped_remote = list(result.get("skipped_remote") or [])
    rewritten = int(result.get("rewritten_refs") or 0)
    _USER_DIR_MIGRATION = {
        "running": False, "at": time.time(),
        "migrated": migrated, "conflicts": conflicts, "deferred": deferred,
        "skipped_remote": skipped_remote, "rewritten_refs": rewritten, "scan_requested": False,
    }
    if migrated:
        logger.info("用户目录已改为「用户名.标识」命名: %d 个，更新歌曲引用 %d 条", len(migrated), rewritten)
    if skipped_remote:
        logger.info("下载目录位于网络挂载，已跳过 %d 个用户目录自动改名（原有目录可照常使用）", len(skipped_remote))
    if deferred:
        logger.info("有 %d 个用户目录本次未改名（飞牛音乐未运行或曲库未能确认），下次启动再试", len(deferred))
    if conflicts:
        logger.warning("有 %d 个用户目录未能自动改名，文件原样保留，请在管理页查看", len(conflicts))
    if stop_event is not None and stop_event.is_set():
        return
    try:
        _request_scan_for_migrated_users(migrated)
    except Exception as exc:  # 扫描只是通知官方，失败不影响已完成的改名
        logger.warning("用户目录已改名，但请求曲库扫描失败，请手动扫描: %s", type(exc).__name__)


def _request_scan_for_migrated_users(migrated: list[dict]) -> None:
    """为改名过的用户请求官方曲库重扫，并记录是否真的排入了扫描。

    同一套扫描配置只请求一次：管理员扫描接口一次扫描整个曲库，与触发用户无关。
    需要用户凭证的扫描路径在启动时发不出去，标记为未排入，管理页据此提示手动扫描。
    """
    requested_configs = set()
    scan_requested = False
    for item in migrated:
        guid = str(item.get("guid") or "")
        scan_path, scan_body = _scan_config(guid)
        if not scan_path or (scan_path, scan_body) in requested_configs:
            continue
        requested_configs.add((scan_path, scan_body))
        if not _scan_runs_without_credentials(scan_path):
            continue
        scan_requested = True
        _schedule_library_scan(None, user_guid=guid)
    _USER_DIR_MIGRATION["scan_requested"] = scan_requested


async def _load_user_dir_names_on_startup() -> list[dict]:
    """启动时读取官方库用户名并冻结自动用户目录名表，返回在用用户列表。

    只在启动时读一次：读库会阻塞，所以放到线程里；运行期间用户改名不影响目录名，
    下次启动再由迁移跟随改名。读取失败时返回空列表，目录名表也为空，自动目录回退
    「user.归属码」并按归属码沿用已有目录，保存不中断。
    """
    try:
        users = await asyncio.to_thread(list_music_users)
    except Exception as exc:  # 官方库读不到只是少了用户名，不能挡住服务启动
        logger.warning("读取飞牛音乐用户失败，自动用户目录暂用回退名: %s", type(exc).__name__)
        return []
    set_user_dir_names(load_user_dir_names(users, safe_layout_part))
    return users


async def _try_migrate_public_playlist_users() -> None:
    try:
        await asyncio.to_thread(migrate_public_playlist_users)
        changes = apply_env_hot_reload()
        _refresh_recommend_config(changes)
    except (ValueError, OSError) as exc:
        logger.warning("公共歌单用户配置迁移未完成，将重试: %s", exc)


def _organize_target(user_guid: str = "") -> tuple[str, str]:
    explicit = str(CONF.get("tee_save_dir") or "").strip()
    global_root = os.path.realpath(os.path.abspath(explicit if explicit else detect_library_dir()))
    if CONF.get("tee_save_by_user"):
        if not user_guid or user_guid == "shared":
            raise ValueError("多用户模式必须选择要整理的用户")
        root = os.path.realpath(effective_user_root(CONF, user_guid, global_root))
        users_container = os.path.join(global_root, "users")
        # 与 effective_user_root 用同一规则取「自己的自动目录」，两者才始终一致
        inside_auto_container = (
            root == users_container or _path_is_within(root, users_container)
            or _path_is_within(users_container, root))
        if root == global_root or _path_is_within(global_root, root) or (
                inside_auto_container and root != os.path.realpath(auto_user_root(user_guid, global_root))):
            raise ValueError("不能从公共目录整理全部用户")
    else:
        if user_guid:
            raise ValueError("未开启按用户保存，不能指定整理用户")
        root = global_root
    if root == os.path.realpath(CONF["cache_dir"]):
        raise ValueError("整理目录不能是歌曲缓存目录")
    if not os.path.isdir(root) or not os.access(root, os.W_OK | os.X_OK):
        raise ValueError(f"整理目录不可用: {root}")
    return root, download_layout()


def _path_is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath((os.path.realpath(path), os.path.realpath(root))) == os.path.realpath(root)
    except ValueError:
        return False


async def _run_cleanup_locked(job: dict) -> None:
    try:
        from .maintenance import run_cleanup
    except ImportError:
        from maintenance import run_cleanup
    # Cleanup already rechecks writers and mutates without awaits. A thread lock
    # held across its awaits can deadlock a worker finalizing a download.
    await run_cleanup(sys.modules[__name__], job)
    if job["status"] != "failed":
        job.update(status="completed", phase="清理完成")


def _fs_check_target(path: str) -> tuple[bool, bool]:
    """目录存在性与可写性探测（与 webui_gateway.handle_fs_check 同语义）。

    以当前（降权后）proxy 身份探测——下载/缓存目录的真实落盘方就是它，
    结论比 root 视角更贴近实际。不创建目录，探测文件尽力删除；
    目录不存在时用最近存在祖先目录的可写性代表"能否创建"。
    """
    exists = writable = False
    ancestor = path
    while True:
        try:
            os.stat(ancestor)
        except FileNotFoundError:
            # 只能跳过真正缺失的路径；悬空链接本身占位，mkdir 无法替换它。
            if os.path.islink(ancestor) or os.path.dirname(ancestor) == ancestor:
                break
            ancestor = os.path.dirname(ancestor)
            continue
        except OSError:
            # ENOTDIR（文件祖先）、EACCES 等不能当作缺失后继续向上放行。
            break
        if os.path.isdir(ancestor):
            exists = ancestor == path
            writable = _probe_dir_writable(ancestor)
        # 首个存在节点不是目录时同样停止，不能跳过普通文件。
        break
    return exists, writable


def _user_storage_status(users: list[dict]) -> dict:
    directory_map = parse_user_map(CONF.get("tee_save_dir_by_user"), kind="下载目录映射")
    scan_map = parse_user_map(CONF.get("library_scan_by_user"), kind="曲库重扫映射")
    global_root = str(CONF.get("tee_save_dir") or "").strip() or detect_library_dir()
    active = {str(user.get("guid") or "") for user in users}
    entries = []
    for user in users:
        guid = str(user.get("guid") or "")
        configured_root = str(directory_map.get(guid) or "")
        try:
            root = effective_user_root(CONF, guid, global_root)
        except ValueError:
            root = configured_root
        exists, writable = _fs_check_target(root) if root else (False, False)
        scan_raw = scan_map.get(guid)
        scan_mode = ("disabled" if guid in scan_map and not str(scan_raw or "").strip()
                     else "override" if guid in scan_map else "inherit")
        scan_path, scan_body = _scan_config(guid)
        state = _scan_state(guid)
        entries.append({
            "guid": guid,
            "name": str(user.get("name") or ""),
            "role": str(user.get("role") or ""),
            "root": root,
            "root_custom": bool(configured_root),
            "root_exists": exists,
            "root_writable": writable,
            "scan_mode": scan_mode,
            "scan_enabled": bool(scan_path),
            "scan_path": scan_path,
            "scan_body": scan_body,
            "scan_status": str(state.get("status") or ""),
            "scan_last_attempt": float(state.get("last_attempt") or 0.0),
            "scan_last_at": float(state.get("last_at") or 0.0),
            "scan_task_running": bool(state.get("task") and not state["task"].done()),
        })
    return {
        "enabled": bool(CONF.get("tee_save_by_user")),
        "global_root": global_root,
        "layout": download_layout(),
        "admin_configured": bool(CONF.get("scan_admin_username") and CONF.get("scan_admin_password")),
        "users": entries,
        "stale_user_guids": sorted((set(directory_map) | set(scan_map)) - active),
        # 最近一次启动的用户目录改名结果，供管理页提示重扫与人工处理冲突
        "dir_migration": dict(_USER_DIR_MIGRATION),
    }


async def _maintenance_scan_admin_test() -> tuple[int, dict]:
    try:
        await _scan_admin_session.verify(CONF)
        return 200, {"ok": True, "tested_at": time.time()}
    except ScanAuthError as exc:
        # issue #180：带上官方拒绝的 HTTP 状态或业务码，便于区分密码错误与接口异常
        return 200, {"ok": False, "error": f"管理员扫描登录失败：{exc.describe()}",
                     "stage": exc.code, "tested_at": time.time()}
    except Exception:
        return 200, {"ok": False, "error": "管理员扫描登录失败：service_unavailable",
                     "stage": "service_unavailable", "tested_at": time.time()}


async def _maintenance_llm_test() -> tuple[int, dict]:
    """同步刷新一次 .env 最新配置后，使用已保存参数执行端到端大模型测试。"""
    env_path = _env_watch_path()
    if env_path and await asyncio.to_thread(os.path.isfile, env_path):
        # 热重载会取消/刷新 asyncio 任务，仍在事件循环执行；只异步等待文件锁，
        # 不让整理曲库或下载落盘持锁时卡住其它请求。
        while not _LIBRARY_FILE_LOCK.acquire(blocking=False):
            await asyncio.sleep(0.05)
        try:
            try:
                changes = apply_env_hot_reload(env_path)
            finally:
                _LIBRARY_FILE_LOCK.release()
            _refresh_recommend_config(changes)
        except Exception as exc:
            logger.warning("[llm] manual_test_reload_failed: %s", type(exc).__name__)
    result = await dailyrec.test_llm_config(get_llm_client(app))
    return 200, result


async def _maintenance_scan_user(user_guid: str) -> tuple[int, dict]:
    try:
        users = await asyncio.to_thread(list_music_users)
    except (ValueError, OSError) as exc:
        return 503, {"ok": False, "error": str(exc)}
    if not any(str(user.get("guid") or "") == user_guid for user in users):
        return 400, {"ok": False, "error": "飞牛音乐用户不存在或已失效"}
    scan_path, scan_body = _scan_config(user_guid)
    if not scan_path:
        return 400, {"ok": False, "error": "该用户已显式禁用或未配置曲库扫描"}
    if scan_path != _ADMIN_SCAN_PATH:
        return 400, {"ok": False, "error": "自定义扫描路径仅允许由原用户播放落盘时触发"}
    if not (CONF.get("scan_admin_username") and CONF.get("scan_admin_password")):
        return 400, {"ok": False, "error": "尚未配置扫描管理员凭据"}
    try:
        headers = await _scan_admin_session.headers(CONF)
        headers["authx"] = authx_header(scan_path, scan_body)
        outcome = await _send_scan_request(get_upstream_client(app), scan_path, scan_body, headers)
    except ScanAuthError as exc:
        outcome = f"admin_{exc.code}"
    except Exception:
        outcome = "exception"
    _set_scan_slot(user_guid, last_attempt=time.monotonic(), status=outcome)
    if outcome == "ok":
        return 200, {"ok": True, "outcome": outcome, "tested_at": time.time()}
    return 200, {"ok": False, "error": f"用户扫描未确认：{outcome}",
                 "outcome": outcome, "tested_at": time.time()}


def _playback_cache_protected(candidate) -> bool:
    """完整 HLS 正在生成、租约播放或发送分片时不可回收。"""
    if candidate.kind != pbc.HLS:
        return False
    directory = os.path.abspath(candidate.path)
    if tc.playback_in_use(directory):
        return True
    return any(os.path.abspath(session.directory) == directory
               for session in tc._SESSIONS.values())


def _official_library_paths() -> set[str]:
    """只读快照官方曲库音频路径，用于确认旧试听缓存未被曲库引用。"""
    try:
        from . import maintenance
    except ImportError:
        import maintenance
    paths, _token = maintenance._db_paths(sys.modules[__name__])
    return paths


async def _run_playback_cache_cleanup(*, manual: bool, job: dict | None = None) -> None:
    async with _playback_cache_lock():
        policy = CONF.get("playback_cache_policy")
        if not manual and policy is None:
            if job is not None:
                job.update(status="done", phase="自动清理已暂停")
            return
        root = CONF.get("cache_dir") or ""
        root_abs = os.path.abspath(root)
        forbidden = [detect_library_dir(), str(CONF.get("tee_save_dir") or "").strip()]
        forbidden.extend(parse_user_map(CONF.get("tee_save_dir_by_user"), kind="下载目录映射").values())
        if job is not None:
            job.update(phase="扫描试听与转码缓存")
        result = await pbc.sweep(
            root,
            policy,
            manual=manual,
            forbidden_roots=forbidden,
            official_paths_provider=_official_library_paths,
            protected=_playback_cache_protected,
            library_lock=_LIBRARY_FILE_LOCK,
            should_continue=lambda: os.path.abspath(CONF.get("cache_dir") or "") == root_abs,
        )
        if job is not None:
            job.update(
                status="done",
                phase="清理完成",
                removed_entries=result.removed_entries,
                reclaimed_bytes=result.reclaimed_bytes,
                skipped_in_use=result.skipped_in_use,
                skipped_unsafe=result.skipped_unsafe,
                error_count=result.error_count,
                details=result.details,
            )
        logger.info(
            "playback cache cleanup manual=%s removed=%d bytes=%d in_use=%d unsafe=%d errors=%d",
            manual, result.removed_entries, result.reclaimed_bytes,
            result.skipped_in_use, result.skipped_unsafe, result.error_count,
        )


async def _playback_cache_auto_loop() -> None:
    wakeup = _register_playback_cache_scheduler()
    try:
        while True:
            wakeup.clear()
            try:
                await _run_playback_cache_cleanup(manual=False)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("playback cache auto cleanup failed", exc_info=True)
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                pass
    finally:
        _unregister_playback_cache_scheduler(wakeup)


async def _start_playback_cache_manual_clear() -> tuple[int, dict]:
    global _playback_cache_manual_task
    if _maintenance_task is not None and not _maintenance_task.done():
        return 409, {"ok": False, "error": "垃圾清理任务进行中，请稍后再试"}
    if _organize_task is not None and not _organize_task.done():
        return 409, {"ok": False, "error": "整理任务进行中，请稍后再试"}
    if _playback_cache_manual_task is not None and not _playback_cache_manual_task.done():
        running = next((job for job in _playback_cache_jobs.values()
                        if job.get("status") == "running"), None)
        if running:
            return 202, {"ok": True, "job": dict(running), "reused": True}
    job = {
        "id": uuid4().hex, "status": "running", "phase": "准备清理",
        "removed_entries": 0, "reclaimed_bytes": 0, "skipped_in_use": 0,
        "skipped_unsafe": 0, "error_count": 0, "details": [],
        "started_at": time.time(),
    }
    while len(_playback_cache_jobs) >= 10:
        _playback_cache_jobs.pop(next(iter(_playback_cache_jobs)))
    _playback_cache_jobs[job["id"]] = job

    async def run_manual():
        try:
            await _run_playback_cache_cleanup(manual=True, job=job)
        except asyncio.CancelledError:
            job.update(status="failed", phase="服务停止，清理已中断")
            raise
        except Exception as exc:  # noqa: BLE001
            job["error_count"] += 1
            job.update(status="failed", phase="清理失败")
        finally:
            job["finished_at"] = time.time()

    _playback_cache_manual_task = asyncio.create_task(run_manual(), name=job["id"])
    return 202, {"ok": True, "job": dict(job)}


async def _maintenance_request(method: str, path: str, body: dict) -> tuple[int, dict]:
    global _maintenance_task, _organize_task, _last_organize_job
    if method == "GET":
        if path == "/api/diagnostics/status":
            return 200, await _proxy_diagnostic_status()
        if path.startswith("/api/maintenance/playback-cache/clear/"):
            job = _playback_cache_jobs.get(path.rsplit("/", 1)[-1])
            if not job:
                return 404, {"ok": False, "error": "任务不存在或服务已重启，请重新执行清理"}
            return 200, {"ok": True, "job": dict(job)}
        if path == "/api/maintenance/music-users":
            try:
                users = await asyncio.to_thread(list_music_users)
                await asyncio.to_thread(migrate_public_playlist_users, users)
                values = dict(parse_env_file(_env_watch_path(), strict=True)[0])
                CONF["public_playlists_by_user"] = values.get("FNMUSIC_PUBLIC_PLAYLISTS_BY_USER", "")
            except (ValueError, OSError) as exc:
                return 503, {"ok": False, "error": str(exc)}
            return 200, {"ok": True, "users": users, "total": len(users),
                         "public_playlists_by_user": pubpl.parse_user_selections(
                             CONF.get("public_playlists_by_user"))}
        if path == "/api/maintenance/user-storage":
            try:
                users = await asyncio.to_thread(list_music_users)
                status = await asyncio.to_thread(_user_storage_status, users)
            except (ValueError, OSError) as exc:
                return 503, {"ok": False, "error": str(exc)}
            return 200, {"ok": True, **status}
        if path == "/api/maintenance/organize":
            job = _last_organize_job
            if CONF.get("tee_save_by_user"):
                return 200, {"ok": True, "requires_user": True, "root": "",
                             "layout": download_layout(),
                             "job": dict(job) if job else None}
            try:
                root = _organize_target()[0]
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc), "job": None}
            return 200, {"ok": True, "requires_user": False, "root": root,
                         "layout": download_layout(), "job": dict(job) if job else None}
        if path.startswith("/api/maintenance/organize/"):
            job = _organize_jobs.get(path.rsplit("/", 1)[-1])
            return (200, {"ok": True, "job": dict(job)}) if job else (
                404, {"ok": False, "error": "任务不存在或服务已重启，请重新执行整理"})
        job = _maintenance_jobs.get(path.rsplit("/", 1)[-1])
        return (200, {"ok": True, "job": dict(job)}) if job else (
            404, {"ok": False, "error": "任务不存在或服务已重启，请重新执行清理"})

    if method != "POST":
        return 400, {"ok": False, "error": "不支持的维护请求"}
    if path == "/api/fs-check":
        # 传输层 _validate_body 已做相同校验；此处再守一道，纵深防御。
        target = body.get("path")
        if (not isinstance(target, str) or not target.startswith("/")
                or ".." in target.split("/")
                or any(char in target for char in "\r\n\x00")):
            return 400, {"ok": False, "error": "路径必须是绝对路径且不含 .."}
        exists, writable = _fs_check_target(target)
        return 200, {"ok": True, "path": target, "exists": exists, "writable": writable}
    if path == "/api/maintenance/scan-admin-test":
        return await _maintenance_scan_admin_test()
    if path == "/api/maintenance/llm-test":
        return await _maintenance_llm_test()
    if path == "/api/maintenance/scan-user":
        user_guid = str((body or {}).get("user_guid") or "").strip()
        return await _maintenance_scan_user(user_guid)
    if path == "/api/maintenance/cleanup":
        if body != {"confirm_beta": True}:
            return 400, {"ok": False, "error": "必须明确确认 Beta 风险"}
        if _playback_cache_manual_task is not None and not _playback_cache_manual_task.done():
            return 409, {"ok": False, "error": "试听与转码缓存清理进行中，请稍后再试"}
        if _maintenance_task is not None and not _maintenance_task.done():
            job = next(j for j in _maintenance_jobs.values() if j["status"] == "running")
            return 200, {"ok": True, "job": dict(job)}
        if _organize_task is not None and not _organize_task.done():
            return 409, {"ok": False, "error": "整理任务进行中，请稍后再清理"}
        job = {"id": uuid4().hex, "status": "running", "phase": "准备扫描",
               "scanned": 0, "removed": 0, "bytes": 0, "skipped": 0,
               "errors": [], "details": [], "started_at": time.time()}
        while len(_maintenance_jobs) >= 10:
            _maintenance_jobs.pop(next(iter(_maintenance_jobs)))
        _maintenance_jobs[job["id"]] = job

        async def run_cleanup_task():
            try:
                await _run_cleanup_locked(job)
            except asyncio.CancelledError:
                job.update(status="failed", phase="服务停止，清理已中断")
                raise
            except Exception as exc:
                job["errors"].append(str(exc))
                job.update(status="failed", phase="清理失败")
            finally:
                job["finished_at"] = time.time()

        _maintenance_task = asyncio.create_task(run_cleanup_task())
        return 200, {"ok": True, "job": dict(job)}

    if path == "/api/maintenance/playback-cache/clear":
        if body != {"confirm": True} or type(body.get("confirm")) is not bool:
            return 400, {"ok": False, "error": "必须明确确认清理试听与转码缓存"}
        return await _start_playback_cache_manual_clear()

    if path != "/api/maintenance/organize":
        return 400, {"ok": False, "error": "不支持的维护请求"}
    organize_keys = {"confirm_beta", "root", "layout"}
    if (not isinstance(body, dict) or set(body) not in (organize_keys, organize_keys | {"user_guid"}) or
            body.get("confirm_beta") is not True or
            body.get("layout") not in DOWNLOAD_LAYOUTS or not isinstance(body.get("root"), str)):
        return 400, {"ok": False, "error": "整理确认参数无效"}
    user_guid = body.get("user_guid", "")
    if "user_guid" in body and (
            not isinstance(user_guid, str) or not user_guid.strip() or user_guid.strip() == "shared"
            or len(user_guid.strip()) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in user_guid)):
        return 400, {"ok": False, "error": "整理用户无效"}
    normalized_user = user_guid.strip() if isinstance(user_guid, str) else ""
    if CONF.get("tee_save_by_user") and _is_user_migrating(normalized_user):
        return 409, {"ok": False, "error": "该用户目录正在迁移确认中，请稍后再整理"}
    try:
        root, layout = _organize_target(normalized_user)
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    if body["root"] != root or body["layout"] != layout:
        return 409, {"ok": False, "error": "设置已变化，请重新确认整理"}
    if _organize_task is not None and not _organize_task.done():
        return 200, {"ok": True, "job": dict(_organize_jobs[_organize_task.get_name()])}
    if _maintenance_task is not None and not _maintenance_task.done():
        return 409, {"ok": False, "error": "清理任务进行中，请稍后再整理"}
    job = {"id": uuid4().hex, "status": "running", "phase": "准备扫描", "root": root,
           "layout": layout, "user_guid": user_guid.strip() if isinstance(user_guid, str) else "",
           "scanned": 0, "moved": 0, "unchanged": 0, "skipped": 0,
           "failed": 0, "errors": [], "details": [], "started_at": time.time()}
    while len(_organize_jobs) >= 10:
        _organize_jobs.pop(next(iter(_organize_jobs)))
    _organize_jobs[job["id"]] = job
    _last_organize_job = job

    async def run_organize_task():
        global _organize_task, _last_organize_job
        try:
            try:
                from .organize import run_organize
            except ImportError:
                from organize import run_organize
            await run_organize(sys.modules[__name__], job)
            if job["status"] != "failed":
                job.update(status="completed", phase="整理完成")
        except asyncio.CancelledError:
            job.update(status="failed", phase="服务停止，整理已中断")
            raise
        except Exception as exc:
            job["errors"].append(str(exc))
            job.update(status="failed", phase="整理失败")
            job["failed"] += 1
        finally:
            job["finished_at"] = time.time()
            _last_organize_job = job

    _organize_task = asyncio.create_task(run_organize_task(), name=job["id"])
    return 200, {"ok": True, "job": dict(job)}


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    global _LX_SCRIPT_MAP_TASK, _LIKED_EPOCH, _LIKED_BUILD_LOCK, _USER_DIR_MIGRATION
    # 安装/升级期间 venv 里包目录可能被原子替换；Python 3.11 的 FileFinder 仅按秒级
    # mtime 判断目录缓存是否过期，替换发生在同一秒内会保留缺子包的旧清单（症状：
    # 首个请求期 "No module named anyio._backends"，重试进程则正常）。服务开始对外
    # 提供请求前强制失效一次导入缓存，确保首个请求读到当前磁盘状态。
    try:
        import importlib
        importlib.invalidate_caches()
    except Exception:  # noqa: BLE001
        pass
    logger.info("=== fnmusic-ext v%s configuration ===", get_version())
    for k, v in CONF.items():
        logger.info("  %s = %s", k, _conf_log_value(k, v))
    logger.info("  llm_enabled = %s", dailyrec.llm_enabled())
    logger.info("==================================")
    # 运行环境快照（issue 诊断 + 日志导出）：宿主视角落 proxy.log 与 env_snapshot.txt
    for line in env_snapshot_lines("host"):
        logger.info(line)
    write_env_snapshot("host")
    # 版本变化失效当日推荐缓存（issue #49）：升级重启后旧歌单曲目的音源侧
    # songInfo 反查全冷，重建才能进持久层，不留"第二天才好"的空窗
    _sync_recommend_version_marker()
    if _background_jobs_enabled():
        try:
            await asyncio.to_thread(initialize_netease_playlist_users)
            _refresh_recommend_config(apply_env_hot_reload())
        except (ValueError, OSError):
            logger.warning("网易账号歌单用户名单未初始化，将重试")
        await _try_migrate_public_playlist_users()

    sweeper_task = None
    log_task = None
    env_task = None
    liked_task = None
    migration_task = None
    migration_stop = threading.Event()
    startup_stopping = asyncio.Event()
    listener_ready = asyncio.Event()
    takeover_managed = os.environ.get("FNMUSIC_TAKEOVER_MANAGED") == "1"
    fastapi_app.state.takeover_listener_ready = listener_ready
    if not takeover_managed:
        listener_ready.set()
    playback_cache_task = None
    created_upstream = False
    created_musicdl = False
    created_musicbox = False
    created_lx = False
    created_llm = False

    if getattr(fastapi_app.state, "upstream_client", None) is None:
        fastapi_app.state.upstream_client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"]),
            base_url="http://unix",
            timeout=30.0,
        )
        created_upstream = True

    if getattr(fastapi_app.state, "musicdl_client", None) is None:
        fastapi_app.state.musicdl_client = httpx.AsyncClient(
            base_url=CONF["musicdl_url"],
            timeout=45.0,
        )
        created_musicdl = True

    mb_client = getattr(fastapi_app.state, "musicbox_client", None)
    ne_client = getattr(fastapi_app.state, "netease_client", None)
    if mb_client is not None:
        fastapi_app.state.netease_client = mb_client
    elif ne_client is not None:
        fastapi_app.state.musicbox_client = ne_client
    else:
        base_url = CONF.get("netease_url") or CONF.get("musicbox_url", "http://127.0.0.1:8770")
        client = httpx.AsyncClient(
            base_url=base_url,
            timeout=20.0,
        )
        fastapi_app.state.netease_client = client
        fastapi_app.state.musicbox_client = client
        created_musicbox = True

    if getattr(fastapi_app.state, "lx_client", None) is None:
        fastapi_app.state.lx_client = httpx.AsyncClient(
            base_url=CONF["lx_url"],
            timeout=25.0,
        )
        created_lx = True

    if getattr(fastapi_app.state, "llm_client", None) is None:
        fastapi_app.state.llm_client = httpx.AsyncClient(timeout=dailyrec.LLM_TIMEOUT_S)
        created_llm = True

    maintenance_server = None

    async def after_listen(action, *args):
        # 读官方库会临时改变进程有效身份，不能与 Uvicorn 创建和设置监听套接字并发。
        await listener_ready.wait()
        if not startup_stopping.is_set():
            await action(*args)

    def start_background(action, *args):
        if takeover_managed:
            return asyncio.create_task(after_listen(action, *args))
        return asyncio.create_task(action(*args))

    async def migrate_after_takeover(users):
        if takeover_managed and users:
            # 首次探活时官方套接字可能还未移动到上游位置，等待接管发布后再判断曲库能否跟随。
            deadline = time.monotonic() + 45
            while not migration_stop.is_set() and time.monotonic() < deadline:
                if await asyncio.to_thread(_official_music_reachable):
                    break
                try:
                    await asyncio.wait_for(startup_stopping.wait(), timeout=0.2)
                except asyncio.TimeoutError:
                    pass
        if not migration_stop.is_set():
            await _migrate_user_dirs_on_startup(users, stop_event=migration_stop)

    async def maintenance_after_listen(method, path, body):
        await listener_ready.wait()
        if startup_stopping.is_set():
            return 503, {"ok": False, "error": "服务正在停止"}
        return await _maintenance_request(method, path, body)

    if _background_jobs_enabled():
        try:
            from . import maintenance_socket
        except ImportError:
            import maintenance_socket
        try:
            maintenance_server = await maintenance_socket.start(
                asyncio.get_running_loop(), maintenance_after_listen)
        except OSError as exc:
            logger.warning("Maintenance socket unavailable: %s", exc)

    # root-only 初始化已完成：先以 root 探测曲库目录（music.db 可能仅 root 可读），
    # 再降权；_drop_privileges 会把暂存 socket 目录交给目标用户，uvicorn 在
    # lifespan 结束后 bind --uds 才不会 EACCES。
    detect_library_dir()
    _drop_privileges()

    # 后台任务在降权之后创建，避免首个 await 期间以 root 写用户目录。
    if _background_jobs_enabled():
        # 目录名表在降权后同步读取（毫秒级只读库），确保首笔保存即掌握期望目录名
        users = await _load_user_dir_names_on_startup()
        # 目录迁移移到后台任务，避免网络挂载改名或官方库等待阻塞 uvicorn 就绪检查
        if users:
            _USER_DIR_MIGRATION = {
                "running": True, "at": time.time(),
                "migrated": [], "conflicts": [], "deferred": [], "skipped_remote": [],
                "rewritten_refs": 0, "scan_requested": False,
            }
        migration_task = start_background(migrate_after_takeover, users)
        sweeper_task = start_background(_lyric_orphan_sweeper)
        log_task = start_background(_log_retention_loop)
        if CONF.get("env_watch", True):
            env_task = start_background(_env_watch_loop)
        liked_task = start_background(_liked_scheduler_loop, fastapi_app)
        playback_cache_task = start_background(_playback_cache_auto_loop)

    # 预热 平台→激活脚本名 映射：首次搜索的标记渲染是同步读缓存，映射刷新又是
    # 搜索触发的后台任务，冷启动时来不及完成，第一屏会全部退回 [lx-平台]。
    # 启动即拉一次（失败静默，搜索路径自带兜底与 TTL 重试）。
    if CONF.get("lx_enabled"):
        _LX_SCRIPT_MAP_TASK = asyncio.create_task(
            refresh_lx_script_map(get_lx_client(fastapi_app))
        )
        _LX_SCRIPT_MAP_TASK.add_done_callback(_finish_lx_script_map_refresh)

    try:
        yield
    finally:
        # 在恢复 root 之前唤醒并等待后台迁移线程优雅结束，保证必要回退在运行身份下完成
        migration_stop.set()
        startup_stopping.set()
        listener_ready.set()
        if migration_task is not None and not migration_task.done():
            await asyncio.gather(migration_task, return_exceptions=True)
        if hasattr(os, "seteuid") and os.geteuid() != 0:
            try:
                os.setegid(0)
                os.seteuid(0)
            except OSError as exc:
                logger.warning("could not re-raise for shutdown: %s", exc)
        if maintenance_server is not None:
            await maintenance_socket.stop(maintenance_server)
        if _maintenance_task is not None and not _maintenance_task.done():
            _maintenance_task.cancel()
            await asyncio.gather(_maintenance_task, return_exceptions=True)
        if _organize_task is not None and not _organize_task.done():
            _organize_task.cancel()
            await asyncio.gather(_organize_task, return_exceptions=True)
        scan_tasks = []
        if _scan_task is not None and not _scan_task.done():
            scan_tasks.append(_scan_task)
        for state in _scan_state_by_user.values():
            task = state.get("task")
            if task is not None and not task.done():
                scan_tasks.append(task)
        for task in scan_tasks:
            task.cancel()
        if scan_tasks:
            await asyncio.gather(*scan_tasks, return_exceptions=True)
        _scan_state_by_user.clear()
        await _scan_admin_session.close()
        await pubpl.shutdown()
        await playlistsearch.shutdown()
        lx_tasks = _cancel_lx_resolutions()
        if lx_tasks:
            await asyncio.gather(*lx_tasks, return_exceptions=True)
        netease_tasks = _cancel_netease_resolutions()
        netease_tasks = [task for task in netease_tasks if task.get_loop() is asyncio.get_running_loop()]
        if netease_tasks:
            await asyncio.gather(*netease_tasks, return_exceptions=True)
        tasks = [entry["task"] for entry in _SEARCH_CACHE.values() if entry.get("task") and not entry["task"].done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if sweeper_task:
            sweeper_task.cancel()
            await asyncio.gather(sweeper_task, return_exceptions=True)
        if playback_cache_task:
            playback_cache_task.cancel()
            await asyncio.gather(playback_cache_task, return_exceptions=True)
        if _playback_cache_manual_task is not None and not _playback_cache_manual_task.done():
            _playback_cache_manual_task.cancel()
            await asyncio.gather(_playback_cache_manual_task, return_exceptions=True)
        if env_task:
            env_task.cancel()
            await asyncio.gather(env_task, return_exceptions=True)
        if log_task:
            log_task.cancel()
            await asyncio.gather(log_task, return_exceptions=True)
        if liked_task:
            liked_task.cancel()
            await asyncio.gather(liked_task, return_exceptions=True)
        _LIKED_EPOCH += 1
        liked_builds = list(_LIKED_TASKS.values())
        _LIKED_TASKS.clear()
        for task in liked_builds:
            task.cancel()
        if liked_builds:
            await asyncio.gather(*liked_builds, return_exceptions=True)
        _LIKED_BUILD_LOCK = None
        map_task = _LX_SCRIPT_MAP_TASK
        _LX_SCRIPT_MAP_TASK = None
        if map_task is not None and map_task.get_loop() is asyncio.get_running_loop():
            map_task.cancel()
            await asyncio.gather(map_task, return_exceptions=True)
        try:
            await tc.shutdown_all()
        except Exception:  # noqa: BLE001
            pass
        if created_upstream and getattr(fastapi_app.state, "upstream_client", None):
            await fastapi_app.state.upstream_client.aclose()
            fastapi_app.state.upstream_client = None
        if created_musicdl and getattr(fastapi_app.state, "musicdl_client", None):
            await fastapi_app.state.musicdl_client.aclose()
            fastapi_app.state.musicdl_client = None
        if created_musicbox:
            c = getattr(fastapi_app.state, "netease_client", None) or getattr(fastapi_app.state, "musicbox_client", None)
            if c:
                await c.aclose()
            fastapi_app.state.netease_client = None
            fastapi_app.state.musicbox_client = None
        if created_lx and getattr(fastapi_app.state, "lx_client", None):
            await fastapi_app.state.lx_client.aclose()
            fastapi_app.state.lx_client = None
        if created_llm and getattr(fastapi_app.state, "llm_client", None):
            await fastapi_app.state.llm_client.aclose()
            fastapi_app.state.llm_client = None


app = FastAPI(title="fnmusic-ext", lifespan=lifespan)


async def _proxy_diagnostic_status() -> dict:
    """只通过私有维护 socket 提供；核对实际官方入口，而非仅看进程存活。"""
    async def target():
        try:
            transport = httpx.AsyncHTTPTransport(uds="/var/run/trim_music.socket")
            async with httpx.AsyncClient(transport=transport, base_url="http://unix",
                                         timeout=1.0) as client:
                resp = await client.get("/_ext/livez")
                data = resp.json() if resp.status_code == 200 else {}
                owned = (isinstance(data, dict) and data.get("service") == "fnmusic-ext"
                         and data.get("pid") == os.getpid())
                return {"status": "ok" if owned else "mismatch", "http_status": resp.status_code}
        except Exception as exc:
            return {"status": "unreachable", "error": type(exc).__name__}

    async def upstream():
        try:
            resp = await get_upstream_client(app).get(
                "/music/api/v1/search/track?keyword=healthz_probe", timeout=1.0)
            return {"status": "ok" if resp.status_code < 500 else "fail",
                    "http_status": resp.status_code}
        except Exception as exc:
            return {"status": "unreachable", "error": type(exc).__name__}

    # 总预算也覆盖响应正文读取与清理；不进行音源搜索、不使用用户登录态。
    try:
        takeover, official = await asyncio.wait_for(asyncio.gather(target(), upstream()), 2.0)
    except TimeoutError:
        takeover = official = {"status": "unknown", "error": "TimeoutError"}
    return {"ok": True, "pid": os.getpid(), "version": get_version(),
            "checked_at": int(time.time()), "takeover": takeover, "upstream": official,
            "providers": [name for name, key in (("musicdl", "musicdl_enabled"),
                          ("netease", "netease_enabled"), ("musicbox", "netease_enabled"), ("lxmusic", "lx_enabled")) if CONF.get(key)],
            "search_timeout_s": CONF["search_timeout"]}


@app.middleware("http")
async def log_client_requests(request: Request, call_next):
    """记录 /music/ 请求的方法/路径/状态/UA/耗时/Host/XFF，供 App 端兼容问题远程定位。

    不记 query（guid 无必要），UA 折叠空白并截断；host/xff 用于反代场景诊断
    （issue #49 外网反代后不能播/无封面），格式与 takeover 日志白名单对齐。
    """
    started = time.monotonic()
    search = (request.url.path == "/music/api/v1/search/track"
              or request.url.path.startswith("/music/api/v1/search/track/"))
    diagnostic = {"id": uuid4().hex[:12], "outcome": "unclassified"} if search else None
    token = None
    if diagnostic is not None:
        request.state.search_diagnostic = diagnostic
        token = _SEARCH_DIAG_ID.set(diagnostic["id"])
        fn_diag(logger, "search_received", id=diagnostic["id"], pid=os.getpid(),
                query_chars=len(extract_keyword(request)),
                musicdl=bool(CONF.get("musicdl_enabled")),
                netease=bool(CONF.get("netease_enabled")),
                musicbox=bool(CONF.get("netease_enabled")), lx=bool(CONF.get("lx_enabled")))
    try:
        response = await call_next(request)
    except BaseException as exc:
        if diagnostic is not None:
            fn_diag(logger, "search_finished", id=diagnostic["id"],
                    outcome="cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                    error=type(exc).__name__, ms=int((time.monotonic() - started) * 1000))
        raise
    finally:
        if token is not None:
            _SEARCH_DIAG_ID.reset(token)
    if diagnostic is not None:
        fn_diag(logger, "search_finished", **diagnostic, status=response.status_code,
                ms=int((time.monotonic() - started) * 1000))
    if request.url.path.startswith("/music/"):
        ua = re.sub(r"\s+", " ", request.headers.get("user-agent") or "-")[:100]
        host = re.sub(r"\s+", " ", request.headers.get("host") or "-")[:80]
        xff = "yes" if request.headers.get("x-forwarded-for") else "no"
        logger.info(
            "client request %s %s status=%s ua=%s ms=%d host=%s xff=%s",
            request.method,
            request.url.path,
            response.status_code,
            ua,
            (time.monotonic() - started) * 1000,
            host,
            xff,
        )
    return response


@app.get("/_ext/livez")
async def ext_livez(request: Request):
    ready = getattr(request.app.state, "takeover_listener_ready", None)
    if ready is not None:
        ready.set()
    return {"ok": True, "service": "fnmusic-ext", "pid": os.getpid()}


@app.get("/_ext/healthz")
async def ext_healthz(request: Request):
    async def probe(name: str, client: httpx.AsyncClient, path: str) -> dict:
        try:
            response = await asyncio.wait_for(client.get(path, timeout=2.0), timeout=2.4)
            healthy = response.status_code < 500 if name == "upstream" else response.status_code == 200
            detail: dict = {"status": "ok" if healthy else "fail", "http_status": response.status_code}
            if name != "upstream" and healthy:
                try:
                    payload = response.json()
                    if isinstance(payload, dict):
                        detail["dependency"] = payload
                        if payload.get("ok") is False:
                            detail["status"] = "fail"
                    else:
                        detail["status"] = "fail"
                except ValueError:
                    detail["status"] = "fail"
                    detail["error"] = "invalid health JSON"
            return detail
        except Exception as exc:
            return {"status": "fail", "error": type(exc).__name__}

    checks = [("upstream", True, get_upstream_client, "/music/api/v1/search/track?keyword=healthz_probe"),
              ("musicdl", CONF.get("musicdl_enabled"), get_musicdl_client, "/healthz"),
              # 网易云歌单常驻：netease 非当前音源时仍是健康检查的一部分（issue #38）
              ("netease", _netease_runtime_usable(), get_netease_client, "/healthz"),
              ("lxmusic", CONF.get("lx_enabled"), get_lx_client, "/healthz")]
    enabled = [(name, getter, path) for name, on, getter, path in checks if on]
    results = await asyncio.gather(*(probe(name, getter(request.app), path) for name, getter, path in enabled))
    details = {name: {"status": "disabled"} for name, on, _, _ in checks if not on}
    details.update({name: result for (name, _, _), result in zip(enabled, results)})
    statuses = {name: value["status"] for name, value in details.items()}
    if "netease" in statuses:
        statuses["musicbox"] = statuses["netease"]
        details["musicbox"] = details["netease"]
    failed = [name for name, status in statuses.items() if status == "fail" and name != "musicbox"]
    source_ok = any(statuses[name] == "ok" for name in ("musicdl", "netease", "lxmusic"))
    return {"ok": statuses["upstream"] == "ok" and source_ok, "version": get_version(),
            **statuses, "llm": "enabled" if dailyrec.llm_enabled() else "disabled",
            "recommend": {
                "mode": ("per-user: llm -> local-random" if dailyrec.llm_daily_enabled()
                         else "per-user: source-slot -> llm -> local-random"),
                # 推荐口径：每日/热门仍只随当前音源构建（常驻不并入网易），
                # 与上方 musicbox 探活口径（_netease_runtime_usable）区分
                "netease": bool(CONF.get("netease_enabled")),
                "lx": bool(CONF.get("lx_enabled")),
                "llm": "enabled" if dailyrec.llm_enabled() else "disabled",
                "source_slot_claimed": dailyrec.source_slot_claimed(),
                "recent": dailyrec.last_recommend_summary(),
                # issue #83：每日 token 用量与最近失败原因（llm_usage 账本）
                "llm_usage": dailyrec.llm_usage_summary(),
            },
            "degraded": bool(failed), "failures": failed, "details": details}


@app.get("/music/api/v1/search/track")
@app.get("/music/api/v1/search/track/{subpath:path}")
async def search_track(request: Request):
    diagnostic = getattr(request.state, "search_diagnostic", {})
    upstream_client = get_upstream_client(request.app)
    musicdl_client = get_musicdl_client(request.app)
    netease_client = get_netease_client(request.app)
    musicbox_client = netease_client
    keyword = extract_keyword(request)
    if keyword:
        _note_user_keyword(_credential_scope(request), keyword)

    web_window = _is_unpaged_web_track_search(request)
    page_str = request.query_params.get("page")
    try:
        page = int(page_str) if page_str else 1
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1

    size_str = request.query_params.get("size")
    default_size = 50
    if "page" not in request.query_params and "size" not in request.query_params:
        if web_window:
            # 官方网页单曲不翻页：单次返回上限由配置决定（issue #139）
            default_size = int(CONF.get("web_search_result_limit") or 50)
        elif music_compat.supports_search_default_100():
            default_size = 100
    try:
        size = int(size_str) if size_str else default_size
    except (TypeError, ValueError):
        size = 50
    if size < 1:
        size = 50
    # 窗口策略取证：web_config=网页无参走配置；explicit=客户端显式分页；
    # legacy_default=无法识别的客户端沿用版本默认（50/100）。
    diagnostic["window_policy"] = (
        "web_config" if web_window
        else "explicit" if ("page" in request.query_params or "size" in request.query_params)
        else "legacy_default")

    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)

    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        diagnostic["outcome"] = "upstream_http"
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        diagnostic["outcome"] = "upstream_invalid_json"
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        diagnostic["outcome"] = "upstream_rejected"
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    if not keyword:
        diagnostic["outcome"] = "no_keyword"
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    scope = _credential_scope(request)
    if _USER_SEARCH_WORD.get(scope) != keyword:
        diagnostic["outcome"] = "superseded"
        if web_window:
            # 网页无参请求即使被新关键词取代，也只交付窗口内的官方结果
            _cap_official_search_echo(upstream_json, size)
        return JSONResponse(content=disguise_client_json(upstream_json), status_code=upstream_resp.status_code, headers=resp_headers)

    key = _search_scope(request) + ":" + keyword
    _clean_search_cache()
    entry = _SEARCH_CACHE.get(key)
    if entry is not None:
        task = entry.get("task")
        if (entry.get("abandoned") or entry.get("superseded")
                or ((not task or task.done()) and time.time() - entry["ts"] >= _search_ttl(entry))):
            # 每轮独立：即使旧轮还在取消收尾，也立刻换新 dict；不继承条目、
            # 分页游标、取尽或失败标记，旧任务迟到写入只会触及旧 dict。
            ext_task = entry.get("extend_task")
            if ext_task and not ext_task.done():
                ext_task.cancel()
            entry = None
    if entry is None:
        entry = {"items": [], "ts": 0, "keyword": keyword,
                 "scope": _search_scope(request), "credentials": scope, "config": _source_config(), "task": None,
                 # 深分页游标：deep_round=已取到的源页轮次（首轮聚合即第 1 页）；
                 # exhausted=已取尽的源；extend_task=进行中的增量取页任务
                 "deep_round": 1, "exhausted": set(), "extend_task": None}
        _set_search_cache(key, entry)
    entry["gen"] = _USER_SEARCH_GEN.get(scope, 0)
    entry["superseded"] = False
    entry["accessed"] = time.time()
    task = entry.get("task")
    diagnostic["cache"] = bool(task and task.done() and entry.get("ts"))
    if (not task or task.done()) and time.time() - entry["ts"] >= _search_ttl(entry):
        # 走到这里的一定是刚换上的新轮（ts=0 必然过期）或首次创建：启动聚合
        task = asyncio.create_task(_aggregate_search(request, keyword, entry))
        entry["task"] = task
    # 在线搜索只有一个超时。有在线条目就立刻回复（本地在前、在线在后）；
    # 到点仍没有，就放弃这次还没回来的结果，只交本地列表。
    if task and not task.done():
        budget = max(0.05, float(CONF["search_timeout"])) + max(0.0, float(CONF.get("search_debounce_s") or 0))
        deadline = asyncio.get_running_loop().time() + budget
        entry["waiters"] = entry.get("waiters", 0) + 1
        abandon = False
        try:
            while not task.done() and asyncio.get_running_loop().time() < deadline:
                if entry.get("items"):
                    break
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await asyncio.wait({task}, timeout=min(0.05, remaining))
            abandon = not entry.get("items") and not task.done()
        except asyncio.CancelledError:
            abandon = not entry.get("items")
            raise
        finally:
            entry["waiters"] -= 1
            if abandon and not entry["waiters"]:
                entry["abandoned"] = True
                entry["items"] = []
                entry["partial"] = True
                entry["ts"] = 0
                # Cancellation cleanup is not part of the response budget.
                # New requests replace this round without awaiting task.done().
                task.cancel()
    local_list = ensure_search_list(upstream_json)
    local_keys = {(title_from_track(x), artist_from_track(x)) for x in local_list}
    total_online = sum(1 for x in entry["items"] if (title_from_track(x), artist_from_track(x)) not in local_keys)
    original_total = upstream_json.get("data", {}).get("total", len(local_list))
    if not isinstance(original_total, int):
        original_total = len(local_list)
    # 官方搜索越界页不返回空列表而是钳制回第 1 页（total=4 时 page=2 仍返回
    # 同样 4 条，收藏/歌单条目接口无此行为）。本页全局起点已越过官方段时必须
    # 清空官方列表，否则官方条目会拼上在线切片在每个后续页重复出现。
    if (page - 1) * size >= original_total and local_list:
        local_list.clear()
    # 官方搜索忽略 size 全量返回结果集（total=11 时 size=10 的 page=1/2 均返回
    # 同样 11 条，2026-09-25 官方更新实测）：返回条数超过单页窗口说明拿到的是
    # 全量列表而非请求页，按请求窗口原地切片，保证本地段全局分页不跨页重复。
    if len(local_list) > size:
        win_start = (page - 1) * size
        local_list[:] = local_list[win_start:win_start + size]
    # 深分页：本页在线段末尾越过在线池时，向未取尽的源增量取下一页填满本页
    # （本地优先布局不变）。池增长后 total_online 需按新池重算。
    if CONF.get("search_deep_page"):
        need_end = max(0, page * size - original_total)
        if need_end > len(entry["items"]):
            await _wait_deep_pages(request, keyword, entry, need_end)
            total_online = sum(1 for x in entry["items"] if (title_from_track(x), artist_from_track(x)) not in local_keys)
    # 本地优先全局布局：本地条目占据全局前 local_total 位，在线条目紧随其后。
    # 本页在线切片 = 全局分页区间与在线区间的交集；纯本地页（区间未触及在线段）
    # 在线切片为空，上游结果原样透传，只有 total 计入在线条数驱动客户端继续翻页。
    selected = _online_window(entry, page, size, original_total)
    diagnostic.update(outcome="abandoned" if entry.get("abandoned") else
                      "superseded" if entry.get("superseded") else "merged",
                      local=len(local_list), online_pool=total_online,
                      partial=bool(entry.get("partial")), page=page, size=size)
    merged = merge_online_tracks(upstream_json, selected, page=1, size=size, selected=True)
    diagnostic["online_page"] = max(0, len(ensure_search_list(merged)) - diagnostic["local"])
    merged["data"]["total"] = original_total + total_online
    # 预取下一页的在线段：源未取尽且池未填满时后台先取一轮，连续翻页零等待。
    # 网页无参请求不会翻页，跳过预取，避免只为不存在的下一页打上游。
    if CONF.get("search_deep_page") and not web_window:
        _schedule_deep_prefetch(request, keyword, entry, max(0, (page + 1) * size - original_total))
    fav_set = await _online_favorite_set(request)
    if fav_set and isinstance(merged.get("data"), dict) and isinstance(merged["data"].get("list"), list):
        for it in merged["data"]["list"]:
            if isinstance(it, dict) and str(it.get("guid") or "") in fav_set:
                it["isFavorite"] = True
    return JSONResponse(content=disguise_client_json(merged), status_code=upstream_resp.status_code, headers=resp_headers)


async def _aggregate_search(request: Request, keyword: str, entry: dict) -> None:
    scope = entry.get("credentials") or _credential_scope(request)
    if _user_search_stale(entry, scope):
        entry["items"] = []
        entry["superseded"] = True
        entry["ts"] = 0
        return
    window = await _wait_search_debounce(scope)
    if _user_search_stale(entry, scope) or (window is not None and _SEARCH_DEBOUNCE.get(scope) is not window):
        entry["items"] = []
        entry["superseded"] = True
        entry["ts"] = 0
        return
    token = _FETCH_SCOPE.set(scope)
    factories = []
    factory_names = {}
    if CONF.get("netease_enabled"):
        factories.append(lambda: fetch_netease_search(get_netease_client(request.app), keyword, CONF["netease_search_limit"]))
        factory_names[factories[-1]] = "netease"
    if CONF.get("musicdl_enabled"):
        factories.append(lambda: fetch_musicdl_search(get_musicdl_client(request.app), keyword, CONF["online_limit"]))
        factory_names[factories[-1]] = "musicdl"
    if CONF.get("lx_enabled"):
        factories.append(lambda: fetch_lx_search(get_lx_client(request.app), keyword, CONF["lx_search_limit"]))
        factory_names[factories[-1]] = "lxmusic"
    tasks = [asyncio.create_task(factory()) for factory in factories]
    task_factory = dict(zip(tasks, factories))
    task_started = {task: time.monotonic() for task in tasks}
    pending = set(tasks)
    partial = False
    retries = 0
    failed = []
    results: dict[asyncio.Task, list] = {}
    try:
        deadline = asyncio.get_running_loop().time() + max(0.05, float(CONF["search_timeout"]))
        while pending and not _user_search_stale(entry, scope):
            done, pending = await asyncio.wait(pending, timeout=max(0, deadline - asyncio.get_running_loop().time()), return_when=asyncio.FIRST_COMPLETED)
            if not done:
                partial = True
                break
            for task in tasks:
                if task not in done:
                    continue
                try:
                    data = task.result()
                except Exception:
                    data = None
                if entry.get("abandoned") or data is _SUPERSEDED or _user_search_stale(entry, scope):
                    if data is _SUPERSEDED or _user_search_stale(entry, scope):
                        entry["superseded"] = True
                    entry["items"] = []
                    results[task] = []
                    continue
                hard_failure = data is None or bool(getattr(data, "partial", False)) or (isinstance(data, dict) and bool(data.get("errors") or data.get("ok") is False))
                partial |= hard_failure
                if hard_failure:
                    failed.append(task_factory[task])
                items = data.get("items", []) if isinstance(data, dict) else (data or [])
                fn_diag(logger, "search_source", id=_SEARCH_DIAG_ID.get(),
                        source=factory_names[task_factory[task]], count=len(items),
                        partial=hard_failure, retry=retries,
                        ms=int((time.monotonic() - task_started[task]) * 1000))
                results[task] = items
                if not entry["items"]:
                    ordered = [item for source_task in tasks for item in results.get(source_task, [])]
                else:
                    ordered = entry["items"] + items
                entry["items"] = deduplicate_online_items(ordered)[:2000]
            if (not pending and not entry["items"] and failed
                    and not entry.get("abandoned") and not _user_search_stale(entry, scope)
                    and retries < max(0, min(1, int(CONF.get("search_empty_retry", 1))))):
                delay = max(0.0, float(CONF.get("search_empty_retry_delay", 1.2)))
                if deadline - asyncio.get_running_loop().time() > delay:
                    logger.info("搜索首屏空结果触发重试: attempt=%d", retries + 1)
                    await asyncio.sleep(delay)
                    if _user_search_stale(entry, scope) or entry.get("abandoned"):
                        break
                    new_tasks = [asyncio.create_task(factory()) for factory in failed]
                    task_factory.update(zip(new_tasks, failed))
                    task_started.update((task, time.monotonic()) for task in new_tasks)
                    tasks.extend(new_tasks)
                    pending = set(new_tasks)
                    failed = []
                    retries += 1
        if retries:
            logger.info("搜索首屏重试结束: items=%d", len(entry["items"]))
        if entry.get("abandoned") or _user_search_stale(entry, scope):
            entry["items"] = []
            if _user_search_stale(entry, scope):
                entry["superseded"] = True
                entry["ts"] = 0
            else:
                # 放弃轮不落缓存时间戳：保持 ts=0，同词下一次请求立即可重试
                entry["partial"] = True
            return
        entry["partial"] = partial
        # 全源失败（source busy/熔断/异常）交回的 0 条不是真"无结果"：不落缓存时间戳，
        # 同词紧跟着重搜会立即重新聚合，而不是吃 10 秒空缓存一直返回空。
        entry["ts"] = 0 if partial and not entry.get("items") else time.time()
    finally:
        _FETCH_SCOPE.reset(token)
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            if entry.get("abandoned"):
                entry["items"] = []
                # 不落缓存时间戳：放弃轮保持立即可重试，旧轮收尾不清空新轮
                entry["partial"] = True


def _online_window(entry: dict, page: int, size: int, local_total: int) -> list[dict]:
    """本地优先布局下取本页的在线切片。

    全局布局：[本地 0..local_total) [在线 local_total..local_total+len(items))。
    本页全局区间 = [(page-1)*size, page*size)；与在线段求交集后映射到 items 下标。
    items 只追加不重排，同一 (page,size,local_total) 的切片稳定；items 后续
    增长只会让更靠后的页多出条目（已返回页的前缀不动）。
    """
    start_global = (page - 1) * size
    end_global = page * size
    start = max(0, start_global - local_total)
    end = max(0, end_global - local_total)
    if start >= end:
        return []
    window = [item for item in entry["items"][start:end] if _source_enabled(online_guid_from_item(item))]
    return window


def _deep_sources_available(entry: dict) -> bool:
    """深分页是否还有可取的源：启用且未取尽，且未达 max_pages 封顶。"""
    if int(entry.get("deep_round") or 1) >= max(1, int(CONF.get("search_deep_max_pages") or 10)):
        return False
    exhausted = entry.get("exhausted") or set()
    for name in ("netease", "lx"):
        if CONF.get(f"{name}_enabled") and name not in exhausted:
            return True
    return False


async def _extend_search(request: Request, keyword: str, entry: dict) -> None:
    """深分页增量取页：向未取尽的在线源取下一页并追加进在线池。

    只追加不重排（_online_window 的前缀稳定承诺）。取尽判定：某源本轮
    返回空列表，或去重后对池 0 新增（上游开始重复自身）。musicdl 库无
    分页参数，不参与深分页。绕过代理侧取消门——翻页是用户主动行为；
    lx 请求仍带 scope 头，lx 服务端的同词取消门自然生效。
    """
    scope = entry.get("credentials") or _credential_scope(request)
    round_no = int(entry.get("deep_round") or 1)
    if _user_search_stale(entry, scope):
        return
    if round_no >= max(1, int(CONF.get("search_deep_max_pages") or 10)):
        entry.setdefault("exhausted", set()).update({"netease", "lx"})
        return
    token = _FETCH_SCOPE.set(scope)
    try:
        fetches: list[tuple[str, Any]] = []
        exhausted = entry.setdefault("exhausted", set())
        cursors = entry.setdefault("deep_cursors", {})
        seen_ids = entry.setdefault("source_seen_ids", {})

        if CONF.get("netease_enabled") and "netease" not in exhausted:
            limit = int(CONF["netease_search_limit"])
            n_cursor = cursors.get("netease", 1)
            fetches.append(("netease", _netease_search_request(
                get_netease_client(request.app), keyword, limit, offset=n_cursor * limit)))
        if CONF.get("lx_enabled") and "lx" not in exhausted:
            lx_cursor = cursors.get("lx", 1)
            fetches.append(("lx", _lx_search_request(
                get_lx_client(request.app), keyword, CONF["lx_search_limit"], None, scope, page=lx_cursor + 1)))
        if not fetches:
            return
        results = await asyncio.gather(*[coro for _, coro in fetches], return_exceptions=True)
        if _user_search_stale(entry, scope):
            return
        merged = list(entry["items"])
        for (name, _), result in zip(fetches, results):
            if isinstance(result, BaseException) or result is None:
                # 瞬时失败不判取尽，下一轮重试当前游标
                logger.warning("deep page fetch %s failed: %s", name, result)
                continue
            items = result if isinstance(result, list) else []
            if not items:
                exhausted.add(name)
                continue

            prev_seen = seen_ids.setdefault(name, set())
            item_ids = {it.get("id") or (title_from_track(it), artist_from_track(it)) for it in items}
            if item_ids and item_ids.issubset(prev_seen):
                # 该源自身已开始重复，判定该源已到末尾取尽
                exhausted.add(name)
                continue
            prev_seen.update(item_ids)

            # 该源成功获取新数据，推进该源的独立游标
            cursors[name] = cursors.get(name, 1) + 1

            merged = deduplicate_online_items(merged + items)[:2000]

        if len(merged) >= 2000:
            exhausted.update({"netease", "lx"})
        entry["items"] = merged
        entry["deep_round"] = round_no + 1
        entry["accessed"] = time.time()
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("deep page extend failed for %r: %s", keyword, e)
    finally:
        _FETCH_SCOPE.reset(token)


async def _wait_deep_pages(request: Request, keyword: str, entry: dict, need_end: int) -> None:
    """确保在线池覆盖到 need_end：创建/加入增量任务并在预算内等待填满。

    到点没填满就交现有切片（短页自愈：total 仍大于客户端已见条数，下次
    翻页会再次触发）。首屏聚合仍在跑时先等它交卷，避免增量页与首屏页
    乱序（聚合的最后写回会覆盖增量结果）。
    """
    if not entry.get("items"):
        # 首屏池还空（聚合被放弃/超时）：深取第 2 页会留下永久空洞，不做
        return
    agg = entry.get("task")
    if agg and not agg.done():
        await asyncio.wait({agg}, timeout=min(10.0, max(0.05, float(CONF["search_timeout"]))))
    deadline = asyncio.get_running_loop().time() + min(10.0, max(0.05, float(CONF["search_timeout"])))
    while len(entry["items"]) < need_end and _deep_sources_available(entry):
        task = entry.get("extend_task")
        if not task or task.done():
            task = asyncio.create_task(_extend_search(request, keyword, entry))
            entry["extend_task"] = task
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.wait({task}, timeout=min(0.05, remaining))


def _schedule_deep_prefetch(request: Request, keyword: str, entry: dict, next_need: int) -> None:
    """预取：下一页的在线段未填满且源未取尽时后台先取一轮，连续翻页零等待。"""
    if not entry.get("items") or next_need <= len(entry["items"]):
        return
    if not _deep_sources_available(entry):
        return
    task = entry.get("extend_task")
    if task and not task.done():
        return
    entry["extend_task"] = asyncio.create_task(_extend_search(request, keyword, entry))


@app.get("/music/api/v1/search/suggest")
@app.get("/music/api/v1/search/suggest/{subpath:path}")
async def search_suggest(request: Request):
    if not CONF["merge_suggest"]:
        return await forward_to_upstream(request, get_upstream_client(request.app))

    upstream_client = get_upstream_client(request.app)
    musicdl_client = get_musicdl_client(request.app)
    keyword = extract_keyword(request)

    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)

    musicdl_task: asyncio.Task | None = None
    suggest_scope = _FETCH_SCOPE.set(_credential_scope(request) + ":suggest")
    if keyword and CONF.get("musicdl_enabled"):
        musicdl_task = asyncio.create_task(fetch_musicdl_search(musicdl_client, keyword, 5))
    _FETCH_SCOPE.reset(suggest_scope)

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)
    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        if musicdl_task:
            musicdl_task.cancel()
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        if musicdl_task:
            musicdl_task.cancel()
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        if musicdl_task:
            musicdl_task.cancel()
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    musicdl_data = None
    if musicdl_task:
        try:
            musicdl_data = await asyncio.wait_for(asyncio.shield(musicdl_task), timeout=10.0)
        except Exception as e:
            logger.warning("Suggest musicdl error: %s", e)
            musicdl_task.cancel()

    data_field = upstream_json.get("data")
    if isinstance(data_field, list) and isinstance(musicdl_data, dict) and musicdl_data.get("items"):
        for item in musicdl_data.get("items", [])[:5]:
            title = item.get("title")
            if title and title not in data_field:
                data_field.append(title)

    return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)


def _lookup_online_snapshot(guid: str) -> "dict | None":
    """按 guid 在在线播放历史/在线收藏的用户快照里反查曲目元数据（issue #28）。

    两个存储都按用户分文件且量小（历史 ≤500 条/用户），tee 转正是低频路径，
    顺序扫描可接受；命中即返回含 title/artist/album 的快照 dict。
    """
    # ① 在线播放历史（play_history/<user>.json，条目最新的在末尾，倒序找）
    try:
        root = dailyrec.play_history_dir()
        for name in sorted(os.listdir(root)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            items = data.get("items") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            for it in reversed(items):
                if isinstance(it, dict) and it.get("guid") == guid:
                    snap = it.get("track") if isinstance(it.get("track"), dict) else None
                    if snap and (snap.get("title") or snap.get("artist")):
                        return snap
    except OSError:
        pass
    # ② 在线收藏（online_favorites/<user>.json，形状同收藏下发条目）
    try:
        fav_root = CONF.get("fav_dir") or os.path.join(_HOME, "online_favorites")
        for name in sorted(os.listdir(fav_root)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(fav_root, name), encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            items = data.get("items") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            for it in reversed(items):
                if isinstance(it, dict) and it.get("guid") == guid:
                    snap = it.get("track") if isinstance(it.get("track"), dict) else None
                    if snap and (snap.get("title") or snap.get("artist")):
                        return snap
    except OSError:
        pass
    # ③ 歌单附加条目（playlist_tracks/<user>.json，{"items": {歌单guid: [条目]}}）：
    # 只加过歌单、从未收藏/播放的歌也要能反查（官方绑定与 tee 兜底的元数据来源）
    try:
        plt_root = plt_dir()
        for name in sorted(os.listdir(plt_root)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(plt_root, name), encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            buckets = data.get("items") if isinstance(data, dict) else None
            if not isinstance(buckets, dict):
                continue
            for bucket in buckets.values():
                if not isinstance(bucket, list):
                    continue
                for it in reversed(bucket):
                    if isinstance(it, dict) and it.get("guid") == guid:
                        snap = it.get("track") if isinstance(it.get("track"), dict) else None
                        if snap and (snap.get("title") or snap.get("artist")):
                            return snap
    except OSError:
        pass
    return None


def _track_in_list(tracks: Any, guid: str) -> dict | None:
    if not isinstance(tracks, list):
        return None
    for track in tracks:
        if not isinstance(track, dict) or str(track.get("guid") or "") != guid:
            continue
        title, artist, _album = _tag_fields(track)
        if title or artist:
            return track
    return None


def _lookup_playlist_cache_track(guid: str) -> dict | None:
    """推荐歌单、网易账号歌单的磁盘缓存按 guid 反查下发曲目。

    这两类列表不进搜索缓存。缓存里的曲目是前端形态（album 为对象），
    调用方必须用 _tag_fields 取标签，不能 str(album)。
    """
    if not guid:
        return None
    for root in (dailyrec.recommend_cache_dir(), nmpl.cache_dir(), pubpl.cache_dir()):
        for path in _iter_registry_jsons(root):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            hit = _track_in_list(data.get("tracks"), guid)
            if hit:
                return hit
    return None


def _merge_missing_tags(title: str, artist: str, album: str, snap: dict) -> tuple[str, str, str]:
    """只补空字段。已经是纯字符串的专辑不被缓存里的另一份专辑覆盖。"""
    snap_title, snap_artist, snap_album = _tag_fields(snap)
    return title or snap_title, artist or snap_artist, album or snap_album


def _tee_metadata_fallback(
    guid: str, title: str, artist: str, album: str, dest_info: dict | None = None,
    retained: dict | None = None,
) -> tuple[str, str, str]:
    """tee 落盘元数据缺失时的回查兜底，避免以 unknown 进曲库。

    顺序：内存搜索会话（播放时会话必在、零 IO，首播时历史往往还没写）→
    推荐/网易账号歌单缓存 → 播放历史/收藏/自建歌单。
    缺哪个字段补哪个；已有的纯字符串专辑保持不变。封面 URL 只在调用方还没有时写入 dest_info。
    """
    title, artist, album = (title or "").strip(), (artist or "").strip(), (album or "").strip()
    need_cover = not _cover_url_of(dest_info)
    if not (title and artist and album and not need_cover):
        filled = False
        for snap in ((retained,) if retained else ()) + (_lookup_playlist_cache_track(guid), _lookup_online_snapshot(guid)):
            if not snap:
                continue
            title, artist, album = _merge_missing_tags(title, artist, album, snap)
            if need_cover and isinstance(dest_info, dict):
                cover = _cover_url_of(snap)
                if cover:
                    dest_info["cover_url"] = cover
                    need_cover = False
            filled = True
            if title and artist and album and not need_cover:
                break
        if filled:
            logger.info("tee metadata fallback hit for %s: %s - %s", guid, artist, title)
    if not (title and artist):
        logger.warning(
            "tee finalize missing metadata for %s (title=%r artist=%r)：将以 unknown 命名落盘，"
            "该曲目的元数据解析链路需要排查", guid, title, artist,
        )
    return title, artist, album


# ---------------------------------------------------------------- staged 落盘
# 目标目录挂在 WebDAV/rclone/davfs 等网络文件系统上时，直接流式写 .part 再在
# 远程改名既慢又易失败，中断还会在远程留下半截中间文件被音乐库误认成正常曲目。
# staged 模式改为：下载、定名、权限、标签、封面、歌词全部在本地 cache/staging
# 内完成，最后只向目标目录写一次完整文件——远程不出现 .part，也不需要远程改名。

_TEE_STAGED_CACHE = {}          # (mode, target, cache) -> bool
_STAGING_SWEEP_AT = [0.0]       # 上次清扫时间戳
_STAGING_SWEEP_INTERVAL = 3600.0
_STAGING_PART_TTL = 86400.0


def tee_save_mode() -> str:
    """解析落盘模式：CONF 优先，其次环境变量，非法值回落 auto。"""
    mode = str(CONF.get("tee_save_mode") or "").strip().lower()
    if not mode:
        mode = str(os.environ.get("FNMUSIC_TEE_SAVE_MODE", "auto")).strip().lower()
    if mode not in ("auto", "direct", "staged"):
        mode = "auto"
    return mode


def _sweep_stale_parts(directory: str, ttl: float = _STAGING_PART_TTL) -> int:
    """清理目录下超龄的 .part 中间文件。

    缓存目录的回收只按 `online_*.<音频扩展名>` 匹配，`.part` 没有回收路径，
    中断下载的碎片会永久堆积，这里一并兜底。
    """
    import time as _time

    removed = 0
    now = _time.time()
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        try:
            if not entry.is_file() or not entry.name.endswith(".part"):
                continue
            if now - entry.stat().st_mtime <= ttl:
                continue
            os.unlink(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def staged_dir() -> str:
    """本地暂存区，恒定落在 cache_dir 之下，从不触碰目标目录。"""
    import time as _time

    path = os.path.join(CONF["cache_dir"], "staging")
    os.makedirs(path, exist_ok=True)
    now = _time.time()
    if now - _STAGING_SWEEP_AT[0] > _STAGING_SWEEP_INTERVAL:
        _STAGING_SWEEP_AT[0] = now
        try:
            swept = _sweep_stale_parts(path) + _sweep_stale_parts(CONF["cache_dir"])
            if swept:
                logger.info("staged: purged %d stale .part files", swept)
        except Exception as e:  # 清扫失败不影响主流程
            logger.debug("staged: sweep skipped: %s", e)
    return path


def _staged_decision(directory: str) -> bool:
    """按实际落点目录判定是否需要「本地加工完整 → 一次性上传」。

    判定基准必须与最终写入目录一致：按配置目录判 direct、实际却写旧引用指向
    的远程目录，会在远程目录重现 .part 与远程改名（issue #88 要根除的行为）。
    显式 direct/staged 配置在 _should_stage 内仍是最高优先级，契约不变。
    """
    mode = tee_save_mode()
    target = os.path.abspath(directory or ".")
    cache = CONF["cache_dir"]
    key = (mode, target, cache)
    if key in _TEE_STAGED_CACHE:
        return _TEE_STAGED_CACHE[key]
    staged, reason = _should_stage(target, cache, mode)
    _TEE_STAGED_CACHE[key] = staged
    logger.info("[tee_save] target=%s cache=%s -> %s (%s)",
                target, cache, "staged" if staged else "direct", reason)
    return staged


def use_staged_save() -> bool:
    """当前配置的保存目录是否需要 staged（下载侧 .part 选址等预判场景使用）。"""
    return _staged_decision(tee_save_dir())


def _dir_is_remote_mount(directory: str) -> bool:
    """目录是否在本地缓存目录之外、且被判定为远程挂载（staged 场景）。

    以目标目录自身为判定基准，而非 tee_save_dir()——歌词等旁路文件的落点
    可能与音频目标不同（无音频时落 cache）。cache_dir 内恒为本地直写：
    暂存区宿主目录按定义就是本地盘，判 staged 只会引入无谓拷贝。
    """
    directory = os.path.abspath(directory or "")
    cache = os.path.abspath(CONF["cache_dir"] or "")
    if directory == cache or directory.startswith(cache + os.sep):
        return False
    key = (tee_save_mode(), directory)
    if key in _TEE_STAGED_CACHE:
        return _TEE_STAGED_CACHE[key]
    staged, reason = _should_stage(directory, cache, tee_save_mode())
    _TEE_STAGED_CACHE[key] = staged
    logger.info("[staged] %s -> %s (%s)", directory,
                "staged" if staged else "direct", reason)
    return staged


class _StagedSaveError(OSError):
    """上传失败；调用方仍拥有完整的原始下载，可保留缓存后重试。"""


def _upload_staged_file(src_path: str, dest: str, *, create_mode: int | None = None) -> bool:
    """把本地已加工完的文件整体写入目标目录；网络挂载时即一次完整上传。

    网络文件系统没有「以终名原子写入」能力，写入中断可能在目标目录留下同名
    截断文件，因此写完必须核对大小，不符立即删残件。目标已存在且大小一致时
    按既有语义复用，绝不覆盖用户文件。直写回退传入 create_mode 时由调用方处理重名。
    """
    try:
        size = os.path.getsize(src_path)
    except OSError as e:
        logger.warning("staged: source missing %s: %s", src_path, e)
        return False

    if create_mode is None and os.path.exists(dest):
        try:
            if os.path.getsize(dest) == size:
                return True
        except OSError:
            pass
        logger.warning("staged: %s exists with different size, keep it", dest)
        return False

    created = False
    complete = False
    try:
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # 排他创建，避免 exists 检查后其他任务/用户新建的文件被覆盖。
        # 写入前即记录所有权，中途失败也清理本次创建的截断文件。
        with open(src_path, "rb") as source, open(dest, "xb") as target:
            created = True
            shutil.copyfileobj(source, target)
            if create_mode is not None:
                os.fchmod(target.fileno(), create_mode)
        if os.path.getsize(dest) != size:
            logger.warning("staged: size mismatch after upload: %s", dest)
            return False
        complete = True
        return True
    except OSError as e:
        if create_mode is not None and isinstance(e, FileExistsError) and not created:
            raise
        logger.warning("staged: upload failed for %s: %s", dest, e)
        return False
    finally:
        if created and not complete:
            try:
                os.unlink(dest)
            except OSError as e:
                logger.warning("staged: failed to remove incomplete upload %s: %s", dest, e)


def _staged_write_lyric(dest_audio: str, text: str) -> bool:
    """staged 模式歌词落盘：本地写全 → 目标目录单次完整写入。

    write_lyric_cache 走「先写 .part 再 rename」的原子策略；网络挂载上 rename
    本身也是一次远程改名，且中断会留下 .part。这里改为本地成文后整文件单次
    写入，曲库已有同内容 sidecar 则跳过、已有不同内容则绝不覆盖。
    """
    text = (text or "").strip()
    if not text:
        return False
    lrc_dst = os.path.splitext(dest_audio)[0] + ".lrc"
    if os.path.exists(lrc_dst):
        try:
            with open(lrc_dst, encoding="utf-8") as f:
                if f.read().strip() == text:
                    return True
        except Exception:
            pass
        logger.info("staged: lyric exists, keep it: %s", lrc_dst)
        return True
    stage = staged_dir()
    tmp = os.path.join(stage, f"{uuid4().hex[:8]}.lrc")
    try:
        os.makedirs(stage, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.write("\n")
        if _upload_staged_file(tmp, lrc_dst):
            logger.info("staged: lyric written %s", lrc_dst)
            return True
    except Exception as e:
        logger.warning("staged: lyric write failed for %s: %s", lrc_dst, e)
    finally:
        _remove_quiet(tmp)
    return False


def _prepare_library_audio(path: str, guid: str, title: str, artist: str, album: str, src: dict) -> None:
    write_audio_tags(path, title, artist, album)
    cover_url = _cover_url_of(src)
    if cover_url and CONF.get("auto_cover", True):
        try:
            fetched = download_cover_bytes(cover_url)
            if fetched and embed_audio_cover(path, fetched[0], fetched[1]):
                logger.info("cover embedded for %s: %s", guid, path)
        except Exception as exc:
            logger.debug("cover embed step skipped for %s: %s", guid, type(exc).__name__)


def _install_library_audio_staged(part: str, guid: str, ext: str, title: str,
                                  artist: str, album: str, src: dict, dest: str,
                                  *, user_guid: str = ""):
    """staged 落盘：本地定名加工完整 → 目标目录单次写入。

    dest 由调用方按当前保存根算出并已确认不存在（复用分支在外层统一处理），
    保证 staged 判定与实际落点目录一致。
    """
    stage = staged_dir()

    # 每个任务独立加工副本，原始下载在上传成功前保持完整，失败可重试。
    fd, staged = tempfile.mkstemp(prefix="audio-", suffix=f".{ext}", dir=stage)
    os.close(fd)
    try:
        shutil.copyfile(part, staged)
        _prepare_library_audio(staged, guid, title, artist, album, src)
        if not _upload_staged_file(staged, dest):
            raise _StagedSaveError(f"staged upload failed: {dest}")
    finally:
        _remove_quiet(staged)
    _remove_quiet(part)
    logger.info("staged: uploaded %s", dest)

    remember_media_path(guid, dest, user_guid=user_guid)

    if CONF.get("lyric_auto_dl"):
        promote_shadow_lyric(guid, dest)

    return dest, False


def _publish_library_audio_direct(part: str, dest: str, guid: str, title: str, artist: str,
                                  album: str, src: dict) -> bool:
    parent = os.path.dirname(dest) or "."
    os.makedirs(parent, exist_ok=True)
    fd, work = tempfile.mkstemp(prefix=".fnmusic-audio-", suffix=".part", dir=parent)
    try:
        os.close(fd)
        shutil.copyfile(part, work)
        _prepare_library_audio(work, guid, title, artist, album, src)
        mode = stat.S_IMODE(os.stat(part).st_mode)
        os.chmod(work, mode)
        try:
            try:
                # link 在目标同目录一次发布正式名，且不会覆盖竞争者刚创建的文件。
                os.link(work, dest)
            except OSError as exc:
                if exc.errno not in (errno.EOPNOTSUPP, errno.ENOTSUP, errno.ENOSYS):
                    raise
                if not _upload_staged_file(work, dest, create_mode=mode):
                    raise OSError(f"library audio publication failed: {dest}") from exc
        except FileExistsError:
            existing = os.stat(dest, follow_symlinks=False)
            if not stat.S_ISREG(existing.st_mode) or existing.st_size <= 0:
                raise
            return True
        return False
    finally:
        _remove_quiet(work)


def _install_library_audio(part: str, guid: str, ext: str, title: str, artist: str,
                           album: str, src: dict, *, user_guid: str = "") -> "tuple[str, bool]":
    """把已校验完整的音频转正进曲库：定名/落位/权限/标签/封面/影子歌词随迁。

    目标文件已存在（同 guid 重复落盘或同曲跨 guid，issue #52）一律复用已有文件：
    丢弃本次字节绝不覆盖（用户自有文件与已有标签都不动），只刷新 guid 引用让
    后续播放命中本地。直写模式也先加工副本，再排他发布正式文件。
    staged/direct 按实际落点目录判定（use_staged_save 只看配置目录，旧引用把
    落点带离配置目录时会错配）。返回 (dest, reused)。
    """
    if user_guid and not CONF.get("tee_save_by_user"):
        user_guid = ""
    with _library_write_for_user(user_guid):
        root = tee_save_dir(user_guid=user_guid) if user_guid else tee_save_dir()
        dest = library_media_path(guid, title, ext, artist=artist, album=album,
                                  directory=root, user_guid=user_guid)
        reused = os.path.exists(dest)
        if not reused:
            if user_guid or _staged_decision(os.path.dirname(dest) or "."):
                return _install_library_audio_staged(
                    part, guid, ext, title, artist, album, src, dest, user_guid=user_guid
                )
            reused = _publish_library_audio_direct(part, dest, guid, title, artist, album, src)
        _remove_quiet(part)
        if reused:
            logger.info("library file already exists for %s, reuse %s", guid, dest)
        remember_media_path(guid, dest, user_guid=user_guid)
        # 自动下载歌词开启时，无音频时代落在 cache 的影子歌词跟随音频进曲库，词曲贴身
        if CONF.get("lyric_auto_dl"):
            promote_shadow_lyric(guid, dest)
        return dest, reused


def _tee_finalize(part: str, guid: str, ext: str, info: dict | None, tee_enabled: bool,
                  retained: dict | None = None, already_verified: bool = False,
                  *, user_guid: str = "", task_scope: str = "") -> dict | None:
    """落盘转正：边听边存开→进曲库（定名/权限/标签，歌词仅在 FNMUSIC_LYRIC_AUTO_DL
    开启时随迁），关→进滚动缓存（不写歌词）。

    part 必须已完整写好且长度校验通过；成功后由调用方触发曲库扫描通知。
    无损档解码校验不过直接丢弃（上游损坏流绝不入库）并拉黑该 guid。
    retained：内存搜索会话条目（播放时会话必在），元数据兜底链最前面的一环。
    返回实际落盘元数据 {"dest","title","artist","album"}（官方绑定按此匹配官方曲库）。
    """
    if str(ext or "").lower() in _LOSSLESS_EXTS and not already_verified:
        ok, reason = _check_audio_file(part)
        if not ok:
            if reason == "decode_error":
                _lossless_blacklist(guid)
                logger.warning("tee finalize rejected corrupt lossless for %s", guid)
                try:
                    os.remove(part)
                except OSError:
                    pass
                return None
            # 超时/执行异常不能证明内容损坏：part 字节数已完整校验，绝不销毁，
            # 不拉黑也不转正；遗留 .part 由垃圾清理回收，后续播放/绑定会重新
            # 下载并重新校验。
            logger.warning("tee finalize deferred lossless verify for %s (%s)", guid, reason)
            return None
    src = dict(info or {})
    save_user = user_guid if CONF.get("tee_save_by_user") else ""
    if tee_enabled and CONF.get("tee_save_by_user") and (not save_user or save_user == "shared"):
        retained_path = _user_retry_path(guid, task_scope, ext)
        os.makedirs(CONF["cache_dir"], exist_ok=True)
        if os.path.abspath(part) != os.path.abspath(retained_path):
            os.replace(part, retained_path)
        logger.warning("tee finalize rejected for unknown save owner %s", guid)
        return None
    title, artist, album = _tag_fields(src)
    reused = False
    if tee_enabled:
        title, artist, album = _tee_metadata_fallback(guid, title, artist, album, src, retained=retained)
        title = strip_source_tag(title)
        if not (title and artist):
            # issue #52 未知歌手-未知曲目：元数据全缺绝不以 unknown 进曲库（官方
            # 扫描后 App 显示为未知歌手/未知曲目），暂以滚动缓存形态落 cache；
            # 重播时元数据可补齐则由 _promote_deferred_cache 转正进曲库。
            # find_cache_file 精确名可命中，缓存秒开不受影响。
            # 回收器也持此锁：文件发布与 .ref 写入之间不能留下可回收窗口。
            with _LIBRARY_FILE_LOCK:
                cache_root = CONF["cache_dir"]
                dest = os.path.join(cache_root, f"{cache_safe_guid(guid)}.{ext}")
                try:
                    os.makedirs(cache_root, exist_ok=True)
                    os.replace(part, dest)
                except OSError:
                    tmp = f"{dest}.{uuid4().hex[:8]}.part"
                    try:
                        shutil.copyfile(part, tmp)
                        os.replace(tmp, dest)
                    finally:
                        _remove_quiet(tmp)
                    _remove_quiet(part)
                remember_media_path(guid, dest)
            fn_diag(logger, "tee_saved", guid=guid, title=title or "?", artist=artist or "?",
                    ext=ext or "?", tee=True, deferred=1)
            logger.warning(
                "tee finalize deferred to rolling cache for %s (title=%r artist=%r)："
                "元数据缺失暂存 cache，重播补齐后转正", guid, title, artist,
            )
            return {"dest": dest, "title": title, "artist": artist, "album": album, "deferred": True}
        try:
            dest, reused = _install_library_audio(part, guid, ext, title, artist, album, src,
                                                   user_guid=save_user)
        except _StagedSaveError:
            # 保留可播放、可由 deferred promotion 重试入库的缓存；失败不触发
            # 歌词下载、曲库扫描或官方绑定，后台下载调用方仍按失败计。
            cached = os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.{ext}")
            with _LIBRARY_FILE_LOCK:
                os.makedirs(CONF["cache_dir"], exist_ok=True)
                if os.path.abspath(part) != os.path.abspath(cached):
                    os.replace(part, cached)
                remember_media_path(guid, cached)
            logger.warning("staged: retained download for retry %s: %s", guid, cached)
            return None
        except UserStorageError:
            retained_path = _user_retry_path(guid, task_scope, ext)
            os.makedirs(CONF["cache_dir"], exist_ok=True)
            if os.path.abspath(part) != os.path.abspath(retained_path):
                os.replace(part, retained_path)
            logger.warning("tee finalize retained for retry %s: owner directory unavailable", guid)
            return None
    else:
        # 边听边存关闭：只写滚动缓存（cache_safe_guid 命名，find_cache_file 精确名可命中）
        with _LIBRARY_FILE_LOCK:
            cache_root = CONF["cache_dir"]
            dest = os.path.join(cache_root, f"{cache_safe_guid(guid)}.{ext}")
            os.replace(part, dest)
            # 只有纯试听分支登记为可回收缓存；入库暂存、下载与收藏转存不登记。
            pbc.publish_rolling(cache_root, dest)
        request_playback_cache_sweep()
    logger.info("tee finalize done for %s: dest=%s", guid, dest)
    # issue #52 重复曲目/未知歌手-未知曲目：留档标题/歌手/格式，配合 missing metadata
    # 告警可定位重复文件对与元数据缺失来源；reused=1 表示复用已有文件未重复落盘
    if reused:
        fn_diag(logger, "tee_saved", guid=guid, title=title or "?", artist=artist or "?",
                ext=ext or "?", tee=tee_enabled, reused=1)
    else:
        fn_diag(logger, "tee_saved", guid=guid, title=title or "?", artist=artist or "?",
                ext=ext or "?", tee=tee_enabled)
    # 歌词只随"音乐完整落库成功"写入（tee 转正即到此处），且仅在自动下载歌词
    # 开启时；下载失败根本进不了 finalize，绝不产生先落歌词的孤儿文件
    if tee_enabled and CONF.get("lyric_auto_dl"):
        lyric = str(src.get("lyric") or src.get("lrc") or "")
        if lyric.strip():
            write_lyric_cache(guid, lyric, title, artist)
    result = {"dest": dest, "title": title, "artist": artist, "album": album}
    if save_user:
        _wait_migrating_user(save_user)
        result.update(user_guid=save_user, root=tee_save_dir(user_guid=save_user))
    return result


def _is_deferred_cache_file(guid: str, path: str) -> bool:
    """识别"元数据缺失暂存"形态：cache 目录 guid 命名音频且 .ref 指向它。

    .ref 是暂存与"边听边存关闭的滚动缓存"的唯一区别（后者不写 .ref），
    借此保证开关关闭的缓存永远不会被误转正进曲库。
    """
    if not _is_rolling_cache_stem(path, guid):
        return False
    recalled = recalled_media_path(guid)
    if not recalled:
        return False
    try:
        return os.path.samefile(recalled, path)
    except OSError:
        return False


def _user_retry_path(guid: str, scope: str, ext: str) -> str:
    """Keep a complete but unclaimed download for the same credential scope."""
    safe_scope = re.sub(r"[^0-9A-Za-z_-]", "", scope)[:64] or "anonymous"
    return os.path.join(CONF["cache_dir"],
                        f"userretry_{safe_scope}__{cache_safe_guid(guid)}.{ext}")


def _find_user_retry_file(guid: str, scope: str) -> str | None:
    if not scope:
        return None
    for ext in CACHE_EXTS:
        path = _user_retry_path(guid, scope, ext)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return None


async def _promote_deferred_cache(headers: dict, guid: str, cached: str,
                                  retained: dict | None = None) -> None:
    """元数据缺失暂存 cache 的曲目（issue #52）：重播时元数据可补齐则转正进曲库。

    补齐来源与落盘兜底同链（内存会话 → 歌单缓存 → 历史/收藏快照）；仍缺则保持
    暂存等下次重播。文件转正前已完成解码校验，此处直接走曲库安装，不再重复校验。
    """
    # 调用方（stream_track 缓存命中出流）先返回 StreamingResponse 再由响应体生成
    # 器 open(cached)——本任务与那次 open 并发。先让出事件循环一段，确保 open 已
    # 完成（fd 打开后 os.replace 不影响已打开句柄），再动文件；否则极端调度顺序
    # 下 replace 先于 open，当次响应体拿不到文件（重试可自愈，但没必要让它发生）。
    release_cache = pbc.pin(os.path.basename(cached))
    try:
        await asyncio.sleep(0.5)
        if not CONF.get("tee_save_enabled"):
            return
        src = dict(retained or {})
        title, artist, album = _tag_fields(src)
        title, artist, album = _tee_metadata_fallback(guid, title, artist, album, src, retained=retained)
        title = strip_source_tag(title)
        if not (title and artist):
            return
        ext = os.path.splitext(cached)[1].lstrip(".").lower() or "mp3"
        if CONF.get("tee_save_by_user"):
            user_guid = await _resolve_storage_user(headers)
            if not user_guid or not CONF.get("tee_save_enabled") or not CONF.get("tee_save_by_user"):
                return
            await _copy_saved_audio_for_user(
                guid, user_guid, cached, headers,
                info={"title": title, "artist": artist, "album": album})
            return
        dest, _reused = await asyncio.to_thread(
            _install_library_audio, cached, guid, ext, title, artist, album, src)
        meta = {"dest": dest, "title": title, "artist": artist, "album": album}
        await _auto_lyric_after_finalize(_synth_request(headers), guid, meta)
        _schedule_library_scan(headers)
        _dispatch_official_binding(guid, headers, meta)
        fn_diag(logger, "tee_saved", guid=guid, title=title, artist=artist, ext=ext, tee=True, promoted=1)
        logger.info("deferred cache promoted into library for %s: %s", guid, dest)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("deferred cache promote failed for %s: %s", guid, type(e).__name__)
    finally:
        release_cache()


_rolling_promote_active: "set[object]" = set()


async def _promote_rolling_cache(guid: str, headers: "dict | None",
                                 cached: "str | None" = None) -> None:
    """收藏/加歌单触达的滚动缓存转存进曲库（issue #82）。

    边听边存关闭时播放只落滚动缓存，官方扫描不进 cache 目录；用户显式收藏
    即是要求入库，复用转正链（元数据兜底 → 曲库安装 → 歌词/扫描/官方绑定）。
    缓存文件与暂存形态同经 tee finalize 的无损解码校验，此处不再重复校验；
    元数据缺失或落盘失败时保持缓存形态（意图留 pending，由列表读取自愈重试），
    绝不删文件。已在曲库的文件维持"直接尝试官方绑定"的既有语义。
    """
    try:
        if cached is None:
            cached = find_cache_file(guid)
        if not cached or not _is_rolling_cache_stem(cached, guid):
            _dispatch_official_binding(guid, headers, None)
            return
        release_cache = pbc.pin(os.path.basename(cached))
        src: dict = {}
        title, artist, album = _tee_metadata_fallback(guid, "", "", "", src)
        title = strip_source_tag(title)
        if not (title and artist):
            logger.warning(
                "rolling cache promote missing metadata for %s：保持缓存形态待自愈重试", guid)
            return
        ext = os.path.splitext(cached)[1].lstrip(".").lower() or "mp3"
        if CONF.get("tee_save_by_user"):
            user_guid = await _resolve_storage_user(headers)
            if not user_guid:
                return
            await _copy_saved_audio_for_user(
                guid, user_guid, cached, headers,
                info={"title": title, "artist": artist, "album": album})
            return
        dest, _reused = await asyncio.to_thread(
            _install_library_audio, cached, guid, ext, title, artist, album, src)
        meta = {"dest": dest, "title": title, "artist": artist, "album": album}
        await _auto_lyric_after_finalize(_synth_request(headers or {}), guid, meta)
        _schedule_library_scan(headers)
        _dispatch_official_binding(guid, headers, meta)
        fn_diag(logger, "tee_saved", guid=guid, title=title, artist=artist, ext=ext,
                tee=False, promoted=1)
        logger.info("rolling cache promoted into library for %s: %s", guid, dest)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("rolling cache promote failed for %s: %s", guid, type(e).__name__)
    finally:
        if "release_cache" in locals():
            release_cache()
        scope = _storage_scope(headers) if CONF.get("tee_save_by_user") else ""
        _rolling_promote_active.discard(_save_task_key(guid, scope))


def _schedule_rolling_promote(guid: str, headers: "dict | None",
                              cached: "str | None" = None) -> None:
    """转存去重调度：同 guid 在途不重复搬文件（重复收藏/列表自愈并发触发）。"""
    scope = _storage_scope(headers) if CONF.get("tee_save_by_user") else ""
    key = _save_task_key(guid, scope)
    if key in _rolling_promote_active:
        return
    _rolling_promote_active.add(key)
    asyncio.create_task(_promote_rolling_cache(guid, headers, cached))


async def _auto_lyric_after_finalize(request: Request, guid: str, meta: dict | None) -> None:
    """音乐完整落库成功后补齐歌词（FNMUSIC_LYRIC_AUTO_DL，默认关）。

    仅边听边存转正路径调用，且必须排在 _schedule_library_scan 之前——保证
    官方扫描入库前 .lrc 已落在音频旁。本地已有歌词（含影子提升产物）零请求；
    缺失时向源站补拉（酷我上游接口已失效返回空即跳过）。下载失败不会走到
    这里，不会产生只有歌词没有音频的孤儿文件。
    """
    if not CONF.get("lyric_auto_dl"):
        return
    dest = str((meta or {}).get("dest") or "")
    if not dest or _is_rolling_cache_stem(dest, guid):
        return
    if find_lyric_file(guid):
        return
    try:
        text = await asyncio.wait_for(resolve_online_lyric(request, guid), timeout=10.0)
    except Exception as e:
        logger.info("auto lyric fetch failed for %s: %s", guid, type(e).__name__)
        return
    if text:
        logger.info("auto lyric saved for %s (%d chars)", guid, len(text))
    else:
        logger.info("auto lyric unavailable for %s (source returned no lyric)", guid)


_SCAN_TTL_S = 90.0
_SCAN_MERGE_S = 3.0
_scan_last_attempt = 0.0
_scan_task: "asyncio.Task | None" = None
_scan_pending_headers: "dict | None" = None
_scan_state_by_user: "dict[str, dict]" = {}
_ADMIN_SCAN_PATH = "/music/api/v1/shared-library/scan"
# 未配置扫描路径时的内置补扫请求体（issue #180）：官方客户端调同一接口时带曲库
# guid；按落盘文件所在曲库取不到时退回空 guid（issue 报告者实测可用）。
_DEFAULT_SCAN_BODY = '{"guid":""}'


def _parse_scan_raw(raw: str) -> "tuple[str, str]":
    """解析重扫配置「路径|JSON体」并进行严格安全校验。

    - 竖线分隔，JSON 段可选（兼容旧纯路径格式）。
    - 路径必须是曲库服务的内部绝对路径（以单个 / 开头，禁止 // 开头、禁止 scheme、禁止相对路径与 .. 遍历）。
    - 禁止任何控制字符（如 \r, \n, \0 等）。
    - 若配置了请求体，必须是合法 JSON 格式，且不含控制字符。
    - 校验不通过时记录 warning 并返回 ("", "")，绝不发起非法或外部请求。
    """
    raw = str(raw or "").strip()
    if not raw:
        return "", ""
    if "|" in raw:
        path, _, body = raw.partition("|")
        path, body = path.strip(), body.strip()
    else:
        path, body = raw, ""

    # 1. 路径格式安全校验：必须为内部绝对路径，且不能为外部绝对 URL
    if not path or not path.startswith("/") or path.startswith("//"):
        logger.warning("Invalid library scan path: must start with single '/'")
        return "", ""
    # 禁止 scheme（如 http:, https:）以及相对路径遍历
    if ":" in path or ".." in path.split("/"):
        logger.warning("Invalid library scan path: external URL or traversal rejected")
        return "", ""
    # 检查有限层URL解码，避免路由解码后出现外部主机、遍历或换行。
    # 不在告警中记录原始配置，路径或JSON可能包含用户凭据。
    from urllib.parse import unquote
    decoded = path
    for _ in range(4):
        if (decoded.startswith("//") or "\\" in decoded or "#" in decoded
                or ":" in decoded or ".." in decoded.split("/")
                or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
            logger.warning("Invalid library scan path: ambiguous or unsafe encoding")
            return "", ""
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    else:
        logger.warning("Invalid library scan path: excessive nested encoding")
        return "", ""

    # 2. 请求体必须是有界JSON对象，不能将数组/标量当作官方参数。
    if body:
        if len(body.encode("utf-8")) > 65536:
            logger.warning("Invalid library scan body: exceeds 64 KiB")
            return "", ""
        if any(ord(c) < 32 and c not in "\r\n\t" for c in body):
            logger.warning("Invalid library scan body: control characters rejected")
            return "", ""
        try:
            if not isinstance(json.loads(body), dict):
                logger.warning("Invalid library scan body: expected JSON object")
                return "", ""
        except (ValueError, RecursionError):
            logger.warning("Invalid library scan body: malformed JSON")
            return "", ""

    return path, body


def _scan_config(user_guid: str = "", *, allow_default: bool = False) -> "tuple[str, str]":
    """Resolve scan configuration with per-user override semantics.

    allow_default：全局没有配置扫描路径时启用内置补扫接口（issue #180）。用户在
    映射里显式禁用（空串）或映射非法时不启用，照旧返回空。
    """
    if user_guid:
        try:
            mapping = parse_user_map(CONF.get("library_scan_by_user"), kind="曲库重扫映射")
            if user_guid in mapping:
                return _parse_scan_raw(str(mapping[user_guid]))
        except ValueError:
            return "", ""
    path, body = _parse_scan_raw(str(CONF.get("library_scan_path") or ""))
    if path or not allow_default:
        return path, body
    return _ADMIN_SCAN_PATH, _DEFAULT_SCAN_BODY


def _scan_runs_without_credentials(scan_path: str) -> bool:
    """该扫描路径不需要用户凭证就能触发：仅管理员扫描路径，且已配置管理员账号。

    管理员扫描由扩展自己登录管理员会话，触发者是谁无关紧要；其它扫描路径要把
    触发请求的用户凭证透传给官方接口，启动时没有这样的凭证。
    """
    return scan_path == _ADMIN_SCAN_PATH and bool(
        CONF.get("scan_admin_username") and CONF.get("scan_admin_password"))


def _clean_scan_headers(headers: dict | None) -> dict:
    """提取扫描请求所需的会话凭据，过滤跨路径无效或危险的头部。

    尚未验证 authx 是否允许跨路径复用，默认不将媒体票据重放到扫描接口。
    Cookie/Authorization 只发往同站 Unix 上游，仍以官方业务码确认授权结果。
    """
    if not headers:
        return {}
    cleaned = {}
    for k, v in headers.items():
        lk = str(k).lower().strip()
        # 允许透传会话凭据 cookie 与 authorization，剔除 authx 签名
        if lk in ("cookie", "authorization"):
            cleaned[k] = v
    return cleaned


async def _scan_request_outcome(client: httpx.AsyncClient, request: httpx.Request) -> str:
    """扫描接口总预算10秒、响应上限64KiB；只认可明确业务成功码。"""
    async with asyncio.timeout(10.0):
        response = await client.send(request, stream=True)
        try:
            if response.status_code != 200:
                return f"http_{response.status_code}"
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                if len(body) + len(chunk) > 65536:
                    return "response_too_large"
                body.extend(chunk)
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                return "invalid_json"
            code = payload.get("code") if isinstance(payload, dict) else None
            return "ok" if type(code) is int and code in (0, 200) else "business_unconfirmed"
        finally:
            await response.aclose()


def _scan_state(user_guid: str, *, create: bool = False) -> dict:
    if not user_guid:
        return {}
    if user_guid not in _scan_state_by_user and create:
        _scan_state_by_user[user_guid] = {
            "last_attempt": 0.0, "task": None,
            "pending_headers": None, "status": "",
        }
    return _scan_state_by_user.get(user_guid, {})


def _scan_slot(user_guid: str) -> tuple[float, "asyncio.Task | None", "dict | None"]:
    if user_guid:
        state = _scan_state(user_guid)
        return state.get("last_attempt", 0.0), state.get("task"), state.get("pending_headers")
    return _scan_last_attempt, _scan_task, _scan_pending_headers


def _set_scan_slot(user_guid: str, *, last_attempt: float | None = None,
                   task: "asyncio.Task | None" = None,
                   pending_headers: "dict | None" = None, status: str = "",
                   default_body: str = "") -> None:
    global _scan_task, _scan_last_attempt, _scan_pending_headers
    if not user_guid:
        if last_attempt is not None:
            _scan_last_attempt = last_attempt
        if task is not None:
            _scan_task = task
        if pending_headers is not None:
            _scan_pending_headers = pending_headers
        return
    state = _scan_state(user_guid, create=True)
    if last_attempt is not None:
        state["last_attempt"] = last_attempt
    if task is not None:
        state["task"] = task
    if pending_headers is not None:
        state["pending_headers"] = pending_headers
    if default_body:
        # 内置补扫的请求体随本次待扫请求保存，由工作协程取用（issue #180）
        state["default_body"] = default_body
    if status:
        state["status"] = status
        # 墙钟时间戳：UI「最近扫描」展示用（monotonic 只能算流逝，不能换算时刻）
        state["last_at"] = time.time()


async def _send_scan_request(client: httpx.AsyncClient, scan_path: str,
                             scan_body: str, headers: dict) -> str:
    req_headers = dict(headers)
    if scan_body:
        req_headers["content-type"] = "application/json"
    request = client.build_request(
        "POST", scan_path, headers=req_headers,
        content=scan_body.encode("utf-8") if scan_body else None,
    )
    return await _scan_request_outcome(client, request)


async def _run_scan_worker(initial_wait: float, user_guid: str = "") -> None:
    """后台扫描工作协程：处理合并延迟、发送扫描请求、处理冷却以及补发待扫任务。"""
    if initial_wait > 0:
        await asyncio.sleep(initial_wait)

    pending = True
    while pending:
        _last, _task, pending = _scan_slot(user_guid)
        if not pending:
            break
        cur_headers = pending
        _set_scan_slot(user_guid, pending_headers={}, status="running")

        scan_path, scan_body = _scan_config(user_guid) if user_guid else _scan_config()
        using_default = False
        if not scan_path and user_guid:
            # 内置补扫（issue #180）：绑定等入库卡住时请求的补扫。只借用本次触发
            # 用户自己的登录态，不走管理员会话；用户被显式禁用或开关已关则不发。
            default_body = str(_scan_state(user_guid).get("default_body") or "")
            if (default_body and CONF.get("bind_scan_fallback")
                    and _scan_config(user_guid, allow_default=True)[0]):
                scan_path, scan_body, using_default = _ADMIN_SCAN_PATH, default_body, True
        if not scan_path:
            _set_scan_slot(user_guid, pending_headers={}, status="disabled")
            return

        _set_scan_slot(user_guid, last_attempt=time.monotonic(), status="sending")
        outcome = "exception"
        admin_detail = ""
        admin_configured = bool(CONF.get("scan_admin_username") and CONF.get("scan_admin_password"))
        for attempt in range(2):
            try:
                client = get_upstream_client(app)
                if admin_configured and scan_path == _ADMIN_SCAN_PATH and not using_default:
                    try:
                        scan_headers = await _scan_admin_session.headers(CONF)
                        scan_headers["authx"] = authx_header(scan_path, scan_body)
                    except ScanAuthError as exc:
                        outcome = f"admin_{exc.code}"
                        admin_detail = exc.detail
                        if attempt == 0:
                            _scan_admin_session.invalidate()
                            continue
                        break
                else:
                    scan_headers = dict(cur_headers)
                outcome = await _send_scan_request(client, scan_path, scan_body, scan_headers)
            except Exception:
                outcome = "exception"
            if outcome == "ok" or attempt:
                break
            if admin_configured and scan_path == _ADMIN_SCAN_PATH and not using_default:
                _scan_admin_session.invalidate()
                continue
            break

        if outcome == "ok":
            logger.info("Library scan triggered for user=%s%s", user_guid or "global",
                        " (built-in bind nudge)" if using_default else "")
        else:
            # 仅记录阶段结果；路径查询参数与上游正文都可能包含凭据。
            logger.warning("Library scan not confirmed for user=%s: reason=%s%s",
                           user_guid or "global", outcome,
                           f" detail={admin_detail}" if admin_detail else "")
        _set_scan_slot(user_guid, status=outcome)

        # 检查是否在发送期间或冷却期间又有新文件落盘进队列
        _last, _task, pending = _scan_slot(user_guid)
        if pending:
            cooldown_cfg = CONF.get("scan_cooldown_s")
            cooldown = float(_SCAN_TTL_S if cooldown_cfg is None else cooldown_cfg)
            elapsed = time.monotonic() - _last
            remaining = cooldown - elapsed
            if remaining > 0:
                await asyncio.sleep(remaining)
        _last, _task, pending = _scan_slot(user_guid)
        if not pending and user_guid:
            _scan_state(user_guid)["task"] = None


def _schedule_library_scan(headers: dict | None, user_guid: str = "", *,
                           allow_default: bool = False, default_body: str = "") -> None:
    """落盘进曲库后通知官方重扫（FNMUSIC_LIBRARY_SCAN_PATH 为空=禁用）。

    官方扫描接口无公开资料：配置「路径|JSON体」（如
    /music/api/v1/shared-library/scan|{"guid":"..."}），JSON 段可选；
    可配置延迟合并窗口（连续落盘多首只发一次）+ 冷却窗口（成功与失败都节流）。
    凭证头只透传会话级认证（如 cookie/authorization），剔除路径绑定的 authx 签名。
    冷却期内若有新文件落盘，记录待扫任务，冷却结束后自动补扫，防止漏扫。

    allow_default/default_body：绑定等入库卡住时的内置补扫（issue #180）。只在
    未配置扫描路径、且该用户未被显式禁用时生效，请求体由调用方按落盘文件所在
    曲库给出；落盘触发的常规扫描不带这两个参数，默认仍然关闭。
    """
    if allow_default and not (user_guid and default_body):
        allow_default = False
    scan_path, _scan_body = _scan_config(user_guid, allow_default=allow_default)
    # 管理员扫描路径不需要用户凭证：启动时的目录改名没有用户请求，也能触发扫描。
    admin_only = _scan_runs_without_credentials(scan_path)
    if not scan_path or (not headers and not admin_only):
        return

    safe_headers = _clean_scan_headers(headers)
    if not safe_headers and not admin_only:
        return

    cooldown_cfg = CONF.get("scan_cooldown_s")
    cooldown = float(_SCAN_TTL_S if cooldown_cfg is None else cooldown_cfg)
    now = time.monotonic()

    # 如果正在运行或处于冷却期中，更新 pending_headers，保证冷却期后重扫最新文件
    # 0 表示尚未发起扫描，不能在系统运行时间小于冷却窗口时阻塞首次请求。
    last_attempt, task, _pending = _scan_slot(user_guid)
    in_cooldown = last_attempt > 0 and (now - last_attempt) < cooldown
    is_running = task is not None and not task.done()

    if is_running or in_cooldown:
        _set_scan_slot(user_guid, pending_headers=safe_headers, status="pending",
                       default_body=default_body)
        if not is_running:
            # 当前没有正在跑的任务，但处于冷却期：启动后台协程等待剩余冷却时间后触发
            wait_s = max(0.0, cooldown - (now - last_attempt))
            new_task = asyncio.create_task(_run_scan_worker(wait_s, user_guid))
            _set_scan_slot(user_guid, task=new_task)
        return

    # 不在冷却期且无正在运行的任务：立即调度工作协程
    _set_scan_slot(user_guid, pending_headers=safe_headers, status="pending",
                   default_body=default_body)
    delay_cfg = CONF.get("scan_delay_s")
    delay = max(float(0.0 if delay_cfg is None else delay_cfg), 0.0)
    new_task = asyncio.create_task(_run_scan_worker(delay, user_guid))
    _set_scan_slot(user_guid, task=new_task)


def _stream_cache_eligibility(resp: httpx.Response) -> tuple[bool, int | None]:
    """判定上游单次响应是否为完整整轨资源（完整 200 或覆盖 0..N-1 的完整 206），并返回预期字节数。

    resp 可能为 None（复用既有解析、不重建流的重试路径不携带新响应）：
    视为非整轨，交给后台整轨下载兜底，不得在此解引用崩溃。
    """
    if resp is None:
        return False, None
    length = resp.headers.get("content-length", "")
    expected = int(length) if length.isdigit() else None
    if resp.status_code == 200:
        return True, expected
    if resp.status_code == 206:
        # Content-Length proves only this segment, not the entire recording.
        match = re.fullmatch(r"bytes\s+0-(\d+)/(\d+)", resp.headers.get("content-range", "").strip(), re.I)
        if match and int(match[1]) + 1 == int(match[2]) and int(match[2]) > 0:
            total = int(match[2])
            if expected is None or expected == total:
                return True, total
    return False, expected


def stream_tee_response(
    resp: httpx.Response,
    guid: str,
    range_header: str | None,
    coro_factory: Callable[[], Coroutine[Any, Any, Any]] | None = None,
    client_to_close: httpx.AsyncClient | None = None,
    resolved_ext: str | None = None,
    pre_info: dict | None = None,
    chunks: Any = None,
    first_chunk: bytes = b"",
    scan_headers_factory: Callable[[], dict] | None = None,
    post_finalize: Callable[[dict | None], Coroutine[Any, Any, None]] | None = None,
    retained_factory: Callable[[], "dict | None"] | None = None,
) -> Response:
    # issue #49：流式音频经用户自建 nginx 系反代时，默认 proxy_buffering on 会把
    # 整段缓冲完才开始向客户端出字节（表现为外网点播长时间转圈后失败）——
    # X-Accel-Buffering: no 让反代透传流式响应。
    headers = _media_stream_headers()
    for key in ("content-type", "content-length", "content-range"):
        if resp.headers.get(key):
            headers[key] = resp.headers[key]
    if resolved_ext:
        headers["content-type"] = media_type_for_ext(resolved_ext)
    full_resource, expected = _stream_cache_eligibility(resp)
    ext = resolved_ext or ext_from_content_type(resp.headers.get("content-type", ""))
    pending_save: Callable[[], Coroutine[Any, Any, None]] | None = None
    upstream_closed = False

    async def close_upstream() -> None:
        nonlocal upstream_closed
        if upstream_closed:
            return
        upstream_closed = True
        try:
            await resp.aclose()
        finally:
            if client_to_close:
                await client_to_close.aclose()

    async def cancel_tee_tasks(*tasks: asyncio.Task | None) -> None:
        pending = [task for task in tasks if task is not None and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def body() -> AsyncGenerator[bytes, None]:
        nonlocal pending_save
        started = time.monotonic()
        first_ms = None
        delivery_outcome = "complete"
        # Pull-through provides backpressure: no unbounded producer queue and no
        # downloader outliving its consumer. Only a clean EOF may finalize.
        part = None
        fp = None
        written = 0
        eof = False
        info_task = None
        user_task = None
        tee_active_token = False
        trigger_headers = scan_headers_factory() if scan_headers_factory is not None else {}
        save_scope = _storage_scope(trigger_headers) if CONF.get("tee_save_by_user") else ""
        upstream_aborted = False

        async def finish_save(path: str) -> None:
            retry_corrupt = False
            try:
                info = pre_info
                save_user = ""
                if user_task is not None:
                    try:
                        save_user = await asyncio.wait_for(user_task, timeout=4.0) or ""
                    except Exception:
                        save_user = ""
                if info is None and info_task is not None:
                    try:
                        info = await asyncio.wait_for(info_task, timeout=8.0)
                    except Exception:
                        info = None
                retained = None
                if retained_factory and (info is None or not _tag_fields(info)[0]):
                    try:
                        retained = retained_factory()
                    except Exception:
                        pass
                tee_effective = tee_enabled
                if not tee_effective and CONF.get("fav_auto_bind"):
                    per_user = bool(CONF.get("tee_save_by_user"))
                    if per_user and any(intent.get("fav") for intent in _bind_pending.get(guid, {}).values()):
                        try:
                            save_user = await _resolve_storage_user(trigger_headers) or ""
                        except Exception:
                            save_user = ""
                    if CONF.get("fav_auto_bind") and per_user == bool(CONF.get("tee_save_by_user")):
                        tee_effective = any(
                            intent.get("fav")
                            and (not per_user or user_guid == save_user)
                            and _fav_bind_pending(guid, user_guid)
                            for user_guid, intent in _bind_pending.get(guid, {}).items()
                        )
                if CONF.get("tee_save_by_user"):
                    meta = await asyncio.to_thread(
                        _tee_finalize, path, guid, ext, info, tee_effective, retained,
                        task_scope=save_scope, user_guid=save_user)
                else:
                    meta = await asyncio.to_thread(
                        _tee_finalize, path, guid, ext, info, tee_effective, retained)
                if not meta:
                    retry_corrupt = tee_effective and _lossless_is_blacklisted(guid)
                elif tee_effective and not meta.get("deferred"):
                    if post_finalize is not None:
                        await post_finalize(meta)
                    if trigger_headers:
                        _schedule_library_scan(trigger_headers, user_guid=str(meta.get("user_guid") or ""))
                    _dispatch_official_binding(guid, (trigger_headers or None) if tee_enabled else None, meta)
            except Exception as exc:
                logger.warning("tee finalize execution failed for %s: %s", guid, type(exc).__name__)
                _remove_quiet(path)
            finally:
                if tee_active_token:
                    _tee_active_release(guid, save_scope)
                await cancel_tee_tasks(info_task, user_task)
            if retry_corrupt:
                if CONF.get("tee_save_by_user"):
                    _ensure_user_saved(guid, trigger_headers, gate_key="tee_save_enabled")
                else:
                    _register_background_fetch(_synth_request(trigger_headers), guid, "tee_save_enabled")

        def _close_tee_file() -> None:
            nonlocal fp, part
            if fp is None:
                return
            closing, fp = fp, None
            try:
                closing.close()
            except OSError as disk_exc:
                # buffered write 可能到 close/flush 才报磁盘满；弃件但继续清理连接。
                logger.warning("tee disk write failed for %s: %s", guid, type(disk_exc).__name__)
                _remove_quiet(part)
                part = None

        try:
            tee_enabled = bool(CONF.get("tee_save_enabled"))
            if tee_enabled and CONF.get("tee_save_by_user"):
                user_task = asyncio.create_task(_resolve_storage_user(trigger_headers))
            if full_resource:
                try:
                    directory = ((staged_dir() if (use_staged_save() or CONF.get("tee_save_by_user"))
                                  else tee_save_dir())
                                 if tee_enabled else CONF["cache_dir"])
                    os.makedirs(directory, exist_ok=True)
                    part = os.path.join(directory, f"{cache_safe_guid(guid)}.{uuid4().hex}.part")
                    fp = open(part, "wb")
                except OSError as disk_exc:
                    # 建目录/开文件失败（磁盘满/权限）：放弃落库照常播放
                    logger.warning("tee disk write failed for %s: %s", guid, type(disk_exc).__name__)
                    part = None
                if fp:
                    tee_active_token = _tee_active_acquire(guid, save_scope)
                    if pre_info is None and coro_factory:
                        info_task = asyncio.create_task(coro_factory())

            def _abandon_tee_part() -> None:
                # 本地写盘失败（磁盘满/IO 错）只放弃边听边存，绝不上抛掐断播放流：
                # 上游是好的，客户端不能为落库买单。弃件清走，handoff 条件随之失效。
                nonlocal fp, part
                if fp:
                    try:
                        fp.close()
                    except OSError:
                        pass
                    fp = None
                if part and os.path.exists(part):
                    try:
                        os.remove(part)
                    except OSError:
                        pass
                part = None

            iterator = chunks if chunks is not None else resp.aiter_bytes()
            if first_chunk:
                if first_ms is None:
                    first_ms = int((time.monotonic() - started) * 1000)
                if fp:
                    try:
                        fp.write(first_chunk)
                    except OSError as disk_exc:
                        logger.warning("tee disk write failed for %s: %s", guid, type(disk_exc).__name__)
                        _abandon_tee_part()
                written += len(first_chunk)
                yield first_chunk
            try:
                async for chunk in iterator:
                    if chunk:
                        if first_ms is None:
                            first_ms = int((time.monotonic() - started) * 1000)
                        if fp:
                            try:
                                fp.write(chunk)
                            except OSError as disk_exc:
                                logger.warning("tee disk write failed for %s: %s", guid, type(disk_exc).__name__)
                                _abandon_tee_part()
                        written += len(chunk)
                        yield chunk
            except Exception as exc:
                # An aborted stream must not enter the cache, but it must leave
                # a trace: CDN stalls mid-file were previously invisible in the
                # journal. Client disconnects raise CancelledError (not caught
                # here) and stay silent on purpose.
                upstream_aborted = True
                delivery_outcome = "upstream_error"
                logger.warning("Stream aborted mid-way for %s: %s", guid, type(exc).__name__)
                # issue #48/#50 播放中途断流：补齐断点细节（已发字节 vs 期望总长）
                fn_diag(logger, "stream_abort_detail", guid=guid, written=written,
                        expected=expected if expected is not None else -1, range=range_header or "-")
                raise
            eof = True
            _close_tee_file()
            if part and written >= 1024 and (expected is None or written == expected):
                # 响应体只交接完整下载；发送结束消息后才等待元数据和入库。
                to_finalize = part
                pending_save = lambda: finish_save(to_finalize)
                part = None
        finally:
            _close_tee_file()
            resume_part = None
            if part and os.path.exists(part):
                # 切歌/客户端退出不中断下载：未写完的 part 交接给后台续传任务完成
                # （仅边听边存开启的整轨流且非上游错误；written 不足或续传满载时
                # 按旧语义删除，上游流错误绝不进续传）
                if (tee_enabled and full_resource and not upstream_aborted
                        and written >= 1024 and _tee_handoff_slot_available()):
                    resume_part = part
                    part = None
                else:
                    try:
                        os.remove(part)
                    except OSError:
                        pass
                    part = None
            with anyio.CancelScope(shield=True):
                if pending_save is None:
                    if tee_active_token:
                        _tee_active_release(guid, save_scope)
                    await cancel_tee_tasks(info_task, user_task)
                await close_upstream()
                if resume_part:
                    if CONF.get("tee_save_by_user"):
                        _register_tee_handoff(guid, resume_part, written, expected, ext,
                                              scan_headers_factory, task_scope=save_scope)
                    else:
                        _register_tee_handoff(
                            guid, resume_part, written, expected, ext, scan_headers_factory)
            if not eof and delivery_outcome == "complete":
                delivery_outcome = "client_closed"
            _log_stream_delivery(
                "online", guid, range_header, delivery_outcome, written, expected,
                first_ms, int((time.monotonic() - started) * 1000),
            )

    body_iterator = body()

    class TeeResponse(StreamingResponse):
        async def __call__(self, scope, receive, send):
            nonlocal pending_save
            try:
                await super().__call__(scope, receive, send)
            finally:
                with anyio.CancelScope(shield=True):
                    try:
                        await body_iterator.aclose()
                        await close_upstream()
                    finally:
                        save, pending_save = pending_save, None
                        if save is not None:
                            await save()

    return TeeResponse(body_iterator, status_code=resp.status_code, headers=headers)


def _credential_scope(request: Request) -> str:
    return hashlib.sha256(json.dumps([request.headers.get(k, "") for k in
        ("cookie", "authorization", "x-trim-music-temp-token")]).encode()).hexdigest()


async def _resolve_storage_user(headers: dict | None) -> str | None:
    """Resolve a proven user GUID for isolated saves; ambiguity is never shared."""
    if not headers or not CONF.get("tee_save_by_user"):
        return None
    request = _synth_request(headers)
    client = get_upstream_client(app)
    try:
        probe = client.build_request("GET", "/music/api/v1/user/me", headers=dict(headers))
        response = await asyncio.wait_for(client.send(probe), timeout=4.0)
        try:
            payload = response.json()
        except Exception:
            return None
        finally:
            await response.aclose()
    except Exception:
        return None
    if response.status_code != 200 or not isinstance(payload, dict) or payload.get("code") != 0:
        return None
    data = payload.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    guid = str((user or data if isinstance(data, dict) else {}).get("guid") or "").strip()
    return guid if guid and guid != "shared" else None


async def _user_guid_from_headers(headers: dict | None) -> str:
    return await _resolve_storage_user(headers) or ""


def _retained_track(request: Request, guid: str) -> tuple[dict | None, dict | None]:
    _clean_search_cache()
    for entry in reversed(list(_SEARCH_CACHE.values())):
        if entry.get("credentials") != _credential_scope(request) or entry.get("config", _source_config()) != _source_config():
            continue
        for item in entry.get("items", []):
            if online_guid_from_item(item) == guid:
                return item, entry
            for alternative in item.get("_alternatives", []):
                if online_guid_from_item(alternative) == guid:
                    return alternative, entry
    return None, None


async def _recover_source(request: Request, guid: str, entry: dict | None) -> bool:
    """One bounded source re-search after a backend loses its in-memory IDs."""
    if not entry or not _source_enabled(guid):
        return False
    source = source_from_online_guid(guid)
    recovery_key = "recovered:" + source
    if time.monotonic() - entry.get(recovery_key, -1000) < 30:
        return False
    entry[recovery_key] = time.monotonic()
    keyword = entry.get("keyword", "")
    token = _FETCH_SCOPE.set(_credential_scope(request) + ":play")
    try:
        if source == "netease":
            coro = fetch_netease_search(get_netease_client(request.app), keyword, CONF["netease_search_limit"])
        elif source == "lx":
            # 按目标 GUID 的平台精确重搜（GUID 第 3 段），对齐 musicdl 分支按引擎重搜的行为
            parts = guid.split(":")
            coro = fetch_lx_search(get_lx_client(request.app), keyword, CONF["lx_search_limit"],
                                   sources=[parts[2]] if len(parts) >= 4 else None)
        else:
            selected = [name.strip() for name in str(CONF.get("online_sources") or "").split(",")
                        if name.strip().lower().removesuffix("musicclient") == source.lower()]
            coro = fetch_musicdl_search(get_musicdl_client(request.app), keyword, CONF["online_limit"],
                                       ",".join(selected) or source)
        try:
            result = await asyncio.wait_for(coro, timeout=3.0)
        except Exception:
            return False
        if result is _SUPERSEDED or not result:
            return False
        items = result.get("items", []) if isinstance(result, dict) else result
        if not isinstance(items, list):
            return False
        return any(online_guid_from_item(item) == guid for item in items)
    finally:
        _FETCH_SCOPE.reset(token)


class DeadOnlineMedia(RuntimeError):
    """A resolved LX URL returned a definite unusable HTTP body."""


async def _open_online_stream(request: Request, guid: str, range_header: str | None,
                              force_mp3: bool = False, fresh_url: bool = False, refresh: bool = False,
                              quality_override: str | None = None, purpose: str = "playback",
                              generation: int | None = None, include_quality: bool = False):
    """Resolve and read first bytes before committing HTTP headers to the client.

    fresh_url：lx 直链解析旁路 lxmusic 成功缓存强制刷新（仅重试路径使用）。
    refresh：网易钉住直链弃钉强制重解析（仅重试路径使用）。"""
    source = source_from_online_guid(guid)
    info, _ = _retained_track(request, guid)
    if source == "netease" and info is None:
        info = _online_meta_get(guid)
    headers = {"Accept-Encoding": "identity"}
    if range_header:
        headers["Range"] = range_header
    via_musicdl = False
    owned = None
    resp = None
    ext = None
    actual_quality = "unknown"
    netease_download_quality = None
    netease_download_generation = None
    lx_pin_key = None
    try:
        if source in ("netease", "lx"):
            # issue #55：元数据快路径与取链解析并行发起（此前解析完再串行等
            # 0.75s），成功路径省一整段 info 快路径耗时；解析失败则取消不悬挂
            info_task = asyncio.ensure_future(_fetch_online_info(request, guid, include_lyric=False)) if info is None else None
            try:
                if source == "netease":
                    song_id = song_id_from_online_guid(guid).split(":")[-1]
                    max_q = "exhigh" if ((force_mp3 or _lossless_is_blacklisted(guid)) and not range_header) else None
                    if purpose == "download":
                        netease_download_quality = qp.normalize_quality(
                            quality_override or effective_play_quality_conf(), default=None)
                        netease_download_generation = (
                            _DL_CONFIG_GENERATION if generation is None else int(generation))
                        selected = await _resolve_netease_download_media(
                            get_netease_client(request.app), song_id,
                            netease_download_quality,
                            purpose=purpose, generation=netease_download_generation,
                        )
                        if not selected:
                            return None
                        url = selected["url"]
                        ext = selected.get("ext")
                        actual_quality = selected.get("actual_quality") or "unknown"
                    else:
                        if max_q:
                            fn_diag(logger, "lossless_downgrade", guid=guid, path="stream_open", tier="mp3")
                        url = await resolve_netease_url(get_netease_client(request.app), song_id,
                                                        refresh=refresh or bool(max_q), max_quality=max_q)
                    if not url:
                        return None
                    headers["User-Agent"] = _MEDIA_UA_PC
                else:
                    song_id = song_id_from_online_guid(guid)
                    if purpose != "download" and _lx_fresh_cooldown_active(song_id) and not _lx_url_pin_valid(song_id):
                        return None
                    max_q = "high" if (purpose != "download" and (force_mp3 or _lossless_is_blacklisted(guid)) and not range_header) else None
                    target = _lx_target_quality(
                        max_q, quality_override if purpose == "download" else None)
                    lx_pin_key = _lx_url_cache_key(
                        song_id, target, purpose,
                        generation if purpose == "download" else None, max_q)
                    if max_q:
                        fn_diag(logger, "lossless_downgrade", guid=guid, path="stream_open", tier="mp3")
                    resolved = await resolve_lx_url_shared(
                        get_lx_client(request.app), song_id, fresh=fresh_url,
                        meta=_online_meta_for_request(request, guid), max_quality=max_q,
                        quality_override=quality_override if purpose == "download" else None,
                        purpose=purpose, generation=generation if purpose == "download" else None,
                    )
                    if not resolved:
                        return None
                    url = resolved["url"]
                    ext = resolved.get("ext")
                    actual_quality = _netease_quality_evidence(resolved)
                    headers.update(_lx_media_headers(resolved))
                if info_task is not None:
                    if source == "netease":
                        if info_task.done() and not info_task.cancelled():
                            try:
                                info = info_task.result()
                            except Exception as exc:
                                logger.info("online info unavailable for %s: %s", guid, type(exc).__name__)
                    else:
                        try:
                            info = await asyncio.wait_for(info_task, timeout=0.75)
                        except Exception as exc:
                            logger.info("online info fast-path missed for %s: %s", guid, type(exc).__name__)
            finally:
                if info_task is not None and not info_task.done():
                    info_task.cancel()
            if source == "netease" and purpose != "download":
                # 下载已携带独立解析的格式，不能被同曲播放钉链的另一表示覆盖。
                # issue IKS5FW：扩展名以取链钉链携带的实际交付格式（type/level）
                # 为准；目录启发式（info.ext 按 has_sq/has_hr 推 flac）只作兜底
                # ——无损无权限降档交付 mp3 时，按目录命名 .flac 同样是错标。
                resolve_ext = str(_netease_pin_media(song_id).get("ext") or "").lower()
                ext = resolve_ext or ext
            ext = ext or (info or {}).get("ext")
            # Read timeout must tolerate CDN throttling mid-file: a flat 10s
            # timeout kills long pauses between chunks and surfaces as playback
            # stuck at ~70-80% of the track.
            owned = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
                follow_redirects=True,
            )
            client = owned
            req = client.build_request("GET", url, headers=headers)
        else:
            client = get_musicdl_client(request.app)
            via_musicdl = True
            params = {"id": song_id_from_online_guid(guid), "proxy": "true"}
            # musicdl 只声明 mp3 强制降档能力；七档低目标再由本地真实编码率处理。
            target_q = qp.normalize_quality(quality_override) if quality_override else None
            if purpose == "download" and target_q in ("standard", "higher", "exhigh"):
                params["quality"] = "mp3"
                actual_quality = _netease_quality_evidence(info or {})
            # 损坏无损流的播放回退仍只影响当前播放请求。
            elif purpose != "download" and (force_mp3 or _lossless_is_blacklisted(guid)) and not range_header:
                params["quality"] = "mp3"
            req = client.build_request("GET", "/stream", params=params, headers=headers)
        try:
            resp = await client.send(req, stream=True)
            if source == "netease":
                fn_diag(logger, "netease_cdn", guid=guid, status=resp.status_code, refresh=refresh)
                if resp.status_code >= 500 or resp.status_code in (408, 429):
                    resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").lower()
            if (resp.status_code not in (200, 206)
                    or any(x in content_type for x in ("text/", "json"))
                    or resp.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity")):
                # Reject servers ignoring identity: decoded bytes cannot use encoded
                # Content-Length/Range offsets, and must not enter the audio cache.
                if source == "netease":
                    # 只清理触发失败的用途，下载请求不得失效播放钉链。
                    if purpose == "download" and netease_download_quality is not None:
                        _netease_download_cache_drop(
                            song_id, netease_download_quality, purpose,
                            netease_download_generation or 0, "cdn_unavailable")
                    else:
                        _netease_url_pin_drop(
                            song_id, reason=f"cdn_status_{resp.status_code}_or_non_audio")
                elif source == "lx":
                    _lx_url_pin_drop(lx_pin_key or song_id, reason=f"cdn_status_{resp.status_code}_or_non_audio")
                    # issue #54：fresh 强刷出的直链也打不开，冷却窗内不再重复重解析
                    if fresh_url:
                        _lx_fresh_cooldown_mark(lx_pin_key or song_id)
                    if purpose == "playback" and (resp.status_code in (401, 403, 404, 410)
                            or any(x in content_type for x in ("text/", "json"))):
                        raise DeadOnlineMedia("cdn_unavailable")
                return None
            chunks = resp.aiter_bytes()
            first = await anext(chunks, b"")
        except Exception as exc:
            # 网易超时/临时服务错误保留钉链；显式无效 HTTP 响应与空流在下方定向清理。
            if source == "lx" and not isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
                _lx_url_pin_drop(lx_pin_key or song_id, reason="cdn_error")
                if fresh_url:
                    _lx_fresh_cooldown_mark(lx_pin_key or song_id)
            raise
        if not first:
            if source == "netease":
                if purpose == "download" and netease_download_quality is not None:
                    _netease_download_cache_drop(
                        song_id, netease_download_quality, purpose,
                        netease_download_generation or 0, "empty_stream")
                else:
                    _netease_url_pin_drop(song_id, reason="empty_stream")
            elif source == "lx":
                _lx_url_pin_drop(lx_pin_key or song_id, reason="empty_stream")
                if fresh_url:
                    _lx_fresh_cooldown_mark(lx_pin_key or song_id)
                if purpose == "playback":
                    raise DeadOnlineMedia("empty_stream")
            return None
        detected_ext = None
        if source in ("netease", "lx") and not _nonzero_range(range_header):
            # 字节零处的音频签名优先于取链格式和 CDN Content-Type。
            # 非零 Range 的中间帧不能用于推断整个文件的容器。
            detected_ext = _sniff_audio_ext(first)
            ext = detected_ext or ext
            if source == "lx" and ext and lx_pin_key in _LX_URL_PIN:
                pin, expiry = _LX_URL_PIN[lx_pin_key]
                _LX_URL_PIN[lx_pin_key] = ({**pin, "ext": ext}, expiry)
            elif source == "netease" and purpose != "download" and song_id in _NETEASE_URL_PIN:
                pin = _NETEASE_URL_PIN[song_id]
                _NETEASE_URL_PIN[song_id] = (pin[0], pin[1], {**_netease_pin_media(song_id), "ext": ext})
        # 仅 musicdl 通道会服务端透明降级（坏无损流→官方 mp3 档）：以实际
        # content-type 为准修正扩展名，避免 mp3 字节按 .flac 命名入库。
        # 网易/洛雪直链相反——上游会错报 audio/mpeg，扩展名以解析结果为准。
        downgraded = purpose != "download" and (force_mp3 or _lossless_is_blacklisted(guid)) and not range_header
        if ((via_musicdl or downgraded) and not detected_ext
                and "audio/mpeg" in content_type and (not ext or ext in _LOSSLESS_EXTS)):
            ext = "mp3"
        elif downgraded and not detected_ext and (not ext or ext in _LOSSLESS_EXTS):
            # NetEase returns a URL, not LX's resolved dict. The capped resolver
            # has selected a lossy tier even if CDN headers retain stale metadata.
            ext = (resolved.get("ext") or "mp3") if source == "lx" else "mp3"
        ext = ext or ext_from_content_type(content_type)
        if purpose == "download":
            response_quality = resp.headers.get("x-actual-quality") or resp.headers.get("x-audio-quality")
            if response_quality:
                actual_quality = _netease_quality_evidence({"actual_quality": response_quality})
        result = (resp, owned, ext, info, chunks, first)
        if include_quality:
            result = (*result, actual_quality or "unknown")
        resp = owned = None  # transfer ownership to response iterator
        return result
    finally:
        if resp:
            await resp.aclose()
        if owned:
            await owned.aclose()


_FULL_FETCH_COOLDOWN_S = 1800.0
_full_fetch_tasks: "dict[object, asyncio.Task]" = {}
_full_fetch_failed: "dict[object, float]" = {}
_ensure_user_save_tasks: "dict[object, asyncio.Task]" = {}

# --- 损坏流防护（2026-09-29 实测）-----------------------------------------
# kuwo 官方 CDN 的无损档交付不可解码字节（fLaC 头与 Content-Length 都正常，
# musicdl 库探活只验 URL/扩展名），坏文件一旦入库，官方转码器编到坏点即报
# "transcoding error"、App 端表现为转码下载失败。对策：入库前全量解码校验，
# 坏流丢弃并按 guid 拉黑无损档——此后该曲目取流自动降级 mp3 档（musicdl
# 服务 /stream?quality=mp3）。
_LOSSLESS_EXTS = {"flac", "wav", "ape", "m4a", "alac", "ogg", "opus"}
_LOSSLESS_BAD: "dict[str, float]" = {}
_LOSSLESS_BAD_TTL_S = 6 * 3600.0


def _lossless_blacklist(guid: str) -> None:
    _LOSSLESS_BAD[guid] = time.monotonic()
    source = source_from_online_guid(guid)
    if source == "lx":
        _lx_url_pin_drop(song_id_from_online_guid(guid))
    elif source == "netease":
        _netease_url_pin_drop(song_id_from_online_guid(guid).split(":")[-1], reason="corrupt_lossless")


def _lossless_is_blacklisted(guid: str) -> bool:
    ts = _LOSSLESS_BAD.get(guid)
    if ts is None:
        return False
    if time.monotonic() - ts > _LOSSLESS_BAD_TTL_S:
        _LOSSLESS_BAD.pop(guid, None)
        return False
    return True


_DECODE_TAIL_SLACK_S = 0.35


def _clock_seconds(text: str) -> "float | None":
    parts = str(text or "").split(":")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return None


def _lossless_decode_reached_end(stderr: str) -> bool:
    """音轨已解到容器时长，结尾多余字节触发的同步错误不算损坏。

    飞牛自带 ffmpeg 对合法 FLAC 尾部的填充会报 invalid sync code。
    加上 -xerror 时退出码变成 183，但 out_time 已经等于 Duration。
    中途坏帧会提前停住，解出时长明显短于容器时长。
    """
    decoded_marks = re.findall(r"out_time=(\d+:\d+:\d+(?:\.\d+)?)", stderr or "")
    if not decoded_marks:
        decoded_marks = re.findall(r"(?<![\w])time=(\d+:\d+:\d+(?:\.\d+)?)", stderr or "")
    duration_mark = re.search(r"Duration:\s*(\d+:\d+:\d+(?:\.\d+)?)", stderr or "")
    if not decoded_marks or not duration_mark:
        return False
    decoded = _clock_seconds(decoded_marks[-1])
    duration = _clock_seconds(duration_mark.group(1))
    if decoded is None or duration is None or duration <= 0 or decoded <= 0:
        return False
    return decoded + _DECODE_TAIL_SLACK_S >= duration


def _check_audio_file(path: str) -> tuple[bool, str]:
    """完整音频文件的音轨解码校验。

    使用 -map 0:a:0 -vn -sn -dn -xerror 全量解码首个音轨。
    成功退出返回 (True, "ok")。非零退出时，只有进度已经走到容器时长才放行，
    用来保留尾部有多余字节、正文仍可播放的无损文件。
    中途解码失败返回 (False, "decode_error")；超时返回 (False, "timeout")；
    执行异常返回 (False, "exec_error")。未配置 ffmpeg 时放行，返回 (True, "no_ffmpeg")。
    """
    if not tc.FFMPEG_BIN:
        return True, "no_ffmpeg"
    try:
        r = subprocess.run(
            [
                tc.FFMPEG_BIN, "-hide_banner", "-v", "info", "-nostdin", "-xerror",
                "-progress", "pipe:2",
                "-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn", "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=300,
        )
        if r.returncode == 0 or _lossless_decode_reached_end(r.stderr or ""):
            return True, "ok"
        err_snippet = (r.stderr or "").strip().replace("\n", " ")[:200]
        logger.warning("audio decode check error (rc=%d): %s", r.returncode, err_snippet)
        return False, "decode_error"
    except subprocess.TimeoutExpired:
        logger.warning("audio decode check timed out after 300s for %s", path)
        return False, "timeout"
    except Exception as exc:  # noqa: BLE001
        logger.warning("audio decode check execution error for %s: %s", path, exc)
        return False, "exec_error"


def _audio_file_ok(path: str) -> bool:
    """完整音频文件的解码校验（兼容布尔返回）。"""
    ok, _ = _check_audio_file(path)
    return ok


def _prune_full_fetch_state(now: float) -> None:
    if len(_full_fetch_failed) > 1000:
        for g in [g for g, at in _full_fetch_failed.items() if now - at >= _FULL_FETCH_COOLDOWN_S]:
            del _full_fetch_failed[g]


def _register_background_fetch(request: Request, guid: str, gate_key: str,
                               direct_target: DirectMediaTarget | None = None,
                               *, ignore_global_cache: bool = False) -> bool:
    """后台整轨下载通用注册逻辑，按 gate_key 指定的 CONF 键做门禁。"""
    if not CONF.get(gate_key):
        return False
    headers = copy_incoming_headers(request)
    scope = _storage_scope(headers) if CONF.get("tee_save_by_user") else ""
    task_key = _save_task_key(guid, scope)
    if not CONF.get("tee_save_by_user") and find_cache_file(guid):
        return False
    if CONF.get("tee_save_by_user") and not ignore_global_cache:
        return False
    if task_key in _tee_active:
        # tee 流式下载同 guid 进行中：不重复下载，tee 转正/切歌续传路径会调度后续动作
        return False
    task = _full_fetch_tasks.get(task_key)
    if task is not None and not task.done():
        return False
    now = time.monotonic()
    _prune_full_fetch_state(now)
    if now - _full_fetch_failed.get(task_key, -_FULL_FETCH_COOLDOWN_S) < _FULL_FETCH_COOLDOWN_S:
        return False
    download = (_full_fetch_download(guid, headers, direct_target=direct_target, task_key=task_key)
                if direct_target is not None else _full_fetch_download(guid, headers, task_key=task_key))
    _full_fetch_tasks[task_key] = asyncio.create_task(download)
    return True


def _register_full_fetch(request: Request, guid: str) -> None:
    """定长窗口拉流客户端的边听边存兜底：注册后台整轨下载，客户端请求照常服务。

    should_cache 只认"无 Range / bytes=0-"，窗口内核（如 bytes=0-1048575 一段）
    永远过不了 tee 写盘门；由服务端另起整轨下载落盘补齐。同 guid 去重、
    失败后冷却期内不重试，防止坏源反复打上游。
    """
    if CONF.get("tee_save_by_user"):
        _ensure_user_saved(guid, copy_incoming_headers(request), gate_key="tee_save_enabled")
    else:
        _register_background_fetch(request, guid, "tee_save_enabled")


async def _strict_direct_play_auth(request: Request) -> bool:
    """Fail closed before exposing any external temporary URL."""
    if not any(request.headers.get(key) for key in (
            "cookie", "authorization", "x-trim-music-temp-token", "authx")):
        return False
    try:
        probe = get_upstream_client(request.app).build_request(
            "GET", "/music/api/v1/user/me", headers=copy_incoming_headers(request))
        response = await asyncio.wait_for(get_upstream_client(request.app).send(probe), timeout=4.0)
        try:
            payload = response.json()
        except Exception:
            return False
        finally:
            await response.aclose()
        return (
            response.status_code == 200
            and isinstance(payload, dict)
            and payload.get("code") == 0
            and isinstance(payload.get("data"), dict)
            and bool(payload["data"].get("guid"))
        )
    except Exception as exc:
        fn_diag(logger, "direct_rejected", guid="auth", reason=f"auth_{type(exc).__name__}")
        return False


def _representation_key(*parts: object) -> str:
    return hashlib.sha256("\0".join(str(part) for part in parts).encode("utf-8", "replace")).hexdigest()


def _pin_deadline(value: float | None) -> float:
    if not value:
        return time.monotonic() + 60.0
    return value


def _direct_internal_token() -> str:
    token = os.environ.get("FNMUSIC_INTERNAL_TOKEN", "").strip()
    if not token:
        token = str(dict(parse_env_file(_env_watch_path())[0]).get("FNMUSIC_INTERNAL_TOKEN") or "").strip()
    return token


async def _resolve_direct_target(request: Request, guid: str, source: str) -> DirectMediaTarget:
    provider = "netease" if source == "netease" else "lx" if source == "lx" else "musicdl"
    generation = _DIRECT_PLAY_GENERATIONS[provider]
    now = time.time()
    if source == "netease":
        try:
            from .netease_direct import NeteaseDirectUpgradeUnavailable, upgrade_netease_media_url
        except ImportError:
            from netease_direct import NeteaseDirectUpgradeUnavailable, upgrade_netease_media_url  # type: ignore
        song_id = song_id_from_online_guid(guid).split(":")[-1]
        url = await resolve_netease_url(get_netease_client(request.app), song_id)
        if not url:
            raise RuntimeError("resolve_failed")
        try:
            url = await upgrade_netease_media_url(url)
        except NeteaseDirectUpgradeUnavailable:
            if urlsplit(str(url)).scheme.lower() != "http":
                raise
        pin = _NETEASE_URL_PIN.get(song_id)
        info = _online_meta_for_request(request, guid) or {}
        # issue IKS5FW：直连保存的扩展名同样以取链结果（钉链 meta）为准，
        # 目录启发式只作兜底；网易 CDN Content-Type 不可信。
        ext = str(_netease_pin_media(song_id).get("ext") or info.get("ext") or "")
        return DirectMediaTarget(
            provider=provider, platform="netease", canonical_id=song_id, url=str(url),
            server_headers={"User-Agent": _MEDIA_UA_PC}, ext=ext,
            protocol=urlsplit(str(url)).scheme.lower() or "https",
            resolved_at=now, reuse_deadline=_pin_deadline(pin[1] if pin else None),
            expiry_source="policy", source_generation=generation,
            representation_key=_representation_key(url, "netease", ext),
        )
    if source == "lx":
        song_id = song_id_from_online_guid(guid)
        resolved = await resolve_lx_url_shared(
            get_lx_client(request.app), song_id,
            meta=_online_meta_for_request(request, guid))
        if not resolved or not resolved.get("url"):
            raise RuntimeError("resolve_failed")
        pin = _LX_URL_PIN.get(song_id)
        ext = str(resolved.get("ext") or "")
        # 直连同样只能使用实际品质字段，不能把LX解析请求回显重新补成实测值。
        quality = _netease_quality_evidence(resolved)
        return DirectMediaTarget(
            provider=provider, platform=(guid.split(":")[2:3] or [""])[0], canonical_id=song_id,
            url=str(resolved["url"]), protocol=str(resolved.get("protocol") or "https"),
            server_headers=_lx_media_headers(resolved), ext=ext,
            actual_quality=quality, resolved_at=now,
            reuse_deadline=_pin_deadline(pin[1] if pin else None), expiry_source="policy",
            source_generation=generation, representation_key=_representation_key(resolved["url"], ext, quality),
        )

    token = _direct_internal_token()
    if not token:
        raise PermissionError("internal_authentication_missing")
    response = await get_musicdl_client(request.app).get(
        "/internal/resolve",
        params={"id": song_id_from_online_guid(guid)},
        headers={"X-Internal-Token": token},
        timeout=16.0,
    )
    if response.status_code == 404:
        _, entry = _retained_track(request, guid)
        if await _recover_source(request, guid, entry):
            response = await get_musicdl_client(request.app).get(
                "/internal/resolve", params={"id": song_id_from_online_guid(guid)},
                headers={"X-Internal-Token": token}, timeout=16.0)
    if response.status_code != 200:
        raise RuntimeError(f"resolve_http_{response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("url"):
        raise RuntimeError("resolve_invalid_response")
    ext = str(payload.get("ext") or "")
    quality = str(payload.get("actual_quality") or "")
    try:
        file_size = int(payload.get("file_size")) if payload.get("file_size") is not None else None
    except (TypeError, ValueError):
        file_size = None
    deadline = float(payload.get("reuse_deadline") or 0.0)
    return DirectMediaTarget(
        provider=provider, platform=str(payload.get("platform") or ""), canonical_id=str(payload.get("canonical_id") or ""),
        url=str(payload["url"]), protocol=str(payload.get("protocol") or "https"),
        server_headers=dict(payload.get("server_headers") or {}), ext=ext,
        actual_quality=quality, file_size=file_size,
        resolved_at=float(payload.get("resolved_at") or now),
        reuse_deadline=deadline - time.time() + time.monotonic(),
        upstream_expires_at=payload.get("upstream_expires_at"),
        expiry_source=str(payload.get("expiry_source") or "unknown"),
        source_generation=generation,
        representation_key=_representation_key(payload["url"], ext, quality, payload.get("canonical_id")),
        selection_id=str(payload.get("selection_id") or ""),
    )


def _nonzero_range(range_header: str | None) -> bool:
    value = str(range_header or "").strip()
    return bool(value and not re.fullmatch(r"bytes\s*=\s*0-\d*", value, re.I))


def _direct_scope(request: Request) -> str:
    return _representation_key(_credential_scope(request), request.headers.get("authx", "")
                               if not any(request.headers.get(key) for key in (
                                   "cookie", "authorization", "x-trim-music-temp-token")) else "")


def _direct_source_config() -> str:
    return json.dumps([_source_config(), CONF.get("quality_mode"), CONF.get("lx_source_list")],
                      sort_keys=True, default=str)


def _direct_http_blocked(url: str) -> bool:
    """「允许 HTTP」关闭时，非 https 的直链不下发给客户端。

    只看地址自身的协议：lx 回传的 protocol 字段默认 https，musicdl 的 protocol
    字段表示媒体类型（普通流或 HLS），都不能用来判断传输协议。
    """
    if CONF.get("direct_allow_http"):
        return False
    return urlsplit(str(url)).scheme.lower() != "https"


def _direct_file_response_guard(request: Request, guid: str, path: str) -> Response | None:
    if request.query_params.get("_ext_hls_stub") == "1":
        return None
    source = source_from_online_guid(guid)
    provider = source if source in ("netease", "lx") else "musicdl"
    if not CONF.get(_DIRECT_PLAY_CONF_KEYS[provider]):
        return None
    scope = _direct_scope(request)
    if _nonzero_range(request.headers.get("range")):
        # 策略改道期间的续传按「直连关闭」处理：不因缺少文件指纹而拒绝
        if (not _DIRECT_FILE_BINDINGS.matches(scope, guid, path)
                and not _direct_policy_relayed(scope, guid)):
            return _direct_error(409, "range_identity_unavailable")
    else:
        try:
            _DIRECT_FILE_BINDINGS.remember(scope, guid, path)
        except OSError:
            return _direct_error(409, "file_identity_unavailable")
        _DIRECT_TARGET_BINDINGS.forget(scope, guid)
    return None


def _direct_error(status: int, reason: str) -> JSONResponse:
    return JSONResponse(
        content={"code": status, "msg": "direct play unavailable", "data": {"reason": reason}},
        status_code=status, headers={"Cache-Control": "no-store"},
    )


async def _direct_redirect_response(request: Request, guid: str) -> Response | None:
    source = source_from_online_guid(guid)
    if not is_online_guid(guid) or not source:
        return None
    provider = {"netease": "netease", "lx": "lx"}.get(source, "musicdl")
    scope = _direct_scope(request)
    range_header = request.headers.get("range")
    if request.query_params.get("_ext_hls_stub") == "1":
        fn_diag(logger, "direct_bypassed", guid=guid, reason="hls_stub")
        return None
    if not CONF.get(_DIRECT_PLAY_CONF_KEYS[provider]):
        if _nonzero_range(range_header) and _DIRECT_TARGET_BINDINGS.known(scope, guid):
            return _direct_error(409, "range_identity_unavailable")
        fn_diag(logger, "direct_bypassed", guid=guid, reason="switch_disabled")
        return None
    if not _source_enabled(guid):
        fn_diag(logger, "direct_rejected", guid=guid, reason="source_unavailable")
        return _direct_error(503, "source_unavailable")
    generation = _DIRECT_PLAY_GENERATIONS[provider]
    config = _direct_source_config()
    if not await _strict_direct_play_auth(request):
        fn_diag(logger, "direct_rejected", guid=guid, reason="authorization_failed")
        return _direct_error(401, "authorization_failed")
    binding = _DIRECT_TARGET_BINDINGS.get(scope, guid)
    if binding is not None and binding.generation != generation:
        fn_diag(logger, "direct_rejected", guid=guid, reason="generation_changed")
        return _direct_error(409, "generation_changed")
    if _nonzero_range(range_header):
        if binding is None:
            fn_diag(logger, "direct_rejected", guid=guid, reason="range_identity_unavailable")
            return _direct_error(409, "range_identity_unavailable")
        decision = await asyncio.to_thread(validate_media_url, binding.target.url, require_https=False)
        if not decision.ok:
            return _direct_error(502, decision.reason)
    elif binding is None:
        try:
            target = await _resolve_direct_target(request, guid, source)
        except PermissionError as exc:
            fn_diag(logger, "direct_resolve_failed", guid=guid, reason=str(exc))
            return _direct_error(503, str(exc))
        except Exception as exc:
            fn_diag(logger, "direct_resolve_failed", guid=guid, reason=type(exc).__name__)
            return _direct_error(502, "resolve_failed")
        if target.source_generation != generation or _DIRECT_PLAY_GENERATIONS[provider] != generation:
            fn_diag(logger, "direct_rejected", guid=guid, reason="generation_changed")
            return _direct_error(409, "generation_changed")
        if target.reuse_deadline <= time.monotonic():
            return _direct_error(502, "target_expired")
        if target.ext.lower() in ("m3u8", "m3u") or target.protocol.lower() in ("hls", "m3u8"):
            return _direct_error(502, "original_file_required")
        decision = await asyncio.to_thread(validate_media_url, target.url, require_https=False)
        if not decision.ok:
            fn_diag(logger, "direct_rejected", guid=guid, reason=decision.reason, host=decision.host)
            return _direct_error(502, decision.reason)
        if (generation != _DIRECT_PLAY_GENERATIONS[provider] or config != _direct_source_config()
                or not CONF.get(_DIRECT_PLAY_CONF_KEYS[provider]) or not _source_enabled(guid)):
            return _direct_error(409, "generation_changed")
        if _direct_http_blocked(target.url):
            # 按策略跳过直连，不属于直连失败：地址已通过公网校验，只是协议不符合
            # 当前设置。不建立绑定并返回 None，由调用方沿用 NAS 中转链路。
            fn_diag(logger, "direct_bypassed", guid=guid, provider=provider,
                    reason="http_disabled", host=hostname_for_log(target.url))
            _remember_direct_policy_relay(scope, guid)
            return None
        binding = _DIRECT_TARGET_BINDINGS.put(
            scope, guid, target, generation,
            min(300.0, target.reuse_deadline - time.monotonic()),
        )
        # 恢复直连后，这个客户端的续传重新按直连规则处理
        _DIRECT_POLICY_RELAY.pop(f"{scope}\0{guid}", None)
        _DIRECT_FILE_BINDINGS.forget(scope, guid)
    else:
        decision = await asyncio.to_thread(validate_media_url, binding.target.url, require_https=False)
        if not decision.ok:
            fn_diag(logger, "direct_rejected", guid=guid, reason=decision.reason, host=decision.host)
            return _direct_error(502, decision.reason)

    if (not CONF.get(_DIRECT_PLAY_CONF_KEYS[provider]) or _DIRECT_PLAY_GENERATIONS[provider] != generation
            or config != _direct_source_config() or not _source_enabled(guid)):
        fn_diag(logger, "direct_rejected", guid=guid, reason="disabled_after_resolve")
        return _direct_error(409, "disabled_after_resolve")
    if time.monotonic() >= binding.expires_at:
        return _direct_error(409, "target_expired")
    background_save = False
    if request.method == "GET" and CONF.get("tee_save_enabled"):
        if CONF.get("tee_save_by_user"):
            _ensure_user_saved(guid, copy_incoming_headers(request),
                               gate_key="tee_save_enabled", direct_target=binding.target)
            background_save = True
        else:
            background_save = _register_background_fetch(
                request, guid, "tee_save_enabled", direct_target=binding.target)
    fn_diag(
        logger, "direct_redirect_issued", guid=guid, provider=provider,
        method=request.method, host=hostname_for_log(binding.target.url),
        range_kind="nonzero" if _nonzero_range(range_header) else "initial",
        generation=generation, expiry_source=binding.target.expiry_source,
        background_save=background_save,
    )
    return RedirectResponse(
        binding.target.url,
        status_code=302,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _register_fav_autobind(request: Request, guid: str, user_guid: str = "",
                           playlist_guid: str | None = None) -> None:
    """收藏/加入歌单的在线歌曲自动绑定本地：登记官方绑定意图并确保整轨下载落库。

    下载不与边听边存重复：tee 正在流式下载或后台任务在途时只登记意图，由对应
    完成路径（tee 转正 / 后台整轨下载 / 切歌续传）统一调度官方绑定。文件已在
    曲库时无需下载，直接尝试官方绑定（官方可能已扫入库）；命中的只是试听/
    暂存缓存时先转存进曲库（issue #82：官方扫描不进 cache 目录，空等必超时）。
    带 playlist_guid 的调用方必须先通过 _playlist_download_intent 证实为用户
    显式保存（issue #120）：官方客户端会把整份搜索结果批量 add-track 进自动
    创建的播放列表，该形态绝不能触发批量下载。
    """
    if not CONF.get("fav_auto_bind"):
        return
    headers = copy_incoming_headers(request)
    if user_guid:
        _register_bind_intent(guid, user_guid, headers, playlist_guid)
    if CONF.get("tee_save_by_user"):
        _ensure_user_saved(guid, headers, gate_key="fav_auto_bind")
        return
    cached = find_cache_file(guid)
    if cached:
        if _is_rolling_cache_stem(cached, guid):
            _schedule_rolling_promote(guid, headers, cached)
        else:
            _dispatch_official_binding(guid, headers, None)
        return
    _register_background_fetch(request, guid, "fav_auto_bind")


async def _info_for_background_save(request: Request, guid: str, info: dict | None) -> dict:
    """后台整轨/续传落盘前补齐元数据。

    本地推荐歌单、网易账号歌单、历史/收藏里已有标题就用那份，不再打源站。
    都没有时再拉一次歌曲信息（数秒，不占播放起播的 0.75 秒窗口）。
    """
    base = dict(info or {})
    if _tag_fields(base)[0]:
        return base
    local = _lookup_playlist_cache_track(guid) or _lookup_online_snapshot(guid)
    if local and _tag_fields(local)[0]:
        merged = dict(local)
        if base.get("ext"):
            merged["ext"] = base["ext"]
        if base.get("lyric"):
            merged["lyric"] = base["lyric"]
        return merged
    try:
        fetched = await asyncio.wait_for(_fetch_online_info(request, guid), timeout=4.0)
    except Exception as exc:
        logger.info("background online info missed for %s: %s", guid, type(exc).__name__)
        return base
    if isinstance(fetched, dict) and _tag_fields(fetched)[0]:
        if base.get("ext") and not fetched.get("ext"):
            fetched = dict(fetched)
            fetched["ext"] = base["ext"]
        return fetched
    logger.info("background online info empty for %s", guid)
    return base


async def _open_direct_save(request: Request, guid: str, target: DirectMediaTarget):
    if target.reuse_deadline <= time.monotonic():
        return None
    owned = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=True)
    response = None
    try:
        headers = {**target.server_headers, "Accept-Encoding": "identity"}
        headers = {key: value for key, value in headers.items() if key.lower() != "range"}
        if target.provider == "musicdl":
            if not target.selection_id or not _direct_internal_token():
                return None
            await owned.aclose()
            owned = None
            client = get_musicdl_client(request.app)
            outgoing = client.build_request(
                "GET", "/internal/stream", params={"selection": target.selection_id},
                headers={"X-Internal-Token": _direct_internal_token()})
        else:
            client = owned
            outgoing = client.build_request("GET", target.url, headers=headers)
        response = await client.send(outgoing, stream=True)
        content_type = response.headers.get("content-type", "").lower()
        if (response.status_code != 200 or any(value in content_type for value in ("text/", "json"))
                or response.headers.get("content-encoding", "identity").lower() not in ("", "identity")):
            return None
        chunks = response.aiter_bytes()
        first = await anext(chunks, b"")
        if not first:
            return None
        ext = target.ext
        if not ext and target.provider == "netease":
            # issue IKS5FW：网易 CDN 会把 flac 错报为 audio/mpeg；扩展名缺失时
            # 先按首字节魔数识别，Content-Type 只作最后兜底。
            ext = _sniff_audio_ext(first)
        result = (response, owned, ext or ext_from_content_type(content_type),
                  _online_meta_for_request(request, guid), chunks, first)
        response = owned = None
        return result
    finally:
        if response is not None:
            await response.aclose()
        if owned is not None:
            await owned.aclose()


async def _full_fetch_download(guid: str, cred_headers: dict, force_mp3: bool = False,
                               fresh_url: bool = False, direct_target: DirectMediaTarget | None = None,
                               task_key: object | None = None) -> None:
    """后台整轨下载 online guid 并落盘（独立于客户端连接，不占播放路径预算）。

    无损档解码校验失败时按 guid 拉黑并自动以 mp3 档重试一次（服务端
    quality=mp3），两次都坏才宣告失败——坏字节绝不入库。
    fresh_url：解析直链时旁路 lxmusic 成功缓存（续传回退/坏流重试等确认旧链
    不可信的路径使用，force_mp3 重试同样强制刷新）。"""
    part = None
    resp = None
    owned = None
    save_scope = (_storage_scope(cred_headers) if CONF.get("tee_save_by_user") else "")
    task_key = task_key if task_key is not None else _save_task_key(guid, save_scope)
    save_user = await _resolve_storage_user(cred_headers) or ""
    try:
        # 合成最小 Request scope（触发请求的凭证头 + app 实例），完整复用在线取
        # 流的解析/元数据/首字节校验逻辑；Range 传 None 保证拿到完整资源。
        fake_request = _synth_request(cred_headers)
        if direct_target is not None:
            opened = await _open_direct_save(fake_request, guid, direct_target)
        else:
            opened = await _open_online_stream(fake_request, guid, None, force_mp3=force_mp3,
                                               fresh_url=fresh_url or force_mp3)
        if not opened:
            raise RuntimeError("open failed")
        resp, owned, ext, info, chunks, first = opened
        expected = None
        length = resp.headers.get("content-length", "")
        if length.isdigit():
            expected = int(length)
        # staged 模式下先落本地暂存区，完整下载并加工后再一次性写入目标目录
        directory = staged_dir() if (use_staged_save() or CONF.get("tee_save_by_user")) else tee_save_dir()
        os.makedirs(directory, exist_ok=True)
        part = os.path.join(directory, f"{cache_safe_guid(guid)}.{uuid4().hex}.part")
        written = 0
        with open(part, "wb") as fp:
            if first:
                fp.write(first)
                written += len(first)
            async for chunk in chunks:
                if chunk:
                    fp.write(chunk)
                    written += len(chunk)
        if written < 1024 or (expected is not None and written != expected):
            raise RuntimeError(f"size mismatch written={written} expected={expected}")
        info = await _info_for_background_save(fake_request, guid, info)
        ext = ext or (info or {}).get("ext") or "mp3"
        if ext in _LOSSLESS_EXTS:
            ok, reason = await asyncio.to_thread(_check_audio_file, part)
            if not ok and reason in ("timeout", "exec_error"):
                # 瞬时负载/fork 失败不代表流损坏：后台任务无等待方，稍候重验一次
                await asyncio.sleep(5)
                ok, reason = await asyncio.to_thread(_check_audio_file, part)
            if not ok:
                if reason == "decode_error":
                    _lossless_blacklist(guid)
                logger.warning("audio decode check failed for %s (ext=%s bytes=%d)", guid, ext, written)
                # 坏流不落库：关掉当前连接后改要 mp3 档重来一次
                with anyio.CancelScope(shield=True):
                    if resp:
                        await resp.aclose()
                    if owned:
                        await owned.aclose()
                    resp = owned = None
                if direct_target is None and not force_mp3 and reason == "decode_error":
                    logger.warning("retrying %s with mp3 tier after corrupt lossless stream", guid)
                    if CONF.get("tee_save_by_user"):
                        await _full_fetch_download(guid, cred_headers, force_mp3=True,
                                                   fresh_url=True, task_key=task_key)
                    else:
                        await _full_fetch_download(guid, cred_headers, force_mp3=True, fresh_url=True)
                    return
                if reason in ("timeout", "exec_error"):
                    # 两次校验仍无定论：完整字节不销毁（遗留 .part 交由垃圾清理），
                    # 本次按失败计，等待下次触发重新下载校验。
                    part = None
                raise RuntimeError("corrupt stream even at mp3 tier" if force_mp3 else f"decode check failed: {reason}")
        if CONF.get("tee_save_by_user"):
            meta = await asyncio.to_thread(
                _tee_finalize, part, guid, ext, info or {}, True, already_verified=True,
                task_scope=save_scope, user_guid=save_user)
        else:
            meta = await asyncio.to_thread(
                _tee_finalize, part, guid, ext, info or {}, True, already_verified=True)
        part = None
        if not meta:
            logger.warning("Background full fetch finalize rejected for %s", guid)
            raise RuntimeError("finalize rejected")
        logger.info("Background full fetch saved %s (%d bytes)", guid, written)
        await _auto_lyric_after_finalize(fake_request, guid, meta)
        if not (meta or {}).get("deferred"):
            if meta.get("user_guid"):
                _schedule_library_scan(cred_headers, user_guid=str(meta["user_guid"]))
            else:
                _schedule_library_scan(cred_headers)
            _dispatch_official_binding(guid, cred_headers, meta)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        _full_fetch_failed[task_key] = time.monotonic()
        logger.warning("Background full fetch failed for %s: %s", guid, type(e).__name__)
    finally:
        if part and os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass
        with anyio.CancelScope(shield=True):
            if resp:
                await resp.aclose()
            if owned:
                await owned.aclose()
        if _full_fetch_tasks.get(task_key) is asyncio.current_task():
            del _full_fetch_tasks[task_key]


# === 边听边存 tee 活跃跟踪 + 切歌续传交接 ===
# 需求：开启边听边存后听歌即下载，切歌不中断下载；收藏/加歌单与正在进行的
# tee 下载不重复拉流。

_tee_active: "dict[object, int]" = {}
_tee_handoff_active: "set[object]" = set()


def _tee_active_acquire(guid: str, scope: str = "") -> bool:
    key = _save_task_key(guid, scope)
    _tee_active[key] = _tee_active.get(key, 0) + 1
    return True


def _tee_active_release(guid: str, scope: str = "") -> None:
    key = _save_task_key(guid, scope)
    left = _tee_active.get(key, 0) - 1
    if left > 0:
        _tee_active[key] = left
    else:
        _tee_active.pop(key, None)


def _tee_handoff_slot_available() -> bool:
    """续传并发上限（FNMUSIC_TEE_HANDOFF_MAX，0=关闭）：防快速跳歌形成下载洪泛。"""
    try:
        limit = int(CONF.get("tee_handoff_max") or 0)
    except (TypeError, ValueError):
        limit = 0
    return limit > 0 and len(_tee_handoff_active) < limit


def _remove_quiet(path: str | None) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _synth_request(cred_headers: dict) -> Request:
    """合成最小 Request scope（凭证头 + app 实例），供后台下载复用在线取流逻辑。"""
    scope_headers = [
        (str(k).lower().encode("latin-1"), str(v).encode("latin-1"))
        for k, v in (cred_headers or {}).items()
    ]
    return Request({"type": "http", "headers": scope_headers, "app": app})


def _storage_scope(headers: dict | None) -> str:
    if not headers:
        return "anonymous"
    try:
        return _credential_scope(_synth_request(headers))
    except Exception:
        return "anonymous"


def _save_task_key(guid: str, scope: str = "") -> object:
    return (scope, guid) if CONF.get("tee_save_by_user") and scope else guid


async def _copy_saved_audio_for_user(guid: str, user_guid: str, source: str,
                                     headers: "dict | None", info: "dict | None" = None) -> None:
    stage = staged_dir()
    os.makedirs(stage, exist_ok=True)
    descriptor, part = tempfile.mkstemp(prefix="user-copy-", dir=stage)
    os.close(descriptor)
    try:
        shutil.copyfile(source, part)
        src = dict(info or {})
        title, artist, album = _tee_metadata_fallback(guid, "", "", "", src)
        title = strip_source_tag(title)
        if not (title and artist):
            return
        ext = os.path.splitext(source)[1].lstrip(".").lower() or "mp3"
        meta = await asyncio.to_thread(
            _tee_finalize, part, guid, ext,
            {"title": title, "artist": artist, "album": album}, True,
            already_verified=True, user_guid=user_guid,
            task_scope=_storage_scope(headers),
        )
        part = ""
        if not meta or meta.get("deferred"):
            return
        await _auto_lyric_after_finalize(_synth_request(headers or {}), guid, meta)
        _schedule_library_scan(headers, user_guid=user_guid)
        _dispatch_official_binding(guid, headers, meta)
    finally:
        if part:
            _remove_quiet(part)


async def _ensure_user_saved_task(guid: str, headers: dict, gate_key: str,
                                  direct_target: DirectMediaTarget | None = None) -> None:
    try:
        if not CONF.get(gate_key) or not CONF.get("tee_save_by_user"):
            return
        user_guid = await _resolve_storage_user(headers)
        if not user_guid or not CONF.get(gate_key) or not CONF.get("tee_save_by_user"):
            return
        if find_saved_user_file(guid, user_guid):
            saved = find_saved_user_file(guid, user_guid)
            src: dict = {}
            title, artist, album = _tee_metadata_fallback(guid, "", "", "", src)
            _dispatch_official_binding(guid, headers, {
                "dest": saved, "title": title, "artist": artist,
                "album": album, "user_guid": user_guid,
            })
            return
        source = find_cache_file(guid)
        if not source:
            source = _find_user_retry_file(guid, _storage_scope(headers))
        if source and os.path.getsize(source) > 0:
            await _copy_saved_audio_for_user(guid, user_guid, source, headers)
            return
        _register_background_fetch(
            _synth_request(headers), guid, gate_key,
            direct_target=direct_target, ignore_global_cache=True,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("per-user save failed for %s: %s", guid, type(exc).__name__)


def _ensure_user_saved(guid: str, headers: dict, *, gate_key: str = "tee_save_enabled",
                       direct_target: DirectMediaTarget | None = None) -> None:
    if not CONF.get(gate_key) or not CONF.get("tee_save_by_user") or not headers:
        return
    key = _save_task_key(guid, _storage_scope(headers))
    existing = _ensure_user_save_tasks.get(key)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(
        _ensure_user_saved_task(guid, dict(headers), gate_key, direct_target)
    )
    _ensure_user_save_tasks[key] = task

    def done(finished: asyncio.Task, key=key) -> None:
        if _ensure_user_save_tasks.get(key) is finished:
            del _ensure_user_save_tasks[key]

    task.add_done_callback(done)


def _register_tee_handoff(guid: str, part: str, written: int, expected: int | None,
                          ext: str | None, headers_factory: "Callable[[], dict] | None",
                          *, task_scope: str = "") -> None:
    """tee 流式下载被客户端中断（切歌/退出）后，把未完成的 part 交给后台续传完成。"""
    if find_cache_file(guid):
        _remove_quiet(part)
        return
    headers = headers_factory() if headers_factory is not None else {}
    scope = task_scope or (_storage_scope(headers) if CONF.get("tee_save_by_user") else "")
    task_key = _save_task_key(guid, scope)
    task = _full_fetch_tasks.get(task_key)
    if task is not None and not task.done():
        # 已有在途整轨下载：交给它完成，不重复续传
        _remove_quiet(part)
        return
    now = time.monotonic()
    _prune_full_fetch_state(now)
    if now - _full_fetch_failed.get(task_key, -_FULL_FETCH_COOLDOWN_S) < _FULL_FETCH_COOLDOWN_S:
        _remove_quiet(part)
        return
    task = asyncio.create_task(_tee_handoff_download(guid, part, written, expected, ext,
                                                     headers, task_key=task_key))
    _full_fetch_tasks[task_key] = task
    _tee_handoff_active.add(task_key)

    def _done(t: "asyncio.Task") -> None:
        _tee_handoff_active.discard(task_key)
        if _full_fetch_tasks.get(task_key) is t:
            del _full_fetch_tasks[task_key]

    task.add_done_callback(_done)


async def _tee_handoff_download(guid: str, part: str, written: int, expected: int | None,
                                ext: str | None, cred_headers: dict, *,
                                task_key: object | None = None) -> None:
    """续传被中断的 tee 下载；源不支持断点续传或长度不符时回退整轨重下。"""
    save_scope = _storage_scope(cred_headers) if CONF.get("tee_save_by_user") else ""
    save_user = await _resolve_storage_user(cred_headers) or ""
    try:
        resumed = await _resume_part_download(
            guid, part, written, expected, ext, cred_headers,
            user_guid=save_user, task_scope=save_scope)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Tee handoff resume error for %s: %s", guid, type(e).__name__)
        resumed = False
    if resumed:
        return
    _remove_quiet(part)
    # 续传失败（打开失败/非 206/长度不符）大概率是解析直链已失效：整轨重下时
    # 旁路 lxmusic 成功缓存强制刷新，避免拿同一条死链再失败一轮
    if CONF.get("tee_save_by_user"):
        await _full_fetch_download(guid, cred_headers, fresh_url=True, task_key=task_key)
    else:
        await _full_fetch_download(guid, cred_headers, fresh_url=True)


async def _resume_part_download(guid: str, part: str, written: int, expected: int | None,
                                ext: str | None, cred_headers: dict, *,
                                user_guid: str = "", task_scope: str = "") -> bool:
    """Range 断点续拉剩余字节追加进 part；不可续传返回 False（调用方回退整轨重下）。"""
    fake_request = _synth_request(cred_headers)
    opened = await _open_online_stream(fake_request, guid, f"bytes={written}-")
    if not opened:
        return False
    resp, owned, stream_ext, info, chunks, first = opened
    try:
        if resp.status_code != 206:
            # 源忽略 Range 返回 200：无法续传
            return False
        match = re.fullmatch(
            r"bytes\s+(\d+)-(\d+)/(\d+)", resp.headers.get("content-range", "").strip(), re.I,
        )
        if not match or int(match.group(1)) != written:
            return False
        total = int(match.group(3))
        if total <= 0 or (expected is not None and total != expected):
            return False
        append_written = 0
        with open(part, "ab") as fp:
            if first:
                fp.write(first)
                append_written += len(first)
            async for chunk in chunks:
                if chunk:
                    fp.write(chunk)
                    append_written += len(chunk)
        final_size = written + append_written
        if final_size < 1024 or final_size != total:
            raise RuntimeError(f"resume size mismatch final={final_size} total={total}")
        info = await _info_for_background_save(fake_request, guid, info)
        resolved_ext = ext or stream_ext or (info or {}).get("ext") or "mp3"
        if CONF.get("tee_save_by_user"):
            meta = await asyncio.to_thread(
                _tee_finalize, part, guid, resolved_ext, info or {}, True,
                task_scope=task_scope, user_guid=user_guid)
        else:
            meta = await asyncio.to_thread(
                _tee_finalize, part, guid, resolved_ext, info or {}, True)
        if not meta:
            logger.warning("Tee handoff resume rejected for %s", guid)
            return False
        logger.info("Tee handoff resumed %s (+%d bytes, total %d)", guid, append_written, final_size)
        await _auto_lyric_after_finalize(fake_request, guid, meta)
        if not (meta or {}).get("deferred"):
            if meta.get("user_guid"):
                _schedule_library_scan(cred_headers, user_guid=str(meta["user_guid"]))
            else:
                _schedule_library_scan(cred_headers)
            _dispatch_official_binding(guid, cred_headers, meta)
        return True
    finally:
        with anyio.CancelScope(shield=True):
            await resp.aclose()
            if owned:
                await owned.aclose()


# === 官方绑定：下载落库 → 等官方扫入库 → 写官方收藏/歌单 → 删本地映射 ===
# 官方接口只认曲库内 guid：先只读轮询官方 music.db 拿到新入库曲目的官方 guid，
# 再用触发时刻的凭证头直调官方写接口；成功后删除本地映射条目（官方列表唯一
# 显示，避免同一首歌官方/本地映射重复出现两次），失败保留本地映射兜底并
# 由列表读取路径自愈重试。凭证头仅留内存，绝不落盘。

_BIND_POLL_INTERVAL_S = 3.0
_BIND_RETRY_THROTTLE_S = 60.0
_BIND_RETRY_BATCH = 5
# issue #180：每轮最多检查的 pending 条目数；缺文件、退避中的条目不占派发名额
_BIND_RETRY_SCAN_LIMIT = 4 * _BIND_RETRY_BATCH
# 等待入库超时后的重试退避：60 秒起逐次翻倍、封顶 15 分钟
_BIND_RETRY_BACKOFF_BASE_S = 60.0
_BIND_RETRY_BACKOFF_MAX_S = 900.0
# 绑定等入库卡住时的内置补扫：落盘后先给官方文件事件留出的宽限，以及同一用户
# 两次补扫的最短间隔
_BIND_SCAN_GRACE_S = 15.0
_BIND_SCAN_MIN_INTERVAL_S = 300.0
# guid -> user_guid -> {"fav": bool, "playlists": set[str], "headers": dict}
_bind_pending: "dict[str, dict[str, dict]]" = {}
_bind_tasks: "dict[tuple[str, str], asyncio.Task]" = {}
_bind_retry_last: "dict[str, float]" = {}
_bind_retry_cursor: "dict[str, int]" = {}
# user_guid -> guid -> (等待入库超时次数, 下次可重试的 monotonic 时刻)
_bind_retry_backoff: "dict[str, dict[str, tuple[int, float]]]" = {}
_bind_scan_last: "dict[str, float]" = {}


def _register_bind_intent(guid: str, user_guid: str, headers: "dict | None",
                          playlist_guid: str | None = None) -> None:
    """登记官方绑定意图（收藏或加入歌单），由下载完成路径统一调度执行。"""
    if not guid or not user_guid:
        return
    users = _bind_pending.setdefault(guid, {})
    intent = users.get(user_guid)
    if intent is None:
        intent = {"fav": False, "playlists": set(), "headers": dict(headers or {})}
        users[user_guid] = intent
    elif headers:
        intent["headers"] = dict(headers)
    if playlist_guid:
        intent["playlists"].add(playlist_guid)
    else:
        intent["fav"] = True


def _musicdb_privileged_read():
    """官方曲库只读租约。降权后的运行身份过不了曲库目录 ACL。"""
    try:
        from . import musicdb
    except ImportError:
        import musicdb
    return musicdb.privileged_read()


def _open_music_db(db: str):
    """在调用方已持有的 root 租约内打开官方库。打不开返回 None。"""
    try:
        return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error as exc:
        logger.debug("official music db open failed: %s", type(exc).__name__)
        return None


def _note_bind_wait_timeout(user_guid: str, guid: str) -> None:
    """等待官方入库超时：记一次失败并按指数退避，暂时不再占用重试名额。"""
    bucket = _bind_retry_backoff.setdefault(user_guid, {})
    fails = bucket.get(guid, (0, 0.0))[0] + 1
    delay = min(_BIND_RETRY_BACKOFF_BASE_S * (2 ** min(fails - 1, 4)), _BIND_RETRY_BACKOFF_MAX_S)
    bucket[guid] = (fails, time.monotonic() + delay)


def _clear_bind_backoff(user_guid: str, guid: str) -> None:
    bucket = _bind_retry_backoff.get(user_guid)
    if bucket and guid in bucket:
        bucket.pop(guid, None)
        if not bucket:
            _bind_retry_backoff.pop(user_guid, None)


def _bind_in_backoff(user_guid: str, guid: str) -> bool:
    entry = _bind_retry_backoff.get(user_guid, {}).get(guid)
    return bool(entry and time.monotonic() < entry[1])


def _default_scan_body(dest: str = "") -> str:
    """内置补扫的请求体：官方客户端调扫描接口时带曲库 guid，按落盘文件所在曲库取。

    官方库读不了、或文件不在任何共享曲库目录下时退回空 guid。
    """
    db = str(CONF.get("music_db") or "")
    if not db or not dest:
        return _DEFAULT_SCAN_BODY
    try:
        folder = os.path.dirname(os.path.realpath(dest))
    except OSError:
        folder = os.path.dirname(dest)
    try:
        with _musicdb_privileged_read():
            con = _open_music_db(db)
            if con is None:
                return _DEFAULT_SCAN_BODY
            try:
                rows = con.execute("SELECT guid, path FROM shared_library ORDER BY id").fetchall()
            finally:
                con.close()
    except Exception as exc:
        logger.debug("shared library lookup unavailable: %s", type(exc).__name__)
        return _DEFAULT_SCAN_BODY
    for guid, path in rows:
        guid = str(guid or "").strip()
        path = str(path or "").strip()
        if not guid or not path:
            continue
        try:
            root = os.path.realpath(path)
        except OSError:
            root = path
        prefix = root.rstrip(os.sep) + os.sep
        if folder == root or folder.startswith(prefix):
            return json.dumps({"guid": guid}, separators=(",", ":"))
    return _DEFAULT_SCAN_BODY


def _bind_nudge_ready(user_guid: str) -> bool:
    """此刻补扫会不会真的发出：同一用户的间隔已过，且确有可用的扫描接口。"""
    now = time.monotonic()
    if now - _bind_scan_last.get(user_guid, -_BIND_SCAN_MIN_INTERVAL_S) < _BIND_SCAN_MIN_INTERVAL_S:
        return False
    if _scan_config(user_guid)[0]:
        return True
    return bool(CONF.get("bind_scan_fallback") and _scan_config(user_guid, allow_default=True)[0])


def _nudge_stuck_library_scan(headers: "dict | None", user_guid: str, dest: str, *,
                              default_body: str | None = None) -> None:
    """绑定等到入库卡住：请官方补扫一次（同一用户 _BIND_SCAN_MIN_INTERVAL_S 内至多一次）。

    已配置扫描路径时照旧走配置的路径与凭据；未配置且该用户未被显式禁用时启用
    内置补扫接口，只借用本次触发用户自己的登录态（issue #180）。

    default_body 由绑定任务在线程里算好传入；直接调用不传时在这里同步计算。
    """
    if not _bind_nudge_ready(user_guid):
        # 没有可用的扫描接口或间隔未到：不记间隔、不打日志，只等官方自行扫描
        return
    _bind_scan_last[user_guid] = time.monotonic()
    logger.info("Official bind waiting for indexing; requesting library scan for user=%s", user_guid)
    if default_body is None:
        default_body = _default_scan_body(dest)
    _schedule_library_scan(headers, user_guid=user_guid, allow_default=True,
                           default_body=default_body)


def _path_identity(path: str) -> str:
    try:
        return os.path.normcase(os.path.normpath(path))
    except (TypeError, ValueError):
        return ""


def _same_library_path(left: str, right: str) -> bool:
    """路径字符串、realpath 或同一 inode 视为同一落盘文件。"""
    if not left or not right:
        return False
    keys = {_path_identity(left)}
    try:
        keys.add(_path_identity(os.path.realpath(left)))
    except OSError:
        pass
    if _path_identity(right) in keys:
        return True
    try:
        if _path_identity(os.path.realpath(right)) in keys:
            return True
    except OSError:
        pass
    try:
        if os.path.isfile(left) and os.path.isfile(right) and os.path.samefile(left, right):
            return True
    except OSError:
        return False
    return False


def _glob_ends_with(name: str) -> str:
    """SQLite GLOB：匹配以该文件名结尾的路径，转义 * ? [。"""
    parts = ["*"]
    for char in os.path.basename(name):
        if char in "*?[":
            parts.append(f"[{char}]")
        else:
            parts.append(char)
    return "".join(parts)


def _saved_file_size(path: str) -> int:
    try:
        if os.path.isfile(path):
            return int(os.path.getsize(path))
    except OSError:
        return 0
    return 0


def _guid_by_saved_path(con: sqlite3.Connection, dest: str) -> "tuple[str, str | None]":
    """按本次落盘文件认官方曲目。

    返回 (hit, guid)、(miss, None)、(ambiguous, None) 或 (unavailable, None)。
    unavailable 表示库里没有可查询的 audio_file（测试用精简库，或查询失败），
    调用方可以退回标签匹配；miss/ambiguous 表示路径库可用但还不能唯一认定。
    """
    sql = (
        "SELECT t.id, t.guid, af.path, af.size, "
        "t.is_audio_file_deleted, t.is_admin_deleted, t.is_cue, "
        "af.is_physical_file_deleted "
        "FROM track t JOIN audio_file af ON af.id = t.audio_file_id "
        "WHERE af.path = ? OR af.path = ? OR af.path GLOB ?"
    )
    try:
        real = os.path.realpath(dest)
    except OSError:
        real = dest
    try:
        rows = con.execute(sql, (dest, real, _glob_ends_with(dest))).fetchall()
    except sqlite3.Error as exc:
        logger.debug("official bind path lookup unavailable: %s", type(exc).__name__)
        return "unavailable", None
    live = []
    for row in rows:
        if any(row[4:]):
            continue
        path = str(row[2] or "").strip()
        guid = str(row[1] or "").strip()
        if not path or not guid:
            continue
        try:
            stored_size = int(row[3] or 0)
        except (TypeError, ValueError):
            stored_size = 0
        live.append((int(row[0] or 0), guid, path, stored_size))
    path_hits = [row for row in live if _same_library_path(dest, row[2])]
    guids = {row[1] for row in path_hits}
    if len(guids) == 1:
        return "hit", next(iter(guids))
    if len(guids) > 1:
        return "ambiguous", None
    wanted = _saved_file_size(dest)
    base = os.path.normcase(os.path.basename(dest))
    if wanted > 0 and base:
        sized = []
        for row in live:
            size = row[3] if row[3] > 0 else _saved_file_size(row[2])
            if os.path.normcase(os.path.basename(row[2])) == base and size == wanted:
                sized.append(row)
        guids = {row[1] for row in sized}
        if len(guids) == 1:
            return "hit", next(iter(guids))
        if len(guids) > 1:
            return "ambiguous", None
    return "miss", None


def _guid_by_exact_tags(con: sqlite3.Connection, title: str, artist: str, album: str) -> "str | None":
    """精确标题+歌手，专辑非空时再收紧；精确失败后做一次大小写不敏感兜底。"""
    for nocase in (False, True):
        collate = " COLLATE NOCASE" if nocase else ""
        sql = (
            "SELECT t.guid FROM track t "
            "JOIN audio_file af ON af.id = t.audio_file_id "
            "JOIN track_artist ta ON ta.track_id = t.id "
            "JOIN artist a ON a.id = ta.artist_id "
            "WHERE t.is_audio_file_deleted = 0 AND t.is_admin_deleted = 0 "
            "AND af.is_physical_file_deleted = 0 "
            f"AND t.title = ?{collate} AND a.name = ?{collate}"
        )
        params: list = [title, artist]
        if album:
            sql += (
                " AND EXISTS (SELECT 1 FROM album al"
                f" WHERE al.id = t.album_id AND al.name = ?{collate})"
            )
            params.append(album)
        sql += " ORDER BY t.id DESC LIMIT 1"
        try:
            row = con.execute(sql, params).fetchone()
        except sqlite3.Error as exc:
            logger.debug("official bind tag query failed: %s", type(exc).__name__)
            return None
        if row and row[0]:
            return str(row[0])
    return None


def _guid_by_normalized_tags(con: sqlite3.Connection, title: str, artist: str, album: str) -> "str | None":
    """没有落盘路径时的兜底：规范化歌名和完整歌手集合，专辑只作优先。

    标题+歌手对应多首且专辑对不上时不猜，避免把另一首同名曲写进歌单。
    官方库缺 audio_file / 软删除列时返回 None，由精确标签路径负责精简库。
    """
    try:
        from . import localmatch
    except ImportError:
        import localmatch
    needle_title = localmatch.title_key(title)
    needle_artists = localmatch.split_artist_set(artist)
    if not needle_title or not needle_artists:
        return None
    try:
        con.create_function("local_title", 1, localmatch.title_key, deterministic=True)
        rows = con.execute(localmatch._CANDIDATE_SQL, (needle_title,)).fetchall()
    except sqlite3.Error as exc:
        logger.debug("official bind normalized lookup unavailable: %s", type(exc).__name__)
        return None
    album_norm = localmatch.normalize_text(album)
    verified = []
    for row in rows:
        if localmatch.title_key(row[2] or "") != needle_title:
            continue
        if localmatch.split_artist_set(row[8] or "") != needle_artists:
            continue
        path = str(row[4] or "")
        try:
            if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
                continue
        except OSError:
            continue
        verified.append((int(row[0] or 0), str(row[1] or ""), str(row[7] or "")))
    if not verified:
        return None
    same_album = [
        item for item in verified
        if album_norm and localmatch.normalize_text(item[2]) == album_norm
    ]
    pool = same_album or verified
    guids = {item[1] for item in pool if item[1]}
    if not same_album and len(guids) != 1:
        return None
    if not guids:
        return None
    pool.sort(key=lambda item: item[0])
    return pool[-1][1] or None


def _lookup_official_track_guid(title: str, artist: str, album: str = "",
                                dest: str = "", *, allow_tag_fallback: bool = True) -> "tuple[str | None, str]":
    """只读反查官方 guid。返回 (guid, reason)；命中时 reason 为空。"""
    db = str(CONF.get("music_db") or "")
    if not db:
        return None, "no-db"
    title_s = (title or "").strip()
    artist_s = (artist or "").strip()
    album_s = (album or "").strip()
    dest_s = (dest or "").strip()
    with _musicdb_privileged_read():
        con = _open_music_db(db)
        if con is None:
            return None, "db-open"
        try:
            if dest_s:
                status, guid = _guid_by_saved_path(con, dest_s)
                if status == "hit":
                    return guid, ""
                if status == "ambiguous":
                    return None, "path-ambiguous"
                if status == "miss":
                    return None, "path-not-indexed"
                if not allow_tag_fallback:
                    return None, "path-unavailable"
            elif not allow_tag_fallback:
                return None, "path-required"
            if not title_s or not artist_s:
                return None, "no-metadata"
            exact = _guid_by_exact_tags(con, title_s, artist_s, album_s)
            if exact:
                return exact, ""
            normalized = _guid_by_normalized_tags(con, title_s, artist_s, album_s)
            if normalized:
                return normalized, ""
            return None, "no-tag-match"
        finally:
            con.close()


def official_track_guid_by_tags(title: str, artist: str, album: str = "",
                                dest: str = "", *, allow_tag_fallback: bool = True) -> "str | None":
    """只读官方 music.db，解析这次绑定要写入歌单/收藏的官方 guid。

    已知落盘路径时只认这个文件（路径相等、realpath/samefile，或唯一的
    同名同大小），不拿另一首同名曲凑数。路径列不可用时才退回标签：
    先精确匹配，再按规范化歌名和歌手集合兜底。整个打开和查询都在 root
    只读租约内，避免降权后 exists()/直连把权限拒绝当成库不存在。
    """
    guid, _reason = _lookup_official_track_guid(
        title, artist, album, dest, allow_tag_fallback=allow_tag_fallback)
    return guid


def library_file_by_tags(title: str, artist: str, album: str = "") -> "str | None":
    """按标签在官方 music.db 反查曲库文件路径（audio_file.path，最新优先）。

    find_cache_file 的兜底数据源：精确/NOCASE 两遍查询，取 a.path 且逐行
    校验文件确实存在（官方库里的悬空记录不算命中）。打开和查询处于 root
    只读租约内，不在租约外用 exists() 判断库是否可读。
    """
    title_s = (title or "").strip()
    artist_s = (artist or "").strip()
    album_s = (album or "").strip()
    if not title_s or not artist_s:
        return None
    db = str(CONF.get("music_db") or "")
    if not db:
        return None
    with _musicdb_privileged_read():
        con = _open_music_db(db)
        if con is None:
            logger.warning("Library tags lookup db open failed")
            return None
        try:
            for nocase in (False, True):
                collate = " COLLATE NOCASE" if nocase else ""
                sql = (
                    "SELECT a.path FROM track t "
                    "JOIN audio_file a ON a.id = t.audio_file_id "
                    "JOIN track_artist ta ON ta.track_id = t.id "
                    "JOIN artist ar ON ar.id = ta.artist_id "
                    "WHERE t.is_audio_file_deleted = 0 AND t.is_admin_deleted = 0 "
                    "AND a.is_physical_file_deleted = 0 "
                    f"AND t.title = ?{collate} AND ar.name = ?{collate}"
                )
                params: list = [title_s, artist_s]
                if album_s:
                    sql += (
                        " AND EXISTS (SELECT 1 FROM album al"
                        f" WHERE al.id = t.album_id AND al.name = ?{collate})"
                    )
                    params.append(album_s)
                sql += " ORDER BY t.id DESC"
                try:
                    rows = con.execute(sql, params).fetchall()
                except sqlite3.Error as exc:
                    logger.warning("Library tags lookup query failed: %s", type(exc).__name__)
                    return None
                for row in rows:
                    path = str(row[0] or "").strip()
                    if path and os.path.isfile(path) and os.path.getsize(path) > 0:
                        return path
            return None
        finally:
            con.close()


async def _official_upstream_write(method: str, path: str, headers: dict, payload: dict) -> bool:
    """以扩展名义直调官方写接口（复用触发请求凭证头）；code==0 视为成功。"""
    try:
        client = get_upstream_client(app)
        req = client.build_request(method, path, headers=dict(headers or {}), json=payload)
        resp = await client.send(req)
        if resp.status_code != 200:
            logger.warning("Official bind %s %s -> http %s", method, path, resp.status_code)
            return False
        body = resp.json()
    except Exception as e:
        logger.warning("Official bind %s %s failed: %s", method, path, type(e).__name__)
        return False
    if isinstance(body, dict) and body.get("code") == 0:
        return True
    logger.warning("Official bind %s %s -> %s", method, path, body)
    return False


def _fav_bind_pending(guid: str, user_guid: str) -> bool:
    try:
        return any(
            it.get("guid") == guid and it.get("bind") == "pending"
            for it in load_online_favorites(user_guid)
        )
    except Exception:
        return False


async def _remove_fav_bound(guid: str, user_guid: str) -> bool:
    """官方收藏写入成功后删本地映射条目（仅 bind=pending；老数据不动）。"""
    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            kept = [it for it in items if not (it.get("guid") == guid and it.get("bind") == "pending")]
            if len(kept) == len(items):
                return False
            save_online_favorites(user_guid, kept)
            return True
        except Exception as e:
            logger.warning("Error removing bound favorite for %s/%s: %s", user_guid, guid, e)
            return False


def _plt_bind_pending(playlist_guid: str, guid: str, user_guid: str) -> bool:
    try:
        bucket = load_playlist_tracks(user_guid).get(playlist_guid) or []
        return any(it.get("guid") == guid and it.get("bind") == "pending" for it in bucket)
    except Exception:
        return False


async def _remove_plt_bound(playlist_guid: str, guid: str, user_guid: str) -> bool:
    async with _PLT_LOCK:
        try:
            items = load_playlist_tracks(user_guid)
            bucket = items.get(playlist_guid)
            if not bucket:
                return False
            kept = [it for it in bucket if not (it.get("guid") == guid and it.get("bind") == "pending")]
            if len(kept) == len(bucket):
                return False
            if kept:
                items[playlist_guid] = kept
            else:
                items.pop(playlist_guid, None)
            save_playlist_tracks(user_guid, items)
            return True
        except Exception as e:
            logger.warning("Error removing bound playlist track for %s/%s: %s", user_guid, guid, e)
            return False


def _bind_file_dest(guid: str, meta: "dict | None") -> str:
    """本次应绑定的曲库文件。滚动试听缓存不能当成已扫描的曲库文件。"""
    dest = str((meta or {}).get("dest") or "").strip()
    if dest and not _is_rolling_cache_stem(dest, guid):
        return dest
    cached = find_cache_file(guid)
    if cached and not _is_rolling_cache_stem(cached, guid):
        return cached
    return ""


def _dispatch_official_binding(guid: str, headers: "dict | None", meta: "dict | None") -> None:
    """下载落库完成后调度官方绑定：逐用户去重起任务；无意图时零开销。"""
    if not CONF.get("fav_auto_bind"):
        return
    users = _bind_pending.get(guid)
    if not users:
        return
    completed_user = str((meta or {}).get("user_guid") or "")
    for user_guid in list(users):
        intent = users[user_guid]
        # 只用本次触发者自己的登录态刷新触发者自己的意图。其他用户沿用各自登记时的登录态：
        # 共享曲库下一首歌对应多个用户的收藏意图，不能拿别人的 cookie 去写对方的官方收藏
        # 或请求补扫（登录态过期由各自读取收藏列表时的自愈重试刷新）。
        if headers and user_guid == completed_user:
            intent["headers"] = dict(headers)
        key = (guid, user_guid)
        existing = _bind_tasks.get(key)
        if existing is not None and not existing.done():
            continue
        task = asyncio.create_task(_bind_official_task(guid, user_guid, meta))
        _bind_tasks[key] = task

        def _done(t: "asyncio.Task", key=key) -> None:
            if _bind_tasks.get(key) is t:
                del _bind_tasks[key]

        task.add_done_callback(_done)


async def _bind_official_task(guid: str, user_guid: str, meta: "dict | None") -> None:
    """把单个用户的收藏/歌单意图写入官方，成功后删本地映射（官方列表唯一显示）。"""
    intent = (_bind_pending.get(guid) or {}).get(user_guid)
    if not intent:
        return
    headers = dict(intent.get("headers") or {})
    title = str((meta or {}).get("title") or "")
    artist = str((meta or {}).get("artist") or "")
    album = str((meta or {}).get("album") or "")
    if CONF.get("tee_save_by_user"):
        meta_user = str((meta or {}).get("user_guid") or "")
        meta_dest = str((meta or {}).get("dest") or "").strip()
        if meta_user == user_guid and meta_dest:
            dest = meta_dest
        else:
            dest = find_saved_user_file(guid, user_guid) or ""
        if not dest:
            _ensure_user_saved(guid, headers, gate_key="fav_auto_bind")
            return
        allow_tag_fallback = False
    else:
        dest = _bind_file_dest(guid, meta)
        allow_tag_fallback = True
    if not (title.strip() and artist.strip()):
        snap = _lookup_online_snapshot(guid)
        snap = _snapshot_to_info(snap) if isinstance(snap, dict) and snap else {}
        title = title.strip() or str(snap.get("title") or "")
        artist = artist.strip() or str(snap.get("artist") or "")
        album = album.strip() or str(snap.get("album") or "")
    if not dest and not (title.strip() and artist.strip()):
        logger.info("Official bind skip for %s: no usable metadata", guid)
        return
    # 官方只认曲库内 guid：等待官方把刚落盘文件扫入库（只读轮询，绝不写官方库）
    _schedule_library_scan(headers, user_guid=user_guid)
    try:
        timeout_s = max(1.0, float(CONF.get("official_bind_timeout_s") or 120))
    except (TypeError, ValueError):
        timeout_s = 120.0
    deadline = time.monotonic() + timeout_s
    def _lookup() -> "tuple[str | None, str]":
        return _lookup_official_track_guid(
            title, artist, album, dest, allow_tag_fallback=allow_tag_fallback)

    started = time.monotonic()
    nudged = False
    # 等待上限不到两个宽限期时（FNMUSIC_OFFICIAL_BIND_TIMEOUT_S 可低到 10 秒），宽限期缩到上限的一半，
    # 给补扫留出生效时间；否则补扫永远轮不到。
    scan_grace_s = min(_BIND_SCAN_GRACE_S, timeout_s / 2)
    official_guid, reason = await asyncio.to_thread(_lookup)
    while not official_guid and time.monotonic() < deadline:
        await asyncio.sleep(_BIND_POLL_INTERVAL_S)
        official_guid, reason = await asyncio.to_thread(_lookup)
        if (not official_guid and reason == "path-not-indexed" and not nudged
                and time.monotonic() - started >= scan_grace_s
                and await asyncio.to_thread(os.path.isfile, dest)
                and _bind_nudge_ready(user_guid)):
            # 文件已在盘上却迟迟未被官方收录：等过宽限期仍未入库，请官方补扫一次
            # （issue #180）。默认配置下没有扫描路径，这里原本只能空等到超时。
            nudged = True
            # 内置接口的请求体要读官方库（特权只读租约 + SQLite），放到线程里算，不卡事件循环。
            default_body = ""
            if not _scan_config(user_guid)[0]:
                default_body = await asyncio.to_thread(_default_scan_body, dest)
            _nudge_stuck_library_scan(headers, user_guid, dest, default_body=default_body)
    if not official_guid:
        logger.info(
            "Official bind wait timeout for %s path=%s title=%r artist=%r album=%r reason=%s："
            "官方曲库尚未收录或未能唯一匹配，保留本地映射待自愈重试",
            guid, dest, title, artist, album, reason,
        )
        _note_bind_wait_timeout(user_guid, guid)
        return
    _clear_bind_backoff(user_guid, guid)
    if intent.get("fav") and _fav_bind_pending(guid, user_guid):
        ok = await _official_upstream_write(
            "POST", "/music/api/v1/favorite-track/create", headers, {"trackGUID": official_guid},
        )
        if ok and await _remove_fav_bound(guid, user_guid):
            _record_bind(user_guid, guid, official_guid)
            logger.info("Official favorite bound for %s (%s) -> %s", guid, user_guid, official_guid)
        elif ok:
            # 写官方期间用户已取消收藏：补偿撤销官方收藏，不留幽灵状态
            await _official_upstream_write(
                "POST", "/music/api/v1/favorite-track/delete", headers, {"trackGUID": official_guid},
            )
    for playlist_guid in sorted(set(intent.get("playlists") or ())):
        if not _plt_bind_pending(playlist_guid, guid, user_guid):
            continue
        # issue #120：写官方前再次确认歌单意图可证实为用户显式保存；不可
        # 证实的（官方自动播放列表存量意图）保持休眠，等用户显式收藏自愈。
        if (await _playlist_download_intent(_synth_request(headers), user_guid, playlist_guid)
                != PLAYLIST_INTENT_EXPLICIT_SAVE):
            logger.info(
                "Official playlist bind skip for %s -> %s: save intent not confirmable",
                guid, playlist_guid,
            )
            continue
        ok = await _official_upstream_write(
            "POST", "/music/api/v1/playlist/add-track", headers,
            {"guid": playlist_guid, "trackGUIDs": [official_guid]},
        )
        if ok and await _remove_plt_bound(playlist_guid, guid, user_guid):
            _record_bind(user_guid, guid, official_guid, playlist_guid=playlist_guid)
            logger.info("Official playlist bound for %s (%s -> %s)", guid, playlist_guid, official_guid)
        elif ok:
            await _official_upstream_write(
                "POST", "/music/api/v1/playlist/remove-track", headers,
                {"guid": playlist_guid, "trackGUIDs": [official_guid]},
            )
    # 意图清理：本地已无 pending 条目则移除；失败项保留待列表读取自愈重试
    live = _bind_pending.get(guid, {}).get(user_guid)
    if live is not None:
        still_pending = (live.get("fav") and _fav_bind_pending(guid, user_guid)) or any(
            _plt_bind_pending(pl, guid, user_guid) for pl in (live.get("playlists") or ())
        )
        if not still_pending and _bind_pending.get(guid, {}).get(user_guid) is live:
            _bind_pending[guid].pop(user_guid, None)
            if not _bind_pending[guid]:
                _bind_pending.pop(guid, None)


# === 绑定登记（online guid -> 官方 guid，bind_registry.json） ===
# 官方绑定完成后本地映射已删，但客户端旧会话可能仍持伪装 id 操作取消收藏/
# 移出歌单；登记命中时翻译成官方 guid 转发官方删除，避免"取消没生效"。

_BIND_REGISTRY_LIMIT = 1000
_BIND_REGISTRY_TTL_S = 30 * 86400.0
_bind_registry: "dict[str, dict[str, dict]]" = {}
_bind_registry_loaded = False


def bind_registry_path() -> str:
    return os.path.join(_HOME, "bind_registry.json")


def _ensure_bind_registry() -> None:
    global _bind_registry_loaded
    if _bind_registry_loaded:
        return
    _bind_registry_loaded = True
    try:
        with open(bind_registry_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for user, entries in data.items():
                if isinstance(entries, dict):
                    _bind_registry[str(user)] = {
                        str(g): e for g, e in entries.items() if isinstance(e, dict)
                    }
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("Failed to load bind registry: %s", e)


def _persist_bind_registry() -> None:
    path = bind_registry_path()
    parent = os.path.dirname(path) or "."
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part_path, "w", encoding="utf-8") as f:
            json.dump(_bind_registry, f, ensure_ascii=False, indent=2)
        os.replace(part_path, path)
    except Exception as e:
        logger.warning("Failed to persist bind registry: %s", e)
        _remove_quiet(part_path)


def _prune_bind_registry() -> None:
    now = time.time()
    for user in list(_bind_registry):
        entries = _bind_registry[user]
        for g, entry in list(entries.items()):
            try:
                stale = now - float(entry.get("at") or 0) >= _BIND_REGISTRY_TTL_S
            except (TypeError, ValueError):
                stale = True
            if stale:
                entries.pop(g, None)
        if not entries:
            _bind_registry.pop(user, None)
    while sum(len(v) for v in _bind_registry.values()) > _BIND_REGISTRY_LIMIT:
        oldest: "tuple[float, str, str] | None" = None
        for user, entries in _bind_registry.items():
            for g, entry in entries.items():
                try:
                    at = float(entry.get("at") or 0)
                except (TypeError, ValueError):
                    at = 0.0
                if oldest is None or at < oldest[0]:
                    oldest = (at, user, g)
        if oldest is None:
            break
        _bind_registry[oldest[1]].pop(oldest[2], None)
        if not _bind_registry[oldest[1]]:
            _bind_registry.pop(oldest[1], None)


def _bind_entry_alive(entry: dict) -> bool:
    return bool(entry.get("fav") or entry.get("playlists"))


def _record_bind(user_guid: str, guid: str, official_guid: str,
                 playlist_guid: str | None = None) -> None:
    """官方写入成功后登记 online guid → 官方 guid 映射（旧会话假 id 删除时翻译转发）。"""
    _ensure_bind_registry()
    entries = _bind_registry.setdefault(user_guid, {})
    entry = entries.get(guid)
    if not isinstance(entry, dict) or entry.get("official") != official_guid:
        entry = {"official": official_guid, "fav": False, "playlists": [], "at": time.time()}
        entries[guid] = entry
    if playlist_guid:
        pls = [p for p in (entry.get("playlists") or []) if p != playlist_guid]
        pls.append(playlist_guid)
        entry["playlists"] = pls
    else:
        entry["fav"] = True
    entry["at"] = time.time()
    _prune_bind_registry()
    _persist_bind_registry()


def lookup_bind_entry(user_guid: str, guid: str) -> "dict | None":
    _ensure_bind_registry()
    entry = _bind_registry.get(user_guid, {}).get(guid)
    return dict(entry) if isinstance(entry, dict) else None


def _forget_bind(user_guid: str, guid: str, fav: bool = False,
                 playlist_guid: str | None = None) -> None:
    """撤销登记中的收藏/歌单标记；两边都空则整条删除。"""
    _ensure_bind_registry()
    entries = _bind_registry.get(user_guid)
    if not entries:
        return
    entry = entries.get(guid)
    if not isinstance(entry, dict):
        return
    if fav:
        entry["fav"] = False
    if playlist_guid:
        entry["playlists"] = [p for p in (entry.get("playlists") or []) if p != playlist_guid]
    if not _bind_entry_alive(entry):
        entries.pop(guid, None)
    if not entries:
        _bind_registry.pop(user_guid, None)
    _persist_bind_registry()


def _forget_bind_playlist(user_guid: str, playlist_guid: str) -> None:
    """删除歌单后清掉登记里该歌单的标记（防孤儿转发）。"""
    _ensure_bind_registry()
    entries = _bind_registry.get(user_guid)
    if not entries:
        return
    changed = False
    for g in list(entries):
        entry = entries[g]
        pls = [p for p in (entry.get("playlists") or []) if p != playlist_guid]
        if pls != (entry.get("playlists") or []):
            entry["playlists"] = pls
            changed = True
            if not _bind_entry_alive(entry):
                entries.pop(g, None)
    if not entries:
        _bind_registry.pop(user_guid, None)
        changed = True
    if changed:
        _persist_bind_registry()


def _lookup_bind_any_user(raw_guid: str) -> "tuple[str, str, dict] | None":
    """跨用户按在线 guid 或其伪装 32hex 形态反查绑定登记。

    返回 (user_guid, online_guid, entry)。官方绑定完成后本地映射已删、伪装
    反查表可能不再认识该 id，这里兜底直接比对确定性 md5。
    """
    _ensure_bind_registry()
    raw = str(raw_guid or "").strip()
    if not raw or not _bind_registry:
        return None
    resolved = resolve_real_guid(raw)
    for user, entries in _bind_registry.items():
        if is_online_guid(resolved) and resolved in entries:
            return user, resolved, dict(entries[resolved])
    if re.fullmatch(r"[0-9a-fA-F]{32}", raw):
        for user, entries in _bind_registry.items():
            for g, entry in entries.items():
                if fake_official_guid(g) == raw:
                    return user, g, dict(entry)
    return None


async def _maybe_retry_official_binds(request: Request, user_guid: str,
                                      fav_items: "list[dict] | None" = None,
                                      plt_map: "dict[str, list[dict]] | None" = None) -> None:
    """列表读取只恢复绑定意图及已有文件的绑定（用户级 60s 节流）。

    覆盖代理重启丢内存意图、官方迟扫入库、下载中断等场景；凭证头取当前请求，
    绝不持久化。歌单（plt）意图恢复前必须通过 add-track 同款的意图判定
    （issue #120）：无法证实为用户显式保存的歌单一律不恢复绑定意图，防止
    升级前自动播放列表的存量 pending 继续触发绑定/转存；收藏意图不受影响。

    issue #180：收藏 pending 不再固定取队头一批。按用户的轮转游标从上一轮停下
    的位置继续检查，盘上没有文件的条目跳过且不占名额，等待入库超时的条目按
    退避暂缓——队头条目永远绑不上时，后面的条目也会轮到。缺文件一律不补下载。
    """
    if not CONF.get("fav_auto_bind") or not user_guid:
        return
    fav_guids = [
        str(it.get("guid") or "") for it in (fav_items or [])
        if it.get("bind") == "pending" and it.get("guid")
    ]
    plt_guids: "dict[str, list[str]]" = {}
    for playlist_guid, bucket in (plt_map or {}).items():
        pending = [
            str(it.get("guid") or "") for it in (bucket or [])
            if it.get("bind") == "pending" and it.get("guid")
        ]
        if pending:
            plt_guids[playlist_guid] = pending
    if not fav_guids and not plt_guids:
        return
    now = time.monotonic()
    if now - _bind_retry_last.get(user_guid, -_BIND_RETRY_THROTTLE_S) < _BIND_RETRY_THROTTLE_S:
        return
    _bind_retry_last[user_guid] = now
    headers = copy_incoming_headers(request)
    by_user = bool(CONF.get("tee_save_by_user"))
    # (guid, 已落盘文件)；按用户目录模式下由 _ensure_user_saved 负责找文件，第二项为空
    ready: "list[tuple[str, str]]" = []
    seen: set[str] = set()

    start = _bind_retry_cursor.get(user_guid, 0) % len(fav_guids) if fav_guids else 0
    for offset, guid in enumerate(fav_guids[start:] + fav_guids[:start]):
        if offset >= _BIND_RETRY_SCAN_LIMIT or len(ready) >= _BIND_RETRY_BATCH:
            break
        _bind_retry_cursor[user_guid] = (start + offset + 1) % len(fav_guids)
        if _bind_in_backoff(user_guid, guid):
            continue
        _register_bind_intent(guid, user_guid, headers, None)
        cached = "" if by_user else (find_cache_file(guid) or "")
        if by_user or cached:
            seen.add(guid)
            ready.append((guid, cached))

    skipped_playlists = 0
    for playlist_guid, guids in plt_guids.items():
        if (await _playlist_download_intent(request, user_guid, playlist_guid)
                != PLAYLIST_INTENT_EXPLICIT_SAVE):
            skipped_playlists += 1
            continue
        for guid in guids[:_BIND_RETRY_BATCH]:
            _register_bind_intent(guid, user_guid, headers, playlist_guid)
            if len(ready) >= _BIND_RETRY_BATCH or guid in seen:
                continue
            cached = "" if by_user else (find_cache_file(guid) or "")
            if by_user or cached:
                seen.add(guid)
                ready.append((guid, cached))
    if skipped_playlists:
        fn_diag(logger, "playlist_bind_retry_skipped", user=str(user_guid)[:40],
                playlists=skipped_playlists, reason=PLAYLIST_INTENT_UNKNOWN)
    for guid, cached in ready:
        if by_user:
            _ensure_user_saved(guid, headers, gate_key="fav_auto_bind")
        elif cached and _is_rolling_cache_stem(cached, guid):
            # 试听/暂存缓存先转存进曲库，再由转存完成路径调度绑定（issue #82）
            _schedule_rolling_promote(guid, headers, cached)
        elif cached:
            _dispatch_official_binding(guid, headers, None)


class _OnlinePlayback(NamedTuple):
    total: int | None
    etag: str | None


_ONLINE_PLAYBACK_TTL_S = 300.0
_ONLINE_PLAYBACK_MAX = 512
_ONLINE_PLAYBACK: OrderedDict[str, tuple[float, _OnlinePlayback]] = OrderedDict()


def _online_playback_key(request: Request, guid: str) -> str:
    return _representation_key(
        _credential_scope(request), request.client.host if request.client else "",
        request.headers.get("user-agent", ""), guid, request.query_params.get("_ext_hls_stub") == "1",
    )


def _active_online_playback(key: str) -> _OnlinePlayback | None:
    entry = _ONLINE_PLAYBACK.pop(key, None)
    now = time.monotonic()
    if entry is None or entry[0] <= now:
        return None
    _ONLINE_PLAYBACK[key] = (now + _ONLINE_PLAYBACK_TTL_S, entry[1])
    return entry[1]


def _online_content_range(response: httpx.Response) -> tuple[int, int, int | None] | None:
    match = re.fullmatch(r"bytes\s+([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19}|\*)",
                         response.headers.get("content-range", "").strip(), re.I)
    if response.status_code != 206 or match is None:
        return None
    start, end = int(match[1]), int(match[2])
    total = int(match[3]) if match[3] != "*" else None
    if start > end or (total is not None and end >= total):
        return None
    length = response.headers.get("content-length")
    if length is not None and length != str(end - start + 1):
        return None
    return start, end, total


def _online_playback_identity(response: httpx.Response) -> _OnlinePlayback:
    length = response.headers.get("content-length", "")
    content_range = _online_content_range(response)
    total = content_range[2] if content_range else None
    if response.status_code == 200 and re.fullmatch(r"[0-9]{1,19}", length):
        total = int(length)
    etag = response.headers.get("etag", "").strip()
    return _OnlinePlayback(total, _representation_key(etag) if re.fullmatch(r'"[^"]*"', etag) else None)


def _remember_online_playback(key: str, response: httpx.Response) -> None:
    _ONLINE_PLAYBACK.pop(key, None)
    _ONLINE_PLAYBACK[key] = (time.monotonic() + _ONLINE_PLAYBACK_TTL_S, _online_playback_identity(response))
    while len(_ONLINE_PLAYBACK) > _ONLINE_PLAYBACK_MAX:
        _ONLINE_PLAYBACK.popitem(last=False)


def _matches_online_playback(response: httpx.Response, range_header: str | None,
                             playback: _OnlinePlayback) -> bool:
    current = _online_playback_identity(response)
    if playback.total is not None and playback.total != current.total:
        return False
    if playback.etag is not None and playback.etag != current.etag:
        return False
    if range_header is None:
        return _stream_cache_eligibility(response)[0]
    requested = re.fullmatch(r"bytes\s*=\s*([0-9]{0,19})-([0-9]{0,19})", range_header.strip(), re.I)
    delivered = _online_content_range(response)
    if requested is None or delivered is None:
        return False
    start, end, total = delivered
    if total is not None:
        return (start, end) == parse_http_range(f"bytes={requested[1]}-{requested[2]}", total)
    # 没有总长时不能证明较短的响应已到文件末尾；有明确终点就要求完全匹配。
    return bool(requested[1] and start == int(requested[1])
                and (not requested[2] or end == int(requested[2])))


async def _stream_head_response(request: Request, guid: str, cached: str | None, range_header: str | None,
                                online_playback: _OnlinePlayback | None = None) -> Response:
    """HEAD 探测（部分手机播放器先 HEAD 后 GET）：缓存命中回真实大小头；在线源轻量试开一次即关。"""
    if cached:
        ext = os.path.splitext(cached)[1].lstrip(".") or "mp3"
        full = serve_file_with_range(cached, range_header, media_type_for_ext(ext))
        return Response(status_code=full.status_code, headers=dict(full.headers))
    opened = None
    budget = _lx_stream_startup_timeout_s() if source_from_online_guid(guid) == "lx" else 4.0
    try:
        opened = await asyncio.wait_for(_open_online_stream(request, guid, range_header), timeout=budget)
    except Exception:
        opened = None
    if not opened:
        return JSONResponse(content={"code": 404, "msg": "online source unavailable", "data": None}, status_code=404)
    resp, owned, ext, _info, _chunks, _first = opened
    headers = _media_stream_headers({"Cache-Control": "no-store"})
    for key in ("content-type", "content-length", "content-range"):
        val = resp.headers.get(key)
        if val:
            headers[key] = val
    with anyio.CancelScope(shield=True):
        try:
            await resp.aclose()
        finally:
            if owned:
                await owned.aclose()
    if online_playback is not None and not _matches_online_playback(resp, range_header, online_playback):
        return _direct_error(409, "range_identity_unavailable")
    if ext:
        headers["content-type"] = media_type_for_ext(ext)
    length = headers.get("content-length", "")
    if not length.isdigit() or int(length) <= 0:
        headers.pop("content-length", None)
    result = Response(status_code=206 if "content-range" in headers else 200, headers=headers)
    # Response adds content-length: 0 for its empty body; unknown remote size is not zero.
    if "content-length" not in headers:
        del result.headers["content-length"]
    return result


def _candidate_kbps(item: dict) -> float:
    """同录音候选的估算码率 kbps（file_size*8/duration）；未知返回 0。"""
    try:
        dur = float(item.get("duration_s") or 0)
        size = float(item.get("file_size") or 0)
        if dur > 0 and size > 0:
            return size * 8.0 / dur / 1000.0
    except (TypeError, ValueError):
        pass
    return 0.0


def ordered_stream_alternatives(item: dict) -> list[dict]:
    """musicdl 同录音跨平台候选按音质模式排序。

    high：码率高者优先；balanced：中间码率先向下再向上；smooth：码率低者优先。
    无码率信息时保持原始顺序。
    """
    alts = [
        x for x in (item.get("_alternatives") or [])
        if isinstance(x, dict) and _same_recording(item, x)
    ]
    mode = str(CONF.get("quality_mode") or "high").strip().lower()
    known = sorted({round(_candidate_kbps(x), 1) for x in alts if _candidate_kbps(x) > 0})
    if not known:
        return list(alts)
    if mode == "smooth":
        order = known
    elif mode == "balanced":
        mid = len(known) // 2
        order = [known[mid]] + list(reversed(known[:mid])) + known[mid + 1:]
    else:
        order = list(reversed(known))
    rank = {v: i for i, v in enumerate(order)}
    return sorted(alts, key=lambda x: rank.get(round(_candidate_kbps(x), 1), len(order)))


# === 在线曲目本地优先播放（proxy/localmatch.py 只读官方曲库）===
# 每日推荐、公共歌单、账号歌单、搜索、收藏及播放历史中的在线歌曲统一：
# 匹配本地曲库 → 尝试本地播放 → 本地缺失或失败时走既有在线链路。
# 保留在线 GUID/歌单顺序/收藏身份，仅在播放层选择实际音频来源。


def _local_needle_provider(request: Request, guid: str):
    """本地匹配的元数据针：内存（搜索会话/已登记）→ 歌单缓存 → 收藏/历史快照。

    返回 (title, artist, album, cover_url)；展示前缀（音源标记/VIP）剥离，
    Live/伴奏/Remix/翻唱等版本文字保留参与精确比较。
    """
    def needle() -> tuple[str, str, str, str]:
        meta = _online_meta_for_request(request, guid) or {}
        if not (str(meta.get("title") or "").strip() and str(meta.get("artist") or "").strip()):
            track = _lookup_playlist_cache_track(guid) or _lookup_online_snapshot(guid)
            if isinstance(track, dict):
                title, artist, album = _tag_fields(track)
                if isinstance(track.get("artists"), list):
                    names = [_person_name(value) for value in track["artists"]]
                    artist = "\x1f".join(name for name in names if name) or artist
                meta = {
                    "title": title, "artist": artist, "album": album,
                    "cover_url": str(track.get("cover_url") or track.get("coverUrl")
                                     or track.get("coverURL") or ""),
                }
        title = strip_source_tag(str(meta.get("title") or ""))
        return (title, str(meta.get("match_artist") or meta.get("artist") or ""), str(meta.get("album") or ""),
                str(meta.get("cover_url") or ""))
    return needle


async def resolve_local_play(request: Request, guid: str, *, probe: bool = True) -> "dict | None":
    """本地优先解析：曲库匹配 → 故障指纹检查 →（可选）音轨探测；失败返回 None。

    数据库缺失/异常不阻断：直接返回 None 走在线链路。
    """
    if not is_online_guid(guid):
        return None
    db_path = str(CONF.get("music_db") or dailyrec.music_db_path())
    match = await asyncio.to_thread(
        localmatch.resolve_guid, guid, _local_needle_provider(request, guid), db_path)
    if not match:
        return None
    if localmatch.fault_active(guid, match):
        fn_diag(logger, "local_first_skip_fault", guid=guid)
        return None
    if probe:
        probed = await localmatch.probe_audio_async(match)
        if probed is None:
            localmatch.record_fault(guid, match, "probe failed")
            fn_diag(logger, "local_first_fault", guid=guid, reason="probe")
            return None
        match.update(probed)
    return match


def _sanitize_stale_local_range(guid: str, range_header: str | None) -> "str | None":
    """本地版本中途故障后，客户端续拉偏移指向本地字节布局：不套用到在线文件。

    仅丢弃确信来自本地布局的非零起始 Range（整段重起播，不承诺无缝续播）；
    bytes=0- 与正常在线 seek 的 Range 原样放行。
    """
    if not range_header or not localmatch.range_from_local_layout(guid):
        return range_header
    m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip(), re.I)
    if m and (not m.group(1) or int(m.group(1)) > 0):
        fn_diag(logger, "local_first_range_reset", guid=guid)
        return None
    return range_header


async def _serve_local_stream(guid: str, match: dict, range_header: str | None) -> "Response | None":
    """直接播放：打开、定位、首块读取完成后才提交响应；失败当场记故障回在线。"""
    path = str(match.get("path") or "")
    prior = localmatch._SERVED.get(guid)
    if prior and time.monotonic() < prior[3] and prior[:3] != (path, match["size"], match["mtime"]):
        # A different file layout can only restart at byte zero, never resume old offsets.
        range_header = None

    def preflight():
        fp = open(path, "rb")
        try:
            stat = os.fstat(fp.fileno())
            if (stat.st_size, stat.st_mtime) != (match["size"], match["mtime"]):
                raise OSError("file changed")
            rng = parse_http_range(range_header, stat.st_size)
            start, end = rng if rng else (0, stat.st_size - 1)
            fp.seek(start)
            first = fp.read(min(64 * 1024, end - start + 1))
            if not first:
                raise OSError("no first chunk")
            return fp, first
        except BaseException:
            fp.close()
            raise

    try:
        fp, first = preflight()
    except Exception as e:  # noqa: BLE001
        localmatch.record_fault(guid, match, f"preflight: {type(e).__name__}")
        fn_diag(logger, "local_first_fault", guid=guid, reason="preflight")
        return None
    localmatch.mark_served(guid, match)
    fn_diag(logger, "local_first_serve", guid=guid, bytes=int(match.get("size") or 0))
    return serve_file_with_range(
        path, range_header, media_type_for_ext(str(match.get("ext") or "mp3")),
        delivery_kind="local", delivery_guid=guid,
        error_hook=lambda: localmatch.record_fault(guid, match, "mid-read"),
        opened_file=fp, first_chunk=first,
    )


def _local_head_response(guid: str, match: dict, range_header: str | None) -> "Response | None":
    """已通过音轨探测的本地文件返回真实大小与类型。"""
    try:
        full = serve_file_with_range(
            str(match.get("path") or ""), range_header,
            media_type_for_ext(str(match.get("ext") or "mp3")))
    except OSError:
        localmatch.record_fault(guid, match, "head stat")
        return None
    return Response(status_code=full.status_code, headers=dict(full.headers))


async def _ensure_local_transcode(guid: str, match: dict) -> "tc.Session | None":
    """标准音质：本地文件直喂 ffmpeg，等 init+首分片成形才算起播成功。

    起播失败（清理会话并记故障）由调用方回落在线输入重建；复用中的在线
    会话/在线 done 缓存原样返回，保持分片序列单一音频版本。
    """
    try:
        fingerprint = {k: match[k] for k in ("path", "size", "mtime")}
        sess = await tc.ensure_session(
            guid, str(match["path"]), float(match.get("duration_s") or 0),
            root=CONF["cache_dir"],
            bitrate=str(CONF.get("transcode_bitrate") or "128k"),
            hls_time=float(CONF.get("transcode_hls_time") or 10),
            max_active=max(1, int(CONF.get("transcode_max_sessions") or 2)),
            headers=None, source_fingerprint=fingerprint,
            on_failure=lambda failed: _on_hls_segment_failure(guid, failed),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("local transcode start failed for %s: %s", guid, type(e).__name__)
        localmatch.record_fault(guid, match, "ensure failed")
        return None
    if sess is None:
        localmatch.record_fault(guid, match, "ffmpeg unavailable")
        return None
    if sess.src_kind != "local" or sess.status == "done":
        return sess
    if not await tc.wait_startup(sess, timeout=15.0):
        await tc.discard_session(guid, expected=sess)
        localmatch.record_fault(guid, match, "transcode startup wait failed")
        fn_diag(logger, "local_first_fault", guid=guid, reason="transcode_startup")
        return None
    fn_diag(logger, "local_first_transcode", guid=guid)
    return sess


def _on_hls_segment_failure(guid: str, sess: "tc.Session | None") -> None:
    """本地输入会话中途失败：记文件故障指纹，新的播放请求换在线版本起播。"""
    if sess is None or tc.session_kind(sess) != "local":
        return
    if not sess.src and not sess.source_fingerprint:
        return
    fingerprint = sess.source_fingerprint or {"path": sess.src, "size": 0, "mtime": 0.0}
    localmatch.record_fault(guid, fingerprint, "hls segment failed")
    fn_diag(logger, "local_first_fault", guid=guid, reason="hls_mid")


@app.api_route("/music/api/v1/track/stream", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/track/stream/{subpath:path}", methods=["GET", "HEAD"])
async def stream_track(request: Request, subpath: str = ""):
    startup_started = time.monotonic()
    guid = extract_guid(request, subpath or None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    range_header = request.headers.get("range")
    playback_key = _online_playback_key(request, guid)
    online_playback = (
        _active_online_playback(playback_key) if range_header is not None or request.method == "HEAD" else None
    )
    # 被「允许 HTTP」改走 NAS 中转的续传按「直连关闭」处理：不查直链绑定，也不因缺少
    # 续传记录返回 409，长时间暂停后的拖动进度与直连关闭时一致。
    policy_relay_range = (
        online_playback is None and _nonzero_range(range_header)
        and request.query_params.get("_ext_hls_stub") != "1"
        and _direct_policy_relayed(_direct_scope(request), guid))
    if (online_playback is None and _nonzero_range(range_header) and request.query_params.get("_ext_hls_stub") != "1"
            and not policy_relay_range
            and _DIRECT_TARGET_BINDINGS.known(_direct_scope(request), guid)):
        return await _direct_redirect_response(request, guid)
    source = source_from_online_guid(guid)
    provider = source if source in ("netease", "lx") else "musicdl"
    if (online_playback is None and _nonzero_range(range_header) and request.query_params.get("_ext_hls_stub") != "1"
            and not policy_relay_range
            and CONF.get(_DIRECT_PLAY_CONF_KEYS[provider])
            and not _DIRECT_FILE_BINDINGS.matches(_direct_scope(request), guid)):
        return _direct_error(409, "range_identity_unavailable")
    if request.method == "HEAD":
        if online_playback is not None:
            return await _stream_head_response(request, guid, None, range_header, online_playback)
        local_head = await resolve_local_play(request, guid)
        if local_head is not None:
            guarded = _direct_file_response_guard(request, guid, local_head["path"])
            if guarded is not None:
                return guarded
            head = _local_head_response(guid, local_head, range_header)
            if head is not None:
                fn_diag(logger, "direct_bypassed", guid=guid, reason="local_hit")
                return head
        range_header = _sanitize_stale_local_range(guid, range_header)
        cached = find_cache_file(guid, playback=True)
        if cached:
            guarded = _direct_file_response_guard(request, guid, cached)
            if guarded is not None:
                return guarded
            fn_diag(logger, "direct_bypassed", guid=guid, reason="cache_hit")
            return await _stream_head_response(request, guid, cached, range_header)
        if not policy_relay_range:
            direct = await _direct_redirect_response(request, guid)
            if direct is not None:
                return direct
        return await _stream_head_response(request, guid, cached, range_header)
    # 本地曲库命中优先于普通试听缓存（规格）：命中且可播则完全不触在线链路
    # Active online requests must keep their byte layout after a library file appears.
    local = await resolve_local_play(request, guid) if online_playback is None else None
    if local is not None:
        guarded = _direct_file_response_guard(request, guid, local["path"])
        if guarded is not None:
            return guarded
        local_resp = await _serve_local_stream(guid, local, range_header)
        if local_resp is not None:
            _ONLINE_PLAYBACK.pop(playback_key, None)
            fn_diag(logger, "direct_bypassed", guid=guid, reason="local_hit")
            return local_resp
    # 本地起播失败或因故障跳过：客户端续拉偏移可能指向本地布局，不能套到在线文件上
    cached = None
    if online_playback is None:
        range_header = _sanitize_stale_local_range(guid, range_header)
        cached = find_cache_file(guid, playback=True)
    log_stream_probe(request.method, guid, range_header, bool(cached))
    if cached:
        guarded = _direct_file_response_guard(request, guid, cached)
        if guarded is not None:
            return guarded
        fn_diag(logger, "direct_bypassed", guid=guid, reason="cache_hit")
        if CONF.get("tee_save_by_user"):
            _ensure_user_saved(guid, copy_incoming_headers(request), gate_key="tee_save_enabled")
        # find_cache_file 也命中 .ref 指向的曲库和旧缓存目录；它们不能以
        # 同名文件冒充当前缓存，符号链接也不属于回收器管理的普通文件。
        active_cache = _is_rolling_cache_stem(cached, guid) and not os.path.islink(cached)
        if active_cache and CONF.get("tee_save_enabled") and _is_deferred_cache_file(guid, cached):
            # 元数据缺失暂存 cache 的曲目（issue #52）：重播时补齐元数据转正进曲库。
            # retained/headers 在请求上下文内先取好，重活放后台任务不阻塞出流。
            promote_headers = copy_incoming_headers(request)
            promote_retained, _promote_entry = _retained_track(request, guid)
            asyncio.create_task(_promote_deferred_cache(promote_headers, guid, cached, promote_retained))
        ext = os.path.splitext(cached)[1].lstrip(".") or "mp3"
        localmatch.clear_served(guid)
        _ONLINE_PLAYBACK.pop(playback_key, None)
        response = serve_file_with_range(cached, range_header, media_type_for_ext(ext),
                                         delivery_kind="cached", delivery_guid=guid)
        if active_cache:
            response = pbc.protect_response(response, CONF["cache_dir"], os.path.basename(cached))
        return response
    if online_playback is None and not policy_relay_range:
        direct = await _direct_redirect_response(request, guid)
        if direct is not None:
            if direct.status_code == 302:
                _ONLINE_PLAYBACK.pop(playback_key, None)
            return direct
    item, entry = _retained_track(request, guid)
    candidates = [guid]
    # Byte offsets are encoding-specific: do not cross sources on seek/probe.
    if (online_playback is None and should_cache(range_header) and item
            and request.query_params.get("_ext_rendition") != "1"):
        candidates += [online_guid_from_item(x) for x in ordered_stream_alternatives(item)]
    deadline = asyncio.get_running_loop().time() + (
        _lx_stream_startup_timeout_s() if source_from_online_guid(guid) == "lx" else _STREAM_STARTUP_S)
    for candidate in list(dict.fromkeys(candidates))[:3]:
        if not _source_enabled(candidate):
            continue
        if source_from_online_guid(candidate) == "lx":
            song_id = song_id_from_online_guid(candidate)
            if _lx_fresh_cooldown_active(song_id) and not _lx_url_pin_valid(song_id):
                continue
        fresh_lx = False
        for attempt in range(2):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                # 网易等待到期复用共享任务；只有明确死链才刷新一次。
                refresh_netease = False
                if source_from_online_guid(candidate) == "netease" and attempt:
                    pin = _NETEASE_URL_PIN.get(song_id_from_online_guid(candidate).split(":")[-1])
                    refresh_netease = bool(pin and pin[1] == 0)
                opened = await asyncio.wait_for(
                    _open_online_stream(request, candidate, range_header,
                                        fresh_url=fresh_lx, refresh=refresh_netease),
                    timeout=remaining if source_from_online_guid(candidate) == "lx"
                    else min(_STREAM_ATTEMPT_S, remaining),
                )
            except Exception as exc:
                logger.warning("Stream startup failed for %s: %s", candidate, type(exc).__name__)
                source = source_from_online_guid(candidate)
                if (source != "lx" and attempt == 0
                        and isinstance(exc, (TimeoutError, httpx.TimeoutException))):
                    # 冷路径首超时允许再试一次（网易与 musicdl 同等对待）：
                    # musicdl 首次解析直链 + 无损档解码探针可能超过单次尝试预算
                    # （_STREAM_ATTEMPT_S=6s），但 musicdl 侧会缓存 URL 与探针结果，
                    # 第二次尝试即可出流。此前 musicdl 直接 break → 404「搜得到却
                    # 播不了」，用户必须点两次才响。lx 保持原语义（失败即换候选）。
                    continue
                if source == "netease":
                    break
                if source == "lx":
                    fresh_lx = isinstance(exc, DeadOnlineMedia)
                    if not fresh_lx:
                        break
                opened = None
            else:
                if source_from_online_guid(candidate) == "lx" and not opened:
                    # No playable result already has the adapter's negative
                    # cache. Only a proven dead CDN URL warrants one refresh.
                    break
            if opened:
                resp, owned, ext, info, chunks, first = opened
                fn_diag(logger, "stream_startup", guid=candidate, first_bytes=len(first),
                        ms=int((time.monotonic()-startup_started)*1000))
                if candidate != guid:
                    # Publish the selected source identity before any audio.
                    # The client owns B's URL for later Range requests even if
                    # this proxy's search session expires; never alias B as A.
                    with anyio.CancelScope(shield=True):
                        await resp.aclose()
                        if owned:
                            await owned.aclose()
                    # Behind the fnOS gateway over a unix socket the request
                    # scheme is always http and the Host header carries no
                    # port, so an absolute URL would strand https/wan clients
                    # on an unreachable address; only a relative Location is
                    # safe for every client entry point.
                    target = request.url.include_query_params(guid=candidate, _ext_rendition="1")
                    location = target.path + (f"?{target.query}" if target.query else "")
                    return RedirectResponse(location, status_code=307, headers={"Cache-Control": "no-store"})
                if online_playback is not None:
                    if not _matches_online_playback(resp, range_header, online_playback):
                        with anyio.CancelScope(shield=True):
                            try:
                                await resp.aclose()
                            finally:
                                if owned:
                                    await owned.aclose()
                        return _direct_error(409, "range_identity_unavailable")
                elif not re.fullmatch(r"bytes\s*=\s*0-[01]", (range_header or "").strip(), re.I):
                    _remember_online_playback(playback_key, resp)
                # Cache the selected source's bytes under its own GUID, never
                # splice a failed stream or alias different encodings for seeks.
                if not should_cache(range_header) and not _stream_cache_eligibility(resp)[0]:
                    # 定长窗口客户端且当前响应非整轨：本响应过不了 tee 写盘门，注册后台整轨下载兜底
                    _register_full_fetch(request, candidate)
                localmatch.clear_served(guid)
                return stream_tee_response(resp, candidate, range_header,
                    coro_factory=lambda: _online_info(request, candidate, include_lyric=bool(CONF.get("lyric_auto_dl"))),
                    client_to_close=owned,
                    resolved_ext=ext, pre_info=info, chunks=chunks, first_chunk=first,
                    scan_headers_factory=lambda: copy_incoming_headers(request),
                    post_finalize=lambda meta: _auto_lyric_after_finalize(request, candidate, meta),
                    retained_factory=lambda: _retained_track(request, candidate)[0] or _online_meta_get(candidate))
            if attempt or deadline - asyncio.get_running_loop().time() <= 3:
                break
            if source_from_online_guid(candidate) == "netease":
                pin = _NETEASE_URL_PIN.get(song_id_from_online_guid(candidate).split(":")[-1])
                if not pin or pin[1] != 0:
                    break
            if source_from_online_guid(candidate) not in ("netease", "lx"):
                if not await _recover_source(request, candidate, entry):
                    break
            # 直链源的 URL 刷新不依赖搜索缓存；收藏/重启/缓存过期也可有界重试。
    # issue #51/#52：搜到但不能播的最终结局留档（候选源、启用状态）
    fn_diag(logger, "stream_unresolved", guid=guid,
            candidates=",".join(list(dict.fromkeys(candidates))[:3]),
            enabled=",".join(c for c in list(dict.fromkeys(candidates))[:3] if _source_enabled(c)) or "none")
    return JSONResponse(content={"code": 404, "msg": "online source unavailable", "data": None}, status_code=404)


async def _transcode_source(request: Request, guid: str) -> "tuple[str | None, dict | None]":
    """转码输入源：已落库/已缓存文件优先（源关了也能转），其次在线直链。"""
    cached = find_cache_file(guid, playback=True)
    if cached:
        return cached, None
    if not _source_enabled(guid):
        return None, None
    source = source_from_online_guid(guid)
    try:
        if source == "netease":
            max_q = "exhigh" if _lossless_is_blacklisted(guid) else None
            url = await resolve_netease_url(
                get_netease_client(request.app), song_id_from_online_guid(guid).split(":")[-1],
                max_quality=max_q)
            if not url:
                return None, None
            if _lossless_is_blacklisted(guid):
                fn_diag(logger, "lossless_downgrade", guid=guid, path="transcode_source", tier="mp3")
            # 与播放路径对齐：ffmpeg 拉网易 CDN 也带 UA，降低源站拒无头客户端导致的
            # 转码中途退出（表现为标准音质下播一半分片 404 跳歌）
            return url, {"User-Agent": _MEDIA_UA_PC}
        if source == "lx":
            max_q = "high" if _lossless_is_blacklisted(guid) else None
            resolved = await resolve_lx_url_shared(
                get_lx_client(request.app), song_id_from_online_guid(guid),
                meta=_online_meta_for_request(request, guid),
                max_quality=max_q)
            if not resolved or not resolved.get("url"):
                return None, None
            if _lossless_is_blacklisted(guid):
                fn_diag(logger, "lossless_downgrade", guid=guid, path="transcode_source", tier="mp3")
            return str(resolved["url"]), _lx_media_headers(resolved)
        url = f"{str(CONF['musicdl_url']).rstrip('/')}/stream?id={quote(song_id_from_online_guid(guid))}&proxy=true"
        if _lossless_is_blacklisted(guid):
            # issue #46 音质降级：无损流损坏拉黑后降级 mp3，留档实际交付格式
            fn_diag(logger, "lossless_downgrade", guid=guid, path="transcode_source", tier="mp3")
            url += "&quality=mp3"
        return url, None
    except Exception as e:  # noqa: BLE001
        logger.warning("transcode source resolve failed for %s: %s", guid, e)
        return None, None


async def _start_transcode_session(request: Request, guid: str) -> "tc.Session | None":
    """启动/复用标准音质转码会话；不可用返回 None（调用方回落单分片桩）。

    已公开的运行会话固定版本；新播放优先本地，其次完整缓存与在线源。
    """
    try:
        existing = tc.get_session(guid) or tc.playback_session(guid)
        if existing is not None:
            if existing.src_kind != "local" or await tc.wait_startup(existing, timeout=15):
                return existing
            _on_hls_segment_failure(guid, existing)
            await tc.discard_session(guid, expected=existing)
        local = await resolve_local_play(request, guid)
        if local is not None:
            sess = await _ensure_local_transcode(guid, local)
            if sess is not None:
                return sess
        existing = tc.peek_cached(guid, CONF["cache_dir"])
        if existing is not None:
            return existing
        if source_from_online_guid(guid) == "netease":
            retained = _online_meta_for_request(request, guid)
            if retained and retained.get("duration_s"):
                info = retained
                src, headers = await _transcode_source(request, guid)
            else:
                info, (src, headers) = await asyncio.gather(
                    _online_info(request, guid, include_lyric=False), _transcode_source(request, guid))
        elif source_from_online_guid(guid) == "lx":
            retained = _online_meta_for_request(request, guid)
            if retained and retained.get("duration_s"):
                info = retained
                src, headers = await _transcode_source(request, guid)
            else:
                info, (src, headers) = await asyncio.gather(
                    _online_info(request, guid, include_lyric=False), _transcode_source(request, guid))
        else:
            info = await _online_info(request, guid)
            src, headers = await _transcode_source(request, guid)
        duration_s = float((info or {}).get("duration_s") or 0)
        if not src:
            return None
        return await tc.ensure_session(
            guid, src, duration_s,
            root=CONF["cache_dir"],
            bitrate=str(CONF.get("transcode_bitrate") or "128k"),
            hls_time=float(CONF.get("transcode_hls_time") or 10),
            max_active=max(1, int(CONF.get("transcode_max_sessions") or 2)),
            headers=headers,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("transcode session start failed for %s: %s", guid, e)
        return None


def _transcode_live(guid: str) -> "tc.Session | None":
    """取在跑或磁盘已完整的转码会话（不解析在线源）。"""
    return tc.get_session(guid) or tc.playback_session(guid) or tc.peek_cached(guid, CONF["cache_dir"])


def _legacy_hls_stub(guid: str, info: "dict | None") -> Response:
    """无 ffmpeg / 源不可用时的兜底：单分片=原始文件（历史行为）。"""
    try:
        duration_s = int(float((info or {}).get("duration_s") or 0))
    except (TypeError, ValueError):
        duration_s = 0
    if duration_s <= 0:
        duration_s = 240
    stream_url = f"/music/api/v1/track/stream?guid={quote(guid, safe='')}&_ext_hls_stub=1"
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        f"#EXT-X-TARGETDURATION:{max(duration_s, 1)}\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        f"#EXTINF:{duration_s:.3f},\n"
        f"{stream_url}\n"
        "#EXT-X-ENDLIST\n"
    )
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl",
                    headers={"X-Accel-Buffering": "no"})


@app.api_route("/music/api/v1/track/hls/{guid}/preset.m3u8", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/track/hls/{guid}/{filename}", methods=["GET", "HEAD"])
async def track_hls(request: Request, guid: str, filename: str = "preset.m3u8"):
    guid = resolve_real_guid(guid)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    rendition = None
    versioned = re.fullmatch(
        r"([a-f0-9]{32}|legacy)__(init\.mp4|[0-9]{5}\.m4s|tail-[0-9]{5}\.m4s)",
        filename,
    )
    if versioned:
        rendition, filename = versioned.groups()
    if filename != "preset.m3u8" and not tc.valid_segment_name(filename):
        return JSONResponse(content={"code": 404, "msg": "not found", "data": None}, status_code=404)

    sess = _transcode_live(guid) if filename != "preset.m3u8" else None
    if filename == "preset.m3u8" and CONF.get("transcode_enabled") and tc.FFMPEG_BIN:
        sess = await _start_transcode_session(request, guid)

    if sess is not None:
        if filename != "preset.m3u8" and rendition != sess.rendition:
            return JSONResponse(content={"code": 404, "msg": "segment unavailable", "data": None}, status_code=404)
        tc.lease_playback(sess, float(CONF.get("transcode_ttl_s") or 90))
        hls_cache_rel = "hls/" + os.path.basename(sess.directory)
        if filename == "preset.m3u8":
            # 新播放过程从此固定实际音频版本（本地/在线），分片不得跨版本混供
            playlist = tc.playlist_text(sess)
            if playlist is None:
                _on_hls_segment_failure(guid, sess)
                return JSONResponse(
                    content={"code": 404, "msg": "playlist unavailable", "data": None},
                    status_code=404,
                )
            playlist = playlist.replace('URI="init.mp4"', f'URI="{sess.rendition}__init.mp4"')
            playlist = re.sub(r"(?m)^([0-9]{5}\.m4s)$", lambda m: f"{sess.rendition}__{m[1]}", playlist)
            playlist = re.sub(
                r"(?m)^(tail-[0-9]{5}\.m4s)$",
                lambda m: f"{sess.rendition}__{m[1]}",
                playlist,
            )
            return Response(content=playlist, media_type="application/vnd.apple.mpegurl",
                            headers={"X-Accel-Buffering": "no"})
        tail_start = tc.tail_start_index(filename)
        if tail_start is not None:
            segments = await tc.wait_tail_segments(sess, tail_start, timeout=30.0)
            if segments is None:
                _on_hls_segment_failure(guid, sess)
                return JSONResponse(
                    content={"code": 404, "msg": "segment unavailable", "data": None},
                    status_code=404,
                )
            current = _transcode_live(guid)
            if current is None or current.rendition != rendition:
                return Response(status_code=404)
            paths = [os.path.join(sess.directory, segment.filename) for segment in segments]
            try:
                response = serve_segment_sequence_with_range(
                    paths, request.headers.get("range"), "video/iso.segment")
                if request.method == "HEAD":
                    return Response(status_code=response.status_code, headers=dict(response.headers))
                return pbc.protect_response(response, CONF["cache_dir"], hls_cache_rel)
            except OSError:
                _on_hls_segment_failure(guid, sess)
                return Response(status_code=404)
        path = await tc.wait_file(os.path.join(sess.directory, filename), sess, timeout=30.0)
        if path:
            current = _transcode_live(guid)
            if current is None or current.rendition != rendition:
                return Response(status_code=404)
            media = "audio/mp4" if filename == tc.INIT_NAME else "video/iso.segment"
            try:
                if request.method == "HEAD":
                    response = serve_file_with_range(path, request.headers.get("range"), media)
                    return Response(status_code=response.status_code, headers=dict(response.headers))
                fp = open(path, "rb")
                size = os.fstat(fp.fileno()).st_size
                rng = parse_http_range(request.headers.get("range"), size)
                start, end = rng if rng else (0, size - 1)
                fp.seek(start)
                first = fp.read(min(64 * 1024, end - start + 1))
                if not first:
                    fp.close()
                    return Response(status_code=404)
            except OSError:
                if "fp" in locals():
                    fp.close()
                return Response(status_code=404)
            response = serve_file_with_range(path, request.headers.get("range"), media,
                                             delivery_kind="hls", delivery_guid=guid,
                                             opened_file=fp, first_chunk=first)
            return pbc.protect_response(response, CONF["cache_dir"], hls_cache_rel)
        _on_hls_segment_failure(guid, sess)
        return JSONResponse(content={"code": 404, "msg": "segment unavailable", "data": None}, status_code=404)

    if filename != "preset.m3u8":
        return JSONResponse(content={"code": 404, "msg": "segment unavailable", "data": None}, status_code=404)
    local = await resolve_local_play(request, guid)
    info = local or _online_meta_for_request(request, guid)
    return _legacy_hls_stub(guid, info)


@app.api_route("/music/api/v1/track/transcode/heartbeat", methods=["GET", "POST"])
@app.api_route("/music/api/v1/track/transcode/quit", methods=["GET", "POST"])
async def track_transcode_session(request: Request):
    guid = await extract_guid_from_body(request)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    if request.url.path.endswith("/heartbeat"):
        tc.heartbeat(guid)
        try:
            await tc.maintain(CONF["cache_dir"], float(CONF.get("transcode_ttl_s") or 90))
        except Exception:  # noqa: BLE001
            pass
    else:
        await tc.quit_session(guid)
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {"guid": guid}})


@app.api_route("/music/api/v1/track/transcode", methods=["GET", "POST"])
async def track_transcode(request: Request):
    guid = await extract_guid_from_body(request)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    if CONF.get("transcode_enabled") and tc.FFMPEG_BIN:
        sess = await _start_transcode_session(request, guid)
        if sess is not None:
            tc.lease_playback(sess, float(CONF.get("transcode_ttl_s") or 90))
        if sess is not None and sess.status in ("starting", "running") \
                and tc.session_kind(sess) != "local" and not find_cache_file(guid):
            # 标准音质播放不经过 /track/stream，tee 永不触发；挂后台整轨下载保住边听边存。
            # 本地文件输入的会话不挂（本地播放成功时不触发重复整轨下载）。
            _register_full_fetch(request, guid)
    return JSONResponse(
        content={
            "code": 0,
            "msg": "ok",
            "status": "success",
            "data": {"guid": guid, "status": "ready"},
        }
    )


# === App 下载（音质偏好=标准 → 转码下载）仿真 ===
# 协议按官方实测对齐（本地歌曲透传抓包，2026-09-29）：
#   prepare POST {trackGUID, quality}  → data{status:"success", errno, errmsg, downloadId}
#   status  GET ?downloadId=           → data{status:"waiting|transcoding|ready|failed",
#                                             errno, errmsg, downloadId, percent}
#   file    GET ?downloadId=           → 音频字节（支持断点，Content-Type 按扩展名）
#   delete  POST {downloadId}          → data{downloadId, deleted:true}
# 七档下载目标在prepare时固定；跟随App的旧standard词仍表示320k，
# 新UI标准是128k。缺省与未知请求使用播放档，显式original选择最高可用。
# 下载不复用播放流缓存，也不受播放坏流黑名单影响；已有曲库文件保持原样。
# 官方服务不认识在线曲目的伪装 guid，透传必失败；此处仅当 guid 是在线曲目才接管，
# 本地曲目与未知 downloadId 一律透传官方。
_DL_TASKS: dict[str, dict] = {}
_DL_TASK_TTL_S = 3600.0
_DL_TRANSCODE_SUBDIR = "dltrans"
_DL_CONFIG_GENERATION = 0


def _dl_transcode_path(guid: str, quality: str = "exhigh", ext: str = "mp3", *,
                       purpose: str = "download", generation: int = 0,
                       identity: str = "shared", stage: str = "output") -> str:
    """下载文件路径按用途、目标档、配置代号和任务身份区分。"""
    safe_q = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(quality or "exhigh"))
    safe_purpose = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(purpose or "download"))
    safe_identity = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(identity or "shared"))
    safe_stage = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(stage or "output"))
    filename = (f"{cache_safe_guid(guid)}.{safe_purpose}.g{int(generation)}."
                f"{safe_q}.{safe_identity}.{safe_stage}.{ext}")
    return os.path.join(CONF["cache_dir"], _DL_TRANSCODE_SUBDIR, filename)


# 官方旧协议的标准下载词；真正目标由共享音质策略解释。
_DL_STANDARD_WORDS = ("standard", "std", "mp3", "标准")


def _dl_effective_quality(raw_quality: str, is_original: bool) -> str:
    """下载交付档位：
    - 新配置 app 跟随 App 请求，且不受旧键覆盖；具体七档配置优先；
    - 旧 dl_quality=standard 对应 exhigh，旧 original 迁移到 lossless；
    - 跟随 App 请求策略：
      * 官方旧协议 standard 对应 320k (exhigh)；
      * 显式 original / is_original 对应最高可用 (sky)；
      * 未知/缺省跟随当前生效的播放档；
      * 新七档按请求档位规范化。
    """
    explicit_dl = CONF.get("download_quality")
    if explicit_dl:
        if str(explicit_dl).strip().lower() == "app":
            return qp.app_download_quality(raw_quality, is_original, effective_play_quality_conf())
        try:
            return qp.normalize_quality(explicit_dl, default=None)
        except ValueError:
            pass
    legacy_mode = str(CONF.get("dl_quality") or "app").strip().lower()
    if legacy_mode == "original":
        return "lossless"
    if legacy_mode == "standard":
        return "exhigh"

    play_q = effective_play_quality_conf()
    return qp.app_download_quality(raw_quality, is_original, play_q)


def _dl_remove_owned_artifacts(task: dict) -> None:
    """只删除本任务实际创建并登记的独立产物，绝不按path猜测曲库文件。"""
    for path in task.pop("_owned_paths", set()):
        _remove_quiet(path)


def _dl_discard_task(task: dict) -> None:
    task["_discarded"] = True
    producer = task.get("_producer")
    if isinstance(producer, asyncio.Task) and not producer.done():
        producer.cancel()  # producer的finally负责关闭流、回收编码进程和临时文件。
    else:
        _dl_remove_owned_artifacts(task)


def _dl_sweep() -> None:
    now = time.monotonic()
    for key, task in list(_DL_TASKS.items()):
        if now - float(task.get("touched", 0)) > _DL_TASK_TTL_S:
            _dl_discard_task(task)
            _DL_TASKS.pop(key, None)


async def _dl_body_json(request: Request) -> dict:
    try:
        raw = await request.body()
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _dl_find_task(request: Request, body: dict) -> "dict | None":
    for key in ("downloadId", "taskGuid", "taskId", "id", "guid", "trackGUID"):
        value = request.query_params.get(key) or body.get(key)
        if value:
            hit = _DL_TASKS.get(str(value))
            if hit:
                hit["touched"] = time.monotonic()
                return hit
    return None


def _task_guid_of(task: dict) -> str:
    for key, value in _DL_TASKS.items():
        if value is task:
            task["downloadId"] = key
            return key
    return str(task.get("downloadId") or "")


def _dl_state_word(task: dict) -> str:
    """内部状态 → 官方 status 字段用词（completed=ready）。"""
    state = str(task.get("state") or "waiting")
    return {"completed": "ready"}.get(state, state)


def _dl_should_transcode(target_quality: str, source_quality: str, source_ext: str) -> bool:
    """只向下编码在线下载；未知音质不伪标高档，已有本地曲库文件不调用此函数。"""
    if target_quality not in ("standard", "higher", "exhigh"):
        return False
    try:
        target_rank = qp.QUALITY_LEVELS.index(qp.normalize_quality(target_quality, default=None))
    except ValueError:
        return False
    try:
        source_rank = qp.QUALITY_LEVELS.index(qp.normalize_quality(source_quality, default=None))
    except ValueError:
        # 低目标需要真实 MP3 编码；对未知输入不声明来源品质，只声明输出编码档。
        return target_quality in ("standard", "higher") or source_ext in _LOSSLESS_EXTS
    return source_rank > target_rank


async def _dl_run_encoder(*argv: str) -> int:
    """编码最多600秒；超时或取消必须终止并等待子进程，不能遗留后台CPU任务。"""
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    finished = False
    try:
        code = await asyncio.wait_for(process.wait(), timeout=600.0)
        finished = True
        return code
    finally:
        if not finished:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            with anyio.CancelScope(shield=True):
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except (TimeoutError, ProcessLookupError):
                    pass


def _dl_media_ext(prefix: bytes, fallback: str) -> str:
    """只识别交付容器，不将媒体魔数当作实际音质证据。"""
    if prefix.startswith(b"fLaC"):
        return "flac"
    if prefix.startswith(b"ID3"):
        return "mp3"
    if len(prefix) >= 2 and prefix[0] == 0xff:
        if prefix[1] & 0xf6 == 0xf0:
            return "aac"
        if prefix[1] & 0xe0 == 0xe0 and prefix[1] & 0x06:
            return "mp3"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WAVE":
        return "wav"
    if prefix.startswith(b"OggS"):
        return "opus" if b"OpusHead" in prefix else "ogg"
    if prefix[4:8] == b"ftyp":
        return "m4a"
    if prefix.startswith(b"MAC "):
        return "ape"
    return fallback


async def _dl_check_audio_file(path: str) -> tuple[bool, str]:
    """下载完整解码使用可取消子进程；保留尾部同步错误兼容规则。"""
    if not tc.FFMPEG_BIN:
        return True, "no_ffmpeg"
    process = await asyncio.create_subprocess_exec(
        tc.FFMPEG_BIN, "-hide_banner", "-v", "info", "-nostdin", "-xerror",
        "-progress", "pipe:2", "-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-f", "null", "-", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    finished = False
    try:
        _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=300.0)
        finished = True
        detail = (stderr or b"").decode("utf-8", errors="replace")
        if process.returncode == 0 or _lossless_decode_reached_end(detail):
            return True, "ok"
        return False, "decode_error"
    except TimeoutError:
        return False, "timeout"
    finally:
        if not finished:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            with anyio.CancelScope(shield=True):
                # 终止后先排空 stderr 管道，否则输出缓冲已满时 wait 可能无法收尾。
                await process.communicate()
                await process.wait()


async def _dl_produce(task: dict, cred_headers: dict) -> None:
    """按 prepare 捕获的目标档独立取流和产物，不读取播放缓存或全局播放档。"""
    guid = str(task["guid"])
    target_q = qp.normalize_quality(task.get("target_quality") or task.get("quality") or "exhigh", default=None)
    provider = str(task.get("provider") or source_from_online_guid(guid))
    generation = int(task.get("generation") or 0)
    purpose = str(task.get("purpose") or "download")
    download_id = str(task.get("downloadId") or uuid4().hex)
    task["downloadId"] = download_id
    fake_request = _synth_request(cred_headers)
    source_path = source_part = output_part = None
    resp = owned = None
    try:
        # 真实本地曲库曲目保持原文件，不执行 App 下载转码。
        local = await resolve_local_play(fake_request, guid, probe=True)
        if not local:
            # .ref 指向曲库完整文件时允许直接复用；cache 目录中的播放流绝不命中此分支。
            recalled = recalled_media_path(guid)
            if recalled:
                path_real = os.path.realpath(recalled)
                cache_root = os.path.realpath(str(CONF.get("cache_dir") or ""))
                library_roots = [CONF.get("library_dir"), tee_save_dir(), detect_library_dir()]
                in_library = False
                for root in library_roots:
                    if not root:
                        continue
                    try:
                        if os.path.commonpath([path_real, os.path.realpath(root)]) == os.path.realpath(root):
                            in_library = True
                            break
                    except ValueError:
                        continue
                try:
                    in_cache = os.path.commonpath([path_real, cache_root]) == cache_root
                except ValueError:
                    in_cache = False
                if in_library and not in_cache:
                    local = {"path": recalled, "size": os.path.getsize(recalled)}
        if local and local.get("path"):
            task["path"] = str(local["path"])
            task["source_quality"] = _netease_quality_evidence(local)
            task["actual_quality"] = task["source_quality"]
            task["state"] = "completed"
            task["percent"] = 100
            task["size"] = int(local.get("size") or os.path.getsize(task["path"]))
            return
        if not _source_enabled(guid):
            raise RuntimeError("online source unavailable")

        # 任务独立路径不与播放 GUID 缓存共享；每个 prepare 也有固定文件身份。
        opened = await _open_online_stream(
            fake_request, guid, None, quality_override=target_q, purpose=purpose,
            generation=generation, include_quality=True,
        )
        if not opened:
            raise RuntimeError("online source unavailable")
        resp, owned, ext, info, chunks, first, source_quality = opened
        source_quality = str(source_quality or "unknown")
        try:
            source_quality = qp.normalize_quality(source_quality, default=None)
        except ValueError:
            source_quality = "unknown"
        source_ext = str(ext or (info or {}).get("ext") or "mp3").strip(".").lower() or "mp3"
        source_path = _dl_transcode_path(
            guid, target_q, source_ext, purpose=purpose, generation=generation,
            identity=download_id, stage="source",
        )
        source_part = source_path + ".part"
        os.makedirs(os.path.dirname(source_path), exist_ok=True)
        expected = None
        content_length = str(resp.headers.get("content-length") or "")
        if content_length.isdigit():
            expected = int(content_length)
        content_range = str(resp.headers.get("content-range") or "").strip()
        if getattr(resp, "status_code", 200) == 206 or content_range:
            # Content-Length只证明当前片段，必须确认它覆盖0到总长度的完整表示。
            match = re.fullmatch(r"bytes\s+0-(\d+)/(\d+)", content_range, re.I)
            if not match or int(match[1]) + 1 != int(match[2]) or int(match[2]) <= 0:
                raise RuntimeError("incomplete download representation")
            total = int(match[2])
            if expected is not None and expected != total:
                raise RuntimeError("inconsistent download length")
            expected = total
        written = 0
        with open(source_part, "wb") as output:
            if first:
                output.write(first)
                written += len(first)
            async for chunk in chunks:
                if chunk:
                    output.write(chunk)
                    written += len(chunk)
        if written < 1024 or (expected is not None and written != expected):
            raise RuntimeError(f"download size mismatch written={written} expected={expected}")
        # 曲库元数据仅声明存在某种版本，不能决定本次下载容器；首网络块也可能
        # 不足以识别格式，因此读取完整临时文件的有界前缀后再确定最终后缀。
        with open(source_part, "rb") as downloaded:
            source_ext = _dl_media_ext(downloaded.read(64), source_ext)
        source_path = _dl_transcode_path(
            guid, target_q, source_ext, purpose=purpose, generation=generation,
            identity=download_id, stage="source",
        )
        if source_ext in _LOSSLESS_EXTS:
            # 校验仍完整解码；取消任务时直接回收 ffmpeg，不遗留不可取消线程。
            valid, _reason = await _dl_check_audio_file(source_part)
            if not valid:
                raise RuntimeError("download decode validation failed")
        os.replace(source_part, source_path)
        task.setdefault("_owned_paths", set()).add(source_path)
        source_part = None

        if _dl_should_transcode(target_q, source_quality, source_ext):
            bitrate_map = {"standard": "128k", "higher": "192k", "exhigh": "320k"}
            target_bitrate = bitrate_map[target_q]
            output_path = _dl_transcode_path(
                guid, target_q, "mp3", purpose=purpose, generation=generation,
                identity=download_id, stage="encoded",
            )
            output_part = output_path + ".part"
            if not tc.FFMPEG_BIN:
                raise RuntimeError("transcoder unavailable for requested download quality")
            task["state"] = "transcoding"
            task["percent"] = 0
            code = await _dl_run_encoder(
                tc.FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-i", source_path, "-vn", "-map_metadata", "-1",
                "-c:a", "libmp3lame", "-b:a", target_bitrate,
                "-f", "mp3", output_part,
            )
            if code != 0 or not os.path.isfile(output_part) or os.path.getsize(output_part) == 0:
                raise RuntimeError("transcode failed")
            os.replace(output_part, output_path)
            task.setdefault("_owned_paths", set()).add(output_path)
            output_part = None
            _remove_quiet(source_path)
            source_path = None
            task["path"] = output_path
            task["actual_quality"] = target_q
        else:
            task["path"] = source_path
            task["actual_quality"] = source_quality
        task["source_quality"] = source_quality
        task["provider"] = provider
        task["generation"] = generation
        task["state"] = "completed"
        task["percent"] = 100
        task["size"] = os.path.getsize(task["path"])
    except asyncio.CancelledError:
        task.update(state="failed", errmsg="cancelled")
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("download producer failed for %s: %s", guid, type(exc).__name__)
        task["state"] = "failed"
        task["errmsg"] = "online source unavailable" if str(exc) == "online source unavailable" else "internal error"
    finally:
        if source_part:
            _remove_quiet(source_part)
        if output_part:
            _remove_quiet(output_part)
        if source_path and source_path != task.get("path"):
            _remove_quiet(source_path)
        if task.get("_discarded") or task.get("state") != "completed":
            _dl_remove_owned_artifacts(task)
        task.pop("_producer", None)
        with anyio.CancelScope(shield=True):
            if resp:
                await resp.aclose()
            if owned:
                await owned.aclose()


async def _dl_forward(request: Request):
    """download/* 透传官方；trace_forward=detail 时抓双向往返报文（协议对齐取证）。"""
    if not CONF.get("trace_forward"):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    body = await request.body()
    if body:
        logger.info("[dl-capture] REQ %s %s body=%s", request.method, request.url.path, body[:2000])
    resp = await forward_to_upstream(request, get_upstream_client(request.app))
    captured: list[bytes] = []

    async def _tee():
        async for chunk in resp.body_iterator:
            captured.append(chunk)
            yield chunk
        if captured:
            logger.info("[dl-capture] RESP %s %s status=%s body=%s",
                        request.method, request.url.path, resp.status_code, b"".join(captured)[:2000])

    return StreamingResponse(_tee(), status_code=resp.status_code,
                             headers=filter_headers(resp.headers), media_type=resp.media_type)


@app.api_route("/music/api/v1/download/track/transcode/prepare", methods=["GET", "POST"])
async def dl_transcode_prepare(request: Request):
    body = await _dl_body_json(request)
    if CONF.get("trace_forward"):
        logger.info("[dl-capture] PREPARE req q=%s body=%s", dict(request.query_params), body)
    raw_guid = ""
    for key in ("guid", "trackGUID", "trackGuid"):
        value = request.query_params.get(key) or body.get(key)
        if value:
            raw_guid = str(value)
            break
    guid = resolve_real_guid(raw_guid)
    if not is_online_guid(guid):
        return await _dl_forward(request)
    quality = ""
    for key in ("quality", "qualityType"):
        value = str(body.get(key) or request.query_params.get(key) or "").strip()
        if value:
            quality = value
            break
    is_original = str(body.get("isOriginal") or "").strip().lower() in ("true", "1")
    effective = _dl_effective_quality(quality, is_original)
    logger.info("[dl] prepare guid=%s q=%s -> %s", raw_guid or guid, (quality or "-")[:40], effective)
    quality = effective
    _dl_sweep()
    download_id = uuid4().hex
    source = source_from_online_guid(guid)
    provider = source if source in ("netease", "lx") else "musicdl"
    task = {
        "guid": guid, "quality": quality, "target_quality": quality,
        "provider": provider, "generation": _DL_CONFIG_GENERATION,
        "purpose": "download", "state": "waiting", "percent": 0,
        "downloadId": download_id, "touched": time.monotonic(), "started": time.time(),
    }
    _DL_TASKS[download_id] = task
    task["_producer"] = asyncio.create_task(_dl_produce(task, copy_incoming_headers(request)))
    return JSONResponse(content={
        "code": 0, "msg": "",
        "data": {"status": "success", "errno": "", "errmsg": "", "downloadId": download_id},
    })


@app.api_route("/music/api/v1/download/track/transcode/status", methods=["GET", "POST"])
async def dl_transcode_status(request: Request):
    body = await _dl_body_json(request)
    task = _dl_find_task(request, body)
    if task is None:
        return await _dl_forward(request)
    return JSONResponse(content={
        "code": 0, "msg": "",
        "data": {"status": _dl_state_word(task), "errno": "",
                 "errmsg": str(task.get("errmsg") or ""), "downloadId": _task_guid_of(task),
                 "percent": int(task.get("percent", 0))},
    })


@app.api_route("/music/api/v1/download/track/transcode/file", methods=["GET", "HEAD"])
async def dl_transcode_file(request: Request):
    body = await _dl_body_json(request)
    task = _dl_find_task(request, body)
    if task is None:
        return await _dl_forward(request)
    path = task.get("path")
    if task["state"] != "completed" or not path or not os.path.isfile(path):
        return JSONResponse(content={"code": 404, "msg": "not ready", "data": None}, status_code=404)
    # 转码产物固定 .mp3；原始档按真实扩展名交付（flac 不再错标 audio/mp4）
    media = media_type_for_ext(os.path.splitext(path)[1].lstrip("."))
    fname = os.path.basename(path)
    fn_ext = os.path.splitext(fname)[1]
    quoted = quote(fname, encoding="utf-8")
    ascii_fn = re.sub(r'[^\x20-\x7e]', '_', fname)
    if not ascii_fn.strip() or ascii_fn == fn_ext:
        ascii_fn = f"track{fn_ext}"
    disposition = f'attachment; filename="{ascii_fn}"; filename*=UTF-8\'\'{quoted}'
    return serve_file_with_range(path, request.headers.get("range"), media,
                                 extra_headers={"Content-Disposition": disposition})


@app.api_route("/music/api/v1/download/track/transcode/delete", methods=["GET", "POST", "DELETE"])
async def dl_transcode_delete(request: Request):
    body = await _dl_body_json(request)
    task = _dl_find_task(request, body)
    if task is None:
        return await _dl_forward(request)
    download_id = ""
    for key, value in list(_DL_TASKS.items()):
        if value is task:
            _dl_discard_task(task)
            _DL_TASKS.pop(key, None)
            download_id = key
    return JSONResponse(content={
        "code": 0, "msg": "",
        "data": {"downloadId": download_id, "deleted": True},
    })


async def _online_info(request: Request, guid: str, include_lyric: bool = True) -> dict | None:
    retained, entry = _retained_track(request, guid)
    if not _source_enabled(guid):
        return retained
    try:
        data = await asyncio.wait_for(_fetch_online_info(request, guid, include_lyric=include_lyric), timeout=4.0)
        if data:
            return data
        if await _recover_source(request, guid, entry):
            data = await asyncio.wait_for(_fetch_online_info(request, guid, include_lyric=include_lyric), timeout=3.0)
            if data:
                return data
    except Exception:
        pass
    return retained


async def _fetch_online_info(request: Request, guid: str, include_lyric: bool = True) -> dict | None:
    src = source_from_online_guid(guid)
    if src == "netease":
        netease_client = get_netease_client(request.app)
        musicbox_client = netease_client
        raw_song_id = song_id_from_online_guid(guid)
        song_id = raw_song_id.split(":")[-1]
        try:
            r = await netease_client.get(f"/api/v1/song/{song_id}/info", timeout=10.0)
            if r.status_code == 200:
                res_data = r.json()
                if isinstance(res_data, dict) and res_data.get("ok") is not False:
                    data = res_data.get("data")
                    if isinstance(data, dict):
                        name = str(data.get("name") or "")
                        ar = data.get("ar") or []
                        ar_names = []
                        if isinstance(ar, list):
                            for x in ar:
                                if isinstance(x, dict) and x.get("name"):
                                    ar_names.append(str(x["name"]))
                                elif isinstance(x, str):
                                    ar_names.append(x)
                        artist = " / ".join(ar_names)
                        al = data.get("al") or {}
                        album_name = str(al.get("name") or "") if isinstance(al, dict) else ""
                        cover_url = str(al.get("picUrl") or "") if isinstance(al, dict) else ""
                        dt = data.get("dt") or 0
                        duration_s = float(dt) / 1000.0 if dt else 0.0
                        # issue #116：格式与大小必须来自同一份「本次会下载的表示」，
                        # 此前「有无损就报 flac」却优先取 sq 的字节数，下载档为
                        # 有损时两者都对不上。
                        privilege = data.get("privilege")
                        try:
                            maxbr = (int((privilege or {}).get("maxbr") or 0)
                                     if isinstance(privilege, dict) else 0)
                        except (TypeError, ValueError, OverflowError):
                            maxbr = 0
                        qualities = _netease_raw_qualities(data)
                        delivery = _netease_catalog_delivery({
                            "qualities": qualities,
                            "maxbr": maxbr,
                        })
                        if delivery is not None:
                            ext, file_size = delivery
                        elif qualities:
                            # 声明档位均不可用时，不用 SQ/HR 标记重新推断格式。
                            ext, file_size = "", 0
                        else:
                            # 详情没有档位对象（旧形态）：退回「有无损即 flac」，大小未知
                            ext = "flac" if (data.get("sq") or data.get("hr")) else "mp3"
                            file_size = 0

                        lyric_text = ""
                        if include_lyric:
                            try:
                                lr = await netease_client.get(f"/api/v1/song/{song_id}/lyric", timeout=10.0)
                                if lr.status_code == 200:
                                    l_res = lr.json()
                                    if isinstance(l_res, dict) and l_res.get("ok") is not False:
                                        l_data = l_res.get("data")
                                        if isinstance(l_data, dict):
                                            lyric_text = str(l_data.get("lyric") or "").strip()
                            except Exception as l_err:
                                logger.warning("netease lyric fetch in _online_info failed for %s: %s", guid, l_err)

                        return {
                            "id": f"netease:{song_id}",
                            "source": "netease",
                            "title": name,
                            "artist": artist,
                            "album": album_name,
                            "cover_url": cover_url,
                            "duration_s": duration_s,
                            "ext": ext,
                            "file_size": file_size,
                            "lyric": lyric_text,
                        }
        except Exception as e:
            logger.warning("musicbox /info failed for %s: %s", guid, e)
        return None

    if src == "lx":
        lx_client = get_lx_client(request.app)
        song_id = song_id_from_online_guid(guid)
        try:
            r = await lx_client.get("/api/v1/track/info", params={"id": song_id}, timeout=10.0)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict):
                        lyric_text = str(inner.get("lyric") or "").strip()
                        if not lyric_text and include_lyric:
                            try:
                                lr = await lx_client.get(
                                    "/api/v1/track/lyric", params={"id": song_id}, timeout=10.0
                                )
                                if lr.status_code == 200:
                                    l_res = lr.json()
                                    if isinstance(l_res, dict) and l_res.get("ok") is not False:
                                        lyric_text = str((l_res.get("data") or {}).get("lyric") or "").strip()
                            except Exception as l_err:
                                logger.warning("lxmusic lyric fetch failed for %s: %s", guid, l_err)
                        info = {
                            "id": song_id,
                            "source": "lx",
                            "lx_source": str(inner.get("lx_source") or ""),
                            "title": str(inner.get("title") or ""),
                            "artist": str(inner.get("artist") or ""),
                            "album": str(inner.get("album") or ""),
                            "cover_url": str(inner.get("cover_url") or ""),
                            "duration_s": float(inner.get("duration_s") or 0),
                            "ext": str(inner.get("ext") or "mp3") or "mp3",
                            "file_size": int(inner.get("file_size") or 0),
                            "lyric": lyric_text,
                        }
                        # issue #49：lxmusic 反查全冷返回"未知曲目"时用下发 LRU 兜底，
                        # 播放中详情与边听边存落盘不再以未知命名
                        info_title = str(info.get("title") or "").strip()
                        if not info_title or info_title in _ONLINE_META_UNKNOWN_TITLES:
                            meta = _online_meta_get(guid)
                            if meta:
                                info["title"] = meta["title"] or info_title
                                for k in ("artist", "album"):
                                    if not str(info.get(k) or "").strip() and meta.get(k):
                                        info[k] = meta[k]
                                if not str(info.get("cover_url") or "").strip() and meta.get("cover_url"):
                                    info["cover_url"] = meta["cover_url"]
                        return info
        except Exception as e:
            logger.warning("lxmusic /info failed for %s: %s", guid, e)
        return None

    musicdl_client = get_musicdl_client(request.app)
    song_id = song_id_from_online_guid(guid)
    try:
        r = await musicdl_client.get("/info", params={"id": song_id}, timeout=10.0)
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict) and data.get("ok") is not False:
                return data
    except Exception as e:
        logger.warning("musicdl /info failed for %s: %s", guid, e)
    return None


@app.get("/music/api/v1/lyric/list")
@app.get("/music/api/v1/lyric/list/{subpath:path}")
async def lyric_list(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    lyric_text = await resolve_online_lyric(request, guid)
    return JSONResponse(content=disguise_client_json(build_lyric_list_payload(guid, lyric_text)))


@app.get("/music/api/v1/track/lyrics")
@app.get("/music/api/v1/track/lyrics/{subpath:path}")
@app.get("/music/api/v1/detail/lyrics/{subpath:path}")
async def track_lyrics(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    lyric_text = await resolve_online_lyric(request, guid)
    if lyric_text:
        res = {"code": 0, "msg": "ok", "data": {"guid": guid, "lyric": lyric_text}}
        set_by_path(res, CONF["lyric_field"], lyric_text)
        return JSONResponse(content=disguise_client_json(res))
    return empty_ok()


@app.get("/music/api/v1/track/metadata")
@app.get("/music/api/v1/track/metadata/{subpath:path}")
@app.get("/music/api/v1/track/audio-info")
async def track_metadata(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    # 本地命中：直接用本地音频规格（格式/大小/时长），跳过网易直链预取与在线详情请求
    local = await resolve_local_play(request, guid)
    if local is None:
        cached = find_cache_file(guid, playback=True)
        if cached:
            def cached_match():
                try:
                    stat = os.stat(cached)
                    with open(cached, "rb") as fp:
                        ext = _sniff_audio_ext(fp.read(64))
                    return {"path": cached, "size": stat.st_size, "mtime": stat.st_mtime,
                            "ext": ext or os.path.splitext(cached)[1].lstrip(".")}
                except OSError:
                    return None
            match = await asyncio.to_thread(cached_match)
            if match:
                spec = await localmatch.probe_audio_async(match)
                if spec:
                    local = {**match, **spec,
                             "meta": _online_meta_for_request(request, guid) or {}}
    if local is not None:
        meta = local.get("meta") or {}
        data = {
            "title": str(meta.get("title") or ""),
            "artist": str(meta.get("artist") or ""),
            "album": str(meta.get("album") or local.get("album") or ""),
            "duration_s": float(local.get("duration_s") or 0),
            "ext": str(local.get("ext") or "mp3"),
            "file_size": int(local.get("size") or 0),
            "cover_url": str(meta.get("cover_url") or ""),
            "audio_spec": local.get("audio_spec") or {},
        }
    elif source_from_online_guid(guid) in ("netease", "lx"):
        data = _online_meta_for_request(request, guid)
        async def tags():
            if data and data.get("duration_s"):
                return data
            return await _online_info(request, guid, include_lyric=False) or data

        async def media():
            if not _source_enabled(guid):
                return None
            binding = _DIRECT_TARGET_BINDINGS.get(_direct_scope(request), guid)
            provider = source_from_online_guid(guid)
            if (binding and CONF.get(_DIRECT_PLAY_CONF_KEYS[provider])
                    and binding.generation == _DIRECT_PLAY_GENERATIONS[provider]):
                return {"ext": binding.target.ext, "file_size": binding.target.file_size}
            if source_from_online_guid(guid) == "netease":
                song_id = song_id_from_online_guid(guid).split(":")[-1]
                max_q = "exhigh" if _lossless_is_blacklisted(guid) else None
                url = await resolve_netease_url(get_netease_client(request.app), song_id, max_quality=max_q)
                return _netease_pin_media(song_id) if url else None
            max_q = "high" if _lossless_is_blacklisted(guid) else None
            return await resolve_lx_url_shared(get_lx_client(request.app),
                song_id_from_online_guid(guid), meta=data, max_quality=max_q)

        tag_info, selected = await asyncio.gather(tags(), media())
        data = _selected_media_metadata(tag_info, selected)
    else:
        data = await _online_info(request, guid)
    data = data or stub_online_info(guid)
    cached_lyric = read_lyric_cache(guid)
    if cached_lyric:
        data = {**data, "lyric": cached_lyric}
    elif data.get("lyric"):
        await asyncio.to_thread(write_lyric_cache,
            guid,
            str(data.get("lyric") or ""),
            title=str(data.get("title") or ""),
            artist=str(data.get("artist") or ""),
        )
    payload = build_metadata_payload(guid, data)
    if guid in await _online_favorite_set(request):
        if isinstance(payload.get("data"), dict):
            payload["data"]["isFavorite"] = True
            if isinstance(payload["data"].get("track"), dict):
                payload["data"]["track"]["isFavorite"] = True
    return JSONResponse(content=disguise_client_json(payload))


# === 封面兜底链：cover_url 302 → 源 CDN 直构（kw rid / qq albummid）→
# 网易 cloudsearch 补全 → 本地缓存文件内嵌图 → 本地占位图池。
# 在线曲目封面永不 404（空封面是客户端裂图的主要来源）。 ===
_COVER_CDN_CACHE: dict[str, tuple[str, float]] = {}
_COVER_CDN_TTL_S = 7 * 86400.0
_KW_TEXT_COVER_HOST = dailyrec.KW_TEXT_COVER_HOST
_PLACEHOLDER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "covers")
_PLACEHOLDER_COUNT = 6
_PLACEHOLDER_CACHE: dict[str, bytes] = {}
# 1x1 灰点：占位图文件意外缺失时的最终兜底，保证响应仍是合法图片
_TINY_GRAY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\xf0\x1f\x00\x05\x05\x02\x00_\xc8\xe7A\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _cover_cache_get(key: str) -> str:
    hit = _COVER_CDN_CACHE.get(key)
    if hit and time.time() - hit[1] < _COVER_CDN_TTL_S:
        return hit[0]
    _COVER_CDN_CACHE.pop(key, None)
    return ""


def _cover_cache_put(key: str, url: str) -> None:
    if len(_COVER_CDN_CACHE) > 2000:
        _COVER_CDN_CACHE.clear()
    _COVER_CDN_CACHE[key] = (url, time.time())


def _kw_rid_from_guid(guid: str) -> str:
    """酷我 rid：lx 平台 online:lx:kw:<rid>；musicdl online:kuwo:<rid>。"""
    parts = (guid or "").split(":")
    if len(parts) >= 4 and parts[1] == "lx" and parts[2] == "kw":
        return parts[3]
    if len(parts) == 3 and parts[1] in ("kw", "kuwo"):
        return parts[2]
    return ""


def _cover_cdn_client() -> httpx.AsyncClient:
    # 直构 CDN 探测用独立短超时客户端；transport 仅供测试注入 MockTransport
    kwargs: dict = {"timeout": 5.0, "follow_redirects": True}
    if _COVER_CDN_TRANSPORT is not None:
        kwargs["transport"] = _COVER_CDN_TRANSPORT
    return httpx.AsyncClient(**kwargs)


_COVER_CDN_TRANSPORT: "httpx.AsyncBaseTransport | None" = None


async def _kw_cover_by_rid(rid: str) -> str:
    """酷我 artistpicserver 按 rid 取真图（接口返回文本，需解析出图片地址）。"""
    rid = str(rid or "").strip()
    if not rid.isdigit():
        return ""
    cached = _cover_cache_get(f"kw:{rid}")
    if cached:
        return cached
    url = (
        "https://artistpicserver.kuwo.cn/pic?corp=kuwo&type=rid_pic"
        f"&pictype=500&size=500&rid={rid}"
    )
    try:
        async with _cover_cdn_client() as client:
            r = await client.get(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.kuwo.cn/"},
            )
        if r.status_code != 200:
            return ""
        m = re.search(r"https?://[^\s'\"<>]+?\.(?:jpg|jpeg|png|webp)", r.text, re.IGNORECASE)
        if not m:
            return ""
        real = m.group(0)
    except Exception as e:
        logger.debug("kw artistpic resolve failed for rid=%s: %s", rid, e)
        return ""
    _cover_cache_put(f"kw:{rid}", real)
    return real


def _qq_cover_by_albummid(albummid: "str | None") -> str:
    mid = re.sub(r"[^0-9A-Za-z]", "", str(albummid or ""))
    if len(mid) < 8:
        return ""
    return f"https://y.gtimg.cn/music/photo_new/T002R800x800M000{mid}.jpg?max_age=2592000"


async def _enrich_cover_via_netease(request: Request, guid: str, data: dict) -> str:
    """musicdl/lx 空封面 → 网易 cloudsearch 同名曲补全（FNMUSIC_COVER_ENRICH=1）。"""
    if not CONF.get("cover_enrich", True):
        return ""
    title = str((data or {}).get("title") or "").strip()
    if not title:
        return ""
    artist = str((data or {}).get("artist") or "").strip()
    key = f"wy:{title.casefold()}|{artist.casefold()}"
    cached = _cover_cache_get(key)
    if cached:
        return cached
    netease_client = get_netease_client(request.app)
    musicbox_client = netease_client
    keyword = " ".join(x for x in (artist, title) if x)
    target = ""
    try:
        r = await netease_client.get(
            "/api/v1/search",
            params={"keyword": keyword, "limit": 5, "type": "song"},
            timeout=8.0,
        )
        if r.status_code != 200:
            return ""
        payload = r.json()
        raw = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(raw, list):
            return ""
        title_l = title.casefold()
        artist_l = artist.casefold()
        for it in raw:
            if not isinstance(it, dict):
                continue
            it_title = str(it.get("song_name") or it.get("title") or "")
            if it_title.casefold() != title_l:
                continue
            it_artist = str(it.get("artist") or "")
            if artist_l and artist_l not in it_artist.casefold() and it_artist.casefold() not in artist_l:
                continue
            sid = str(it.get("song_id") or it.get("id") or "")
            if not sid:
                continue
            d = await netease_client.get("/api/v1/songs/detail", params={"ids": sid}, timeout=8.0)
            if d.status_code == 200:
                dj = d.json()
                dl = dj.get("data") if isinstance(dj, dict) else None
                first = dl[0] if isinstance(dl, list) and dl and isinstance(dl[0], dict) else {}
                target = str(first.get("album_pic_url") or "")
            break
    except Exception as e:
        logger.debug("cover enrich via netease failed for %s: %s", guid, e)
        return ""
    if target:
        _cover_cache_put(key, target)
    return target


def _embedded_cover_bytes(guid: str) -> "tuple[bytes, str] | None":
    """本地边听边存缓存文件的内嵌专辑图（mutagen 读 ID3/FLAC/MP4 封面）。"""
    path = find_cache_file(guid)
    if not path:
        return None
    try:
        from mutagen import File as MutagenFile

        mf = MutagenFile(path)
        tags = getattr(mf, "tags", None)
        if tags is None:
            return None
        pics: list = []
        if hasattr(tags, "pictures"):  # FLAC/APE
            pics = list(tags.pictures or [])
        elif hasattr(tags, "getall"):  # ID3
            pics = list(tags.getall("APIC") or [])
        elif hasattr(tags, "get"):
            covr = tags.get("covr")  # MP4
            pics = list(covr) if covr else []
        for pic in pics:
            data = getattr(pic, "data", None)
            if not data:
                continue
            mime = str(getattr(pic, "mime", "") or "")
            if "/" not in mime:
                mime = "image/jpeg"
            return bytes(data), mime
    except Exception as e:
        logger.debug("embedded cover extract failed for %s: %s", guid, e)
    return None


def _placeholder_cover_response(guid: str) -> Response:
    """占位图池确定性选取（guid 哈希），客户端缓存 1 天。"""
    digest = hashlib.sha256(str(guid or "").encode()).hexdigest()
    name = f"placeholder-{int(digest[:8], 16) % _PLACEHOLDER_COUNT}.png"
    content = _PLACEHOLDER_CACHE.get(name)
    if content is None:
        try:
            with open(os.path.join(_PLACEHOLDER_DIR, name), "rb") as f:
                content = f.read()
            _PLACEHOLDER_CACHE[name] = content
        except OSError:
            logger.warning("占位图缺失: %s", os.path.join(_PLACEHOLDER_DIR, name))
            content = _TINY_GRAY_PNG
    # no-store：占位图是"这次没取到"的兜底而非稳定内容，必须不被客户端磁盘
    # 缓存粘住——升级/自愈后 App 重新拉取才能立即换上真封面（issue #48）
    return Response(
        content=content,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


_OFFICIAL_COVER_ROOT_CACHE: str | None = None
_OFFICIAL_COVER_MIME_CACHE: dict[str, str] = {}


def _official_cover_root() -> str | None:
    """获取飞牛官方封面根目录。优先读取配置/环境变量，否则自动探测 /vol*/@appmeta 目录。"""
    configured = (os.environ.get("FNMUSIC_COVER_DIR") or CONF.get("cover_dir") or "").strip()
    if configured:
        if os.path.isdir(configured):
            return configured
        return None
    global _OFFICIAL_COVER_ROOT_CACHE
    if _OFFICIAL_COVER_ROOT_CACHE and os.path.isdir(_OFFICIAL_COVER_ROOT_CACHE):
        return _OFFICIAL_COVER_ROOT_CACHE
    candidates = sorted(glob.glob("/vol*/@appmeta/trim.music/cover"))
    candidates.extend([
        "/usr/local/apps/@appmeta/trim.music/cover",
        "/usr/local/apps/@appdata/trim.music/cover",
    ])
    for cand in candidates:
        if os.path.isdir(cand):
            _OFFICIAL_COVER_ROOT_CACHE = cand
            return cand
    return None


def _official_cover_file_response(cover_id: str, size: str | None = None) -> Response | None:
    """按官方封面资源 guid 直读官方封面文件。
    官方 coverId 格式多为 track_<32hex> 或裸 <32hex>（资源 guid 即 track.cover_guid）。
    若存在对应文件直接返回 FileResponse，支持根据 size 参数优先返回缩略图。
    """
    raw_id = str(cover_id or "").strip()
    for prefix in ("track_", "album_", "artist_", "playlist_"):
        if raw_id.startswith(prefix):
            raw_id = raw_id[len(prefix):]
            break
    if not re.fullmatch(r"[0-9a-f]{32}", raw_id, re.IGNORECASE):
        return None
    gid = raw_id.lower()
    root = _official_cover_root()
    if not root:
        return None

    size_str = str(size or "").strip()
    candidate_names: list[str] = []
    if size_str.isdigit():
        candidate_names.append(f"{gid}_w{size_str}.jpg")
    candidate_names.append(gid)

    for sub in ("track", "album", "artist", "playlist"):
        for fname in candidate_names:
            fpath = os.path.join(root, sub, gid[:2], fname)
            if os.path.isfile(fpath):
                mime = _OFFICIAL_COVER_MIME_CACHE.get(fname)
                if not mime:
                    try:
                        with open(fpath, "rb") as f:
                            head = f.read(16)
                        mime = _sniff_image_mime(head) or "image/jpeg"
                        if len(_OFFICIAL_COVER_MIME_CACHE) > 4096:
                            _OFFICIAL_COVER_MIME_CACHE.clear()
                        _OFFICIAL_COVER_MIME_CACHE[fname] = mime
                    except OSError:
                        mime = "image/jpeg"
                return FileResponse(
                    fpath,
                    media_type=mime,
                    headers={
                        "Cache-Control": "public, max-age=86400",
                        "ETag": f'"{gid}"',
                    },
                )
    return None


async def _online_cover_delivery(cover: str, guid: str = "") -> Response | None:
    """在线封面出口（issue #48）：官方手机 App 不跟随跨域 302，默认代理同源
    直出图片字节；FNMUSIC_COVER_MODE=redirect 保留旧 302 行为。直出失败
    返回 None，调用方继续既有回退链（不劣于原 302 外链在 App 上的表现）。
    成功出图时把 guid→直链 记入映射（内存+磁盘），info 抖动时已成功封面不塌。"""
    cover = str(cover or "").strip()
    if not cover or _KW_TEXT_COVER_HOST in cover:
        return None
    if str(CONF.get("cover_mode") or "proxy").lower() == "redirect":
        if guid:
            _cover_guid_url_remember(guid, cover)
        return RedirectResponse(cover, status_code=302)
    started = time.monotonic()
    resp = await _proxied_cover_response(cover)
    if resp is not None and guid:
        await asyncio.to_thread(_cover_guid_url_persist, guid, cover)
        # 诊断：单张封面直出耗时达到 1.5 秒记一条（同一图片主机 10 分钟一条），
        # 用来区分“取图慢”和“取不到”。
        elapsed_ms = int((time.monotonic() - started) * 1000)
        host = _cover_host(cover)
        if elapsed_ms >= _COVER_FETCH_SLOW_MS and _diag_due(f"cover_slow:{host}"):
            fn_diag(logger, "cover_fetch_slow", host=host or "-", ms=elapsed_ms)
    return resp


_COVER_UNRESOLVED_SEEN: set[str] = set()

# 裸曲目 guid → 专辑封面资源引用的归位缓存（issue #138 后续：无内嵌图曲目的
# 封面引用被构建器回落成曲目自身 guid，官方封面按类型前缀定位资源，裸 id
# 直读与透传都无法命中；官方口径是引用专辑的封面资源）。
# 两级来源：① 同专辑任一有内嵌图曲目的 cover_guid（快速路径，无网络）；
# ② 官方 album/detail 的专辑 coverId——飞牛对已知专辑会下发在线元数据封面，
# 专辑内可能没有任何曲目带 cover_guid，此时只有官方自己知道封面资源 guid。
_ALBUM_COVER_HEAL_TTL_S = 600.0
_ALBUM_COVER_HEAL_MAX = 4096
_ALBUM_COVER_HEAL_CACHE: "OrderedDict[str, tuple[float, str]]" = OrderedDict()


async def _album_cover_heal_ref(request: Request, value: str) -> str:
    """裸曲目 guid → 专辑封面资源引用（album_ 前缀）；其余形态或查不到返回 ""。

    只处理裸 32hex：带类型前缀（track_/album_/...）的引用与在线伪装 id 各有
    归属，不在此列。先只读官方库取同专辑有内嵌图曲目的 cover_guid（无网络）；
    专辑内无任何曲目封面时，经官方 /album/detail 取专辑 coverId（官方对已知
    专辑下发在线元数据封面，仅官方侧可解析其资源 guid）。结果带 TTL 缓存
    （命中与未命中都缓存，避免重复扫描与请求），全专辑无封面返回 ""
    （维持原有占位行为，不臆造引用）。
    """
    raw = str(value or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", raw, re.IGNORECASE):
        return ""
    key = raw.lower()
    now = time.monotonic()
    cached = _ALBUM_COVER_HEAL_CACHE.get(key)
    if cached is not None:
        if cached[0] > now:
            return cached[1]
        _ALBUM_COVER_HEAL_CACHE.pop(key, None)
    path = str(CONF.get("music_db") or dailyrec.music_db_path())
    if not path:
        return ""
    row = None
    try:
        from . import musicdb
    except ImportError:
        import musicdb
    try:
        with musicdb.privileged_read():
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as con:
                row = con.execute(
                    """
                    SELECT al.guid,
                           (SELECT s.cover_guid
                              FROM track s
                             WHERE s.album_id = t.album_id
                               AND s.cover_guid IS NOT NULL AND s.cover_guid != ''
                               AND s.is_admin_deleted = 0 AND s.is_audio_file_deleted = 0
                             LIMIT 1) AS sibling_cover
                      FROM track t
                      LEFT JOIN album al ON al.id = t.album_id
                     WHERE t.guid = ? COLLATE NOCASE
                       AND t.is_admin_deleted = 0 AND t.is_audio_file_deleted = 0
                     LIMIT 1
                    """, (raw,)).fetchone()
    except Exception as exc:
        logger.debug("album cover heal query failed: %s", type(exc).__name__)
        return ""
    album_guid = ""
    cover_guid = ""
    if row:
        album_guid = str(row[0] or "").strip()
        cover_guid = str(row[1] or "").strip()
    ref = f"album_{cover_guid}" if cover_guid else ""
    if not ref and album_guid:
        # 专辑内无任何曲目封面：官方 album/detail 兜底（在线元数据封面只有
        # 官方能解析）。失败返回 "" 维持原行为，不缓存网络错误（瞬时抖动
        # 不应被固化）。
        ref = await _official_album_cover_ref(request, album_guid)
        if not ref:
            return ""
    if len(_ALBUM_COVER_HEAL_CACHE) >= _ALBUM_COVER_HEAL_MAX:
        expired = [k for k, (exp, _) in _ALBUM_COVER_HEAL_CACHE.items() if exp <= now]
        for k in expired:
            _ALBUM_COVER_HEAL_CACHE.pop(k, None)
        while len(_ALBUM_COVER_HEAL_CACHE) >= _ALBUM_COVER_HEAL_MAX:
            _ALBUM_COVER_HEAL_CACHE.popitem(last=False)
    _ALBUM_COVER_HEAL_CACHE[key] = (now + _ALBUM_COVER_HEAL_TTL_S, ref)
    return ref


async def _official_album_cover_ref(request: Request, album_guid: str) -> str:
    """官方 /album/detail 的专辑 coverId（album_ 形态）；失败返回 ""。"""
    try:
        async with asyncio.timeout(5.0):
            fetched = await get_upstream_client(request.app).get(
                "/music/api/v1/album/detail",
                params={"guid": album_guid},
                headers=copy_incoming_headers(request),
            )
        if fetched.status_code != 200:
            return ""
        payload = fetched.json()
        if not isinstance(payload, dict) or payload.get("code") != 0:
            return ""
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("coverId"), str):
            return ""
        ref = data["coverId"].strip()
        return ref if re.fullmatch(r"album_[0-9a-fA-F]{32}", ref) else ""
    except (TimeoutError, httpx.HTTPError, ValueError):
        return ""


async def _public_playlist_cover_url(request: Request, guid: str, entry: "dict | None") -> str:
    """公共歌单的封面直链：摘要自带的优先；洛雪榜单摘要不带封面，现场解析。"""
    own = pubpl.cover_url_for(guid)
    if own:
        return own
    if not pubpl.is_lx_chart(entry):
        return ""
    resolved = await pubpl.resolve_chart_cover(request.app.state, guid, entry)
    if not resolved and _diag_due(f"chart_cover_unresolved:{guid}"):
        fn_diag(logger, "chart_cover_unresolved", guid=guid,
                tracks=len(pubpl.cached_tracks(guid) or []))
    return resolved


# 歌单封面候选取图的总预算与错峰间隔：首个候选立即开始；它迟迟不出结果时每隔
# 1.5 秒再启动下一个候选（最多 3 个），谁先取到图谁胜出，其余任务立即取消。
_PLAYLIST_COVER_DEADLINE_S = 5.0
_PLAYLIST_COVER_HEDGE_S = 1.5


async def _playlist_cover_candidate(request: Request, kind: str, value: str) -> "tuple[Response | None, str]":
    """尝试一个歌单封面候选，返回 (响应, 胜出的封面直链)；失败返回 (None, "")。

    kind="url"：代理下载封面图。kind="local"：官方本地封面文件；找不到时先归位到
    专辑封面资源，仍找不到再透传官方封面接口。
    """
    try:
        if kind == "url":
            response = await _proxied_cover_response(value)
            return response, (value if response is not None else "")
        size = request.query_params.get("size")
        response = _official_cover_file_response(value, size)
        if response is None:
            # 裸曲目 guid（无内嵌图回落形态）：归位到专辑封面资源再试。
            # 归位成功后续透传官方也用带前缀引用（官方按前缀定位资源）。
            healed = await _album_cover_heal_ref(request, value)
            if healed:
                value = healed
                response = _official_cover_file_response(value, size)
        if response is None:
            params = {"coverId": value}
            if size:
                params["size"] = size
            fetched = await get_upstream_client(request.app).get(
                "/music/api/v1/static/cover", params=params,
                headers=copy_incoming_headers(request),
            )
            mime = _sniff_image_mime(fetched.content)
            if fetched.status_code == 200 and mime:
                response = Response(content=fetched.content, media_type=mime)
        return response, ""
    except Exception as exc:  # noqa: BLE001
        # 单个候选失败不影响其他候选，由竞速循环继续尝试下一个。
        logger.debug("playlist cover candidate failed (%s): %s", kind, type(exc).__name__)
        return None, ""


async def _race_playlist_cover_candidates(request: Request, candidates: list) -> "tuple[Response | None, str, int]":
    """错峰竞速取歌单封面，返回 (响应, 胜出的封面直链, 已启动的候选数)。

    首个候选立即开始；它 1.5 秒内没有结果就再启动下一个；总预算 5 秒。先取到图
    的候选胜出，其余任务立即取消。全部失败返回 (None, "", 已启动的候选数)。
    """
    started = time.monotonic()
    pending: set[asyncio.Task] = set()
    next_index = 0
    last_start = started
    try:
        while True:
            now = time.monotonic()
            remaining = _PLAYLIST_COVER_DEADLINE_S - (now - started)
            if remaining <= 0:
                return None, "", next_index
            # 没有在途候选（首个，或上一个已快速失败）立即启动下一个；
            # 在途候选超过错峰间隔仍无结果时，并行再启动一个。
            due = not pending or (now - last_start >= _PLAYLIST_COVER_HEDGE_S)
            if next_index < len(candidates) and due:
                kind, value = candidates[next_index]
                pending.add(asyncio.create_task(_playlist_cover_candidate(request, kind, value)))
                next_index += 1
                last_start = time.monotonic()
                continue
            if not pending:
                return None, "", next_index
            if next_index < len(candidates):
                wait_s = min(remaining, _PLAYLIST_COVER_HEDGE_S - (now - last_start))
            else:
                wait_s = remaining
            done, pending = await asyncio.wait(
                pending, timeout=max(wait_s, 0.0), return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                response, winner = task.result()
                if response is not None:
                    return response, winner, next_index
    finally:
        # 已有胜出者、总预算用完或请求被取消：取消其余在途候选。
        for task in pending:
            task.cancel()


async def _playlist_cover_response(request: Request, guid: str, tracks: list,
                                   cover_url: str = "") -> Response:
    started = time.monotonic()
    candidates = []
    seen = set()
    for track in ([{"cover_url": cover_url}] if cover_url else []) + list(tracks):
        track_guid = str(track.get("guid") or "")
        url = _cover_guid_url_lookup(track_guid) or _cover_url_of(track)
        cover_id = str(track.get("coverId") or "")
        if url and _KW_TEXT_COVER_HOST not in url:
            key = ("url", url)
        elif cover_id and not is_online_guid(cover_id):
            key = ("local", cover_id)
        else:
            continue
        if key not in seen:
            seen.add(key)
            candidates.append(key)
        if len(candidates) == 3:
            break
    response, winner, started_count = await _race_playlist_cover_candidates(request, candidates)
    if response is not None:
        # 公共歌单：胜出的封面直链留存下来，下次不必再从曲目缓存里找。
        if winner and pubpl.is_public_playlist_guid(guid):
            pubpl.remember_cover_url(guid, winner)
        if _diag_due(f"playlist_cover_ok:{guid}"):
            # host=local 表示取到的是官方本地封面文件，不是网络图片。
            fn_diag(logger, "playlist_cover_result", guid=guid, result="ok",
                    host=_cover_host(winner) or "local",
                    ms=int((time.monotonic() - started) * 1000), tried=started_count)
        return response
    # 占位图诊断按歌单每 10 分钟重记一次：同一歌单反复落占位图时能看到最新一次的
    # 候选数量与耗时，而不是进程生命周期内只出现一次。
    if _diag_due(f"playlist_cover_placeholder:{guid}"):
        fn_diag(logger, "playlist_cover_placeholder", guid=guid, candidates=len(candidates),
                own_cover=bool(cover_url), tracks=len(tracks),
                ms=int((time.monotonic() - started) * 1000))
    return _placeholder_cover_response(guid)


def _public_playlist_allowed(user_guid: str, entry: dict | None) -> bool:
    """已订阅歌单保持原口径；搜索发现的歌单只对当前用户、且来源仍启用时放行。"""
    if not entry:
        return False
    if pubpl.selection_allows(CONF, user_guid, entry):
        return True
    return playlistsearch.discovery_allows(user_guid, entry, CONF)


@app.api_route("/music/api/v1/static/cover", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/static/cover/{subpath:path}", methods=["GET", "HEAD"])
async def static_cover(request: Request, subpath: str = ""):
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if guid and not is_online_guid(guid):
        normalized = re.sub(r"\.(jpg|jpeg|png|webp|gif)$", "", guid, flags=re.IGNORECASE)
        normalized = re.sub(r"_w\d+$", "", normalized)
        guid = resolve_real_guid(normalized)
    if not guid and subpath.startswith("online:"):
        guid = subpath
    if not guid and subpath:
        cand = subpath.strip("/").split("/")[-1]
        # 客户端可能按真实文件形态请求封面（<id>.jpg / <id>_w120.jpg）：
        # 剥掉扩展名与缩略图变体尾缀再反解（仅此处局部剥离）
        cand = re.sub(r"\.(jpg|jpeg|png|webp|gif)$", "", cand, flags=re.IGNORECASE)
        cand = re.sub(r"_w\d+$", "", cand)
        if cand:
            guid = resolve_real_guid(cand)
    playlist_kind = dailyrec.online_playlist_kind(guid)
    if playlist_kind:
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        if not _recommend_request_owned(user_guid, playlist_kind, guid):
            return Response(status_code=404, headers={"Cache-Control": "private, no-store"})
        if playlist_kind == "liked":
            cached = await _load_requested_playlist_bundle(request, user_guid, playlist_kind, guid)
        else:
            cached = dailyrec.load_daily_cache(user_guid, dailyrec.today_key(), playlist_kind)
        # issue #138：历史缓存里的裸封面引用先归一（副本），候选封面才是官方形态
        tracks = dailyrec.normalize_recommend_local_covers((cached or {}).get("tracks") or [])
        response = await _playlist_cover_response(request, guid, tracks)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    if pubpl.is_public_playlist_guid(guid):
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        entry = pubpl.entry_from_guid(guid)
        if not _public_playlist_allowed(user_guid, entry):
            return Response(status_code=404, headers={"Cache-Control": "private, no-store"})
        response = await _playlist_cover_response(
            request, guid, pubpl.cached_tracks(guid) or [],
            await _public_playlist_cover_url(request, guid, entry))
        response.headers["Cache-Control"] = "private, no-store"
        return response
    # 网易账号歌单封面：登记的封面直链同源直出（兼容重启后反查表未重建的裸假 id）
    nm_pl_id = nmpl.playlist_id_from_cover_request(guid, request.query_params.get("coverId") or subpath)
    if nm_pl_id:
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            auth_resp.headers["Cache-Control"] = "private, no-store"
            return auth_resp
        if not is_authed or not _netease_account_playlist_allowed(user_guid):
            return Response(status_code=404, headers={"Cache-Control": "private, no-store"})
        response = await _playlist_cover_response(
            request, guid, nmpl.cached_tracks(nm_pl_id) or [], nmpl.cover_url_for(nm_pl_id))
        response.headers["Cache-Control"] = "private, no-store"
        return response
    if not is_online_guid(guid):
        local_resp = _official_cover_file_response(guid, size=request.query_params.get("size"))
        if local_resp is not None:
            return local_resp
        # 裸曲目 guid（无内嵌图回落形态）：归位到专辑封面资源。官方封面按
        # 类型前缀定位资源，裸 id 直读未命中后透传官方必失败；同专辑任一有
        # 内嵌图曲目的封面资源才是官方口径的正确引用。
        healed_ref = await _album_cover_heal_ref(request, guid)
        if healed_ref:
            size = request.query_params.get("size")
            healed_resp = _official_cover_file_response(healed_ref, size)
            if healed_resp is not None:
                return healed_resp
            try:
                params = {"coverId": healed_ref}
                if size:
                    params["size"] = size
                fetched = await get_upstream_client(request.app).get(
                    "/music/api/v1/static/cover", params=params,
                    headers=copy_incoming_headers(request),
                )
                mime = _sniff_image_mime(fetched.content)
                if fetched.status_code == 200 and mime:
                    return Response(content=fetched.content, media_type=mime)
            except (TimeoutError, httpx.HTTPError):
                pass
        # 32hex 且不在伪装反查表、官方封面文件也未命中：伪装 id 反解失败取证
        # （典型：代理重启后反查表未热身，App 持有的 coverId 查不到在线曲目）
        raw = str(guid or "")
        stripped = raw[6:] if raw.startswith("track_") else raw
        if (re.fullmatch(r"[0-9a-f]{32}", stripped, re.IGNORECASE)
                and resolve_real_guid(raw) == raw and stripped not in _COVER_UNRESOLVED_SEEN):
            _COVER_UNRESOLVED_SEEN.add(stripped)
            if len(_COVER_UNRESOLVED_SEEN) > 4096:
                _COVER_UNRESOLVED_SEEN.clear()
            ua = re.sub(r"\s+", " ", request.headers.get("user-agent") or "-")[:30]
            fn_diag(logger, "cover_id_unresolved", raw=raw[:48], ua=ua)
        return await forward_to_upstream(request, get_upstream_client(request.app))

    # 在线歌手锚点 guid（issue #141）：登记封面直链同源直出；缺失时先补详情再重试
    artist_entry = artist_entry_from_real_guid(guid)
    if artist_entry is not None:
        cover = str(artist_entry.get("cover_url") or "")
        if not cover and not artist_entry.get("pending"):
            await _native_artist_payload(artist_entry)
            refreshed = artist_entry_from_real_guid(guid)
            cover = str((refreshed or {}).get("cover_url") or "")
        if cover and _KW_TEXT_COVER_HOST not in cover:
            response = await _online_cover_delivery(cover, guid)
            if response is not None:
                return response
        return _placeholder_cover_response(guid)

    # 专辑锚点 guid（/search/album 在线专辑的 coverId）：登记时存了封面直链，同源直出
    album_entry = album_entry_from_real_guid(guid)
    if album_entry is not None:
        item = album_entry.get("item") if isinstance(album_entry.get("item"), dict) else {}
        cover = str(item.get("cover_url") or "")
        if cover and _KW_TEXT_COVER_HOST not in cover:
            resp = await _online_cover_delivery(cover, guid)
            if resp is not None:
                return resp
        # 登记封面缺失（如网易锚点行本就不带封面字段）不再直接占位：借登记的
        # 所属曲目走在线信息兜底（netease 由 al.picUrl 出链），再试直构，最后占位
        track_guid = str(album_entry.get("track_guid") or "")
        mapped = _cover_guid_url_lookup(track_guid) or _cover_guid_url_lookup(guid)
        if not mapped and track_guid and _source_enabled(track_guid):
            data = await _online_info(request, track_guid, include_lyric=False)
            cover = str((data or {}).get("cover_url") or "")
        else:
            cover = mapped
        if cover and _KW_TEXT_COVER_HOST not in cover:
            resp = await _online_cover_delivery(cover, track_guid or guid)
            if resp is not None:
                return resp
        direct = ""
        kw_rid = _kw_rid_from_guid(track_guid or guid)
        if kw_rid:
            direct = await _kw_cover_by_rid(kw_rid)
        if not direct:
            direct = _qq_cover_by_albummid(str(item.get("albummid") or ""))
        if direct:
            resp = await _online_cover_delivery(direct, track_guid or guid)
            if resp is not None:
                return resp
        # issue #48 封面缺失：专辑锚点全链路未取到封面，留档各环节结果
        fn_diag(logger, "cover_miss_album_anchor", guid=guid, anchor_cover=bool(cover),
                kw=bool(kw_rid), qq=bool(item.get("albummid")))
        return _placeholder_cover_response(guid)

    # ⓪ 成功出图过的封面直链映射（info 抖动/风控窗口不塌，App 高频刷列表免查 info）
    mapped = _cover_guid_url_lookup(guid)
    if mapped and _KW_TEXT_COVER_HOST not in mapped:
        resp = await _online_cover_delivery(mapped, guid)
        if resp is not None:
            return resp

    snapshot = await asyncio.to_thread(_lookup_playlist_cache_track, guid)
    snapshot_cover = _cover_url_of(snapshot)
    if snapshot_cover:
        resp = await _online_cover_delivery(snapshot_cover, guid)
        if resp is not None:
            return resp

    data = await _online_info(request, guid, include_lyric=False)
    cover = str((data or {}).get("cover_url") or "")
    # ① 已知直链封面同源直出；酷我文本封面（artistpicserver 返回的是文本页）除外
    if cover and _KW_TEXT_COVER_HOST not in cover:
        resp = await _online_cover_delivery(cover, guid)
        if resp is not None:
            return resp

    # ② 按源+ID 直构 CDN：kw rid → artistpicserver 真图；qq albummid → gtimg
    direct = ""
    kw_rid = _kw_rid_from_guid(guid)
    if kw_rid:
        direct = await _kw_cover_by_rid(kw_rid)
    if not direct:
        direct = _qq_cover_by_albummid((data or {}).get("albummid"))
    if direct:
        resp = await _online_cover_delivery(direct, guid)
        if resp is not None:
            return resp

    # ③ 网易 cloudsearch 同名曲补全
    enriched = await _enrich_cover_via_netease(request, guid, data or {})
    if enriched:
        resp = await _online_cover_delivery(enriched, guid)
        if resp is not None:
            return resp

    # ④ 本地边听边存文件的内嵌专辑图
    embedded = _embedded_cover_bytes(guid)
    if embedded:
        art, mime = embedded
        return Response(content=art, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})

    # ⑤ 本地占位图池：在线曲目封面永不 404
    # issue #48 封面缺失：四级回退全部落空才走到占位图，留档各环节结果
    fn_diag(logger, "cover_miss", guid=guid, info=bool(data), cover_url=bool(cover),
            kw_qq=bool(direct), enrich=bool(enriched), embedded=bool(embedded))
    return _placeholder_cover_response(guid)


# === online favorites ===

_FAV_LOCK = asyncio.Lock()


def sanitize_user_guid(guid: str | None) -> str:
    """过滤文件名合法字符 [A-Za-z0-9-_]，非法字符替换为 _；为空则返回 'shared'。"""
    raw = str(guid or "").strip()
    safe = re.sub(r"[^A-Za-z0-9\-_]", "_", raw)
    return safe or "shared"


def user_fav_path(user_guid: str) -> str:
    fav_dir = CONF.get("fav_dir") or os.path.join(_HOME, "online_favorites")
    safe_name = sanitize_user_guid(user_guid)
    return os.path.join(fav_dir, f"{safe_name}.json")


def load_online_favorites(user_guid: str) -> list[dict]:
    path = user_fav_path(user_guid)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return data["items"]
            if isinstance(data, list):
                return data
    except Exception as e:
        logger.warning("Failed to load online favorites for %s from %s: %s", user_guid, path, e)
    return []


def save_online_favorites(user_guid: str, items: list[dict]) -> bool:
    path = user_fav_path(user_guid)
    parent = os.path.dirname(path) or "."
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part_path, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False, indent=2)
        os.replace(part_path, path)
        return True
    except Exception as e:
        logger.warning("Failed to save online favorites for %s to %s: %s", user_guid, path, e)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except Exception:
                pass
        return False


def official_track_template(official_list: list) -> dict | None:
    """取一条真实官方 track 作结构模板：App 端反序列化严格，在线条目字段集需与官方对齐。"""
    for item in official_list:
        if isinstance(item, dict):
            g = str(item.get("guid") or "")
            if g and not is_online_guid(g):
                return deepcopy(item)
    return None


def _snapshot_to_info(track: dict) -> dict:
    """把落盘的 track 对象（最终形状）还原成 build_online_track 的 info 输入形状。

    收藏/历史快照是最终 track 对象（artists 数组、duration 毫秒、audioSpec），
    重建时需映射回 artist/duration_s/ext；info 形状的历史快照字段已对齐则原样保留。
    """
    info = dict(track)
    artists = track.get("artists")
    if not info.get("artist") and isinstance(artists, list) and artists and isinstance(artists[0], dict):
        info["artist"] = artists[0].get("name") or ""
    album = track.get("album")
    if isinstance(album, dict):
        info["album"] = album.get("name") or ""
    if not info.get("duration_s") and track.get("duration"):
        try:
            info["duration_s"] = float(track["duration"]) / 1000.0
        except (TypeError, ValueError):
            pass
    spec = track.get("audioSpec")
    if isinstance(spec, dict):
        info.setdefault("ext", spec.get("format") or "mp3")
        info.setdefault("file_size", spec.get("size") or 0)
        if not info.get("cover_url"):
            info["cover_url"] = track.get("coverUrl") or track.get("cover_url") or ""
    return info


def build_favorite_track_obj(
    guid: str,
    info: dict | None = None,
    created_at: int | None = None,
    template: dict | None = None,
) -> dict:
    raw_info = dict(info or {})
    raw_info.setdefault("id", song_id_from_online_guid(guid))
    raw_info.setdefault("source", source_from_online_guid(guid))
    vo = build_online_track(raw_info)

    now = int(time.time())
    ts = created_at or now

    # App 端解析严格：artists 永不为空、album.name 永不为空，避免整列表被丢弃。
    # 官方习惯：artist.coverId 为 null（无独立歌手封面），不能填歌曲 guid。
    artist_name = vo.get("artist") or "未知艺术家"
    artists_list = [
        {
            "guid": f"{guid}:artist",
            "name": artist_name,
            "coverId": None,
            "createdAt": ts,
            "updatedAt": ts,
        }
    ]

    album_name = (
        vo.get("albumName")
        or (vo.get("album", {}).get("name") if isinstance(vo.get("album"), dict) else "")
        or "未知专辑"
    )
    # 官方 album 对象没有 artists 键；releaseDate/barcode 缺省为 null 而非 0/""
    album_obj = {
        "guid": f"{guid}:album",
        "name": album_name,
        "coverId": guid,
        "releaseDate": None,
        "barcode": None,
        "createdAt": ts,
        "updatedAt": ts,
    }

    audio_spec = vo.get("audioSpec") or {}

    obj = {
        "guid": guid,
        "title": vo.get("title") or "",
        "duration": vo.get("duration") or 0,
        "isFavorite": True,
        "isCue": False,
        "genres": [],
        "artists": artists_list,
        "album": album_obj,
        "audioSpec": audio_spec,
        "accessStatus": 0,
        "coverId": guid,
        "year": None,
        "discNo": None,
        "trackNo": None,
        "isrc": None,
        "createdAt": ts,
        "updatedAt": ts,
    }

    if isinstance(template, dict) and template:
        # 以官方真实条目为结构底版，再用在线字段全覆盖：本侧未构造的官方字段
        # 保留官方结构，避免 App 因缺字段整列表解析失败。
        merged = deepcopy(template)
        merged.update(obj)
        return merged
    return obj


async def _probe_upstream_auth(request: Request, client: httpx.AsyncClient) -> tuple[bool, str, Response | None]:
    """向上游探测用户是否已登录。复用当前请求 headers。
    返回 (is_authed, user_guid, error_response)。
    """
    headers = copy_incoming_headers(request)
    # 飞牛服务端校验 authx 与请求路径匹配，探测 /user/me 时需重签路径签名，避免复用原接口签名触发误判
    for header_key in list(headers.keys()):
        if header_key.lower() == "authx":
            headers[header_key] = authx_header("/music/api/v1/user/me")
    try:
        probe_req = client.build_request("GET", "/music/api/v1/user/me", headers=headers)
        probe_resp = await client.send(probe_req)
        resp_headers = filter_headers(probe_resp.headers, exclude_keys={"content-length", "content-encoding"})

        if probe_resp.status_code == 401:
            return False, "", Response(
                content=probe_resp.content,
                status_code=401,
                headers=resp_headers,
                media_type=probe_resp.headers.get("content-type"),
            )

        if probe_resp.status_code == 200:
            try:
                probe_json = probe_resp.json()
                if isinstance(probe_json, dict) and probe_json.get("code") == 99999:
                    return False, "", JSONResponse(
                        content=probe_json,
                        status_code=200,
                        headers=resp_headers,
                    )
                if isinstance(probe_json, dict) and probe_json.get("code") == 0:
                    data = probe_json.get("data")
                    if isinstance(data, dict) and data.get("guid"):
                        return True, str(data["guid"]), None
                    logger.warning("user/me response missing data.guid, falling back to 'shared': %s", probe_json)
                    return True, "shared", None
            except Exception as e:
                logger.warning("Failed to parse user/me json response: %s", e)
                return True, "shared", None
            return True, "shared", None

        # 其他非 200/401 状态码，上游异常
        return True, "shared", None
    except Exception as e:
        logger.warning("Upstream auth probe failed: %s", e)
        # 探测异常时保守放行
        return True, "shared", None


def _bound_favorite_guids(user_guid: str, entries: dict) -> set[str]:
    """Read current official favorites, not historical binding intent (read-only)."""
    mapped = {guid: row.get("official") for guid, row in entries.items()
              if isinstance(row, dict) and row.get("official")}
    if not mapped or not user_guid or user_guid == "shared":
        return set()
    db = str(CONF.get("music_db") or dailyrec.music_db_path())
    try:
        with _musicdb_privileged_read():
            with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)) as con:
                favorites = {row[0] for row in con.execute("""
                    SELECT t.guid FROM favorite_track ft
                    JOIN track t ON t.id = ft.track_id
                    JOIN audio_file af ON af.id = t.audio_file_id
                    JOIN user u ON u.id = ft.user_id
                    WHERE u.guid = ? AND t.is_audio_file_deleted = 0
                      AND t.is_admin_deleted = 0 AND af.is_physical_file_deleted = 0
                """, (user_guid,))}
        return {guid for guid, official in mapped.items() if official in favorites}
    except sqlite3.Error as error:
        logger.debug("bound favorite state unavailable: %s", error)
        return set()


async def _online_favorite_set_for_user(user_guid: str) -> set[str]:
    """Merge online favorites and the account's live official binding state."""
    if not user_guid:
        return set()
    try:
        async with _FAV_LOCK:
            favorites = {str(it.get("guid") or "") for it in load_online_favorites(user_guid)}
        _ensure_bind_registry()
        entries = deepcopy(_bind_registry.get(user_guid, {}))
        favorites.update(await asyncio.to_thread(_bound_favorite_guids, user_guid, entries))
        return favorites
    except Exception:
        return set()


def _stamp_online_favorite_state(tracks: list[dict], fav_guids: set[str]) -> list[dict]:
    """仅在响应曲目副本上回填在线收藏状态，不污染共享歌单缓存。"""
    for track in tracks:
        if not isinstance(track, dict):
            continue
        guid = str(track.get("guid") or "")
        if is_online_guid(guid):
            track["isFavorite"] = guid in fav_guids
    return tracks


async def _online_favorite_set(request: Request) -> set[str]:
    """当前用户在线收藏 guid 集合（探测失败回退 shared/空集，绝不抛错）。"""
    try:
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, _resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return set()
        return await _online_favorite_set_for_user(user_guid)
    except Exception:
        return set()


async def _best_effort_online_info(request: Request, guid: str) -> dict:
    """尽力获取在线曲目元数据：拉不到时从缓存反查兜底，绝不为 None（收藏/歌单快照共用）。"""
    info = await _online_info(request, guid)
    if info:
        return info
    cached_lyric = read_lyric_cache(guid)
    title = ""
    artist = ""
    cached_media = find_cache_file(guid)
    if cached_media:
        base = os.path.splitext(os.path.basename(cached_media))[0]
        if " - " in base:
            artist, title = base.split(" - ", 1)
        else:
            title = base
    return {
        "id": song_id_from_online_guid(guid),
        "source": source_from_online_guid(guid),
        "title": title,
        "artist": artist,
        "lyric": cached_lyric,
    }


@app.post("/music/api/v1/favorite-track/create")
async def favorite_track_create(request: Request):
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    guid = ""
    if isinstance(body, dict):
        guid = resolve_real_guid(str(body.get("trackGUID") or body.get("guid") or "").strip())

    if not is_online_guid(guid):
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    now = int(time.time())
    info = await _best_effort_online_info(request, guid)
    track_obj = build_favorite_track_obj(guid, info, created_at=now)

    saved = False
    autobind = bool(CONF.get("fav_auto_bind"))
    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            # 查重
            idx = next((i for i, it in enumerate(items) if it.get("guid") == guid), None)
            if idx is not None:
                # 幂等更新（重新收藏视为新操作，官方绑定开关开启时补 pending 标记）
                items[idx]["track"] = track_obj
                if autobind:
                    items[idx]["bind"] = "pending"
            else:
                item = {
                    "guid": guid,
                    "createdAt": now,
                    "track": track_obj,
                }
                if autobind:
                    item["bind"] = "pending"
                items.append(item)
            saved = save_online_favorites(user_guid, items)
        except Exception as e:
            logger.warning("Error updating online favorites for user %s: %s", user_guid, e)

    if not saved:
        return JSONResponse(
            content={"code": -1, "msg": "收藏保存失败，请稍后重试", "data": None}
        )

    # 重新收藏是一次新的绑定意图：清掉此前等待入库超时攒下的退避（issue #180）
    _clear_bind_backoff(user_guid, guid)
    _register_fav_autobind(request, guid, user_guid)
    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/favorite-track/delete")
async def favorite_track_delete(request: Request):
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    guid = ""
    raw_guid = ""
    if isinstance(body, dict):
        raw_guid = str(body.get("trackGUID") or body.get("guid") or "").strip()
        guid = resolve_real_guid(raw_guid)

    if not is_online_guid(guid):
        # 官方绑定已完成的歌曲本地映射已删，客户端旧会话可能仍持伪装 id 取消
        # 收藏：登记命中则翻译成官方 guid 撤销官方收藏；未命中照旧透传官方
        hit = _lookup_bind_any_user(raw_guid)
        if hit and hit[2].get("fav"):
            bound_user, bound_guid, entry = hit
            ok = await _official_upstream_write(
                "POST", "/music/api/v1/favorite-track/delete",
                copy_incoming_headers(request), {"trackGUID": entry["official"]},
            )
            if ok:
                _forget_bind(bound_user, bound_guid, fav=True)
            return JSONResponse(content={"code": 0, "msg": "", "data": None})
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    saved = False
    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            items = [it for it in items if it.get("guid") != guid]
            saved = save_online_favorites(user_guid, items)
        except Exception as e:
            logger.warning("Error deleting from online favorites for user %s: %s", user_guid, e)

    if not saved:
        return JSONResponse(
            content={"code": -1, "msg": "取消收藏失败，请稍后重试", "data": None}
        )

    _clear_bind_backoff(user_guid, guid)
    entry = lookup_bind_entry(user_guid, guid)
    if entry and entry.get("fav"):
        # 该曲已完成官方绑定（旧会话假 id）：同步撤销官方收藏
        if await _official_upstream_write(
            "POST", "/music/api/v1/favorite-track/delete",
            copy_incoming_headers(request), {"trackGUID": entry["official"]},
        ):
            _forget_bind(user_guid, guid, fav=True)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


def _epoch_seconds(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _favorite_list_window(request: Request) -> "tuple[int, int] | None":
    """收藏列表请求的页码与页大小。没带 size 时算不出在线条目该落在哪一页，返回 None。"""
    raw_size = request.query_params.get("size")
    if raw_size is None:
        return None
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(raw_size or 50)
    except (TypeError, ValueError):
        size = 50
    if size != -1 and size < 1:
        size = 50
    return page, size


def _favorite_time_sort(request: Request, applied_sort: object) -> "bool | None":
    """官方收藏列表是否按收藏时间排序：返回是否为升序；不是时间排序时返回 None。

    以官方实际生效的排序（响应里的 data.sort）为准，响应没带时才看请求参数；
    官方前端请求用的字段名是 favoriteAt（客户端把 createdAt 映射后发出）。
    """
    for raw in (applied_sort, request.query_params.get("sort")):
        text = str(raw or "").strip().lower()
        if not text:
            continue
        field, _, order = text.partition(",")
        if field.strip() != "favoriteat":
            return None
        return order.strip() == "asc"
    return False


def _official_favorite_timeline(user_guid: str) -> "list[tuple[int, str]] | None":
    """当前用户在官方库的收藏时间线：[(收藏时间 epoch 秒, 曲目 guid)]，时间倒序。

    官方收藏列表按收藏时间排序，但条目本身不带收藏时间（issue #180 核实）。
    要把在线收藏按收藏时间穿插进去，只能在 root 只读租约内读一次官方库。
    库读不了或结构不符时返回 None，调用方保持原有顺序。
    """
    db = str(CONF.get("music_db") or "")
    if not db or not user_guid:
        return None
    with _musicdb_privileged_read():
        con = _open_music_db(db)
        if con is None:
            return None
        try:
            rows = con.execute(
                "SELECT strftime('%s', ft.created_at), t.guid"
                " FROM favorite_track ft JOIN user u ON u.id = ft.user_id"
                " JOIN track t ON t.id = ft.track_id WHERE u.guid = ?",
                (user_guid,),
            ).fetchall()
        except sqlite3.Error as exc:
            logger.debug("official favorite timeline unavailable: %s", type(exc).__name__)
            return None
        finally:
            con.close()
    timeline: "list[tuple[int, str]]" = []
    unparseable = 0
    for created, track_guid in rows:
        try:
            timeline.append((int(created), str(track_guid or "")))
        except (TypeError, ValueError):
            # 个别行的时间格式异常只跳过这一行；全部读不出时间才退回旧顺序
            unparseable += 1
    if unparseable and not timeline:
        return None
    timeline.sort(key=lambda item: item[0], reverse=True)
    return timeline


def _merge_favorites_by_time(official_list: list, online_tracks: list, online_stamps: list,
                             timeline: "list[tuple[int, str]]", page: int, size: int,
                             ascending: bool) -> "list | None":
    """把在线收藏按收藏时间穿插进官方当前页（issue #180）。

    官方条目保持上游顺序。在线条目按「官方库里收藏时间比它新（升序时比它旧）
    的条数」算出全局位次，落到按 size 切页后所属的那一页，再按时间插进该页：
    每条只出现一次，新收藏与官方新收藏一样排在最前。时间相同的官方在前。
    官方条目在收藏时间线里对不上时返回 None。
    """
    by_guid = {guid: created for created, guid in timeline}
    official_stamps = []
    for item in official_list:
        stamp = by_guid.get(str(item.get("guid") or "")) if isinstance(item, dict) else None
        if stamp is None:
            return None
        official_stamps.append(stamp)
    times_asc = sorted(created for created, _ in timeline)

    kept: "list[tuple[int, dict]]" = []
    for created, obj in zip(online_stamps, online_tracks):
        if size == -1:
            target = 1
        elif ascending:
            target = bisect.bisect_left(times_asc, created) // size + 1
        else:
            target = (len(times_asc) - bisect.bisect_right(times_asc, created)) // size + 1
        if target == page:
            kept.append((created, obj))
    if ascending:
        kept.reverse()

    merged: list = []
    index = 0
    for item, stamp in zip(official_list, official_stamps):
        while index < len(kept) and (kept[index][0] < stamp if ascending else kept[index][0] > stamp):
            merged.append(kept[index][1])
            index += 1
        merged.append(item)
    merged.extend(obj for _, obj in kept[index:])
    return merged


async def _favorites_page(request: Request, upstream_json: dict, official_list: list,
                          online_tracks: list, online_stamps: list, user_guid: str) -> list:
    """官方当前页 + 在线收藏。按收藏时间穿插；条件不具备时保持原来的接在官方页之后。"""
    if not online_tracks:
        return official_list
    appended = official_list + online_tracks
    window = _favorite_list_window(request)
    if window is None:
        return appended
    data = upstream_json.get("data")
    ascending = _favorite_time_sort(request, data.get("sort") if isinstance(data, dict) else None)
    if ascending is None:
        return appended
    timeline = await asyncio.to_thread(_official_favorite_timeline, user_guid)
    if timeline is None:
        return appended
    merged = _merge_favorites_by_time(
        official_list, online_tracks, online_stamps, timeline, window[0], window[1], ascending)
    return appended if merged is None else merged


@app.get("/music/api/v1/favorite-track/list")
async def favorite_track_list(request: Request):
    upstream_client = get_upstream_client(request.app)
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)
    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    # 探测当前用户身份。官方列表已取回成功（同一组请求头），此时探测被拒
    # （如 App 一次性票据已被首次请求消耗）不能回传鉴权错误导致整列表空白，
    # 降级为仅返回官方列表。
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed:
        logger.warning("favorite list degraded to official-only: auth probe rejected after official list ok")
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    # 成功获取官方列表，合并本地在线收藏
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        upstream_json["data"] = data

    official_list = data.get("list")
    if not isinstance(official_list, list):
        official_list = []
        data["list"] = official_list

    # 飞牛音乐前端收藏列表依赖 isFavorite=True 状态判断，遍历补齐官方列表中可能缺失的字段
    for item in official_list:
        if isinstance(item, dict):
            item["isFavorite"] = True

    official_total = data.get("total")
    if not isinstance(official_total, int):
        official_total = len(official_list)

    async with _FAV_LOCK:
        try:
            fav_items = load_online_favorites(user_guid)
        except Exception as e:
            logger.warning("Error reading online favorites for list for user %s: %s", user_guid, e)
            fav_items = []

    # 列表读取只恢复绑定意图；已有文件可重试绑定，缺失文件不补下载。
    await _maybe_retry_official_binds(request, user_guid, fav_items=fav_items)

    # 官方真实条目作为结构模板：App 端解析严格，在线条目字段集需与官方对齐；
    # 旧数据存的快照也统一重建，避免历史遗留形状继续下发。
    template = official_track_template(official_list)

    # 按 createdAt 倒序
    fav_items_sorted = sorted(fav_items, key=lambda x: _epoch_seconds(x.get("createdAt")), reverse=True)
    online_tracks = []
    online_stamps: "list[int]" = []
    for it in fav_items_sorted:
        g = str(it.get("guid") or "")
        if not g:
            continue
        snapshot = it.get("track") if isinstance(it.get("track"), dict) else None
        created = _epoch_seconds(it.get("createdAt"))
        obj = build_favorite_track_obj(g, _snapshot_to_info(snapshot) if snapshot else None, created_at=created or None, template=template)
        obj["isFavorite"] = True
        online_tracks.append(disguise_client_json(obj))
        online_stamps.append(created)
    register_online_meta(online_tracks)

    # issue #180：在线收藏按收藏时间穿插进官方当前页，新收藏与官方的新收藏一样排在
    # 最前；此前一律接在整页官方条目之后，而且每一页都重复一遍。
    data["list"] = await _favorites_page(
        request, upstream_json, official_list, online_tracks, online_stamps, user_guid)
    data["total"] = official_total + len(online_tracks)

    return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)


# === daily recommend + play history ===

_HISTORY_LOCK = asyncio.Lock()
_DAILY_TASKS: dict[str, asyncio.Task] = {}  # key: f"{user}:{kind}:{day}"
# 空结果构建冷却：key 同 _DAILY_TASKS，value=该次空结果的 builtAt（见 _ensure_daily_task）
_EMPTY_BUILD_COOLDOWN: dict[str, float] = {}
_EMPTY_BUILD_COOLDOWN_S = 300.0


def _prune_stale_daily_tasks(day: str) -> None:
    stale = [k for k in list(_DAILY_TASKS) if not str(k).endswith(f":{day}")]
    for k in stale:
        old = _DAILY_TASKS.pop(k, None)
        if old is not None and not old.done():
            old.cancel()
    for k in [k for k in _EMPTY_BUILD_COOLDOWN if not str(k).endswith(f":{day}")]:
        _EMPTY_BUILD_COOLDOWN.pop(k, None)


def _sync_recommend_version_marker() -> None:
    """版本变化失效当日推荐缓存（issue #49 升级过渡）。

    推荐歌单按天落盘而 lxmusic 的 songInfo 反查缓存只在内存/持久层：升级重启后，
    旧版本构建的当日歌单里的曲目在音源侧 songInfo 全冷（持久层启用前拉取的没有
    存档），点播只能合成"未知曲目"。版本一变即失效当日 daily/hot 缓存，下次打开
    歌单按新版重建、榜单重拉，songInfo 立即进持久层。首次运行（无标记）只落标记
    不失效——全新安装本就没有当日缓存。

    issue #57：失效改为重命名保留 .fallback.json——升级重启后新歌单重建的空窗期
    （构建中/音源抖动/空结果 5 分钟冷却）推荐歌单不再消失，回退旧 bundle 过渡；
    曲目可播性不受版本影响，下发时照常重新登记标签，反而加速焐热 songInfo。"""
    ver = get_version()
    path = os.path.join(dailyrec.recommend_cache_dir(), ".last-version")
    prev = ""
    try:
        with open(path, encoding="utf-8") as f:
            prev = f.read().strip()
    except OSError:
        pass
    if prev == ver:
        return
    removed = 0
    if prev:
        removed = dailyrec.invalidate_today_cache_all_users(keep_fallback=True)
        _cancel_daily_tasks()
    try:
        os.makedirs(dailyrec.recommend_cache_dir(), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(ver)
    except OSError as e:
        logger.warning("failed to write recommend version marker: %s", e)
    if prev:
        logger.info(
            "版本变化(%s → %s)：已失效当日推荐缓存 %d 个，推荐歌单将按新版本重建",
            prev, ver, removed,
        )


def _recommend_kind_enabled(kind: str) -> bool:
    if kind == "liked":
        return not (dailyrec.llm_liked_enabled() and dailyrec.llm_liked_size() == 0)
    if kind == "hot":
        return bool(CONF.get("recommend_hot", True))
    return bool(CONF.get("recommend_daily", True))


def _recommend_kinds_enabled() -> list[str]:
    """按开关返回要注入的推荐歌单类型（顺序即歌单列表顺序）。"""
    return [k for k in ("daily", "liked", "hot") if _recommend_kind_enabled(k)]


def _is_shared_user_guid(user_guid: str) -> bool:
    """身份探测未解析到真实用户 guid（保守回落 shared）的会话。"""
    return str(user_guid or "").strip() in ("", "shared")


def _netease_account_playlist_allowed(user_guid: str) -> bool:
    return (
        bool(CONF.get("netease_my_playlists"))
        and _netease_runtime_usable()
        and not _is_shared_user_guid(user_guid)
        and user_guid in (CONF.get("netease_playlist_user_guids") or ())
    )


def _recommend_injectable_kinds(user_guid: str) -> list[str]:
    """按用户身份返回可注入（可构建）的推荐歌单类型，注入/生成侧统一判定。

    issue #25 多用户隔离：_probe_upstream_auth 失败/解析异常/guid 缺失时所有用户
    都回落 user_guid="shared"。数据来源结论（recommend.py）：
      - daily 是个性化歌单——种子取个人 play_history（本地+在线）与个人收藏，
        网易日推也是已登录账号的个性化内容；shared 会话注入会让身份探测失败的
        所有用户共享同一份"每日推荐"，混合历史生成的歌单跨用户泄露，必须跳过。
      - hot 是公共榜单——构建链（网易热歌榜/lx 免登录榜单）不读任何个人历史与
        收藏、不做按用户排除，内容与用户身份无关（缓存仅按用户分目录存放，
        不含任何用户数据），shared 注入无隔离风险。
    生成侧同样收口：seeds 只按各自 user_guid 文件读取，shared 历史
    （play_history/shared.json）不会进入任何真实用户的 daily 种子；shared 的
    daily 经本判定在 _peek/_load 处直接短路，绝不触发构建。
    """
    kinds = _recommend_kinds_enabled()
    if _is_shared_user_guid(user_guid):
        return [k for k in kinds if k == "hot"]
    return kinds


async def _ensure_daily_task(request: Request, user_guid: str, kind: str = "daily") -> asyncio.Task:
    day = dailyrec.today_key()
    _prune_stale_daily_tasks(day)
    key = f"{user_guid}:{kind}:{day}"
    task = _DAILY_TASKS.get(key)
    if task is not None and not task.done():
        return task
    if task is not None and task.done():
        try:
            if task.exception() is None:
                result = task.result()
                if isinstance(result, dict) and len(result.get("tracks") or []) >= dailyrec.PLAYLIST_SIZE:
                    return task
                if isinstance(result, dict) and not result.get("tracks"):
                    # 空结果冷却：音源全挂/LLM 不可用时构建产出 0 首，缓存为空会让
                    # 每次打开列表都重新触发一轮构建（反复打搜索与 LLM）。5 分钟内
                    # 不重建，冷却过后自动重试（缓存非空时本分支不会到达）。
                    built_at = result.get("builtAt")
                    last = float(built_at) if isinstance(built_at, (int, float)) else time.time()
                    if time.time() - last < _EMPTY_BUILD_COOLDOWN_S:
                        _EMPTY_BUILD_COOLDOWN[key] = last
                        return task
                    _EMPTY_BUILD_COOLDOWN[key] = last
        except (asyncio.CancelledError, Exception):
            pass
    if time.time() - _EMPTY_BUILD_COOLDOWN.get(key, 0.0) < _EMPTY_BUILD_COOLDOWN_S:
        # 冷却期内：不重复构建（上方已把可返回的 done task 返回；此处是异常/无结果的兜底）
        if kind == "daily" and dailyrec.llm_daily_enabled():
            logger.info("[llm] daily_task_cooldown_hit user=%s key=%s", user_guid, key)
        done = _DAILY_TASKS.get(key)
        if done is not None:
            return done
    _EMPTY_BUILD_COOLDOWN.pop(key, None)
    epoch = _DAILY_EPOCHS[kind]
    async with _FAV_LOCK:
        favs = load_online_favorites(user_guid)
    if kind == "daily" and dailyrec.llm_daily_enabled():
        logger.info(
            "[llm] daily_task_started user=%s day=%s model=%s protocol=%s timeout_s=%g",
            user_guid, day, dailyrec.llm_model(), dailyrec.llm_protocol(), dailyrec.llm_timeout_s(),
        )
    task = asyncio.create_task(
        dailyrec.get_or_build_daily(
            user_guid=user_guid,
            musicdl_client=get_musicdl_client(request.app) if CONF.get("musicdl_enabled") else None,
            netease_client=get_netease_client(request.app) if CONF["netease_enabled"] else None,
            musicbox_client=get_musicbox_client(request.app) if CONF["netease_enabled"] else None,
            llm_http=get_llm_client(request.app) if dailyrec.llm_enabled() else None,
            build_track=build_online_track,
            netease_enabled=CONF["netease_enabled"],
            favorite_items=favs,
            lx_client=get_lx_client(request.app) if CONF.get("lx_enabled") else None,
            lx_enabled=bool(CONF.get("lx_enabled")),
            lx_sources=CONF.get("lx_sources") or None,
            recommend_hot=bool(CONF.get("recommend_hot", True)),
            recommend_daily=bool(CONF.get("recommend_daily", True)),
            kind=kind,
            publication_guard=lambda: (
                epoch == _DAILY_EPOCHS[kind] and day == dailyrec.today_key()
                and _recommend_kind_enabled(kind)
            ),
        )
    )
    _DAILY_TASKS[key] = task
    return task


async def _wait_progressive_bundle(
    request: Request, user_guid: str, kind: str, timeout_s: float,
) -> dict:
    """issue #23 渐进上架：后台构建期间轮询磁盘 checkpoint，出现任意一首即返回。

    recommend 构建已改为逐首 checkpoint（2s 节流落盘），这里 0.5s 轮询一次：
    歌单/曲目列表首屏必有歌（构建仍在继续，用户重进列表可见增长），不再
    空等整链构建完成。task 完成则返回最终结果；超时仍无任何曲目回占位歌单。
    """
    day = dailyrec.today_key()
    task = await _ensure_daily_task(request, user_guid, kind)
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=min(remaining, 0.5))
        except asyncio.TimeoutError:
            pass
        except Exception as e:
            logger.warning("daily recommend build failed: %s", e)
            break
        cached = dailyrec.load_daily_cache(user_guid, day, kind)
        if cached and cached.get("tracks"):
            return cached
        if task.done():
            break
    cached = dailyrec.load_daily_cache(user_guid, day, kind)
    if cached and cached.get("tracks"):
        return cached
    # issue #57：升级日版本失效后新歌单尚未建成（构建中/音源抖动/空结果冷却）时，
    # 回退旧版当日 bundle 过渡，不再下发空歌单——热门卡片空曲目不会注入，
    # 表现为升级当天"推荐歌单页面不显示"。
    fallback = dailyrec.load_fallback_daily_cache(user_guid, day, kind)
    if fallback and fallback.get("tracks"):
        logger.info(
            "recommend bundle fallback to pre-upgrade %s cache for %s (%d tracks)",
            kind, user_guid, len(fallback.get("tracks") or []),
        )
        return fallback
    return dailyrec.empty_daily_bundle(user_guid, kind)


def _mark_liked_response_fetched(user_guid: str, bundle: dict) -> None:
    """Acknowledge the actual returned batch, not a concurrently published one."""
    if localrec.mark_llm_bundle_fetched(
        user_guid, str(bundle.get("batchId") or ""),
        source_fingerprint=_liked_source_fingerprint(),
        db_path=str(CONF.get("music_db") or dailyrec.music_db_path()),
    ):
        _wake_liked_scheduler()


async def _peek_daily_bundle(request: Request, user_guid: str, kind: str = "daily") -> dict:
    """歌单列表用：有缓存立刻返回；否则等渐进 checkpoint，最多 2s，超时仍返回占位歌单。"""
    if kind not in _recommend_injectable_kinds(user_guid):
        # 开关关闭或身份探测失败（shared）的个性化 daily：注入与生成一并跳过
        return dailyrec.empty_daily_bundle(user_guid, kind)
    if kind == "liked":
        if dailyrec.llm_liked_enabled():
            # Passive reads never start or wait for generation, and never mark
            # consumption (cover/prewarm call this helper too).
            cached = await asyncio.to_thread(
                localrec.load_llm_bundle, user_guid, _liked_source_fingerprint(),
                db_path=str(CONF.get("music_db") or dailyrec.music_db_path()),
            )
            return cached or dailyrec.empty_daily_bundle(user_guid, "liked")
        return await localrec.get_bundle(user_guid, str(CONF.get("music_db") or dailyrec.music_db_path()))
    day = dailyrec.today_key()
    dailyrec.purge_stale_daily_cache(user_guid, day)
    cached = dailyrec.load_daily_cache(user_guid, day, kind)
    if cached and cached.get("tracks"):
        return cached
    return await _wait_progressive_bundle(request, user_guid, kind, timeout_s=2.0)


async def _load_daily_bundle(request: Request, user_guid: str, kind: str = "daily") -> dict:
    if kind == "liked":
        return await _peek_daily_bundle(request, user_guid, kind)
    if kind not in _recommend_injectable_kinds(user_guid):
        # 同 _peek_daily_bundle：shared 会话不构建/不下发个性化 daily（issue #25）
        return dailyrec.empty_daily_bundle(user_guid, kind)
    day = dailyrec.today_key()
    dailyrec.purge_stale_daily_cache(user_guid, day)
    cached = dailyrec.load_daily_cache(user_guid, day, kind)
    if cached and cached.get("tracks"):
        return cached
    return await _wait_progressive_bundle(request, user_guid, kind, timeout_s=20.0)


async def _load_requested_playlist_bundle(request: Request, user_guid: str, kind: str, guid: str) -> dict:
    if kind in ("liked", "daily") and not _recommend_request_owned(user_guid, kind, guid):
        return dailyrec.empty_daily_bundle(user_guid, kind)
    return await _load_daily_bundle(request, user_guid, kind)


def _recommend_request_owned(user_guid: str, kind: str, guid: str) -> bool:
    if kind not in _recommend_injectable_kinds(user_guid):
        return False
    if kind == "hot":
        return True
    return guid == dailyrec.recommend_playlist_guid(kind, user_guid=user_guid)


# === playlist tracks（官方歌单内的在线附加条目）===
# 官方 add-track/remove-track 对 DB 中不存在的 track guid 返回 100002，
# 在线曲目（客户端持有伪装 32-hex 假 id）直达官方必被拒。与收藏三接口同款
# 分工：在线条目记本地 JSON（按用户分文件，桶键=官方歌单 guid），官方条目
# 照旧透传官方；读取接口透传官方信封后合并下发。

# === 歌单 add-track 的下载意图判定（issue #120） ===
# 官方客户端在搜索后点播任意一首，会把整份搜索结果批量 add-track 进它自动
# 创建的播放列表——该协议与用户显式"保存到歌单"完全同构；收藏自动绑定若照
# 单全收，就会把没听过的歌全部下载进曲库（本地目录鱼龙混杂）。官方歌单
# 元数据当前没有任何可取证字段能区分"自动播放列表"与"用户自建歌单"，按
# fail-safe 处理：add-track 一律不触发收藏自动绑定的后台下载与官方绑定意图；
# 歌单内容照常保存，显式收藏（favorite-track/create，单曲语义明确）与
# 边听边存的播放保存链路不受影响。

PLAYLIST_INTENT_EXPLICIT_SAVE = "explicit_save"
PLAYLIST_INTENT_PLAYBACK_QUEUE = "playback_queue"
PLAYLIST_INTENT_UNKNOWN = "unknown"


async def _playlist_download_intent(request: Request, user_guid: str,
                                    playlist_guid: str) -> str:
    """判断一次歌单 add-track 是否可视为用户显式保存意图（issue #120）。

    只接受协议层面可取证的判据（官方字段或显式操作标记）。当前没有任何已
    确认的标记，一律返回 unknown——调用方必须按"不触发自动下载/绑定"处理，
    绝不依据歌单名称、曲目数量、与搜索结果的重合度或请求先后时间猜测。
    未来取得可靠判据时在此扩展：命中自动队列标记返回
    PLAYLIST_INTENT_PLAYBACK_QUEUE，命中用户歌单标记返回
    PLAYLIST_INTENT_EXPLICIT_SAVE；判定自身只做只读查询（如需读官方歌单
    详情必须直连上游），绝不写任何状态。当前实现零 IO，调用方无需节流。
    """
    return PLAYLIST_INTENT_UNKNOWN

_PLT_LOCK = asyncio.Lock()


def plt_dir() -> str:
    return CONF.get("plt_dir") or os.path.join(_HOME, "playlist_tracks")


def plt_dir_has_data() -> bool:
    """目录里存在任一用户文件才启用读接口拦截路径，否则纯透传（零开销零风险）。"""
    try:
        return any(name.endswith(".json") for name in os.listdir(plt_dir()))
    except OSError:
        return False


def user_plt_path(user_guid: str) -> str:
    return os.path.join(plt_dir(), f"{sanitize_user_guid(user_guid)}.json")


def load_playlist_tracks(user_guid: str) -> dict[str, list[dict]]:
    """返回 {歌单guid: [{"guid","addedAt","track"}, ...]}。"""
    path = user_plt_path(user_guid)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return {str(k): v for k, v in data["items"].items() if isinstance(v, list)}
    except Exception as e:
        logger.warning("Failed to load playlist tracks for %s from %s: %s", user_guid, path, e)
    return {}


def save_playlist_tracks(user_guid: str, items: dict[str, list[dict]]) -> bool:
    path = user_plt_path(user_guid)
    parent = os.path.dirname(path) or "."
    part_path = f"{path}.{uuid4().hex[:8]}.part"
    try:
        os.makedirs(parent, exist_ok=True)
        with open(part_path, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False, indent=2)
        os.replace(part_path, path)
        return True
    except Exception as e:
        logger.warning("Failed to save playlist tracks for %s to %s: %s", user_guid, path, e)
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except Exception:
                pass
        return False


def playlist_track_counts(user_guid: str) -> dict[str, int]:
    return {k: len(v) for k, v in load_playlist_tracks(user_guid).items()}


async def _parse_playlist_track_body(request: Request) -> tuple[str, list[str]]:
    """解析 add/remove-track 的 {"guid": 歌单, "trackGUIDs": [...]}（官方契约，批量）。"""
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return "", []
    playlist_guid = str(body.get("guid") or "").strip()
    raw = body.get("trackGUIDs")
    track_guids = [str(g or "").strip() for g in raw if str(g or "").strip()] if isinstance(raw, list) else []
    return playlist_guid, track_guids


async def _forward_official_playlist_tracks(
    request: Request, client: httpx.AsyncClient, action: str,
    playlist_guid: str, official: list[str],
) -> Response | None:
    """混合批次中官方部分先行。返回 None=官方成功，否则返回官方错误响应（本地不动）。"""
    headers = copy_incoming_headers(request)
    req = client.build_request(
        "POST",
        f"/music/api/v1/playlist/{action}",
        headers=headers,
        json={"guid": playlist_guid, "trackGUIDs": official},
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if not (isinstance(payload, dict) and payload.get("code") == 0):
        return JSONResponse(content=payload or {"code": -1, "msg": "upstream error", "data": None})
    return None


@app.post("/music/api/v1/playlist/add-track")
async def playlist_add_track(request: Request):
    """往歌单加曲目：在线条目记本地存储（幂等，重复加刷新 addedAt 对齐官方语义）。"""
    upstream_client = get_upstream_client(request.app)
    playlist_guid, track_guids = await _parse_playlist_track_body(request)
    if not playlist_guid:
        return await forward_to_upstream(request, upstream_client)

    playlist_guid = resolve_real_guid(playlist_guid)
    if pubpl.is_public_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if dailyrec.is_recommend_playlist_guid(playlist_guid):
        # 推荐歌单是按天重建的虚拟歌单，保持只读：吸收请求，避免伪装 id 直达官方被拒
        return JSONResponse(content={"code": 0, "msg": "", "data": None})
    if nmpl.is_nm_playlist_guid(playlist_guid):
        # 网易账号歌单只读（不回写网易）：同样吸收请求
        return JSONResponse(content={"code": 0, "msg": "", "data": None})

    online = [g for g in (resolve_real_guid(g) for g in track_guids) if is_online_guid(g)]
    if not online:
        # 全官方（或空列表）：原样透传，官方语义兜底（含参数校验错误回传）
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    official = [g for g in (resolve_real_guid(g) for g in track_guids) if not is_online_guid(g)]
    if official:
        err = await _forward_official_playlist_tracks(request, upstream_client, "add-track", playlist_guid, official)
        if err is not None:
            return err

    now = int(time.time())
    snapshots = {}
    for g in online:
        snapshots[g] = build_favorite_track_obj(g, await _best_effort_online_info(request, g), created_at=now)

    saved = False
    autobind = bool(CONF.get("fav_auto_bind"))
    # issue #120：加入歌单只有被证实为用户显式保存才允许自动下载/绑定；
    # 判定不可靠（unknown）时只保存歌单内容，绝不批量下载整份列表。
    autobind_intent = False
    if autobind:
        autobind_intent = (await _playlist_download_intent(request, user_guid, playlist_guid)
                           == PLAYLIST_INTENT_EXPLICIT_SAVE)
        if not autobind_intent:
            fn_diag(logger, "playlist_autodl_skipped", playlist=str(playlist_guid)[:40],
                    tracks=len(online), reason=PLAYLIST_INTENT_UNKNOWN)
    async with _PLT_LOCK:
        try:
            items = load_playlist_tracks(user_guid)
            bucket = items.setdefault(playlist_guid, [])
            for g in online:
                idx = next((i for i, it in enumerate(bucket) if it.get("guid") == g), None)
                if idx is not None:
                    bucket[idx]["addedAt"] = now
                    bucket[idx]["track"] = snapshots[g]
                    # 重新加入视为新的绑定请求，与收藏的幂等更新一致（issue #117）；
                    # 同样受显式保存意图门控（issue #120）
                    if autobind_intent:
                        bucket[idx]["bind"] = "pending"
                else:
                    entry = {"guid": g, "addedAt": now, "track": snapshots[g]}
                    if autobind_intent:
                        entry["bind"] = "pending"
                    bucket.append(entry)
            save_playlist_tracks(user_guid, items)
            saved = True
        except Exception as e:
            logger.warning("Error updating playlist tracks for user %s: %s", user_guid, e)

    if saved and autobind_intent:
        for g in online:
            _register_fav_autobind(request, g, user_guid, playlist_guid=playlist_guid)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/playlist/remove-track")
async def playlist_remove_track(request: Request):
    """从歌单移除曲目：在线条目删本地存储（幂等），官方条目照旧透传。"""
    upstream_client = get_upstream_client(request.app)
    playlist_guid, track_guids = await _parse_playlist_track_body(request)
    if not playlist_guid:
        return await forward_to_upstream(request, upstream_client)

    playlist_guid = resolve_real_guid(playlist_guid)
    if pubpl.is_public_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if dailyrec.is_recommend_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "", "data": None})
    if nmpl.is_nm_playlist_guid(playlist_guid):
        return JSONResponse(content={"code": 0, "msg": "", "data": None})

    online = [g for g in (resolve_real_guid(g) for g in track_guids) if is_online_guid(g)]
    if not online:
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    official = [g for g in (resolve_real_guid(g) for g in track_guids) if not is_online_guid(g)]
    # 旧会话假 id 中已完成官方绑定的：翻译成官方 guid 一并从官方歌单移除
    bound_pairs: "list[tuple[str, str]]" = []
    for g in online:
        entry = lookup_bind_entry(user_guid, g)
        if entry and playlist_guid in (entry.get("playlists") or []):
            bound_pairs.append((g, str(entry.get("official") or "")))
    official += [og for _, og in bound_pairs if og]
    if official:
        err = await _forward_official_playlist_tracks(request, upstream_client, "remove-track", playlist_guid, official)
        if err is not None:
            return err
        for g, _og in bound_pairs:
            _forget_bind(user_guid, g, playlist_guid=playlist_guid)

    online_set = set(online)
    async with _PLT_LOCK:
        try:
            items = load_playlist_tracks(user_guid)
            bucket = items.get(playlist_guid)
            if bucket:
                kept = [it for it in bucket if it.get("guid") not in online_set]
                if kept:
                    items[playlist_guid] = kept
                else:
                    items.pop(playlist_guid, None)
                save_playlist_tracks(user_guid, items)
        except Exception as e:
            logger.warning("Error removing playlist tracks for user %s: %s", user_guid, e)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/playlist/delete")
async def playlist_delete(request: Request):
    """删除歌单：透传官方；成功后清掉本地为该歌单存的在线附加条目（防孤儿数据）。"""
    upstream_client = get_upstream_client(request.app)
    try:
        _body = json.loads((await request.body()).decode("utf-8") or "{}")
    except Exception:
        _body = {}
    _pl_guid = str(_body.get("guid") or "").strip() if isinstance(_body, dict) else ""
    if pubpl.is_public_playlist_guid(resolve_real_guid(_pl_guid)):
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if dailyrec.online_playlist_kind(resolve_real_guid(_pl_guid)) == "liked":
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    if nmpl.is_nm_playlist_guid(resolve_real_guid(_pl_guid)):
        # 网易账号歌单只读：吸收删除（不透传官方必被拒的假 id），下次刷新卡片仍在
        return JSONResponse(content={"code": 0, "msg": "ok", "data": None})
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})

    if envelope.get("code") == 0:
        try:
            body = json.loads((await request.body()).decode("utf-8") or "{}")
        except Exception:
            body = {}
        playlist_guid = str(body.get("guid") or "").strip() if isinstance(body, dict) else ""
        resolved = resolve_real_guid(playlist_guid)
        if playlist_guid and not dailyrec.is_recommend_playlist_guid(resolved) and plt_dir_has_data():
            is_authed, user_guid, _ = await _probe_upstream_auth(request, upstream_client)
            if is_authed:
                async with _PLT_LOCK:
                    try:
                        items = load_playlist_tracks(user_guid)
                        if items.pop(resolved, None) is not None or items.pop(playlist_guid, None) is not None:
                            save_playlist_tracks(user_guid, items)
                    except Exception as e:
                        logger.warning("Error purging playlist tracks for user %s: %s", user_guid, e)
                # 官方已写入该歌单的绑定登记同步清理，防孤儿转发
                _forget_bind_playlist(user_guid, resolved)

    return JSONResponse(content=envelope, headers=headers)


def _playlist_public_fields(record: dict, tracks: list | None = None) -> dict:
    cover = str(record.get("guid") or record.get("coverId") or "")
    if cover.startswith("online:"):
        cover = "track_" + fake_official_guid(cover)
    return {
        "guid": record.get("guid"),
        "name": record.get("name") or "每日推荐",
        "coverId": cover,
        "createdAt": int(record.get("createdAt") or time.time()),
        "updatedAt": int(record.get("updatedAt") or time.time()),
        "trackCount": int(record.get("trackCount") or 0),
        "isDaily": True,
    }


@app.get("/music/api/v1/playlist/list")
@app.get("/music/api/v1/playlist/list/{subpath:path}")
async def playlist_list(request: Request):
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed:
        return auth_resp or JSONResponse(content=envelope, headers=headers)

    kinds = _recommend_injectable_kinds(user_guid)
    nm_on = _netease_account_playlist_allowed(user_guid)
    public_on = bool(CONF.get("public_playlists_enabled"))
    if not kinds and not nm_on and not public_on:
        # 两个推荐开关全关（或 shared 会话无任何可注入类型）且账号歌单关闭：不注入
        return JSONResponse(content=envelope, headers=headers)

    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        envelope["data"] = data
    official = data.get("list")
    if not isinstance(official, list):
        official = []
        data["list"] = official
    recs: list[dict] = []
    consumed_liked = None
    for kind in kinds:
        try:
            bundle = await _peek_daily_bundle(request, user_guid, kind)
        except Exception as e:
            logger.warning("%s recommend list inject failed: %s", kind, e)
            continue
        tracks = bundle.get("tracks") or []
        if kind in ("hot", "liked") and not tracks:
            # 热门歌单构建失败/无可用榜单时不挂空壳（每日推荐保留占位等待后台生成）
            continue
        rec = _playlist_public_fields(bundle.get("playlist") or {}, tracks)
        rec["trackCount"] = len(tracks)
        recs.append(rec)
        if kind == "liked" and tracks:
            consumed_liked = bundle
    public_cards: list[dict] = []
    if public_on:
        try:
            public_cards = await pubpl.peek_cards(request.app.state, CONF, build_online_track, user_guid)
            for card in public_cards:
                g = str(card.get("guid") or "")
                if is_online_guid(g):
                    fake_official_guid(g)
        except Exception as e:
            logger.warning("public-playlists inject failed: %s", e)
            public_cards = []
    nm_cards: list[dict] = []
    if nm_on:
        try:
            nm_cards = await nmpl.peek_summaries(get_netease_client(request.app))
            for card in nm_cards:
                g = str(card.get("guid") or "")
                if is_online_guid(g):
                    # 登记 guid/封面假 id 反查（coverId 与 guid 同源 md5）
                    fake_official_guid(g)
        except Exception as e:
            logger.warning("netease my-playlists inject failed: %s", e)
            nm_cards = []
        if nm_cards:
            nmpl.schedule_prefetch(get_netease_client(request.app), build_online_track, nm_cards)
    if nm_cards:
        nm_ids = {str(nmpl.nm_playlist_id_from_guid(card.get("guid"))) for card in nm_cards}
        nm_ids.discard("0")
        public_cards = [
            card for card in public_cards
            if (pubpl.entry_from_guid(card.get("guid")) or {}).get("provider") not in ("netease", "musicbox")
            or str((pubpl.entry_from_guid(card.get("guid")) or {}).get("id")) not in nm_ids
        ]
    official = [
        it for it in official
        if not (isinstance(it, dict) and dailyrec.is_recommend_playlist_guid(str(it.get("guid") or "")))
    ]
    data["list"] = recs + public_cards + nm_cards + official
    total = data.get("total")
    data["total"] = (total if isinstance(total, int) else len(official)) + len(recs) + len(public_cards) + len(nm_cards)
    response = JSONResponse(content=envelope, headers=headers)
    if consumed_liked is not None:
        _mark_liked_response_fetched(user_guid, consumed_liked)
    return response


def _align_playlist_card_guid(card: dict, requested_guid: str) -> dict:
    """对齐歌单详情卡片 guid：客户端以伪装 32-hex 请求时回传同形态假 guid。

    客户端搜索结果走 disguise_client_json 后持有 32-hex guid 并据此校验详情
    `playlist.id === routeParams.playlistId`；而首页列表直出原始 `online:...` 时
    按原 guid 返回以兼容既有链路。
    """
    real_guid = str(card.get("guid") or "")
    if not real_guid or not is_online_guid(real_guid):
        return card
    fake = fake_official_guid(real_guid)
    if requested_guid and not is_online_guid(requested_guid):
        return {**card, "guid": fake}
    return card


def _public_playlist_show_source(user_guid: str, entry: dict) -> bool:
    """判断公共歌单卡片是否显示来源前缀：首页已订阅歌单始终保留，仅搜索发现的歌单跟随搜索开关。"""
    if pubpl.selection_allows(CONF, user_guid, entry):
        return True
    return bool(CONF.get("search_show_source", True))


@app.get("/music/api/v1/playlist/detail")
async def playlist_detail(request: Request):
    raw_guid = str(request.query_params.get("guid") or "").strip()
    guid = resolve_real_guid(raw_guid)
    public_entry = pubpl.entry_from_guid(guid) or pubpl.entry_from_guid(resolve_real_guid(guid))
    if public_entry:
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, get_upstream_client(request.app))
        if not is_authed:
            return auth_resp or JSONResponse(content={"code": -1, "msg": "unauthorized", "data": None}, status_code=401)
        if not _public_playlist_allowed(user_guid, public_entry):
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        show_source = _public_playlist_show_source(user_guid, public_entry)
        try:
            card = await pubpl.load_summary(request.app.state, public_entry, show_source=show_source)
        except Exception:
            card = pubpl.cached_card(pubpl.playlist_guid(public_entry), show_source=show_source)
        if card is None:
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        tracks = pubpl.cached_tracks(pubpl.playlist_guid(public_entry))
        if tracks is not None:
            card = {**card, "trackCount": len(tracks)}
        card = _align_playlist_card_guid(card, raw_guid)
        return JSONResponse(content={"code": 0, "msg": "ok", "data": card})
    nm_pl_id = nmpl.nm_playlist_id_from_guid(guid) or nmpl.nm_playlist_id_from_guid(resolve_real_guid(guid))
    if nm_pl_id:
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, get_upstream_client(request.app))
        if not is_authed and auth_resp is not None:
            return auth_resp
        if not is_authed or not _netease_account_playlist_allowed(user_guid):
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        card = nmpl.card_for(nm_pl_id)
        if card is None:
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        tracks = nmpl.cached_tracks(nm_pl_id)
        if tracks is not None:
            card = {**card, "trackCount": len(tracks)}
        card = _align_playlist_card_guid(card, raw_guid)
        return JSONResponse(content={"code": 0, "msg": "ok", "data": card})
    kind = dailyrec.online_playlist_kind(guid)
    if not kind:
        # 官方歌单：本地存在在线附加条目才拦截修正 trackCount，否则纯透传
        if not plt_dir_has_data():
            return await forward_to_upstream(request, get_upstream_client(request.app))
        upstream_client = get_upstream_client(request.app)
        envelope = await fetch_upstream_envelope(request, upstream_client)
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        # 官方明细已成功，此时探测被拒不能回传鉴权错误，降级为官方原样（同收藏列表）
        is_authed, user_guid, _ = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return JSONResponse(content=envelope, headers=headers)
        extras = load_playlist_tracks(user_guid).get(resolve_real_guid(guid)) or []
        if extras:
            data = envelope.get("data")
            if isinstance(data, dict):
                tc = data.get("trackCount")
                data["trackCount"] = (tc if isinstance(tc, int) else 0) + len(extras)
        return JSONResponse(content=envelope, headers=headers)

    upstream_client = get_upstream_client(request.app)
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp
    bundle = await _load_requested_playlist_bundle(request, user_guid, kind, guid)
    rec = _playlist_public_fields(bundle.get("playlist") or {}, bundle.get("tracks") or [])
    rec["trackCount"] = len(bundle.get("tracks") or [])
    rec = _align_playlist_card_guid(rec, raw_guid)
    response = JSONResponse(content={"code": 0, "msg": "ok", "data": rec})
    if kind == "liked" and bundle.get("tracks"):
        _mark_liked_response_fetched(user_guid, bundle)
    return response


@app.get("/music/api/v1/playlist/batch-detail")
async def playlist_batch_detail(request: Request):
    raw = request.query_params.get("guids") or request.query_params.get("guid") or ""
    raw_guids = [g.strip() for g in raw.split(",") if g.strip()]
    requested_by_real: dict[str, str] = {}
    guids: list[str] = []
    for raw_g in raw_guids:
        real_g = resolve_real_guid(raw_g)
        guids.append(real_g)
        requested_by_real.setdefault(real_g, raw_g)
    recommend_ids = [g for g in guids if dailyrec.is_recommend_playlist_guid(g)]
    public_ids = [resolve_real_guid(g) for g in guids if pubpl.is_public_playlist_guid(resolve_real_guid(g))]
    nm_ids = [
        pid for pid in (
            nmpl.nm_playlist_id_from_guid(g) or nmpl.nm_playlist_id_from_guid(resolve_real_guid(g))
            for g in guids
        ) if pid
    ]
    if not recommend_ids and not public_ids and not nm_ids and not plt_dir_has_data():
        return await forward_to_upstream(request, get_upstream_client(request.app))

    upstream_client = get_upstream_client(request.app)
    rest = [
        g for g in guids
        if not dailyrec.is_recommend_playlist_guid(g)
        and not pubpl.is_public_playlist_guid(resolve_real_guid(g))
        and not nmpl.is_nm_playlist_guid(resolve_real_guid(g))
    ]
    official_list: list = []
    if rest:
        headers = copy_incoming_headers(request)
        req = upstream_client.build_request(
            "GET",
            f"/music/api/v1/playlist/batch-detail?guids={quote(','.join(rest), safe=',')}",
            headers=headers,
        )
        resp = await upstream_client.send(req)
        if resp.status_code == 200:
            try:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("code") == 0:
                    data = payload.get("data") or {}
                    if isinstance(data, dict) and isinstance(data.get("list"), list):
                        official_list = data["list"]
                    elif isinstance(data, list):
                        official_list = data
            except Exception:
                official_list = []

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp
    # 官方歌单 trackCount 并上本地在线附加条目
    if official_list:
        counts = playlist_track_counts(user_guid)
        for it in official_list:
            if isinstance(it, dict):
                extra = counts.get(str(it.get("guid") or ""))
                if extra:
                    tc = it.get("trackCount")
                    it["trackCount"] = (tc if isinstance(tc, int) else 0) + extra
    recs: list[dict] = []
    consumed_liked = []
    for g in recommend_ids:
        kind = dailyrec.online_playlist_kind(g) or "daily"
        bundle = await _load_requested_playlist_bundle(request, user_guid, kind, g)
        if kind == "liked" and bundle.get("tracks"):
            consumed_liked.append(bundle)
        rec = _playlist_public_fields(bundle.get("playlist") or {}, bundle.get("tracks") or [])
        rec["trackCount"] = len(bundle.get("tracks") or [])
        recs.append(_align_playlist_card_guid(rec, requested_by_real.get(g, g)))
    if nm_ids and is_authed and _netease_account_playlist_allowed(user_guid):
        for pid in nm_ids:
            card = nmpl.card_for(pid)
            if card is not None:
                tracks = nmpl.cached_tracks(pid)
                if tracks is not None:
                    card = {**card, "trackCount": len(tracks)}
                real_g = str(card.get("guid") or "")
                recs.append(_align_playlist_card_guid(card, requested_by_real.get(real_g, real_g)))
    for g in public_ids:
        entry = pubpl.entry_from_guid(g)
        if entry is None or not _public_playlist_allowed(user_guid, entry):
            continue
        show_source = _public_playlist_show_source(user_guid, entry)
        try:
            card = await pubpl.load_summary(request.app.state, entry, show_source=show_source)
        except Exception:
            card = pubpl.cached_card(g, show_source=show_source)
        if card is not None:
            tracks = pubpl.cached_tracks(g)
            if tracks is not None:
                card = {**card, "trackCount": len(tracks)}
            recs.append(_align_playlist_card_guid(card, requested_by_real.get(g, g)))
    response = JSONResponse(content={"code": 0, "msg": "ok", "data": {"list": recs + official_list}})
    for bundle in consumed_liked:
        _mark_liked_response_fetched(user_guid, bundle)
    return response


@app.get("/music/api/v1/track/playlist-detail/list")
async def playlist_track_list(request: Request):
    guid = str(
        request.query_params.get("playlistGUID")
        or request.query_params.get("playlistGuid")
        or request.query_params.get("guid")
        or ""
    ).strip()
    guid = resolve_real_guid(guid)
    kind = dailyrec.online_playlist_kind(guid)
    public_entry = pubpl.entry_from_guid(guid) or pubpl.entry_from_guid(resolve_real_guid(guid))
    if public_entry:
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        if not _public_playlist_allowed(user_guid, public_entry):
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        try:
            tracks = dailyrec.stamp_playlist_tracks(
                await pubpl.load_tracks(
                    request.app.state, public_entry, build_online_track, allow_cooldown=False,
                )
            )
        except Exception as e:
            logger.warning("public playlist track list failed (%s): %s", guid, e)
            return JSONResponse(content={"code": -1, "msg": "public playlist load failed", "data": None})
        register_online_meta(tracks)
        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            size = max(len(tracks), 1)
        if size < 1:
            size = 50
        start = (page - 1) * size
        page_tracks = _stamp_online_favorite_state(
            tracks[start:start + size],
            await _online_favorite_set_for_user(user_guid),
        )
        return JSONResponse(
            content=disguise_client_json({
                "code": 0, "msg": "ok",
                "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
            })
        )
    nm_pl_id = nmpl.nm_playlist_id_from_guid(guid) or nmpl.nm_playlist_id_from_guid(resolve_real_guid(guid))
    if nm_pl_id:
        # 网易账号歌单曲目：可播过滤后的 VO 分页下发（与推荐歌单同款分页语义）
        upstream_client = get_upstream_client(request.app)
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if not is_authed and auth_resp is not None:
            return auth_resp
        if not is_authed or not _netease_account_playlist_allowed(user_guid):
            return JSONResponse(content={"code": -1, "msg": "playlist not found", "data": None})
        tracks = dailyrec.stamp_playlist_tracks(
            await nmpl.load_tracks(get_netease_client(request.app), nm_pl_id, build_online_track)
        )
        register_online_meta(tracks)
        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            size = max(len(tracks), 1)
        if size < 1:
            size = 50
        start = (page - 1) * size
        page_tracks = _stamp_online_favorite_state(
            tracks[start:start + size],
            await _online_favorite_set_for_user(user_guid),
        )
        return JSONResponse(
            content=disguise_client_json({
                "code": 0,
                "msg": "ok",
                "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
            })
        )
    if not kind:
        # 官方歌单：本地存在在线附加条目才拦截合并，否则纯透传
        if not plt_dir_has_data():
            return await forward_to_upstream(request, get_upstream_client(request.app))
        upstream_client = get_upstream_client(request.app)
        envelope = await fetch_upstream_envelope(request, upstream_client)
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        # 官方列表已成功，此时探测被拒不能回传鉴权错误，降级为官方原样（同收藏列表）
        is_authed, user_guid, _ = await _probe_upstream_auth(request, upstream_client)
        if not is_authed:
            return JSONResponse(content=envelope, headers=headers)
        resolved_pl_guid = resolve_real_guid(guid)
        extras = load_playlist_tracks(user_guid).get(resolved_pl_guid) or []
        if not extras:
            return JSONResponse(content=envelope, headers=headers)
        # 列表读取只对已有文件重试绑定，不补下载。
        await _maybe_retry_official_binds(request, user_guid, plt_map={resolved_pl_guid: extras})

        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {"list": [], "total": 0}
            envelope["data"] = data
        official_list = data.get("list") if isinstance(data.get("list"), list) else []
        official_total = data.get("total") if isinstance(data.get("total"), int) else len(official_list)

        # 在线附加条目接在官方条目之后（addedAt 倒序），逻辑区间
        # [official_total, official_total+len)；按请求页窗口切片，翻页不重不漏
        extras_sorted = sorted(extras, key=lambda x: x.get("addedAt", 0), reverse=True)
        fav_guids = await _online_favorite_set_for_user(user_guid)
        template = official_track_template(official_list)
        online_objs = []
        for it in extras_sorted:
            g = str(it.get("guid") or "")
            if not g:
                continue
            snapshot = it.get("track") if isinstance(it.get("track"), dict) else None
            obj = build_favorite_track_obj(
                g, _snapshot_to_info(snapshot) if snapshot else None,
                created_at=it.get("addedAt"), template=template,
            )
            obj["isFavorite"] = g in fav_guids
            online_objs.append(obj)
        register_online_meta(online_objs)

        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        try:
            size = int(request.query_params.get("size") or 50)
        except (TypeError, ValueError):
            size = 50
        if size == -1:
            online_page = online_objs
        else:
            if size < 1:
                size = 50
            start = (page - 1) * size
            lo = max(0, start - official_total)
            hi = max(0, start + size - official_total)
            online_page = online_objs[lo:hi]

        data["list"] = official_list + online_page
        data["total"] = official_total + len(online_objs)
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)


    upstream_client = get_upstream_client(request.app)
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp
    bundle = await _load_requested_playlist_bundle(request, user_guid, kind, guid)
    tracks = dailyrec.stamp_playlist_tracks(list(bundle.get("tracks") or []))
    # issue #138：旧缓存可能裸写封面资源 guid，下发前统一归一为 album_ 形态
    tracks = dailyrec.normalize_recommend_local_covers(tracks)
    register_online_meta(tracks)
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.query_params.get("size") or 50)
    except (TypeError, ValueError):
        size = 50
    if size == -1:
        # -1 是"返回全部"的约定值，须在 <1 兜底之前归一，否则永远到不了全量分支
        size = max(len(tracks), 1)
    if size < 1:
        size = 50
    start = (page - 1) * size
    page_tracks = _stamp_online_favorite_state(
        tracks[start:start + size],
        await _online_favorite_set_for_user(user_guid),
    )
    response = JSONResponse(
        content=disguise_client_json({
            "code": 0,
            "msg": "ok",
            "data": {"list": page_tracks, "total": len(tracks), "sort": request.query_params.get("sort") or ""},
        })
    )
    if kind == "liked" and page_tracks:
        _mark_liked_response_fetched(user_guid, bundle)
    return response


# === album detail（在线曲目伪装专辑详情，issue #22）===
# 曲目 VO 的 album.guid 形如 "online:<src>:<id>:album"，disguise 后客户端拿到
# 官方 32-hex 形态；点击专辑时客户端请求官方专辑详情端点，原样转发官方必返回
# "无此专辑"。此处拦截分源适配：netease 经 musicbox 调真实专辑接口；musicdl/lx
# 从保留的搜索缓存/收藏/历史聚合同专辑名曲目合成；无法合成返回业务错误，
# 绝不透传官方"无此专辑"。官方专辑（guid 非 fake）原样转发不受影响。
#
# 取证说明：仓库内（proxy/static、webui-service/static、docs、tests）未找到客户端
# 专辑跳调端点的直接证据；官方 API 命名风格为 /music/api/v1/<资源>/detail?guid=
# （playlist/detail 同款），故按 /music/api/v1/album 前缀 + 携带 guid 参数保守
# 拦截——反解不到已登记伪装专辑的请求一律原样转发官方，行为与官方直连一致。


def _artist_names_joined(row: dict) -> str:
    """原生 netease 行的 ar/artists 列表 → "A / B" 拼接。"""
    ar = row.get("ar") or row.get("artists") or []
    if not isinstance(ar, list):
        return ""
    return " / ".join(str(a.get("name") or "") for a in ar if isinstance(a, dict) and a.get("name"))


def _album_detail_payload(album_guid: str, album_name: str, artist: str, tracks: list[dict]) -> dict:
    """官方专辑详情 VO：字段结构对齐 track VO 的 artists/album 对象风格。"""
    ts = int(time.time())
    artist_name = str(artist or "").strip() or "未知艺术家"
    artists_list = [{
        "guid": f"{album_guid}:artist",
        "name": artist_name,
        "coverId": None,
        "createdAt": ts,
        "updatedAt": ts,
    }]
    # 封面取第一首曲目 guid（/static/cover 按曲目封面解析），无曲目回落专辑自身
    cover_id = str((tracks[0] or {}).get("guid") or album_guid) if tracks else album_guid
    album_obj = {
        "guid": album_guid,
        "name": str(album_name or "").strip() or "未知专辑",
        "artists": artists_list,
        "coverId": cover_id,
        "releaseDate": None,
        "barcode": None,
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": len(tracks),
        "tracks": dailyrec.stamp_playlist_tracks(tracks),
    }
    return {"code": 0, "msg": "ok", "data": album_obj}


async def _netease_album_detail_payload(request: Request, entry: dict) -> dict | None:
    """netease 专辑：曲目详情解析真实专辑 ID，经 musicbox /api/v1/album/{id} 拉曲目列表。

    entry 带 album_id（/search/album 在线专辑登记）时跳过 song/info 二跳直达。
    """
    # issue #57：网易云歌单常驻模式下播放/歌词已按 _netease_runtime_usable 放行，
    # 专辑详情若仍只看 netease_enabled，常驻用户点网易曲目专辑页必然打不开。
    if not _netease_runtime_usable():
        return None
    netease_client = get_netease_client(request.app)
    musicbox_client = netease_client
    track_guid = str(entry.get("track_guid") or "")
    album_id = str(entry.get("album_id") or "")
    album_name = str(entry.get("album") or "")
    cover_url = ""
    if not album_id:
        song_id = song_id_from_online_guid(track_guid).rsplit(":", 1)[-1]
        try:
            r = await netease_client.get(f"/api/v1/song/{song_id}/info", timeout=10.0)
            if r.status_code == 200:
                body = r.json()
                if isinstance(body, dict) and body.get("ok") is not False:
                    data = body.get("data")
                    if isinstance(data, dict):
                        al = data.get("al") if isinstance(data.get("al"), dict) else {}
                        album_id = str(al.get("id") or "")
                        album_name = album_name or str(al.get("name") or "")
                        cover_url = str(al.get("picUrl") or "")
        except Exception as e:
            logger.warning("musicbox song info for album detail failed (%s): %s", track_guid, e)
    if not album_id:
        return None

    rows: list = []
    try:
        r = await musicbox_client.get(f"/api/v1/album/{album_id}", timeout=25.0)
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict):
                rows = body.get("data") if isinstance(body.get("data"), list) else []
            elif isinstance(body, list):
                rows = body
    except Exception as e:
        logger.warning("musicbox album detail failed for %s: %s", album_id, e)

    # 行归一化：兼容 dig_info 形状（song_name/artist/duration 秒）与原生形状（name/ar/dt 毫秒）
    items: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("song_id") or row.get("id") or "")
        if not sid:
            continue
        title = str(row.get("song_name") or row.get("name") or "")
        artist = str(row.get("artist") or "") or _artist_names_joined(row)
        try:
            dur_f = float(row.get("duration") or row.get("dt") or 0)
        except (TypeError, ValueError):
            dur_f = 0.0
        items.append({
            "id": f"netease:{sid}",
            "source": "netease",
            "title": title,
            "artist": artist,
            "album": album_name,
            "duration_s": dur_f / 1000.0 if dur_f > 10000 else dur_f,
            "ext": "flac" if (row.get("has_sq") or row.get("sq") or row.get("has_hr")) else "mp3",
            "cover_url": cover_url,
        })
    if not items:
        return None
    tracks = [build_online_track(it) for it in items]
    # issue #57：专辑页曲目同样登记 guid→真实标签，从专辑页点播的关键词型曲目
    # 解析时才有 songInfo 兜底（与收藏/推荐/历史出口对齐，防 #49 型重启丢映射）
    register_online_meta(tracks)
    return _album_detail_payload(f"{track_guid}:album", album_name, str(tracks[0].get("artist") or ""), tracks)


def _user_album_snapshots(user_guid: str) -> list[dict]:
    """当前用户的收藏/播放历史/歌单附加曲目快照（仅本用户，绝不扫其他用户数据）。"""
    out: list[dict] = []
    for loader in (load_online_favorites, dailyrec.load_online_play_history):
        try:
            for it in loader(user_guid) or []:
                snapshot = it.get("track") if isinstance(it, dict) and isinstance(it.get("track"), dict) else None
                if snapshot:
                    out.append(snapshot)
        except Exception:
            continue
    try:
        for bucket in load_playlist_tracks(user_guid).values():
            for it in bucket:
                snapshot = it.get("track") if isinstance(it, dict) and isinstance(it.get("track"), dict) else None
                if snapshot:
                    out.append(snapshot)
    except Exception:
        pass
    return out


def _normalize_album_candidate(it: dict) -> dict:
    """聚合候选归一为 info 形状：VO 快照还原，搜索条目原样。"""
    if isinstance(it.get("artists"), list) or isinstance(it.get("audioSpec"), dict):
        return _snapshot_to_info(it)
    return dict(it)


async def _aggregate_album_detail_payload(request: Request, entry: dict) -> dict | None:
    """musicdl/lx 专辑：无真实专辑接口，从内存搜索缓存 + 当前用户收藏/历史聚合同名曲目合成。"""
    album_name = str(entry.get("album") or "").strip()
    src = str(entry.get("source") or "")
    track_guid = str(entry.get("track_guid") or "")
    if not album_name:
        # 无专辑名无法按专辑聚合（搜索结果常缺专辑字段），走业务错误
        return None

    anchor = entry.get("item") if isinstance(entry.get("item"), dict) else {}
    candidates: list[dict] = [anchor] if anchor else []
    # ① 内存搜索缓存：音源目录数据，与用户身份无关
    _clean_search_cache()
    for cache_entry in _SEARCH_CACHE.values():
        for it in cache_entry.get("items") or []:
            if isinstance(it, dict):
                candidates.append(it)
    # ② 当前用户的收藏/历史/歌单附加快照（探测失败则跳过磁盘源，只用缓存）
    upstream_client = get_upstream_client(request.app)
    try:
        is_authed, user_guid, _resp = await _probe_upstream_auth(request, upstream_client)
    except Exception:
        is_authed, user_guid = False, ""
    if is_authed and user_guid:
        candidates.extend(_user_album_snapshots(user_guid))

    infos: list[dict] = []
    seen_guids: set[str] = set()
    for it in candidates:
        if not isinstance(it, dict) or not it:
            continue
        try:
            g = online_guid_from_item(it)
        except Exception:
            continue
        if not g or not is_online_guid(g) or g in seen_guids:
            continue
        if source_from_online_guid(g) != src:
            continue
        info = _normalize_album_candidate(it)
        if str(info.get("album") or "").strip() != album_name:
            continue
        seen_guids.add(g)
        infos.append(info)
    if not infos:
        return None
    tracks = [build_online_track(info) for info in infos]
    return _album_detail_payload(f"{track_guid}:album", album_name, str(tracks[0].get("artist") or ""), tracks)


# 专辑详情合成缓存（fake guid → (过期时间, payload)）：客户端进专辑页会先调
# /album/detail 再调 /track/album-detail/list，避免同专辑合成两次；TTL 短，仅省重复请求
_ALBUM_PAYLOAD_CACHE: dict[str, tuple[float, dict]] = {}
_ALBUM_PAYLOAD_TTL_S = 120.0


async def _synthesize_album_payload(request: Request, entry: dict, raw_guid: str) -> "dict | None":
    """按源合成专辑详情 payload（带 120s TTL 缓存）；合成失败返回 None。"""
    now = time.monotonic()
    cached = _ALBUM_PAYLOAD_CACHE.get(raw_guid)
    if cached and cached[0] > now:
        return cached[1]
    src = str(entry.get("source") or "")
    payload = None
    try:
        if src == "netease":
            payload = await _netease_album_detail_payload(request, entry)
        elif src == "lx" and entry.get("album_id"):
            payload = await _lx_album_detail_payload(entry)
        else:
            payload = await _aggregate_album_detail_payload(request, entry)
    except Exception as e:
        logger.warning("album detail adapt failed for %s: %s", raw_guid, e)
    if payload is not None:
        if len(_ALBUM_PAYLOAD_CACHE) > 256:
            _ALBUM_PAYLOAD_CACHE.clear()
        _ALBUM_PAYLOAD_CACHE[raw_guid] = (now + _ALBUM_PAYLOAD_TTL_S, payload)
    return payload


def _album_list_envelope(request: Request, tracks: list[dict]) -> dict:
    """官方专辑曲目列表信封：与 /track/playlist-detail/list 同款 {list,total,sort}。"""
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.query_params.get("size") or 50)
    except (TypeError, ValueError):
        size = 50
    if size == -1:
        size = max(len(tracks), 1)
    if size < 1:
        size = 50
    start = (page - 1) * size
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            "list": tracks[start:start + size],
            "total": len(tracks),
            "sort": request.query_params.get("sort") or "",
        },
    }


@app.api_route("/music/api/v1/album", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/album/{subpath:path}", methods=["GET", "HEAD"])
async def album_detail(request: Request, subpath: str = ""):
    if subpath == "artist-detail/list":
        return await album_artist_detail_list(request)
    raw_guid = str(
        request.query_params.get("guid")
        or request.query_params.get("albumGUID")
        or request.query_params.get("albumGuid")
        or request.query_params.get("id")
        or request.query_params.get("albumId")
        or ""
    ).strip()
    entry = resolve_fake_album(raw_guid)
    if entry is None:
        # 官方专辑或未知 guid：原样转发官方，官方专辑请求不受影响
        return await forward_to_upstream(request, get_upstream_client(request.app))

    payload = await _synthesize_album_payload(request, entry, raw_guid)
    if payload is not None:
        return JSONResponse(content=disguise_client_json(payload))
    logger.info("album detail not synthesizable: source=%s album=%r guid=%s", entry.get("source"), entry.get("album"), raw_guid)
    return JSONResponse(content={"code": -1, "msg": "该音源暂不支持专辑详情", "data": None})


@app.api_route("/music/api/v1/track/album-detail/list", methods=["GET", "HEAD"])
async def track_album_detail_list(request: Request):
    """专辑页曲目列表（官方 2.5 版客户端在 /album/detail 之后调用）。

    官方专辑原样透传；在线伪装专辑复用专辑详情合成结果分页下发，
    合成失败返回业务错误空列表，绝不透传官方"无此专辑"。
    """
    raw_guid = str(
        request.query_params.get("albumGUID")
        or request.query_params.get("albumGuid")
        or request.query_params.get("guid")
        or request.query_params.get("id")
        or ""
    ).strip()
    entry = resolve_fake_album(raw_guid)
    if entry is None:
        return await forward_to_upstream(request, get_upstream_client(request.app))

    payload = await _synthesize_album_payload(request, entry, raw_guid)
    if payload is None:
        return JSONResponse(content={"code": -1, "msg": "该音源暂不支持专辑详情", "data": None})
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    tracks = list(data.get("tracks") or [])
    return JSONResponse(content=disguise_client_json(_album_list_envelope(request, tracks)))


# === /search/album 在线专辑合并（issue #22，官方 2.5 版客户端专辑搜索 Tab）===
# 官方端点搜的是本地曲库专辑；这里透传官方结果后合并在线专辑：
#   - netease：musicbox type=album 真实专辑搜索，登记真实 album_id 直达详情
#   - musicdl/lx：无专辑接口，按关键词搜曲目后按"专辑名+源"聚合合成，
#     代表曲目 guid 注册伪装专辑（详情走聚合适配）
# 官方专辑永远排在前面；同名专辑（与官方结果撞名）不重复注入。

_ALBUM_SEARCH_LIMIT = 10


def _album_list_obj(album_guid: str, album_name: str, artist: str, cover_ref: str, track_count: int) -> dict:
    """专辑列表/搜索结果 VO（与 _album_detail_payload 同字段风格，无 tracks）。"""
    ts = int(time.time())
    artist_name = str(artist or "").strip() or "未知艺术家"
    return {
        "guid": album_guid,
        "name": str(album_name or "").strip() or "未知专辑",
        "artists": [{
            "guid": f"{album_guid}:artist",
            "name": artist_name,
            "coverId": None,
            "createdAt": ts,
            "updatedAt": ts,
        }],
        "coverId": cover_ref or album_guid,
        "releaseDate": None,
        "barcode": None,
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": int(track_count or 0),
    }


# === /search/artist 在线歌手合并与歌手详情（issue #141）===
_ARTIST_SEARCH_LIMIT = 10


def _artist_count(*values: Any) -> int | None:
    for value in values:
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
            return int(value)
    return None


def _artist_public_card(row: dict) -> dict:
    return dict(row, trackCount=_artist_count(row.get("trackCount")) or 0,
                albumCount=_artist_count(row.get("albumCount")) or 0)


def _artist_list_obj(
    source: str,
    platform: str,
    artist_id: str,
    name: str,
    cover_url: str = "",
    album_count: Any = None,
    track_count: Any = None,
) -> dict:
    real = artist_real_guid(source, platform, artist_id)
    fake = register_fake_artist(
        real,
        source=source,
        platform=platform,
        artist_id=artist_id,
        name=name,
        cover_url=cover_url,
    )
    return {
        "guid": fake,
        "name": name,
        "coverId": fake,
        "albumCount": _artist_count(album_count),
        "trackCount": _artist_count(track_count),
    }


def _lx_catalog_platforms() -> list[str]:
    selected = [str(value or "").lower() for value in (CONF.get("lx_sources") or [])]
    return [platform for platform in ("tx", "wy") if not selected or platform in selected]


async def _netease_artist_search_rows(keyword: str, limit: int) -> list[dict]:
    if not CONF.get("netease_enabled") or not _netease_runtime_usable():
        return []
    client = get_netease_client(app)
    try:
        response = await client.get(
            "/api/v1/search",
            params={"keyword": keyword, "type": "artist", "limit": max(limit, 5)},
            timeout=8.0,
        )
    except Exception as error:
        logger.debug("netease artist search failed: %s", error)
        return []
    if response.status_code != 200:
        return []
    try:
        body = response.json()
    except Exception:
        return []
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        artist_id = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if not artist_id or artist_id in ("0", "None") or not name or artist_id in seen:
            continue
        seen.add(artist_id)
        out.append(_artist_list_obj(
            "netease", "", artist_id, name,
            str(row.get("picUrl") or row.get("img1v1Url") or ""),
            _artist_count(row.get("albumSize"), row.get("albumCount")),
            _artist_count(row.get("musicSize"), row.get("trackCount")),
        ))
        if len(out) >= limit:
            break
    return out


async def _lx_artist_search_rows(keyword: str, limit: int) -> list[dict]:
    platforms = _lx_catalog_platforms()
    if not CONF.get("lx_enabled") or not platforms:
        return []
    try:
        response = await get_lx_client(app).get(
            "/api/v1/catalog/search",
            params={
                "kind": "artist", "q": keyword, "sources": ",".join(platforms),
                "page": 1, "limit": max(limit, 5),
            },
            timeout=8.0,
        )
    except Exception as error:
        logger.debug("lx artist search failed: %s", error)
        return []
    if response.status_code != 200:
        return []
    try:
        body = response.json()
    except Exception:
        return []
    rows = body.get("items") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return []
    by_platform: dict[str, list[dict]] = {platform: [] for platform in platforms}
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        platform = str(row.get("lx_source") or "").lower()
        artist_id = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        identity = (platform, artist_id)
        if platform not in platforms or not artist_id or not name or identity in seen:
            continue
        seen.add(identity)
        by_platform[platform].append(_artist_list_obj(
            "lx", platform, artist_id, name, str(row.get("pic_url") or ""),
            row.get("album_count"), row.get("track_count"),
        ))
    return _interleave_online_rows(list(by_platform.values()), limit)


def _interleave_online_rows(parts: list[list[dict]], limit: int) -> list[dict]:
    queues = [list(part) for part in parts]
    out: list[dict] = []
    seen: set[str] = set()
    while queues and len(out) < limit:
        progressed = False
        for queue in list(queues):
            if not queue:
                queues.remove(queue)
                continue
            row = queue.pop(0)
            progressed = True
            identity = str(row.get("guid") or "")
            if not identity or identity in seen:
                continue
            seen.add(identity)
            out.append(row)
            if len(out) >= limit:
                break
        if not progressed:
            break
    return out


async def _online_artist_search(keyword: str, limit: int) -> list[dict]:
    netease_rows, lx_rows = await asyncio.gather(
        _artist_optional(_netease_artist_search_rows(keyword, limit), 7.5, []),
        _artist_optional(_lx_artist_search_rows(keyword, limit), 7.5, []),
        return_exceptions=True,
    )
    parts: list[list[dict]] = []
    for part in (netease_rows, lx_rows):
        if isinstance(part, BaseException):
            logger.debug("online artist search branch failed: %s", part)
        else:
            parts.append(part)
    rows = _interleave_online_rows(parts, limit)
    _remember_searched_artists(rows)
    return rows


_ARTIST_POOL_TTL_S = 120.0
_ARTIST_POOL_ERR_TTL_S = 5.0
_ARTIST_POOL_MAX_ENTRIES = 64
_ARTIST_POOL_MAX_BUILDERS = 8
# 首个搜索请求的等待上限，与加入合并核验之前一致：核验与合并目录在后台任务里继续
# 构建，超时先返回未合并的结果，后续请求再拿到合并后的结果。
_ARTIST_POOL_WAIT_S = 8.0
_ARTIST_POOL_BUILD_TIMEOUT_S = 8.0
# 外部公开库核验只等有限时间；超时后查询在后台继续并写入缓存，下次搜索直接复用。
_ARTIST_PUBLIC_WAIT_S = 5.0
_artist_pool_cache: OrderedDict[tuple, dict] = OrderedDict()
_artist_pool_lock = asyncio.Lock()


def _sweep_artist_pool(now: float) -> None:
    for key in list(_artist_pool_cache):
        entry = _artist_pool_cache[key]
        task = entry.get("task")
        if task is not None and task.done():
            _artist_pool_cache.pop(key, None)
            continue
        if task is None and now >= entry.get("expires", 0.0):
            _artist_pool_cache.pop(key, None)
    while len(_artist_pool_cache) > _ARTIST_POOL_MAX_ENTRIES:
        _artist_pool_cache.popitem(last=False)


async def _build_paged_artist_pool(request: Request, keyword: str, user_guid: str, entry: dict,
                                   official: list[dict], total: int, start: int) -> None:
    items: list[dict] = []
    overlays = {}
    try:
        items = await _artist_optional(
            _online_artist_search(keyword, _ARTIST_SEARCH_LIMIT), _ARTIST_POOL_BUILD_TIMEOUT_S, [],
        )
        # 在线结果先落池：核验还没完成时，等待超时的请求也能拿到未合并的在线歌手。
        entry["online"] = items
        items, overlays = await _prepare_artist_search(request, user_guid, items, official, total, start)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        # 合并核验只是在线搜索的增强：核验出错时退回未合并的在线结果，不整组清空。
        logger.warning("artist search merge skipped: %s", type(error).__name__)
        overlays = {}
        items = [_artist_public_card(row) for row in items]
    entry["items"] = items
    entry["overlays"] = overlays
    entry["expires"] = asyncio.get_running_loop().time() + (
        _ARTIST_POOL_TTL_S if items else _ARTIST_POOL_ERR_TTL_S)
    entry["task"] = None


async def _get_paged_artist_pool(request: Request, keyword: str, user_guid: str,
                                 official: list[dict], total: int, start: int) -> tuple[list[dict], dict]:
    key = (_search_scope(request), user_guid, keyword, total)
    now = asyncio.get_running_loop().time()
    async with _artist_pool_lock:
        _sweep_artist_pool(now)
        entry = _artist_pool_cache.get(key)
        if entry is not None and entry.get("task") is None:
            if now < entry.get("expires", 0.0):
                return entry["items"], entry["overlays"]
            _artist_pool_cache.pop(key, None)
            entry = None
        if entry is None:
            if sum(1 for item in _artist_pool_cache.values() if item.get("task")) >= _ARTIST_POOL_MAX_BUILDERS:
                return [], {}
            entry = {"task": None, "items": [], "expires": 0.0}
            _artist_pool_cache[key] = entry
            entry["task"] = asyncio.create_task(
                _build_paged_artist_pool(request, keyword, user_guid, entry, official, total, start),
            )
        task = entry["task"]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=_ARTIST_POOL_WAIT_S)
    except asyncio.TimeoutError:
        return [_artist_public_card(row) for row in entry.get("online") or []], {}
    return entry["items"], entry["overlays"]


async def _artist_search_results(request: Request, keyword: str, official: list[dict],
                                 total: int, start: int) -> tuple[list[dict], list[dict], Response | None]:
    if not keyword:
        return official, [], None
    is_authed, user_guid, auth_response = await _probe_upstream_auth(request, get_upstream_client(request.app))
    if not is_authed or not user_guid or user_guid == "shared":
        return official, [], auth_response
    pool, overlays = await _get_paged_artist_pool(request, keyword, user_guid, official, total, start)
    return [dict(row, **overlays.get(row.get("guid"), {})) for row in official], pool, None


async def _search_artist_paged(
    request: Request, envelope: dict, headers: dict, keyword: str, page: int, size: int
) -> Response:
    data = envelope.get("data")
    raw_list = data.get("list") if isinstance(data, dict) else None
    official_total = data.get("total") if isinstance(data, dict) else None
    if (not isinstance(raw_list, list) or not isinstance(official_total, int)
            or official_total < 0):
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)
    official = [row for row in raw_list if isinstance(row, dict)]
    start = (page - 1) * size
    if start >= official_total and official:
        official = []
    if len(official) > size:
        official = official[start:start + size]
    if len(official) < size and start + len(official) < official_total:
        data["list"] = official
        data["total"] = official_total
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)

    official, pool, auth_response = await _artist_search_results(
        request, keyword, official, official_total, start,
    )
    if auth_response is not None:
        return auth_response
    lo, hi = playlistsearch.online_bounds(page, size, official_total)
    data["list"] = official + pool[lo:hi]
    data["total"] = official_total + len(pool)
    return JSONResponse(content=disguise_client_json(envelope), headers=headers)


@app.api_route("/music/api/v1/search/artist", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/search/artist/{subpath:path}", methods=["GET", "HEAD"])
async def search_artist(request: Request, subpath: str = ""):
    envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
    if not isinstance(envelope, dict):
        return envelope
    headers = envelope.pop("_ext_headers", {}) or {}
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    keyword = extract_keyword(request)
    page_raw = request.query_params.get("page")
    size_raw = request.query_params.get("size")
    if page_raw is not None or size_raw is not None:
        try:
            page = int(page_raw) if page_raw else 1
            size = int(size_raw) if size_raw else 24
        except (TypeError, ValueError):
            page = size = 0
        if page >= 1 and 1 <= size <= 100:
            return await _search_artist_paged(request, envelope, headers, keyword, page, size)
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)

    data = envelope.get("data")
    rows = data.get("list") if isinstance(data, dict) else None
    official = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    total = data.get("total") if isinstance(data, dict) else None
    total = total if type(total) is int and total >= len(official) else len(official)
    official, online, auth_response = await _artist_search_results(request, keyword, official, total, 0)
    if auth_response is not None:
        return auth_response
    if isinstance(rows, list) or online:
        if not isinstance(data, dict):
            data = envelope["data"] = {}
        data["list"] = official + online
        data["total"] = total + len(online)
    return JSONResponse(content=disguise_client_json(envelope), headers=headers)


async def _artist_source_payload(
    client: httpx.AsyncClient, path: str, params: dict, timeout: float
) -> dict:
    try:
        response = await client.get(path, params=params, timeout=timeout)
        if response.status_code == 200:
            body = response.json()
            if isinstance(body, dict) and body.get("ok") is not False:
                return body
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        logger.debug("artist source request failed: %s", type(error).__name__)
    return {}


def _artist_io_gate(application) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    state = application.state
    if getattr(state, "artist_io_loop", None) is not loop:
        state.artist_io_loop = loop
        state.artist_io_gate = asyncio.Semaphore(4)
    return state.artist_io_gate


async def _artist_official_data(request: Request, path: str, params) -> dict:
    try:
        headers = copy_incoming_headers(request)
        if "authx" in headers:
            headers["authx"] = authx_header(path)
        async with _artist_io_gate(request.app):
            response = await get_upstream_client(request.app).get(
                path, headers=headers, params=params, timeout=5.0,
            )
        body = response.json()
        if (response.status_code == 200 and isinstance(body, dict) and body.get("code") == 0
                and isinstance(body.get("data"), dict)):
            return body["data"]
    except (httpx.HTTPError, ValueError):
        pass
    return {}


def _artist_provider(entry: dict) -> tuple[str, str, str] | None:
    source, platform, artist_id = (str(entry.get(key) or "")
                                  for key in ("source", "platform", "artist_id"))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", artist_id) or artist_id == "0":
        return None
    if source == "netease" and not platform and CONF.get("netease_enabled") and _netease_runtime_usable():
        return source, platform, artist_id
    if source == "lx" and CONF.get("lx_enabled") and platform in _lx_catalog_platforms():
        return source, platform, artist_id
    return None


async def _artist_online_page(application, entry: dict, kind: str,
                              page: int, size: int, order: str = "hot") -> dict:
    provider = _artist_provider(entry)
    if not provider:
        return {}
    source, platform, artist_id = provider
    params: dict[str, int | str] = {"page": page, "limit": size}
    if kind == "tracks":
        params["order"] = order
    if source == "netease":
        params["offset"] = (page - 1) * size
        client = get_netease_client(application)
        path = f"/api/v1/artist/{artist_id}/{kind}"
    else:
        params.update(source=platform, id=artist_id)
        client = get_lx_client(application)
        path = f"/api/v1/catalog/artist/{kind}"
    async with _artist_io_gate(application):
        body = await _artist_source_payload(client, path, params, 20.0 if source == "netease" else 25.0)
    return dict(body, rows=body.get("data" if source == "netease" else "items"))


def _artist_online_track_count(entry: dict, body: dict, reported: int | None = None) -> int | None:
    rows, total = body.get("rows"), _artist_count(body.get("total"))
    if not isinstance(rows, list) or total is None or total < len(rows):
        return None
    if entry["source"] == "lx" and body.get("complete") is not True and total != reported:
        return None
    return total


async def _native_artist_payload(entry: dict) -> dict | None:
    provider = _artist_provider(entry)
    if not provider:
        return None
    source, platform, artist_id = provider
    client = get_netease_client(app) if source == "netease" else get_lx_client(app)
    if source == "netease":
        path = f"/api/v1/artist/{artist_id}"
        params: dict = {"limit": 1}
    else:
        path = "/api/v1/catalog/artist"
        params = {"source": platform, "id": artist_id}
    async with _artist_io_gate(app):
        body = await _artist_source_payload(client, path, params, 10.0)
    artist = body.get("artist")
    if not isinstance(artist, dict) or not artist.get("id"):
        return None
    if source == "netease":
        name = str(artist.get("name") or entry.get("name") or "").strip()
        if not name:
            return None
        register_fake_artist(
            str(entry.get("real_guid") or artist_real_guid(source, platform, artist_id)),
            source=source, platform=platform, artist_id=artist_id, name=name,
            cover_url=str(artist.get("picUrl") or artist.get("img1v1Url") or ""),
        )
        return _artist_list_obj(
            source, platform, artist_id, name,
            str(artist.get("picUrl") or artist.get("img1v1Url") or ""),
            artist.get("albumSize"), artist.get("musicSize"),
        )
    return _artist_list_obj(
        "lx", platform, str(artist.get("id")), str(artist.get("name") or ""),
        str(artist.get("pic_url") or ""), artist.get("album_count"),
        artist.get("track_count"),
    )


async def _enrich_artist_card(application, row: dict, entry: dict, *, detail: dict | None = None) -> dict:
    if row.get("trackCount") and row.get("albumCount") is not None:
        return row
    if detail is None:
        detail = await _native_artist_payload(entry) or {}
    albums = _artist_count(row.get("albumCount"), detail.get("albumCount"))
    tracks = row.get("trackCount") or detail.get("trackCount")
    if not tracks:
        body = await _artist_online_page(application, entry, "tracks", 1, 1)
        tracks = _artist_online_track_count(entry, body)
    return dict(row, trackCount=tracks, albumCount=albums)


def _artist_catalog_identity(entry: dict) -> tuple[str, str]:
    source, platform, artist_id = (entry[key] for key in ("source", "platform", "artist_id"))
    if (source == "netease" or platform == "wy") and re.fullmatch(r"[1-9][0-9]*", artist_id):
        return "wy", artist_id
    return platform or source, artist_id


def _artist_provider_rank(entry: dict) -> int:
    return {("netease", ""): 0, ("lx", "wy"): 1, ("lx", "tx"): 2}[(entry["source"], entry["platform"])]


def _artist_recording(row: dict, subject: str, artist_id: str, *, online: bool) -> tuple | None:
    title = localmatch.title_key(row.get("title") or "")
    album = localmatch.title_key(_album_name_from_obj(row))
    if not title or not album:
        return None
    credits = row.get("artists")
    if isinstance(credits, list) and credits:
        if any(not isinstance(credit, dict) or not credit.get("name") for credit in credits):
            return None
        names = tuple(sorted(localmatch.normalize_text(credit["name"]) for credit in credits))
        subject_ids = {str(credit.get("id" if online else "guid") or "")
                       for credit in credits if localmatch.normalize_text(credit["name"]) == subject}
        subject_ids.difference_update(("", "0", "None"))
        if subject_ids and subject_ids != {artist_id}:
            return None
    else:
        names = tuple(sorted(localmatch.split_artist_set(row.get("artist") or "")))
        if online and row.get("artist_id") not in (None, "", "0", 0, artist_id):
            return None
    if subject not in names or names.count(subject) != 1:
        return None
    spec = row.get("audioSpec")
    try:
        duration = float(row.get("duration_s") or 0) if online else float(
            row.get("duration") or row.get("durationMs") or row.get("duration_ms")
            or (spec.get("duration") if isinstance(spec, dict) else 0) or 0) / 1000
    except (TypeError, ValueError):
        return None
    if not math.isfinite(duration) or duration <= 0:
        return None
    return (title, album, names, localmatch.normalize_text(row.get("version") or "")), duration


def _artist_recording_pairs(local: list[dict], online: list[dict],
                            card: dict, entry: dict, *, solo: bool = False) -> dict[int, int]:
    subject = localmatch.normalize_text(card.get("name") or "")
    local_groups: dict[tuple, list[tuple[int, float]]] = {}
    online_groups: dict[tuple, list[tuple[int, float]]] = {}
    for rows, groups, artist_id, is_online in (
        (local, local_groups, card["guid"], False),
        (online, online_groups, entry["artist_id"], True),
    ):
        for index, row in enumerate(rows):
            recording = _artist_recording(row, subject, artist_id, online=is_online)
            if recording is None:
                continue
            key, duration = recording
            if not solo or key[2] == (subject,):
                groups.setdefault(key, []).append((index, duration))
    pairs = {}
    for key, candidates in online_groups.items():
        targets = local_groups.get(key, [])
        if not targets or max(len(candidates), len(targets)) > 32:
            continue
        for remote_index, remote_duration in candidates:
            matches = [(index, duration) for index, duration in targets
                       if abs(duration - remote_duration) <= 2]
            if len(matches) == 1:
                local_index, local_duration = matches[0]
                if sum(abs(duration - local_duration) <= 2 for _, duration in candidates) == 1:
                    pairs[remote_index] = local_index
    return pairs


def _artist_identity_proven(card: dict, entry: dict, local: list[dict], online: list[dict],
                            trusted_ids: frozenset[tuple[str, str]] = frozenset()) -> bool:
    subject = localmatch.normalize_text(card.get("name") or "")
    if not subject or subject != localmatch.normalize_text(entry.get("name") or ""):
        return False
    pairs = _artist_recording_pairs(local, online, card, entry, solo=True)
    if pairs and _artist_catalog_identity(entry) in trusted_ids:
        return True
    titles = {localmatch.title_key(online[index]["title"]) for index in pairs}
    albums = {localmatch.title_key(_album_name_from_obj(online[index])) for index in pairs}
    return len(titles) >= 3 and len(albums) >= 2


def _artist_verified_edges(matches: dict[tuple[str, str], set[str]]) -> set[tuple[tuple[str, str], str]]:
    inverse: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for identity, local_guids in matches.items():
        for guid in local_guids:
            inverse.setdefault((identity[0], guid), set()).add(identity)
    return {(identity, guid) for identity, local_guids in matches.items() if len(local_guids) == 1
            for guid in local_guids if len(inverse[identity[0], guid]) == 1}


_ARTIST_CATALOG_PAGE_SIZE = 100
_ARTIST_TRACK_LIMIT = 2000
_ARTIST_ALBUM_LIMIT = 200
_ARTIST_MERGE_PATH = os.path.join(_HOME, "cache", "artist_merge_bindings.json")
_ARTIST_MERGE_TTL = 86400
# 合并目录在内存中的有效期。重建需逐页拉取本地与在线曲目（实测 2–5 秒），有效期太短
# 会让每次隔一会儿再打开歌手都要等重建；曲库变化后最迟这段时间内或下次搜索时刷新。
_ARTIST_CATALOG_TTL_S = 1800.0
_artist_public_builders: dict[str, asyncio.Task] = {}
_artist_merge_bindings: dict[str, dict] | None = None
_artist_catalogs: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_artist_catalog_builders: dict[str, asyncio.Task] = {}


async def _artist_local_page(request: Request, guid: str, kind: str, page: int,
                             size: int = _ARTIST_CATALOG_PAGE_SIZE) -> dict:
    path = f"/music/api/v1/{kind}/artist-detail/list"
    params = {"artistGUID": guid, "page": page, "size": size}
    return await _artist_official_data(request, path, params)


def _artist_track_isrc(track_guid: str, artist_guid: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{32}", track_guid) or not re.fullmatch(r"[0-9a-fA-F]{32}", artist_guid):
        return ""
    try:
        with dailyrec._music_db(str(CONF["music_db"])) as conn:
            row = conn.execute(
                "SELECT t.isrc FROM track t JOIN track_artist ta ON ta.track_id=t.id "
                "JOIN artist a ON a.id=ta.artist_id WHERE t.guid=? AND a.guid=? "
                "AND t.is_audio_file_deleted=0 AND t.is_admin_deleted=0",
                (track_guid, artist_guid),
            ).fetchone()
        return artist_identity.normalize_isrc(row[0]) if row else ""
    except (OSError, sqlite3.Error):
        return ""


async def _artist_public_evidence(card: dict, page: dict) -> frozenset[tuple[str, str]]:
    rows = page.get("list")
    if not isinstance(rows, list) or not 0 < len(rows) <= 2 or page.get("total") != len(rows):
        return frozenset()
    subject = localmatch.normalize_text(card.get("name") or "")
    evidence = []
    for track in rows:
        if not isinstance(track, dict):
            continue
        recording = _artist_recording(track, subject, card["guid"], online=False)
        if recording is None or recording[0][2] != (subject,):
            continue
        isrc = artist_identity.normalize_isrc(track.get("isrc"))
        if not isrc:
            isrc = await asyncio.to_thread(_artist_track_isrc, str(track.get("guid") or ""), card["guid"])
        if isrc:
            result = await artist_identity.public_artist_ids(isrc)
            if result and localmatch.title_key(result[0]) == recording[0][0]:
                evidence.append(result[1])
    return frozenset.intersection(*evidence) if evidence else frozenset()


async def _trusted_artist_ids(card: dict, page: dict) -> frozenset[tuple[str, str]]:
    """外网核验限时等待：等不到就按无外部证据处理，同一歌手的查询在后台继续。"""
    guid = card["guid"]

    def finished(task: asyncio.Task) -> None:
        _artist_public_builders.pop(guid, None)
        if not task.cancelled() and task.exception() is not None:
            logger.debug("artist public evidence failed: %s", type(task.exception()).__name__)

    task = _artist_public_builders.get(guid)
    if task is None:
        task = asyncio.create_task(_artist_public_evidence(card, page))
        _artist_public_builders[guid] = task
        task.add_done_callback(finished)
    try:
        async with asyncio.timeout(_ARTIST_PUBLIC_WAIT_S):
            return await asyncio.shield(task)
    except TimeoutError:
        return frozenset()


def _artist_track_infos(entry: dict, rows: list) -> list[dict]:
    if entry["source"] == "netease":
        return [info for row in rows if isinstance(row, dict)
                for info in [_netease_artist_track_info(row)] if info]
    return [row for row in rows if isinstance(row, dict)
            and row.get("id") and str(row.get("lx_source") or "").lower() == entry["platform"]]


def _artist_album_id(row: dict, *, online: bool) -> str:
    value = (row.get("album_id") or row.get("id")) if online else row.get("guid")
    return str(value or "")


async def _collect_artist_pages(fetch: Callable, first: dict, rows_key: str,
                                id_of: Callable, limit: int) -> list[dict] | None:
    total = first.get("total")
    if type(total) is not int or not 0 <= total <= limit:
        return None
    size = _ARTIST_CATALOG_PAGE_SIZE
    page_count = max(1, (total + size - 1) // size)
    if not isinstance(first.get(rows_key), list) or len(first[rows_key]) != min(total, size):
        return None
    pages = [first, *await asyncio.gather(*(fetch(page) for page in range(2, page_count + 1)))]
    rows = []
    seen = set()
    for page, payload in enumerate(pages):
        part = payload.get(rows_key)
        if (payload.get("total") != total or not isinstance(part, list)
                or len(part) != min(total - page * size, size)):
            return None
        for row in part:
            key = id_of(row) if isinstance(row, dict) else None
            if not key or key in ("0", "None") or key in seen:
                return None
            seen.add(key)
            rows.append(row)
    return rows


def _artist_album_groups(tracks: list[dict], *, online: bool) -> dict[str, set[int]]:
    groups: dict[str, set[int]] = {}
    for index, row in enumerate(tracks):
        album = row.get("album")
        key = row.get("album_id") if online else album.get("guid") if isinstance(album, dict) else None
        if key:
            groups.setdefault(str(key), set()).add(index)
    return groups


def _artist_duplicate_albums(local_albums: list[dict], online_albums: list[dict],
                             local_tracks: list[dict], online_tracks: list[dict],
                             pairs: dict[int, int], subject: str) -> set[str]:
    def compatible_credits(album):
        credits = album.get("artists")
        names = ({localmatch.normalize_text(credit["name"]) for credit in credits
                  if isinstance(credit, dict) and credit.get("name")} if isinstance(credits, list)
                 else localmatch.split_artist_set(album.get("artist") or album.get("artistName") or ""))
        return not names or names == {subject}

    local_groups = _artist_album_groups(local_tracks, online=False)
    online_groups = _artist_album_groups(online_tracks, online=True)
    local_editions: dict[tuple, list[str]] = {}
    for album in local_albums:
        guid = album["guid"]
        tracks = local_groups.get(guid, set())
        title = localmatch.title_key(album.get("name") or "")
        if (tracks and title and compatible_credits(album)
                and _artist_count(album.get("trackCount")) == len(tracks)):
            local_editions.setdefault((title, frozenset(tracks)), []).append(guid)
    candidates: dict[tuple, list[str]] = {}
    for album in online_albums:
        album_id = _artist_album_id(album, online=True)
        tracks = online_groups.get(album_id, set())
        title = localmatch.title_key(album.get("name") or album.get("album_name") or "")
        if (tracks and title and compatible_credits(album) and tracks <= pairs.keys()
                and _artist_count(album.get("track_count"), album.get("size")) == len(tracks)):
            key = (title, frozenset(pairs[index] for index in tracks))
            candidates.setdefault(key, []).append(album_id)
    return {ids[0] for key, ids in candidates.items()
            if len(ids) == 1 and len(local_editions.get(key, ())) == 1}


async def _build_artist_catalog(request: Request, card: dict, entry: dict,
                                local_first: dict, online_first: dict,
                                reported_tracks: int | None = None,
                                trusted_ids: frozenset[tuple[str, str]] = frozenset()) -> dict | None:
    guid = card["guid"]
    size = _ARTIST_CATALOG_PAGE_SIZE
    online_total = _artist_online_track_count(entry, online_first, reported_tracks)
    if online_total is None or online_total > _ARTIST_TRACK_LIMIT:
        return None
    local_album_first, online_album_first = await asyncio.gather(
        _artist_local_page(request, guid, "album", 1),
        _artist_online_page(request.app, entry, "albums", 1, size),
    )
    if entry["source"] == "lx" and online_album_first.get("total_known") is not True:
        return None
    local_tracks, local_albums, online_rows, online_albums = await asyncio.gather(
        _collect_artist_pages(lambda page: _artist_local_page(request, guid, "track", page),
                              local_first, "list", lambda row: row.get("guid"), _ARTIST_TRACK_LIMIT),
        _collect_artist_pages(lambda page: _artist_local_page(request, guid, "album", page),
                              local_album_first, "list", lambda row: row.get("guid"), _ARTIST_ALBUM_LIMIT),
        _collect_artist_pages(lambda page: _artist_online_page(request.app, entry, "tracks", page, size),
                              online_first, "rows", lambda row: row.get("id") or row.get("song_id"),
                              _ARTIST_TRACK_LIMIT),
        _collect_artist_pages(lambda page: _artist_online_page(request.app, entry, "albums", page, size),
                              online_album_first, "rows", lambda row: _artist_album_id(row, online=True),
                              _ARTIST_ALBUM_LIMIT),
    )
    if any(rows is None for rows in (local_tracks, local_albums, online_rows, online_albums)):
        return None
    online_tracks = _artist_track_infos(entry, online_rows)
    if (len(online_tracks) != len(online_rows) or any(not row.get("title") for row in online_tracks)
            or not _artist_identity_proven(card, entry, local_tracks, online_tracks, trusted_ids)):
        return None
    if entry["source"] == "netease":
        valid_album = lambda row: _normalize_netease_album_row(row) is not None
    else:
        valid_album = lambda row: (bool(row.get("name") and row.get("id"))
                                   and row.get("lx_source", entry["platform"]) == entry["platform"])
    if not all(valid_album(row) for row in online_albums):
        return None
    pairs = _artist_recording_pairs(local_tracks, online_tracks, card, entry)
    album_duplicates = _artist_duplicate_albums(
        local_albums, online_albums, local_tracks, online_tracks, pairs,
        localmatch.normalize_text(card["name"]),
    )
    retained_tracks = [row for index, row in enumerate(online_tracks) if index not in pairs]
    retained_albums = [row for row in online_albums if _artist_album_id(row, online=True) not in album_duplicates]
    track_count = len(local_tracks) + len(retained_tracks)
    album_count = len(local_albums) + len(retained_albums)
    if track_count > _ARTIST_TRACK_LIMIT or album_count > _ARTIST_ALBUM_LIMIT:
        return None
    return {"card": dict(card, trackCount=track_count, albumCount=album_count), "provider": entry,
            "track": (local_tracks, retained_tracks), "album": (local_albums, retained_albums)}


async def _artist_optional(awaitable, timeout: float, fallback):
    try:
        async with asyncio.timeout(timeout):
            return await awaitable
    except (httpx.HTTPError, TimeoutError, ValueError):
        return fallback


def _artist_merge_key(user_guid: str, guid: str) -> str:
    return hashlib.sha256(json.dumps([user_guid, guid, _source_config()], sort_keys=True).encode()).hexdigest()


def _load_artist_merge_bindings() -> dict[str, dict]:
    global _artist_merge_bindings
    if _artist_merge_bindings is not None:
        return _artist_merge_bindings
    _artist_merge_bindings = {}
    try:
        with open(_ARTIST_MERGE_PATH, encoding="utf-8") as handle:
            data = json.loads(handle.read(1024 * 1024))
    except (OSError, ValueError):
        return _artist_merge_bindings
    if not isinstance(data, dict):
        return _artist_merge_bindings
    now = time.time()
    for key, record in list(data.items())[-_ARTIST_SEARCH_REGISTRY_MAX:]:
        if not isinstance(record, dict) or not re.fullmatch(r"[0-9a-f]{64}", key):
            continue
        guid, name, provider, expires = (record.get(field) for field in ("guid", "name", "provider", "expires"))
        if (not isinstance(guid, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", guid)
                or not isinstance(name, str) or not 0 < len(name) <= 256
                or not isinstance(provider, dict) or type(expires) is not int
                or not now < expires <= now + _ARTIST_MERGE_TTL):
            continue
        source, platform, artist_id = (provider.get(field) for field in ("source", "platform", "artist_id"))
        if (source, platform) not in (("netease", ""), ("lx", "wy"), ("lx", "tx")):
            continue
        if not isinstance(artist_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", artist_id):
            continue
        _artist_merge_bindings[key] = {
            "guid": guid, "name": name, "expires": expires,
            "provider": {"source": source, "platform": platform, "artist_id": artist_id, "name": name},
        }
    return _artist_merge_bindings


def _remember_artist_catalog(user_guid: str, catalog: dict) -> None:
    card, provider = catalog["card"], catalog["provider"]
    guid, name = card["guid"], card["name"]
    key = _artist_merge_key(user_guid, guid)
    _artist_catalogs[key] = (time.monotonic() + _ARTIST_CATALOG_TTL_S, catalog)
    _artist_catalogs.move_to_end(key)
    while len(_artist_catalogs) > 16:
        _artist_catalogs.popitem(last=False)
    if not re.fullmatch(r"[0-9a-fA-F]{32}", guid) or not 0 < len(name) <= 256:
        return
    registry = _load_artist_merge_bindings()
    now = int(time.time())
    registry.pop(key, None)
    registry[key] = {
        "guid": guid, "name": name, "expires": now + _ARTIST_MERGE_TTL,
        "provider": {field: provider[field] for field in ("source", "platform", "artist_id")},
    }
    for old_key in list(registry):
        if registry[old_key]["expires"] <= now:
            registry.pop(old_key)
    while len(registry) > _ARTIST_SEARCH_REGISTRY_MAX:
        registry.pop(next(iter(registry)))
    dailyrec._atomic_write_json(_ARTIST_MERGE_PATH, registry)


async def _restore_artist_catalog(request: Request, user_guid: str, binding: dict) -> dict | None:
    guid = binding["guid"]
    entry = dict(binding["provider"], name=binding["name"])
    card, local_page, online_page, detail = await asyncio.gather(
        _artist_official_data(request, "/music/api/v1/artist/detail", {"guid": guid}),
        _artist_local_page(request, guid, "track", 1),
        _artist_online_page(request.app, entry, "tracks", 1, _ARTIST_CATALOG_PAGE_SIZE),
        _native_artist_payload(entry),
    )
    if card.get("guid") != guid or not detail or not isinstance(local_page.get("list"), list):
        return None
    entry["name"] = detail["name"]
    rows = online_page.get("rows")
    trusted_ids = await _artist_public_evidence(card, local_page)
    if not isinstance(rows, list) or not _artist_identity_proven(
            card, entry, [row for row in local_page["list"] if isinstance(row, dict)],
            _artist_track_infos(entry, rows), trusted_ids):
        return None
    catalog = await _build_artist_catalog(request, card, entry, local_page, online_page,
                                          detail.get("trackCount"), trusted_ids)
    if catalog is not None:
        _remember_artist_catalog(user_guid, catalog)
    return catalog


async def _get_merged_artist_catalog(request: Request, guid: str) -> dict | None:
    if not guid:
        return None
    bindings = _load_artist_merge_bindings()
    if not (any(binding["guid"] == guid for binding in bindings.values())
            or any(catalog["card"]["guid"] == guid for _, catalog in _artist_catalogs.values())):
        return None
    is_authed, user_guid, _ = await _probe_upstream_auth(request, get_upstream_client(request.app))
    if not is_authed or not user_guid or user_guid == "shared":
        return None
    key = _artist_merge_key(user_guid, guid)
    cached = _artist_catalogs.get(key)
    if cached and cached[0] > time.monotonic() and _artist_provider(cached[1]["provider"]):
        _artist_catalogs.move_to_end(key)
        return cached[1]
    binding = bindings.get(key)
    if not binding or binding["expires"] <= time.time() or not _artist_provider(binding["provider"]):
        return None
    task = _artist_catalog_builders.get(key)
    if task is None:
        if len(_artist_catalog_builders) >= _ARTIST_POOL_MAX_BUILDERS:
            return None
        task = asyncio.create_task(_artist_optional(_restore_artist_catalog(request, user_guid, binding), 16.0, None))
        _artist_catalog_builders[key] = task
        task.add_done_callback(lambda finished: _artist_catalog_builders.pop(key, None))
    try:
        return await asyncio.shield(task)
    except Exception as error:
        # 合并视图恢复失败时退回官方数据，歌手详情、曲目与专辑列表不因此报错。
        logger.warning("artist merged view unavailable: %s", type(error).__name__)
        return None


async def _artist_search_official(request: Request, current: list[dict],
                                  total: int, start: int) -> list[dict] | None:
    if start == 0 and len(current) == total:
        rows = current
    elif 0 < total <= 100:
        params = [(key, value) for key, value in request.query_params.multi_items()
                  if key not in ("page", "size")] + [("page", 1), ("size", 100)]
        data = await _artist_official_data(request, request.url.path, params)
        rows = data.get("list")
        if data.get("total") != total or not isinstance(rows, list) or len(rows) != total:
            return None
    else:
        return None
    ids = {row.get("guid") for row in rows if isinstance(row, dict) and isinstance(row.get("guid"), str)}
    return rows if "" not in ids and len(ids) == len(rows) else None


async def _verify_artist_search(request: Request, user_guid: str, current: list[dict], total: int, start: int,
                                candidates: list[tuple[dict, dict]], overlays: dict) -> set[tuple[str, str]]:
    if not candidates or not total:
        return set()
    official = await _artist_search_official(request, current, total, start)
    if not official:
        return set()
    local_names: dict[str, list[dict]] = {}
    online_names = {localmatch.normalize_text(row["name"]) for row, _ in candidates}
    for row in official:
        name = localmatch.normalize_text(row.get("name") or "")
        if name and name in online_names:
            local_names.setdefault(name, []).append(row)
    locals_to_check = [row for group in local_names.values() if len(group) <= 4 for row in group]
    if not locals_to_check:
        return set()
    online_to_check = [(row, entry) for row, entry in candidates
                       if 0 < len(local_names.get(localmatch.normalize_text(row["name"]), ())) <= 4]

    async def sample_local(card):
        data = await _artist_local_page(request, card["guid"], "track", 1)
        return card["guid"], data

    async def sample_online(row, entry):
        data = await _artist_online_page(request.app, entry, "tracks", 1, _ARTIST_CATALOG_PAGE_SIZE)
        return row["guid"], data

    local_by_guid = dict(await asyncio.gather(*(sample_local(card) for card in locals_to_check)))
    trusted_values = await asyncio.gather(*(
        _trusted_artist_ids(card, local_by_guid[card["guid"]]) for card in locals_to_check
    ))
    trusted = {card["guid"]: ids for card, ids in zip(locals_to_check, trusted_values)}
    online_by_guid = dict(await asyncio.gather(*(
        sample_online(row, entry) for row, entry in online_to_check
        if any(len(local_by_guid[card["guid"]].get("list") or []) >= 3
               for card in local_names[localmatch.normalize_text(row["name"])])
    )))
    matches: dict[tuple[str, str], set[str]] = {}
    verified: dict[tuple[tuple[str, str], str], list[tuple[dict, dict]]] = {}
    failures: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for row, entry in online_to_check:
        name = localmatch.normalize_text(row["name"])
        identity = _artist_catalog_identity(entry)
        sample = online_by_guid.get(row["guid"], {}).get("rows")
        cards = local_names[name]
        if any(not isinstance(local_by_guid[card["guid"]].get("list"), list) for card in cards):
            failures.setdefault((name, identity[0]), set()).add(identity)
            continue
        if row["guid"] in online_by_guid and not isinstance(sample, list):
            failures.setdefault((name, identity[0]), set()).add(identity)
        infos = _artist_track_infos(entry, sample) if isinstance(sample, list) else []
        for card in cards:
            guid = card["guid"]
            tracks = [track for track in local_by_guid[guid]["list"] if isinstance(track, dict)]
            if identity in trusted[guid] or _artist_identity_proven(card, entry, tracks, infos):
                matches.setdefault(identity, set()).add(guid)
                verified.setdefault((identity, guid), []).append((row, entry))

    by_local: dict[str, list[tuple[dict, dict]]] = {}
    for identity, guid in sorted(_artist_verified_edges(matches)):
        for row, entry in verified[identity, guid]:
            if (identity in trusted[guid]
                    or not failures.get((localmatch.normalize_text(row["name"]), identity[0]), set()) - {identity}):
                by_local.setdefault(guid, []).append((row, entry))

    async def build_local(card):
        guid = card["guid"]
        options = sorted(by_local[guid], key=lambda candidate: _artist_provider_rank(candidate[1]))
        for row, entry in options:
            reported = _artist_count(row.get("trackCount"))
            first = online_by_guid.get(row["guid"])
            if not first or not isinstance(first.get("rows"), list):
                first = await _artist_online_page(request.app, entry, "tracks", 1, _ARTIST_CATALOG_PAGE_SIZE)
            if entry["source"] == "lx" and not reported and first.get("complete") is not True:
                detail = await _native_artist_payload(entry)
                reported = _artist_count(detail.get("trackCount")) if detail else None
            catalog = await _build_artist_catalog(
                request, card, entry, local_by_guid[guid], first, reported, trusted[guid],
            )
            if catalog is not None:
                return catalog, {_artist_catalog_identity(option) for _, option in options}
        return None, set()

    built = await asyncio.gather(*(build_local(card) for card in locals_to_check if card["guid"] in by_local))
    hidden: set[tuple[str, str]] = set()
    for catalog, identities in built:
        if catalog is not None:
            _remember_artist_catalog(user_guid, catalog)
            card = catalog["card"]
            overlays[card["guid"]] = {key: card[key] for key in ("trackCount", "albumCount")}
            hidden.update(identities)
    return hidden


async def _prepare_artist_search(request: Request, user_guid: str, online: list[dict],
                                 official: list[dict], total: int, start: int) -> tuple[list[dict], dict]:
    candidates = []
    for row in online:
        entry = resolve_fake_artist(row["guid"])
        if entry and _artist_provider(entry):
            candidates.append((row, entry))

    async def enrich_online(row, entry):
        return await _artist_optional(_enrich_artist_card(request.app, row, entry), 5.0, row)

    async def enrich_local(row):
        guid = row["guid"]
        body = await _artist_optional(_artist_local_page(request, guid, "track", 1, 1), 5.0, {})
        return guid, _artist_count(body.get("total"))

    merged_overlays: dict[str, dict] = {}

    async def verify():
        try:
            return await _artist_optional(_verify_artist_search(request, user_guid, official, total, start,
                                                               candidates, merged_overlays), 16.0, set())
        except Exception as error:
            # 核验出错只放弃本次合并，已取得的在线结果与本地曲目数照常返回。
            logger.warning("artist identity verification skipped: %s", type(error).__name__)
            return set()

    enriched, local_counts, hidden = await asyncio.gather(
        asyncio.gather(*(enrich_online(row, entry) for row, entry in candidates)),
        asyncio.gather(*(enrich_local(row) for row in official[:10]
                         if row.get("guid") and _artist_count(row.get("trackCount")) == 0)),
        verify(),
    )
    by_identity: dict[tuple[str, str], tuple[dict, dict]] = {}
    for row, (_, entry) in zip(enriched, candidates):
        key = _artist_catalog_identity(entry)
        if key in hidden:
            continue
        previous = by_identity.get(key)
        if previous is None or (bool(row.get("trackCount")), -_artist_provider_rank(entry)) > (
                bool(previous[0].get("trackCount")), -_artist_provider_rank(previous[1])):
            by_identity[key] = row, entry
    overlays = {guid: {"trackCount": count} for guid, count in local_counts if count is not None}
    overlays.update(merged_overlays)
    return [_artist_public_card(row) for row, _ in by_identity.values()], overlays


def _pending_artist_native_id(entry: dict) -> str:
    real_guid = str(entry.get("real_guid") or "")
    marker = ":artist:track:"
    return real_guid.split(marker, 1)[-1] if marker in real_guid else ""


async def _verify_pending_artist(entry: dict) -> bool:
    platform = str(entry.get("platform") or "").lower()
    album_id = str(entry.get("album_id") or "").strip()
    album_name = str(entry.get("album") or "").strip()
    songmid = _pending_artist_native_id(entry)
    if (not CONF.get("lx_enabled") or platform not in _lx_catalog_platforms()
            or not album_id or not songmid):
        return False

    client = get_lx_client(app)
    wanted_artist = localmatch.split_artist_set(str(entry.get("name") or ""))
    if len(wanted_artist) != 1:
        return False

    async def verified_album_artist_id(candidate_id: str) -> str:
        body = await _artist_source_payload(
            client, "/api/v1/catalog/album", {"source": platform, "id": candidate_id}, 8.0)
        album, rows = body.get("album"), body.get("items")
        if not isinstance(album, dict) or not isinstance(rows, list):
            return ""
        candidate_artist_id = str(album.get("artist_id") or "").strip()
        if candidate_artist_id in ("", "0", "None"):
            return ""
        if localmatch.split_artist_set(str(album.get("artist") or "")) != wanted_artist:
            return ""
        if any(isinstance(row, dict) and str(row.get("songmid") or "") == songmid
               and localmatch.split_artist_set(str(row.get("artist") or "")) == wanted_artist
               for row in rows):
            return candidate_artist_id
        return ""

    try:
        # 直查、同名候选和歌手详情共享时限；专辑名只用于找候选，不用于确认身份。
        async with asyncio.timeout(15.0):
            album_artist_id = await verified_album_artist_id(album_id)
            if not album_artist_id and album_name:
                search_body = await _artist_source_payload(
                    client, "/api/v1/catalog/search",
                    {"kind": "album", "q": album_name, "sources": platform, "page": 1, "limit": 20}, 8.0)
                rows = search_body.get("items")
                wanted_album = localmatch.title_key(album_name)
                seen = {album_id}
                for row in rows[:20] if isinstance(rows, list) else []:
                    if not isinstance(row, dict) or localmatch.title_key(str(row.get("name") or "")) != wanted_album:
                        continue
                    candidate_id = str(row.get("id") or "").strip()
                    if not candidate_id or candidate_id in seen:
                        continue
                    seen.add(candidate_id)
                    album_artist_id = await verified_album_artist_id(candidate_id)
                    if album_artist_id:
                        break
            if not album_artist_id:
                return False
            detail_body = await _artist_source_payload(
                client, "/api/v1/catalog/artist", {"source": platform, "id": album_artist_id}, 8.0)
    except TimeoutError:
        return False
    detail = detail_body.get("artist")
    if (not isinstance(detail, dict) or not detail.get("id")
            or localmatch.split_artist_set(str(detail.get("name") or "")) != wanted_artist):
        return False
    register_fake_artist(
        str(entry.get("real_guid") or ""), source="lx", platform=platform,
        artist_id=str(detail["id"]), name=str(detail["name"]),
        cover_url=str(detail.get("pic_url") or ""), pending=False,
    )
    return True


async def _lx_album_detail_payload(entry: dict) -> dict | None:
    item = entry.get("item") if isinstance(entry.get("item"), dict) else {}
    platform = str(entry.get("platform") or lx_platform_from_item(item) or "").lower()
    album_id = str(entry.get("album_id") or "").strip()
    if platform not in _lx_catalog_platforms() or not album_id:
        return None
    try:
        response = await get_lx_client(app).get(
            "/api/v1/catalog/album",
            params={"source": platform, "id": album_id},
            timeout=25.0,
        )
    except Exception as error:
        logger.warning("lx album detail failed for %s/%s: %s", platform, album_id, error)
        return None
    if response.status_code != 200:
        return None
    try:
        body = response.json()
    except Exception:
        return None
    album = body.get("album") if isinstance(body, dict) else {}
    rows = body.get("items") if isinstance(body, dict) else []
    if not isinstance(album, dict) or not isinstance(rows, list) or not rows:
        return None
    tracks = [build_online_track(row) for row in rows if isinstance(row, dict)]
    if not tracks:
        return None
    register_online_meta(tracks)
    anchor = f"online:lx:{platform}:album:{album_id}"
    return _album_detail_payload(
        f"{anchor}:album", str(album.get("name") or ""),
        str(album.get("artist") or ""), tracks,
    )


@app.api_route("/music/api/v1/artist", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/artist/detail", methods=["GET", "HEAD"])
async def artist_detail(request: Request):
    raw_guid = str(
        request.query_params.get("guid")
        or request.query_params.get("artistGUID")
        or request.query_params.get("artistGuid")
        or request.query_params.get("id")
        or request.query_params.get("artistId")
        or ""
    ).strip()
    entry = resolve_fake_artist(raw_guid)
    if entry is None:
        merged = await _merged_artist_response(request, raw_guid, "artist")
        return merged if merged is not None else await forward_to_upstream(request, get_upstream_client(request.app))
    is_authed, _user_guid, auth_response = await _probe_upstream_auth(
        request, get_upstream_client(request.app))
    if not is_authed and auth_response is not None:
        return auth_response
    if entry.get("pending") and not await _verify_pending_artist(entry):
        return JSONResponse(content={"code": -1, "msg": "该音源暂无法确认歌手身份", "data": None})
    artist = await _native_artist_payload(entry)
    if artist is None:
        return JSONResponse(content={"code": -1, "msg": "该音源暂不支持歌手详情", "data": None})
    artist["guid"] = fake_official_guid(entry["real_guid"])
    artist = await _enrich_artist_card(request.app, artist, entry, detail=artist)
    return JSONResponse(content=disguise_client_json({"code": 0, "msg": "ok", "data": _artist_public_card(artist)}))


def _artist_page_envelope(request: Request, total: int, rows: list[dict]) -> dict:
    """音源已返回当前页，代理只封装结果，不再分页。"""
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            "list": rows,
            "total": total,
            "sort": request.query_params.get("sort") or "",
        },
    }


def _netease_artist_track_info(row: dict, fallback_album: str = "", fallback_cover: str = "") -> dict | None:
    song_id = str(row.get("song_id") or row.get("id") or "").strip()
    if not song_id or song_id in ("0", "None"):
        return None
    return {
        "id": f"netease:{song_id}",
        "source": "netease",
        "title": str(row.get("name") or row.get("title") or row.get("song_name") or ""),
        "artist": str(row.get("artist") or ""),
        "artists": row.get("artists") if isinstance(row.get("artists"), list) else [],
        "artist_id": str(row.get("artist_id") or ""),
        "album": str(row.get("album_name") or row.get("album") or fallback_album or ""),
        "album_id": str(row.get("album_id") or ""),
        "duration_s": (float(row.get("duration_ms") or 0) / 1000.0
                       if isinstance(row.get("duration_ms"), (int, float)) else 0.0),
        "version": str(row.get("version") or ""),
        "ext": "flac" if row.get("has_sq") or row.get("sq") else "mp3",
        "cover_url": str(row.get("album_pic_url") or fallback_cover or ""),
    }


def _artist_list_params(request: Request, max_size: int) -> tuple[int, int]:
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
        raw_size = int(request.query_params.get("size") or 50)
        # 移动端部分客户端传 size=-1 请求全量列表，先保留 -1 由调用方按全量上限处理
        if raw_size == -1:
            return page, -1
        size = min(max(raw_size, 1), max_size)
        return page, size
    except (TypeError, ValueError):
        return 1, 50


def _normalize_artist_refs(raw_artists: Any, track_guid: str) -> list[dict]:
    """确保歌曲或专辑关联的歌手列表非空且包含整数时间戳。"""
    refs: list[dict] = []
    if isinstance(raw_artists, list):
        for item in raw_artists:
            if not isinstance(item, dict):
                continue
            ref = dict(item)
            name = str(ref.get("name") or "").strip()
            guid = str(ref.get("guid") or "").strip()
            if not name and not guid:
                continue
            if not name:
                ref["name"] = "未知艺术家"
            if not guid:
                ref["guid"] = fake_official_guid(f"{track_guid}:artist")
            if ref.get("createdAt") is None:
                ref["createdAt"] = 0
            if ref.get("updatedAt") is None:
                ref["updatedAt"] = 0
            refs.append(ref)
    if not refs:
        refs.append({
            "guid": fake_official_guid(f"{track_guid}:artist"),
            "name": "未知艺术家",
            "coverId": None,
            "createdAt": 0,
            "updatedAt": 0,
        })
    return refs


def _normalize_track_album(raw_album: Any, track_guid: str, cover_id: Any) -> dict:
    """规范化在线歌曲的专辑对象，避免名称为空或缺少时间戳与可空字段。"""
    album_obj = dict(raw_album) if isinstance(raw_album, dict) else {}
    if not str(album_obj.get("guid") or "").strip():
        album_obj["guid"] = fake_official_guid(f"{track_guid}:album")
    if not str(album_obj.get("name") or "").strip():
        album_obj["name"] = "未知专辑"
    if "coverId" not in album_obj:
        album_obj["coverId"] = cover_id
    if album_obj.get("createdAt") is None:
        album_obj["createdAt"] = 0
    if album_obj.get("updatedAt") is None:
        album_obj["updatedAt"] = 0
    album_obj.setdefault("releaseDate", None)
    album_obj.setdefault("barcode", None)
    if isinstance(album_obj.get("artists"), list):
        album_obj["artists"] = _normalize_artist_refs(album_obj["artists"], album_obj["guid"])
    return album_obj


def _artist_online_track_cards(infos: list[dict], *, template: dict | None = None) -> list[dict]:
    tracks: list[dict] = []
    for info in infos:
        base_track = dict(build_online_track(info), createdAt=0, updatedAt=0)
        track_guid = str(base_track.get("guid") or "")
        base_track.setdefault("year", None)
        base_track.setdefault("discNo", None)
        base_track.setdefault("trackNo", None)
        base_track.setdefault("isrc", None)
        base_track["artists"] = _normalize_artist_refs(base_track.get("artists"), track_guid)
        base_track["album"] = _normalize_track_album(
            base_track.get("album"), track_guid, base_track.get("coverId"),
        )
        if template:
            # 继承同页官方歌曲骨架字段，确保移动端模型解析与本地曲目保持一致
            merged = deepcopy(template)
            merged.update(base_track)
            tracks.append(merged)
        else:
            tracks.append(base_track)
    register_online_meta(tracks)
    return tracks


def _artist_scoped_sort(rows: list[dict], kind: str, raw_sort: str) -> list[dict]:
    fields = ("createdAt",) if kind == "track" else ("newTrackAddedAt", "releaseYear", "title")
    field = next((field for field in fields if field.lower() in raw_sort.lower()), None)
    if field is None:
        return rows
    descending = "desc" in raw_sort.lower() or raw_sort.startswith("-")

    def sort_key(row):
        if field == "title":
            return localmatch.title_key(row.get("name") or row.get("title") or "")
        value = row.get(field)
        if field == "releaseYear" and value is None:
            value = row.get("originalReleaseYear")
        if isinstance(value, (int, float)):
            return f"{value:025.6f}"
        return str(value or "")

    return sorted(rows, key=sort_key, reverse=descending)


async def _merged_artist_response(request: Request, guid: str, kind: str) -> Response | None:
    catalog = await _get_merged_artist_catalog(request, guid)
    if catalog is None:
        return None
    if kind == "artist":
        detail = await _artist_official_data(request, "/music/api/v1/artist/detail", {"guid": guid})
        card = catalog["card"]
        if detail.get("guid") != guid or localmatch.normalize_text(detail.get("name") or "") != localmatch.normalize_text(card["name"]):
            return None
        payload = {"code": 0, "msg": "ok", "data": dict(
            detail, trackCount=card["trackCount"], albumCount=card["albumCount"],
        )}
    else:
        page, size = _artist_list_params(request, 200 if kind == "track" else 100)
        local, online = catalog[kind]
        sort = request.query_params.get("sort") or ""
        local = _artist_scoped_sort(local, kind, sort)
        if kind == "album" and "title" in sort.lower():
            online = _artist_scoped_sort(online, kind, sort)
        if size == -1:
            local_page = local
            online_page = online
        else:
            start = (page - 1) * size
            end = start + size
            local_page = local[start:end]
            online_page = online[max(0, start - len(local)):max(0, end - len(local))]
        provider = catalog["provider"]
        if kind == "track":
            online_cards = _artist_online_track_cards(online_page, template=official_track_template(local))
        else:
            online_cards = _artist_online_album_cards(provider, online_page)
        payload = _artist_page_envelope(request, len(local) + len(online), local_page + online_cards)
    return JSONResponse(content=disguise_client_json(payload))


@app.api_route("/music/api/v1/track/artist-detail/list", methods=["GET", "HEAD"])
async def track_artist_detail_list(request: Request):
    raw_guid = str(
        request.query_params.get("artistGUID")
        or request.query_params.get("artistGuid")
        or request.query_params.get("artistId")
        or request.query_params.get("guid")
        or request.query_params.get("id")
        or ""
    ).strip()
    entry = resolve_fake_artist(raw_guid)
    if entry is None:
        merged = await _merged_artist_response(request, raw_guid, "track")
        return merged if merged is not None else await forward_to_upstream(request, get_upstream_client(request.app))
    is_authed, _user_guid, auth_response = await _probe_upstream_auth(
        request, get_upstream_client(request.app))
    if not is_authed and auth_response is not None:
        return auth_response
    if entry.get("pending") and not await _verify_pending_artist(entry):
        return JSONResponse(content={"code": -1, "msg": "该音源暂无法确认歌手身份", "data": None})
    source = str(entry.get("source") or "")
    max_size = 100 if source == "netease" else 200
    page, size = _artist_list_params(request, max_size)
    if size == -1:
        page, size = 1, max_size
    sort = str(request.query_params.get("sort") or "").lower()
    order = "time" if "createdat" in sort else "hot"
    if not _artist_provider(entry):
        return JSONResponse(content={"code": -1, "msg": "该音源暂不支持歌手歌曲", "data": None})
    body = await _artist_online_page(request.app, entry, "tracks", page, size, order)
    rows = body.get("rows")
    if not isinstance(rows, list):
        return JSONResponse(content={"code": -1, "msg": "歌手歌曲获取失败", "data": None})
    infos = _artist_track_infos(entry, rows)
    total = body.get("total")
    if type(total) is not int or total < len(infos):
        total = len(infos)
    tracks = _artist_online_track_cards(infos)
    return JSONResponse(content=disguise_client_json(_artist_page_envelope(request, total, tracks)))


async def _lx_catalog_album_search_rows(keyword: str, limit: int) -> list[dict]:
    platforms = _lx_catalog_platforms()
    if not CONF.get("lx_enabled") or not platforms:
        return []
    try:
        response = await get_lx_client(app).get(
            "/api/v1/catalog/search",
            params={"kind": "album", "q": keyword, "sources": ",".join(platforms),
                    "page": 1, "limit": max(limit, 5)},
            timeout=8.0,
        )
    except Exception as error:
        logger.debug("lx album search failed: %s", error)
        return []
    if response.status_code != 200:
        return []
    try:
        body = response.json()
    except Exception:
        return []
    rows = body.get("items") if isinstance(body, dict) else []
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        platform = str(row.get("lx_source") or "").lower()
        album_id = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if platform not in platforms or not album_id or not name:
            continue
        anchor = f"online:lx:{platform}:album:{album_id}"
        item = {
            "source": "lx", "lx_source": platform, "id": f"lx:{platform}:{album_id}",
            "album": name, "artist": str(row.get("artist") or ""),
            "artist_id": str(row.get("artist_id") or ""), "album_id": album_id,
            "cover_url": str(row.get("pic_url") or ""),
        }
        register_fake_album(anchor, name, item, album_id=album_id, persist=True)
        obj = _album_list_obj(f"{anchor}:album", name, item["artist"], anchor, row.get("track_count") or 0)
        if item["artist_id"] and item["artist"]:
            artist_fake = register_fake_artist(
                artist_real_guid("lx", platform, item["artist_id"]),
                source="lx", platform=platform, artist_id=item["artist_id"], name=item["artist"],
            )
            obj["artists"] = [{"guid": artist_fake, "name": item["artist"], "coverId": None}]
        out.append(obj)
        if len(out) >= limit:
            break
    return out


@app.api_route("/music/api/v1/album/artist-detail/list", methods=["GET", "HEAD"])
async def album_artist_detail_list(request: Request):
    raw_guid = str(
        request.query_params.get("artistGUID")
        or request.query_params.get("artistGuid")
        or request.query_params.get("artistId")
        or request.query_params.get("guid")
        or request.query_params.get("id")
        or ""
    ).strip()
    entry = resolve_fake_artist(raw_guid)
    if entry is None:
        merged = await _merged_artist_response(request, raw_guid, "album")
        return merged if merged is not None else await forward_to_upstream(request, get_upstream_client(request.app))
    is_authed, _user_guid, auth_response = await _probe_upstream_auth(
        request, get_upstream_client(request.app))
    if not is_authed and auth_response is not None:
        return auth_response
    if entry.get("pending") and not await _verify_pending_artist(entry):
        return JSONResponse(content={"code": -1, "msg": "该音源暂无法确认歌手身份", "data": None})
    page, size = _artist_list_params(request, 100)
    if size == -1:
        page, size = 1, 100
    if not _artist_provider(entry):
        return JSONResponse(content={"code": -1, "msg": "该音源暂不支持歌手专辑", "data": None})
    body = await _artist_online_page(request.app, entry, "albums", page, size)
    rows = body.get("rows")
    if not isinstance(rows, list):
        return JSONResponse(content={"code": -1, "msg": "歌手专辑获取失败", "data": None})
    albums = _artist_online_album_cards(entry, rows)
    total = body.get("total")
    if type(total) is not int or total < len(albums):
        total = len(albums)
    return JSONResponse(content=disguise_client_json(_artist_page_envelope(request, total, albums)))


def _artist_online_album_cards(entry: dict, rows: list) -> list[dict]:
    source, platform = entry["source"], entry["platform"]
    albums: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if source == "netease":
            normalized = _normalize_netease_album_row(row)
            if normalized is not None:
                albums.append(_netease_album_card(*normalized, track_count=row.get("size") or 0))
        else:
            platform_id = str(row.get("lx_source") or platform).lower()
            album_id = str(row.get("id") or "").strip()
            name = str(row.get("name") or "").strip()
            artist_name = str(row.get("artist") or "")
            if platform_id not in _lx_catalog_platforms() or not album_id or not name:
                continue
            anchor = f"online:lx:{platform_id}:album:{album_id}"
            item = {"source": "lx", "lx_source": platform_id, "artist": artist_name,
                    "artist_id": str(row.get("artist_id") or ""), "cover_url": str(row.get("pic_url") or "")}
            register_fake_album(anchor, name, item, album_id=album_id, persist=True)
            album = _album_list_obj(f"{anchor}:album", name, artist_name, anchor,
                                    _artist_count(row.get("track_count")) or 0)
            if item["artist_id"] and artist_name:
                artist_fake = register_fake_artist(
                    artist_real_guid("lx", platform_id, item["artist_id"]),
                    source="lx", platform=platform_id, artist_id=item["artist_id"], name=artist_name,
                )
                album["artists"] = [{
                    "guid": artist_fake,
                    "name": artist_name,
                    "coverId": None,
                    "createdAt": 0,
                    "updatedAt": 0,
                }]
            albums.append(album)
    return albums


def _normalize_netease_album_row(row: dict) -> "tuple[str, str, str, str, list] | None":
    """网易专辑列表行 → (album_id, 名称, 歌手名称, 封面, 原生歌手列表)。"""
    album_id = str(row.get("album_id") or row.get("albumId") or row.get("id") or "").strip()
    name = str(row.get("album_name") or row.get("name") or row.get("title") or "").strip()
    if not album_id or album_id in ("0", "None") or not name:
        return None
    raw_artists = row.get("artists") or row.get("artist") or row.get("artistName") or ""
    artists = raw_artists if isinstance(raw_artists, list) else []
    artist = (" / ".join(str(person["name"]) for person in artists
                         if isinstance(person, dict) and person.get("name"))
              if artists else str(raw_artists))
    cover = str(row.get("pic_url") or row.get("picUrl") or row.get("coverImgUrl") or row.get("cover") or "")
    return album_id, name, artist, cover, artists


def _netease_album_card(
    album_id: str, name: str, artist: str, cover: str, artists: list, *, track_count: int = 0
) -> dict:
    anchor = f"online:netease:album:{album_id}"
    register_fake_album(
        anchor, name, {"source": "netease", "cover_url": cover, "artist": artist},
        album_id=album_id, persist=True,
    )
    guid = f"{anchor}:album"
    card = _album_list_obj(guid, name, artist, guid, track_count)
    artist_refs = _track_artist_list({"artists": artists}, guid, "netease", artist, name) if artists else []
    if artist_refs:
        card["artists"] = _normalize_artist_refs(artist_refs, guid)
    return card


async def _netease_album_search_rows(request: Request, keyword: str, limit: int) -> list[dict]:
    if not CONF.get("netease_enabled"):
        return []
    client = get_netease_client(request.app)
    try:
        r = await client.get(
            "/api/v1/search",
            params={"keyword": keyword, "type": "album", "limit": max(limit, 5)},
            timeout=8.0,
        )
    except Exception as e:
        logger.debug("netease album search failed: %s", e)
        return []
    if r.status_code != 200:
        return []
    body = r.json() if r.headers.get("content-type", "").startswith(("application/json", "text/json")) else {}
    rows = body.get("data") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        norm = _normalize_netease_album_row(row)
        if norm is None:
            continue
        album_id = norm[0]
        if album_id in seen:
            continue
        seen.add(album_id)
        out.append(_netease_album_card(*norm))
        if len(out) >= limit:
            break
    return out


async def _aggregate_album_search_rows(request: Request, keyword: str, limit: int) -> list[dict]:
    """musicdl/lx：关键词搜曲目后按"专辑名+源"聚合合成专辑卡片。"""
    jobs: list = []
    if CONF.get("musicdl_enabled"):
        jobs.append(("musicdl", get_musicdl_client(request.app).get(
            "/search", params={"keyword": keyword, "limit": 20}, timeout=6.0,
        )))
    if CONF.get("lx_enabled"):
        params: dict = {"keyword": keyword, "limit": 20}
        lx_sources = CONF.get("lx_sources") or None
        if lx_sources:
            params["sources"] = ",".join(lx_sources)
        jobs.append(("lx", get_lx_client(request.app).get("/api/v1/search", params=params, timeout=6.0)))

    async def _run(coro):
        try:
            return await coro
        except Exception as e:
            logger.debug("album aggregate source search failed: %s", e)
            return None

    groups: "dict[tuple[str, str], list[dict]]" = {}
    for fut in asyncio.as_completed([_run(coro) for _name, coro in jobs]):
        r = await fut
        if r is None or r.status_code != 200:
            continue
        try:
            rows = r.json().get("items")
        except Exception:
            continue
        if not isinstance(rows, list):
            continue
        for it in rows:
            if not isinstance(it, dict):
                continue
            if str(it.get("source") or "") == "lx" and lx_platform_from_item(it) in ("tx", "wy"):
                continue
            # lx 行的 id 是裸平台 id（如 kg:xxx），补 online: 前缀统一 guid 形态
            raw_id = str(it.get("id") or "")
            if raw_id and not raw_id.startswith(("online:", "lx:")):
                it = dict(it, id=f"lx:{raw_id}" if str(it.get("source") or "") == "lx" else raw_id)
            try:
                guid = online_guid_from_item(it)
            except Exception:
                continue
            src = source_from_online_guid(guid)
            album_name = str(it.get("album") or "").strip()
            if not guid or not is_online_guid(guid) or not album_name:
                continue
            groups.setdefault((src, album_name), []).append(it)

    out: list[dict] = []
    # 每组取曲目数最多的前 N 个专辑；代表曲目注册伪装专辑（详情走聚合适配）。
    # 次级键固定（源、专辑名）：音源响应完成顺序不得影响跨页顺序。
    for (src, album_name), items in sorted(
            groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1])):
        rep = items[0]
        try:
            rep_guid = online_guid_from_item(rep)
        except Exception:
            continue
        register_fake_album(rep_guid, album_name, rep, persist=True)
        out.append(_album_list_obj(
            f"{rep_guid}:album", album_name,
            str(rep.get("artist") or ""), rep_guid, len(items),
        ))
        if len(out) >= limit:
            break
    return out


async def _online_album_search(request: Request, keyword: str, limit: int) -> list[dict]:
    """在线专辑搜索：netease 真实接口优先，musicdl/lx 聚合补充（并行）。"""
    netease_coro = _netease_album_search_rows(request, keyword, limit)
    lx_coro = _lx_catalog_album_search_rows(keyword, limit)
    agg_coro = _aggregate_album_search_rows(request, keyword, max(limit // 2, 3))
    results = await asyncio.gather(netease_coro, lx_coro, agg_coro, return_exceptions=True)

    def identity(obj: dict) -> tuple[str, str]:
        name_key = localmatch.title_key(obj.get("name") or "")
        artists = obj.get("artists") if isinstance(obj.get("artists"), list) else []
        artist_keys = {
            localmatch.title_key(artist.get("name") or "")
            for artist in artists
            if isinstance(artist, dict) and artist.get("name")
        }
        artist_keys.discard("")
        artist_keys.discard("未知艺术家")
        return name_key, "|".join(sorted(artist_keys))

    grouped: dict[str, list[dict]] = {}
    for part in results:
        if isinstance(part, Exception):
            logger.debug("online album search branch failed: %s", part)
            continue
        for obj in part or []:
            if not isinstance(obj, dict):
                continue
            name_key, _artist_key = identity(obj)
            if not name_key:
                continue
            grouped.setdefault(name_key, []).append(obj)

    out: list[dict] = []
    for candidates in grouped.values():
        # 同名专辑可能属于不同歌手（翻唱/同名作品）；只合并同名同歌手。
        # 歌手缺失的条目仅在没有可识别歌手时保留一条，避免空歌手行挤掉真实专辑。
        with_artist = [obj for obj in candidates if identity(obj)[1]]
        if not with_artist:
            out.append(candidates[0])
            continue
        seen_artists: set[str] = set()
        for obj in with_artist:
            artist_key = identity(obj)[1]
            if artist_key in seen_artists:
                continue
            seen_artists.add(artist_key)
            out.append(obj)
    return out[:limit]


# 显式分页专辑搜索的在线池快照（issue #139）：同一搜索的后续页必须看到同一份
# 在线专辑（顺序与内容稳定），否则跨页会重复/丢条。池只做短缓存，不落盘。
_ALBUM_POOL_TTL_S = 120.0
_ALBUM_POOL_ERR_TTL_S = 5.0
_ALBUM_POOL_MAX_ENTRIES = 64
_ALBUM_POOL_MAX_BUILDERS = 8
_ALBUM_POOL_WAIT_S = 10.0
_ALBUM_POOL_BUILD_TIMEOUT_S = 10.0
_album_pool_cache: "OrderedDict[str, dict]" = OrderedDict()
_album_pool_lock = asyncio.Lock()


def _sweep_album_pool(now: float) -> None:
    for key in list(_album_pool_cache):
        entry = _album_pool_cache[key]
        task = entry.get("task")
        if task is not None and task.done():
            # 构建任务已结束但仍挂着 task 引用 = 异常/取消终止，条目作废
            _album_pool_cache.pop(key, None)
            continue
        if task is None and now >= entry.get("expires", 0.0):
            _album_pool_cache.pop(key, None)
    while len(_album_pool_cache) > _ALBUM_POOL_MAX_ENTRIES:
        _album_pool_cache.popitem(last=False)


async def _build_paged_album_pool(request: Request, keyword: str, entry: dict) -> None:
    """构建在线专辑池快照：聚合结果按 guid 去重、顺序固定，写入缓存条目。"""
    try:
        items = await asyncio.wait_for(
            _online_album_search(request, keyword, _ALBUM_SEARCH_LIMIT),
            timeout=_ALBUM_POOL_BUILD_TIMEOUT_S,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("paged album pool build failed for %r: %s", keyword, e)
        items = []
    pool: list[dict] = []
    seen: set[str] = set()
    for obj in items or []:
        guid = str(obj.get("guid") or "")
        if not guid or guid in seen:
            continue
        seen.add(guid)
        pool.append(obj)
    entry["items"] = pool
    entry["expires"] = asyncio.get_running_loop().time() + (
        _ALBUM_POOL_TTL_S if pool else _ALBUM_POOL_ERR_TTL_S)
    entry["task"] = None


async def _get_paged_album_pool(request: Request, keyword: str) -> list[dict]:
    """取显式分页搜索的稳定在线专辑池：同键共享一次构建，等待有上限。

    超时/超额返回空列表（降级为仅官方结果），不取消共享中的构建任务；
    构建失败或空结果的快照只短暂保留，避免把偶发失败当成长期事实。
    """
    if not keyword:
        return []
    key = _search_scope(request) + ":" + keyword
    now = asyncio.get_running_loop().time()
    async with _album_pool_lock:
        _sweep_album_pool(now)
        entry = _album_pool_cache.get(key)
        if entry is not None and entry.get("task") is None:
            if now < entry.get("expires", 0.0):
                return entry.get("items") or []
            _album_pool_cache.pop(key, None)
            entry = None
        if entry is None:
            running = sum(1 for e in _album_pool_cache.values() if e.get("task"))
            if running >= _ALBUM_POOL_MAX_BUILDERS:
                return []
            entry = {"task": None, "items": [], "expires": 0.0}
            _album_pool_cache[key] = entry
            entry["task"] = asyncio.create_task(
                _build_paged_album_pool(request, keyword, entry))
        task = entry["task"]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=_ALBUM_POOL_WAIT_S)
    except asyncio.TimeoutError:
        return []
    return entry.get("items") or []


async def _search_album_paged(request: Request, envelope: dict, headers: dict,
                              keyword: str, page: int, size: int) -> Response:
    """/search/album 显式分页：官方本页 + 稳定在线池的全局布局切片。

    官方两个已知怪癖与单曲搜索同源处理：越界页回钳第 1 页（起点越过官方
    total 时清空官方回声，防止官方条目拼上在线切片逐页重复）、忽略 size
    全量返回（超过单页窗口时本地切片）。官方短页且仍有官方后续（异常形态）
    时原样交付本页，不用在线条目冒充缺失的官方结果。
    """
    data = envelope.get("data")
    raw_list = data.get("list") if isinstance(data, dict) else None
    official_total = data.get("total") if isinstance(data, dict) else None
    if (not isinstance(raw_list, list) or not isinstance(official_total, int)
            or official_total < 0):
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)
    official = [row for row in raw_list if isinstance(row, dict)]
    start = (page - 1) * size
    if start >= official_total and official:
        official = []
    if len(official) > size:
        official = official[start:start + size]
    if len(official) < size and start + len(official) < official_total:
        data["list"] = official
        data["total"] = official_total
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)
    pool = await _get_paged_album_pool(request, keyword) if keyword else []
    lo, hi = playlistsearch.online_bounds(page, size, official_total)
    data["list"] = official + pool[lo:hi]
    data["total"] = official_total + len(pool)
    return JSONResponse(content=disguise_client_json(envelope), headers=headers)


def _playlist_search_total(data: dict, page: int, size: int, official: list) -> int:
    total = data.get("total")
    if isinstance(total, int) and total >= 0:
        return total
    if len(official) < size:
        return (page - 1) * size + len(official)
    return page * size


@app.api_route("/music/api/v1/search/playlist", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/search/playlist/{subpath:path}", methods=["GET", "HEAD"])
async def search_playlist(request: Request, subpath: str = ""):
    """客户端歌单搜索：官方结果在前，已启用音源的公开歌单按页补在后面。"""
    deadline = time.monotonic() + playlistsearch.TOTAL_BUDGET_S
    upstream_client = get_upstream_client(request.app)
    try:
        envelope = await asyncio.wait_for(
            fetch_upstream_envelope(request, upstream_client),
            timeout=max(0.05, deadline - time.monotonic()),
        )
    except TimeoutError:
        return JSONResponse(content={"code": -1, "msg": "upstream timeout", "data": None})
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {}) or {}
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    keyword = extract_keyword(request)
    page = playlistsearch.parse_positive_int(request.query_params.get("page"), 1, 10000)
    size = playlistsearch.parse_positive_int(request.query_params.get("size"), 24, 100)
    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        envelope["data"] = data
    raw_list = data.get("list") if isinstance(data.get("list"), list) else []
    official = [row for row in raw_list if isinstance(row, dict)]
    official_total = _playlist_search_total(data, page, size, official)
    official_page = official[:size]
    data["list"] = official_page
    data["total"] = official_total
    if not keyword or not playlistsearch.sources_configured(CONF):
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)

    user_guid = ""
    remaining = deadline - time.monotonic()
    if remaining > 0.05:
        try:
            is_authed, user_guid, _auth_resp = await asyncio.wait_for(
                _probe_upstream_auth(request, upstream_client),
                timeout=remaining,
            )
        except TimeoutError:
            is_authed, user_guid = False, ""
        if not is_authed:
            user_guid = ""
    if not user_guid or user_guid == "shared":
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)

    async def resolve_platforms(timeout: float):
        if not CONF.get("lx_enabled"):
            return [], True
        return await playlistsearch.fetch_lx_platforms(
            get_lx_client(request.app), list(CONF.get("lx_sources") or []), timeout,
        )

    async def fetch_page(target, query: str, provider_page: int, timeout: float):
        client = get_netease_client(request.app) if target.provider == "netease" else get_lx_client(request.app)
        return await playlistsearch.fetch_http(client, target, query, provider_page, timeout)

    try:
        result = await playlistsearch.load_page(
            conf=CONF,
            user_guid=user_guid,
            keyword=keyword,
            page=page,
            size=size,
            official_total=official_total,
            deadline=deadline,
            resolve_platforms=resolve_platforms,
            fetch_page=fetch_page,
        )
    except Exception as exc:
        logger.warning("playlist search failed: %s", type(exc).__name__)
        result = playlistsearch.empty_result()
    room = max(0, size - len(official_page))
    online_cards = result.cards[:room]
    data["list"] = official_page + online_cards
    continuation = 1 if result.open_more and not result.interrupted else 0
    data["total"] = official_total + result.pool_length + continuation
    if result.founds:
        await playlistsearch.grant_delivered(user_guid, result.founds[:len(online_cards)])
    return JSONResponse(content=disguise_client_json(envelope), headers=headers)


@app.api_route("/music/api/v1/search/album", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/search/album/{subpath:path}", methods=["GET", "HEAD"])
async def search_album(request: Request, subpath: str = ""):
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if not isinstance(envelope, dict):
        return envelope
    headers = envelope.pop("_ext_headers", {}) or {}
    if envelope.get("code") != 0:
        # 官方错误（含未登录 401 信封）原样透传，不吞官方语义
        return JSONResponse(content=envelope, headers=headers)

    keyword = str(request.query_params.get("q") or request.query_params.get("keyword") or request.query_params.get("wd") or "").strip()

    # 显式分页（官方网页专辑 Tab 实测：page 从 1 起、size 默认 24）：官方本页
    # 在前，在线专辑按全局布局补在官方 total 之后，跨页零重复（issue #139）。
    page_raw = request.query_params.get("page")
    size_raw = request.query_params.get("size")
    if page_raw is not None or size_raw is not None:
        try:
            page = int(page_raw) if page_raw else 1
            size = int(size_raw) if size_raw else 24
        except (TypeError, ValueError):
            page = size = 0
        if page >= 1 and 1 <= size <= 100:
            return await _search_album_paged(request, envelope, headers, keyword, page, size)
        # 非法显式分页（含 size=-1 等特殊约定）：原样交付官方响应，不在线扩展
        return JSONResponse(content=disguise_client_json(envelope), headers=headers)

    # 无分页参数：保留既有行为——官方结果后追加一批在线专辑（同名去重）
    online: list[dict] = []
    if keyword:
        try:
            online = await asyncio.wait_for(
                _online_album_search(request, keyword, _ALBUM_SEARCH_LIMIT), timeout=10.0,
            )
        except asyncio.TimeoutError:
            logger.debug("online album search timed out for %r", keyword)
        except Exception as e:
            logger.warning("online album search failed: %s", e)

    if online:
        data = envelope.get("data")
        if not isinstance(data, dict):
            data = {}
            envelope["data"] = data
        lst = data.get("list") if isinstance(data.get("list"), list) else None
        if lst is None:
            data["list"] = lst = []
        official_names = {
            str(x.get("name") or "").strip().lower()
            for x in lst if isinstance(x, dict)
        }
        add = [o for o in online if str(o.get("name") or "").strip().lower() not in official_names]
        data["list"] = lst + add
        if isinstance(data.get("total"), int):
            data["total"] = data["total"] + len(add)
        elif "total" not in data:
            data["total"] = len(data["list"])
    return JSONResponse(content=disguise_client_json(envelope), headers=headers)


@app.post("/music/api/v1/event/report")
async def event_report(request: Request):
    upstream_client = get_upstream_client(request.app)
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except Exception:
        body = {}
    events = body.get("events") if isinstance(body, dict) else None
    online_plays: list[tuple[str, dict]] = []
    other_events: list = []
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            et = str(ev.get("eventType") or ev.get("type") or "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            guid = resolve_real_guid(str(payload.get("trackGUID") or payload.get("guid") or ""))
            if et in ("track_play", "TrackPlay") and is_online_guid(guid):
                online_plays.append((guid, payload))
            else:
                other_events.append(ev)
    else:
        return await forward_to_upstream(request, upstream_client)

    if online_plays:
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
        if is_authed:
            async with _HISTORY_LOCK:
                for guid, payload in online_plays:
                    info = stub_online_info(guid)
                    title = str(info.get("title") or "").strip()
                    artist = str(info.get("artist") or "").strip()
                    album = ""
                    duration_s = None
                    if payload:
                        # 客户端上报若带元数据（App/Web 字段名可能不同）优先采信，
                        # 避免历史条目只有 guid、标题歌手为空。专辑可能是对象，先解开。
                        p_title, p_artist, p_album = _tag_fields({
                            "title": payload.get("title"),
                            "name": payload.get("name"),
                            "artist": payload.get("artist") or payload.get("artistName"),
                            "artists": payload.get("artists"),
                            "album": payload.get("album"),
                            "albumName": payload.get("albumName"),
                        })
                        # 客户端上报的是搜索列表里带来源标记的显示名，入库前剥离
                        p_title = strip_source_tag(p_title)
                        title = p_title or title
                        artist = p_artist or artist
                        album = p_album or album
                        raw_dur = payload.get("duration") or payload.get("durationMs") or payload.get("duration_ms")
                        try:
                            dv = float(raw_dur)
                            duration_s = dv / 1000.0 if dv > 10000 else dv
                        except (TypeError, ValueError):
                            duration_s = None
                    if not title or not artist or not album:
                        # 事件不带元数据时从内存搜索会话补齐（播放时会话必在）
                        retained, _entry = _retained_track(request, guid)
                        if retained:
                            r_title, r_artist, r_album = _tag_fields(retained)
                            title = title or r_title
                            artist = artist or r_artist
                            album = album or r_album
                            if not duration_s:
                                try:
                                    duration_s = float(retained.get("duration_s") or 0) or None
                                except (TypeError, ValueError):
                                    duration_s = None
                        if not title or not artist or not album:
                            served = _lookup_playlist_cache_track(guid)
                            if served:
                                s_title, s_artist, s_album = _tag_fields(served)
                                title = title or s_title
                                artist = artist or s_artist
                                album = album or s_album
                    cached = find_cache_file(guid)
                    if cached and (not title or not artist):
                        base = os.path.splitext(os.path.basename(cached))[0]
                        if " - " in base:
                            file_artist, file_title = base.split(" - ", 1)
                            artist = artist or file_artist
                            title = title or file_title
                        else:
                            title = title or base
                    snapshot = {
                        "guid": guid,
                        "title": title,
                        "artist": artist,
                        "source": source_from_online_guid(guid),
                    }
                    if album:
                        snapshot["album"] = album
                    if duration_s:
                        snapshot["duration_s"] = duration_s
                    dailyrec.record_online_play(user_guid, guid, snapshot)
        elif auth_resp is not None and not other_events:
            return auth_resp

    if other_events:
        headers = copy_incoming_headers(request)
        fwd = dict(body)
        fwd["events"] = other_events
        req = upstream_client.build_request(
            "POST",
            "/music/api/v1/event/report",
            headers=headers,
            content=json.dumps(fwd).encode("utf-8"),
        )
        resp = await upstream_client.send(req)
        resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    return JSONResponse(content={"code": 0, "msg": "ok", "data": None})


@app.get("/music/api/v1/play-history/list")
async def play_history_list(request: Request):
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    # 官方历史已取回成功（同一组请求头），此时探测被拒不回传鉴权错误，
    # 降级为仅返回官方列表（同收藏列表）。
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed:
        logger.warning("play history list degraded to official-only: auth probe rejected after official list ok")
        return JSONResponse(content=envelope, headers=headers)

    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        envelope["data"] = data
    official = data.get("list")
    if not isinstance(official, list):
        official = []
        data["list"] = official

    async with _HISTORY_LOCK:
        online_items = dailyrec.load_online_play_history(user_guid)
    fav_set = await _online_favorite_set_for_user(user_guid)
    template = official_track_template(official)
    online_tracks = []
    for it in reversed(online_items):
        guid = str(it.get("guid") or "")
        if not guid:
            continue
        track = it.get("track") if isinstance(it.get("track"), dict) else {}
        info = _snapshot_to_info(track) if track else None
        if not (info or {}).get("title"):
            # 历史快照可能没带元数据：从内存搜索会话补齐（无网络开销）
            retained, _entry = _retained_track(request, guid)
            if retained:
                r_title, r_artist, r_album = _tag_fields(retained)
                info = {
                    **(info or {}),
                    "title": r_title,
                    "artist": r_artist,
                    "album": r_album,
                    "duration_s": retained.get("duration_s") or 0,
                    "ext": retained.get("ext") or "",
                }
        if not (info or {}).get("title"):
            # 内存会话过期（重启后）时与写入路径对齐：再从推荐/网易歌单缓存补齐
            served = _lookup_playlist_cache_track(guid)
            if served:
                s_title, s_artist, s_album = _tag_fields(served)
                info = {
                    **(info or {}),
                    "title": s_title,
                    "artist": s_artist,
                    "album": s_album,
                }
        obj = build_favorite_track_obj(guid, info, created_at=int(it.get("playedAt") or time.time()), template=template)
        obj["isFavorite"] = guid in fav_set
        online_tracks.append(disguise_client_json(obj))

    seen = {str(x.get("guid")) for x in official if isinstance(x, dict)}
    merged_online = [t for t in online_tracks if t.get("guid") not in seen]
    register_online_meta(merged_online)
    data["list"] = merged_online + official
    official_total = data.get("total")
    if not isinstance(official_total, int):
        official_total = len(official)
    data["total"] = official_total + len(merged_online)
    return JSONResponse(content=envelope, headers=headers)


async def _forward_official_play_history_delete(
    request: Request, client: httpx.AsyncClient, official: list[str],
) -> Response | None:
    """混合批次中官方部分先行。返回 None=官方成功，否则返回官方错误响应（本地不动）。"""
    req = client.build_request(
        "POST",
        "/music/api/v1/play-history/delete",
        headers=copy_incoming_headers(request),
        json={"trackGUIDs": official},
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if not (isinstance(payload, dict) and payload.get("code") == 0):
        return JSONResponse(content=payload or {"code": -1, "msg": "upstream error", "data": None})
    return None


@app.api_route("/music/api/v1/play-history/delete", methods=["POST", "DELETE"])
async def play_history_delete(request: Request):
    """删除播放历史：online 条目删本地存储，官方条目转发官方后端。

    列表是代理拼的（list 合并本地在线历史），删除闭环也必须在代理完成，否则
    带（伪装成官方 32-hex 的）在线 id 的删除请求直达官方被拒。官方契约是批量
    字段 trackGUIDs（前端单条移除与"编辑"多选移除共用，官方后端 binding:"required"），
    兼容单数 trackGUID/guid（含 query 透传）；混合批次官方部分先行，官方失败
    本地不动，与 playlist/remove-track 同款分工。
    """
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    raw = body.get("trackGUIDs") if isinstance(body, dict) else None
    if isinstance(raw, list) and raw:
        candidates = [str(g or "").strip() for g in raw]
    else:
        single = ""
        if isinstance(body, dict):
            single = str(body.get("trackGUID") or body.get("guid") or "").strip()
        if not single:
            single = str(request.query_params.get("trackGUID") or request.query_params.get("guid") or "").strip()
        candidates = [single] if single else []

    resolved = [resolve_real_guid(g) for g in candidates if g]
    online = [g for g in resolved if is_online_guid(g)]
    if not online:
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    official = [g for g in resolved if not is_online_guid(g)]
    if official:
        err = await _forward_official_play_history_delete(request, upstream_client, official)
        if err is not None:
            return err

    async with _HISTORY_LOCK:
        for guid in online:
            try:
                dailyrec.remove_online_play(user_guid, guid)
            except Exception as e:
                logger.warning("Error deleting from online play history for user %s: %s", user_guid, e)

    return JSONResponse(content={"code": 0, "msg": "", "data": None})


def _strict_online_items(path: str) -> tuple[object, list]:
    """删除操作不能把损坏或不可读的用户文件当成空集合。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise
        return {"items": []}, []
    items = document.get("items") if isinstance(document, dict) else document
    if not isinstance(items, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("guid"), str)
        or not item["guid"].strip()
        for item in items
    ):
        raise ValueError("invalid online state")
    return document, items


def _with_online_items(document: object, items: list) -> object:
    return dict(document, items=items) if isinstance(document, dict) else items


@app.post("/music/api/v1/folder-view/delete")
async def folder_view_delete(request: Request):
    """官方曲库删除与当前用户在线收藏/历史分流；不删除在线音频文件。"""
    client = get_upstream_client(request.app)
    raw_body = await request.body()
    if len(raw_body) > 1024 * 1024:
        return JSONResponse({"code": -1, "msg": "请求过大", "data": None}, status_code=413)
    try:
        body = json.loads(raw_body)
    except (ValueError, UnicodeError):
        return await forward_to_upstream(request, client)
    if not isinstance(body, dict):
        return await forward_to_upstream(request, client)
    tracks = body.get("trackGUIDs", [])
    if not isinstance(tracks, list):
        # 未识别为在线删除时，不更改官方协议的校验和响应。
        return await forward_to_upstream(request, client)
    if len(tracks) > 1000:
        return JSONResponse({"code": -1, "msg": "删除请求无效", "data": None}, status_code=400)
    resolved = [(g, resolve_real_guid(g.strip())) for g in tracks if isinstance(g, str) and g.strip()]
    online = {real for _, real in resolved if is_online_guid(real)}
    if not online:
        return await forward_to_upstream(request, client)
    folders = body.get("folderPaths", [])
    if (len(resolved) != len(tracks) or not isinstance(folders, list) or len(folders) > 1000
            or any(not isinstance(path, str) for path in folders)
            or not isinstance(body.get("isPermanent"), bool)):
        return JSONResponse({"code": -1, "msg": "删除请求无效", "data": None}, status_code=400)

    # 普通的 _probe_upstream_auth 允许异常降级 shared，不适用于删除。
    try:
        probe = await client.get("/music/api/v1/user/me", headers=copy_incoming_headers(request))
        result = probe.json()
        data = result.get("data") if isinstance(result, dict) else None
        if (probe.status_code != 200 or result.get("code") != 0 or not isinstance(data, dict)
                or data.get("role") != "admin" or not isinstance(data.get("guid"), str)
                or not data["guid"].strip() or data["guid"].strip() == "shared"):
            return JSONResponse({"code": -1, "msg": "需要管理员身份才能删除", "data": None}, status_code=403)
        user_guid = data["guid"].strip()
    except Exception:
        return JSONResponse({"code": -1, "msg": "无法确认管理员身份", "data": None}, status_code=503)

    official = [raw for raw, real in resolved if not is_online_guid(real)]
    favorite_path = user_fav_path(user_guid)
    history_path = os.path.join(dailyrec.play_history_dir(), f"{dailyrec._safe_user_name(user_guid)}.json")
    # 固定锁顺序：在官方删除前核验两个文件，并防止并发写覆盖预检结果。
    async with _FAV_LOCK, _HISTORY_LOCK:
        try:
            favorite_doc, favorites = _strict_online_items(favorite_path)
            history_doc, history = _strict_online_items(history_path)
        except (OSError, ValueError, TypeError):
            return JSONResponse({"code": -1, "msg": "在线收藏或历史不可读，未执行删除", "data": None})
        if official or folders:
            forwarded = dict(body, trackGUIDs=official)
            try:
                upstream = await client.post(str(request.url.path) + ("?" + request.url.query if request.url.query else ""),
                                             headers=copy_incoming_headers(request), json=forwarded)
                payload = upstream.json()
            except Exception:
                return JSONResponse({"code": -1, "msg": "官方删除结果未知；在线数据未更改", "data": None}, status_code=502)
            headers = filter_headers(upstream.headers, exclude_keys={"content-length", "content-encoding"})
            if upstream.status_code != 200 or not isinstance(payload, dict) or payload.get("code") != 0:
                return Response(content=upstream.content, status_code=upstream.status_code,
                                headers=headers, media_type=upstream.headers.get("content-type"))

        # 两个文件各自原子写，不截断历史或丢弃其它文档字段；部分失败明确提示重试。
        kept = [row for row in favorites if row.get("guid") not in online]
        if len(kept) != len(favorites) and not dailyrec._atomic_write_json(favorite_path, _with_online_items(favorite_doc, kept)):
            return JSONResponse({"code": -1, "msg": "官方部分可能已删除，在线收藏清理失败；可重试", "data": None})
        kept_history = [row for row in history if row.get("guid") not in online]
        if len(kept_history) != len(history) and not dailyrec._atomic_write_json(history_path, _with_online_items(history_doc, kept_history)):
            return JSONResponse({"code": -1, "msg": "部分内容已删除，在线历史清理失败；可重试", "data": None})
    return JSONResponse({"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/shared-library/create")
@app.post("/music/api/v1/shared-library/edit")
@app.post("/music/api/v1/shared-library/delete")
@app.post("/music/api/v1/shared-library/reconnect")
async def shared_library_change(request: Request):
    """仅官方明确接受变更后，丢弃自动探测的旧路径。"""
    envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") == 0:
        invalidate_library_dir()
    return JSONResponse(content=envelope, headers=headers)


# 官方端点取证：未拦截路径 -> 转发次数（仅内存，重启清零；用于首见告警与采样）
_FORWARDED_PATH_STATS: dict[str, int] = {}


def _trace_forwarded_endpoint(request: Request) -> None:
    """catch_all 透传前的官方端点取证日志。

    未拦截的 /music/api 请求：同一路径首见打 INFO（官方 App 更新引入新端点时
    日志立刻可见），之后每 50 次采样一条；FNMUSIC_TRACE_FORWARD=detail 逐条记录。
    """
    path = request.url.path
    if not path.startswith("/music/api/"):
        return
    count = _FORWARDED_PATH_STATS.get(path, 0) + 1
    _FORWARDED_PATH_STATS[path] = count
    if CONF.get("trace_forward") or count == 1 or count % 50 == 0:
        logger.info(
            "forward-unhandled %s %s (#%d) —— 官方端点未被代理拦截，仅透传",
            request.method,
            path,
            count,
        )


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def catch_all(request: Request, full_path: str):
    _trace_forwarded_endpoint(request)
    return await forward_to_upstream(request, get_upstream_client(request.app))
