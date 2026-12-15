"""洛雪自定义源的进程内适配器（直链交付）。

薄封装应用主体既有的洛雪取链函数、钉链缓存与强刷冷却：直链由 lxmusic 服务
按明文音频签名探活后给出，所以每条流如实申报为可存储。
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..stream import PreparedStream, StreamRequest, direct_client
from .base import BuiltinBackend, is_downgraded, search_page


class LxmusicBackend(BuiltinBackend):
    def accepts(self, guid: str, conf: Any, source: str) -> bool:
        if not conf.get("lx_enabled"):
            return False
        # 平台白名单（online:lx:<platform>:<id>）；未配置 = 跟随服务全部已启用平台
        selected = conf.get("lx_sources") or []
        if selected:
            parts = guid.split(":")
            return len(parts) >= 4 and parts[2] in selected
        return True

    async def online_info(self, request: Any, guid: str, track_id: str,
                          include_lyric: bool = True) -> dict[str, Any] | None:
        """曲目详情：沿用 lxmusic /track/info 的归一化；详情没带歌词时补取
        /track/lyric。歌词取自详情的内嵌字段，所以本适配器没有独立的取词实现。"""
        host = self._host
        client = host.get_lx_client(self._app(request))
        song_id = host.song_id_from_online_guid(guid)
        try:
            r = await client.get("/api/v1/track/info", params={"id": song_id}, timeout=10.0)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") is not False:
                    inner = data.get("data")
                    if isinstance(inner, dict):
                        lyric_text = str(inner.get("lyric") or "").strip()
                        if not lyric_text and include_lyric:
                            try:
                                lr = await client.get(
                                    "/api/v1/track/lyric", params={"id": song_id}, timeout=10.0
                                )
                                if lr.status_code == 200:
                                    l_res = lr.json()
                                    if isinstance(l_res, dict) and l_res.get("ok") is not False:
                                        lyric_text = str((l_res.get("data") or {}).get("lyric") or "").strip()
                            except Exception as l_err:
                                host.logger.warning("lxmusic lyric fetch failed for %s: %s", guid, l_err)
                        info = {
                            "id": song_id,
                            "source": "lx",
                            "lx_source": str(inner.get("lx_source") or ""),
                            "title": str(inner.get("title") or ""),
                            "artist": str(inner.get("artist") or ""),
                            "album": str(inner.get("album") or ""),
                            "cover_url": str(inner.get("cover_url") or ""),
                            "duration_s": float(inner.get("duration_s") or 0),
                            "ext": str(inner.get("ext") or "mp3") or "mp3",
                            "file_size": int(inner.get("file_size") or 0),
                            "lyric": lyric_text,
                        }
                        # issue #49：lxmusic 反查全冷返回"未知曲目"时用下发 LRU 兜底，
                        # 播放中详情与边听边存落盘不再以未知命名
                        info_title = str(info.get("title") or "").strip()
                        if not info_title or info_title in host._ONLINE_META_UNKNOWN_TITLES:
                            meta = host._online_meta_get(guid)
                            if meta:
                                info["title"] = meta["title"] or info_title
                                for k in ("artist", "album"):
                                    if not str(info.get(k) or "").strip() and meta.get(k):
                                        info[k] = meta[k]
                                if not str(info.get("cover_url") or "").strip() and meta.get("cover_url"):
                                    info["cover_url"] = meta["cover_url"]
                        return info
        except Exception as e:
            host.logger.warning("lxmusic /info failed for %s: %s", guid, e)
        return None

    async def cap_search(self, request: Any, query: str, *, limit: int | None = None,
                         offset: int = 0, page: int = 1, platforms: Any = None) -> Any:
        host = self._host
        client = host.get_lx_client(self._app(request))
        if page > 1:
            # 深分页：用户主动翻页，不进代理侧同词取消门；带 scope 头，
            # lx 服务端的同词取消门自然生效
            return search_page(await host._lx_search_request(
                client, query, host.CONF["lx_search_limit"], None, host._FETCH_SCOPE.get(), page))
        if platforms:
            # 按平台精确重搜（如后端丢失内存 id 后按 GUID 的平台段找回）
            return search_page(await host.fetch_lx_search(
                client, query, host.CONF["lx_search_limit"], sources=list(platforms)))
        return search_page(await host.fetch_lx_search(client, query, host.CONF["lx_search_limit"]))

    async def prepare_stream(self, req: StreamRequest) -> PreparedStream | None:
        host = self._host
        request, guid = req.request, req.guid
        song_id = host.song_id_from_online_guid(guid)
        info = req.info
        # issue #55：元数据快路径与取链解析并行发起；解析失败则取消不悬挂
        info_task = (asyncio.ensure_future(host._fetch_online_info(request, guid, include_lyric=False))
                     if info is None else None)
        try:
            if req.purpose != "download" and host._lx_fresh_cooldown_active(song_id) and not host._lx_url_pin_valid(song_id):
                return None
            max_q = "high" if (req.purpose != "download" and (req.force_mp3 or host._lossless_is_blacklisted(guid))
                               and not req.range_header) else None
            target = host._lx_target_quality(
                max_q, req.quality_override if req.purpose == "download" else None)
            pin_key = host._lx_url_cache_key(
                song_id, target, req.purpose,
                req.generation if req.purpose == "download" else None, max_q)
            if max_q:
                host.fn_diag(host.logger, "lossless_downgrade", guid=guid, path="stream_open", tier="mp3")
            resolved = await host.resolve_lx_url_shared(
                host.get_lx_client(self._app(request)), song_id, fresh=req.fresh_url,
                meta=host._online_meta_for_request(request, guid), max_quality=max_q,
                quality_override=req.quality_override if req.purpose == "download" else None,
                purpose=req.purpose, generation=req.generation if req.purpose == "download" else None)
            if not resolved:
                return None
            req.headers.update(host._lx_media_headers(resolved))
            if info_task is not None:
                try:
                    info = await asyncio.wait_for(info_task, timeout=0.75)
                except Exception as exc:
                    host.logger.info("online info fast-path missed for %s: %s", guid, type(exc).__name__)
        finally:
            if info_task is not None and not info_task.done():
                info_task.cancel()
        owned = direct_client()
        return PreparedStream(
            request=owned.build_request("GET", resolved["url"], headers=req.headers),
            client=owned, owned=True, ext=resolved.get("ext") or (info or {}).get("ext"),
            quality=host._netease_quality_evidence(resolved), info=info, storable=True,
            state={"pin_key": pin_key or song_id, "resolved": resolved})

    def on_send_error(self, req: StreamRequest, prepared: PreparedStream, exc: Exception) -> None:
        # 超时保留钉链；其余错误视为直链已死
        if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException)):
            return
        host = self._host
        key = prepared.state["pin_key"]
        host._lx_url_pin_drop(key, reason="cdn_error")
        if req.fresh_url:
            host._lx_fresh_cooldown_mark(key)

    def on_rejected(self, req: StreamRequest, prepared: PreparedStream, resp: Any) -> None:
        host = self._host
        key = prepared.state["pin_key"]
        host._lx_url_pin_drop(key, reason=f"cdn_status_{resp.status_code}_or_non_audio")
        # issue #54：fresh 强刷出的直链也打不开，冷却窗内不再重复重解析
        if req.fresh_url:
            host._lx_fresh_cooldown_mark(key)
        content_type = resp.headers.get("content-type", "").lower()
        if req.purpose == "playback" and (resp.status_code in (401, 403, 404, 410)
                                          or any(x in content_type for x in ("text/", "json"))):
            raise host.DeadOnlineMedia("cdn_unavailable")

    def on_empty(self, req: StreamRequest, prepared: PreparedStream) -> None:
        host = self._host
        key = prepared.state["pin_key"]
        host._lx_url_pin_drop(key, reason="empty_stream")
        if req.fresh_url:
            host._lx_fresh_cooldown_mark(key)
        if req.purpose == "playback":
            raise host.DeadOnlineMedia("empty_stream")

    def pick_ext(self, req: StreamRequest, prepared: PreparedStream, resp: Any, first: bytes) -> str | None:
        host = self._host
        key = prepared.state["pin_key"]
        ext = prepared.ext
        detected = None
        if not host._nonzero_range(req.range_header):
            detected = host._sniff_audio_ext(first)
            ext = detected or ext
            if ext and key in host._LX_URL_PIN:
                pin, expiry = host._LX_URL_PIN[key]
                host._LX_URL_PIN[key] = ({**pin, "ext": ext}, expiry)
        # 封顶解析已选中低档：扩展名跟它给出的实际交付格式
        if is_downgraded(req) and not detected and (not ext or ext in host._LOSSLESS_EXTS):
            content_type = resp.headers.get("content-type", "").lower()
            ext = "mp3" if "audio/mpeg" in content_type else (prepared.state["resolved"].get("ext") or "mp3")
        return ext
