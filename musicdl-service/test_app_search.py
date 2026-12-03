"""musicdl-service /search 端点的超时与容错行为测试。

宿主环境未安装 musicdl 包（服务跑在 Docker 里），此处用 stub 顶替，
并通过 monkeypatch 替换单源搜索函数来模拟快源/慢源/熔断源。
"""
import asyncio
import shutil
import subprocess
import sys
import time
import types
import threading
import importlib.util
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent

# 会话收尾信号：让假慢源线程立即结束，避免 30 秒睡眠拖住解释器退出
_RELEASE_SLOW_SOURCES = threading.Event()
_MOCK_THREADS = []


def _interruptible_sleep(seconds: float) -> None:
    _RELEASE_SLOW_SOURCES.wait(seconds)


@pytest.fixture(scope="module", autouse=True)
def _release_slow_source_threads():
    yield
    _RELEASE_SLOW_SOURCES.set()


@pytest.fixture(autouse=True)
def _pin_legacy_search_engine(monkeypatch):
    """本文件的既有用例都在验证自实现聚合（旧版引擎）的行为。

    宿主机没有 /repo/.env，缺键时按新默认会解析成新版官方聚合；这里显式
    钉住实验开关为 false，保证这些用例始终走 LEGACY_ENGINE。新版引擎的
    专项用例在自己的测试里改回 true。
    """
    monkeypatch.setenv("FNMUSIC_MUSICDL_OFFICIAL_SEARCH", "false")

# 在导入 app 之前 stub 掉 musicdl 包（宿主环境未安装，服务跑在 Docker 里）
_musicdl_stub = types.ModuleType("musicdl")
_musicdl_stub.MusicClient = object
_musicdl_stub.musicdl = _musicdl_stub  # app.py: from musicdl import musicdl
sys.modules.setdefault("musicdl", _musicdl_stub)

# 以独立模块名加载 app，避免与 proxy/app.py 在同一 pytest 会话中的 `import app` 冲突
sys.path.insert(0, str(_HERE))
from hardening import AdaptiveTimeout, SourceBreaker, SourceBulkhead, SingleFlight
import search_core  # noqa: E402
sys.path.pop(0)

_spec = importlib.util.spec_from_file_location("musicdl_service_app", _HERE / "app.py")
app_module = importlib.util.module_from_spec(_spec)
sys.modules["musicdl_service_app"] = app_module
_spec.loader.exec_module(app_module)

from fastapi.testclient import TestClient  # noqa: E402


class _FakeSong:
    def __init__(self, sid: int, source: str):
        self.identifier = str(sid)
        self.source = source
        self.song_name = f"Song {sid}"
        self.singers = "Artist"
        self.album = "Album"
        self.duration_s = 200
        self.ext = "mp3"
        self.file_size_bytes = 4096
        self.cover_url = ""
        self.download_url = f"http://example.com/{sid}.mp3"
        self.default_download_headers = {}
        self.lyric = ""


def _search_playable(source, keyword, fetch_size, limit, song_id=None, deadline=None, progress=None):
    entries = []
    def emit(entry):
        entries.append(entry)
        if progress:
            progress.append(entry)
    result = search_core.run_search_task(dict(source=source, keyword=keyword,
        fetch_size=fetch_size, limit=limit, song_id=song_id,
        budget_s=(deadline - time.monotonic()) if deadline else 30), emit)
    if progress:
        progress.partial = result["partial"]
    return entries


class _MockWorker:
    """Explicit test-only boundary; real process lifecycle is tested separately."""
    ready = True
    def alive(self):
        return True
    async def wait_ready(self, timeout):
        pass
    async def execute(self, payload, on_entry, deadline):
        loop = asyncio.get_running_loop()
        entries = []
        active = True
        # 与真实 worker 一致：记录最后进入的阶段，供父进程在任务结束后读取
        self.last_stage = ""
        def emit(entry):
            if active:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(on_entry, entry)
                    entries.append(entry)
        try:
            future = loop.create_future()
            def finish(value, error):
                if not future.done():
                    if error is not None:
                        future.set_exception(error)
                    else:
                        future.set_result(value)
            def execute():
                try:
                    value = search_core.run_search_task(
                        payload, emit, on_stage=lambda stage: setattr(self, "last_stage", stage))
                except BaseException as error:
                    if active and not loop.is_closed():
                        loop.call_soon_threadsafe(finish, None, error)
                else:
                    if active and not loop.is_closed():
                        loop.call_soon_threadsafe(finish, value, None)
            thread = threading.Thread(target=execute, daemon=True)
            _MOCK_THREADS.append(thread)
            thread.start()
            result = await future
            await asyncio.sleep(0)
            return dict(result, entries=entries)
        finally:
            active = False
    async def terminate(self, grace_s):
        pass


async def _mock_spawn(source, **kwargs):
    return _MockWorker()


@pytest.fixture()
def clean_state(monkeypatch):
    """每个测试重置全局状态，并使用较短的测试配置。"""
    app_module._SONG_CACHE.clear()
    app_module.SEARCH_CACHE.clear()
    _RELEASE_SLOW_SOURCES.clear()
    workers = SourceBulkhead(app_module.SOURCE_NAMES.values(), spawn=_mock_spawn)
    monkeypatch.setattr(app_module, "SOURCE_WORKERS", workers)
    monkeypatch.setattr(app_module, "SINGLE_FLIGHT", SingleFlight())
    monkeypatch.setattr(search_core, "probe_playable_sync", lambda url, headers: True)
    monkeypatch.setitem(app_module.CONF, "search_timeout", 4.0)
    monkeypatch.setitem(app_module.CONF, "adaptive_min_timeout", 1.0)
    monkeypatch.setitem(app_module.CONF, "concurrency", 3)
    monkeypatch.setitem(app_module.CONF, "slow_degrade_s", 2.0)
    app_module.SOURCE_BREAKER = SourceBreaker(
        failure_threshold=app_module.CONF["breaker_threshold"],
        cooldown=app_module.CONF["breaker_cooldown"],
        slow_threshold_s=app_module.CONF["slow_degrade_s"],
    )
    app_module.ADAPTIVE = AdaptiveTimeout(
        base_timeout=app_module.CONF["search_timeout"],
        min_timeout=app_module.CONF["adaptive_min_timeout"],
        slow_latency=app_module.CONF["slow_degrade_s"],
    )
    yield
    _RELEASE_SLOW_SOURCES.set()
    for thread in _MOCK_THREADS:
        thread.join(2)
    _MOCK_THREADS.clear()
    workers.shutdown(wait=True)


def _fake_search_factory(calls: dict, plan: dict):
    def _fake(source: str, keyword: str, limit: int) -> list:
        calls.setdefault(source, 0)
        calls[source] += 1
        cfg = plan.get(source)
        if cfg is None:
            return []
        if cfg.get("sleep"):
            _interruptible_sleep(cfg["sleep"])
        short = app_module._source_short(source)
        return [_FakeSong(cfg["start"] + i, source) for i in range(cfg.get("count", 0))]

    return _fake


