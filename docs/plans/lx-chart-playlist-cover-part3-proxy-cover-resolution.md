# 分册三：代理侧榜单封面解析与留存（proxy/publicplaylists.py 与 proxy/app.py 接线）

> 总规约 `lx-chart-playlist-cover-execution-spec.md` 的第 3 部分。前置：分册二（封面接口必须已存在）。九章结构与总规约一致。

## 1. 任务背景与当前状态

### 1.1 任务与执行入口

- 状态：READY。
- 核心目标：R1 的代理侧一半——封面请求不再依赖曲目缓存。
- 不在范围：不改竞速逻辑（分册四）、不改摘要与曲目的既有缓存策略。
- 授权：已获实施授权。

### 1.2 工作区与内容基线

| 文件 | 改动前 SHA-256 | 改动后 SHA-256 |
| --- | --- | --- |
| `proxy/publicplaylists.py` | `6fd0b50428b0682c35d294e3b6a5adc9c0e85bd66eb2544d8ebbb05ed9c7b4d9` | `56602e9fcd7e4984d456a0728066bbf9046e9f31dc8facf69c3eaa10183aeb6c` |
| `proxy/app.py` | 见分册一 | 见分册一（本分册只改公共歌单分支与新增一个函数） |

### 1.3 当前流程与证据

```text
static_cover 公共分支
  entry = pubpl.entry_from_guid(guid)
  _public_playlist_allowed 校验
  _playlist_cover_response(request, guid, pubpl.cached_tracks(guid) or [], pubpl.cover_url_for(guid))
冷缓存时 cached_tracks 为 None → 候选只有 cover_url_for，而榜单该值为空 → candidates=0
```

证据：E2（38 条 candidates=0）、E3（`_cover_urls` 只由摘要与发现结果写入）。

## 2. 问题原因

- 榜单摘要无封面（E1），冷启动时曲目未预取（E2），两者叠加导致候选数为 0。
- 修复后：封面请求现场解析榜单封面，并留存到内存与已有的摘要快照，下次直接命中。

## 3. 方案与选择理由

**方案概述**：`publicplaylists.py` 新增解析、留存、预热三组函数；`app.py` 公共分支改为先取"自身封面或解析结果"，再交给候选选择。

| 决策 | 做法 | 依据 | 代价 |
| --- | --- | --- | --- |
| D2 | 共享任务 + 最多等 4 秒；超时不冷却 | E2、E3；超时不等于失败 | 首次可能仍显示占位图，但后台补齐 |
| D3 | 留存写内存 + 已存在的摘要快照 | 只改已存在文件，不新写 | 全新歌单首次解析后不落盘，重启后重解析一次 |
| D10 | 解析失败冷却按 guid，时长沿用 `_FAIL_COOLDOWN_S`（120 秒） | 复用既有常量，语义一致 | 与洛雪服务侧冷却叠加，最长 120 秒 |
| D11 | 列表返回时 `schedule_cover_warm` 预热 | 客户端拿到列表即并发请求封面，预热能显著减少占位图 | 多一次内部请求，已由缓存与任务去重约束 |

排除：在 `peek_cards` 里同步等待解析（会把列表响应拖慢 4 秒）；把封面塞进摘要（改变内部契约，影响网易分支）。

## 4. 架构、接口与必须保持的行为

| 符号 | 变更 | 签名 | 语义 |
| --- | --- | --- | --- |
| `_COVER_RESOLVE_WAIT_S` | 新增 | `4.0` | 封面请求最长等待 |
| `_COVER_FETCH_TIMEOUT_S` | 新增 | `30.0` | 单次解析请求超时 |
| `_cover_tasks` | 新增 | `dict[str, asyncio.Task]` | guid → 共享解析任务 |
| `_cover_fail_until` | 新增 | `dict[str, float]` | guid → 冷却到期 |
| `remember_cover_url(guid, url) -> bool` | 新增 | 见代码 | 返回是否变化 |
| `is_lx_chart(entry) -> bool` | 新增 | 见代码 | 是否洛雪榜单 |
| `_fetch_chart_cover(app_state, guid, entry) -> str` | 新增 | 异步 | 调封面接口并留存 |
| `_cover_task(app_state, guid, entry) -> asyncio.Task` | 新增 | 见代码 | 共享任务 |
| `resolve_chart_cover(app_state, guid, entry, *, wait_s=None) -> str` | 新增 | 异步 | 等待上限内取封面 |
| `schedule_cover_warm(app_state, entries) -> int` | 新增 | 见代码 | 后台预热 |
| `_fetch_summary` | 修改 | 不变 | 上游无封面时沿用已留存地址 |
| `shutdown` / `reset_for_test` | 修改 | 不变 | 纳入 `_cover_tasks` / `_cover_fail_until` |
| `_public_playlist_cover_url(request, guid, entry) -> str` | 新增（app.py） | 异步 | 自身封面或解析结果 |
| `static_cover` 公共分支 | 修改 | 不变 | 传入解析后的封面 |

