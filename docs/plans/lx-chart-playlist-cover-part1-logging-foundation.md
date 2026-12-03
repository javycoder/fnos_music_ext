# 分册一：封面诊断日志基础（proxy/app.py 与 proxy/fnlog.py）

> 本分册是总规约 `lx-chart-playlist-cover-execution-spec.md` 的第 1 部分，必须先实施；其余分册的诊断调用依赖这里的函数定义。九章结构与总规约一致，本章只覆盖本分册范围。

## 1. 任务背景与当前状态

### 1.1 任务与执行入口

- 状态：READY。
- 核心目标：R3。让"封面取图卡住"能从日志判定具体阶段与失败原因。
- 不在范围：不改取图行为本身，不改代理设置，不改超时值。
- 授权：已获实施授权。
- 依赖：无前置分册。

### 1.2 工作区与内容基线

仓库 `/Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext`，分支 `dev`，基线 HEAD `661977d`。

| 文件 | 改动前 SHA-256 | 改动后 SHA-256 |
| --- | --- | --- |
| `proxy/app.py` | `49f6b7dec60ad73240484e7d195b6e035a887f8ad31b04148317f19332aac72d` | `de70003a60920b3cb8ea7d0d7906d9da6fa4b97ab44fec2d720cd762a18fd05f`（含分册四） |
| `proxy/fnlog.py` | `b3759f7000f77a49e43ff8096d2dcf25400e2772db691afc6a72cd917a945022` | `4452259d3a97929eebf6626f973ccbbc39dc797375b9266e188bfc37e81fd96d` |

### 1.3 当前流程与证据

```text
_fetch_cover_bytes_async(url)
  → 非 http 地址：直接 return None（无记录）
  → httpx 请求（timeout 8s，默认 trust_env=True）
  → 非 200 / 空 / 超大 / 非图片：return None（无记录）
  → 异常：logger.debug 记异常类型（不进日志文件）
```

证据：E5、E6、E8（见总规约 1.3）。

## 2. 问题原因

- 现象：封面请求耗时落在 5.1/8.1/13.2/16.2 秒，但日志无法说明卡在哪一步（E4、E5）。
- 原因：所有失败出口只有 DEBUG 级或完全静默；环境快照缺少出网代理、证书覆盖与 IPv6 信息（E6）。
- 影响：无法区分 DNS 失败、建连慢、TLS 慢、首字节慢、走代理、源站拒绝，只能推测。
- 修复后：每个失败出口一条限频诊断，含主机、原因、状态码、总耗时、网络阶段与地址类型。

## 3. 方案与选择理由

**方案概述**：新增一组诊断辅助函数（限频、主机提取、异常链、阶段追踪）并改造取图函数，使每个失败出口都留下可定位的记录。阶段耗时不靠计时插入，而用 httpx 官方 `trace` 扩展，避免改第三方代码。

| 决策 | 做法 | 依据 |
| --- | --- | --- |
| D5 | httpx 官方 `extensions={"trace": ...}` | E8 实测可给出 `connection.connect_tcp`、`connection.start_tls`、`http11.receive_response_headers` 事件 |
| D6 | 只记主机名 | `REQUIREMENTS.md`：签名 URL 不进日志 |
| D7 | 失败按主机 60 秒限频，其他诊断默认 600 秒 | 避免刷屏，同时保证一次请求周期内能看到 |

排除：手动在网络层插入计时点（要改 httpx 或包装 transport，侵入性大）；用 DEBUG 日志（生产不落文件）。

## 4. 架构、接口与必须保持的行为

| 符号 | 变更 | 签名 | 语义 |
| --- | --- | --- | --- |
| `_diag_due(bucket, interval_s=None) -> bool` | 新增 | 见代码 | 同桶限频，默认 600 秒 |
| `_cover_host(url) -> str` | 新增 | 见代码 | 主机名或空串 |
| `_exc_chain(exc) -> str` | 新增 | 见代码 | 异常类型链，最多 4 层 |
| `_CoverTrace` | 新增 | `__call__(name, info)`、`summary()` | 阶段耗时与地址类型 |
| `_diag_cover_fetch_failure(url, reason, ms, status=0, exc=None, trace="")` | 新增 | 见代码 | 写 `cover_fetch_fail` |
| `_fetch_cover_bytes_async(url)` | 修改 | 不变 | 每个失败出口写诊断 |

不变量：I3（不含完整地址）。`_CoverTrace` 只在诊断中使用，失败不影响取图结果。

## 5. 具体实施步骤

### Step 5.1：`proxy/app.py` 新增诊断辅助并改造取图函数