def test_normalize_startup_sources():
    """MUSICDL_SOURCES 白名单启动归一：短名→注册全名、未知丢弃（回退默认）。"""
    registered = {"KuwoMusicClient": 1, "BilibiliMusicClient": 2, "MiguMusicClient": 3}
    norm = app_module._normalize_startup_sources
    assert norm(["kuwo", "bilibili", "kuwo"], registered) == ["KuwoMusicClient", "BilibiliMusicClient"]
    assert norm(["KuwoMusicClient", "migu"], registered) == ["KuwoMusicClient", "MiguMusicClient"]
    assert norm(["nope"], registered) == ["KuwoMusicClient", "MiguMusicClient"]
    assert norm([], registered) == ["KuwoMusicClient", "MiguMusicClient"]


def test_slow_source_is_not_dropped_when_others_answered(clean_state, monkeypatch):
    """issue #116：任一源先出结果后，其他站点仍按各自预算跑完，结果累加。

    修复前一旦已有结果就把整体截止压到 slow_grace_s（默认 2 秒），而单站一页
    要约 4 秒，于是勾选多站点只剩最快那一站的约 10 首。
    """
    calls: dict = {}
    monkeypatch.setattr(
        search_core,
        "search_one_source",
        _fake_search_factory(
            calls,
            {
                "KuwoMusicClient": {"count": 10, "start": 1},
                "MiguMusicClient": {"count": 10, "start": 100, "sleep": 1.5},
            },
        ),
    )

    with TestClient(app_module.app) as client:
        t0 = time.monotonic()
        resp = client.get("/search", params={"keyword": "hello", "limit": 10})
        elapsed = time.monotonic() - t0

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    ids = [item["id"] for item in data["items"]]
    # 两个站点的首屏都要在：按站累加，而不是被提前返回砍成一份
    assert len(ids) == 20
    assert sum(1 for i in ids if i.startswith("kuwo:")) == 10
    assert sum(1 for i in ids if i.startswith("migu:")) == 10
    assert data["errors"] == {}
    # 慢源确实跑完了（没有被 fast return / slow grace 提前砍掉）
    assert elapsed >= 1.5
    assert calls["KuwoMusicClient"] == 1
    assert calls["MiguMusicClient"] == 1


def test_source_stalled_beyond_deadline_is_skipped_not_failed(clean_state, monkeypatch):
    """超出整体截止的源只记 skipped：已确认的歌保留，且不计熔断/不压自适应超时。"""
    monkeypatch.setattr(
        search_core,
        "search_one_source",
        _fake_search_factory(
            {},
            {
                "KuwoMusicClient": {"count": 2, "start": 1},
                "MiguMusicClient": {"count": 5, "start": 100, "sleep": 30},
            },
        ),
    )
    monkeypatch.setitem(app_module.CONF, "search_timeout", 1.0)
    monkeypatch.setattr(app_module.ADAPTIVE, "timeout_for", lambda source: 6.0)

    with TestClient(app_module.app) as client:
        t0 = time.monotonic()
        resp = client.get("/search", params={"keyword": "grace", "limit": 5})
        elapsed = time.monotonic() - t0
        search_health = client.get("/healthz").json()["search"]

    assert resp.status_code == 200
    data = resp.json()
    ids = [item["id"] for item in data["items"]]
    assert sum(1 for i in ids if i.startswith("kuwo:")) == 2
    assert "MiguMusicClient" in data["errors"]
    assert "skipped (deadline)" in data["errors"]["MiguMusicClient"]
    assert search_health["state"] == "degraded"
    assert search_health["sources"]["migu"]["state"] == "overall_deadline"
    assert search_health["sources"]["kuwo"]["state"] == "ok"
    assert app_module.SOURCE_WORKERS.stats()["sources"]["MiguMusicClient"]["crashed"] == 0
    # 整体截止本身不算该源故障
    assert app_module.SOURCE_BREAKER._failures.get("MiguMusicClient", 0) == 0
    assert "MiguMusicClient" not in app_module.ADAPTIVE.stats()
    # 只是等满整体截止（4 秒地板），不是等慢源的 30 秒
    assert elapsed < 8


def test_open_breaker_source_is_skipped(clean_state, monkeypatch):
    """熔断中的源不再发起搜索，直接以 breaker open 错误返回。"""
    for _ in range(app_module.CONF["breaker_threshold"]):
        app_module.SOURCE_BREAKER.record_failure("KuwoMusicClient")
    assert app_module.SOURCE_BREAKER.is_open("KuwoMusicClient")

    calls: dict = {}
    monkeypatch.setattr(
        search_core,
        "search_one_source",
        _fake_search_factory(calls, {"MiguMusicClient": {"count": 2, "start": 1}}),
    )

    with TestClient(app_module.app) as client:
        resp = client.get("/search", params={"keyword": "breaker", "limit": 5})

    assert resp.status_code == 200
    data = resp.json()
    assert "KuwoMusicClient" not in calls
    assert data["errors"].get("KuwoMusicClient") == "circuit breaker open"
    assert len(data["items"]) == 2
    assert all(item["id"].startswith("migu:") for item in data["items"])


def test_timeout_shrinks_adaptively_after_failures(clean_state, monkeypatch):
    """源自身预算耗尽才收紧自适应超时（整体截止不计为源故障）。"""
    calls: dict = {}

    def _always_slow(source: str, keyword: str, limit: int) -> list:
        calls.setdefault(source, 0)
        calls[source] += 1
        _interruptible_sleep(30)
        return []

    monkeypatch.setattr(search_core, "search_one_source", _always_slow)
    # 单源预算 0.5s 远小于整体截止 4s：保证是源自己的超时先触发而不是被整体取消
    monkeypatch.setattr(app_module, "ADAPTIVE", AdaptiveTimeout(0.5, 0.3))

    base = app_module.ADAPTIVE.timeout_for("MiguMusicClient")
    with TestClient(app_module.app) as client:
        resp = client.get("/search", params={"keyword": "slow", "limit": 5})
    assert resp.status_code == 200
    after = app_module.ADAPTIVE.timeout_for("MiguMusicClient")
    assert after < base
    assert after >= 0.3
    assert calls["MiguMusicClient"] == 1


def test_healthz_reports_breaker_and_adaptive_state(clean_state):
    with TestClient(app_module.app) as client:
        resp = client.get("/healthz")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert "breaker_open" in data
    assert "adaptive_timeouts" in data


class _StatsPool:
    """只提供 stats() 的坑位池替身：/healthz 的搜索摘要只读这一处。"""

    def __init__(self, sources):
        self._sources = sources

    def stats(self):
        return {"sources": self._sources, "totals": {}}


def _healthz_payload(monkeypatch, pool=None):
    """不经过 lifespan 直接请求 /healthz；pool 为 None 时沿用当前坑位池。"""
    if pool is not None:
        monkeypatch.setattr(app_module, "SOURCE_WORKERS", pool)
    return TestClient(app_module.app).get("/healthz").json()


def test_healthz_search_health_reports_last_outcome_per_source(clean_state, monkeypatch):
    """#157：/healthz 要能看出每个平台最近一次搜索的结局，ok 仍恒为 True。"""
    monkeypatch.setitem(app_module.CONF, "sources", ["KuwoMusicClient", "MiguMusicClient"])
    pool = _StatsPool({"KuwoMusicClient": {
        "admitted": 1, "ok": 1, "startup_timeouts": 0, "timeouts": 0, "last_error": "",
        "last_count": 3, "last_finished_at": time.time(), "last_duration_ms": 1200,
        "last_stage": "probe", "last_reason": "complete",
        "last_diag": {"sdk_items": 10, "candidates": 6, "confirmed": 3,
                      "search_ms": 800, "probe_ms": 400}}})
    data = _healthz_payload(monkeypatch, pool)
    assert data["ok"] is True
    search = data["search"]
    assert search["engine"] == "legacy"
    assert search["state"] == "ok"
    assert search["sources"]["kuwo"]["state"] == "ok"
    assert search["sources"]["kuwo"]["last_count"] == 3
    assert search["sources"]["kuwo"]["last_stage"] == "probe"
    assert search["sources"]["kuwo"]["adaptive_timeout_s"] == 4.0
    assert search["sources"]["migu"]["state"] == "idle"


