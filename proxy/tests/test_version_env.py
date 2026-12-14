"""版本号读取与 .env 安全合并（防覆盖/平滑升级）单元测试。"""
import errno
import os
import re
import stat
from pathlib import Path

import pytest

from proxy import env_merge
from proxy.version import (FALLBACK_VERSION, display_version, get_version,
                           read_release_channel, release_info, ui_version)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


# ---------------------------------------------------------------- version ----

def _read_repo_version() -> str:
    return (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()


def test_version_file_exists_with_semver():
    version_file = REPO_ROOT / "VERSION"
    assert version_file.is_file(), "仓库根目录必须存在 VERSION 文件"
    ver = _read_repo_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:-\d+)?", ver), \
        f"VERSION 必须是 x.y.z 或 x.y.z-N，当前为 {ver!r}"
    channel = read_release_channel(REPO_ROOT / "RELEASE_CHANNEL")
    assert release_info(ver, channel=channel)["version"] == ver


@pytest.mark.parametrize("version,channel,display,formal", [
    ("2.11.0-0", "stable", "2.11.0", "true"),
    ("2.11.0-4", "stable", "2.11.0", "true"),
    ("2.11.0-26", "stable", "2.11.0", "true"),
    ("2.11.0-0", "prerelease", "2.11.0a", "false"),
    ("2.11.0-1", "prerelease", "2.11.0b", "false"),
    ("2.11.0-4", "prerelease", "2.11.0e", "false"),
    ("2.11.0-25", "prerelease", "2.11.0z", "false"),
])
def test_release_version_mapping(version, channel, display, formal):
    assert release_info(version, channel=channel) == {
        "version": version, "display_version": display, "ui_version": f"v{display}",
        "tag": f"v{display}", "channel": channel, "formal": formal,
    }
    assert display_version(version, channel=channel) == display
    assert ui_version(version, channel=channel) == f"v{display}"


@pytest.mark.parametrize("channel", [None, "", "formal", "STABLE", "stable\nformal=true"])
def test_new_publication_requires_an_explicit_valid_channel(channel):
    with pytest.raises(ValueError):
        release_info("2.11.0-4", channel=channel)


def test_prerelease_letter_limit_does_not_limit_stable_package_revisions():
    with pytest.raises(ValueError):
        release_info("2.11.0-26", channel="prerelease")
    assert release_info("2.11.0-26", channel="stable")["tag"] == "v2.11.0"


def test_channel_file_is_fail_closed_except_explicit_legacy_reads(tmp_path):
    path = tmp_path / "RELEASE_CHANNEL"
    with pytest.raises(ValueError):
        read_release_channel(path)
    assert read_release_channel(path, allow_legacy=True) is None
    for invalid in ("", "formal", "stable\nprerelease"):
        path.write_text(invalid)
        with pytest.raises(ValueError):
            read_release_channel(path, allow_legacy=True)
    path.write_text("stable\n")
    assert read_release_channel(path) == "stable"


@pytest.mark.parametrize("version", [
    "2.11.0", "2.11.0a", "v2.11.0", "2.11", "2.11.0--1", "2.11.0-01",
    "2.11.0-rc1", "2.11.0\ninjected=value", "",
])
def test_invalid_package_version_is_rejected(version):
    with pytest.raises(ValueError):
        release_info(version, channel="stable")


def test_existing_letter_version_still_displays():
    assert display_version("2.10.0b") == "2.10.0b"


def test_get_version_reads_file(monkeypatch):
    monkeypatch.delenv("FNMUSIC_VERSION", raising=False)
    assert get_version() == _read_repo_version()


def test_get_version_env_override(monkeypatch):
    monkeypatch.setenv("FNMUSIC_VERSION", "2.3.4")
    assert get_version() == "2.3.4"


def test_get_version_fallback(monkeypatch):
    monkeypatch.delenv("FNMUSIC_VERSION", raising=False)
    import proxy.version as v

    monkeypatch.setattr(v, "_read_version_file", lambda p: "")
    assert v.get_version() == FALLBACK_VERSION


# ------------------------------------------------------------- env parsing ---

