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

try:
    from ..quality_policy import QUALITY_LEVELS, normalize_quality
except ImportError:  # 脚本式启动（uvicorn --app-dir proxy，无包上下文）
    from quality_policy import QUALITY_LEVELS, normalize_quality  # type: ignore
from .client import SourceClient
from .errors import SourceError, UnsupportedCapability
from .manifest import Manifest
from .models import (Lyrics, SearchPage, StreamLocator, StreamResult, item_from_wire,
                     merge_track, stub_info, track_to_wire)
from .stream import PreparedStream, StreamRequest, direct_client


class SourceBackend:
    """能力接口抽象基类。

    子类按能力实现 ``cap_<能力>``（单操作能力）或 ``cap_<能力>_<操作>``（多操作
    能力如 catalog/recommend/account/script_sources）方法；invoke() 按名字分派，
    未实现即 UnsupportedCapability。取流见 stream.open_stream() 与下面的钩子。
    """

    id: str
    manifest: Manifest
    # 在线 GUID 的源段没有命中任何音源时是否回落到这里（musicdl 的条目以平台名为源段）
    wildcard_sources = False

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
        """是否有独立的实现。进程内适配器以适配器上确有对应方法为准——清单声明了
        能力不等于有独立实现（如洛雪、musicdl 的歌词取自详情接口的内嵌字段）；
        取流以 prepare_stream 是否被覆写为准。进程外音源不带操作时只能确认能力
        声明，操作级以调用结果为准。"""
        if not self.manifest.has(capability):
            return False
        if op is not None:
            return getattr(self, f"cap_{capability}_{op}", None) is not None
        if capability == "stream":
            return type(self).prepare_stream is not SourceBackend.prepare_stream
        return self.remote or getattr(self, f"cap_{capability}", None) is not None

    async def invoke(self, capability: str, op: str | None = None, /, request: Any = None,
                     **args: Any) -> Any:
        """分派到 cap_* 方法。request 是宿主的请求对象（内置适配器据此取 HTTP 客户端）。"""
        if not self.manifest.has(capability):
            raise UnsupportedCapability(capability, op)
        name = f"cap_{capability}" if op is None else f"cap_{capability}_{op}"
        method = getattr(self, name, None)
        if method is None:
            raise UnsupportedCapability(capability, op)
        return await method(request, **args)

    def accepts(self, guid: str, conf: Any, source: str) -> bool:
        """这条在线 GUID 此刻是否归它管（启用状态、子平台白名单、常驻模式等）。"""
        return True

    async def online_info(self, request: Any, guid: str, track_id: str,
                          include_lyric: bool = True) -> dict[str, Any] | None:
        """在线详情，宿主 info 形态（见 stub_info）。track_id 是音乐源眼中的曲目 id。

        进程内适配器覆写本方法，沿用各自的归一化。这里的通用实现给进程外音源：
        track 能力补详情、lyric 能力取词，二者都没有返回 None；失败抛 SourceError。
        """
        info: dict[str, Any] | None = None
        item = {"id": track_id, "source": self.id, "title": ""}
        if self.has("track"):
            fresh = await self.track(item)
            if fresh is not None:
                info = {**fresh, "lyric": ""}
        if include_lyric and self.has("lyric"):
            try:
                lyrics = await self.lyric(info or item)
            except SourceError:
                # 取词是附加能力，失败不能丢掉已经拿到的曲目详情。
                if info is None:
                    raise
                return info
            text = str(lyrics.lyric or "").strip() if lyrics is not None else ""
            if text:
                info = {**(info if info is not None else stub_info(self.id, track_id)), "lyric": text}
        return info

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

    # ---- 取流钩子（stream.open_stream 调用；声明了 stream 能力的后端必须实现 prepare_stream）
    async def prepare_stream(self, req: StreamRequest) -> PreparedStream | None:
        """按音源解析出一条待发送的请求；None = 这条流现在给不出。"""
        raise UnsupportedCapability("stream")

    def on_sent(self, req: StreamRequest, prepared: PreparedStream, resp: httpx.Response) -> None:
        """请求已发出并拿到响应头；可在此按状态码直接抛错。"""

    def on_send_error(self, req: StreamRequest, prepared: PreparedStream, exc: Exception) -> None:
        """发送或首字节读取抛错；在此使钉链失效（超时类错误通常保留）。"""

    def on_rejected(self, req: StreamRequest, prepared: PreparedStream, resp: httpx.Response) -> None:
        """响应不可用（非 200/206、正文是文本、忽略 identity 编码）；可在此抛死链信号。"""

    def on_empty(self, req: StreamRequest, prepared: PreparedStream) -> None:
        """首字节为空；可在此抛死链信号。"""

    def pick_ext(self, req: StreamRequest, prepared: PreparedStream, resp: httpx.Response,
                 first: bytes) -> str | None:
        """定容器扩展名：字节零处的音频签名优先于取链格式和 CDN Content-Type。
        非零 Range 的中间帧不能用于推断整个文件的容器。"""
        if req.host is not None and not req.host._nonzero_range(req.range_header):
            detected = req.host._sniff_audio_ext(first)
            if detected:
                return detected
        return prepared.ext

    def actual_quality(self, req: StreamRequest, prepared: PreparedStream,
                       resp: httpx.Response) -> str:
        """实际交付档位：下载请求以服务端明确返回的档位响应头为准。"""
        if req.purpose == "download":
            evidence = resp.headers.get("x-actual-quality") or resp.headers.get("x-audio-quality")
            if evidence and req.host is not None:
                return req.host._netease_quality_evidence({"actual_quality": evidence})
        return prepared.quality


