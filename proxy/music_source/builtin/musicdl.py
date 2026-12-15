"""musicdl 聚合音源的进程内适配器（中继交付）。

取流即向 musicdl 服务发 /stream，字节由它从上游转发；加密容器在服务侧已整条
剔除并拒绝取流，所以这里的每一条流都如实申报为可存储。
"""
from __future__ import annotations

from typing import Any

try:
    from ...quality_policy import normalize_quality
except ImportError:  # 脚本式启动（uvicorn --app-dir proxy，无包上下文）
    from quality_policy import normalize_quality  # type: ignore
from ..stream import PreparedStream, StreamRequest
from .base import BuiltinBackend, search_page


class MusicdlBackend(BuiltinBackend):
    # 条目以平台名为源段（online:kuwo:…、online:migu:…）：源段没有命中其他音源时回落到这里
    wildcard_sources = True

    def accepts(self, guid: str, conf: Any, source: str) -> bool:
        if not conf.get("musicdl_enabled"):
            return False
        selected = conf.get("online_sources")
        if selected:
            names = {name.strip().lower().removesuffix("musicclient")
                     for name in str(selected).split(",")}
            return source.lower() in names
        return True

    async def online_info(self, request: Any, guid: str, track_id: str,
                          include_lyric: bool = True) -> dict[str, Any] | None:
        """曲目详情：musicdl /info 的返回已经是宿主的条目形态，原样透传；
        歌词就在这份详情里，所以本适配器没有独立的取词实现。"""
        host = self._host
        client = host.get_musicdl_client(self._app(request))
        song_id = host.song_id_from_online_guid(guid)
        try:
            r = await client.get("/info", params={"id": song_id}, timeout=10.0)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    return data
        except Exception as e:
            host.logger.warning("musicdl /info failed for %s: %s", guid, e)
        return None

    async def cap_search(self, request: Any, query: str, *, limit: int | None = None,
                         offset: int = 0, page: int = 1, platforms: Any = None) -> Any:
        host = self._host
        client = host.get_musicdl_client(self._app(request))
        if platforms:
            sources = platforms if isinstance(platforms, str) else ",".join(platforms)
            data = await host.fetch_musicdl_search(client, query, host.CONF["online_limit"], sources)
        else:
            data = await host.fetch_musicdl_search(client, query, host.CONF["online_limit"])
        return search_page(data)

    async def prepare_stream(self, req: StreamRequest) -> PreparedStream | None:
        host = self._host
        client = host.get_musicdl_client(self._app(req.request))
        params = {"id": host.song_id_from_online_guid(req.guid), "proxy": "true"}
        quality = "unknown"
        # musicdl 只声明 mp3 强制降档能力；七档低目标再由本地真实编码率处理。
        target_q = normalize_quality(req.quality_override) if req.quality_override else None
        if req.purpose == "download" and target_q in ("standard", "higher", "exhigh"):
            params["quality"] = "mp3"
            quality = host._netease_quality_evidence(req.info or {})
        # 损坏无损流的播放回退仍只影响当前播放请求。
        elif (req.purpose != "download" and (req.force_mp3 or host._lossless_is_blacklisted(req.guid))
              and not req.range_header):
            params["quality"] = "mp3"
        return PreparedStream(
            request=client.build_request("GET", "/stream", params=params, headers=req.headers),
            client=client, quality=quality, info=req.info, storable=True)

    def pick_ext(self, req: StreamRequest, prepared: PreparedStream, resp: Any, first: bytes) -> str | None:
        # 仅 musicdl 通道会服务端透明降级（坏无损流→官方 mp3 档）：以实际
        # content-type 为准修正扩展名，避免 mp3 字节按 .flac 命名入库。
        content_type = resp.headers.get("content-type", "").lower()
        if "audio/mpeg" in content_type and (not prepared.ext or prepared.ext in self._host._LOSSLESS_EXTS):
            return "mp3"
        return prepared.ext
