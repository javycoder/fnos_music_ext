"""音乐源规范的异常类型。

SourceError 是宿主能看到的唯一失败形态：任何音乐源（内置或第三方进程）的失败
都归一到 spec.ERROR_CODES，宿主只按 code 决策，不解析文案。
"""
from __future__ import annotations

from typing import Any

from .spec import ERROR_CODES


class SourceError(Exception):
    """能力调用失败。code 取 spec.ERROR_CODES；retry_after 仅 rate_limited 可能携带。"""

    def __init__(self, code: str, message: str = "", *, capability: str = "",
                 op: str = "", retry_after: float | None = None,
                 status_code: int | None = None) -> None:
        if code not in ERROR_CODES:
            code = "upstream_unavailable"
        super().__init__(f"[{code}] {message}" if message else code)
        self.code = code
        self.message = message
        self.capability = capability
        self.op = op
        self.retry_after = retry_after
        self.status_code = status_code

    def to_wire(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code}
        if self.message:
            error["message"] = self.message
        if self.retry_after is not None:
            error["retry_after"] = self.retry_after
        return {"ok": False, "error": error}


class UnsupportedCapability(SourceError):
    """音乐源未声明（或未实现）该能力或操作。"""

    def __init__(self, capability: str, op: str = "") -> None:
        super().__init__("unsupported", f"capability {capability!r} op {op!r} not supported",
                         capability=capability, op=op, status_code=404)


class ManifestError(ValueError):
    """manifest.json 不合规；message 面向插件作者，需指明字段与原因。"""
