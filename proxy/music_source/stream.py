"""取流编排：应用主体与各音乐源共用的唯一取流流程。

    解析（prepare_stream，音源各自实现）
      → 发请求 → 校验响应 → 读首字节 → 定扩展名

发送、校验、首字节读取与资源所有权在这里统一完成，音源只在钩子里做自己的收尾
（钉链失效、冷却标记、死链信号）。返回 None 一律表示「这条流现在给不出」，由
应用主体按既有语义回退；storable 随结果带出并写在响应扩展上，落盘路径据此设防。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

# storable 落在 httpx.Response.extensions 上：响应对象是各落盘路径已有的入参，
# 不必改变 _open_online_stream 的返回形状
SOURCE_EXT = "fnmusic.source"
STORABLE_EXT = "fnmusic.storable"


@dataclass
class StreamRequest:
    """一次取流的输入。track_id 是在线 GUID 去掉 online:<源>: 前缀后的曲目 id。"""

    request: Any                         # 发起请求的 Request（合成请求亦可）
    guid: str
    track_id: str = ""
    range_header: str | None = None
    force_mp3: bool = False
    fresh_url: bool = False
    refresh: bool = False
    quality_override: str | None = None
    purpose: str = "playback"
    generation: int | None = None
    info: dict[str, Any] | None = None   # 宿主持有的曲目条目（可能没有）
    host: Any = None                     # 宿主通用工具通道（嗅探扩展名、音质取证等）
    require_storable: bool = False       # 这条流要落盘：只在可存储档位里取，取不到即给不出
    headers: dict[str, str] = field(default_factory=lambda: {"Accept-Encoding": "identity"})


@dataclass
class PreparedStream:
    """解析结果：一条待发送的请求，及其音源私有的状态（原样回传给各钩子）。"""

    request: httpx.Request
    client: httpx.AsyncClient
    owned: bool = False                  # client 为本条流专用，所有权随流转移给调用方
    ext: str | None = None
    quality: str = "unknown"
    info: dict[str, Any] | None = None
    storable: bool = True
    state: Any = None


@dataclass
class OpenedStream:
    """已取到首字节的流。response / owned 的所有权在调用方：用完必须关闭。"""

    response: httpx.Response
    owned: httpx.AsyncClient | None
    ext: str | None
    info: dict[str, Any] | None
    chunks: AsyncIterator[bytes]
    first: bytes
    quality: str = "unknown"
    storable: bool = True

    def as_tuple(self, *, include_quality: bool = False) -> tuple:
        """_open_online_stream 的历史返回形状（含 / 不含实际档位）。"""
        result = (self.response, self.owned, self.ext, self.info, self.chunks, self.first)
        return (*result, self.quality or "unknown") if include_quality else result


def is_storable(response: Any) -> bool:
    """已打开的流是否允许落盘。取流时的申报写在响应扩展上；没有标记的视为可存。"""
    extensions = getattr(response, "extensions", None)
    return not isinstance(extensions, dict) or extensions.get(STORABLE_EXT) is not False


# 直链客户端的读超时要容忍 CDN 中途限速：固定短超时会把长曲在 70-80% 处掐断
DIRECT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)


def direct_client() -> httpx.AsyncClient:
    """拉直链字节用的专用客户端：随流走，用完由调用方关闭。"""
    return httpx.AsyncClient(timeout=DIRECT_TIMEOUT, follow_redirects=True)


def _rejected(resp: httpx.Response) -> bool:
    content_type = resp.headers.get("content-type", "").lower()
    return (resp.status_code not in (200, 206)
            or any(x in content_type for x in ("text/", "json"))
            # Reject servers ignoring identity: decoded bytes cannot use encoded
            # Content-Length/Range offsets, and must not enter the audio cache.
            or resp.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"))


async def open_stream(backend: Any, req: StreamRequest) -> OpenedStream | None:
    """解析并读出首字节。None = 这条流给不出；音源的死链信号（异常）原样抛出。"""
    prepared = await backend.prepare_stream(req)
    if prepared is None:
        return None
    resp: httpx.Response | None = None
    try:
        try:
            resp = await prepared.client.send(prepared.request, stream=True)
            backend.on_sent(req, prepared, resp)
            if _rejected(resp):
                backend.on_rejected(req, prepared, resp)
                return None
            chunks = resp.aiter_bytes()
            first = await anext(chunks, b"")
        except Exception as exc:
            backend.on_send_error(req, prepared, exc)
            raise
        if not first:
            backend.on_empty(req, prepared)
            return None
        content_type = resp.headers.get("content-type", "")
        ext = backend.pick_ext(req, prepared, resp, first)
        if not ext and req.host is not None:
            ext = req.host.ext_from_content_type(content_type)
        opened = OpenedStream(
            response=resp, owned=prepared.client if prepared.owned else None, ext=ext,
            info=prepared.info, chunks=chunks, first=first,
            quality=backend.actual_quality(req, prepared, resp), storable=prepared.storable is True)
        # 真实 httpx 响应一定带 extensions（dict）；非 dict 的是测试替身，跳过即可
        if isinstance(getattr(resp, "extensions", None), dict):
            resp.extensions[SOURCE_EXT] = backend.id
            resp.extensions[STORABLE_EXT] = opened.storable
        resp = None  # 所有权转移给调用方
        # 专用客户端随流一起交给调用方，由它在读完或出错后关闭。这里必须撤掉
        # 「未交出」的标记：否则下面的 finally 会把它关掉，真实网络上首块之后
        # 的字节就读不上来了（响应体一次给不完）。模拟传输首块即全部，测不出来。
        prepared.owned = False
        return opened
    finally:
        if resp is not None:
            await resp.aclose()
        if prepared.owned:
            await prepared.client.aclose()
