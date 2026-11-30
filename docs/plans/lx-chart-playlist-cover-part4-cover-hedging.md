# 分册四：候选封面错峰竞速（proxy/app.py）

> 总规约 `lx-chart-playlist-cover-execution-spec.md` 的第 4 部分。前置：分册一（需要 `_diag_due`、`_cover_host`）、分册三（需要 `remember_cover_url`）。九章结构与总规约一致。

## 1. 任务背景与当前状态

### 1.1 任务与执行入口

- 状态：READY。
- 核心目标：R2 与 R3（占位图日志限频）。
- 不在范围：不改候选来源与上限（仍是 3 个）、不改 `_proxied_cover_response` 内部超时。
- 授权：已获实施授权。

### 1.2 工作区与内容基线

| 文件 | 改动前 | 改动后 |
| --- | --- | --- |
| `proxy/app.py` | 见分册一 | `de70003a60920b3cb8ea7d0d7906d9da6fa4b97ab44fec2d720cd762a18fd05f` |
| `proxy/tests/test_cover_proxy_stream.py` | `a7bfb9c84c0fd1ed5603e174fa4167a9e395c80755392e0b6885810ebb971aae` | `31cc2fa393421c6698f9b27e2afa0f31ad4ee0fbf02f2349a8780d5111b0b05d` |

### 1.3 当前流程与证据

```text
原实现：deadline = now + 5.0
for index, (kind, value) in enumerate(candidates):
    async with asyncio.timeout(remaining / (len(candidates) - index)):  # 预算被平分
        ...
3 个候选各自超时 → 累计约 15 秒（日志实测 13.2/16.2 秒档，E4）
```

## 2. 问题原因

- 串行执行 + 预算平分：第一个候选卡住时，要等到它那一段预算耗尽才尝试下一个，3 个候选最坏等待接近 15 秒。
- 占位图日志每 guid 只记一次（E3），同一歌单后续失败不可见。
- 修复后：总预算固定 5 秒，1.5 秒无结果即并行下一个，先到者胜出；占位图日志按 10 分钟限频重记。

## 3. 方案与选择理由

**方案概述**：把原 `for` 循环替换为事件循环驱动的竞速：任意时刻至少有一个候选在途；在途候选超过 1.5 秒未出结果且还有候选时，再启动一个；任一成功立即返回并取消其余；到 5 秒仍未成功返回占位图。

| 决策 | 做法 | 依据 | 代价 |
| --- | --- | --- | --- |
| D4 | 1.5 秒启动间隔 + 5 秒总预算 | E4 实测单次取图常在 1～2 秒内完成；1.5 秒留出正常完成的余量 | 最坏并发 3 个取图请求，已被候选上限约束 |
| D12 | 候选启动条件为"没有在途候选 或 距上次启动满 1.5 秒" | 上一候选快速失败时立即启动下一个，不浪费预算 | 无 |
| D13 | 胜出的 URL 候选写回 `remember_cover_url` | 下次直接命中，减少重复取图 | 仅公共歌单写回 |
| D14 | `playlist_cover_result` 限频 10 分钟 | 成功日志只用于确认链路生效，不需要每次 | 高频请求下日志量可控 |

排除：固定并发 3 个（对一个慢主机同时开 3 个连接，可能放大源站压力）；用 `asyncio.gather(return_exceptions=True)` 全并发但不等首个成功（无法提前取消）。

时序验证（已用原型脚本核对）：首个立即开始；首个挂起时 1.5 秒启动第二个并在 1.8 秒胜出；全部挂起 5.0 秒返回；三个快速失败立即返回；第三个慢候选 3.5 秒胜出。既有测试 `test_playlist_cover_candidates_bounded_and_placeholder` 期望的 `len(tried)` 为 2/2/3 在该语义下保持不变。

## 4. 架构、接口与必须保持的行为

| 符号 | 变更 | 签名 | 语义 |
| --- | --- | --- | --- |
| `_PLAYLIST_COVER_DEADLINE_S` | 新增 | `5.0` | 总预算 |
| `_PLAYLIST_COVER_HEDGE_S` | 新增 | `1.5` | 错峰间隔 |
| `_playlist_cover_candidate(request, kind, value)` | 新增 | 返回 `(Response|None, str)` | 单候选；异常内部吞掉 |
| `_race_playlist_cover_candidates(request, candidates)` | 新增 | 返回 `(Response|None, str, int)` | 竞速主循环 |
| `_playlist_cover_response` | 修改 | 签名不变 | 用竞速替换串行；成功与占位图诊断 |

