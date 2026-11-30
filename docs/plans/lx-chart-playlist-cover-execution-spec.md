# 技术实现与修复规约：洛雪榜单歌单封面刷不出来

## 1. 任务背景与当前状态

### 1.1 任务与执行入口

- 状态：READY（已按本规约在 `dev` 分支实施并通过验证，本文档记录实施依据与核对方法）。
- 核心目标：
  - R1：洛雪音源（酷狗、网易等）的排行榜歌单能显示封面，不依赖曲目缓存是否已就绪。
  - R2：候选封面取图不再逐个串行等待，改用错峰竞速，总预算固定 5 秒。
  - R3：一次补齐封面链路的诊断日志，让"取图卡住"的下一步能由日志定位，而不是继续推测。
- 明确不在范围：不改取图客户端的代理设置，不做图片尺寸降级，不把取图转发进容器，不改 `Cache-Control` 与跳转模式。这三项缺少证据，等 R3 的日志回来后再定。
- 业务模块与运行环境：宿主代理 `proxy`（FastAPI，Python 3.12，以 uid 1000 运行）；洛雪适配服务 `lxmusic-service`（FastAPI，容器内）；上游 lxserver v2.2.0（第三方 Node，只读引用，禁止修改）。
- 当前授权：已获皇上授权实施、提交并 push；不包含改依赖、改第三方源码、部署。
- 执行前阅读：仓库根 `AGENTS.md` 规则；`REQUIREMENTS.md`（本地，不跟踪）"缺陷调查与修复范围"中洛雪榜单封面条目。
- 进度载体：`docs/plans/` 下本规约及四份分册。

### 1.2 工作区与内容基线

| 仓库标识 | 绝对根目录 | 分支/HEAD | 已有修改及归属 | 需保留的本地约束 |
| --- | --- | --- | --- | --- |
| fnmusic-ext | `/Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext` | `dev` / `661977d` | 另有 12 个 `musicdl-service/*`、`webui-service/*` 与 `proxy/tests/test_musicdl_distribution.py` 的改动，属并行处理 issue #157 的会话，与本任务无文件重叠 | 不得提交这些文件；`REQUIREMENTS.md` 不跟踪、不提交 |

改动前 SHA-256（实施基线）：

| 文件 | 改动前 | 改动后 |
| --- | --- | --- |
| `proxy/app.py` | `49f6b7dec60ad73240484e7d195b6e035a887f8ad31b04148317f19332aac72d` | `de70003a60920b3cb8ea7d0d7906d9da6fa4b97ab44fec2d720cd762a18fd05f` |
| `proxy/publicplaylists.py` | `6fd0b50428b0682c35d294e3b6a5adc9c0e85bd66eb2544d8ebbb05ed9c7b4d9` | `56602e9fcd7e4984d456a0728066bbf9046e9f31dc8facf69c3eaa10183aeb6c` |
| `proxy/fnlog.py` | `b3759f7000f77a49e43ff8096d2dcf25400e2772db691afc6a72cd917a945022` | `4452259d3a97929eebf6626f973ccbbc39dc797375b9266e188bfc37e81fd96d` |
| `lxmusic-service/app.py` | `fc4d2530d4b7a40cbc0052e7bd07acfd18bbd28eb438fc3a11a7262c7f03ec34` | `0736d34361c70210554f89ad751ea3afd00f52938a28faabf43bf546b249c99a` |

### 1.3 当前流程与证据

```text
playlist_list → pubpl.peek_cards（最多等 2 秒摘要；schedule_prefetch 最多 4 个歌单曲目）
  → 客户端 GET /music/api/v1/static/cover?coverId=track_<fake>
  → static_cover → 公共歌单分支
  → _playlist_cover_response(guid, cached_tracks, cover_url_for(guid))
      候选最多 3 个：自身封面直链 → 曲目 cover_url / 本地 coverId
      逐个串行，预算 5 秒被候选数平分 → 全失败回占位图
失败出口：返回占位 PNG，Cache-Control: private, no-store
```

