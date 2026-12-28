"""音乐源规范 v1 的数据模型与容错解析。

宿主内部沿用既有的统一曲目 item（dict，字段与 musicdl/网易/洛雪归一化结果同构），
本模块只负责线协议 JSON ↔ 内部表示的转换，以及取流/歌词等结果 DTO。

解析原则（docs/MUSIC_SOURCE_SPEC.md「容错」）：标量类型不符时取默认值而不是抛错；
结构缺失（无 id、无标题、id 含冒号）的曲目整条丢弃；storable 缺失按 False。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import Any, Mapping

from .spec import STREAM_KINDS

# 内部 item 的固定字段（线协议 Track 同名字段一一对应；lyric 由宿主自己填）
TRACK_TEXT_FIELDS = ("id", "title", "version", "artist", "artist_id", "album", "album_id",
                     "ext", "cover_url")
_TRACK_LIST_FIELDS = ("artists", "qualities")


def _text(value: object, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return str(value)
    return default


def _number(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value) if isinstance(value, (int, float)) else float(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        return default
    # 非有限值不能写入客户端 JSON，不能让单曲的异常时长拖垮整页。
    return number if isfinite(number) else default


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    return int(_number(value, default))


def _str_list(value: object) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [_text(item) for item in value if _text(item)]
    text = _text(value)
    return [text] if text else []


def _str_dict(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {_text(key): _text(val) for key, val in value.items() if _text(key)}


def track_to_wire(item: Mapping[str, Any]) -> dict[str, Any]:
    """内部 item → 线协议 Track（回传给音乐源；meta 原样带回）。"""
    wire: dict[str, Any] = {
        "id": _text(item.get("id")),
        "title": _text(item.get("title")),
        "version": _text(item.get("version")),
        "artist": _text(item.get("artist")),
        "artists": _str_list(item.get("artists")),
        "artist_id": _text(item.get("artist_id")),
        "album": _text(item.get("album")),
        "album_id": _text(item.get("album_id")),
        "duration_s": _number(item.get("duration_s")),
        "ext": _text(item.get("ext")),
        "file_size": _int(item.get("file_size")),
        "cover_url": _text(item.get("cover_url")),
    }
    qualities = _str_list(item.get("qualities"))
    if qualities:
        wire["qualities"] = qualities
    meta = item.get("meta")
    wire["meta"] = dict(meta) if isinstance(meta, Mapping) else {}
    return wire


def item_from_wire(data: object, source: str) -> dict[str, Any] | None:
    """线协议 Track → 内部统一 item；结构不合规则返回 None（调用方丢弃该条）。

    id 不得含冒号：在线 GUID 形如 online:<源>:<id>，冒号会把源段挤走，
    导致宿主无法把这条曲目路由回它的音乐源。
    """
    if not isinstance(data, Mapping):
        return None
    track_id = _text(data.get("id"))
    title = _text(data.get("title"))
    if not track_id or not title or ":" in track_id:
        return None
    item: dict[str, Any] = {"id": track_id, "source": source, "title": title}
    for name in TRACK_TEXT_FIELDS:
        if name in ("id", "title"):
            continue
        item[name] = _text(data.get(name))
    for name in _TRACK_LIST_FIELDS:
        item[name] = _str_list(data.get(name))
    item["duration_s"] = _number(data.get("duration_s"))
    item["file_size"] = _int(data.get("file_size"))
    item["lyric"] = ""
    meta = data.get("meta")
    item["meta"] = dict(meta) if isinstance(meta, Mapping) else {}
    return item


def items_from_wire(raw: object, source: str) -> list[dict[str, Any]]:
    if not isinstance(raw, (list, tuple)):
        return []
    items = [item_from_wire(entry, source) for entry in raw]
    return [item for item in items if item is not None]


@dataclass
class StreamLocator:
    """取流结果：宿主据此拉字节。storable=False 的流宿主绝不落盘。"""

    kind: str                      # "url" | "relay"
    storable: bool = False
    url: str = ""                  # kind=url：直链
    path: str = ""                 # kind=relay：音乐源服务上的绝对路径（可带 query）
    headers: dict[str, str] = field(default_factory=dict)
    ext: str = ""
    mime: str = ""
    size: int | None = None
    quality: str = ""              # 实际交付的档位
    expires_at: float | None = None

    @property
    def relay(self) -> bool:
        return self.kind == "relay"

    @classmethod
    def from_wire(cls, data: object) -> "StreamLocator":
        """容错解析；kind 或地址缺失/不合法时抛 ValueError（调用方转为 invalid_request）。"""
        if not isinstance(data, Mapping):
            raise ValueError("locator must be an object")
        kind = _text(data.get("kind")).lower()
        if kind not in STREAM_KINDS:
            raise ValueError("locator.kind must be one of " + ", ".join(STREAM_KINDS))
        url = _text(data.get("url"))
        path = _text(data.get("path"))
        if kind == "url":
            lowered = url.lower()
            if not (lowered.startswith("http://") or lowered.startswith("https://")):
                raise ValueError("locator.url must be an http(s) URL")
        elif not path.startswith("/") or path.startswith("//"):
            raise ValueError("locator.path must be an absolute path on the source service")
        size = _int(data.get("size")) if data.get("size") not in (None, "") else 0
        expires = _number(data.get("expires_at")) if data.get("expires_at") not in (None, "") else 0.0
        return cls(
            kind=kind,
            storable=data.get("storable") is True,
            url=url,
            path=path,
            headers=_str_dict(data.get("headers")),
            ext=_text(data.get("ext")).lower().lstrip("."),
            mime=_text(data.get("mime")),
            size=size or None,
            quality=_text(data.get("quality")),
            expires_at=expires if expires > 0 else None,
        )


@dataclass
class StreamResult:
    locator: StreamLocator
    quality: str = ""              # 实际交付档位（缺省取 locator.quality）


@dataclass
class Lyrics:
    lyric: str = ""
    tlyric: str = ""
    klyric: str = ""
    lyric_user: str = ""
    trans_user: str = ""

    @property
    def empty(self) -> bool:
        return not (self.lyric or self.tlyric or self.klyric)

    @classmethod
    def from_wire(cls, data: object) -> "Lyrics | None":
        if not isinstance(data, Mapping):
            return None
        if data.get("lyric") is None and not (data.get("tlyric") or data.get("klyric")):
            return None
        return cls(lyric=_text(data.get("lyric")), tlyric=_text(data.get("tlyric")),
                   klyric=_text(data.get("klyric")), lyric_user=_text(data.get("lyric_user")),
                   trans_user=_text(data.get("trans_user")))


@dataclass
class SearchPage:
    """search 能力结果：items 为内部统一 item；partial 表示部分上游失败（不可当完整结果缓存）。"""

    items: list[dict[str, Any]]
    partial: bool = False
    has_more: bool | None = None
    total: int | None = None

    @classmethod
    def from_wire(cls, data: Mapping[str, Any], source: str) -> "SearchPage":
        items = items_from_wire(data.get("items"), source)
        has_more = data.get("has_more")
        total = data.get("total")
        partial = bool(data.get("partial")) or bool(data.get("errors"))
        return cls(items=items, partial=partial,
                   has_more=bool(has_more) if isinstance(has_more, bool) else None,
                   total=_int(total) or None)


_BLANK = ("", [], 0, 0.0)


def stub_info(source: str, track_id: str) -> dict[str, Any]:
    """在线详情的空壳（宿主 info 形态）：字段齐全但都是空值，各读取点不必判缺键。"""
    return {
        "id": track_id,
        "source": source,
        "title": "",
        "artist": "",
        "album": "",
        "duration_s": 0,
        "ext": "mp3",
        "file_size": 0,
        "cover_url": "",
        "lyric": "",
    }


def merge_track(item: Mapping[str, Any], fresh: Mapping[str, Any]) -> dict[str, Any]:
    """曲目补全：以音乐源回填的为准，它没给（空值）的字段沿用宿主持有的旧值
    （标题、封面等不因一次补全而丢）。"""
    merged = {**item, **fresh}
    for key, value in fresh.items():
        if key != "id" and value in _BLANK and item.get(key) not in (None, *_BLANK):
            merged[key] = item[key]
    return merged