class HttpSourceBackend(SourceBackend):
    """第三方音乐源进程：能力经 /source/v1 线协议转发，返回值按规范解析。"""

    def __init__(self, manifest: Manifest, client: SourceClient) -> None:
        super().__init__(manifest)
        self.client = client

    async def invoke(self, capability: str, op: str | None = None, /, request: Any = None,
                     **args: Any) -> Any:
        """单操作能力走基类分派到下面的 cap_*（解析成统一对象）；多操作能力
        （catalog 等）原样转发，返回规范定义的归一化 JSON。"""
        if op is None:
            return await super().invoke(capability, None, request, **args)
        if not self.manifest.has(capability):
            raise UnsupportedCapability(capability, op)
        payload = {key: value for key, value in args.items() if value is not None}
        return await self.client.call(capability, payload, op=op)

    def accepts(self, guid: str, conf: Any, source: str) -> bool:
        from .gateway import enabled_ids  # 延迟导入：gateway 依赖本模块
        return source in enabled_ids(conf)

    # ---- 单操作能力：内部 item 上线前转成线协议 Track，返回值解析成统一对象 ----
    async def cap_search(self, request: Any, query: str, *, limit: int, offset: int = 0,
                         page: int = 1, platforms: Sequence[str] | None = None) -> SearchPage:
        args: dict[str, Any] = {"query": query, "limit": limit}
        if offset:
            args["offset"] = offset
        if page > 1:
            args["page"] = page
        if platforms:
            args["platforms"] = list(platforms)
        data = await self.client.call("search", args)
        return SearchPage.from_wire(data, self.id)

    async def cap_track(self, request: Any, track: dict[str, Any]) -> dict[str, Any] | None:
        """曲目补全：音源未回填的字段沿用宿主持有的旧值（标题、封面等不因补全而丢）。"""
        data = await self.client.call("track", {"track": track_to_wire(track)})
        merged = item_from_wire(data.get("track"), self.id)
        return merge_track(track, merged) if merged is not None else None

    async def cap_stream(self, request: Any, track: dict[str, Any], quality: str,
                         purpose: str = "playback") -> StreamResult:
        data = await self.client.call(
            "stream", {"track": track_to_wire(track), "quality": quality, "purpose": purpose})
        try:
            locator = StreamLocator.from_wire(data.get("locator"))
        except ValueError as exc:
            raise SourceError("invalid_request", str(exc), capability="stream") from exc
        return StreamResult(locator=locator, quality=str(data.get("quality") or locator.quality))

    async def cap_lyric(self, request: Any, track: dict[str, Any]) -> Lyrics | None:
        data = await self.client.call("lyric", {"track": track_to_wire(track)})
        return Lyrics.from_wire(data)

    async def health(self) -> dict[str, Any]:
        return await self.client.health()

    async def open_relay(self, locator: StreamLocator, headers: dict[str, str]) -> httpx.Response:
        """中继流：向音乐源服务本身请求 locator.path（只允许其自身路径）。"""
        request = self.client.build_request("GET", locator.path, headers=headers)
        return await self.client.send(request, stream=True)

    # ---- 取流：按档位阶梯逐级降档取 StreamLocator，再把它变成一条待发送的请求
    async def prepare_stream(self, req: StreamRequest) -> PreparedStream | None:
        item = await self._stream_item(req)
        storing = req.purpose == "download" or req.require_storable
        failure: SourceError | None = None
        for quality in self._quality_candidates(req):
            try:
                result = await self.stream(item, quality, purpose=req.purpose)
            except SourceError as exc:
                if exc.code != "quality_unavailable":
                    raise
                failure = exc
                continue
            if storing and not result.locator.storable:
                # 这条曲目在该档位只有原厂加密格式（清单只能声明到档位，是否可存
                # 要看逐曲上报）：可播不可存，落盘用途视同该档不可用，继续降档
                failure = failure or SourceError("quality_unavailable", "档位不可存储",
                                                  capability="stream", op="")
                continue
            return self._locate(result.locator, req)
        if failure is not None:
            raise failure
        return None

    async def _stream_item(self, req: StreamRequest) -> dict[str, Any]:
        """取流要回传的曲目：宿主持有的条目优先；缺 meta 时经 track 能力补全
        （重启后收藏/歌单里的第三方曲目只剩 GUID，全靠这一步找回）。"""
        item = dict(req.info) if isinstance(req.info, dict) else None
        if (item is None or not item.get("meta")) and self.has("track"):
            try:
                fresh = await self.track(item or {"id": req.track_id, "source": self.id})
            except SourceError:
                fresh = None
            if fresh:
                item = fresh
        return item or {"id": req.track_id, "source": self.id, "title": ""}

    def _quality_candidates(self, req: StreamRequest) -> list[str]:
        """目标档位及以下的已声明档位，从高到低；只降不升。要落盘的流（下载，
        或宿主标明 require_storable 的后台保存）只在可存储档位里选：原厂加密
        格式可播不可存，落盘时逐级降到可存档位，没有可存档位就给不出。"""
        target = req.quality_override
        if target is None and req.host is not None and req.purpose != "download":
            target = req.host.effective_play_quality_conf()
        try:
            index = QUALITY_LEVELS.index(normalize_quality(target, default=None))
        except ValueError:
            index = len(QUALITY_LEVELS) - 1
        manifest = self.manifest
        declared = (manifest.storable_qualities if (req.purpose == "download" or req.require_storable)
                    else manifest.qualities)
        return [quality for quality in reversed(QUALITY_LEVELS[:index + 1]) if quality in declared]

    def _locate(self, locator: StreamLocator, req: StreamRequest) -> PreparedStream:
        headers = {**req.headers, **locator.headers}
        if locator.kind == "url":
            owned = direct_client()
            return PreparedStream(
                request=owned.build_request("GET", locator.url, headers=headers), client=owned,
                owned=True, ext=locator.ext or None, quality=locator.quality, info=req.info,
                storable=locator.storable, state={"locator": locator})
        return PreparedStream(
            request=self.client.build_request("GET", locator.path, headers=headers),
            client=self.client.http, ext=locator.ext or None, quality=locator.quality,
            info=req.info, storable=locator.storable, state={"locator": locator})