| 证据 | 位置 | 关键事实 |
| --- | --- | --- |
| E1 | lxserver v2.2.0 `server/server.js` 榜单 boards 处理器 | 只返回 `{id,name,bangid}`，榜单摘要恒无封面 |
| E2 | 日志 `host/proxy.log*` | 38 条 `[diag] playlist_cover_placeholder ... candidates=0`，覆盖 kw/kg/tx/wy/mg；多条早于 `playlist/list` 返回 |
| E3 | `proxy/app.py` `_playlist_cover_response` 原实现 | `_COVER_UNRESOLVED_SEEN` 使占位图日志每 guid 进程内只记一次；候选串行、预算平分 |
| E4 | 日志访问记录 | 封面请求耗时聚集 5.1 / 8.1 / 13.2 / 16.2 秒，对应候选逐个超时 |
| E5 | `proxy/app.py` `_fetch_cover_bytes_async` 原实现 | 失败只在 `logger.debug` 记异常类型；非 200、空响应、超大、非图片、非 http 地址完全不留记录 |
| E6 | `proxy/fnlog.py` `env_snapshot_lines` | 快照含网卡地址与配置摘要，无出网代理、证书覆盖、IPv6 |
| E7 | `lxmusic-service/app.py` 公共歌单路由 | 摘要与曲目路由均无任何诊断日志 |
| E8 | 本机探测（httpx 0.28.1 / httpcore 1.0.9） | httpx 默认 `trust_env=True`，会读取系统代理；trace 扩展可给出各阶段耗时 |

## 2. 问题原因

### 2.1 原因概述

- 目标需求：R1、R2、R3。
- 触发场景与当前表现：打开洛雪音源下的酷狗、网易等排行榜歌单卡片，封面长期停在灰色占位图；同一歌单偶有成功，重开应用又可能空白。
- 为什么会发生：
  1. 榜单摘要里没有封面（E1），封面只能靠榜内歌曲的专辑图。
  2. 客户端拿到列表后立刻并发请求所有封面，而后台曲目预取此时可能尚未开始，于是候选数为 0 直接回占位图（E2）。
  3. 即使有候选，取图失败也只留 DEBUG 级别的异常类型，其余失败出口不留记录（E5），网络层原因无法确认（E4）。
  4. 曲目修正后的最佳线索（E8 系统代理）只能作为待验证假设。
- 修复后结果：榜单封面不再依赖曲目缓存；封面最迟 5 秒内给出结果；所有取图失败都能从日志读出站点、原因、耗时与网络阶段，下一次收到用户日志即可定位网络层原因。

### 2.2 原因详情

- 根因一（已确认）：上游榜单接口无封面字段。`lxmusic-service/lxserver_client.py` 的 `normalize_public_playlist` 从 `img|image|pic|cover` 取封面，boards 返回体没有这些键，因此 `cover_url` 恒为空。
- 根因二（已确认）：封面请求早于曲目缓存就绪。`proxy/publicplaylists.py` 的 `peek_cards` 只等 2 秒摘要，`schedule_prefetch` 是后台任务；`static_cover` 的公共分支用 `pubpl.cached_tracks(guid) or []`，冷缓存时为空列表。
- 根因三（现象确认、原因待验证）：候选串行 + 无失败诊断。原实现按 `remaining / (len(candidates) - index)` 平分预算，3 个候选各自超时即累计 15 秒；失败原因不落盘。
- 调查边界：用户 NAS 的网络环境（出网代理、证书、IPv6 出口）未取得，因此不对网络层做任何行为改动。

## 3. 方案与选择理由

**方案概述**：让榜单封面的来源与曲目缓存解耦——洛雪服务新增一个"按榜单取封面"的接口，直接取榜内第一首带封面歌曲的专辑图并缓存；代理在封面请求时现场解析，最多等 4 秒，超时先给占位图但后台继续，解析结果留存到摘要快照里，下次直接命中。同时把候选封面从"串行超时"改成"错峰竞速"，并一次性补齐取图链路的诊断日志。

| 决策 | 选定做法 | 事实依据 | 收益与代价 |
| --- | --- | --- | --- |
| D1 | 洛雪服务新增 `GET /api/v1/public-playlists/{playlist_id}/cover`，缓存 30 分钟、失败冷却 120 秒 | E1、E7 | 榜单封面不再依赖曲目；代价是多一次内部请求，已用缓存与冷却收敛 |
| D2 | 代理 `resolve_chart_cover` 共享任务、最多等 4 秒、超时不进冷却 | E2、E3 | 冷启动也有封面；超时语义与"失败"分离，避免误冷却 |
| D3 | `remember_cover_url` 写内存并回写已存在的摘要快照 | E3 | 重启后无需重解析；只改已存在的快照，不新写文件 |
| D4 | 候选封面错峰竞速（1.5 秒间隔，总预算 5 秒，先到者胜出） | E4 | 最坏等待从 15 秒降到 5 秒；代价是可能并发多个取图请求，受候选上限 3 约束 |
| D5 | 取图失败诊断含网络阶段与地址类型，用 httpx 官方 trace 扩展 | E5、E8 | 能区分 DNS 失败、建连慢、TLS 慢、首字节慢、走代理；不改第三方代码 |
| D6 | 日志只记主机名，不记完整地址 | `REQUIREMENTS.md` 凭据约束 | 签名参数不进日志；代价是同一主机不同路径需靠原因与状态码区分 |

