"""启动失败后自动改为未激活：状态快照、启动恢复不重试、.env 同步。"""
from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager

import pytest

from conftest import lxapp

SLOW_ID = "HYWmusic_公益版.js"
SLOW_FILE = f"file:///data/lxserver/users/source/_open/{SLOW_ID}"
SLOW_MARKER = {"code": "resolve_timeout", "at": 1700000000.5}
SLOW = {
    "id": SLOW_ID, "name": "HYWmusic_公益版", "enabled": False, "version": "1.0.0",
    "supportedSources": ["kw"], "auto_disabled": dict(SLOW_MARKER),
}


def _env_value(text: str, key: str) -> str:
    return dict(lxapp.parse_env_text(text)[0])[key]


def _env_items(text: str) -> list[dict]:
    return json.loads(_env_value(text, "LX_SOURCE_LIST"))


def _env_text(items: list[dict], pointer: str = "", tail: str = "") -> str:
    lines = ["# 洛雪自定义源", "LX_SOURCE_LIST='" + json.dumps(items, ensure_ascii=False) + "'"]
    if pointer:
        lines.append(f"LX_SOURCE_URL='{pointer}'")
    return "\n".join(lines + [tail]) + "\n"


def _entries(**overrides) -> list[dict]:
    entry = {"id": SLOW_ID, "name": "HYWmusic_公益版", "url": SLOW_FILE,
             "code": "resolve_timeout", "at": 1700000000.5}
    entry.update(overrides)
    return [entry]


def test_snapshot_lists_auto_disabled_sources():
    good = {"id": "good.js", "name": "Good", "enabled": True, "version": "1.0.0",
            "status": "success", "supportedSources": ["kw"]}
    snapshot = lxapp._describe_source_snapshot([
        SLOW, good, {**SLOW, "id": "still-on.js", "enabled": True}])
    # 只有“已改为未激活且带原因”的源进入列表；仍在启用的不算
    assert [entry["id"] for entry in snapshot["auto_disabled"]] == [SLOW_ID]
    entry = snapshot["auto_disabled"][0]
    assert (entry["name"], entry["url"], entry["code"], entry["at"]) == (
        "HYWmusic_公益版", SLOW_FILE, "resolve_timeout", 1700000000.5)
    assert (snapshot["active_count"], snapshot["ready_count"]) == (2, 1)
    # 没有这类源时是空列表，旧界面不受影响
    assert lxapp._describe_source_snapshot([good])["auto_disabled"] == []


