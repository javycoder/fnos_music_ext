"""/source/v1 线协议的宿主侧 HTTP 实现（唯一一处）。

职责只有三件：按能力发 POST、拆信封、把一切失败归一为 SourceError。
超时/重试/熔断/缓存都属于应用主体的策略，不放在这里。
"""
from __future__ import annotations

import httpx

from typing import Any
from .errors import SourceError
from .spec import CAPABILITIES, ERROR_CODES, HEALTH_PATH, MANIFEST_PATH, WIRE_PREFIX

DEFAULT_TIMEOUT_S = 20.0

_STATUS_CODES = {
    400: "invalid_request",
    401: "no_permission",
    403: "no_permission",
    404: "not_found",
    405: "unsupported",
    408: "upstream_unavailable",
    409: "quality_unavailable",
    410: "not_found",
    429: "rate_limited",
    501: "unsupported",
    503: "upstream_unavailable",
}


def error_from_response(capability: str, op: str | None, response: httpx.Response) -> SourceError:
    """非成功响应 → SourceError：优先采用音乐源给出的 error.code，否则按 HTTP 状态映射。"""
    code = ""
    message = ""
    retry_after: float | None = None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or "")
            message = str(error.get("message") or "")
            raw_retry = error.get("retry_after")
            if isinstance(raw_retry, (int, float)) and not isinstance(raw_retry, bool) and raw_retry > 0:
                retry_after = float(raw_retry)
        elif payload.get("message"):
            message = str(payload["message"])
    if not code or code not in ERROR_CODES:
        code = _STATUS_CODES.get(response.status_code, "upstream_unavailable")
    return SourceError(code, message[:300], capability=capability, op=op or "",
                       retry_after=retry_after, status_code=response.status_code)


class SourceClient:
    """指向一个音乐源进程的 HTTP 客户端。"""

    def __init__(self, base_url: str, *, timeout: float = DEFAULT_TIMEOUT_S,
                 http: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._http = http

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()

    @property
    def http(self) -> httpx.AsyncClient:
        """底层 HTTP 客户端（中继流需要以 stream=True 直接 send）。"""
        return self._client()

    def build_request(self, method: str, path: str, **kwargs: Any) -> httpx.Request:
        """构造发往音乐源服务的请求（中继流用；path 由规范限定为其自身绝对路径）。"""
        return self._client().build_request(method, path, **kwargs)

    async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
        try:
            return await self._client().send(request, stream=stream)
        except httpx.HTTPError as exc:
            raise SourceError("upstream_unavailable", type(exc).__name__, capability="stream") from exc

    async def _get_json(self, path: str, capability: str) -> dict:
        try:
            response = await self._client().get(path)
        except httpx.HTTPError as exc:
            raise SourceError("upstream_unavailable", f"{type(exc).__name__}",
                              capability=capability) from exc
        if response.status_code != 200:
            raise error_from_response(capability, None, response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceError("invalid_request", "response is not JSON",
                              capability=capability, status_code=response.status_code) from exc
        if not isinstance(payload, dict):
            raise SourceError("invalid_request", "response must be a JSON object",
                              capability=capability, status_code=response.status_code)
        return payload

    async def manifest(self) -> dict:
        """音乐源进程自报的清单（启动器提供；用于身份校验）。"""
        return await self._get_json(MANIFEST_PATH, "manifest")

    async def health(self) -> dict:
        return await self._get_json(HEALTH_PATH, "health")

    async def call(self, capability: str, args: dict | None = None, *, op: str | None = None,
                   timeout: float | None = None) -> dict:
        """POST /source/v1/<capability>，返回信封里的数据对象。

        单能力单操作（search/track/stream/lyric）：请求体即参数对象。
        单能力多操作（catalog 等）：请求体带 "op"，其余为参数。
        """
        if capability not in CAPABILITIES:
            raise SourceError("unsupported", f"unknown capability {capability!r}", capability=capability)
        body = dict(args or {})
        if op is not None:
            body["op"] = op
        try:
            response = await self._client().post(
                f"{WIRE_PREFIX}/{capability}", json=body,
                timeout=timeout if timeout is not None else self.timeout)
        except httpx.TimeoutException as exc:
            raise SourceError("upstream_unavailable", "timeout", capability=capability, op=op or "") from exc
        except httpx.HTTPError as exc:
            raise SourceError("upstream_unavailable", type(exc).__name__,
                              capability=capability, op=op or "") from exc
        if not (200 <= response.status_code < 300):
            raise error_from_response(capability, op, response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise SourceError("invalid_request", "response is not JSON", capability=capability,
                              op=op or "", status_code=response.status_code) from exc
        if not isinstance(payload, dict):
            raise SourceError("invalid_request", "response must be a JSON object", capability=capability,
                              op=op or "", status_code=response.status_code)
        if payload.get("ok") is False:
            error = payload.get("error")
            error = error if isinstance(error, dict) else {}
            code = str(error.get("code") or "upstream_unavailable")
            if code not in ERROR_CODES:
                code = "upstream_unavailable"
            retry_after = error.get("retry_after")
            retry_after = (float(retry_after)
                           if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool)
                           and retry_after > 0 else None)
            raise SourceError(code, str(error.get("message") or "")[:300], capability=capability,
                              op=op or "", retry_after=retry_after, status_code=response.status_code)
        return payload
