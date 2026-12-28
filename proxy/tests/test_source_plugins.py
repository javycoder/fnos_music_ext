"""第三方音乐源的安装 / 卸载命令（proxy/source_plugins.py 与 sourcectl.sh）。

不出网：插件用参考假音乐源（fixtures/reference_source），冒烟检查临时起真实启动器
子进程，只访问 127.0.0.1 的空闲端口。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from proxy import source_plugins as sp
from proxy.music_source import SourceRegistry
from proxy.music_source.errors import ManifestError

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "reference_source"


def _make_plugin(root: Path, source_id: str = "qqmusic", *, manifest_patch: dict | None = None,
                 module_suffix: str = "", copy_source: bool = True) -> Path:
    target = root / source_id
    target.mkdir(parents=True)
    manifest = json.loads((FIXTURE / "manifest.json").read_text(encoding="utf-8"))
    manifest.update(id=source_id, runtime={"kind": "python", "entry": "reference_source.app:app"})
    if manifest_patch:
        manifest.update(manifest_patch)
    (target / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if copy_source:
        shutil.copytree(FIXTURE / "reference_source", target / "reference_source",
                        ignore=shutil.ignore_patterns("__pycache__"))
    if module_suffix:
        with open(target / "reference_source" / "app.py", "a", encoding="utf-8") as fp:
            fp.write(module_suffix)
    return target


def _zip_dir(folder: Path, archive: Path) -> Path:
    with zipfile.ZipFile(archive, "w") as zf:
        for path in folder.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(folder))
    return archive


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离的 .env 与数据目录；插件依赖 Python = 当前解释器（便携 Python 亦可用）。"""
    env_file = tmp_path / ".env"
    env_file.write_text("FNMUSIC_WEBUI_ENABLED=true\n", encoding="utf-8")
    data = tmp_path / "sources-data"
    monkeypatch.setenv("FNMUSIC_SOURCE_PYTHON", sys.executable)
    monkeypatch.delenv("REFERENCE_NOT_READY", raising=False)
    return {"env_file": str(env_file), "data_root": str(data), "env_path": env_file,
            "data": data, "tmp": tmp_path}


class _Run:
    """假 subprocess.run：pip 调用按脚本返回；其它交给真实 run（启动器子进程用 Popen，不经这里）。"""

    def __init__(self, code: int = 0, out: str = ""):
        self.code = code
        self.out = out
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        return subprocess.CompletedProcess(args, self.code, stdout=self.out, stderr=self.out)


# ---------------------------------------------------------------- 安装 ----

def test_install_from_directory_places_files_and_smoke_checks(env):
    plugin = _make_plugin(env["tmp"] / "pkg")
    result = sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])
    assert result["id"] == "qqmusic" and result["upgraded"] is False
    installed = env["data"] / "music-sources" / "qqmusic"
    assert (installed / "manifest.json").is_file() and (installed / "reference_source" / "app.py").is_file()
    assert (installed / ".installed").is_file()
    # 安装后注册表立即看到（revision 变化），不需要重启
    registry = SourceRegistry(data_root=env["data_root"])
    entry = registry.get("qqmusic")
    assert entry is not None and entry.selectable and entry.manifest.version == "0.1.0"
    # 各目录卫生：暂存目录不残留
    assert [p.name for p in (env["data"] / "music-sources").iterdir()] == ["qqmusic"]


def test_install_from_zip_and_reinstall_upgrades(env):
    plugin = _make_plugin(env["tmp"] / "pkg")
    archive = _zip_dir(plugin, env["tmp"] / "qqmusic.zip")
    first = sp.install(str(archive), env_file=env["env_file"], data_root=env["data_root"])
    assert first["upgraded"] is False
    # 仓库 zip 常见形态：清单在唯一顶层目录里
    nested = env["tmp"] / "nested"
    _make_plugin(nested / "fnmusic-qqmusic-source", manifest_patch={"version": "0.2.0"})
    archive2 = _zip_dir(nested / "fnmusic-qqmusic-source", env["tmp"] / "qqmusic-v2.zip")
    second = sp.install(str(archive2), env_file=env["env_file"], data_root=env["data_root"])
    assert second["upgraded"] is True and second["version"] == "0.2.0"
    assert SourceRegistry(data_root=env["data_root"]).get("qqmusic").manifest.version == "0.2.0"


