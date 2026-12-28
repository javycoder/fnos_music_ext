"""SourceGateway：应用主体调用音乐源的唯一入口。

职责：
- 解析「当前启用的音源」——.env 的 FNMUSIC_SOURCE 为权威（单选）；未配置时
  沿用三个旧开关（兼容存量部署与多开关并存的旧配置）。
- 把音源 id 解析成后端：内置音源取应用主体启动时登记的进程内适配器；第三方
  音乐源取注册表里的已安装清单，经 /source/v1 线协议访问插件槽位进程。
- 统一失败形态：任何后端异常归一为 SourceError，日志只记能力、code 与耗时，
  不记签名 URL / 凭据。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Collection, Mapping

import httpx
from .backend import HttpSourceBackend, SourceBackend
from .client import SourceClient
from .errors import SourceError, UnsupportedCapability
from .registry import KIND_PLUGIN, SourceRegistry
from .spec import DEFAULT_PLUGIN_URL, canonical_source_id

# 旧开关 → CONF 键（顺序即聚合扇出顺序：网易、musicdl、洛雪）
LEGACY_CONF_KEYS = (
    ("netease", "netease_enabled"),
    ("musicdl", "musicdl_enabled"),
    ("lxmusic", "lx_enabled"),
)
# 插件槽位身份校验失败的熔断窗口（秒）：避免每个请求都去撞错误进程
_IDENTITY_TTL_S = 30.0
_IDENTITY_DOWN_S = 5.0
_MAX_SEARCH_COOLDOWN_S = 300.0


def enabled_ids(conf: Mapping[str, Any], known: Collection[str] | None = None) -> tuple[str, ...]:
    """当前启用的音源 id：FNMUSIC_SOURCE（CONF["source"]）权威；否则取旧开关。

    known 给出时（内置 + 已安装），权威键指向未知音源（拼写错误、插件被手工删除）
    视同未配置，回退到旧开关——与安装器/管理页维护的一致状态保持一致。
    """
    selected = canonical_source_id(conf.get("source"))
    if selected and (known is None or selected in known):
        return (selected,)
    return tuple(source_id for source_id, key in LEGACY_CONF_KEYS if conf.get(key))


class SourceGateway:
    def __init__(self, conf: Mapping[str, Any], *, registry: SourceRegistry | None = None,
                 logger: logging.Logger | None = None,
                 http_factory: Callable[[str], httpx.AsyncClient] | None = None) -> None:
        self.conf = conf
        self.registry = registry if registry is not None else SourceRegistry()
        self.logger = logger or logging.getLogger("fnmusic_sources")
        # 测试可注入（MockTransport）；生产用默认的 base_url 客户端
        self._http_factory = http_factory
        self._builtin: dict[str, SourceBackend] = {}
        self._plugins: dict[str, tuple[str, str, HttpSourceBackend]] = {}
        self._verified: dict[str, float] = {}
        self._down: dict[str, float] = {}
        self._search_retry_at: dict[str, float] = {}

    # ---- 登记（应用主体启动时登记内置适配器）-----------------------------
    def register_builtin(self, backend: SourceBackend) -> None:
        self._builtin[backend.id] = backend

    def known_ids(self) -> tuple[str, ...]:
        """可被选中的音源：内置 + 清单合规的已安装插件（损坏的插件不算）。"""
        installed = tuple(source_id for source_id, entry in self.registry.entries().items()
                          if entry.manifest is not None)
        return tuple(dict.fromkeys(tuple(self._builtin) + installed))

    # ---- 启用判定 --------------------------------------------------------
    def enabled_ids(self) -> tuple[str, ...]:
        return enabled_ids(self.conf, set(self.known_ids()))

    def sync_legacy_flags(self) -> list[str]:
        """把三个旧开关写成与权威键一致：仍直接读旧开关的模块与管理页看到同一份
        状态。权威键未配置或指向未知音源时不改动（此时旧开关就是权威）。
        返回被改动的 CONF 键，调用方据此做缓存失效。"""
        selected = canonical_source_id(self.conf.get("source"))
        if not selected or selected not in self.known_ids():
            return []
        changed: list[str] = []
        for source_id, key in LEGACY_CONF_KEYS:
            if self.conf.get(key) is not (source_id == selected):
                self.conf[key] = source_id == selected
                changed.append(key)
        return changed

    def primary_id(self) -> str:
        ids = self.enabled_ids()
        return ids[0] if ids else ""

    def is_enabled(self, source_id: str) -> bool:
        source_id = canonical_source_id(source_id)
        return bool(source_id) and source_id in self.enabled_ids()

    def any_enabled(self, capability: str) -> bool:
        """任一启用中的音源声明了该能力。"""
        return any(self.has(source_id, capability) for source_id in self.enabled_ids())

    def has(self, source_id: str, capability: str, op: str | None = None) -> bool:
        backend = self.backend(source_id)
        return backend is not None and backend.implements(capability, op)

    def enabled_for(self, capability: str) -> list[SourceBackend]:
        """启用中且声明了该能力的后端（单选语义下通常 0 或 1 个）。"""
        found: list[SourceBackend] = []
        for source_id in self.enabled_ids():
            backend = self.backend(source_id)
            if backend is not None and backend.has(capability):
                found.append(backend)
        return found

    # ---- 后端解析 --------------------------------------------------------
    @property
    def plugin_url(self) -> str:
        return str(self.conf.get("source_plugin_url") or DEFAULT_PLUGIN_URL).rstrip("/")

    def backend(self, source_id: str) -> SourceBackend | None:
        """启用中的音源 → 后端；未启用 / 未知 / 插件未安装返回 None。"""
        source_id = canonical_source_id(source_id)
        if not source_id or source_id not in self.enabled_ids():
            return None
        return self.any_backend(source_id)

    def any_backend(self, source_id: str) -> SourceBackend | None:
        """已登记的音源 → 后端，不看启用状态（可用性由调用方经 accepts 判定）。"""
        source_id = canonical_source_id(source_id)
        if not source_id:
            return None
        backend = self._builtin.get(source_id)
        if backend is not None:
            return backend
        entry = self.registry.get(source_id)
        if entry is None or entry.kind != KIND_PLUGIN or entry.manifest is None:
            return None
        url = self.plugin_url
        cached = self._plugins.get(source_id)
        fingerprint = f"{entry.manifest.version}:{entry.installed_at}"
        if cached is not None and cached[0] == url and cached[1] == fingerprint:
            return cached[2]
        if cached is not None:
            self._retire(source_id)
        client = SourceClient(url, http=self._http_factory(url) if self._http_factory else None)
        backend = HttpSourceBackend(entry.manifest, client)
        self._plugins[source_id] = (url, fingerprint, backend)
        return backend

    def backend_for_source(self, source_id: str, *, enabled_only: bool = False) -> SourceBackend | None:
        """在线 GUID 的源段 → 后端。

        解析优先级：
        1. 内置音源的源段归内置音源（未启用时由 accepts 判为不可用）；
        2. 同名且已启用的音源（内置或第三方插件）；
        3. 已启用的通配源段音源（musicdl，条目以平台名为源段）优先于未启用的
           已安装插件，避免同 id 插件截走 musicdl 子平台的曲目；
        4. 以上都没命中时再回落任意已登记音源，可用性交给 accepts 判定。

        enabled_only=True 时只看启用中的音源（含通配回落）。
        """
        raw = str(source_id or "").strip()
        normalized = canonical_source_id(raw) or raw.lower()
        if not normalized:
            return None
        if enabled_only:
            backend = self.backend(normalized)
            if backend is not None:
                return backend
            for candidate in self._builtin.values():
                if candidate.wildcard_sources and self.backend(candidate.id) is not None:
                    return candidate
            return None
        # 内置音源的源段始终归内置音源，即使它当前未启用
        builtin = self._builtin.get(normalized)
        if builtin is not None:
            return builtin
        if self.is_enabled(normalized):
            backend = self.any_backend(normalized)
            if backend is not None:
                return backend
        # 已启用的通配音源优先于未启用的同 id 插件
        for candidate in self._builtin.values():
            if candidate.wildcard_sources and self.backend(candidate.id) is not None:
                return candidate
        # 没有任何启用中的音源认领：保留按已登记音源解析的兼容行为
        backend = self.any_backend(normalized)
        if backend is not None:
            return backend
        for candidate in self._builtin.values():
            if candidate.wildcard_sources and self.any_backend(candidate.id) is not None:
                return candidate
        return None

    def _retire(self, source_id: str) -> None:
        self._plugins.pop(source_id, None)
        self._verified.pop(source_id, None)
        self._down.pop(source_id, None)
        self._search_retry_at.pop(source_id, None)

    def forget_plugins(self) -> None:
        for source_id in list(self._plugins):
            self._retire(source_id)

    def slot_occupied_by(self, source_id: str) -> bool:
        """插件槽位上是否已有别的音源在跑（同一时刻只能运行一个第三方音源进程）。"""
        return any(other != source_id for other in self._plugins)

    async def aclose(self) -> None:
        for _, _, backend in self._plugins.values():
            await backend.client.aclose()
        self.forget_plugins()

    # ---- 调用 ------------------------------------------------------------
    async def ensure_ready(self, backend: SourceBackend) -> None:
        """第三方音源：确认插件槽位上跑的正是它（/source/v1/manifest 的 id 一致）。"""
        if not backend.remote:
            return
        now = time.monotonic()
        verified = self._verified.get(backend.id)
        if verified is not None and now - verified < _IDENTITY_TTL_S:
            return
        down_until = self._down.get(backend.id, 0.0)
        if down_until > now:
            raise SourceError("upstream_unavailable", "音乐源进程未就绪", status_code=503)
        try:
            reported = await backend.client.manifest()
            reported_id = canonical_source_id(reported.get("id"))
            if reported_id != backend.id:
                raise SourceError(
                    "upstream_unavailable",
                    "音乐源进程尚未启动完毕或槽位被其他音源占用", status_code=503)
            self._verified[backend.id] = now
        except SourceError:
            self._down[backend.id] = now + _IDENTITY_DOWN_S
            raise

    async def call(self, backend: SourceBackend, capability: str, op: str | None = None,
                   /, request: Any = None, **args: Any) -> Any:
        """统一调用入口：身份校验 + 异常归一 + 脱敏诊断日志。

        request 是宿主的请求对象：内置适配器据此取各自的 HTTP 客户端，进程外
        音源用不到（不会上线协议）。
        """
        if not backend.has(capability):
            raise UnsupportedCapability(capability, op)
        # 一个插件共用一个上游账号。遵守它给出的搜索等待时间，但不阻塞详情或播放。
        plugin_search = backend.remote and capability == "search"
        if plugin_search and backend.id in self._search_retry_at:
            remaining = self._search_retry_at[backend.id] - time.monotonic()
            if remaining > 0:
                raise SourceError("rate_limited", capability=capability, retry_after=remaining,
                                  status_code=429)
            self._search_retry_at.pop(backend.id)
        await self.ensure_ready(backend)
        started = time.monotonic()
        try:
            result = await backend.invoke(capability, op, request, **args)
        except SourceError as exc:
            if plugin_search and exc.code == "rate_limited" and exc.retry_after:
                delay = min(exc.retry_after, _MAX_SEARCH_COOLDOWN_S)
                self._search_retry_at[backend.id] = max(
                    self._search_retry_at.get(backend.id, 0.0), time.monotonic() + delay)
            self._diag("source_call", backend.id, capability, op, exc.code,
                       ms=int((time.monotonic() - started) * 1000))
            raise
        except Exception as exc:  # noqa: BLE001 - 第三方进程的任何异常都不得击穿宿主
            error = SourceError("upstream_unavailable", type(exc).__name__,
                                capability=capability, op=op or "")
            self._diag("source_call", backend.id, capability, op, error.code,
                       ms=int((time.monotonic() - started) * 1000))
            raise error from exc
        self._diag("source_call", backend.id, capability, op, "ok",
                   ms=int((time.monotonic() - started) * 1000))
        return result

    # ---- 类型化入口（应用主体按需取用，都经由 call / ensure_ready）------------
    async def online_info(self, backend: SourceBackend, request: Any, guid: str, track_id: str,
                          include_lyric: bool = True) -> dict[str, Any] | None:
        """在线详情（宿主 info 形态）。音源的明确失败与进程未就绪都按「取不到」处理。"""
        try:
            await self.ensure_ready(backend)
            return await backend.online_info(request, guid, track_id, include_lyric=include_lyric)
        except SourceError as exc:
            self._diag("source_info", backend.id, "track", None, exc.code)
            return None

    async def lyric(self, backend: SourceBackend, request: Any, item: dict[str, Any]) -> str:
        """歌词正文（已 strip）。取词是尽力而为：取不到一律空串，不击穿播放。"""
        try:
            lyrics = await self.call(backend, "lyric", request=request, track=item)
        except SourceError:
            return ""
        return str(getattr(lyrics, "lyric", "") or "").strip()

    def _diag(self, event: str, source_id: str, capability: str, op: str | None,
              code: str, **fields: Any) -> None:
        self.logger.info("%s source=%s capability=%s op=%s code=%s %s", event, source_id,
                         capability, op or "-", code,
                         " ".join(f"{key}={value}" for key, value in fields.items()))


__all__ = ["SourceGateway", "SourceError", "UnsupportedCapability", "enabled_ids", "LEGACY_CONF_KEYS"]