def test_parse_and_roundtrip_quoting(tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        "# comment\n"
        "A='hello'\n"
        'B="world"\n'
        "C=bare\n"
        "D='it'\\''s'\n"
        "export E='exported'\n",
        encoding="utf-8",
    )
    kv, others = env_merge.parse_env_file(p)
    assert kv == [
        ("A", "hello"),
        ("B", "world"),
        ("C", "bare"),
        ("D", "it's"),
        ("E", "exported"),
    ]
    assert others == ["# comment"]
    rendered = env_merge.render_env(kv)
    out = tmp_path / "roundtrip.env"
    out.write_text(rendered, encoding="utf-8")
    kv3, _ = env_merge.parse_env_file(out)
    assert kv3 == kv


# ---------------------------------------------------------------- merging ----

EXISTING = [
    ("FNMUSIC_HOME", "/custom/home"),
    ("FNMUSIC_LLM_API_KEY", "sk-user-secret"),
    ("FNMUSIC_LLM_BASE_URL", "https://user.example.com/v1"),
    ("FNMUSIC_LLM_MODEL", "deepseek-chat"),
    ("FNMUSIC_ONLINE_SOURCES", "UserCustomClient"),
    ("FNMUSIC_MY_EXTRA", "keep-me"),
]

DESIRED = [
    ("FNMUSIC_HOME", "/default/home"),
    ("FNMUSIC_CACHE_DIR", "/default/home/cache"),
    ("FNMUSIC_MUSICDL_ENABLED", "true"),
    ("FNMUSIC_NETEASE_ENABLED", "false"),
    ("FNMUSIC_ONLINE_SOURCES", "MiguMusicClient,KuwoMusicClient"),
    ("FNMUSIC_LLM_BASE_URL", ""),
    ("FNMUSIC_LLM_API_KEY", ""),
    ("FNMUSIC_LLM_MODEL", ""),
    ("FNMUSIC_VERSION", "1.1.0"),
]


def test_merge_preserves_user_config_on_upgrade():
    merged, summary = env_merge.merge_env(EXISTING, DESIRED, explicit={"FNMUSIC_VERSION"})
    m = dict(merged)
    # 用户密钥/自定义路径/自定义音源必须原样保留
    assert m["FNMUSIC_LLM_API_KEY"] == "sk-user-secret"
    assert m["FNMUSIC_LLM_BASE_URL"] == "https://user.example.com/v1"
    assert m["FNMUSIC_LLM_MODEL"] == "deepseek-chat"
    assert m["FNMUSIC_HOME"] == "/custom/home"
    assert m["FNMUSIC_ONLINE_SOURCES"] == "UserCustomClient"
    assert m["FNMUSIC_MY_EXTRA"] == "keep-me"
    # 新增配置项被补齐
    assert m["FNMUSIC_CACHE_DIR"] == "/default/home/cache"
    assert m["FNMUSIC_VERSION"] == "1.1.0"
    assert "FNMUSIC_CACHE_DIR" in summary["added"]
    assert "FNMUSIC_MY_EXTRA" in summary["custom_kept"]
    assert "FNMUSIC_LLM_API_KEY" in summary["preserved"]


def test_merge_explicit_override_only_when_user_provides():
    merged, _ = env_merge.merge_env(
        EXISTING, DESIRED, explicit={"FNMUSIC_VERSION", "FNMUSIC_LLM_API_KEY"}
    )
    m = dict(merged)
    assert m["FNMUSIC_LLM_API_KEY"] == ""  # 用户明确提供新值（置空）才覆盖
    assert m["FNMUSIC_LLM_BASE_URL"] == "https://user.example.com/v1"


def test_merge_decline_recommend_keeps_existing_llm_config():
    """向导答 N（不开启推荐）：desired 完全不含 LLM 键，已保存的密钥原样保留。"""
    desired = [(k, v) for k, v in DESIRED if not k.startswith("FNMUSIC_LLM_")]
    merged, summary = env_merge.merge_env(EXISTING, desired, explicit={"FNMUSIC_VERSION"})
    m = dict(merged)
    assert m["FNMUSIC_LLM_API_KEY"] == "sk-user-secret"
    assert m["FNMUSIC_LLM_BASE_URL"] == "https://user.example.com/v1"
    assert m["FNMUSIC_LLM_MODEL"] == "deepseek-chat"
    # desired 未提及的键不在 updated 里（即绝无被覆盖清除的可能）
    assert "FNMUSIC_LLM_API_KEY" not in summary["updated"]


