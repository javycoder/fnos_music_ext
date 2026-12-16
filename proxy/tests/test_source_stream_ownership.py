"""取流成功后专用 HTTP 客户端的所有权（proxy/music_source/stream.py 的 open_stream）。

直链交付（网易 CDN、洛雪直链、第三方音乐源的 url 定位）每条流配一个专用客户端。
open_stream 读到首字节后把它交给调用方：调用方读完之前它必须保持打开，finally
只能关闭没有交出去的客户端。

进程内的模拟传输一次就给完整个响应体，测不出「流还没读完、客户端先被关了」，
所以这里起一个真实的回环 HTTP 服务，把响应体分两次发送。
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

import proxy.music_source.stream as source_stream
from proxy.music_source.stream import PreparedStream, StreamRequest, open_stream

BODY_SIZE = 131087                 # 与参考音乐源的伪音频等长（128 KiB 量级）
FIRST, REST = b"a" * 65391, b"b" * (BODY_SIZE - 65391)   # 首块是一次 socket 读取的上限量级
HEAD = (b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: audio/mpeg\r\n"
        + f"Content-Length: {BODY_SIZE}\r\n".encode("ascii")
        + b"Connection: close\r\n\r\n")


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _UrlBackend:
    """最小的音乐源替身：直链交付，每条流新建一个专用客户端（与真实适配器一致）。

    clients 记录建过的客户端，供断言「谁被关了」。url 由测试指定。
    """

    id = "demo"

    def __init__(self, url: str) -> None:
        self.url = url
        self.clients: list[httpx.AsyncClient] = []

    async def prepare_stream(self, req: StreamRequest) -> PreparedStream:
        owned = source_stream.direct_client()
        self.clients.append(owned)
        return PreparedStream(request=owned.build_request("GET", self.url), client=owned, owned=True,
                              ext="mp3", quality="lossless")

    def on_sent(self, req, prepared, resp) -> None:
        pass

    def on_send_error(self, req, prepared, exc) -> None:
        pass

    def on_rejected(self, req, prepared, resp) -> None:
        pass

    def on_empty(self, req, prepared) -> None:
        pass

    def pick_ext(self, req, prepared, resp, first):
        return "mp3"

    def actual_quality(self, req, prepared, resp):
        return "lossless"


class _TwoPartServer:
    """回环 HTTP 服务：先发响应头与前半段，等测试放行后再发后半段。

    不用计时：放行之前后半段绝不会发出，「读到首块之后连接仍然可用」这个结论
    就与机器负载、调度快慢无关。早先靠 sleep 等一小段时间再发后半段，全量测试
    负载高时客户端没来得及在窗口内读首块，首块里混进后半段，用例误报失败。
    """

    def __init__(self) -> None:
        self.server: asyncio.AbstractServer | None = None
        self.release = asyncio.Event()   # 测试确认读到首块后置位，服务端才发后半段

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(HEAD + FIRST)
            await writer.drain()
            await self.release.wait()
            writer.write(REST)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> str:
        try:
            self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        except OSError as exc:
            pytest.skip(f"本机不允许监听回环端口：{exc}")
        port = self.server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/audio/demo"

    async def __aexit__(self, *exc_info) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()


@pytest.mark.anyio
async def test_opened_stream_keeps_the_owned_client_open_until_the_caller_closes_it():
    """成功路径：首字节读到后，专用客户端随流交给调用方，读完之前不能被关。"""
    server = _TwoPartServer()
    async with server as url:
        # 断言失败时也要放行：服务端的处理器收到后半段的发送许可后才会结束
        try:
            backend = _UrlBackend(url)
            opened = await open_stream(
                backend, StreamRequest(request=None, guid="online:demo:1", track_id=url))
            assert opened is not None
            # 后半段还没发。此刻专用客户端必须已经交给调用方，并且是打开的：
            # 提前关闭它的实现在这一步就已经把它关了
            assert opened.owned is backend.clients[0]
            assert not opened.owned.is_closed
            # 首块是前半段的一段（一次 socket 读取不一定拿得完 64 KiB）
            assert opened.first, "首块不能为空"
            assert FIRST.startswith(opened.first)
            try:
                server.release.set()
                rest = b"".join([chunk async for chunk in opened.chunks])
            finally:
                await opened.response.aclose()
                await opened.owned.aclose()
            # 放行后才发来的后半段全部读到了
            assert opened.first + rest == FIRST + REST
            assert opened.owned.is_closed
        finally:
            server.release.set()


def _failing_backend(handler) -> _UrlBackend:
    """把专用客户端换成走模拟传输的替身，由 handler 决定响应。"""
    class _Backend(_UrlBackend):
        async def prepare_stream(self, req: StreamRequest) -> PreparedStream:
            owned = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
            self.clients.append(owned)
            return PreparedStream(request=owned.build_request("GET", "http://test/audio"),
                                  client=owned, owned=True, ext="mp3", quality="lossless")

    return _Backend("http://test/audio")


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["rejected", "empty", "send_error"])
async def test_failed_open_closes_the_dedicated_client(case):
    """失败路径：流没有交出去，专用客户端必须由 open_stream 关掉，不留连接。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if case == "rejected":      # 音源给了网页 / JSON 而不是音频
            return httpx.Response(404, json={"code": 404})
        if case == "send_error":
            raise httpx.ConnectError("连不上", request=request)
        return httpx.Response(200, content=b"")   # empty：响应体为空

    backend = _failing_backend(handler)
    if case == "send_error":
        with pytest.raises(httpx.ConnectError):
            await open_stream(backend, StreamRequest(request=None, guid="online:demo:1", track_id="demo"))
    else:
        opened = await open_stream(backend, StreamRequest(request=None, guid="online:demo:1", track_id="demo"))
        assert opened is None
    assert len(backend.clients) == 1 and backend.clients[0].is_closed
