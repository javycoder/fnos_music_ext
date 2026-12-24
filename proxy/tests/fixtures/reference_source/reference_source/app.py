"""参考音乐源（测试夹具）：纯 ASGI、零依赖，实现规范 v1 的核心能力。

供宿主侧的一致性测试与安装冒烟测试使用，同时是规范的一个最小可运行示例。
行为由查询词与环境变量控制，全部确定、不访问网络：

- 查询词含 ``encrypted``：结果的流申报 ``storable=false``（模拟原厂加密格式）；
  含 ``relay``：以中继交付（``/relay/<id>``），否则直链（``/audio/<id>``）。
- ``REFERENCE_ENCRYPTED_TIERS=lossless,hires``：列出的档位申报 ``storable=false``
  （高档位只有加密格式、低档位明文的常见形态）。
- ``REFERENCE_DENY=1``：取流一律返回 ``no_permission``；``REFERENCE_NOT_READY=1``：
  健康检查返回 503（模拟依赖未就绪）。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

MANIFEST = json.loads((Path(__file__).resolve().parent.parent / "manifest.json").read_text(encoding="utf-8"))
PREFIX = "/source/v1"
TIERS = ("standard", "higher", "exhigh", "lossless")
# 128 KiB 的伪音频：ID3 头 + 递增字节，支持 Range（宿主取首字节、探活都够用）
AUDIO = b"ID3\x04\x00" + b"\x00" * 10 + bytes(range(256)) * 512
_SLUG = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
_STATE: dict[str, object] = {"qr": None, "logged_in": False}


def _track(query: str, index: int) -> dict:
    return {
        "id": f"ref-{_SLUG.sub('', query) or 'x'}-{index}",
        "title": f"{query} 第{index}首",
        "version": "",
        "artist": "参考歌手",
        "artists": ["参考歌手"],
        "artist_id": "ref-artist",
        "album": f"{query} 专辑",
        "album_id": "ref-album",
        "duration_s": 180.0 + index,
        "ext": "mp3",
        "file_size": len(AUDIO),
        "cover_url": "",
        "qualities": list(TIERS),
        "meta": {"token": f"tok-{index}", "encrypted": "encrypted" in query, "relay": "relay" in query},
    }


class _Resp(Exception):
    def __init__(self, status: int, payload: dict) -> None:
        super().__init__(status)
        self.status = status
        self.payload = payload


def _ok(**data: object) -> _Resp:
    return _Resp(200, {"ok": True, **data})


def _fail(code: str, message: str = "", status: int = 400) -> _Resp:
    return _Resp(status, {"ok": False, "error": {"code": code, "message": message}})


def _base(scope: dict) -> str:
    host = next((v for k, v in scope.get("headers", []) if k == b"host"), b"127.0.0.1")
    return f"http://{host.decode('latin-1')}"


def _op_search(body: dict, scope: dict) -> _Resp:
    query = str(body.get("query") or "").strip()
    if not query:
        return _fail("invalid_request", "query 不能为空")
    limit = max(1, min(int(body.get("limit") or 20), 100))
    offset = int(body.get("offset") or 0)
    page = int(body.get("page") or 1)
    start = offset + (page - 1) * limit if page > 1 else offset
    items = [_track(query, index) for index in range(start + 1, start + limit + 1)]
    return _ok(items=items, has_more=page < 3, partial=query == "partial")


def _op_track(body: dict, scope: dict) -> _Resp:
    track = body.get("track")
    track_id = str((track or {}).get("id") or "")
    if not track_id:
        return _fail("invalid_request", "track.id 不能为空")
    if not track_id.startswith("ref-"):
        return _fail("not_found", status=404)
    # meta 是音乐源的私有字段：宿主原样回传；宿主没带（只剩曲目 id，如重启后的收藏）
    # 时也能重建——真实音源的 id 里带着它自己的键
    meta = (track or {}).get("meta") or {
        "token": "tok-1", "encrypted": "encrypted" in track_id, "relay": "relay" in track_id}
    return _ok(track={**_track("补全", 1), "id": track_id, "cover_url": f"{_base(scope)}/cover/{track_id}.jpg",
                       "meta": meta})


def _op_stream(body: dict, scope: dict) -> _Resp:
    if os.environ.get("REFERENCE_DENY") == "1":
        return _fail("no_permission", "未登录", 403)
    track = body.get("track") or {}
    track_id = str(track.get("id") or "")
    quality = str(body.get("quality") or "")
    if not track_id or quality not in TIERS:
        return _fail("quality_unavailable", f"档位不可用：{quality}", 409)
    meta = track.get("meta") or {}
    encrypted_tiers = {tier.strip() for tier in os.environ.get("REFERENCE_ENCRYPTED_TIERS", "").split(",")
                       if tier.strip()}
    storable = meta.get("encrypted") is not True and quality not in encrypted_tiers
    # 路径段必须百分号编码：曲目 id 可能含中文
    safe_id = quote(track_id, safe="")
    if meta.get("relay") is True:
        locator = {"kind": "relay", "path": f"/relay/{safe_id}?q={quality}", "ext": "mp3",
                   "mime": "audio/mpeg", "size": len(AUDIO)}
    else:
        locator = {"kind": "url", "url": f"{_base(scope)}/audio/{safe_id}?q={quality}", "ext": "mp3",
                   "mime": "audio/mpeg", "size": len(AUDIO),
                   "headers": {"Referer": f"{_base(scope)}/"}}
    locator.update(storable=storable, quality=quality)
    return _ok(quality=quality, locator=locator)


def _op_lyric(body: dict, scope: dict) -> _Resp:
    track_id = str((body.get("track") or {}).get("id") or "")
    if track_id.endswith("-2"):
        return _ok(lyric=None)
    return _ok(lyric="[00:00.00]参考歌词\n[00:03.00]第二行", tlyric="[00:00.00]reference lyric",
               lyric_user={"nickname": "参考用户"})


def _op_catalog(body: dict, scope: dict) -> _Resp:
    op = str(body.get("op") or "")
    if op == "toplist":
        return _ok(data=[{"id": "ref-top", "name": "参考榜", "cover_url": "", "description": ""}])
    if op == "echo":
        return _ok(**{key: value for key, value in body.items() if key != "op"})
    return _fail("unsupported", status=404)


def _op_platforms(body: dict, scope: dict) -> _Resp:
    return _ok(items=[{"id": "ref", "name": "参考平台", "enabled": True}])


_ROUTES = {
    "search": _op_search,
    "track": _op_track,
    "stream": _op_stream,
    "lyric": _op_lyric,
    "catalog": _op_catalog,
    "platforms": _op_platforms,
}


def _audio_response(scope: dict) -> _Resp:
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    size = len(AUDIO)
    common = {"Content-Type": "audio/mpeg", "Accept-Ranges": "bytes"}
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", headers.get("range", ""))
    if match and (match.group(1) or match.group(2)):
        start = int(match.group(1)) if match.group(1) else max(0, size - int(match.group(2)))
        end = min(int(match.group(2)), size - 1) if match.group(1) and match.group(2) else size - 1
        if start >= size or start > end:
            return _Resp(416, {})
        return _Resp(206, {"__bytes__": AUDIO[start:end + 1],
                           "headers": {**common, "Content-Range": f"bytes {start}-{end}/{size}"}})
    return _Resp(200, {"__bytes__": AUDIO, "headers": common})


async def app(scope: dict, receive: object, send: object) -> None:
    if scope["type"] != "http":  # pragma: no cover - 生命周期消息由启动器处理
        return
    path = urlsplit(scope["path"]).path
    method = scope["method"]
    try:
        if method == "GET" and path == f"{PREFIX}/manifest":
            # REFERENCE_ID：测试里模拟「槽位上跑着指定 id 的音源」（身份校验用）
            reported = {**MANIFEST, "id": os.environ.get("REFERENCE_ID") or MANIFEST["id"]}
            raise _Resp(200, reported)
        if method == "GET" and path in (f"{PREFIX}/health", "/healthz"):
            ready = os.environ.get("REFERENCE_NOT_READY") != "1"
            raise _Resp(200 if ready else 503, {"ok": ready})
        if method == "GET" and (path.startswith("/audio/") or path.startswith("/relay/")):
            raise _audio_response(scope)
        if method == "POST" and path.startswith(f"{PREFIX}/"):
            handler = _ROUTES.get(path[len(PREFIX) + 1:])
            if handler is None:
                raise _fail("unsupported", status=404)
            chunks = []
            while True:
                message = await receive()
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    break
            try:
                body = json.loads(b"".join(chunks) or b"{}")
            except ValueError:
                raise _fail("invalid_request", "请求体不是 JSON")
            if not isinstance(body, dict):
                raise _fail("invalid_request", "请求体必须是 JSON 对象")
            raise handler(body, scope)
        raise _Resp(404, {"ok": False, "error": {"code": "not_found"}})
    except _Resp as resp:
        payload = resp.payload
        headers: list[tuple[bytes, bytes]] = []
        if "__bytes__" in payload:
            body = payload["__bytes__"]
            headers = [(key.lower().encode("latin-1"), value.encode("latin-1"))
                       for key, value in payload["headers"].items()]
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = [(b"content-type", b"application/json; charset=utf-8")]
        headers.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": resp.status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