def test_bootstrap_keeps_auto_disabled_source_inactive(monkeypatch, fake_lx, tmp_path):
    items = [
        {"url": "https://example.test/slow.js", "active": True},
        {"url": "https://example.test/good.js", "active": True},
    ]
    path = tmp_path / ".env"
    path.write_text(_env_text(items, "https://example.test/slow.js"), encoding="utf-8")
    monkeypatch.setenv("LX_ENV_PATH", str(path))
    monkeypatch.setenv("LX_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(lxapp, "_SOURCE_MANUAL_REVISION", 0)
    monkeypatch.setattr(lxapp, "_LAST_UPSTREAM_ORDER", None)
    fake_lx.sources = [
        {"id": "slow.js", "name": "slow", "enabled": False, "version": "1.0.0",
         "sourceUrl": "https://example.test/slow.js", "supportedSources": ["kw"],
         "auto_disabled": dict(SLOW_MARKER)},
        {"id": "good.js", "name": "good", "enabled": False, "version": "1.0.0",
         "sourceUrl": "https://example.test/good.js", "supportedSources": ["kw"]},
    ]
    asyncio.run(lxapp._bootstrap_migration())
    # 启动恢复只激活正常源，不重试启动失败的那个
    assert fake_lx.toggle_calls == [("good.js", True)]
    assert (fake_lx.sources[0]["enabled"], fake_lx.sources[0]["auto_disabled"]) == (False, SLOW_MARKER)
    assert fake_lx.sources[1]["enabled"] is True

    # 用户显式激活：正常重试，并清除“启动失败”的原因
    result = asyncio.run(lxapp.source_set(lxapp.SourceBody(url="https://example.test/slow.js")))
    assert (result["ok"], result["source_id"], "auto_disabled" in result) == (True, "slow.js", False)
    assert fake_lx.toggle_calls[-1] == ("slow.js", True)
    assert fake_lx.sources[0]["enabled"] is True and "auto_disabled" not in fake_lx.sources[0]


def test_recovery_request_reports_skipped_source_without_waiting(monkeypatch, fake_lx):
    fake_lx.sources = [dict(SLOW)]

    async def forbidden(*args, **kwargs):
        raise AssertionError("启动恢复不应等待已改为未激活的源的初始化结果")

    monkeypatch.setattr(lxapp, "_confirm_source_initialization", forbidden)
    result = asyncio.run(lxapp._recover_source(SLOW_FILE))
    assert (result["ok"], result["auto_disabled"]) == (True, True)
    assert fake_lx.toggle_calls == []
    assert lxapp._SOURCE_RECOVERY.get() is False


@pytest.mark.parametrize("kwargs", [{}, {"timeout_s": 3.0}])
def test_explicit_activation_retries_marked_source(monkeypatch, fake_lx, kwargs):
    # 安装脚本与界面保存都不带启动恢复标记：按用户意图重新激活
    fake_lx.sources = [dict(SLOW)]
    result = asyncio.run(lxapp.source_set(lxapp.SourceBody(url=SLOW_FILE, **kwargs)))
    assert (result["ok"], result["source_id"], "auto_disabled" in result) == (True, SLOW_ID, False)
    assert fake_lx.toggle_calls == [(SLOW_ID, True)]
    assert fake_lx.sources[0]["enabled"] is True and "auto_disabled" not in fake_lx.sources[0]


def test_env_update_marks_matched_item_and_moves_pointer():
    text = _env_text(
        [
            {"url": "file:///data/lxmusic/uploads/mine.js", "id": SLOW_ID,
             "name": "HYWmusic_公益版", "active": True},
            {"url": "https://example.test/good.js", "id": "good.js", "name": "good", "active": True},
            {"url": "https://example.test/off.js", "id": "off.js", "name": "off", "active": False},
        ],
        pointer="file:///data/lxmusic/uploads/mine.js",
        tail="LX_SOURCES='[{\"id\":\"HYWmusic_公益版.js\"}]'\r\nOTHER_KEY='保持原样=1'  # 行尾注释\r\n")
    updated = lxapp._auto_disabled_env_update(text, _entries())
    assert updated is not None
    lines = updated.split("\n")
    # 只改 LX_SOURCE_LIST 与 LX_SOURCE_URL 两行，注释、其它键和换行符原样保留
    assert lines[0] == "# 洛雪自定义源"
    assert [(item["id"], item["active"]) for item in _env_items("\n".join(lines[1:2]))] == [
        (SLOW_ID, False), ("good.js", True), ("off.js", False)]
    assert lines[2] == "LX_SOURCE_URL='https://example.test/good.js'"
    assert "\n".join(lines[3:]) == text.split("\n", 3)[3]
    # 键的顺序和其余字段不变
    assert [item["url"] for item in _env_items("\n".join(lines[1:2]))] == [
        "file:///data/lxmusic/uploads/mine.js", "https://example.test/good.js", "https://example.test/off.js"]


def test_env_update_matches_import_url_then_file_name_for_old_items():
    imported = [{"url": "https://example.test/slow.js", "active": True}]
    updated = lxapp._auto_disabled_env_update(
        _env_text(imported), _entries(url="https://example.test/slow.js"))
    assert _env_items(updated)[0]["active"] is False

    local = [{"url": "file:///data/lxmusic/uploads/HYWmusic_公益版.js", "active": True}]
    updated = lxapp._auto_disabled_env_update(_env_text(local), _entries())
    assert _env_items(updated)[0]["active"] is False


def test_env_update_writes_explicit_flags_for_legacy_list_without_active():
    # 旧数据的整份列表没有 active 标记，只有 LX_SOURCE_URL 指向的那一个处于激活
    slow_url, good_url = "https://example.test/slow.js", "https://example.test/good.js"
    items = [{"url": slow_url}, {"url": good_url}]
    entries = _entries(url=slow_url)
    updated = lxapp._auto_disabled_env_update(_env_text(items, pointer=slow_url), entries)
    assert _env_items(updated) == [
        {"url": slow_url, "active": False}, {"url": good_url, "active": False},
    ]
    assert _env_value(updated, "LX_SOURCE_URL") == ""
    # 指针指向别的源：启动失败的那个本来就是未激活，没有要改的项
    assert lxapp._auto_disabled_env_update(_env_text(items, pointer=good_url), entries) is None


def test_env_update_clears_pointer_when_no_source_stays_active():
    items = [{"url": SLOW_FILE, "id": SLOW_ID, "active": True}]
    updated = lxapp._auto_disabled_env_update(_env_text(items, pointer=SLOW_FILE), _entries())
    assert _env_items(updated)[0]["active"] is False
    assert _env_value(updated, "LX_SOURCE_URL") == ""


@pytest.mark.parametrize("list_line", ["", "LX_SOURCE_LIST='[]'\r\n"])
@pytest.mark.parametrize("pointer", ["https://example.test/slow.js", SLOW_FILE])
def test_write_auto_disabled_keeps_legacy_single_source(list_line, pointer, monkeypatch, tmp_path):
    text = f"# 旧单源\r\n{list_line}LX_SOURCE_URL='{pointer}'\r\nOTHER_KEY='原样'\r\n"
    path = tmp_path / ".env"
    path.write_bytes(text.encode("utf-8"))
    monkeypatch.setenv("LX_ENV_PATH", str(path))
    entries = _entries(url=pointer, name="公益源·O'Brien")
    assert lxapp._write_auto_disabled_env(entries) is True
    saved = path.read_bytes().decode("utf-8")
    assert _env_items(saved) == [
        {"url": pointer, "name": "公益源·O'Brien", "active": False, "id": SLOW_ID}]
    assert _env_value(saved, "LX_SOURCE_URL") == ""
    assert saved.startswith("# 旧单源\r\n") and "OTHER_KEY='原样'\r\n" in saved
    assert "\n" not in saved.replace("\r\n", "")
    assert lxapp._persisted_source_targets() == []
    assert lxapp._write_auto_disabled_env(entries) is False
    assert path.read_bytes().decode("utf-8") == saved


def test_write_auto_disabled_replaces_only_effective_assignments(monkeypatch, tmp_path):
    earlier = "LX_SOURCE_LIST='[]'\r\nLX_SOURCE_URL='https://example.test/earlier.js'\r\n"
    text = earlier + _env_text([{"url": SLOW_FILE, "active": True}], pointer=SLOW_FILE).replace("\n", "\r\n")
    path = tmp_path / ".env"
    path.write_bytes(text.encode("utf-8"))
    monkeypatch.setenv("LX_ENV_PATH", str(path))
    assert lxapp._write_auto_disabled_env(_entries()) is True
    saved = path.read_bytes().decode("utf-8")
    assert saved.startswith(earlier)
    assert _env_items(saved) == [{"url": SLOW_FILE, "active": False}]
    assert _env_value(saved, "LX_SOURCE_URL") == ""
    assert "\n" not in saved.replace("\r\n", "")


def test_legacy_write_reads_latest_pointer_under_lock(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(f"LX_SOURCE_URL='{SLOW_FILE}'\n".encode("utf-8"))
    monkeypatch.setenv("LX_ENV_PATH", str(path))
    latest = b"LX_SOURCE_URL='https://example.test/replacement.js'\nOTHER_KEY='new'\n"

    @contextmanager
    def concurrent_save(target, *, timeout):
        assert target == path and timeout == 5
        target.write_bytes(latest)
        yield

    monkeypatch.setattr(lxapp, "env_file_lock", concurrent_save)
    assert lxapp._write_auto_disabled_env(_entries()) is False
    assert path.read_bytes() == latest


def test_env_update_does_not_rewrite_unrelated_pointer_or_active_fields():
    unrelated = "https://example.test/elsewhere.js"
    items = [{"url": SLOW_FILE, "active": True}, {"url": "https://example.test/idle.js"}]
    saved = lxapp._auto_disabled_env_update(_env_text(items, pointer=unrelated), _entries())
    assert _env_value(saved, "LX_SOURCE_URL") == unrelated
    assert _env_items(saved) == [{**items[0], "active": False}, items[1]]


@pytest.mark.parametrize(
    "text, entries",
    [
        (_env_text([{"url": "https://example.test/other.js", "active": True}]), _entries()),
        (_env_text([{"url": "https://example.test/slow.js", "active": True}]), _entries(
            url="https://example.test/slow.js") + _entries(
                id="slow.js", name="slow", url="https://example.test/slow.js")),
        (_env_text([{"url": "https://example.test/slow.js", "active": True}]), []),
        ("LX_SOURCE_LIST='not json'\n", _entries()),
        ("# 没有洛雪源列表\nOTHER='1'\n", _entries()),
    ],
)
def test_env_update_changes_nothing_without_a_unique_match(text, entries):
    assert lxapp._auto_disabled_env_update(text, entries) is None


def test_write_auto_disabled_env_updates_file_under_lock(monkeypatch, tmp_path):
    items = [{"url": SLOW_FILE, "id": SLOW_ID, "name": "HYWmusic_公益版", "active": True}]
    path = tmp_path / ".env"
    path.write_text(_env_text(items, pointer=SLOW_FILE), encoding="utf-8")
    monkeypatch.setenv("LX_ENV_PATH", str(path))
    assert lxapp._write_auto_disabled_env(_entries()) is True
    assert _env_items(path.read_text(encoding="utf-8"))[0]["active"] is False
    before = path.read_bytes()
    # 已经同步过：不再写盘
    assert lxapp._write_auto_disabled_env(_entries()) is False
    assert path.read_bytes() == before


def test_write_auto_disabled_env_never_creates_missing_file(monkeypatch, tmp_path):
    path = tmp_path / "absent.env"
    monkeypatch.setenv("LX_ENV_PATH", str(path))
    assert lxapp._write_auto_disabled_env(_entries()) is False
    assert not path.exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_mirror_to_env_writes_once_started_and_tolerates_failures(monkeypatch, tmp_path, legacy):
    items = [{"url": SLOW_FILE, "id": SLOW_ID, "name": "HYWmusic_公益版", "active": True}]
    path = tmp_path / ".env"
    text = f"LX_SOURCE_URL='{SLOW_FILE}'\n" if legacy else _env_text(items, pointer=SLOW_FILE)
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("LX_ENV_PATH", str(path))

    async def unavailable():
        raise RuntimeError("lxserver 不可连接")

    monkeypatch.setattr(lxapp, "_query_source_list", unavailable)
    asyncio.run(lxapp._mirror_auto_disabled_to_env())  # 查不到状态：只记日志，不影响启动
    assert path.read_text(encoding="utf-8") == text

    async def listed():
        return [SLOW]

    monkeypatch.setattr(lxapp, "_query_source_list", listed)
    asyncio.run(lxapp._mirror_auto_disabled_to_env())
    saved = path.read_text(encoding="utf-8")
    assert _env_items(saved)[0]["active"] is False
    assert _env_value(saved, "LX_SOURCE_URL") == ""