不变量：I1（5 秒内必返回）、I3（不含地址）、候选上限 3、`size` 参数透传保持不变。

## 5. 具体实施步骤

### Step 5.1：新增竞速函数

- 状态：已完成。
- 锚点：`_playlist_cover_response` 定义之前（与分册三的 `_public_playlist_cover_url` 同级区域）。
- 改动：新增两个常量与 `_playlist_cover_candidate`、`_race_playlist_cover_candidates`。完整代码见附录 A。

### Step 5.2：改写 `_playlist_cover_response`

- 锚点：函数开头的 `candidates = []`（在 `started = time.monotonic()` 之后）；结尾 `deadline = time.monotonic() + 5.0` 到 `return _placeholder_cover_response(guid)`。
- 改动前：串行 `for index, (kind, value) in enumerate(candidates)` 循环，结尾 `if guid not in _COVER_UNRESOLVED_SEEN:` 记一次占位图。
- 改动后：开头只保留计时与空候选列表；结尾改为调用竞速、成功时写回并记 `playlist_cover_result`、失败时限频记 `playlist_cover_placeholder`。完整代码见附录 B。
- 保持不变：候选构建逻辑（`_cover_guid_url_lookup`、`_cover_url_of`、`is_online_guid`、`_KW_TEXT_COVER_HOST` 过滤、上限 3）逐行不变。

## 6. 修改范围与停止条件

- 可修改：`proxy/app.py`（竞速与占位图日志）、`proxy/tests/test_cover_proxy_stream.py`。
- 只读：`_proxied_cover_response`、`_official_cover_file_response`、`_album_cover_heal_ref`、`get_upstream_client`。
- 禁止：改候选上限、改 `size` 透传、删除 `_COVER_UNRESOLVED_SEEN`（`static_cover` 另一处仍在用）。
- 停止：`_playlist_cover_response` 开头不是 `candidates = []`；结尾不是 `return _placeholder_cover_response(guid)`；候选构建段被改动。

## 7. 验收标准与边界情况

| 编号 | 输入 | 预期 | 验证 |
| --- | --- | --- | --- |
| A4 | 首候选挂起 30 秒、次候选成功 | 约 1.5 秒后启动次候选并胜出，首候选被取消，总耗时 <1 秒（按测试设定的 0.05 秒间隔） | V2 |
| A14 | 全部候选失败 | 5 秒内返回占位图，日志每 10 分钟一条 | V2 |
| A15 | 同一歌单反复失败 | 第二次不记日志，限频窗口过后再记一条 | V2 |
| A16 | 公共歌单 URL 候选胜出 | 写回 `remember_cover_url` | V11 |

边界：候选为空时不启动任何任务直接占位；总预算耗尽时取消所有在途任务；请求被取消时 `finally` 仍取消任务；单个候选抛异常不影响其他候选。

## 8. 测试与交付检查

新增测试（`proxy/tests/test_cover_proxy_stream.py`）：`test_playlist_cover_hedges_when_first_candidate_hangs`、`test_playlist_cover_placeholder_diag_repeats_after_interval`。`cover_env` 夹具新增 `monkeypatch.setattr(proxy_app, "_DIAG_RATE", {})`。

```sh
cd /Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext
.venv/bin/python -m py_compile proxy/app.py
.venv/bin/python -m pytest proxy/tests/test_cover_proxy_stream.py proxy/tests/test_cover_album_heal.py -q -p no:cacheprovider
```

实测：通过；既有 `test_playlist_cover_candidates_bounded_and_placeholder` 与 `test_playlist_cover_fallback_upstream_carries_size_param` 未修改断言即通过。

## 9. 交给执行者的指令

见总规约末尾 `executor-handshake` 块。

## 附录 A：竞速函数完整代码