def test_install_downloads_from_url(env):
    import http.server
    import threading

    plugin = _make_plugin(env["tmp"] / "pkg")
    archive = _zip_dir(plugin, env["tmp"] / "qqmusic.zip")

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(env["tmp"]), **kwargs)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/qqmusic.zip"
        result = sp.install(url, env_file=env["env_file"], data_root=env["data_root"])
        assert result["id"] == "qqmusic"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("source_id", ["netease", "musicdl", "lxmusic", "official", "host"])
def test_install_rejects_builtin_and_reserved_ids(env, source_id):
    plugin = _make_plugin(env["tmp"] / "pkg", source_id)
    with pytest.raises(sp.SourcePluginError, match="冲突|保留"):
        sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])


def test_install_rejects_manifest_without_main_source_capabilities(env):
    plugin = _make_plugin(env["tmp"] / "pkg", manifest_patch={"capabilities": ["lyric"]})
    with pytest.raises(sp.SourcePluginError, match="search \\+ stream"):
        sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])
    assert not (env["data"] / "music-sources" / "qqmusic").exists()


def test_install_rejects_zip_path_traversal_and_symlinks(env):
    evil = env["tmp"] / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../escape.txt", "x")
    with pytest.raises(sp.SourcePluginError, match="越界|不安全"):
        sp.install(str(evil), env_file=env["env_file"], data_root=env["data_root"])
    link_zip = env["tmp"] / "link.zip"
    with zipfile.ZipFile(link_zip, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, "/etc/passwd")
    with pytest.raises(sp.SourcePluginError, match="符号链接"):
        sp.install(str(link_zip), env_file=env["env_file"], data_root=env["data_root"])
    assert not (env["tmp"] / "escape.txt").exists()


def test_install_rejects_broken_requirements_install_and_rolls_back(env):
    plugin = _make_plugin(env["tmp"] / "pkg")
    (plugin / "requirements.txt").write_text("some-package-that-does-not-exist==9.9\n", encoding="utf-8")
    runner = _Run(code=1, out="ERROR: No matching distribution found for some-package-that-does-not-exist")
    with pytest.raises(sp.SourcePluginError, match="依赖安装失败"):
        sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"], run=runner)
    assert len(runner.calls) == len(sp._pip_indexes({}))  # 主索引 + 备用镜像 + 官方
    assert runner.calls[0][-1] == "https://pypi.org/simple" or "@" not in runner.calls[0][-1]
    assert not (env["data"] / "music-sources" / "qqmusic").exists()
    assert [p.name for p in (env["data"] / "music-sources").iterdir() if not p.name.startswith(".")] == []


def test_install_requirements_success_writes_fingerprint(env):
    plugin = _make_plugin(env["tmp"] / "pkg")
    (plugin / "requirements.txt").write_text("# nothing real\n", encoding="utf-8")
    # 至少一行有效需求才走 pip 分支；用假 run 模拟安装成功
    (plugin / "requirements.txt").write_text("fake-dep>=1\n", encoding="utf-8")
    runner = _Run(code=0)
    result = sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"], run=runner)
    assert result["id"] == "qqmusic" and len(runner.calls) == 1
    installed = env["data"] / "music-sources" / "qqmusic"
    assert (installed / ".lib").is_dir() and (installed / sp.FINGERPRINT_FILE).is_file()
    # 指纹不匹配（Python 版本或 requirements 变了）→ 需要重装；一致则跳过
    assert sp._needs_deps(sys.executable, installed / ".lib", installed / "requirements.txt") is False
    (installed / "requirements.txt").write_text("fake-dep>=2\n", encoding="utf-8")
    assert sp._needs_deps(sys.executable, installed / ".lib", installed / "requirements.txt") is True