@pytest.mark.parametrize("outcome, state, detail, overall", [
    ({"last_error": "timeout"}, "timeout", "", "degraded"),
    ({"last_error": "startup_timeout"}, "startup_timeout", "", "degraded"),
    ({"last_error": "worker_failed"}, "error", "", "degraded"),
    ({"last_error": "task_failed"}, "error", "", "degraded"),
    ({"last_error": "", "last_count": 0, "last_diag": {"sdk_items": 0}},
     "empty", "library_empty", "empty"),
    ({"last_error": "", "last_count": 0, "last_diag": {"sdk_items": 4, "candidates": 0}},
     "empty", "filtered", "empty"),
    ({"last_error": "", "last_count": 0,
      "last_diag": {"sdk_items": 4, "candidates": 4, "confirmed": 0}},
     "empty", "probe_failed", "empty"),
])
def test_healthz_search_health_maps_every_outcome(clean_state, monkeypatch, outcome, state, detail, overall):
    """坑位的最近一次结论映射为受控状态；空结果要能说出卡在哪一步。"""
    monkeypatch.setitem(app_module.CONF, "sources", ["KuwoMusicClient"])
    slot = {"admitted": 1, "last_finished_at": time.time(), "last_count": None, "last_diag": {}}
    slot.update(outcome)
    search = _healthz_payload(monkeypatch, _StatsPool({"KuwoMusicClient": slot}))["search"]
    got = search["sources"]["kuwo"]
    assert got["state"] == state
    assert got.get("detail", "") == detail
    assert search["state"] == overall


def test_healthz_search_health_reports_open_breaker(clean_state, monkeypatch):
    """熔断打开优先于最近一次结论：此时搜索直接跳过这个平台。"""
    monkeypatch.setitem(app_module.CONF, "sources", ["KuwoMusicClient"])
    for _ in range(app_module.CONF["breaker_threshold"]):
        app_module.SOURCE_BREAKER.record_failure("KuwoMusicClient")
    slot = {"admitted": 1, "last_finished_at": time.time(), "last_error": "", "last_count": 5}
    search = _healthz_payload(monkeypatch, _StatsPool({"KuwoMusicClient": slot}))["search"]
    assert search["sources"]["kuwo"]["state"] == "breaker_open"
    assert search["state"] == "degraded"


def test_healthz_search_health_official_engine_reads_per_source_counts(clean_state, monkeypatch):
    """官方聚合只有一个坑位：按平台计数取自最近一次的阶段诊断。"""
    _select_official(monkeypatch)
    monkeypatch.setitem(app_module.CONF, "sources", ["KuwoMusicClient", "MiguMusicClient"])
    pool = _StatsPool({"official": {
        "admitted": 1, "last_finished_at": time.time(), "last_error": "", "last_duration_ms": 900,
        "last_diag": {"search_ms": 900, "probe_ms": 0, "sources": {
            "KuwoMusicClient": {"sdk_items": 2, "confirmed": 2}}}}})
    monkeypatch.setattr(app_module, "OFFICIAL_WORKERS", pool)
    search = _healthz_payload(monkeypatch)["search"]
    assert search["engine"] == "official"
    assert search["state"] == "ok"
    assert search["sources"]["kuwo"]["state"] == "ok"
    assert search["sources"]["kuwo"]["last_count"] == 2
    assert search["sources"]["kuwo"]["adaptive_timeout_s"] is None
    assert search["sources"]["migu"]["state"] == "empty"
    assert search["sources"]["migu"]["detail"] == "library_empty"


def test_healthz_search_health_failure_never_breaks_liveness(clean_state, monkeypatch):
    """摘要出错只按未知处理，/healthz 仍然 200 且 ok 为 True。

    /healthz 的 workers 键也会读同一个坑位池，所以不能替换池本身，而是让
    摘要构建函数抛错，单独验证 _search_health 的兜底分支。
    """
    def _boom(official):
        raise RuntimeError("boom")

    monkeypatch.setattr(app_module, "_build_search_health", _boom)
    data = TestClient(app_module.app).get("/healthz").json()
    assert data["ok"] is True
    assert data["search"]["state"] == "unknown"
    assert data["search"]["sources"] == {}
    assert data["search"]["engine"] in ("legacy", "official")


def test_search_updates_search_health_from_real_task(clean_state, monkeypatch):
    """跑一次真实的聚合任务（线程替身 worker）后，摘要能读到条数与阶段。"""
    # plan 必须同时给 count 与 start：假工厂按 start + i 生成曲目序号
    monkeypatch.setattr(search_core, "search_one_source",
                        _fake_search_factory({}, {"MiguMusicClient": {"count": 2, "start": 1}}))
    with TestClient(app_module.app) as client:
        assert client.get("/search", params={"keyword": "k", "sources": "migu",
                                             "limit": 5}).status_code == 200
        search = client.get("/healthz").json()["search"]
    assert search["sources"]["migu"]["state"] == "ok"
    assert search["sources"]["migu"]["last_count"] == 2
    assert search["sources"]["migu"]["last_stage"] == "probe"
    assert search["sources"]["migu"]["last_age_s"] is not None


def test_search_filters_unplayable_and_trial_and_404(clean_state, monkeypatch):
    """过滤无效 download_url、试听标题标记以及探活 404 直链。"""
    s1 = _FakeSong(1, "KuwoMusicClient")
    s1.download_url = ""  # 无直链，应过滤

    s2 = _FakeSong(2, "KuwoMusicClient")
    s2.song_name = "晴天(试听版)"  # 试听标题，应过滤

    s3 = _FakeSong(3, "KuwoMusicClient")
    s3.download_url = "http://example.com/404/error.html"  # 错误页，应过滤

    s4 = _FakeSong(4, "KuwoMusicClient")
    s4.download_url = "http://example.com/dead.mp3"  # 探活返回 False，应过滤

    s5 = _FakeSong(5, "KuwoMusicClient")
    s5.download_url = "http://example.com/valid.mp3"  # 正常有效直链

    def _fake_search(source: str, keyword: str, limit: int) -> list:
        if source == "KuwoMusicClient":
            return [s1, s2, s3, s4, s5]
        return []

    def _fake_probe(url: str, headers: dict) -> bool:
        if "dead.mp3" in url:
            return False
        return True

    monkeypatch.setattr(search_core, "search_one_source", _fake_search)
    monkeypatch.setattr(search_core, "probe_playable_sync", _fake_probe)

    with TestClient(app_module.app) as client:
        resp = client.get("/search", params={"keyword": "晴天", "sources": "kuwo"})
    assert resp.status_code == 200
    rj = resp.json()
    assert rj["ok"] is True
    items = rj["items"]
    assert len(items) == 1
    assert items[0]["id"] == "kuwo:5"
    assert items[0]["download_url"] == "http://example.com/valid.mp3"


