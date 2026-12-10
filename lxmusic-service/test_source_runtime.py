"""Source runtime state, migration and rollback tests that need no live source."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import source_runtime as sr


class _FakeRuntime:
    def __init__(self, runtime_id: str = "run-1"):
        self.runtime_id = runtime_id
        self.script_hash = "hash"
        self.metadata = {"name": "Runtime Name", "version": "2.0.0"}
        self.platforms = ["kw"]
        self.qualities = {"kw": ["128k"]}
        self.pid = 123
        self.start_time_ticks = 1
        self.process = SimpleNamespace(returncode=None)
        self.exited = False
        self.stopping = False
        self.blocked = False
        self.cancel_unconfirmed = False
        self.stopped = False

    async def stop(self, budget_s=5.0):
        self.stopped = True
        self.exited = True
        return True


def test_derive_source_id_matches_upstream_generation_rules():
    assert sr.derive_source_id("源 名", "fallback.js") == "源 名.js"
    assert sr.derive_source_id("a/b:c*.js", "fallback.js") == "b_c_.js"
    assert sr.derive_source_id("", "folder/f.js") == "f.js"
    assert sr.derive_source_id("", "fallback.js") == "fallback.js"


def test_parse_script_metadata_keeps_existing_contract():
    script = """/*!
 * @name 测试源
 * @version 1.2.3
 * @author someone
 * @description a test source
 * @repository https://example.test/source
 */"""
    meta = sr.parse_script_metadata(script, "fallback")
    assert meta.name == "测试源"
    assert meta.version == "1.2.3"
    assert meta.author == "someone"
    assert meta.description == "a test source"
    assert meta.homepage == "https://example.test/source"


def test_enable_save_failure_rolls_back_record_and_stops_new_runtime(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    manager.source_dir.mkdir(parents=True)
    script_path = manager.source_dir / "one.js"
    script_path.write_text("/*!\n * @name One\n */\n", encoding="utf-8")
    record = {
        "id": "one.js",
        "name": "One",
        "enabled": False,
        "supportedSources": [],
        "version": "1.0.0",
    }
    runtime = _FakeRuntime()

    async def fake_start(record, *, deadline, script=None):
        return runtime

    monkeypatch.setattr(manager, "_start_record", fake_start)
    monkeypatch.setattr(manager, "_save_records", lambda records: (_ for _ in ()).throw(OSError("disk full")))

    async def run():
        with pytest.raises(OSError):
            await manager._enable_record([record], record, time.monotonic() + 5)

    asyncio.run(run())
    assert record["enabled"] is False
    assert runtime.stopped is True
    assert "one.js" not in manager._runtimes


def test_disable_save_failure_keeps_previous_enabled_state(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    manager.source_dir.mkdir(parents=True)
    (manager.source_dir / "one.js").write_text("/*!\n * @name One\n */\n", encoding="utf-8")
    record = {"id": "one.js", "name": "One", "enabled": True}
    runtime = _FakeRuntime()
    manager._runtimes["one.js"] = runtime
    monkeypatch.setattr(manager, "_save_records", lambda records: (_ for _ in ()).throw(OSError("disk full")))

    async def run():
        with pytest.raises(OSError):
            await manager._disable_record([record], record, time.monotonic() + 5)

    asyncio.run(run())
    assert record["enabled"] is True
    assert runtime.stopped is True
    assert "one.js" not in manager._runtimes


def test_replacement_does_not_spawn_when_old_worker_cannot_stop(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    runtime = _FakeRuntime()
    runtime.blocked = True

    async def fail_stop(budget_s=5.0):
        return False

    async def unexpected_spawn(**kwargs):
        pytest.fail("a second worker must not be spawned")

    runtime.stop = fail_stop
    manager._runtimes["one.js"] = runtime
    monkeypatch.setattr(manager, "_spawn_worker", unexpected_spawn)

    async def run():
        with pytest.raises(sr.SourceProcessUnavailable, match="source_process_stop_failed"):
            await manager._start_record(
                {"id": "one.js"}, deadline=time.monotonic() + 5, script="source",
            )

    asyncio.run(run())
    assert manager._runtimes["one.js"] is runtime


@pytest.mark.parametrize("failure_mode", ["false", "exception"])
def test_missing_record_retains_worker_that_cannot_stop(tmp_path, monkeypatch, failure_mode):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    runtime = _FakeRuntime()

    async def fail_stop(budget_s=5.0):
        if failure_mode == "exception":
            raise OSError("stop failed")
        return False

    runtime.stop = fail_stop
    manager._runtimes["one.js"] = runtime
    monkeypatch.setattr(manager, "_load_records", lambda: [])

    async def run():
        assert await manager.list_sources() == []
        assert manager._runtimes["one.js"] is runtime
        assert runtime.blocked

    asyncio.run(run())


def test_failed_validation_is_tracked_and_blocks_second_worker(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    runtime = _FakeRuntime()
    spawns = []

    async def fail_stop(budget_s=5.0):
        return False

    async def spawn(**kwargs):
        spawns.append(kwargs)
        return runtime

    runtime.stop = fail_stop
    monkeypatch.setattr(manager, "_spawn_worker", spawn)

    async def run():
        for _ in range(2):
            with pytest.raises(sr.SourceProcessUnavailable, match="source_process_stop_failed"):
                await manager._validate_script("one.js", "source", time.monotonic() + 5)
        assert manager._runtimes["one.js"] is runtime
        assert runtime.blocked
        assert len(spawns) == 1

    asyncio.run(run())


def test_failed_worker_initialization_keeps_unstopped_process(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources", lxserver_dir=tmp_path)
    monkeypatch.setattr(manager, "_check_node", lambda: None)
    monkeypatch.setattr(sr, "linux_monitoring_available", lambda: False)

    class FailedRuntime(_FakeRuntime):
        def __init__(self, **kwargs):
            super().__init__(kwargs["runtime_id"])
            self.writer = kwargs["writer"]

        def start_reader(self):
            pass

        def prepare_request(self, request_id):
            raise sr.SourceInitializationFailed("bad_init")

        async def stop(self, budget_s=5.0):
            return False

    async def spawn(*args, **kwargs):
        return SimpleNamespace(pid=123, returncode=None)

    async def connect(*, sock, limit):
        return None, SimpleNamespace(close=sock.close)

    monkeypatch.setattr(sr, "SourceProcess", FailedRuntime)
    monkeypatch.setattr(sr.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(sr.asyncio, "open_connection", connect)

    async def run():
        with pytest.raises(sr.SourceInitializationFailed, match="bad_init"):
            await manager._spawn_worker(
                source_id="one.js", runtime_id="run-1", filename="one.js",
                script="source", script_hash="hash", deadline=time.monotonic() + 5,
            )
        runtime = manager._runtimes["one.js"]
        assert runtime.blocked
        runtime.writer.close()

    asyncio.run(run())


def test_failed_enable_rollback_keeps_unstopped_worker(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    runtime = _FakeRuntime()
    record = {"id": "one.js", "name": "One", "enabled": False}
    monkeypatch.setattr(manager, "_read_script", lambda source_id: "source")
    monkeypatch.setattr(manager, "_save_records", lambda records: (_ for _ in ()).throw(OSError("disk full")))

    async def fail_stop(budget_s=5.0):
        return False

    async def start(record, *, deadline, script=None):
        manager._runtimes["one.js"] = runtime
        return runtime

    runtime.stop = fail_stop
    monkeypatch.setattr(manager, "_start_record", start)

    async def run():
        with pytest.raises(OSError, match="disk full"):
            await manager._enable_record([record], record, time.monotonic() + 5)
        assert manager._runtimes["one.js"] is runtime
        assert runtime.blocked
        assert record["enabled"] is False

    asyncio.run(run())


def test_close_keeps_unstopped_worker_tracked(tmp_path):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources")
    runtime = _FakeRuntime()
    attempts = 0

    async def fail_stop(budget_s=5.0):
        nonlocal attempts
        attempts += 1
        return attempts > 1

    runtime.stop = fail_stop
    manager._runtimes["one.js"] = runtime

    async def run():
        await manager.close()
        assert manager._runtimes["one.js"] is runtime
        assert runtime.blocked
        await manager.close()
        assert "one.js" not in manager._runtimes

    asyncio.run(run())


def test_startup_restore_preserves_files_and_uses_enabled_records(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources", lxserver_dir=tmp_path / "missing")
    root = manager.source_dir
    root.mkdir(parents=True)
    (root / "one.js").write_text("/*!\n * @name One\n */\n", encoding="utf-8")
    (root / "two.js").write_text("/*!\n * @name Two\n */\n", encoding="utf-8")
    records = [
        {"id": "one.js", "name": "One", "enabled": True, "supportedSources": ["kw"]},
        {"id": "two.js", "name": "Two", "enabled": False, "supportedSources": ["kw"]},
    ]
    (root / "sources.json").write_text(json.dumps(records), encoding="utf-8")
    before = (root / "sources.json").read_bytes()
    async def fake_start(record, *, deadline, script=None):
        runtime = _FakeRuntime(runtime_id=f"run-{record['id']}")
        manager._runtimes[record["id"]] = runtime
        return runtime

    monkeypatch.setattr(manager, "_start_record", fake_start)
    monkeypatch.setattr(manager, "_check_node", lambda: None)

    async def run():
        await manager.start()
        rows = await manager.list_sources()
        assert {row["id"] for row in rows if row["process_state"] == "running"} == {"one.js"}
        await manager.close()

    asyncio.run(run())
    assert (root / "sources.json").read_bytes() == before
    assert (root / "one.js").exists()
    assert (root / "two.js").exists()


def test_disabled_source_reports_stopped_without_fake_zero():
    manager = sr.SourceRuntimeManager(source_root="/tmp/does-not-matter")
    usage = manager._public_record({"id": "one.js", "enabled": False})["resource_usage"]
    assert usage["monitoring_status"] == "stopped"
    assert usage["cpu_percent"] is None
    assert usage["abnormal"] is False


# ------------------------------------------------ 启动失败自动改为未激活
def _startup_manager(tmp_path, monkeypatch, records):
    """按给定记录落盘的管理器；启动过程由各测试替换。"""
    manager = sr.SourceRuntimeManager(
        source_root=tmp_path / "sources", lxserver_dir=tmp_path / "missing")
    root = manager.source_dir
    root.mkdir(parents=True)
    for record in records:
        (root / record["id"]).write_text(
            f"/*!\n * @name {record['name']}\n */\n", encoding="utf-8")
    (root / "sources.json").write_text(json.dumps(records), encoding="utf-8")
    monkeypatch.setattr(manager, "_check_node", lambda: None)
    return manager


def _rows_by_id(rows):
    return {row["id"]: row for row in rows}


@pytest.mark.parametrize("failure, code", [
    (sr.SourceResolveTimeout(), "resolve_timeout"),
    (TimeoutError(), "source_init_timeout"),
    (sr.SourceInitializationFailed("initialization_failed"), "initialization_failed"),
    (sr.SourceUnsafeVmRequired(), "unsafe_vm_required"),
    (sr.SourceInitializationFailed("source_file_missing"), "source_file_missing"),
    (FileNotFoundError("gone.js"), "source_file_missing"),
])
def test_startup_script_failure_marks_only_that_source_inactive(tmp_path, monkeypatch, failure, code):
    records = [
        {"id": "slow.js", "name": "Slow", "enabled": True},
        {"id": "good.js", "name": "Good", "enabled": True},
    ]
    manager = _startup_manager(tmp_path, monkeypatch, records)

    async def fake_start(record, *, deadline, script=None):
        if record["id"] == "slow.js":
            raise failure
        runtime = _FakeRuntime(runtime_id="run-good")
        manager._runtimes[record["id"]] = runtime
        return runtime

    monkeypatch.setattr(manager, "_start_record", fake_start)
    seen = {}

    async def run():
        await manager.start()
        seen.update(_rows_by_id(await manager.list_sources()))
        await manager.close()

    asyncio.run(run())
    rows = seen
    # 失败的源就是普通的“未激活”，其它源照常运行
    assert (rows["slow.js"]["enabled"], rows["slow.js"]["process_state"]) == (False, "disabled")
    assert rows["slow.js"]["auto_disabled"]["code"] == code
    assert abs(rows["slow.js"]["auto_disabled"]["at"] - time.time()) < 60
    assert rows["good.js"]["enabled"] is True and "auto_disabled" not in rows["good.js"]
    saved = _rows_by_id(_stored_records(manager))
    assert (saved["slow.js"]["enabled"], saved["slow.js"]["auto_disabled"]["code"]) == (False, code)
    assert saved["good.js"]["enabled"] is True


@pytest.mark.parametrize("failure, code", [
    (sr.SourceInitializationFailed("node_not_found"), "node_not_found"),
    (sr.SourceInitializationFailed("lxserver_runtime_missing"), "lxserver_runtime_missing"),
    (sr.SourceInitializationFailed("uncaught_exception"), "uncaught_exception"),
    (sr.SourceProcessUnavailable("source_process_stop_failed"), "source_process_stop_failed"),
    (OSError("spawn failed"), "initialization_failed"),
])
def test_startup_environment_failure_keeps_source_enabled(tmp_path, monkeypatch, failure, code):
    records = [{"id": "one.js", "name": "One", "enabled": True}]
    manager = _startup_manager(tmp_path, monkeypatch, records)
    before = (manager.source_dir / "sources.json").read_bytes()

    async def fake_start(record, *, deadline, script=None):
        raise failure

    monkeypatch.setattr(manager, "_start_record", fake_start)
    seen = {}

    async def run():
        await manager.start()
        seen.update(_rows_by_id(await manager.list_sources()))
        assert manager._started is True

    asyncio.run(run())
    # 运行环境问题：保持激活并显示错误，修复环境后重启即可恢复
    row = seen["one.js"]
    assert (row["enabled"], row["status"], row["error"]) == (True, "failed", code)
    assert "auto_disabled" not in row
    assert (manager.source_dir / "sources.json").read_bytes() == before


def test_startup_deactivation_write_failure_keeps_source_enabled(tmp_path, monkeypatch):
    records = [{"id": "one.js", "name": "One", "enabled": True}]
    manager = _startup_manager(tmp_path, monkeypatch, records)
    before = (manager.source_dir / "sources.json").read_bytes()

    async def fake_start(record, *, deadline, script=None):
        raise sr.SourceResolveTimeout()

    monkeypatch.setattr(manager, "_start_record", fake_start)
    monkeypatch.setattr(manager, "_save_records", lambda records: (_ for _ in ()).throw(OSError("disk full")))
    seen = {}

    async def run():
        await manager.start()
        seen.update(_rows_by_id(await manager.list_sources()))
        assert manager._started is True

    asyncio.run(run())
    # 写不进去时保持原状，下次启动再试
    assert seen["one.js"]["enabled"] is True and "auto_disabled" not in seen["one.js"]
    assert (manager.source_dir / "sources.json").read_bytes() == before


@pytest.mark.parametrize("init_timeout, expected", [(15.0, 6.0), (3.0, 3.0)])
def test_startup_wait_is_shorter_than_manual_activation(tmp_path, monkeypatch, init_timeout, expected):
    records = [{"id": "one.js", "name": "One", "enabled": True}]
    manager = _startup_manager(tmp_path / str(init_timeout), monkeypatch, records)
    manager.init_timeout_s = init_timeout
    budgets = []

    async def fake_start(record, *, deadline, script=None):
        budgets.append(deadline - time.monotonic())
        runtime = _FakeRuntime()
        manager._runtimes[record["id"]] = runtime
        return runtime

    monkeypatch.setattr(manager, "_start_record", fake_start)

    async def run():
        await manager.start()
        await manager.close()

    asyncio.run(run())
    assert expected - 0.5 < budgets[0] <= expected
    assert sr.STARTUP_INIT_TIMEOUT_S < sr.DEFAULT_INIT_TIMEOUT_S


def test_marked_source_stays_inactive_until_explicit_activation(tmp_path, monkeypatch):
    marker = {"code": "resolve_timeout", "at": 1.0}
    records = [
        {"id": "slow.js", "name": "Slow", "enabled": False, "auto_disabled": marker},
        {"id": "good.js", "name": "Good", "enabled": True},
    ]
    manager = _startup_manager(tmp_path, monkeypatch, records)
    started = []

    async def fake_start(record, *, deadline, script=None):
        started.append(record["id"])
        runtime = _FakeRuntime(runtime_id=f"run-{record['id']}")
        manager._runtimes[record["id"]] = runtime
        return runtime

    monkeypatch.setattr(manager, "_start_record", fake_start)

    async def run():
        await manager.start()
        # 再次启动：已改为未激活的源不再拖住启动
        assert started == ["good.js"]
        # 启动恢复发起的激活：保持未激活，也不算失败
        assert await manager.set_enabled(
            "slow.js", True, deadline=time.monotonic() + 5, automatic=True) is True
        assert started == ["good.js"]
        row = _rows_by_id(await manager.list_sources())["slow.js"]
        assert (row["enabled"], row["auto_disabled"]) == (False, marker)
        # 用户显式激活：正常拉起，并清除“启动失败”的原因
        assert await manager.set_enabled("slow.js", True, deadline=time.monotonic() + 5) is True
        assert started == ["good.js", "slow.js"]
        row = _rows_by_id(await manager.list_sources())["slow.js"]
        assert row["enabled"] is True and "auto_disabled" not in row
        await manager.close()

    asyncio.run(run())
    assert "auto_disabled" not in _stored_records(manager)[0]


def test_manual_deactivation_clears_startup_marker(tmp_path, monkeypatch):
    marker = {"code": "resolve_timeout", "at": 1.0}
    records = [{"id": "one.js", "name": "One", "enabled": True, "auto_disabled": marker}]
    manager = _startup_manager(tmp_path, monkeypatch, records)

    async def run():
        assert await manager.set_enabled("one.js", False, deadline=time.monotonic() + 5) is True

    asyncio.run(run())
    saved = _stored_records(manager)[0]
    assert saved["enabled"] is False and "auto_disabled" not in saved


def test_replace_clears_startup_marker_of_old_script(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=False)
    records = _stored_records(manager)
    records[0]["auto_disabled"] = {"code": "resolve_timeout", "at": 1.0}
    manager._save_records(records)
    _stub_probe(monkeypatch, manager)

    async def run():
        return await manager.upload_source(
            "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    result = asyncio.run(run())
    assert (result["replaced"], result["enabled"]) == (True, False)
    # 脚本已换成新版本：旧脚本留下的原因不再显示，但仍要显式激活才会运行
    saved = _stored_records(manager)[0]
    assert saved["enabled"] is False and "auto_disabled" not in saved


# ------------------------------------------------ 同名源就地更新（issue #158）
# 源 ID 由 @name 派生，小写 one 对应已存的 one.js
_OLD_SCRIPT = "/*!\n * @name one\n * @version 1.0.0\n */\n// old\n"
_NEW_SCRIPT = "/*!\n * @name one\n * @version 1.1.0\n */\n// new\n"


def _stored_manager(tmp_path, *, enabled):
    """已有 one.js（旧脚本）及其记录、排序的管理器。"""
    manager = sr.SourceRuntimeManager(
        source_root=tmp_path / "sources", lxserver_dir=tmp_path / "missing"
    )
    root = manager.source_dir
    root.mkdir(parents=True)
    (root / "one.js").write_text(_OLD_SCRIPT, encoding="utf-8")
    (root / "other.js").write_text("/*!\n * @name Other\n */\n", encoding="utf-8")
    manager._save_records([
        {"id": "one.js", "name": "One", "enabled": enabled, "version": "1.0.0",
         "supportedSources": []},
        {"id": "other.js", "name": "Other", "enabled": False, "version": "0.0.1",
         "supportedSources": []},
    ])
    (root / "order.json").write_text(json.dumps(["other.js", "one.js"]), encoding="utf-8")
    return manager


def _new_version_runtime():
    runtime = _FakeRuntime(runtime_id="run-new")
    runtime.script_hash = "new-hash"
    runtime.metadata = {"name": "one", "version": "1.1.0"}
    return runtime


def _stub_probe(monkeypatch, manager, *, result=None, error=None):
    """替换探针校验：返回指定替身进程或抛指定错误，并记录调用。"""
    calls = []

    async def probe(source_id, script, deadline, *, registry_key):
        calls.append((source_id, script, registry_key))
        if error is not None:
            raise error
        return result if result is not None else _new_version_runtime()

    monkeypatch.setattr(manager, "_probe_script", probe)
    return calls


def _stored_records(manager):
    return json.loads((manager.source_dir / "sources.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("replace_flag", [True, False])
def test_upload_same_content_reuses_record_without_touching_runtime(tmp_path, monkeypatch, replace_flag):
    manager = _stored_manager(tmp_path, enabled=True)
    runtime = _FakeRuntime(runtime_id="run-old")
    manager._runtimes["one.js"] = runtime
    calls = _stub_probe(monkeypatch, manager)
    before = (manager.source_dir / "sources.json").read_bytes()

    async def run():
        return await manager.upload_source(
            "One.js", _OLD_SCRIPT, deadline=time.monotonic() + 5, replace_existing=replace_flag)

    result = asyncio.run(run())
    assert "replaced" not in result
    assert result["runtime_id"] == "run-old"
    assert calls == []
    assert runtime.stopped is False
    assert (manager.source_dir / "sources.json").read_bytes() == before
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _OLD_SCRIPT


def test_upload_different_content_is_rejected_without_replace_flag(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=False)
    calls = _stub_probe(monkeypatch, manager)

    async def run():
        with pytest.raises(sr.SourceAlreadyExists):
            await manager.upload_source("One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5)

    asyncio.run(run())
    assert calls == []
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _OLD_SCRIPT


def test_replace_enabled_source_adopts_probe_and_keeps_state(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=True)
    old = _FakeRuntime(runtime_id="run-old")
    manager._runtimes["one.js"] = old
    calls = _stub_probe(monkeypatch, manager)

    async def run():
        return await manager.upload_source(
            "One 1.1.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    result = asyncio.run(run())
    new = manager._runtimes["one.js"]
    assert (result["replaced"], result["previousVersion"], result["version"], result["enabled"]) == (
        True, "1.0.0", "1.1.0", True)
    # 替换前启用中：新脚本已成为当前运行进程
    assert result["running"] is True and result["status"] == "success"
    assert calls[0][:2] == ("one.js", _NEW_SCRIPT) and calls[0][2] != "one.js"
    assert old.stopped is True
    assert new.runtime_id == "run-new" and new.stopped is False
    assert list(manager._runtimes) == ["one.js"]
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _NEW_SCRIPT
    stored = _stored_records(manager)
    assert [record["id"] for record in stored] == ["one.js", "other.js"]
    assert (stored[0]["enabled"], stored[0]["version"], stored[0]["scriptSha256"]) == (
        True, "1.1.0", "new-hash")
    assert stored[0]["size"] == len(_NEW_SCRIPT.encode("utf-8"))
    assert "replaced" not in stored[0] and "previousVersion" not in stored[0]
    assert (stored[1]["enabled"], stored[1]["version"]) == (False, "0.0.1")
    assert json.loads((manager.source_dir / "order.json").read_text(encoding="utf-8")) == [
        "other.js", "one.js"]


def test_replace_disabled_source_updates_file_and_stops_probe(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=False)
    probe = _new_version_runtime()
    _stub_probe(monkeypatch, manager, result=probe)

    async def run():
        return await manager.upload_source(
            "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    result = asyncio.run(run())
    assert (result["replaced"], result["enabled"], result["process_state"]) == (
        True, False, "disabled")
    # 替换前未启用：新脚本已落盘，但要等保存启用后才运行
    assert result["running"] is False
    assert probe.stopped is True
    assert manager._runtimes == {}
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _NEW_SCRIPT
    stored = _stored_records(manager)
    assert (stored[0]["enabled"], stored[0]["version"]) == (False, "1.1.0")


@pytest.mark.parametrize("error", [
    sr.SourceInitializationFailed("initialization_failed"), sr.SourceUnsafeVmRequired(),
])
def test_replace_probe_failure_keeps_old_script_record_and_runtime(tmp_path, monkeypatch, error):
    manager = _stored_manager(tmp_path, enabled=True)
    old = _FakeRuntime(runtime_id="run-old")
    manager._runtimes["one.js"] = old
    before = (manager.source_dir / "sources.json").read_bytes()
    _stub_probe(monkeypatch, manager, error=error)

    async def run():
        with pytest.raises(type(error)):
            await manager.upload_source(
                "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    asyncio.run(run())
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _OLD_SCRIPT
    assert (manager.source_dir / "sources.json").read_bytes() == before
    assert manager._runtimes == {"one.js": old} and old.stopped is False


def test_replace_rejects_unreadable_original_before_starting_probe(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=True)
    script_path = manager.source_dir / "one.js"
    original = b"\xff"
    script_path.write_bytes(original)
    records = _stored_records(manager)
    calls = _stub_probe(monkeypatch, manager)

    async def run():
        with pytest.raises(sr.SourceInitializationFailed, match="source_file_unreadable"):
            await manager.upload_source(
                "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    asyncio.run(run())
    assert calls == []
    assert script_path.read_bytes() == original
    assert _stored_records(manager) == records


def test_replace_heals_record_whose_script_file_is_missing(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=True)
    (manager.source_dir / "one.js").unlink()
    _stub_probe(monkeypatch, manager)

    async def run():
        return await manager.upload_source(
            "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    result = asyncio.run(run())
    assert (result["replaced"], result["previousVersion"], result["status"]) == (
        True, "1.0.0", "success")
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _NEW_SCRIPT
    assert manager._runtimes["one.js"].runtime_id == "run-new"


def test_replace_save_failure_restores_script_and_record_and_stops_probe(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=True)
    old = _FakeRuntime(runtime_id="run-old")
    manager._runtimes["one.js"] = old
    probe = _new_version_runtime()
    _stub_probe(monkeypatch, manager, result=probe)
    before = (manager.source_dir / "sources.json").read_bytes()
    monkeypatch.setattr(manager, "_save_records", lambda records: (_ for _ in ()).throw(OSError("disk full")))

    async def run():
        with pytest.raises(OSError, match="disk full"):
            await manager.upload_source(
                "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    asyncio.run(run())
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _OLD_SCRIPT
    assert (manager.source_dir / "sources.json").read_bytes() == before
    assert manager._runtimes == {"one.js": old} and old.stopped is False
    assert probe.stopped is True


def test_replace_rolls_back_when_old_worker_cannot_stop(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=True)
    old = _FakeRuntime(runtime_id="run-old")
    probe = _new_version_runtime()

    async def fail_stop(budget_s=5.0):
        return False

    old.stop = fail_stop
    manager._runtimes["one.js"] = old
    _stub_probe(monkeypatch, manager, result=probe)
    before = (manager.source_dir / "sources.json").read_bytes()

    async def run():
        with pytest.raises(sr.SourceReplaceFailed, match="source_process_stop_failed"):
            await manager.upload_source(
                "One.js", _NEW_SCRIPT, deadline=time.monotonic() + 5, replace_existing=True)

    asyncio.run(run())
    assert (manager.source_dir / "one.js").read_text(encoding="utf-8") == _OLD_SCRIPT
    assert (manager.source_dir / "sources.json").read_bytes() == before
    assert manager._runtimes["one.js"] is old and old.blocked is True
    assert probe.stopped is True


def test_probe_worker_keeps_real_identity_but_not_the_live_slot(tmp_path, monkeypatch):
    manager = _stored_manager(tmp_path, enabled=True)
    old = _FakeRuntime(runtime_id="run-old")
    manager._runtimes["one.js"] = old
    spawns = []

    async def spawn(**kwargs):
        spawns.append(kwargs)
        manager._runtimes[kwargs["registry_key"]] = _new_version_runtime()
        return manager._runtimes[kwargs["registry_key"]]

    monkeypatch.setattr(manager, "_spawn_worker", spawn)

    async def run():
        probe = await manager._probe_script(
            "one.js", _NEW_SCRIPT, time.monotonic() + 5, registry_key="_probe/x/one.js")
        assert probe.runtime_id == "run-new"

    asyncio.run(run())
    assert spawns[0]["source_id"] == "one.js" and spawns[0]["filename"] == "one.js"
    assert spawns[0]["registry_key"] == "_probe/x/one.js"
    assert spawns[0]["script_hash"] == hashlib.sha256(_NEW_SCRIPT.encode("utf-8")).hexdigest()
    assert list(manager._runtimes) == ["one.js", "_probe/x/one.js"]
    assert manager._runtimes["one.js"] is old and old.stopped is False


def test_failed_probe_init_stays_out_of_the_live_slot(tmp_path, monkeypatch):
    manager = sr.SourceRuntimeManager(source_root=tmp_path / "sources", lxserver_dir=tmp_path)
    monkeypatch.setattr(manager, "_check_node", lambda: None)
    monkeypatch.setattr(sr, "linux_monitoring_available", lambda: False)

    class FailedRuntime(_FakeRuntime):
        def __init__(self, **kwargs):
            super().__init__(kwargs["runtime_id"])
            self.writer = kwargs["writer"]

        def start_reader(self):
            pass

        def prepare_request(self, request_id):
            raise sr.SourceInitializationFailed("bad_init")

        async def stop(self, budget_s=5.0):
            return False

    async def spawn(*args, **kwargs):
        return SimpleNamespace(pid=123, returncode=None)

    async def connect(*, sock, limit):
        return None, SimpleNamespace(close=sock.close)

    old = _FakeRuntime(runtime_id="run-old")
    manager._runtimes["one.js"] = old
    monkeypatch.setattr(sr, "SourceProcess", FailedRuntime)
    monkeypatch.setattr(sr.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(sr.asyncio, "open_connection", connect)

    async def run():
        with pytest.raises(sr.SourceInitializationFailed, match="bad_init"):
            await manager._spawn_worker(
                source_id="one.js", runtime_id="run-1", filename="one.js",
                script="source", script_hash="hash", deadline=time.monotonic() + 5,
                registry_key="_probe/x/one.js",
            )
        assert manager._runtimes["one.js"] is old and old.stopped is False
        stuck = manager._runtimes["_probe/x/one.js"]
        assert stuck.blocked
        stuck.writer.close()

    asyncio.run(run())