def test_install_smoke_failure_rolls_back_and_preserves_previous_version(env, monkeypatch):
    plugin = _make_plugin(env["tmp"] / "pkg", manifest_patch={"version": "1.0.0"})
    sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])
    # 新版健康检查一直不就绪（插件在依赖未就绪时须返回 503）
    plugin2 = _make_plugin(env["tmp"] / "pkg2", manifest_patch={"version": "2.0.0"})
    monkeypatch.setenv("REFERENCE_NOT_READY", "1")
    original = sp.SMOKE_TIMEOUT_S
    monkeypatch.setattr(sp, "SMOKE_TIMEOUT_S", 3.0)
    try:
        old_marker = sp.smoke_check.__defaults__
        monkeypatch.setitem(sp.smoke_check.__kwdefaults__, "timeout", 3.0)
        with pytest.raises(sp.SourcePluginError, match="冒烟检查"):
            sp.install(str(plugin2), env_file=env["env_file"], data_root=env["data_root"])
    finally:
        sp.SMOKE_TIMEOUT_S = original
    # 回滚：上一版完好
    entry = SourceRegistry(data_root=env["data_root"]).get("qqmusic")
    assert entry is not None and entry.manifest.version == "1.0.0"
    assert [p.name for p in (env["data"] / "music-sources").iterdir()] == ["qqmusic"]


def test_smoke_check_rejects_manifest_reported_by_another_source(env, monkeypatch):
    """槽位上自报的清单 id / version 与安装包不一致：冒烟检查拒绝。"""
    from proxy.music_source.manifest import validate_manifest
    manifest = validate_manifest(json.loads((FIXTURE / "manifest.json").read_text(encoding="utf-8")))
    assert sp._contract_problem(manifest, {**manifest.raw, "id": "someone-else"}) == "清单 id 与安装包不一致（'someone-else' != 'reference'）"
    assert sp._contract_problem(manifest, {**manifest.raw, "version": "9.9.9"}) == "清单 version 与安装包不一致（'9.9.9' != '0.1.0'）"
    assert sp._contract_problem(manifest, manifest.raw) == ""
    assert sp._contract_problem(manifest, []) != ""

    # 真实路径：启动器的清单来自安装目录，所以要把另一份清单放到槽位上才会不一致——
    # 用伪造的“清单被替换”场景验证 smoke_check 自身的核对（REFERENCE_ID 只影响插件内部路由，
    # 外层 /source/v1/manifest 由启动器代答）。
    monkeypatch.setitem(sp.smoke_check.__kwdefaults__, "timeout", 5.0)
    plugin = _make_plugin(env["tmp"] / "pkg")
    original = sp._contract_problem
    monkeypatch.setattr(sp, "_contract_problem", lambda m, d: "清单 version 不一致（'x' != 'y'）")
    try:
        with pytest.raises(sp.SourcePluginError, match="清单不一致"):
            sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])
    finally:
        monkeypatch.setattr(sp, "_contract_problem", original)
    assert not (env["data"] / "music-sources" / "qqmusic").exists()


def test_install_rejects_broken_entry_module(env):
    plugin = _make_plugin(env["tmp"] / "pkg", manifest_patch={"runtime": {"kind": "python", "entry": "no_such_mod:app"}})
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setitem(sp.smoke_check.__kwdefaults__, "timeout", 8.0)
    try:
        with pytest.raises(sp.SourcePluginError, match="插件启动失败"):
            sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])
    finally:
        monkeypatch.undo()
    assert not (env["data"] / "music-sources" / "qqmusic").exists()


# ---------------------------------------------------------------- 卸载 ----

def _install_ok(env, source_id="qqmusic"):
    plugin = _make_plugin(env["tmp"] / f"pkg-{source_id}", source_id)
    sp.install(str(plugin), env_file=env["env_file"], data_root=env["data_root"])
    state = env["data"] / "source-state" / source_id
    state.mkdir(parents=True, exist_ok=True)
    (state / "credentials.json").write_text("{}", encoding="utf-8")
    return env["data"] / "music-sources" / source_id, state


def test_uninstall_refuses_builtin(env):
    with pytest.raises(sp.SourcePluginError, match="内置音源"):
        sp.uninstall("netease", env_file=env["env_file"], data_root=env["data_root"])