- 状态：已完成。
- 对应：R3、D5、D6、D7、I3。
- 前置：无。
- 文件：`proxy/app.py`。
- 锚点：原第 2346–2375 行，`_COVER_FETCH_ASYNC_TRANSPORT` 定义与其后的 `_fetch_cover_bytes_async`，`_fetch_cover_bytes_async` 结尾紧跟 `_COVER_DISK_DIR = "covers"`。
- 改动前：

```python
_COVER_FETCH_ASYNC_TRANSPORT: "httpx.AsyncBaseTransport | None" = None


async def _fetch_cover_bytes_async(url: str) -> "tuple[bytes, str] | None":
    """异步下载封面图字节（代理直出用，issue #48）。失败/非图片一律 None。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    if _KW_TEXT_COVER_HOST in url:
        return None
    try:
        kwargs: dict = {"timeout": 8.0, "follow_redirects": True}
        if _COVER_FETCH_ASYNC_TRANSPORT is not None:
            kwargs["transport"] = _COVER_FETCH_ASYNC_TRANSPORT
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        data = r.content or b""
        if not data or len(data) > _COVER_FETCH_MAX_BYTES:
            return None
        mime = _sniff_image_mime(data)
        if not mime:
            return None
        return data, mime
    except Exception as e:
        logger.debug("cover proxy fetch failed for %s: %s", url, type(e).__name__)
        return None
```

- 改动后：完整代码见同目录 `lx-chart-playlist-cover-part1-logging-foundation.md` 附录 A；要点为新增 `_DIAG_RATE`、`_DIAG_RATE_S`、`_DIAG_RATE_MAX`、`_COVER_FETCH_DIAG_INTERVAL_S`、`_COVER_FETCH_SLOW_MS` 常量，新增 `_diag_due`、`_cover_host`、`_exc_chain`、`_CoverTrace`、`_diag_cover_fetch_failure`，并在 `_fetch_cover_bytes_async` 的每个失败出口调用诊断，请求时传 `extensions={"trace": trace}`。
- 导入项：无新增（`time`、`urlsplit`、`httpx` 已导入）。
- 保持不变：超时 8.0 秒、UA、`follow_redirects`、`_COVER_FETCH_MAX_BYTES` 判断顺序、`_KW_TEXT_COVER_HOST` 跳过。
- 检查：V1、V4、V5。
- 中间状态：本步可独立编译；此时诊断函数已存在，但尚无调用方。
- 停止条件：锚点不匹配、`_KW_TEXT_COVER_HOST` 定义位置变化。
- 完成证据：已实施，`py_compile` 通过。

### Step 5.2：`proxy/app.py` 慢取图诊断

- 状态：已完成。
- 锚点：`_online_cover_delivery` 中 `resp = await _proxied_cover_response(cover)` 与其后 `if resp is not None and guid:` 分支。
- 改动：成功且耗时 ≥1500ms 时，按主机 10 分钟限频写 `cover_fetch_slow`。
- 保持不变：302 模式分支、`_cover_guid_url_persist` 调用时机。
- 检查：V1。

### Step 5.3：`proxy/app.py` 占位图诊断限频

- 状态：已完成（与分册四 Step 5.2 同一处改动，此处只说明日志部分）。
- 锚点：`_playlist_cover_response` 结尾的 `if guid not in _COVER_UNRESOLVED_SEEN:` 到 `return _placeholder_cover_response(guid)`。
- 改动前：每 guid 进程内只记一次，字段只有 `candidates`。
- 改动后：改为 `_diag_due(f"playlist_cover_placeholder:{guid}")`，字段为 `guid`、`candidates`、`own_cover`、`tracks`、`ms`。
- 说明：`_COVER_UNRESOLVED_SEEN` 仍被 `static_cover` 的另一处使用，不删除。
- 检查：V2。

### Step 5.4：`proxy/fnlog.py` 环境快照补充

- 状态：已完成。
- 锚点：导入区 `import socket` / `import stat` 之间；`env_snapshot_lines` 中 `lines.append(f"[env] addrs=...")` 之后。
- 改动：新增 `import shutil`；新增 `_PROXY_ENV_NAMES`、`_CA_OVERRIDE_KEYS`、`_outbound_proxy_names`、`_ca_override_names`、`_ipv6_global_count`；快照追加三行。
- 保持不变：`[env] context=`、`os=`、`hostname=`、`addrs=`、宿主专属行的顺序与内容。
- 检查：V6。

## 6. 修改范围与停止条件