| 排除方案 | 做法 | 不采用原因 | 何时重新评估 |
| --- | --- | --- | --- |
| 取图客户端设 `trust_env=False` | 让封面请求绕过系统代理 | 系统代理是否是原因尚未证实；直接改会让本来正常的用户失去代理 | R3 日志出现 `net=proxy` 且代理不可达时 |
| 图片尺寸降级 | 请求更小尺寸的封面 | 酷狗 1000 尺寸实测可达，网易缩放约定未验证 | 日志显示 `oversize` 或首字节耗时随尺寸线性增长时 |
| 取图转发进容器 | 由容器代取图片 | 容器网络与宿主不同源，问题会被掩盖而非解决 | 明确容器出口可达而宿主不可达时 |

## 4. 架构、接口与必须保持的行为

### 4.1 修改后结构与数据流

```text
客户端 GET /static/cover?coverId=track_<fake>
  → static_cover → 公共歌单分支
  → _public_playlist_cover_url
       摘要自带封面 → 直接用
       洛雪榜单 → pubpl.resolve_chart_cover（共享任务，最多等 4 秒）
            → lxmusic-service GET /api/v1/public-playlists/{id}/cover
                  → chart_cover：榜单第一页第一首带封面歌曲 → 缓存 30 分钟
            → 拿到即 remember_cover_url（内存 + 已存在的摘要快照）
  → _playlist_cover_response（错峰竞速，总预算 5 秒）
       候选：榜单封面直链 → 曲目封面 → 本地 coverId
       先到者胜出，其余取消；全部失败回占位图
```

### 4.2 数据和接口约定

| 符号 | 变更 | 签名/字段 | 语义 |
| --- | --- | --- | --- |
| `chart_cover(source, board_id) -> str` | 新增（lxmusic-service） | 异步，返回封面直链或空串 | 上游失败抛异常并让该平台冷却 120 秒 |
| `public_playlist_cover` | 新增路由 | `GET /api/v1/public-playlists/{playlist_id}/cover?source=&kind=` | 成功 `{"ok":true,"data":{"cover_url":...}}`；上游失败 502 `{"ok":false,"error":"chart cover unavailable"}`，不回显上游正文 |
| `remember_cover_url(guid, url) -> bool` | 新增（publicplaylists） | 返回地址是否变化 | 写内存；磁盘快照已存在时同步更新其中 `cover_url` |
| `is_lx_chart(entry) -> bool` | 新增 | `provider=="lx" and kind=="chart"` | 判定是否需要单独解析封面 |
| `resolve_chart_cover(app_state, guid, entry, *, wait_s=None) -> str` | 新增 | 默认等待 4 秒；`wait_s=0` 只启动不等待 | 超时返回空串且不冷却；任务真空结果才冷却 |
| `schedule_cover_warm(app_state, entries) -> int` | 新增 | 列表返回时后台预热 | 无封面且未冷却的榜单才启动 |
| `_race_playlist_cover_candidates(request, candidates)` | 新增（app.py） | 返回 `(Response|None, winner_url, started_count)` | 1.5 秒间隔、5 秒总预算、先到者胜出 |
| `_playlist_cover_candidate(request, kind, value)` | 新增 | 返回 `(Response|None, winner_url)` | 单候选，异常内部吞掉 |
| `_CoverTrace` / `_diag_cover_fetch_failure` / `_diag_due` / `_cover_host` / `_exc_chain` | 新增 | 见分册一 | 诊断专用，不参与业务判断 |
| `_fetch_cover_bytes_async` | 修改 | 签名不变 | 每个失败出口写 `cover_fetch_fail`，附网络阶段 |
| `_playlist_cover_response` | 修改 | 签名不变 | 内部改用竞速；占位图日志改为限频重记 |
| `env_snapshot_lines` | 修改 | 签名不变 | 新增 `outbound_proxy` / `ca_override` / `ipv6_global` |

