# 分册二：洛雪服务榜单封面接口（lxmusic-service/app.py）

> 总规约 `lx-chart-playlist-cover-execution-spec.md` 的第 2 部分。前置：分册一（不强制，但建议先做）。九章结构与总规约一致，本章只覆盖本分册范围。

## 1. 任务背景与当前状态

### 1.1 任务与执行入口

- 状态：READY。
- 核心目标：R1 的服务端一半——提供"按榜单取封面"的内部接口。
- 不在范围：不改榜单列表与曲目路由的返回结构；不改 `_CHART_TARGETS` 与动态榜单解析。
- 授权：已获实施授权。

### 1.2 工作区与内容基线

| 文件 | 改动前 SHA-256 | 改动后 SHA-256 |
| --- | --- | --- |
| `lxmusic-service/app.py` | `fc4d2530d4b7a40cbc0052e7bd07acfd18bbd28eb438fc3a11a7262c7f03ec34` | `0736d34361c70210554f89ad751ea3afd00f52938a28faabf43bf546b249c99a` |
| `lxmusic-service/test_client_and_app.py` | `bdaac699846d9a9ee85bb4728de88a878c03b6945104cabd358bf5114794aab4` | `c5e5fc0b6a822526aa1cc971deb2dfb0f8b334f3c994d18c82048ec523319a6f` |

### 1.3 当前流程与证据

```text
GET /api/v1/public-playlists/{id}?source=&kind=
  → kind=="chart"：get_leaderboard_boards → normalize_public_playlist → cover_url 恒为空
  → 普通歌单：get_song_list_detail → normalize_public_playlist → 可能有封面
GET /api/v1/public-playlists/{id}/tracks → 循环分页 get_leaderboard_list / get_song_list_detail
两条路由均无诊断日志（E7）
```

## 2. 问题原因

- 榜单摘要恒无封面（E1），代理侧因此只能等曲目缓存。
- 该服务对公共歌单完全没有日志（E7），代理侧看到占位图时无法判断是"服务没返回"还是"有返回但没封面"。
- 修复后：新增封面接口，并在三条路由上各留一条诊断。

## 3. 方案与选择理由

**方案概述**：新增 `GET /api/v1/public-playlists/{playlist_id}/cover`，只对 `kind=chart` 生效，取榜单第一页第一首带专辑封面的歌曲；结果缓存 30 分钟，失败冷却 120 秒。摘要与曲目路由包一层，记录来源、类型、耗时与结果。

| 决策 | 做法 | 依据 | 代价 |
| --- | --- | --- | --- |
| D1 | 取榜单第一页第一首带封面歌曲 | 榜单封面本身就是该榜最具代表性的专辑图；`get_leaderboard_list` 已返回映射后的 `cover_url` | 榜单第一首无封面时封面为空，靠冷却与缓存收敛 |
| D8 | 冷却按平台（source）而非榜单粒度 | lxserver 失败通常是平台级（同一 `song_list_lock`） | 一个榜单失败会短暂影响同平台其他榜单，120 秒后恢复 |
| D9 | 失败返回 502 且不回显上游正文 | 上游正文可能含地址与内部信息 | 代理侧只能看到固定错误串，需靠 `public_cover result=error exc=` 区分 |

排除：让代理直接调用 lxserver（代理不持有 lxserver 凭据与锁，破坏分层）；在 boards 结果里补封面（boards 是硬编码表，无歌曲信息）。

## 4. 架构、接口与必须保持的行为

| 符号 | 变更 | 签名 | 语义 |
| --- | --- | --- | --- |
| `_CHART_COVER_TTL_S` | 新增 | 常量 `30 * 60.0` | 封面缓存时长 |
| `_CHART_COVER_COOLDOWN_S` | 新增 | 常量 `120.0` | 失败冷却时长 |
| `_CHART_COVER_CACHE` | 新增 | `dict[tuple[str, str], tuple[str, float]]` | `(source, board_id)` → `(封面, 到期时刻)` |
| `_CHART_COVER_COOLDOWN` | 新增 | `dict[str, float]` | `source` → 冷却到期时刻 |
| `chart_cover(source, board_id) -> str` | 新增 | 异步 | 取第一首带封面歌曲；上游失败抛异常并冷却 |
| `public_playlist_cover` | 新增路由 | 见代码 | 200 / 502 |
| `_public_playlist_summary(playlist_id, source, kind) -> dict` | 新增 | 异步 | 从原 `public_playlist` 抽出，逻辑不变 |
| `public_playlist` | 修改 | 签名不变 | 包一层诊断，`ValueError` 仍走全局 400 |
| `public_playlist_tracks` | 修改 | 签名不变 | 包一层诊断，`ValueError` 仍走全局 400 |

不变量：I4（鉴权与错误码不变）；上游失败不得返回 500；日志不含关键词或完整地址。

## 5. 具体实施步骤