def test_uninstall_non_current_keeps_env_and_state(env, monkeypatch):
    target, state = _install_ok(env)
    env["env_path"].write_text("FNMUSIC_WEBUI_ENABLED=true\nFNMUSIC_SOURCE=netease\n", encoding="utf-8")
    stops: list[str] = []
    monkeypatch.setattr(sp, "_control_process", lambda env_, action, program="source-plugin": stops.append(action) or (True, ""))
    result = sp.uninstall("qqmusic", env_file=env["env_file"], data_root=env["data_root"])
    assert result["was_current"] is False and result["state_kept"] is True
    assert not target.exists() and state.exists()
    assert "FNMUSIC_SOURCE=netease" in env["env_path"].read_text(encoding="utf-8")
    assert "stop" in stops  # 只是停槽位，防止已加载的插件进程残留
    assert SourceRegistry(data_root=env["data_root"]).get("qqmusic") is None


def test_uninstall_current_clears_authoritative_key_and_stops_slot(env, monkeypatch):
    target, state = _install_ok(env)
    env["env_path"].write_text("FNMUSIC_WEBUI_ENABLED=true\nFNMUSIC_SOURCE=qqmusic\n", encoding="utf-8")
    actions: list[str] = []
    monkeypatch.setattr(sp, "_control_process", lambda env_, action, program="source-plugin": actions.append(action) or (True, ""))
    result = sp.uninstall("qqmusic", env_file=env["env_file"], data_root=env["data_root"])
    assert result["was_current"] is True
    text = env["env_path"].read_text(encoding="utf-8")
    assert "FNMUSIC_SOURCE=''\n" in text and "FNMUSIC_WEBUI_ENABLED=true" in text
    assert "stop" in actions and not target.exists() and state.exists()


def test_uninstall_does_not_stop_another_plugin(env, monkeypatch):
    _install_ok(env, "qqmusic")
    target, _ = _install_ok(env, "other")
    env["env_path"].write_text("FNMUSIC_SOURCE=qqmusic\n", encoding="utf-8")
    monkeypatch.setattr(sp, "_control_process", lambda *args: pytest.fail("误停当前音乐源"))
    sp.uninstall("other", env_file=env["env_file"], data_root=env["data_root"])
    assert not target.exists()
    assert sp.info("qqmusic", data_root=env["data_root"], env_file=env["env_file"])["enabled"]


def test_registry_does_not_publish_incomplete_installations(env):
    registry = SourceRegistry(data_root=env["data_root"])
    previous = registry.revision()
    for name in (".qqmusic.staging-42", ".qqmusic.previous-42"):
        (env["data"] / "music-sources" / name).mkdir(parents=True)
    assert registry.revision() == previous
    assert all(entry.builtin for entry in registry.entries().values())


def test_uninstall_purge_deletes_state(env, monkeypatch):
    target, state = _install_ok(env)
    monkeypatch.setattr(sp, "_control_process", lambda *a, **k: (True, ""))
    sp.uninstall("qqmusic", purge=True, env_file=env["env_file"], data_root=env["data_root"])
    assert not target.exists() and not state.exists()


def test_uninstall_unknown_raises(env):
    with pytest.raises(sp.SourcePluginError, match="找不到"):
        sp.uninstall("ghost", env_file=env["env_file"], data_root=env["data_root"])


# ---------------------------------------------------------------- 升级与插件进程 ----

def test_upgrade_of_current_source_restarts_the_slot(env, monkeypatch, capsys):
    """升级的正是当前音源：新版本通过冒烟检查后重启插件进程，运行中的进程才换成新版。"""
    _install_ok(env)
    env["env_path"].write_text("FNMUSIC_SOURCE=qqmusic\n", encoding="utf-8")
    plugin = _make_plugin(env["tmp"] / "pkg-v2", manifest_patch={"version": "0.2.0"})
    actions: list[str] = []
    monkeypatch.setattr(sp, "_control_process", lambda env_, action, program="source-plugin": actions.append(action) or (True, ""))
    assert sp.main(["--env-file", env["env_file"], "--data-root", env["data_root"], "install", str(plugin)]) == 0
    out = capsys.readouterr().out
    assert actions == ["restart"]
    assert "已安装 qqmusic 0.2.0" in out and "已重启插件进程" in out
    assert "不会自动启用" not in out  # 它已经是当前音源，再说「去管理页选中」是误导