- 资源与并发归属：`_cover_tasks` 的创建者是 `_cover_task`，等待者是 `resolve_chart_cover`，取消归 `shutdown()` 与 `reset_for_test()`；竞速任务在 `finally` 中取消。
- 配置与兼容：无新增环境变量，无数据迁移。`_cover_urls` 语义不变，仍是 guid → 封面直链。

### 4.3 必须始终满足的约定

| 编号 | 契约 | 前置/后置 | 验证 |
| --- | --- | --- | --- |
| I1 | 封面请求最迟 5 秒内返回（图片或占位图） | 任意网络状态 | A2 / V2 |
| I2 | 解析等待超时不写入冷却 | 后台任务仍在运行 | A3 / V3 |
| I3 | 日志不含完整封面地址与查询串 | 任意失败原因 | A6 / V6 |
| I4 | 公共歌单封面分支的鉴权与 404 语义不变 | 未授权用户 | A7 / V7 |
| I5 | 第三方源码（lxserver、httpx）零改动 | 全程 | 第 6 章 |

## 5. 具体实施步骤

**修复方案实施详情**：改动分四部分，依赖顺序为 分册一（日志基础）→ 分册二（洛雪接口）→ 分册三（代理解析）→ 分册四（竞速）。分册一必须先做，否则其余部分的诊断调用无定义。

- 分册一 `lx-chart-playlist-cover-part1-logging-foundation.md`：`proxy/app.py` 诊断工具与 `_fetch_cover_bytes_async` 改造；`proxy/fnlog.py` 环境快照。
- 分册二 `lx-chart-playlist-cover-part2-lx-cover-endpoint.md`：`lxmusic-service/app.py` 封面接口与三条路由诊断。
- 分册三 `lx-chart-playlist-cover-part3-proxy-cover-resolution.md`：`proxy/publicplaylists.py` 解析、留存、预热；`proxy/app.py` 公共分支接线。
- 分册四 `lx-chart-playlist-cover-part4-cover-hedging.md`：`proxy/app.py` 竞速与占位图日志限频。

每份分册给出完整代码与精确锚点，此处不重复。实施顺序与提交顺序一致。

## 6. 修改范围与停止条件

- 可修改文件：`proxy/app.py`、`proxy/publicplaylists.py`、`proxy/fnlog.py`、`lxmusic-service/app.py`、四个测试文件、`CHANGELOG.md`、`docs/plans/*.md`、本地 `REQUIREMENTS.md`（不提交）。
- 只读上下文：`lxserver` 第三方源码、`httpx` / `httpcore` 依赖、容器与打包脚本。
- 禁止：顺手重构、无关格式化、改公共 API 入参与默认值、改依赖缓存或生成文件。
- 停止条件：本文列出的 SHA-256 或唯一锚点不匹配；`musicdl-service/*` 与 `webui-service/*` 的并行改动被误改；测试出现本机基线之外的新增失败。
- 停止报告格式：`受阻步骤 / 预期事实 / 实际证据 / 已完成内容 / 未改或未运行部分 / 需要补充的决策`。

## 7. 验收标准与边界情况

| 编号 | 需求 | 操作 | 预期 | 验证 |
| --- | --- | --- | --- | --- |
| A1 | R1 | 冷缓存下请求洛雪榜单封面 | 返回图片字节，非占位图 | V1 |
| A2 | R1、I1 | 解析慢于 4 秒 | 首次占位图，随后地址留存、二次出图 | V3 |
| A3 | I2 | 解析超时后检查冷却 | 不冷却，后台任务仍在 | V3 |
| A4 | R2 | 首个候选挂起 30 秒 | 约 1.5 秒后启动第二候选并胜出，首个被取消 | V2 |
| A5 | R3 | 取图 403 | 日志含 `host`、`reason=http_status`、`status=403`，无完整地址 | V4 |
| A6 | R3、I3 | 取图异常 | 日志含 `reason=exception`、异常类型链、`net` 阶段 | V4、V5 |
| A7 | I4 | 未授权用户请求公共歌单封面 | 仍 404，鉴权不变 | V7 |
| A8 | R3 | 环境快照 | 只出现变量名，不出现代理密码与证书路径 | V6 |

