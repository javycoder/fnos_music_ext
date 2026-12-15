"""网易云音乐（musicbox）的进程内适配器（直链交付）。

薄封装应用主体既有的网易取链函数与钉链缓存：播放走按账号权益封顶的直链解析，
下载走独立的下载档解析；五个档位都是明文 mp3/flac，每条流如实申报为可存储。
"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx

try:
    from ...quality_policy import normalize_quality
except ImportError:  # 脚本式启动（uvicorn --app-dir proxy，无包上下文）
    from quality_policy import normalize_quality  # type: ignore
from ..models import Lyrics
from ..stream import PreparedStream, StreamRequest, direct_client
from .base import BuiltinBackend, is_downgraded, search_page


class NeteaseBackend(BuiltinBackend):
    def accepts(self, guid: str, conf: Any, source: str) -> bool:
        # 常驻模式（issue #38）：网易不是当前音源时，账号歌单与其曲目仍可播放
        return bool(conf.get("netease_enabled") or conf.get("netease_playlist_resident"))

    async def online_info(self, request: Any, guid: str, track_id: str,
                          include_lyric: bool = True) -> dict[str, Any] | None:
        """曲目详情：沿用网易 /song/{id}/info 的归一化（档位与大小取自同一份
        「本次会下载的表示」）；要歌词时再取一次 /song/{id}/lyric。"""
        host = self._host
        client = host.get_netease_client(self._app(request))
        song_id = host.song_id_from_online_guid(guid).split(":")[-1]
        try:
            r = await client.get(f"/api/v1/song/{song_id}/info", timeout=10.0)
            if r.status_code == 200:
                res_data = r.json()
                if isinstance(res_data, dict) and res_data.get("ok") is not False:
                    data = res_data.get("data")
                    if isinstance(data, dict):
                        name = str(data.get("name") or "")
                        ar = data.get("ar") or []
                        ar_names = []
                        if isinstance(ar, list):
                            for x in ar:
                                if isinstance(x, dict) and x.get("name"):
                                    ar_names.append(str(x["name"]))
                                elif isinstance(x, str):
                                    ar_names.append(x)
                        artist = " / ".join(ar_names)
                        al = data.get("al") or {}
                        album_name = str(al.get("name") or "") if isinstance(al, dict) else ""
                        cover_url = str(al.get("picUrl") or "") if isinstance(al, dict) else ""
                        dt = data.get("dt") or 0
                        duration_s = float(dt) / 1000.0 if dt else 0.0
                        # issue #116：格式与大小必须来自同一份「本次会下载的表示」，
                        # 此前「有无损就报 flac」却优先取 sq 的字节数，下载档为
                        # 有损时两者都对不上。
                        privilege = data.get("privilege")
                        try:
                            maxbr = (int((privilege or {}).get("maxbr") or 0)
                                     if isinstance(privilege, dict) else 0)
                        except (TypeError, ValueError, OverflowError):
                            maxbr = 0
                        qualities = host._netease_raw_qualities(data)
                        delivery = host._netease_catalog_delivery({
                            "qualities": qualities,
                            "maxbr": maxbr,
                        })
                        if delivery is not None:
                            ext, file_size = delivery
                        elif qualities:
                            # 声明档位均不可用时，不用 SQ/HR 标记重新推断格式。
                            ext, file_size = "", 0
                        else:
                            # 详情没有档位对象（旧形态）：退回「有无损即 flac」，大小未知
                            ext = "flac" if (data.get("sq") or data.get("hr")) else "mp3"
                            file_size = 0

                        lyric_text = ""
                        if include_lyric:
                            try:
                                lyric_text = await self._song_lyric(client, song_id)
                            except Exception as l_err:
                                host.logger.warning(
                                    "netease lyric fetch in _online_info failed for %s: %s", guid, l_err)

                        return {
                            "id": f"netease:{song_id}",
                            "source": "netease",
                            "title": name,
                            "artist": artist,
                            "album": album_name,
                            "cover_url": cover_url,
                            "duration_s": duration_s,
                            "ext": ext,
                            "file_size": file_size,
                            "lyric": lyric_text,
                        }
        except Exception as e:
            host.logger.warning("musicbox /info failed for %s: %s", guid, e)
        return None

    async def _song_lyric(self, client: httpx.AsyncClient, song_id: str) -> str:
        """歌词接口的正文：非 200 或结构不符按空处理，传输错误原样抛给调用方。"""
        lr = await client.get(f"/api/v1/song/{song_id}/lyric", timeout=10.0)
        if lr.status_code != 200:
            return ""
        l_res = lr.json()
        if not isinstance(l_res, dict) or l_res.get("ok") is False:
            return ""
        l_data = l_res.get("data")
        if not isinstance(l_data, dict):
            return ""
        return str(l_data.get("lyric") or "").strip()

    async def cap_lyric(self, request: Any, track: dict[str, Any]) -> Lyrics:
        host = self._host
        song_id = host.song_id_from_online_guid(host.online_guid_from_item(track)).split(":")[-1]
        return Lyrics(lyric=await self._song_lyric(host.get_netease_client(self._app(request)), song_id))

    async def cap_search(self, request: Any, query: str, *, limit: int | None = None,
                         offset: int = 0, page: int = 1, platforms: Any = None) -> Any:
        host = self._host
        client = host.get_netease_client(self._app(request))
        limit = int(host.CONF["netease_search_limit"])
        if page > 1:
            # 深分页：用户主动翻页，不进同词合并门（否则会并到在途的首页请求上）
            return search_page(await host._netease_search_request(client, query, limit, (page - 1) * limit))
        return search_page(await host.fetch_netease_search(client, query, limit))

    async def prepare_stream(self, req: StreamRequest) -> PreparedStream | None:
        host = self._host
        request, guid = req.request, req.guid
        info = req.info
        if info is None:
            info = host._online_meta_get(guid)
        ext = None
        actual_quality = "unknown"
        song_id = ""
        download_quality = None
        download_generation = None
        # issue #55：元数据快路径与取链解析并行发起（此前解析完再串行等
        # 0.75s），成功路径省一整段 info 快路径耗时；解析失败则取消不悬挂
        info_task = (asyncio.ensure_future(host._fetch_online_info(request, guid, include_lyric=False))
                     if info is None else None)
        try:
            song_id = host.song_id_from_online_guid(guid).split(":")[-1]
            max_q = "exhigh" if ((req.force_mp3 or host._lossless_is_blacklisted(guid))
                                 and not req.range_header) else None
            if req.purpose == "download":
                download_quality = normalize_quality(
                    req.quality_override or host.effective_play_quality_conf(), default=None)
                download_generation = (host._DL_CONFIG_GENERATION if req.generation is None
                                        else int(req.generation))
                selected = await host._resolve_netease_download_media(
                    host.get_netease_client(self._app(request)), song_id, download_quality,
                    purpose=req.purpose, generation=download_generation)
                if not selected:
                    return None
                url = selected["url"]
                ext = selected.get("ext")
                actual_quality = selected.get("actual_quality") or "unknown"
            else:
                if max_q:
                    host.fn_diag(host.logger, "lossless_downgrade", guid=guid, path="stream_open", tier="mp3")
                url = await host.resolve_netease_url(
                    host.get_netease_client(self._app(request)), song_id,
                    refresh=req.refresh or bool(max_q), max_quality=max_q)
                if not url:
                    return None
            req.headers["User-Agent"] = host._MEDIA_UA_PC
            if info_task is not None and info_task.done() and not info_task.cancelled():
                try:
                    info = info_task.result()
                except Exception as exc:
                    host.logger.info("online info unavailable for %s: %s", guid, type(exc).__name__)
        finally:
            if info_task is not None and not info_task.done():
                info_task.cancel()
        if req.purpose != "download":
            # 下载已携带独立解析的格式，不能被同曲播放钉链的另一表示覆盖。
            # issue IKS5FW：扩展名以取链钉链携带的实际交付格式（type/level）
            # 为准；目录启发式（info.ext 按 has_sq/has_hr 推 flac）只作兜底
            # ——无损无权限降档交付 mp3 时，按目录命名 .flac 同样是错标。
            resolve_ext = str(host._netease_pin_media(song_id).get("ext") or "").lower()
            ext = resolve_ext or ext
        ext = ext or (info or {}).get("ext")
        owned = direct_client()
        return PreparedStream(
            request=owned.build_request("GET", url, headers=req.headers), client=owned, owned=True,
            ext=ext, quality=actual_quality, info=info, storable=True,
            state={"song_id": song_id, "download_quality": download_quality,
                   "download_generation": download_generation})

    def on_sent(self, req: StreamRequest, prepared: PreparedStream, resp: Any) -> None:
        host = self._host
        host.fn_diag(host.logger, "netease_cdn", guid=req.guid, status=resp.status_code, refresh=req.refresh)
        if resp.status_code >= 500 or resp.status_code in (408, 429):
            resp.raise_for_status()

    def _drop(self, req: StreamRequest, prepared: PreparedStream, reason: str) -> None:
        """CDN 拒绝或空流：只清理触发失败的用途，下载请求不得失效播放钉链。"""
        host = self._host
        state = prepared.state
        if req.purpose == "download" and state["download_quality"] is not None:
            host._netease_download_cache_drop(
                state["song_id"], state["download_quality"], req.purpose,
                state["download_generation"] or 0, reason)
        else:
            host._netease_url_pin_drop(state["song_id"], reason=reason)

    def on_rejected(self, req: StreamRequest, prepared: PreparedStream, resp: Any) -> None:
        self._drop(req, prepared, f"cdn_status_{resp.status_code}_or_non_audio")

    def on_empty(self, req: StreamRequest, prepared: PreparedStream) -> None:
        self._drop(req, prepared, "empty_stream")

    def pick_ext(self, req: StreamRequest, prepared: PreparedStream, resp: Any, first: bytes) -> str | None:
        host = self._host
        song_id = prepared.state["song_id"]
        ext = prepared.ext
        detected = None
        if not host._nonzero_range(req.range_header):
            detected = host._sniff_audio_ext(first)
            ext = detected or ext
            if ext and req.purpose != "download" and song_id in host._NETEASE_URL_PIN:
                pin = host._NETEASE_URL_PIN[song_id]
                host._NETEASE_URL_PIN[song_id] = (pin[0], pin[1], {**host._netease_pin_media(song_id), "ext": ext})
        # 有权限降档时 CDN 头可能留着旧元数据：以封顶解析实际选中的有损档为准
        if is_downgraded(req) and not detected and (not ext or ext in host._LOSSLESS_EXTS):
            ext = "mp3"
        return ext