def test_merge_explicit_disable_clears_llm_config():
    """显式 --disable-recommend：空值 + 全部加入 explicit 才清除。"""
    merged, _ = env_merge.merge_env(
        EXISTING, DESIRED,
        explicit={"FNMUSIC_VERSION", "FNMUSIC_LLM_BASE_URL",
                  "FNMUSIC_LLM_API_KEY", "FNMUSIC_LLM_MODEL"},
    )
    m = dict(merged)
    assert m["FNMUSIC_LLM_API_KEY"] == ""
    assert m["FNMUSIC_LLM_BASE_URL"] == ""
    assert m["FNMUSIC_LLM_MODEL"] == ""


def test_merge_forces_legacy_search_probe_off():
    existing = EXISTING + [("FNMUSIC_SEARCH_PROBE", "true")]
    desired = [("FNMUSIC_SEARCH_PROBE", "false")]
    merged, summary = env_merge.merge_env(existing, desired, explicit={"FNMUSIC_SEARCH_PROBE"})
    assert dict(merged)["FNMUSIC_SEARCH_PROBE"] == "false"
    assert summary["updated"] == ["FNMUSIC_SEARCH_PROBE"]


def test_merge_same_version_reinstall_keeps_everything():
    existing = EXISTING + [("FNMUSIC_VERSION", "1.1.0")]
    merged, summary = env_merge.merge_env(existing, DESIRED, explicit={"FNMUSIC_VERSION"})
    m = dict(merged)
    assert m["FNMUSIC_VERSION"] == "1.1.0"
    assert m["FNMUSIC_LLM_API_KEY"] == "sk-user-secret"
    assert m["FNMUSIC_HOME"] == "/custom/home"


def test_write_env_atomic_permissions_and_content(tmp_path):
    out = tmp_path / ".env"
    env_merge.write_env_atomic(out, env_merge.render_env(DESIRED))
    assert stat.S_IMODE(out.stat().st_mode) == 0o640
    kv, _ = env_merge.parse_env_file(out)
    assert dict(kv)["FNMUSIC_VERSION"] == "1.1.0"


def test_write_env_atomic_root_preserves_existing_owner(tmp_path, monkeypatch):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")
    owner = out.stat()
    calls = []
    monkeypatch.setattr(env_merge.os, "geteuid", lambda: 0)
    monkeypatch.setattr(env_merge.os, "fchown", lambda fd, uid, gid: calls.append((uid, gid)))
    env_merge.write_env_atomic(out, "A='new'\n")
    assert calls == [(owner.st_uid, owner.st_gid)]
    assert out.read_text(encoding="utf-8") == "A='new'\n"
    assert stat.S_IMODE(out.stat().st_mode) == 0o640
    assert not list(tmp_path.glob(".env.merge.*"))


def test_write_env_atomic_chown_failure_keeps_old_config(tmp_path, monkeypatch):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")
    monkeypatch.setattr(env_merge.os, "geteuid", lambda: 0)

    def denied(fd, uid, gid):
        raise PermissionError("cannot preserve owner")

    monkeypatch.setattr(env_merge.os, "fchown", denied)
    with pytest.raises(PermissionError):
        env_merge.write_env_atomic(out, "A='new'\n")
    assert out.read_text(encoding="utf-8") == "A='old'\n"
    assert not list(tmp_path.glob(".env.merge.*"))


@pytest.mark.parametrize("deny", [False, True])
def test_write_env_atomic_nonroot_preserves_shared_gid(tmp_path, monkeypatch, deny):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")
    owner = out.stat()
    calls = []
    from types import SimpleNamespace
    fake_os = SimpleNamespace(**vars(env_merge.os))
    fake_os.geteuid = lambda: 12345
    fake_os.fstat = lambda fd: SimpleNamespace(st_gid=owner.st_gid + 1)
    monkeypatch.setattr(env_merge, "os", fake_os)

    def chown(fd, uid, gid):
        calls.append((uid, gid))
        if deny:
            raise PermissionError("shared group unavailable")

    monkeypatch.setattr(env_merge.os, "fchown", chown, raising=False)
    if deny:
        with pytest.raises(PermissionError, match="shared group"):
            env_merge.write_env_atomic(out, "A='new'\n")
        assert out.read_text(encoding="utf-8") == "A='old'\n"
    else:
        env_merge.write_env_atomic(out, "A='new'\n")
        assert out.read_text(encoding="utf-8") == "A='new'\n"
    assert calls == [(-1, owner.st_gid)]
    assert not list(tmp_path.glob(".env.merge.*"))