def test_upgrade_of_current_source_reports_a_failed_restart(env, monkeypatch):
    """重启不了（开发机上没有 supervisorctl）：安装照常成功，但明确提示新版本还没生效。"""
    _install_ok(env)
    env["env_path"].write_text("FNMUSIC_SOURCE=qqmusic\n", encoding="utf-8")
    monkeypatch.setattr(sp, "_control_process", lambda *a, **k: (False, "找不到 supervisorctl"))
    lines: list[str] = []
    result = sp.install(str(_make_plugin(env["tmp"] / "pkg-v2")), env_file=env["env_file"],
                        data_root=env["data_root"], log=lines.append)
    assert result["upgraded"] is True and result["restarted"] is False
    assert any("没有重启成功" in line and "找不到 supervisorctl" in line for line in lines)


def test_install_of_non_current_source_leaves_the_slot_alone(env, monkeypatch):
    """装的不是当前音源：不碰正在运行的插件进程。"""
    _install_ok(env)
    env["env_path"].write_text("FNMUSIC_SOURCE=netease\n", encoding="utf-8")
    actions: list[str] = []
    monkeypatch.setattr(sp, "_control_process", lambda env_, action, program="source-plugin": actions.append(action) or (True, ""))
    result = sp.install(str(_make_plugin(env["tmp"] / "pkg-v2")), env_file=env["env_file"], data_root=env["data_root"])
    assert result["upgraded"] is True and result["restarted"] is None and actions == []


def test_list_and_info_reflect_registry_and_enabled_state(env, capsys):
    _install_ok(env)
    env["env_path"].write_text("FNMUSIC_SOURCE=qqmusic\n", encoding="utf-8")
    rows = {row["id"]: row for row in sp.list_sources(env_file=env["env_file"], data_root=env["data_root"])}
    assert {"netease", "musicdl", "lxmusic", "qqmusic"} <= set(rows)
    assert rows["qqmusic"]["builtin"] is False and rows["qqmusic"]["enabled"] is True
    assert rows["netease"]["enabled"] is False
    assert sp.info("qqmusic", env_file=env["env_file"], data_root=env["data_root"])["enabled"] is True
    assert sp.main(["--env-file", env["env_file"], "--data-root", env["data_root"], "list"]) == 0
    out = capsys.readouterr().out
    assert "qqmusic" in out and "内置" in out and "第三方" in out


def test_cli_install_and_uninstall_return_codes(env, monkeypatch, capsys):
    plugin = _make_plugin(env["tmp"] / "pkg")
    monkeypatch.setattr(sp, "_control_process", lambda *a, **k: (True, ""))
    assert sp.main(["--env-file", env["env_file"], "--data-root", env["data_root"], "install", str(plugin)]) == 0
    assert "不会自动启用" in capsys.readouterr().out
    assert sp.main(["--env-file", env["env_file"], "--data-root", env["data_root"], "uninstall", "musicdl"]) == 1
    assert "内置音源" in capsys.readouterr().err
    assert sp.main(["--env-file", env["env_file"], "--data-root", env["data_root"], "uninstall", "qqmusic"]) == 0


# ---------------------------------------------------------------- 启动器与 sourcectl ----

def test_launcher_idle_mode_answers_healthz_503(tmp_path):
    """槽位启动器：没给插件目录且没有第三方音源时进入空闲模式，不进任何插件。"""
    sys.path.insert(0, str(REPO / "container"))
    try:
        import run_source_plugin as launcher
    finally:
        sys.path.remove(str(REPO / "container"))
    # 直接验证 idle_app ASGI 契约（不启动 uvicorn）
    import asyncio

    messages: list[dict] = []

    async def send(msg):
        messages.append(msg)

    async def receive():
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "path": "/healthz", "headers": [], "query_string": b""}
    asyncio.run(launcher.idle_app(scope, receive, send))
    assert messages[0]["status"] == 503 and json.loads(messages[1]["body"])["idle"] is True
    messages.clear()
    scope["path"] = "/source/v1/search"
    asyncio.run(launcher.idle_app(scope, receive, send))
    assert messages[0]["status"] == 404


def _shell_env(extra: dict | None = None) -> dict:
    keep = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC", "WINDIR", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA")
    env = {key: value for key, value in os.environ.items() if key.upper() in keep or key.startswith("MSYS")}
    env.update(extra or {})
    return env