- 可修改：`proxy/app.py`（第 5.1–5.3 步）、`proxy/fnlog.py`。
- 只读：httpx、httpcore 依赖源码；`_COVER_UNRESOLVED_SEEN` 的其他使用点。
- 禁止：改 `timeout`、UA、`trust_env`；改日志格式中已有字段名。
- 停止：`_COVER_FETCH_ASYNC_TRANSPORT` 不再是取图函数的直接前一行；`env_snapshot_lines` 的 `addrs` 行不存在。

## 7. 验收标准与边界情况

| 编号 | 输入 | 预期 | 验证 |
| --- | --- | --- | --- |
| A5 | 取图返回 403 | `cover_fetch_fail host=... reason=http_status status=403` | V4 |
| A6 | 取图抛 `ReadTimeout` | `reason=exception exc=ReadTimeout net=unreached`（模拟传输不产生阶段事件） | V4、V5 |
| A8 | 设置 `HTTPS_PROXY` 与 `SSL_CERT_FILE` | 快照出现变量名，不出现值 | V6 |

边界：同一主机 60 秒内多次失败只记一条；非 http 地址记 `reason=non_http_url` 且不发起请求；`_KW_TEXT_COVER_HOST` 命中时静默跳过（既有行为）。

## 8. 测试与交付检查

- 测试文件：`proxy/tests/test_cover_proxy_stream.py`（`cover_env` 夹具增加 `_DIAG_RATE` 清空）、`proxy/tests/test_fnlog.py`。

```sh
cd /Users/javywang/Desktop/project/python/fn_music_ext/fnos_music_ext
.venv/bin/python -m py_compile proxy/app.py proxy/fnlog.py
.venv/bin/python -m pytest proxy/tests/test_cover_proxy_stream.py proxy/tests/test_fnlog.py -q -p no:cacheprovider
```

实测：通过（含 `test_cover_fetch_fail_diag_records_status_without_url`、`test_cover_fetch_fail_diag_includes_exception_chain`、`test_cover_fetch_fail_diag_carries_network_stages`、`test_env_snapshot_reports_outbound_proxy_and_ca_names_only`）。

已知局限（如实记录）：httpx 的 `MockTransport` 在建连超时后仍会触发 `connect_tcp.complete`，因此模拟环境下地址类型可能显示为 `ipv4` 而非 `unreached`；真实网络下建连失败不会触发完成事件，会正确显示 `unreached`。

## 9. 交给执行者的指令

见总规约末尾 `executor-handshake` 块，本分册不重复。

## 附录 A：Step 5.1 完整改动代码

以下为 `proxy/app.py` 中替换原第 2346–2375 行的完整内容（含分册四会引用的 `_diag_due`）：