不变量：I2（超时不冷却）、I4（鉴权不变）、`cover_url_for` 语义不变。

## 5. 具体实施步骤

### Step 5.1：`publicplaylists.py` 常量与状态

- 状态：已完成。
- 锚点：`_TRACKS_FETCH_TIMEOUT_S = 60.0` 行；`_prefetch_tasks: set[asyncio.Task] = set()` 行。
- 改动：前者后插入两个常量；后者前插入 `_cover_tasks` 与 `_cover_fail_until`（保留原有的 `_cover_urls` 与 `_prefetch_tasks`，本步只新增两行）。

### Step 5.2：`_fetch_summary` 保留已留存封面

- 锚点：`summary = payload["data"]`。
- 改动：改为 `dict(payload["data"])` 副本，并在上游 `cover_url` 为空时回填 `_cover_urls[guid]`。原因：洛雪榜单上游恒空，若直接覆盖会把解析结果冲掉。

### Step 5.3：新增解析、留存、预热函数

- 锚点：`cover_url_for` 的 `return _cover_urls.get(guid, "") if disk else ""` 行之后。
- 改动：新增 `remember_cover_url`、`is_lx_chart`、`_fetch_chart_cover`、`_cover_task`、`resolve_chart_cover`、`schedule_cover_warm`。完整代码见附录 A。

### Step 5.4：`peek_cards` 启动预热

- 锚点：`if cards:` 分支内 `schedule_prefetch(...)` 之前。
- 改动：插入 `schedule_cover_warm(app_state, entries)`。

### Step 5.5：`shutdown` 与 `reset_for_test` 纳入封面任务

- 锚点：`tasks = set(_summary_tasks.values()) | set(_tracks_tasks.values()) | _prefetch_tasks`；`reset_for_test` 中 `_cover_urls.clear()` 起的清理块。
- 改动：两处都加入 `_cover_tasks`，`reset_for_test` 追加 `_cover_fail_until.clear()` 与 `_cover_tasks.clear()`。

### Step 5.6：`app.py` 公共分支接线

- 状态：已完成。
- 锚点：`static_cover` 中 `entry = pubpl.entry_from_guid(guid)` 之后的两行 `response = await _playlist_cover_response(` / `request, guid, pubpl.cached_tracks(guid) or [], pubpl.cover_url_for(guid))`。
- 注意：同文件另有一处同名调用（每日推荐分支），必须只改公共分支这一处，以 `entry = pubpl.entry_from_guid(guid)` 为定位起点。
- 改动：第二行改为 `request, guid, pubpl.cached_tracks(guid) or [],` 加 `await _public_playlist_cover_url(request, guid, entry))`；并在 `_playlist_cover_response` 定义之前新增 `_public_playlist_cover_url`。

## 6. 修改范围与停止条件

- 可修改：`proxy/publicplaylists.py`、`proxy/app.py`（仅公共分支与新增函数）。
- 只读：`peek_cards` 的 2 秒摘要等待；`_provider_client` 选择逻辑。
- 禁止：改 `_SUMMARY_TTL_S`、`_FAIL_COOLDOWN_S` 数值；改 `_tracks_cache` 策略。
- 停止：`_cover_urls` 不再是模块级状态；`_fetch_summary` 的 `summary = payload["data"]` 不存在；公共分支锚点不唯一。

## 7. 验收标准与边界情况

| 编号 | 输入 | 预期 | 验证 |
| --- | --- | --- | --- |
| A1 | 冷缓存 + 榜单 | 返回图片字节 | V11 |
| A2 | 解析 0.6 秒、等待上限 0.2 秒 | 首次空串且不冷却，后台任务仍在；之后地址留存，二次命中 | V12 |
| A12 | 解析失败 | 进入冷却，120 秒内不再请求 | V13 |
| A13 | 上游摘要刷新（封面为空） | 已留存封面不被冲掉；磁盘快照同步更新 | V14 |

边界：`wait_s=0` 只启动不等待；非洛雪榜单不解析；已冷却时不启动任务；`remember_cover_url` 传入空串返回 False。

## 8. 测试与交付检查

新增测试（`proxy/tests/test_public_playlists.py`）：`test_lx_chart_cover_resolves_without_cached_tracks`、`test_lx_chart_cover_resolve_wait_is_bounded`、`test_chart_cover_resolve_failure_cools_down`、`test_resolved_chart_cover_survives_summary_refresh`。辅助 `_lx_wire`（同步/异步处理器均可）、`_lx_chart_env`。