def test_sourcectl_sh_help_and_usage(tmp_path):
    proc = subprocess.run(["bash", str(REPO / "sourcectl.sh"), "--help"], capture_output=True, text=True,
                          env=_shell_env(), timeout=30)
    assert proc.returncode == 0 and "install" in proc.stdout and "uninstall" in proc.stdout
    proc = subprocess.run(["bash", str(REPO / "sourcectl.sh"), "--base", str(tmp_path)],
                          capture_output=True, text=True, env=_shell_env(), timeout=30)
    assert proc.returncode == 2 and "缺少子命令" in proc.stderr


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("archive", [True, False])
def test_sourcectl_docker_installs_from_host_path(env, running, archive):
    """Docker 只能读容器内路径。用真实安装器接收宿主传过来的包，不共享插件目录。"""
    plugin = _make_plugin(env["tmp"] / "outside repo")
    source = _zip_dir(plugin, env["tmp"] / "test package.zip") if archive else plugin
    stub = env["tmp"] / "docker"
    stub.write_text(
        f'#!{sys.executable}\n'
        'import os, sys\n'
        'args = sys.argv[1:]\n'
        'if args[0] in ("info", "container"):\n'
        '    if "-f" in args:\n'
        f'        print("{str(running).lower()}")\n'
        '    sys.exit(0)\n'
        f'assert args[0] == "{"exec" if running else "run"}", args\n'
        'source = args[args.index("install") + 1]\n'
        f'assert source != {str(source)!r}, "容器无法打开宿主机路径"\n'
        f'os.execv(sys.executable, [sys.executable, {str(REPO / "proxy/source_plugins.py")!r},\n'
        f'    "--data-root", {env["data_root"]!r}, "--env-file", {env["env_file"]!r}, "install", source])\n',
        encoding="utf-8")
    stub.chmod(0o755)
    result = subprocess.run(
        ["bash", str(REPO / "sourcectl.sh"), "install", str(source)],
        capture_output=True, text=True, timeout=45,
        env=_shell_env({"PATH": f"{stub.parent}:{os.environ['PATH']}", "FNMUSIC_HOME": str(env["tmp"])}))
    assert result.returncode == 0, result.stderr
    assert SourceRegistry(data_root=env["data_root"]).get("qqmusic").selectable


def test_sourcectl_isolated_uninstall_never_controls_host(env):
    target, state = _install_ok(env)
    marker = env["tmp"] / "host-called"
    ctl = env["tmp"] / "supervisorctl"
    ctl.write_text(f'#!/bin/sh\ntouch "{marker}"\n', encoding="utf-8")
    ctl.chmod(0o755)
    env["env_path"].write_text("FNMUSIC_SOURCE=qqmusic\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(REPO / "sourcectl.sh"), "--base", str(env["tmp"]), "uninstall", "qqmusic"],
        capture_output=True, text=True, timeout=30,
        env=_shell_env({"FNMUSIC_SUPERVISORCTL": str(ctl)}))
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert not target.exists() and state.exists()


def test_sourcectl_sh_list_uses_isolated_base(env, tmp_path):
    """--base 指向隔离目录时走原生/仓库回退路径，不碰 docker 与生产数据。"""
    base = tmp_path / "base"
    (base / "sources-data").mkdir(parents=True)
    (base / ".env").write_text("FNMUSIC_MUSICDL_ENABLED=true\n", encoding="utf-8")
    # 无 docker、无 venv：回退到本机 python3？测试环境可能没有 PATH 上的 python3 → 用桩替代
    stub = tmp_path / "bin"
    stub.mkdir()
    py = stub / "python3"
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    py.chmod(0o755)
    docker = stub / "docker"
    docker.write_text('#!/bin/sh\necho true\n', encoding="utf-8")
    docker.chmod(0o755)
    proc = subprocess.run(["bash", str(REPO / "sourcectl.sh"), "--base", str(base), "list"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=_shell_env({"PATH": f"{stub}:{os.environ.get('PATH', '')}",
                                          "PYTHONIOENCODING": "utf-8",
                                          "FNMUSIC_CONTAINER_NAME": "no-such-container-xyz"}), timeout=60)
    # 容器不存在、venv 不存在时回退到仓库检出（本仓库）的 python3
    assert proc.returncode == 0, proc.stderr
    assert "musicdl" in proc.stdout and "内置" in proc.stdout