```python
# 取图诊断限频：同一个“桶”在间隔内只写一条 [diag] 日志，默认 10 分钟；取图失败按
# 图片主机 60 秒一条。日志只记主机名、原因、耗时与状态码，不记完整封面地址
# （封面地址常带签名参数）。
_DIAG_RATE: dict[str, float] = {}
_DIAG_RATE_S = 600.0
_DIAG_RATE_MAX = 4096
_COVER_FETCH_DIAG_INTERVAL_S = 60.0
# 单张封面直出耗时达到这个毫秒数就记一条“取图慢”诊断。
_COVER_FETCH_SLOW_MS = 1500


def _diag_due(bucket: str, interval_s: float | None = None) -> bool:
    """限频判断：同一桶距上次记录不足 interval_s 秒返回 False，否则记下时间并返回 True。"""
    now = time.monotonic()
    last = _DIAG_RATE.get(bucket)
    if last is not None and now - last < (_DIAG_RATE_S if interval_s is None else interval_s):
        return False
    if len(_DIAG_RATE) >= _DIAG_RATE_MAX:
        _DIAG_RATE.clear()
    _DIAG_RATE[bucket] = now
    return True


def _cover_host(url: str) -> str:
    """封面地址里的主机名（不含路径与查询串），供诊断日志使用。"""
    try:
        return (urlsplit(str(url or "")).hostname or "")[:80]
    except ValueError:
        return ""


def _exc_chain(exc: BaseException) -> str:
    """异常链上的类型名（外层>内层，最多 4 个），不输出异常文本。"""
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(names) < 4:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    return ">".join(names)


class _CoverTrace:
    """记录一次取图各阶段的耗时（httpx 官方 trace 扩展，不修改任何库代码）。

    关注三个阶段的完整事件名：connection.connect_tcp.started 是建连，
    connection.start_tls.started 是 TLS 握手，http11.receive_response_headers.started
    是等待源站首字节。另外记下实际连到的地址族（ipv4/ipv6/代理），用来判断是否
    走了 IPv6 或系统代理。"""

    # 事件名 → 诊断里用的短名
    STAGES = {
        "connection.connect_tcp.started": "tcp",
        "connection.start_tls.started": "tls",
        "http11.receive_response_headers.started": "ttfb",
    }

    def __init__(self):
        self.started = time.monotonic()
        self.marks: list[tuple[str, float]] = []
        self.addr = ""
        self._pending_addr = ""

    async def __call__(self, name: str, info: dict) -> None:
        # 建连完成才认定地址族：没连上（DNS 失败、建连超时）时地址不可信。
        if name == "connection.connect_tcp.complete":
            self.addr = self._pending_addr
            return
        stage = self.STAGES.get(name)
        if stage is None:
            return
        if stage == "tcp":
            # 走系统代理时这里连的是代理地址（通常是本机回环地址），据此标记走了代理。
            host = str((info or {}).get("host") or "")
            port = (info or {}).get("port")
            if host in ("127.0.0.1", "localhost", "::1") and port:
                self._pending_addr = "proxy"
            elif ":" in host:
                self._pending_addr = "ipv6"
            else:
                self._pending_addr = "ipv4"
        self.marks.append((stage, time.monotonic()))

    def summary(self) -> str:
        """各阶段耗时及地址族，例如 ipv4 tcp=1200 ttfb=2000。

        地址族为空表示没有建立连接（DNS 失败或建连超时），记为 unreached。"""
        spent: list[str] = []
        last = self.started
        for stage, at in self.marks:
            spent.append(f"{stage}={round((at - last) * 1000)}")
            last = at
        return " ".join([self.addr or "unreached", *spent])


def _diag_cover_fetch_failure(url: str, reason: str, ms: int, status: int = 0,
                              exc: BaseException | None = None, trace: str = "") -> None:
    """记录一次取图失败：主机、原因、耗时与状态码；同一图片主机 60 秒内只记一条。"""
    host = _cover_host(url)
    if not _diag_due(f"cover_fetch:{host}", _COVER_FETCH_DIAG_INTERVAL_S):
        return
    fields: dict = {"host": host or "-", "reason": reason, "ms": ms}
    if status:
        fields["status"] = status
    if exc is not None:
        fields["exc"] = _exc_chain(exc)
    if trace:
        fields["net"] = trace
    fn_diag(logger, "cover_fetch_fail", **fields)


_COVER_FETCH_ASYNC_TRANSPORT: "httpx.AsyncBaseTransport | None" = None


async def _fetch_cover_bytes_async(url: str) -> "tuple[bytes, str] | None":
    """异步下载封面图字节（代理直出用，issue #48）。失败/非图片一律 None。

    每个失败出口都写 cover_fetch_fail 诊断（主机名 + 原因 + 耗时 + 网络阶段），
    用来区分 DNS 或建连失败、TLS 握手失败、等待源站首字节超时、源站拒绝
    （403 等）、空响应与拿到非图片内容。"""
    started = time.monotonic()
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        _diag_cover_fetch_failure(url, "non_http_url", 0)
        return None
    if _KW_TEXT_COVER_HOST in url:
        return None
    trace = _CoverTrace()
    try:
        kwargs: dict = {"timeout": 8.0, "follow_redirects": True}
        if _COVER_FETCH_ASYNC_TRANSPORT is not None:
            kwargs["transport"] = _COVER_FETCH_ASYNC_TRANSPORT
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"},
                                 extensions={"trace": trace})
        ms = int((time.monotonic() - started) * 1000)
        if r.status_code != 200:
            _diag_cover_fetch_failure(url, "http_status", ms, status=r.status_code, trace=trace.summary())
            return None
        data = r.content or b""
        if not data:
            _diag_cover_fetch_failure(url, "empty_body", ms, trace=trace.summary())
            return None
        if len(data) > _COVER_FETCH_MAX_BYTES:
            _diag_cover_fetch_failure(url, "oversize", ms)
            return None
        mime = _sniff_image_mime(data)
        if not mime:
            _diag_cover_fetch_failure(url, "non_image", ms, trace=trace.summary())
            return None
        return data, mime
    except Exception as e:
        # 诊断：只记异常类型链（如 ReadTimeout>ReadError），不记可能带签名参数的地址。
        logger.debug("cover proxy fetch failed for %s: %s", url, type(e).__name__)
        _diag_cover_fetch_failure(url, "exception", int((time.monotonic() - started) * 1000),
                                  exc=e, trace=trace.summary())
        return None
```

本地实测的阶段输出样例（`http://imge.kugou.com/...` 与不可达地址）：

```text
直连成功    net=ipv4 tcp=19 ttfb=4
走代理成功  net=proxy tcp=5 ttfb=1
HTTPS 成功  net=ipv4 tcp=2 tls=2 ttfb=62
DNS 失败    net=unreached tcp=5
```