边界情况：候选数为 0 时直接占位并记 `candidates=0`；同一 guid 并发请求共享一个解析任务；`shutdown()` 取消所有在途任务；洛雪服务 502 时代理侧记 `chart_cover_unresolved` 并冷却 120 秒。

## 8. 测试与交付检查

### 8.1 新增测试（共 13 项）

`proxy/tests/test_public_playlists.py`：`test_lx_chart_cover_resolves_without_cached_tracks`、`test_lx_chart_cover_resolve_wait_is_bounded`、`test_chart_cover_resolve_failure_cools_down`、`test_resolved_chart_cover_survives_summary_refresh`。
`proxy/tests/test_cover_proxy_stream.py`：`test_playlist_cover_hedges_when_first_candidate_hangs`、`test_playlist_cover_placeholder_diag_repeats_after_interval`、`test_cover_fetch_fail_diag_records_status_without_url`、`test_cover_fetch_fail_diag_includes_exception_chain`、`test_cover_fetch_fail_diag_carries_network_stages`。
`proxy/tests/test_fnlog.py`：`test_env_snapshot_reports_outbound_proxy_and_ca_names_only`。
`lxmusic-service/test_client_and_app.py`：`test_public_chart_cover_returns_first_track_cover_and_caches`、`test_public_chart_cover_failure_cools_down_whole_source`、`test_public_playlist_requests_emit_diag`。

测试隔离：`pubpl.reset_for_test()` 清空状态；`_DIAG_RATE` 由 `cover_env` 夹具清空；洛雪替身补 `normalize_public_playlist` 与异步 `get_leaderboard_boards`。

### 8.2 命令

```sh
cd /Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext
.venv/bin/python -m py_compile proxy/app.py proxy/publicplaylists.py proxy/fnlog.py lxmusic-service/app.py
.venv/bin/python -m pytest proxy/tests/test_public_playlists.py proxy/tests/test_cover_proxy_stream.py proxy/tests/test_fnlog.py proxy/tests/test_cover_album_heal.py -q -p no:cacheprovider
.venv/bin/python -m pytest lxmusic-service/test_client_and_app.py -q -p no:cacheprovider -k "public or leaderboard or chart_cover or diag"
```

实测结果：编译通过；代理 `98 passed, 1 skipped`；洛雪 `13 passed, 170 deselected`。更广范围回归（`-k "cover or playlist or public or lx or chart or diag or fnlog or env_snapshot"`）为 `454 passed, 17 skipped, 5 failed`，这 5 项在未改动的基线副本上同样失败，属本机既有环境问题（含 `AF_UNIX path too long` 与安装可靠性用例），非本任务引入。

### 8.3 交付核对

- [x] R1–R3 均映射到步骤、验收与验证。
- [x] 新测试在实现前全部失败，实现后全部通过。
- [x] 无临时调试输出、未使用导入与额外依赖。
- [x] 并行会话的 12 个改动文件未被触碰、未进入提交。
- [x] `REQUIREMENTS.md` 只在本地更新，不提交。

## 9. 交给执行者的指令

```executor-handshake
你是本规约的执行者。不要依赖规划者的聊天历史、内部推理或其他技能文件。
开始前完整读取九章及适用的项目约束，确认用户已授权执行且规约状态为 READY；否则报告缺口，不开始编码。
先按第 1、6、8 章核对仓库、文件内容摘要、唯一代码锚点、已有改动和验证前置条件。仅行号移动且相关锚点及语义完全一致时，可记录偏移继续。
使用当前可用的 Plan/TODO 工具，严格按 Step 5 的依赖顺序逐项修改。只改第 5、6 章列明的文件和逻辑，使用环境要求的原生补丁工具，保留用户已有改动。
每完成一部分，运行第 8 章为该步骤指定的静态检查和其他验证。明确允许的中间状态及预期失败按规约处理；其他失败立即停止受影响的后续步骤。
实际代码、接口或依赖与规约实质不符，或规约缺少必须的实现决策时，禁止自由发挥、强行覆写或自行重新设计。按第 6 章格式报告，并保留现场。
在指定进度载体或当前对话记录已完成步骤、实际变更、命令与退出码、当前摘要和下一步。续做时核对记录与差异，不把已完成步骤的改动误认为初始基线漂移。
完成后逐条核验第 7、8 章并报告通过、失败和未验证项。不得以完成编码代替验收，不执行未经用户授权的提交、推送、部署或外部写操作。
```