def test_search_playable_probes_parallel_and_keeps_library_order(clean_state, monkeypatch):
    """并行探活：凑够 limit 即停、结果保持库序，慢探活不再串行拖住 worker。"""
    songs = [_FakeSong(i, "KuwoMusicClient") for i in range(1, 9)]
    monkeypatch.setattr(search_core, "search_one_source", lambda source, keyword, limit: songs)

    def _fake_probe(url: str, headers: dict) -> bool:
        time.sleep(0.1)
        return int(url.rsplit("/", 1)[-1].split(".")[0]) % 2 == 0  # 偶数 id 有效

    monkeypatch.setattr(search_core, "probe_playable_sync", _fake_probe)

    started = time.monotonic()
    entries = _search_playable(
        "KuwoMusicClient", "k", 8, 3, None, time.monotonic() + 5, None)
    elapsed = time.monotonic() - started
    # 库序前 3 条有效直链：2、4、6；凑够后 7、8 不再影响输出
    assert len(entries) == 3
    assert all(int(e[0]["id"].split(":")[1]) % 2 == 0 for e in entries)
    # 串行逐首探测至少 6 次 × 0.1s = 0.6s；并行一轮 + 凑够即停应明显更快
    assert elapsed < 0.5


def test_search_playable_marks_partial_on_probe_deadline(clean_state, monkeypatch):
    """探活超出 deadline：标记 partial，已确认的结果照常交出。"""
    songs = [_FakeSong(i, "KuwoMusicClient") for i in range(1, 5)]
    monkeypatch.setattr(search_core, "search_one_source", lambda source, keyword, limit: songs)

    def _fake_probe(url: str, headers: dict) -> bool:
        if url.endswith("/1.mp3"):
            time.sleep(0.05)
            return True  # 第一首快速通过
        time.sleep(0.5)  # 其余都超过 deadline
        return True

    monkeypatch.setattr(search_core, "probe_playable_sync", _fake_probe)

    progress = app_module.SearchProgress(10, time.monotonic() + 1.0)
    entries = _search_playable(
        "KuwoMusicClient", "k", 4, 4, None, time.monotonic() + 0.25, progress)
    assert progress.partial is True
    assert [e[0]["id"] for e in entries] == ["kuwo:1"]
    assert [it["id"] for it, _, _ in progress.finish()] == ["kuwo:1"]


def test_search_playable_song_id_mode_filters_to_target(clean_state, monkeypatch):
    """song_id 模式（URL 过期重搜）只探目标曲目。"""
    songs = [_FakeSong(i, "KuwoMusicClient") for i in range(1, 5)]
    monkeypatch.setattr(search_core, "search_one_source", lambda source, keyword, limit: songs)
    monkeypatch.setattr(search_core, "probe_playable_sync", lambda url, headers: True)
    entries = _search_playable(
        "KuwoMusicClient", "k", 4, 1, "kuwo:3", None, None)
    assert [e[0]["id"] for e in entries] == ["kuwo:3"]



@pytest.mark.parametrize("canonical,alias", [
    ("HTQYYMusicClient", "htqyy"),
    ("FiveSingMusicClient", "FiVeSiNg"),
    ("MyFreeMP3MusicClient", "myfreemp3"),
    ("QQMusicClient", "qqmusicclient"),
])
def test_canonical_search_and_refresh_mapping(clean_state, monkeypatch, canonical, alias):
    monkeypatch.setitem(app_module.CONF, "sources", [canonical])
    mapping = app_module._source_mapping()
    monkeypatch.setattr(app_module, "SOURCE_NAMES", mapping)
    workers = SourceBulkhead(mapping.values(), spawn=_mock_spawn)
    monkeypatch.setattr(app_module, "SOURCE_WORKERS", workers)
    calls = []
    def fake(source, keyword, limit):
        calls.append(source)
        return [_FakeSong(7, source)]
    monkeypatch.setattr(search_core, "search_one_source", fake)
    try:
        with TestClient(app_module.app) as client:
            data = client.get("/search", params={"keyword": "test", "sources": f" {alias}, {canonical} "}).json()
            song_id = data["items"][0]["id"]
            assert song_id == f"{app_module._source_short(canonical)}:7"
            refreshed = asyncio.run(app_module._refresh_by_keyword(song_id))
            assert refreshed["item"]["id"] == song_id
            assert calls == [canonical, canonical]
            bad = client.get("/search", params={"keyword": "test", "sources": "invented"})
            assert bad.status_code == 400
    finally:
        workers.shutdown()


def test_registry_mapping_preserves_unconfigured_names(clean_state, monkeypatch):
    registry = types.ModuleType("musicdl.modules.sources")
    registry.MusicClientBuilder = types.SimpleNamespace(REGISTERED_MODULES={
        "HTQYYMusicClient": object, "FiveSingMusicClient": object,
        "MyFreeMP3MusicClient": object,
    })
    monkeypatch.setitem(sys.modules, "musicdl.modules.sources", registry)
    mapping = app_module._source_mapping()
    assert mapping["htqyy"] == "HTQYYMusicClient"
    assert mapping["fivesingmusicclient"] == "FiveSingMusicClient"
    assert mapping["myfreemp3"] == "MyFreeMP3MusicClient"



def test_worker_skips_probes_after_deadline(clean_state, monkeypatch):
    monkeypatch.setattr(search_core, "search_one_source", lambda *args: [_FakeSong(1, "KuwoMusicClient")])
    def unexpected(*args):
        pytest.fail("expired search should not start a probe")
    monkeypatch.setattr(search_core, "probe_playable_sync", unexpected)
    assert _search_playable("KuwoMusicClient", "expired", 10, 1,
                                      deadline=time.monotonic() - 1) == []


def test_musicdl_receives_supported_network_limits(clean_state, monkeypatch):
    captured = {}
    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)
        def search(self, keyword):
            return {"KuwoMusicClient": []}
    # #157：酷我的第三方兜底解析调用自带 timeout，真实环境不会注入；这里把判定结果
    # 钉成「不冲突」，只为验证不冲突的平台仍收到完整的网络限制参数。
    monkeypatch.setattr(search_core, "_TIMEOUT_CONFLICT_CACHE", {"KuwoMusicClient": False})
    monkeypatch.setattr(app_module.musicdl, "MusicClient", FakeClient)
    search_core.search_one_source("KuwoMusicClient", "offline", 10)
    assert captured["requests_overrides"] == {
        "KuwoMusicClient": {"timeout": app_module.CONF["request_timeout"]}}
    assert captured["clients_threadings"] == {"KuwoMusicClient": 1}
    assert captured["init_music_clients_cfg"]["KuwoMusicClient"]["max_retries"] == 1
    assert captured["init_music_clients_cfg"]["KuwoMusicClient"]["search_size_per_source"] == 10
    captured.clear()
    search_core.search_one_source("KuwoMusicClient", "offline", 60)
    assert captured["init_music_clients_cfg"]["KuwoMusicClient"]["search_size_per_source"] == app_module.CONF["search_page_cap"]