### Step 5.1：新增封面缓存状态与 `chart_cover`

- 状态：已完成。
- 锚点：`lxmusic-service/app.py` 中 `_CHART_ID_CACHE: dict[str, tuple[float, str]] = {}` 之后（该处已是 `_CHART_TARGETS`/`_CHART_ID_TTL_S` 区域尾部）。
- 改动：新增四个常量/状态与 `chart_cover`，并在其后新增 `public_playlist_cover` 路由。完整代码见附录 A。

### Step 5.2：曲目路由包诊断

- 状态：已完成。
- 锚点：`@app.get("/api/v1/public-playlists/{playlist_id}/tracks")` 到 `async def _public_playlist_tracks(` 之前。
- 改动前：函数体只有 `async with asyncio.timeout(60): return await _public_playlist_tracks(...)`。
- 改动后：加 `started`、`result`、`tracks` 与 `try/except ValueError/finally`，`finally` 写 `public_tracks`。`asyncio.timeout(60)` 保留原样。

### Step 5.3：摘要路由抽出并包诊断

- 状态：已完成。
- 锚点：`@app.get("/api/v1/public-playlists/{playlist_id}")` 到 `def _meta_query(` 之前。
- 改动：原函数体整体移入新的 `_public_playlist_summary`（逻辑逐行不变），`public_playlist` 改为调用它并包诊断；`except ValueError: raise` 保持 400 口径。

## 6. 修改范围与停止条件

- 可修改：`lxmusic-service/app.py`、`lxmusic-service/test_client_and_app.py`。
- 只读：`lxserver_client.py` 的 `get_leaderboard_list` 契约（`strict=True` 时失败抛 `RuntimeError`）。
- 禁止：改 `_CHART_TARGETS`、改 boards 解析、改 400 处理。
- 停止：`_CHART_ID_CACHE` 定义不存在；`normalize_public_playlist` 不再是静态方法；`public_playlist` 的函数体与本文描述不符。

## 7. 验收标准与边界情况

| 编号 | 输入 | 预期 | 验证 |
| --- | --- | --- | --- |
| A1' | 酷狗榜单 8888，首曲带封面 | `{"ok":true,"data":{"cover_url":"http://..."}}`，二次请求命中缓存 | V8 |
| A9 | 上游抛错 | 首次 502 `{"ok":false,"error":"chart cover unavailable"}`；同平台其他榜单立即返回空地址且不再请求 | V9 |
| A10 | 普通歌单（kind=playlist） | 返回空地址，不请求 lxserver | V8 |
| A11 | 三条路由各请求一次 | 日志出现 `public_summary` / `public_tracks` / `public_cover`，各带 `result=` | V10 |

边界：榜单标题为空时仍返回封面；`rows` 非列表时返回空串；缓存过期后重新请求；冷却期内不请求上游。

## 8. 测试与交付检查

新增测试（`lxmusic-service/test_client_and_app.py`）：`test_public_chart_cover_returns_first_track_cover_and_caches`、`test_public_chart_cover_failure_cools_down_whole_source`、`test_public_playlist_requests_emit_diag`。夹具 `summary_capable_lx` 给替身补 `normalize_public_playlist` 与异步 `get_leaderboard_boards`；`_clear_chart_cover_caches` 逐用例清空缓存与冷却。

```sh
cd /Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext
.venv/bin/python -m py_compile lxmusic-service/app.py
.venv/bin/python -m pytest lxmusic-service/test_client_and_app.py -q -p no:cacheprovider -k "public or leaderboard or chart_cover or diag"
```

实测：`13 passed, 170 deselected`。

## 9. 交给执行者的指令

见总规约末尾 `executor-handshake` 块。

## 附录 A：Step 5.1–5.3 完整代码

### A.1 新增（替换 `_CHART_ID_CACHE` 行之后的内容，保留原有定义）