@pytest.fixture
def shared_permission_dir():
    import tempfile

    # root可遍历的系统临时目录，绝不chmod pytest之外的宿主目录。
    with tempfile.TemporaryDirectory(prefix="fnmusic-env-gid-") as directory:
        yield Path(directory)


@pytest.mark.skipif(os.name != "posix", reason="requires real POSIX uid/gid permissions")
@pytest.mark.parametrize("shared_membership", [False, True])
def test_write_env_atomic_real_nonroot_shared_group(shared_permission_dir, shared_membership):
    """独立子进程降权；只在临时目录验证补充组读取与失败原子性。"""
    import subprocess
    import sys

    if os.geteuid() != 0:
        pytest.skip("isolated cross-uid regression requires root")
    root = shared_permission_dir
    original = root.stat()
    uid, primary_gid, shared_gid = 24561, 24562, 24563
    # 只依赖CHOWN/SETUID/SETGID：先以属主身份完成内容和权限准备，最后chown。
    # 0711只允许第二个UID按已知文件名访问，不允许列目录或写入。
    root.chmod(0o711)
    out = root / ".env"
    out.write_text("A='old'\n", encoding="utf-8")
    out.chmod(0o640)
    # 模块在降权前导入，不要求测试 checkout 对测试 uid 开放遍历。
    code = """
import importlib.util, os, pathlib, sys
spec = importlib.util.spec_from_file_location('isolated_env_merge', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
p = pathlib.Path(sys.argv[2])
uid, primary, shared = map(int, sys.argv[3:6])
member = sys.argv[6] == '1'
os.setgroups([shared] if member else [])
os.setgid(primary)
os.setuid(uid)
try:
    m.write_env_atomic(p, "A='new'\\n")
except PermissionError:
    assert not member
else:
    assert member
assert p.stat().st_gid == shared
assert p.stat().st_mode & 0o777 == 0o640
assert p.read_text() == ("A='new'\\n" if member else "A='old'\\n")
assert not list(p.parent.glob('.env.merge.*'))
"""
    try:
        os.chown(out, uid, shared_gid)
        os.chown(root, uid, primary_gid)
        result = subprocess.run([sys.executable, "-I", "-c", code, str(Path(env_merge.__file__).resolve()),
                                 str(out), str(uid), str(primary_gid), str(shared_gid),
                                 "1" if shared_membership else "0"], capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        reader = "import os,pathlib,sys;os.setgroups([]);os.setgid(int(sys.argv[2]));os.setuid(24564);assert pathlib.Path(sys.argv[1]).read_text()==sys.argv[3]"
        expected = "A='new'\n" if shared_membership else "A='old'\n"
        result = subprocess.run([sys.executable, "-I", "-c", reader, str(out), str(shared_gid), expected],
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
    finally:
        # CAP_CHOWN不要求文件属主；先恢复目录，root才可列举并清理所有失败残留。
        os.chown(root, original.st_uid, original.st_gid)
        root.chmod(0o700)
        for artifact in root.iterdir():
            os.chown(artifact, original.st_uid, original.st_gid)
            artifact.chmod(0o600)


def test_write_env_atomic_nonroot_does_not_chown(tmp_path, monkeypatch):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")
    monkeypatch.setattr(env_merge.os, "geteuid", lambda: 1000)

    def unexpected(fd, uid, gid):
        pytest.fail("non-root writer must not require chown privileges")

    monkeypatch.setattr(env_merge.os, "fchown", unexpected)
    env_merge.write_env_atomic(out, "A='new'\n")
    assert out.read_text(encoding="utf-8") == "A='new'\n"


def _text_through_fd(fd: int) -> str:
    """经 fd 读出整个文件，读完把读写位置放回原处。"""
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = bytearray()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.extend(chunk)
    finally:
        os.lseek(fd, position, os.SEEK_SET)
    return bytes(chunks).decode("utf-8").replace("\r\n", "\n")


def _recording_os(monkeypatch, fsync=None):
    """env_merge 专用的 os 替身：记录 fsync / replace 的先后，其余沿用真实实现。"""
    from types import SimpleNamespace

    real_os = env_merge.os
    events = []
    fake_os = SimpleNamespace(**vars(real_os))

    def sync(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            kind, events_now = "dir", [("fsync", "dir", (info.st_dev, info.st_ino))]
        else:
            kind, events_now = "file", [("fsync", "file", _text_through_fd(fd))]
        events.extend(events_now)
        if fsync is not None:
            fsync(kind)
        try:
            real_os.fsync(fd)  # 真实落盘；所在文件系统不支持时用例在此暴露
        except OSError as exc:
            events[-1] = (events[-1][0], events[-1][1], f"real fsync failed: errno {exc.errno}")
            raise

    def replace(src, dst):
        events.append(("replace", os.path.basename(os.fsdecode(src)),
                       os.path.basename(os.fsdecode(dst))))
        real_os.replace(src, dst)

    fake_os.fsync = sync
    fake_os.replace = replace
    monkeypatch.setattr(env_merge, "os", fake_os)
    return events


def test_write_env_atomic_fsyncs_new_content_before_replace_then_syncs_directory(tmp_path, monkeypatch):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")
    events = _recording_os(monkeypatch)
    env_merge.write_env_atomic(out, "A='new'\nB='中文'\n")
    assert out.read_text(encoding="utf-8") == "A='new'\nB='中文'\n"
    assert not list(tmp_path.glob(".env.merge.*"))
    # #173：fsync 必须在内容刷出之后、rename 之前，否则落盘的可能是空文件或旧内容。
    assert events[0] == ("fsync", "file", "A='new'\nB='中文'\n")
    assert events[1][0] == "replace" and events[1][1].startswith(".env.merge.")
    assert events[1][2] == ".env"
    # rename 本身也要落盘，否则断电后这次替换可能回退成旧文件。
    if os.name == "posix":
        here = tmp_path.stat()
        assert events[2:] == [("fsync", "dir", (here.st_dev, here.st_ino))]
    else:
        assert events[2:] == []


def test_write_env_atomic_fsync_failure_keeps_old_config(tmp_path, monkeypatch):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")

    def fail(kind):
        if kind == "file":
            raise OSError(errno.EIO, "fsync")

    events = _recording_os(monkeypatch, fsync=fail)
    with pytest.raises(OSError):
        env_merge.write_env_atomic(out, "A='new'\n")
    assert out.read_text(encoding="utf-8") == "A='old'\n"
    assert not [event for event in events if event[0] == "replace"]
    assert not list(tmp_path.glob(".env.merge.*"))


@pytest.mark.parametrize("code", sorted(env_merge._FSYNC_UNSUPPORTED))
def test_write_env_atomic_unsupported_fsync_still_replaces(tmp_path, monkeypatch, code):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")

    def refuse(kind):
        if kind == "file":
            raise OSError(code, "fsync unsupported")

    _recording_os(monkeypatch, fsync=refuse)
    env_merge.write_env_atomic(out, "A='new'\n")
    assert out.read_text(encoding="utf-8") == "A='new'\n"
    assert not list(tmp_path.glob(".env.merge.*"))


@pytest.mark.skipif(os.name != "posix", reason="requires directory fsync")
def test_write_env_atomic_directory_fsync_failure_does_not_fail_save(tmp_path, monkeypatch):
    out = tmp_path / ".env"
    out.write_text("A='old'\n", encoding="utf-8")

    def fail(kind):
        if kind == "dir":
            raise OSError(errno.EIO, "fsync")

    events = _recording_os(monkeypatch, fsync=fail)
    env_merge.write_env_atomic(out, "A='new'\n")
    assert out.read_text(encoding="utf-8") == "A='new'\n"
    assert [event[0] for event in events] == ["fsync", "replace", "fsync"]
    assert not list(tmp_path.glob(".env.merge.*"))


def test_read_installed_version(tmp_path):
    p = tmp_path / ".env"
    env_merge.write_env_atomic(p, env_merge.render_env(DESIRED))
    assert env_merge.read_installed_version(p) == "1.1.0"
    assert env_merge.read_installed_version(tmp_path / "missing.env") == ""


# ------------------------------------------------------------ lxmusic merge ---

def test_ensure_prefix_defaults_adds_missing_lx_keys():
    kv, added = env_merge.ensure_prefix_defaults([("FNMUSIC_HOME", "/x")])
    m = dict(kv)
    assert m["FNMUSIC_LX_ENABLED"] == "true"
    assert m["FNMUSIC_LX_URL"] == "http://127.0.0.1:8772"
    assert added == [key for key, _ in env_merge.LX_DEFAULTS]


def test_ensure_prefix_defaults_preserves_existing_lx_values():
    existing = [("FNMUSIC_LX_ENABLED", "false"), ("FNMUSIC_LX_URL", "http://nas:8772")]
    kv, added = env_merge.ensure_prefix_defaults(existing)
    assert added == ["FNMUSIC_LX_AUTO_SWITCH", "FNMUSIC_LX_PLATFORM_PREFERRED", "FNMUSIC_LX_SOURCE_ORDER"]
    assert all(dict(kv)[key] == value for key, value in existing)
    repeated, newly_added = env_merge.ensure_prefix_defaults(kv)
    assert repeated == kv and newly_added == []


def test_render_env_includes_lx_comment():
    text = env_merge.render_env(
        env_merge.LX_DEFAULTS,
        comments={k: env_merge.LX_COMMENT for k, _ in env_merge.LX_DEFAULTS},
    )
    assert env_merge.LX_COMMENT in text
    # 直接用 render -> 再 parse 验证注释不干扰解析
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
        f.write(text)
        path = f.name
    kv2, _ = env_merge.parse_env_file(Path(path))
    assert dict(kv2)["FNMUSIC_LX_URL"] == "http://127.0.0.1:8772"


def test_cli_merge_auto_adds_lx_config(tmp_path):
    """CLI 合并时自动识别并补齐 FNMUSIC_LX_* 配置，且带注释。"""
    existing = tmp_path / ".env"
    existing.write_text(
        "FNMUSIC_LX_ENABLED='false'\nFNMUSIC_HOME='/custom'\n",
        encoding="utf-8",
    )
    desired = tmp_path / "desired.env"
    env_merge.write_env_atomic(desired, env_merge.render_env(DESIRED))
    rc = env_merge.main(
        [
            "--existing", str(existing),
            "--desired", str(desired),
            "--output", str(existing),
            "--explicit", "FNMUSIC_VERSION",
        ]
    )
    assert rc == 0
    text = existing.read_text(encoding="utf-8")
    kv, _ = env_merge.parse_env_file(existing)
    m = dict(kv)
    # 用户已显式关闭 lx -> 不被覆盖
    assert m["FNMUSIC_LX_ENABLED"] == "false"
    # 缺失的 FNMUSIC_LX_URL 被安全补齐，且带注释
    assert m["FNMUSIC_LX_URL"] == "http://127.0.0.1:8772"
    assert env_merge.LX_COMMENT in text


def test_cli_end_to_end_merge(tmp_path, capsys):
    existing = tmp_path / ".env"
    existing.write_text(
        "FNMUSIC_LLM_API_KEY='sk-old'\n"
        "FNMUSIC_HOME='/custom'\n"
        "FNMUSIC_MY_EXTRA='x'\n",
        encoding="utf-8",
    )
    desired = tmp_path / "desired.env"
    env_merge.write_env_atomic(desired, env_merge.render_env(DESIRED))
    rc = env_merge.main(
        [
            "--existing", str(existing),
            "--desired", str(desired),
            "--output", str(existing),
            "--explicit", "FNMUSIC_VERSION",
        ]
    )
    assert rc == 0
    kv, _ = env_merge.parse_env_file(existing)
    m = dict(kv)
    assert m["FNMUSIC_LLM_API_KEY"] == "sk-old"
    assert m["FNMUSIC_HOME"] == "/custom"
    assert m["FNMUSIC_MY_EXTRA"] == "x"
    assert m["FNMUSIC_CACHE_DIR"] == "/default/home/cache"
    assert m["FNMUSIC_VERSION"] == "1.1.0"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640
    summary = capsys.readouterr().err
    assert "preserved" in summary and "added" in summary


# ------------------------------------------------- 用户注释保留（回归防护） ---

def _write_desired(tmp_path):
    desired = tmp_path / "desired.env"
    env_merge.write_env_atomic(desired, env_merge.render_env(DESIRED))
    return desired


def test_cli_merge_preserves_user_comments(tmp_path):
    """升级合并不能静默丢弃用户手写的 .env 注释。"""
    existing = tmp_path / ".env"
    existing.write_text(
        "# 我的key说明（勿删）\n"
        "FNMUSIC_LLM_API_KEY='sk-old'\n"
        "# 家里网慢，等待调大\n"
        "FNMUSIC_HOME='/custom'\n",
        encoding="utf-8",
    )
    rc = env_merge.main(
        [
            "--existing", str(existing),
            "--desired", str(_write_desired(tmp_path)),
            "--output", str(existing),
            "--explicit", "FNMUSIC_VERSION",
        ]
    )
    assert rc == 0
    text = existing.read_text(encoding="utf-8")
    assert "# 我的key说明（勿删）" in text
    assert "# 家里网慢，等待调大" in text
    # 注释保留不影响键值合并本身
    kv, _ = env_merge.parse_env_file(existing)
    m = dict(kv)
    assert m["FNMUSIC_LLM_API_KEY"] == "sk-old"
    assert m["FNMUSIC_HOME"] == "/custom"


def test_cli_merge_comment_preservation_idempotent(tmp_path):
    """连续合并两次：用户注释、文件头、LX 注释都不重复堆积。"""
    existing = tmp_path / ".env"
    existing.write_text(
        "# 我的key说明（勿删）\nFNMUSIC_LLM_API_KEY='sk-old'\n",
        encoding="utf-8",
    )
    for _ in range(2):
        rc = env_merge.main(
            [
                "--existing", str(existing),
                "--desired", str(_write_desired(tmp_path)),
                "--output", str(existing),
                "--explicit", "FNMUSIC_VERSION",
            ]
        )
        assert rc == 0
    text = existing.read_text(encoding="utf-8")
    assert text.count("# 我的key说明（勿删）") == 1
    assert text.count("# generated by install.sh — do not commit") == 1
    # LX 注释只应出现在各 LX 键上方（渲染生成），不在保留区重复出现
    assert text.count(f"# {env_merge.LX_COMMENT}") == len(env_merge.LX_DEFAULTS)


def test_cli_merge_upgrade_keeps_comments_across_versions(tmp_path):
    """模拟两次版本升级：注释跨版本存续，版本号/新增键正常更新。"""
    existing = tmp_path / ".env"
    existing.write_text(
        "# 我的key说明（勿删）\nFNMUSIC_LLM_API_KEY='sk-old'\nFNMUSIC_VERSION='1.0.0'\n",
        encoding="utf-8",
    )
    # 第一次升级：v1 模板
    rc = env_merge.main(
        [
            "--existing", str(existing),
            "--desired", str(_write_desired(tmp_path)),
            "--output", str(existing),
            "--explicit", "FNMUSIC_VERSION",
        ]
    )
    assert rc == 0

    assert dict(env_merge.parse_env_file(existing)[0])["FNMUSIC_VERSION"] == "1.1.0"

    # 第二次升级：v2 模板（新版本号 + 新增键）
    desired_v2 = tmp_path / "desired_v2.env"
    upgraded = [(key, "1.2.0" if key == "FNMUSIC_VERSION" else value) for key, value in DESIRED]
    env_merge.write_env_atomic(
        desired_v2, env_merge.render_env(upgraded + [("FNMUSIC_NEW_KEY", "x")])
    )
    rc = env_merge.main(
        [
            "--existing", str(existing),
            "--desired", str(desired_v2),
            "--output", str(existing),
            "--explicit", "FNMUSIC_VERSION",
        ]
    )
    assert rc == 0

    text = existing.read_text(encoding="utf-8")
    kv, _ = env_merge.parse_env_file(existing)
    m = dict(kv)
    assert "# 我的key说明（勿删）" in text
    assert m["FNMUSIC_LLM_API_KEY"] == "sk-old"
    assert m["FNMUSIC_NEW_KEY"] == "x"
    assert m["FNMUSIC_VERSION"] == "1.2.0"
