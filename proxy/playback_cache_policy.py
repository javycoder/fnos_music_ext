"""试听与 HLS 缓存清理策略：纯标准库，供宿主代理与 WebUI 共用。"""
from __future__ import annotations

from dataclasses import dataclass
import os

SIZE_ENABLED_KEY = "FNMUSIC_PLAYBACK_CACHE_SIZE_ENABLED"
MAX_MB_KEY = "FNMUSIC_PLAYBACK_CACHE_MAX_MB"
AGE_ENABLED_KEY = "FNMUSIC_PLAYBACK_CACHE_AGE_ENABLED"
MAX_AGE_DAYS_KEY = "FNMUSIC_PLAYBACK_CACHE_MAX_AGE_DAYS"

DEFAULT_MAX_MB = 512
DEFAULT_MAX_AGE_DAYS = 14
MAX_MB_LIMIT = 102400
MAX_AGE_DAYS_LIMIT = 3650
DAY_SECONDS = 86400

WEBUI_SCHEMA = {
    SIZE_ENABLED_KEY: {
        "kind": "bool", "default": "true", "group": "storage",
        "reload": "hot", "label": "启用缓存容量上限",
    },
    MAX_MB_KEY: {
        "kind": "int", "default": "512", "min": 1, "max": MAX_MB_LIMIT,
        "strict": True, "group": "storage", "reload": "hot",
        "label": "试听与转码缓存上限（MB）",
    },
    AGE_ENABLED_KEY: {
        "kind": "bool", "default": "true", "group": "storage",
        "reload": "hot", "label": "启用缓存存活时间",
    },
    MAX_AGE_DAYS_KEY: {
        "kind": "int", "default": "14", "min": 1, "max": MAX_AGE_DAYS_LIMIT,
        "strict": True, "group": "storage", "reload": "hot",
        "label": "缓存保留天数",
    },
}


@dataclass(frozen=True)
class PlaybackCachePolicy:
    size_enabled: bool
    max_bytes: int
    age_enabled: bool
    max_age_seconds: int


_TRUE_VALUES = frozenset(("true", "1", "yes", "on"))
_FALSE_VALUES = frozenset(("false", "0", "no", "off", ""))


def _boolean(key: str, raw) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ValueError(f"{key}: 期望 true/false，收到 {raw!r}")


def _integer(key: str, raw, minimum: int, maximum: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ValueError(f"{key}: 期望整数，收到 {raw!r}")
    text = str(raw).strip()
    if not text or any(char not in "0123456789" for char in text):
        raise ValueError(f"{key}: 期望整数，收到 {raw!r}")
    value = int(text)
    if value < minimum or value > maximum:
        raise ValueError(f"{key}: 超出允许范围 {minimum}–{maximum}")
    return value


def parse_playback_cache_policy(values) -> PlaybackCachePolicy:
    """按合并后的最终配置解析整组策略；任一项非法即抛 ValueError。"""
    source = values or {}
    size_enabled = _boolean(
        SIZE_ENABLED_KEY,
        source.get(SIZE_ENABLED_KEY, "true"),
    )
    max_mb = _integer(
        MAX_MB_KEY,
        source.get(MAX_MB_KEY, str(DEFAULT_MAX_MB)),
        1,
        MAX_MB_LIMIT,
    )
    age_enabled = _boolean(
        AGE_ENABLED_KEY,
        source.get(AGE_ENABLED_KEY, "true"),
    )
    max_age_days = _integer(
        MAX_AGE_DAYS_KEY,
        source.get(MAX_AGE_DAYS_KEY, str(DEFAULT_MAX_AGE_DAYS)),
        1,
        MAX_AGE_DAYS_LIMIT,
    )
    if not size_enabled and not age_enabled:
        raise ValueError("缓存容量上限与存活时间不能同时关闭")
    return PlaybackCachePolicy(
        size_enabled=size_enabled,
        max_bytes=max_mb * 1024 * 1024,
        age_enabled=age_enabled,
        max_age_seconds=max_age_days * DAY_SECONDS,
    )


def policy_from_environment(environ=None) -> PlaybackCachePolicy | None:
    """从环境变量读取策略；冷启动非法时返回 None，由调用方暂停自动回收。"""
    source = os.environ if environ is None else environ
    try:
        return parse_playback_cache_policy({
            key: source[key]
            for key in WEBUI_SCHEMA
            if key in source
        })
    except (TypeError, ValueError):
        return None