```python
# 歌单封面候选取图的总预算与错峰间隔：首个候选立即开始；它迟迟不出结果时每隔
# 1.5 秒再启动下一个候选（最多 3 个），谁先取到图谁胜出，其余任务立即取消。
_PLAYLIST_COVER_DEADLINE_S = 5.0
_PLAYLIST_COVER_HEDGE_S = 1.5


async def _playlist_cover_candidate(request: Request, kind: str, value: str) -> "tuple[Response | None, str]":
    """尝试一个歌单封面候选，返回 (响应, 胜出的封面直链)；失败返回 (None, "")。

    kind="url"：代理下载封面图。kind="local"：官方本地封面文件；找不到时先归位到
    专辑封面资源，仍找不到再透传官方封面接口。
    """
    try:
        if kind == "url":
            response = await _proxied_cover_response(value)
            return response, (value if response is not None else "")
        size = request.query_params.get("size")
        response = _official_cover_file_response(value, size)
        if response is None:
            # 裸曲目 guid（无内嵌图回落形态）：归位到专辑封面资源再试。
            # 归位成功后续透传官方也用带前缀引用（官方按前缀定位资源）。
            healed = await _album_cover_heal_ref(request, value)
            if healed:
                value = healed
                response = _official_cover_file_response(value, size)
        if response is None:
            params = {"coverId": value}
            if size:
                params["size"] = size
            fetched = await get_upstream_client(request.app).get(
                "/music/api/v1/static/cover", params=params,
                headers=copy_incoming_headers(request),
            )
            mime = _sniff_image_mime(fetched.content)
            if fetched.status_code == 200 and mime:
                response = Response(content=fetched.content, media_type=mime)
        return response, ""
    except Exception as exc:  # noqa: BLE001
        # 单个候选失败不影响其他候选，由竞速循环继续尝试下一个。
        logger.debug("playlist cover candidate failed (%s): %s", kind, type(exc).__name__)
        return None, ""


async def _race_playlist_cover_candidates(request: Request, candidates: list) -> "tuple[Response | None, str, int]":
    """错峰竞速取歌单封面，返回 (响应, 胜出的封面直链, 已启动的候选数)。

    首个候选立即开始；它 1.5 秒内没有结果就再启动下一个；总预算 5 秒。先取到图
    的候选胜出，其余任务立即取消。全部失败返回 (None, "", 已启动的候选数)。
    """
    started = time.monotonic()
    pending: set[asyncio.Task] = set()
    next_index = 0
    last_start = started
    try:
        while True:
            now = time.monotonic()
            remaining = _PLAYLIST_COVER_DEADLINE_S - (now - started)
            if remaining <= 0:
                return None, "", next_index
            # 没有在途候选（首个，或上一个已快速失败）立即启动下一个；
            # 在途候选超过错峰间隔仍无结果时，并行再启动一个。
            due = not pending or (now - last_start >= _PLAYLIST_COVER_HEDGE_S)
            if next_index < len(candidates) and due:
                kind, value = candidates[next_index]
                pending.add(asyncio.create_task(_playlist_cover_candidate(request, kind, value)))
                next_index += 1
                last_start = time.monotonic()
                continue
            if not pending:
                return None, "", next_index
            if next_index < len(candidates):
                wait_s = min(remaining, _PLAYLIST_COVER_HEDGE_S - (now - last_start))
            else:
                wait_s = remaining
            done, pending = await asyncio.wait(
                pending, timeout=max(wait_s, 0.0), return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                response, winner = task.result()
                if response is not None:
                    return response, winner, next_index
    finally:
        # 已有胜出者、总预算用完或请求被取消：取消其余在途候选。
        for task in pending:
            task.cancel()


```

## 附录 B：`_playlist_cover_response` 结尾替换后完整代码

```python
    response, winner, started_count = await _race_playlist_cover_candidates(request, candidates)
    if response is not None:
        # 公共歌单：胜出的封面直链留存下来，下次不必再从曲目缓存里找。
        if winner and pubpl.is_public_playlist_guid(guid):
            pubpl.remember_cover_url(guid, winner)
        if _diag_due(f"playlist_cover_ok:{guid}"):
            # host=local 表示取到的是官方本地封面文件，不是网络图片。
            fn_diag(logger, "playlist_cover_result", guid=guid, result="ok",
                    host=_cover_host(winner) or "local",
                    ms=int((time.monotonic() - started) * 1000), tried=started_count)
        return response
    # 占位图诊断按歌单每 10 分钟重记一次：同一歌单反复落占位图时能看到最新一次的
    # 候选数量与耗时，而不是进程生命周期内只出现一次。
    if _diag_due(f"playlist_cover_placeholder:{guid}"):
        fn_diag(logger, "playlist_cover_placeholder", guid=guid, candidates=len(candidates),
                own_cover=bool(cover_url), tracks=len(tracks),
                ms=int((time.monotonic() - started) * 1000))
    return _placeholder_cover_response(guid)
```