def test_restart_errors_and_one_research_restore_same_id(clean_state, monkeypatch):
    calls = {}
    monkeypatch.setattr(search_core, "search_one_source", _fake_search_factory(
        calls, {"KuwoMusicClient": {"count": 1, "start": 8}}))
    with TestClient(app_module.app) as client:
        params = {"keyword": "recover", "sources": "kuwo"}
        song_id = client.get("/search", params=params).json()["items"][0]["id"]
        app_module._SONG_CACHE.clear()
        # Also exercises search-result cache surviving song-cache eviction.
        for endpoint in ("/info", "/stream"):
            response = client.get(endpoint, params={"id": song_id})
            assert response.status_code == 404
            assert "re-search keyword and source once" in response.json()["detail"]
        recovered = client.get("/search", params=params).json()
        assert recovered["cached"] is False
        assert recovered["items"][0]["id"] == song_id
        assert calls == {"KuwoMusicClient": 2}
        assert client.get("/info", params={"id": song_id}).status_code == 200
        assert client.get("/stream", params={"id": song_id}, follow_redirects=False).status_code == 302


def test_failed_refresh_does_not_redirect_to_expired_url(clean_state, monkeypatch):
    song = _FakeSong(1, "KuwoMusicClient")
    app_module._cache_put(search_core.normalize(song, "old"), "old", {}, "")
    app_module._SONG_CACHE["kuwo:1"]["ts"] = 0
    monkeypatch.setattr(app_module, "_head_probe_sync", lambda *args: False)
    calls = []
    def fake(*args):
        calls.append(args)
        return []
    monkeypatch.setattr(search_core, "search_one_source", fake)
    with TestClient(app_module.app) as client:
        response = client.get("/stream", params={"id": "kuwo:1"}, follow_redirects=False)
        assert response.status_code == 502
        assert "bounded refresh failed" in response.json()["detail"]
        assert len(calls) == 1


def test_default_budget_limit30_keeps_healthy_results(clean_state, monkeypatch):
    """60 首候选、直链全部有效：并行探活凑满 limit=30 即停，不落共享缓存。"""
    monkeypatch.setattr(search_core, "search_one_source", lambda *args: [
        _FakeSong(i, "KuwoMusicClient") for i in range(60)])
    monkeypatch.setattr(search_core, "probe_playable_sync", lambda *args: True)
    progress = app_module.SearchProgress(30, time.monotonic() + 12.0)
    entries = _search_playable("KuwoMusicClient", "budget", 60, 30,
                                        deadline=time.monotonic() + 11.9, progress=progress)
    assert len(entries) == 30
    # 交付顺序允许乱序（按探活完成顺序），但集合与返回值一致
    handed = progress.finish()
    assert len(handed) == 30
    assert {item["id"] for item, _, _ in handed} == {entry[0]["id"] for entry in entries}
    assert not app_module._SONG_CACHE


def test_parallel_probes_return_partial_before_budget(clean_state, monkeypatch):
    """探活预算内探不完：已确认条目照常交付并标记 partial，不落缓存。"""
    monkeypatch.setattr(app_module, "ADAPTIVE", AdaptiveTimeout(0.3, 0.2))
    songs = [_FakeSong(i, "KuwoMusicClient") for i in range(5)]
    monkeypatch.setattr(search_core, "search_one_source", lambda *args: songs)

    def probe(url, headers):
        # 前两首立即确认，其余慢过探活预算
        if url.endswith(("/0.mp3", "/1.mp3")):
            time.sleep(0.01)
            return True
        time.sleep(0.5)
        return True

    monkeypatch.setattr(search_core, "probe_playable_sync", probe)
    with TestClient(app_module.app) as client:
        for _ in range(2):
            data = client.get("/search", params={"keyword": "partial", "sources": "kuwo", "limit": 5}).json()
            assert len(data["items"]) == 2
            assert "partial" in data["errors"]["KuwoMusicClient"]
            assert data["cached"] is False
        assert len(app_module.SEARCH_CACHE) == 0


@pytest.mark.parametrize("grace", [False, True])
def test_stalled_probe_hands_off_completed_results_only(clean_state, monkeypatch, grace):
    release = threading.Event()
    stalled = threading.Event()
    monkeypatch.setattr(app_module, "ADAPTIVE", AdaptiveTimeout(1 if grace else 0.08, 0.08))
    # 每个源都完整参与聚合（issue #116 去掉了 fast return / slow grace 提前收口）
    monkeypatch.setitem(app_module.CONF, "concurrency", 2)
    def search(source, *args):
        if source == "MiguMusicClient":
            assert stalled.wait(1)
            return [_FakeSong(9, source)]
        return [_FakeSong(i, source) for i in range(3)]
    def probe(url, headers):
        if url.endswith("/1.mp3"):
            stalled.set()
            assert release.wait(3)
        return True
    monkeypatch.setattr(search_core, "search_one_source", search)
    monkeypatch.setattr(search_core, "probe_playable_sync", probe)
    try:
        with TestClient(app_module.app) as client:
            data = client.get("/search", params={"keyword": "stalled", "sources": "kuwo,migu" if grace else "kuwo"}).json()
            ids = {item["id"] for item in data["items"]}
            assert "kuwo:0" in ids
            assert "kuwo:1" not in ids
            assert "partial" in data["errors"]["KuwoMusicClient"]
            assert len(app_module.SEARCH_CACHE) == 0
            cached_ids = set(app_module._SONG_CACHE)
            release.set()
            app_module.SOURCE_WORKERS.shutdown(wait=True)
            assert set(app_module._SONG_CACHE) == cached_ids
            assert {item["id"] for item in data["items"]} == ids
    finally:
        release.set()


@pytest.mark.parametrize("use_curl", [False, True])
def test_stream_rejects_encoded_origin_before_reading(monkeypatch, use_curl):
    import gzip
    import httpx
    payload = gzip.compress(b"audio" * 100)
    read = []
    closed = []
    requests = []
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            read.append(True)
            yield payload
        def close(self):
            closed.append(True)
    def handler(request):
        requests.append(dict(request.headers))
        return httpx.Response(200, headers={"Content-Encoding": "gzip", "Content-Length": str(len(payload))}, stream=Body())
    monkeypatch.setattr(app_module, "HAS_CURL_CFFI", use_curl)
    if use_curl:
        def get(url, **kwargs):
            requests.append({k.lower(): v for k, v in kwargs["headers"].items()})
            return types.SimpleNamespace(headers={"Content-Encoding": "gzip", "Content-Length": str(len(payload))}, close=lambda: closed.append(True))
        monkeypatch.setattr(app_module, "curl_requests", types.SimpleNamespace(get=get))
    else:
        orig_client = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: orig_client(transport=httpx.MockTransport(handler), **kwargs))
    with pytest.raises(app_module.HTTPException) as exc:
        asyncio.run(app_module._fetch_upstream_stream("http://offline/audio", {"accept-encoding": "gzip", "Range": "bytes=0-9"}))
    assert exc.value.status_code == 502
    assert requests[0]["accept-encoding"] == "identity"
    assert requests[0]["range"] == "bytes=0-9"
    assert not read
    assert closed


@pytest.mark.parametrize("status,content_type,expected", [
    (200, "audio/mpeg", True),
    (206, "audio/mpeg", True),
    (200, "text/html", False),
    (404, "audio/mpeg", False),
])
def test_curl_probe_closes_head_and_streamed_fallback(monkeypatch, status, content_type, expected):
    """HEAD 405 回退有界 GET Range：只读前缀，stream 与 head 都要关闭。"""
    closed = []
    head = types.SimpleNamespace(status_code=405, close=lambda: closed.append("head"))
    # 真实媒体前缀；json/html 场景由 body 决定判据
    body = b"{" if content_type.startswith("text/") or "json" in content_type else b"ID3\x03" + bytes(64)
    stream = types.SimpleNamespace(
        status_code=status, headers={"content-type": content_type},
        iter_content=lambda size: iter([body]),
        close=lambda: closed.append("stream"))

    def get(url, **kwargs):
        assert not kwargs.get("stream", False)
        assert callable(kwargs["content_callback"])
        assert kwargs["headers"]["Range"].startswith("bytes=0-")
        kwargs["content_callback"](body)
        return stream

    monkeypatch.setattr(search_core, "HAS_CURL_CFFI", True)
    monkeypatch.setattr(search_core, "curl_requests", types.SimpleNamespace(
        head=lambda *a, **kw: head, get=get))
    assert search_core.probe_playable_sync("http://test.invalid/audio", {}) is expected
    assert closed == ["stream", "head"]