```python
# 公共榜单封面：lxserver 的榜单列表接口只返回 id/name/bangid，榜单摘要本身没有
# 封面地址。封面改为取榜单第一页里第一首带专辑封面的歌曲，结果缓存 30 分钟。
# 失败后该平台进入 120 秒冷却，冷却期内的封面请求不再访问 lxserver，
# 避免 lxserver 不可用时反复占用该平台的请求锁。
_CHART_COVER_TTL_S = 30 * 60.0
_CHART_COVER_COOLDOWN_S = 120.0
_CHART_COVER_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_CHART_COVER_COOLDOWN: dict[str, float] = {}


async def chart_cover(source: str, board_id: str) -> str:
    """榜单封面地址：榜单第一页里第一首带专辑封面的歌曲封面，没有则返回空串。

    上游失败时抛出异常，并让该平台进入冷却。"""
    key = (source, board_id)
    hit = _CHART_COVER_CACHE.get(key)
    if hit and time.monotonic() < hit[1]:
        return hit[0]
    if time.monotonic() < _CHART_COVER_COOLDOWN.get(source, 0.0):
        return ""
    try:
        async with asyncio.timeout(20):
            rows = await LXSERVER.get_leaderboard_list(source, board_id, page=1, strict=True)
    except Exception:
        _CHART_COVER_COOLDOWN[source] = time.monotonic() + _CHART_COVER_COOLDOWN_S
        raise
    cover = ""
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str(row.get("cover_url") or "").strip():
            cover = str(row["cover_url"]).strip()
            break
    _CHART_COVER_CACHE[key] = (cover, time.monotonic() + _CHART_COVER_TTL_S)
    return cover


@app.get("/api/v1/public-playlists/{playlist_id}/cover")
async def public_playlist_cover(playlist_id: str, source: str = Query(...), kind: str = Query("playlist", pattern="^(playlist|chart)$")):
    """公共歌单封面地址。榜单返回第一首带封面歌曲的专辑图；普通歌单的封面随摘要
    下发，这里返回空地址。上游失败返回 502，不回显上游正文。"""
    started = time.monotonic()
    raw_id = urllib.parse.unquote(playlist_id)
    src = _public_source(source)
    result = "not_chart"
    error = ""
    try:
        if kind == "chart":
            cover = await chart_cover(src, raw_id)
            result = "hit" if cover else "empty"
            return {"ok": True, "data": {"cover_url": cover}}
        return {"ok": True, "data": {"cover_url": ""}}
    except Exception as exc:
        result = "error"
        error = type(exc).__name__
        return JSONResponse(status_code=502, content={"ok": False, "error": "chart cover unavailable"})
    finally:
        # 诊断：封面请求的来源、榜单 id、耗时与结果，供代理侧排查榜单封面取不到的原因。
        fn_diag(logger, "public_cover", source=src, kind=kind, id=raw_id[:40],
                ms=int((time.monotonic() - started) * 1000), result=result, exc=error or "-")


async def _public_playlist_summary(playlist_id: str, source: str, kind: str) -> dict:
    """公共歌单摘要：榜单取榜单列表里的条目，普通歌单取歌单详情。"""
    src = _public_source(source)
    raw_id = urllib.parse.unquote(playlist_id)
    if kind == "chart":
        boards = await LXSERVER.get_leaderboard_boards(src)
        for row in boards:
            if not isinstance(row, dict):
                continue
            summary = LXSERVER.normalize_public_playlist(row, src, "chart")
            if summary["id"] == raw_id:
                return {"ok": True, "data": summary}
        raise ValueError(f"chart {raw_id} not found")
    data = await LXSERVER.get_song_list_detail(src, raw_id, page=1)
    info = data.get("info") if isinstance(data.get("info"), dict) else {}
    summary = LXSERVER.normalize_public_playlist({**info, "id": raw_id}, src)
    if not summary["name"]:
        summary["name"] = raw_id
    return {"ok": True, "data": summary}


@app.get("/api/v1/public-playlists/{playlist_id}")
async def public_playlist(playlist_id: str, source: str = Query(...), kind: str = Query("playlist", pattern="^(playlist|chart)$")):
    started = time.monotonic()
    result = "error"
    try:
        payload = await _public_playlist_summary(playlist_id, source, kind)
        result = "ok"
        return payload
    except ValueError:
        # 来源不支持或榜单 id 不在榜单列表里：保持原有 400 口径（全局 ValueError 处理器）。
        result = "bad_request"
        raise
    finally:
        # 诊断：摘要请求的来源、类型、耗时与结果，供代理侧排查卡片缺失或加载慢。
        fn_diag(logger, "public_summary", source=source, kind=kind,
                id=urllib.parse.unquote(playlist_id)[:40],
                ms=int((time.monotonic() - started) * 1000), result=result)
```

### A.2 `public_playlist_tracks` 替换后完整代码

```python
@app.get("/api/v1/public-playlists/{playlist_id}/tracks")
async def public_playlist_tracks(
    playlist_id: str,
    source: str = Query(...),
    kind: str = Query("playlist", pattern="^(playlist|chart)$"),
):
    started = time.monotonic()
    result = "error"
    tracks = 0
    try:
        async with asyncio.timeout(60):
            payload = await _public_playlist_tracks(playlist_id, source, kind)
        result = "ok"
        tracks = len(payload.get("data") or [])
        return payload
    except ValueError:
        # 来源不支持：保持原有 400 口径（全局 ValueError 处理器）。
        result = "bad_request"
        raise
    finally:
        # 诊断：曲目请求的来源、类型、耗时与结果，供代理侧排查榜单加载慢或失败。
        fn_diag(logger, "public_tracks", source=source, kind=kind,
                id=urllib.parse.unquote(playlist_id)[:40],
                ms=int((time.monotonic() - started) * 1000), result=result, tracks=tracks)
```