注意：httpx 的 `MockTransport` 处理器若写成 `async def`，`_lx_wire` 会自动 await；写成普通函数也可。测试 `test_lx_chart_cover_resolve_wait_is_bounded` 直接调用 `resolve_chart_cover` 并在真实事件循环里等待后台任务，避免 TestClient 请求结束时取消任务造成误判。

```sh
cd /Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext
.venv/bin/python -m py_compile proxy/publicplaylists.py proxy/app.py
.venv/bin/python -m pytest proxy/tests/test_public_playlists.py -q -p no:cacheprovider
```

实测：通过（代理四个相关文件合计 `98 passed, 1 skipped`）。

## 9. 交给执行者的指令

见总规约末尾 `executor-handshake` 块。

## 附录 A：Step 5.3 新增函数完整代码

```python
    return _cover_urls.get(guid, "") if disk else ""


def remember_cover_url(guid: str, url: str) -> bool:
    """留存歌单封面地址，返回地址是否发生变化。

    地址写入内存映射；磁盘上已有该歌单的摘要快照时同步更新其中的 cover_url，
    重启后不必重新解析。只更新已存在的快照，不为此新写文件。"""
    url = str(url or "").strip()
    if not guid or not url:
        return False
    changed = _cover_urls.get(guid) != url
    _cover_urls[guid] = url
    path = _summary_disk_path(guid)
    disk = _load_json(path)
    if disk and isinstance(disk.get("summary"), dict):
        disk["summary"]["cover_url"] = url
        _atomic_write_json(path, disk)
    return changed


def is_lx_chart(entry: "dict | None") -> bool:
    """是否洛雪音源的排行榜条目。只有这类摘要不带封面，需要单独解析。"""
    return isinstance(entry, dict) and entry.get("provider") == "lx" and entry.get("kind") == "chart"


async def _fetch_chart_cover(app_state, guid: str, entry: dict) -> str:
    """向洛雪适配服务查询榜单封面地址；取到后立即留存（内存 + 已存在的摘要快照）。"""
    client = _provider_client(app_state, entry)
    response = await client.get(
        f"/api/v1/public-playlists/{quote(entry['id'], safe='')}/cover",
        params={"source": entry["source"], "kind": entry["kind"]},
        timeout=_COVER_FETCH_TIMEOUT_S,
    )
    if response.status_code != 200:
        logger.info("public chart cover http %s (%s)", response.status_code, guid)
        return ""
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    cover = str(data.get("cover_url") or "").strip() if isinstance(data, dict) else ""
    if cover:
        remember_cover_url(guid, cover)
    return cover


def _cover_task(app_state, guid: str, entry: dict) -> asyncio.Task:
    """guid 对应的共享封面解析任务；没有或已结束就新建。必须在事件循环内调用。"""
    existing = _cover_tasks.get(guid)
    if existing is not None and not existing.done():
        return existing

    async def run() -> str:
        try:
            return await _fetch_chart_cover(app_state, guid, entry)
        except Exception as exc:
            logger.info("public chart cover failed (%s): %s", guid, exc)
            return ""

    task = asyncio.get_running_loop().create_task(run())
    _cover_tasks[guid] = task
    task.add_done_callback(lambda done: _finish_shared(_cover_tasks, guid, done))
    return task


async def resolve_chart_cover(app_state, guid: str, entry: "dict | None", *,
                              wait_s: float | None = None) -> str:
    """洛雪榜单的封面地址：等共享的解析任务最多 wait_s 秒，取不到返回空串。

    wait_s 缺省取 _COVER_RESOLVE_WAIT_S；传 0 表示只启动任务、不等待。等待超时后
    后台任务继续执行并留存结果，下次封面请求直接命中。解析失败进入
    _FAIL_COOLDOWN_S 冷却，期间不再请求洛雪适配服务。"""
    cached = _cover_urls.get(guid)
    if cached:
        return cached
    if not is_lx_chart(entry):
        return ""
    if time.monotonic() < _cover_fail_until.get(guid, 0.0):
        return ""
    if wait_s is None:
        wait_s = _COVER_RESOLVE_WAIT_S
    task = _cover_task(app_state, guid, entry)
    if wait_s <= 0:
        return ""
    try:
        cover = await asyncio.wait_for(asyncio.shield(task), wait_s)
    except TimeoutError:
        return ""
    if not cover:
        _cover_fail_until[guid] = time.monotonic() + _FAIL_COOLDOWN_S
    return cover
```