@pytest.mark.parametrize("status,expected", [(200, True), (404, False)])
def test_curl_probe_closes_head_and_checks_success_body(monkeypatch, status, expected):
    closed = []
    head = types.SimpleNamespace(status_code=status, headers={"content-type": "audio/mpeg"},
                                 close=lambda: closed.append("head"))
    response = types.SimpleNamespace(status_code=200, headers={"content-type": "audio/mpeg"},
                                     close=lambda: closed.append("body"))
    def get(*args, **kwargs):
        assert status == 200  # HEAD404仍直接拒绝，不浪费正文请求。
        kwargs['content_callback'](b'ID3' + bytes([3]) + bytes(64))
        return response
    monkeypatch.setattr(search_core, "HAS_CURL_CFFI", True)
    monkeypatch.setattr(search_core, "curl_requests", types.SimpleNamespace(head=lambda *a, **kw: head, get=get))
    assert search_core.probe_playable_sync("http://test.invalid/audio", {}) is expected
    assert closed == (["body", "head"] if status == 200 else ["head"])


@pytest.mark.parametrize("failure", ["request", "headers", "close"])
def test_curl_probe_closes_responses_on_fallback_failure(monkeypatch, failure):
    closed = []
    head = types.SimpleNamespace(status_code=405, close=lambda: closed.append("head"))

    class Stream:
        status_code = 200

        @property
        def headers(self):
            if failure == "headers":
                raise RuntimeError("invalid headers")
            return {"content-type": "audio/mpeg"}

        def iter_content(self, _size):
            return iter([b"ID3\x03" + bytes(64)])

        def close(self):
            closed.append("stream")
            if failure == "close":
                raise RuntimeError("transfer failed during close")

    def get(*args, **kwargs):
        if failure == "request":
            raise RuntimeError("request failed")
        kwargs['content_callback'](b'ID3' + bytes([3]) + bytes(64))
        return Stream()

    monkeypatch.setattr(search_core, "HAS_CURL_CFFI", True)
    monkeypatch.setattr(search_core, "curl_requests", types.SimpleNamespace(
        head=lambda *a, **kw: head, get=get))
    assert search_core.probe_playable_sync("http://test.invalid/audio", {}) is False
    assert closed == (["head"] if failure == "request" else ["stream", "head"])


def test_probe_playable_sync_unit(monkeypatch):
    """单元测试 _probe_playable_sync 校验各类 URL 与 HTTP 响应。"""
    assert search_core.probe_playable_sync("", {}) is False
    assert search_core.probe_playable_sync("ftp://test.com", {}) is False
    assert search_core.probe_playable_sync("http://test.com/404/error.html", {}) is False

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "audio.mp3" in url_str:
            body = b'ID3' + bytes([3]) + bytes(1020)
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg", "Content-Length": str(len(body))}, content=body)
        if "html_error" in url_str:
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text="<html>404 Not Found</html>")
        if "notfound" in url_str:
            return httpx.Response(404)
        return httpx.Response(500)

    monkeypatch.setattr(search_core, "HAS_CURL_CFFI", False)
    orig_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: orig_client(transport=httpx.MockTransport(handler)))

    assert search_core.probe_playable_sync("http://test.com/audio.mp3", {}) is True
    assert search_core.probe_playable_sync("http://test.com/html_error", {}) is False
    assert search_core.probe_playable_sync("http://test.com/notfound", {}) is False



# ------------------------------------------------------------------ 启动白名单来源 --

def test_startup_sources_env_file_overrides_stale_process_env(monkeypatch, tmp_path):
    """.env 有白名单时优先于进程环境变量（supervisord restart 继承的是容器启动时刻的陈旧值）。"""
    envf = tmp_path / ".env"
    envf.write_text("MUSICDL_SOURCES='kugou,netease'\n", encoding="utf-8")
    monkeypatch.setenv("FNMUSIC_ENV_FILE", str(envf))
    monkeypatch.setenv("MUSICDL_SOURCES", "KuwoMusicClient,MiguMusicClient")
    sources, origin = app_module._startup_sources()
    assert sources == ["kugou", "netease"]
    assert origin.startswith("env file")


def test_startup_sources_falls_back_to_env_var(monkeypatch, tmp_path):
    """.env 缺键、值留空或文件不存在时回退进程环境变量。"""
    envf = tmp_path / ".env"
    envf.write_text("MUSICDL_SOURCES=''\nOTHER=1\n", encoding="utf-8")
    monkeypatch.setenv("FNMUSIC_ENV_FILE", str(envf))
    monkeypatch.setenv("MUSICDL_SOURCES", "KuwoMusicClient")
    sources, origin = app_module._startup_sources()
    assert sources == ["KuwoMusicClient"]
    assert origin == "process env"

    monkeypatch.setenv("FNMUSIC_ENV_FILE", str(tmp_path / "absent.env"))
    sources, origin = app_module._startup_sources()
    assert sources == ["KuwoMusicClient"]
    assert origin == "process env"


