"""内置音源适配器的公共部分。

内置音源的取数函数都在应用主体（proxy/app.py）里；适配器经 host 按名晚绑定调用，
不 import 具体函数——测试对 app 模块的猴补丁（客户端工厂、取数函数、钉链表）照常
生效。host 只需支持属性访问：属性名即 app 模块的全局名。
"""
from __future__ import annotations

from typing import Any

from ..backend import SourceBackend
from ..manifest import Manifest
from ..models import SearchPage, merge_track
from ..stream import StreamRequest


def search_page(result: Any) -> Any:
    """既有取数函数的返回值 → SearchPage。

    None 与带 errors 的结果都是「部分失败」（不可当完整结果缓存）；空列表是完整
    结果（深分页据此判定取尽）。非列表/字典的哨兵（被同用户新词取代的搜索）原样
    透传给聚合层识别。
    """
    if result is None:
        return SearchPage([], partial=True)
    if isinstance(result, dict):
        return SearchPage(list(result.get("items") or []),
                          partial=bool(result.get("errors") or result.get("ok") is False))
    if isinstance(result, list):
        return SearchPage(list(result), partial=bool(getattr(result, "partial", False)))
    return result


def is_downgraded(req: StreamRequest) -> bool:
    """播放请求的强制降档（试听 / 无损黑名单回退），只在从字节零取整文件时生效。"""
    host = req.host
    return (req.purpose != "download" and bool(req.force_mp3 or host._lossless_is_blacklisted(req.guid))
            and not req.range_header)


class BuiltinBackend(SourceBackend):
    """进程内适配器：manifest 来自 builtin/__init__.py，host 是应用主体的晚绑定通道。"""

    def __init__(self, manifest: Manifest, host: Any) -> None:
        super().__init__(manifest)
        self._host = host

    def _app(self, request: Any) -> Any:
        """既有取数函数要的是 app（据此取各音源的 HTTP 客户端）；没有请求上下文
        （经类型化包装直接调用）时用应用主体自己的 app。"""
        return request.app if request is not None else self._host.app

    async def online_info(self, request: Any, guid: str, track_id: str,
                          include_lyric: bool = True) -> dict[str, Any] | None:
        """在线详情：各适配器把应用主体既有的归一化原样搬过来覆写。"""
        raise NotImplementedError

    async def cap_track(self, request: Any, track: dict[str, Any]) -> dict[str, Any] | None:
        """曲目详情补全：内置音源即不带歌词的在线详情，没给出的字段沿用传入条目。"""
        guid = self._host.online_guid_from_item(track)
        info = await self.online_info(request, guid, self._host._backend_track_id(self, guid),
                                      include_lyric=False)
        return merge_track(track, info) if info else None
