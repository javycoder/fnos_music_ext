"""音乐源抽象接口——应用主体唯一可调用的入口。

- SourceBackend：能力接口的抽象基类。应用主体只认它的类型化方法与 invoke()，
  不出现任何具体音源的名字。
- 内置音源（musicdl / 网易云 / 洛雪）是进程内适配器（runtime.kind=builtin，
  见 builtin/ 包）：薄封装各自既有的取数函数，行为与改造前逐字节一致。
- 第三方音乐源是独立进程（runtime.kind=python），经 HttpSourceBackend 走
  /source/v1 线协议（docs/MUSIC_SOURCE_SPEC.md）。

失败一律抛 SourceError（code 见 spec.ERROR_CODES）；未声明的能力抛
UnsupportedCapability，由应用主体决定回退（如沿用官方上游）。
"""
from __future__ import annotations

from typing import Any, Sequence

import httpx

from .client import SourceClient
from .errors import SourceError, UnsupportedCapability
from .manifest import Manifest
from .models import (Lyrics, SearchPage, StreamLocator, StreamResult, item_from_wire,
                     track_to_wire)


class SourceBackend:
    """能力接口抽象基类。

    子类按能力实现 ``cap_<能力>``（单操作能力）或 ``cap_<能力>_<操作>``（多操作
    能力如 catalog/recommend/account/script_sources）方法；invoke() 按名字分派，
    未实现即 UnsupportedCapability。
    """

    id: str
    manifest: Manifest

    def __init__(self, manifest: Manifest) -> None:
        self.manifest = manifest
        self.id = manifest.id

    @property
    def kind(self) -> str:
        """builtin=进程内适配器；python=独立进程。"""
        return self.manifest.runtime_kind

    @property
    def remote(self) -> bool:
        """是否为进程外的第三方音乐源（需要身份校验与线协议）。"""
        return self.manifest.runtime_kind != "builtin"

    def has(self, capability: str) -> bool:
        return self.manifest.has(capability)

    def implements(self, capability: str, op: str | None = None) -> bool:
        """是否实现了该能力（及操作）。进程外音源只能确认能力声明，操作级以调用结果为准。"""
        if not self.manifest.has(capability):
            return False
        if op is None:
            return True
        return getattr(self, f"cap_{capability}_{op}", None) is not None

    async def invoke(self, capability: str, op: str | None = None, /, **args: Any) -> Any:
        if not self.manifest.has(capability):
            raise UnsupportedCapability(capability, op)
        name = f"cap_{capability}" if op is None else f"cap_{capability}_{op}"
        method = getattr(self, name, None)
        if method is None:
            raise UnsupportedCapability(capability, op)
        return await method(**args)

    # ---- 类型化包装：子类返回已解析的对象，这里只负责分派 ----------------
    async def search(self, query: str, *, limit: int, offset: int = 0, page: int = 1,
                     platforms: Sequence[str] | None = None) -> SearchPage:
        """单曲搜索。offset（条偏移）与 page（页号，1=首页）二选一由音源自行取舍。"""
        return await self.invoke("search", query=query, limit=limit, offset=offset,
                                 page=page, platforms=list(platforms or []))

    async def track(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """曲目详情补全（封面、时长、可提供档位等）；无结果返回 None。"""
        return await self.invoke("track", track=item)

    async def stream(self, item: dict[str, Any], quality: str, *,
                     purpose: str = "playback") -> StreamResult:
        """按档位取流。该档不可用抛 quality_unavailable，由应用主体逐级降档。"""
        return await self.invoke("stream", track=item, quality=quality, purpose=purpose)

    async def lyric(self, item: dict[str, Any]) -> Lyrics | None:
        return await self.invoke("lyric", track=item)

    async def health(self) -> dict[str, Any]:
        return {"ok": True}


class HttpSourceBackend(SourceBackend):
    """第三方音乐源进程：能力经 /source/v1 线协议转发，返回值按规范解析。"""

    def __init__(self, manifest: Manifest, client: SourceClient) -> None:
        super().__init__(manifest)
        self.client = client

    async def invoke(self, capability: str, op: str | None = None, /, **args: Any) -> Any:
        if not self.manifest.has(capability):
            raise UnsupportedCapability(capability, op)
        payload = {key: value for key, value in args.items() if value is not None}
        return await self.client.call(capability, payload, op=op)

    async def search(self, query: str, *, limit: int, offset: int = 0, page: int = 1,
                     platforms: Sequence[str] | None = None) -> SearchPage:
        args: dict[str, Any] = {"query": query, "limit": limit}
        if offset:
            args["offset"] = offset
        if page > 1:
            args["page"] = page
        if platforms:
            args["platforms"] = list(platforms)
        data = await self.invoke("search", **args)
        return SearchPage.from_wire(data, self.id)

    async def track(self, item: dict[str, Any]) -> dict[str, Any] | None:
        data = await self.invoke("track", track=track_to_wire(item))
        merged = item_from_wire(data.get("track"), self.id)
        if merged is None:
            return None
        # 音源未回填的字段沿用宿主持有的旧值（标题、封面等不因补全而丢）
        for key, value in merged.items():
            if value in ("", [], 0, 0.0) and key != "id" and item.get(key) not in ("", [], 0, 0.0, None):
                merged[key] = item[key]
        return {**item, **merged}

    async def stream(self, item: dict[str, Any], quality: str, *,
                     purpose: str = "playback") -> StreamResult:
        data = await self.invoke("stream", track=track_to_wire(item), quality=quality, purpose=purpose)
        try:
            locator = StreamLocator.from_wire(data.get("locator"))
        except ValueError as exc:
            raise SourceError("invalid_request", str(exc), capability="stream") from exc
        return StreamResult(locator=locator, quality=str(data.get("quality") or locator.quality))

    async def lyric(self, item: dict[str, Any]) -> Lyrics | None:
        data = await self.invoke("lyric", track=track_to_wire(item))
        return Lyrics.from_wire(data)

    async def health(self) -> dict[str, Any]:
        return await self.client.health()

    async def open_relay(self, locator: StreamLocator, headers: dict[str, str]) -> httpx.Response:
        """中继流：向音乐源服务本身请求 locator.path（只允许其自身路径）。"""
        request = self.client.build_request("GET", locator.path, headers=headers)
        return await self.client.send(request, stream=True)