def test_startup_sources_builtin_default(monkeypatch, tmp_path):
    """.env 不存在且环境变量未设时用内置默认（酷我 + 咪咕）。"""
    monkeypatch.setenv("FNMUSIC_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.delenv("MUSICDL_SOURCES", raising=False)
    sources, origin = app_module._startup_sources()
    assert sources == ["KuwoMusicClient", "MiguMusicClient"]
    assert origin == "builtin default"


def test_module_conf_sources_from_env_file_normalized(monkeypatch, tmp_path):
    """导入期端到端：CONF['sources'] 取 .env 白名单并完成短名归一（issue #31 回归）。"""
    builder = types.SimpleNamespace(REGISTERED_MODULES={
        "KuwoMusicClient": object, "MiguMusicClient": object,
        "KugouMusicClient": object, "NeteaseMusicClient": object,
    })
    src_mod = types.ModuleType("musicdl.modules.sources")
    src_mod.MusicClientBuilder = builder
    pkg_mod = types.ModuleType("musicdl.modules")
    pkg_mod.sources = src_mod
    _musicdl_stub.modules = pkg_mod
    sys.modules.setdefault("musicdl.modules", pkg_mod)
    sys.modules.setdefault("musicdl.modules.sources", src_mod)

    envf = tmp_path / ".env"
    envf.write_text("MUSICDL_SOURCES='kugou,netease'\n", encoding="utf-8")
    monkeypatch.setenv("FNMUSIC_ENV_FILE", str(envf))
    monkeypatch.setenv("MUSICDL_SOURCES", "KuwoMusicClient,MiguMusicClient")

    spec = importlib.util.spec_from_file_location("musicdl_service_app_envfile", _HERE / "app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.CONF["sources"] == ["KugouMusicClient", "NeteaseMusicClient"]
    assert mod._SOURCES_ORIGIN.startswith("env file")


# === 损坏流防护：无损头探针 + kuwo mp3 降级（2026-09-29 kuwo CDN 实测） ===

ffmpeg_path = shutil.which("ffmpeg")


@pytest.mark.skipif(ffmpeg_path is None, reason="宿主机无 ffmpeg")
def test_decode_probe_ok_judges_by_decoded_duration(tmp_path):
    """截断的完好样本解出数秒=好；开头就坏的样本 time≈0=坏。"""
    good = tmp_path / "good.flac"
    subprocess.run(
        [ffmpeg_path, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
         "-c:a", "flac", str(good)], check=True, timeout=60)
    # 截断到头部若干字节：仍是可解出前几秒的完好流
    data = good.read_bytes()
    trunc = tmp_path / "trunc.flac"
    trunc.write_bytes(data[: min(len(data) - 100, 160 * 1024)])
    assert app_module._decode_probe_ok(str(trunc)) is True
    # 头部完好、正文损坏（对齐 kuwo 坏流形态：合法 fLaC 头 + 垃圾正文）
    corrupt = tmp_path / "corrupt.flac"
    corrupt.write_bytes(data[:200] + b"\x00" * 100_000)
    assert app_module._decode_probe_ok(str(corrupt)) is False


def test_decode_probe_ok_without_ffmpeg_returns_true(monkeypatch):
    """缺少 ffmpeg 时无法执行解码校验，不判定音频损坏，直接放行。"""
    monkeypatch.setattr(app_module, "ffmpeg_bin", lambda: None)
    assert app_module._decode_probe_ok("/nonexistent/audio.flac") is True


def test_head_probe_sync_without_ffmpeg_passes_if_bytes_received(monkeypatch):
    """缺少 ffmpeg 时，取流成功收到字节则视为有效，不因无 ffmpeg 而报错或判定损坏。"""
    monkeypatch.setattr(app_module, "ffmpeg_bin", lambda: None)
    monkeypatch.setattr(app_module, "HAS_CURL_CFFI", False)

    class _Resp:
        status_code = 206

        def iter_bytes(self, chunk_size):
            yield b"fLaC" + b"\x00" * 1024

        def close(self):
            pass

    class _Client:
        def __init__(self, **kwargs):
            pass

        def build_request(self, method, url, headers=None):
            return object()

        def send(self, req, stream=False):
            return _Resp()

        def close(self):
            pass

    monkeypatch.setattr(app_module.httpx, "Client", _Client)
    assert app_module._head_probe_sync("http://fake.stream/test.flac", {}) is True


def test_head_probe_sync_returns_false_when_stream_fetch_empty(monkeypatch):
    """缺少 ffmpeg 时仍执行取流检查：若取流为空或失败，返回 False。"""
    monkeypatch.setattr(app_module, "ffmpeg_bin", lambda: None)
    monkeypatch.setattr(app_module, "HAS_CURL_CFFI", False)

    class _Resp:
        status_code = 206

        def iter_bytes(self, chunk_size):
            return []

        def close(self):
            pass

    class _Client:
        def __init__(self, **kwargs):
            pass

        def build_request(self, method, url, headers=None):
            return object()

        def send(self, req, stream=False):
            return _Resp()

        def close(self):
            pass

    monkeypatch.setattr(app_module.httpx, "Client", _Client)
    assert app_module._head_probe_sync("http://fake.stream/test.flac", {}) is False


@pytest.mark.anyio
async def test_maybe_downgrade_swaps_corrupt_lossless_to_mp3(clean_state, monkeypatch):
    entry = {"item": {"ext": "flac", "download_url": "http://src/flac"},
             "download_headers": {"User-Agent": "x"}}
    async def _probe_bad(url, headers, song_id):
        return False
    monkeypatch.setattr(app_module, "_head_probe", _probe_bad)
    monkeypatch.setattr(app_module, "_kuwo_force_mp3_url_sync",
                        lambda sid: ("http://src/mp3", {"User-Agent": "okhttp/3.10.0"}))
    url, headers = await app_module._maybe_downgrade(
        "kuwo:123", entry, "http://src/flac", "", None)
    assert url == "http://src/mp3"
    assert headers["User-Agent"] == "okhttp/3.10.0"


@pytest.mark.anyio
async def test_maybe_downgrade_keeps_clean_lossless(clean_state, monkeypatch):
    entry = {"item": {"ext": "flac"}, "download_headers": {"Referer": "r"}}
    async def _probe_ok(url, headers, song_id):
        return True
    monkeypatch.setattr(app_module, "_head_probe", _probe_ok)
    url, headers = await app_module._maybe_downgrade(
        "kuwo:123", entry, "http://src/flac", "", "bytes=0-99")
    assert url == "http://src/flac" and headers["Range"] == "bytes=0-99"


@pytest.mark.anyio
async def test_maybe_downgrade_quality_param_forces_mp3_without_probe(clean_state, monkeypatch):
    entry = {"item": {"ext": "flac"}, "download_headers": {}}
    async def _fail_probe(url, headers, song_id):
        raise AssertionError("quality=mp3 不应再探测无损档")
    monkeypatch.setattr(app_module, "_head_probe", _fail_probe)
    monkeypatch.setattr(app_module, "_kuwo_force_mp3_url_sync",
                        lambda sid: ("http://src/mp3", {"User-Agent": "okhttp/3.10.0"}))
    url, _ = await app_module._maybe_downgrade(
        "kuwo:123", entry, "http://src/flac", "mp3", None)
    assert url == "http://src/mp3"


def test_kuwo_force_mp3_url_extracts_from_official_api(monkeypatch):
    """convert_url2 应答文本中提取直链（stub 掉库的加密工具与 HTTP）。"""
    kuwo_stub = types.ModuleType("musicdl.modules.sources.kuwo")
    class _U:
        @staticmethod
        def encryptquery(q):
            return "ENCRYPTED"
    kuwo_stub.KuwoMusicClientUtils = _U
    monkeypatch.setitem(sys.modules, "musicdl.modules.sources.kuwo", kuwo_stub)
    monkeypatch.setattr(app_module, "HAS_CURL_CFFI", False)

    class _Resp:
        text = 'xxx\r\nhttp://kw-er.kuwo.cn/abc/mp3_320.mp3?sign=1\r\n000'
    class _Client:
        def __init__(self, timeout=None):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def get(self, url, headers=None):
            assert "q=ENCRYPTED" in url
            return _Resp()
    monkeypatch.setattr(app_module.httpx, "Client", _Client)
    result = app_module._kuwo_force_mp3_url_sync("kuwo:456")
    assert result is not None
    assert result[0].startswith("http://kw-er.kuwo.cn/") and "mp3" in result[0]
    assert result[1]["User-Agent"] == "okhttp/3.10.0"


def test_aggregate_last_waiter_cancellation_waits_for_worker_cleanup(clean_state, monkeypatch):
    started = asyncio.Event()
    reaped = asyncio.Event()
    class Boundary:
        async def run(self, source, payload, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(.02)
                reaped.set()
    monkeypatch.setattr(app_module, "SOURCE_WORKERS", Boundary())
    async def main():
        request = asyncio.create_task(app_module.search(keyword="cancel", limit=1, sources="kuwo"))
        await started.wait()
        request.cancel()
        await asyncio.sleep(.005)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert reaped.is_set()
        assert not app_module.SINGLE_FLIGHT._inflight
        assert not app_module._SONG_CACHE
    asyncio.run(main())


def test_refresh_payload_includes_canonical_source_and_parent_cache(clean_state, monkeypatch):
    song = _FakeSong(42, "KuwoMusicClient")
    app_module._cache_put(search_core.normalize(song, "keyword"), "keyword", {}, "")
    class Boundary:
        async def run(self, source, payload, **kwargs):
            assert payload["source"] == source == "KuwoMusicClient"
            assert payload["song_id"] == "kuwo:42"
            kwargs["on_entry"]([search_core.normalize(song, "keyword"), {"X-Test": "value"}, "lyrics"])
            return {"partial": False}
    monkeypatch.setattr(app_module, "SOURCE_WORKERS", Boundary())
    entry = asyncio.run(app_module._refresh_by_keyword("kuwo:42"))
    assert entry["lyric"] == "lyrics"
    assert entry["download_headers"] == {"X-Test": "value"}


def test_deadline_skipped_source_is_not_breaker_failure(clean_state, monkeypatch):
    """issue #116：整体截止时没跑完的源只记 skipped，不计熔断、不压自适应超时。"""
    class Boundary:
        async def run(self, source, payload, **kwargs):
            if source == "MiguMusicClient":
                await asyncio.Event().wait()
            kwargs["on_entry"]([search_core.normalize(_FakeSong(1, source), "keyword"), {}, ""])
            return {"partial": False}
    monkeypatch.setattr(app_module, "SOURCE_WORKERS", Boundary())
    async def main():
        result = await app_module.search(keyword="grace", limit=1, sources="kuwo,migu")
        assert "skipped (deadline)" in result["errors"]["MiguMusicClient"]
        assert app_module.SOURCE_BREAKER._failures.get("MiguMusicClient", 0) == 0
        assert "MiguMusicClient" not in app_module.ADAPTIVE.stats()
    asyncio.run(main())


# ------------------------------------------------ 新版（官方聚合）引擎行为 ---

def _official_entries(keyword, sources):
    return [[search_core.normalize(_FakeSong(i + 1, source), keyword), {}, ""]
            for i, source in enumerate(sources)]


class _FakeOfficialPool:
    """替身 official worker 池：记录 payload/timeout，按脚本交付条目。"""

    def __init__(self, entries=None, error=None):
        self.entries = entries or []
        self.error = error
        self.payloads = []
        self.timeouts = []

    async def run(self, source, payload, *, timeout, on_entry=None):
        assert source == "official"
        self.payloads.append(payload)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        for entry in self.entries:
            on_entry(entry)
        return {"count": len(self.entries), "partial": False}

    async def aclose(self):
        pass


def _select_official(monkeypatch):
    """无键 + 无 .env → 新版官方聚合（宿主机没有 /repo/.env）。"""
    monkeypatch.delenv("FNMUSIC_MUSICDL_OFFICIAL_SEARCH", raising=False)
    monkeypatch.delenv("FNMUSIC_ENV_FILE", raising=False)
    monkeypatch.delenv("FNMUSIC_MUSICDL_ENABLED", raising=False)


def test_official_engine_default_and_ignores_limit(clean_state, monkeypatch):
    """缺键默认新版：一次官方调用、op=official_search、limit 不截断、逐源池不被触碰。"""
    _select_official(monkeypatch)
    pool = _FakeOfficialPool(entries=_official_entries("k", ["KuwoMusicClient", "MiguMusicClient"]))
    monkeypatch.setattr(app_module, "OFFICIAL_WORKERS", pool)

    class _Boom:
        async def run(self, *args, **kwargs):
            raise AssertionError("legacy per-source pool must not be used")

        async def aclose(self):
            pass
    monkeypatch.setattr(app_module, "SOURCE_WORKERS", _Boom())

    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as client:
        data = client.get("/search", params={"keyword": "k", "limit": 1,
                                             "sources": "kuwo,migu"}).json()
        assert data["engine"] == "official"
        assert data["errors"] == {}
        # limit=1 不截断官方结果：官方 search() 没有 limit 参数
        assert [it["id"] for it in data["items"]] == ["kuwo:1", "migu:2"]
        assert len(pool.payloads) == 1
        payload = pool.payloads[0]
        assert payload["op"] == "official_search"
        assert payload["sources"] == ["KuwoMusicClient", "MiguMusicClient"]
        assert payload["keyword"] == "k"
        # 条目已进曲目缓存，后续 /info、/stream 可用
        assert client.get("/info", params={"id": "kuwo:1"}).status_code == 200


def test_official_engine_timeout_returns_empty_and_keeps_breaker_closed(clean_state, monkeypatch):
    """官方聚合超时：交空可重试、不打开任何平台熔断；下一次搜索恢复正常。"""
    _select_official(monkeypatch)
    monkeypatch.setattr(app_module, "OFFICIAL_WORKERS",
                        _FakeOfficialPool(error=asyncio.TimeoutError()))
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as client:
        data = client.get("/search", params={"keyword": "k", "sources": "kuwo"}).json()
        assert data["engine"] == "official"
        assert data["items"] == []
        assert data["errors"] == {"official": "timeout"}
        assert app_module.SOURCE_BREAKER.get_open_sources() == []
        assert app_module.SOURCE_BREAKER._failures.get("KuwoMusicClient", 0) == 0
        # 超时结果不落搜索缓存：换上正常池后同一关键词可立即重试成功
        pool = _FakeOfficialPool(entries=_official_entries("k", ["KuwoMusicClient"]))
        monkeypatch.setattr(app_module, "OFFICIAL_WORKERS", pool)
        data = client.get("/search", params={"keyword": "k", "sources": "kuwo"}).json()
        assert data["engine"] == "official"
        assert [it["id"] for it in data["items"]] == ["kuwo:1"]
        assert data["errors"] == {}


def test_search_cache_is_isolated_per_engine(clean_state, monkeypatch):
    """缓存键含引擎名：官方结果不会被旧版命中，切回旧版重新聚合。"""
    _select_official(monkeypatch)
    pool = _FakeOfficialPool(entries=_official_entries("iso", ["KuwoMusicClient"]))
    monkeypatch.setattr(app_module, "OFFICIAL_WORKERS", pool)
    calls = []

    def _legacy_search(source, keyword, limit):
        calls.append(source)
        return [_FakeSong(9, source)]
    monkeypatch.setattr(search_core, "search_one_source", _legacy_search)
    # 三个请求共用一个 TestClient：with 退出会触发 lifespan 关闭共享 worker 池
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as client:
        first = client.get("/search", params={"keyword": "iso", "limit": 5,
                                              "sources": "kuwo"}).json()
        assert first["engine"] == "official" and first["cached"] is False
        second = client.get("/search", params={"keyword": "iso", "limit": 5,
                                               "sources": "kuwo"}).json()
        assert second["engine"] == "official" and second["cached"] is True
        # 切回旧版：同一关键词/limit 不命中官方缓存，走自实现聚合
        monkeypatch.setenv("FNMUSIC_MUSICDL_OFFICIAL_SEARCH", "false")
        third = client.get("/search", params={"keyword": "iso", "limit": 5,
                                              "sources": "kuwo"}).json()
    assert third["engine"] == "legacy"
    assert third["cached"] is False
    assert calls == ["KuwoMusicClient"]
    assert [it["id"] for it in third["items"]] == ["kuwo:9"]
