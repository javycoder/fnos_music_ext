"""fpk 应用中心生命周期钩子行为测试（执行真脚本 + PATH 桩）。

test_fpk_pack.py 只做静态结构断言；本文件把 packaging/fpk/cmd/ 的真实脚本
复制进沙箱目录执行，全部外部命令（install.sh/restore.sh/extend.sh/
systemctl/docker/tar/readlink）用 PATH 桩替代，验证各钩子的可观测行为：

- _common：repo 目录三候选定位与优先级、.env 布尔→--sources 推导、数据项通配
- install_init：Docker/官方 socket 两项硬预检
- install_callback：向导答案→install.sh 参数映射（默认回退/必填校验/失败透传）
- upgrade_init：升级前数据 tar 备份（成功内容/失败中止清理）+ 失效 unit 自愈清理
- upgrade_callback：备份恢复→按 .env 推导音源→重跑安装→删备份
- uninstall_init：先还原官方直连（失败降级强制清理，永不阻断卸载），再归档数据
- uninstall_callback：兜底清理永不失败
- main：应用中心 start/stop/status 的退出码契约

不触碰真实 /var/run、/etc、/vol* 与宿主 docker/systemd。
"""

import os
import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CMD_SRC = REPO_ROOT / "packaging" / "fpk" / "cmd"
BASH = shutil.which("bash")
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from proxy.env_merge import parse_env_file, render_env

# 沙箱 PATH 需要的真实工具白名单（cmd 脚本内部使用；docker/systemctl/readlink
# 按测试意图用桩覆盖，tar 在需要验证备份内容时用真 tar、需要故障注入时用桩覆盖）
REAL_TOOLS = ("dirname", "mkdir", "cp", "mv", "rm", "tar", "gzip", "date", "grep",
              "sed", "ls", "tail", "cat", "chmod", "head", "tr", "cut", "tee",
              "readlink", "python3")

INSTALLER_STUB = """#!/bin/bash
printf '%s\\n' "$*" >> "${STUB_INSTALL_LOG}"
exit "${STUB_INSTALL_RC:-0}"
"""

EXTEND_STUB = """#!/bin/bash
printf 'extend\\n' >> "${STUB_INSTALL_LOG}"
exit "${STUB_EXTEND_RC:-0}"
"""

RESTORE_STUB = """#!/bin/bash
printf 'restore %s\\n' "$*" >> "${STUB_INSTALL_LOG}"
exit "${STUB_RESTORE_RC:-0}"
"""


def _write_stub(bindir: Path, name: str, body: str) -> None:
    path = bindir / name
    # REAL_TOOLS 在此建立过符号链接，直接 write_text 会穿透写到宿主真实二进制
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class Sandbox:
    """沙箱应用布局：APP_ROOT/cmd（真脚本副本）+ TRIM_APPDEST/repo（假仓库）。"""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.root = tmp_path / "approot"          # = cmd/.. 即 FNMUSIC_APP_ROOT
        self.cmd = self.root / "cmd"
        self.cmd.mkdir(parents=True)
        for entry in CMD_SRC.iterdir():
            shutil.copy2(entry, self.cmd / entry.name)
        self.appdest = tmp_path / "appdest"       # TRIM_APPDEST
        self.appdest.mkdir()
        self.pkgvar = tmp_path / "pkgvar"         # TRIM_PKGVAR
        self.pkgvar.mkdir()
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        for tool in (*REAL_TOOLS, "bash"):
            real = shutil.which(tool)
            if real:
                (self.bindir / tool).symlink_to(real)
        self.install_log = tmp_path / "logs" / "install.log"
        self.install_log.parent.mkdir()
        self.durable_log = self.install_log.parent / "durable-install.log"
        self.ctl_log = tmp_path / "logs" / "systemctl.log"
        self.docker_log = tmp_path / "logs" / "docker.log"
        self.tar_log = tmp_path / "logs" / "tar.log"
        self.readlink_out = ""
        self.is_active_rc = 3

    # ---- 桩命令 ---------------------------------------------------------
    def add_docker(self, rc: int = 0) -> None:
        _write_stub(self.bindir, "docker",
                    f'#!/bin/bash\nprintf \'docker %s\\n\' "$*" >> "{self.docker_log}"\nexit {rc}\n')

    def add_systemctl(self) -> None:
        _write_stub(self.bindir, "systemctl", f"""#!/bin/bash
printf 'systemctl %s\\n' "$*" >> "{self.ctl_log}"
case "$1" in
  is-active) exit {self.is_active_rc} ;;
  *) exit 0 ;;
esac
""")

    def add_tar(self, rc: int = 0) -> None:
        # 只记录参数不落盘（避免向真实 /vol* 写归档）
        _write_stub(self.bindir, "tar",
                    f'#!/bin/bash\nprintf \'tar %s\\n\' "$*" >> "{self.tar_log}"\nexit {rc}\n')

    def add_readlink(self, out: str) -> None:
        _write_stub(self.bindir, "readlink",
                    f'#!/bin/bash\nprintf \'%s\\n\' "{out}"\n')

    # ---- 布局辅助 -------------------------------------------------------
    def make_repo(self, env_text: str | None = None, stub: str = INSTALLER_STUB,
                  with_restore: bool = False, with_compose: bool = False,
                  with_env_merge: bool = True) -> Path:
        repo = self.appdest / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        (repo / "install.sh").write_text(stub, encoding="utf-8")
        (repo / "install.sh").chmod(0o755)
        if with_env_merge:
            proxy_dir = repo / "proxy"
            proxy_dir.mkdir(exist_ok=True)
            for rel in ("__init__.py", "env_merge.py"):
                src = REPO_ROOT / "proxy" / rel
                if src.is_file():
                    shutil.copy2(src, proxy_dir / rel)
        if env_text is not None:
            (repo / ".env").write_text(env_text, encoding="utf-8")
        if with_restore:
            (repo / "restore.sh").write_text(RESTORE_STUB, encoding="utf-8")
            (repo / "restore.sh").chmod(0o755)
        if with_compose:
            (repo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        return repo

    def add_data(self, repo: Path) -> None:
        (repo / "sources-data").mkdir(exist_ok=True)
        (repo / "sources-data" / "keep.txt").write_text("data", encoding="utf-8")
        (repo / "play_history").mkdir(exist_ok=True)
        (repo / "play_history" / "u.json").write_text("[]", encoding="utf-8")

    # ---- 执行 -----------------------------------------------------------
    def env(self, **extra: str) -> dict:
        env = {
            "PATH": str(self.bindir),
            "TRIM_APPDEST": self.appdest.as_posix(),
            "TRIM_PKGVAR": self.pkgvar.as_posix(),
            "TRIM_TEMP_LOGFILE": (self.tmp / "trim-log.txt").as_posix(),
            "STUB_INSTALL_LOG": self.install_log.as_posix(),
            "FNMUSIC_DURABLE_LOG": self.durable_log.as_posix(),
            "FNMUSIC_UNIT_FILE": (self.tmp / "absent-unit.service").as_posix(),
            "FNMUSIC_DEPLOYMENT_FILE": (self.tmp / "absent-deployment").as_posix(),
            "HOME": self.tmp.as_posix(),
        }
        env.update({k: v for k, v in extra.items() if v is not None})
        return env

    def run(self, script: str, *args: str, env: dict | None = None,
            **extra: str) -> subprocess.CompletedProcess:
        target = str(self.cmd / script)
        cmd = [BASH, target, *args] if sys.platform == "win32" else [target, *args]
        return subprocess.run(cmd,
                              env=env or self.env(**extra),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)

    def bash(self, body: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([BASH, "-c", body], env=env or self.env(),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)

    def install_args(self) -> list[str]:
        if not self.install_log.exists():
            return []
        return self.install_log.read_text(encoding="utf-8").splitlines()


@pytest.fixture
def sb(tmp_path) -> Sandbox:
    return Sandbox(tmp_path)


def read(sb: Sandbox, name: str) -> str:
    return (sb.cmd / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------- _common ---

def test_common_repo_dir_precedence(sb):
    """TRIM_APPDEST/repo 优先，其次 APP_ROOT/target/repo，最后 APP_ROOT/repo。"""
    sb.make_repo(env_text="A=1")
    target = sb.root / "target" / "repo"
    target.mkdir(parents=True)
    (target / "install.sh").write_text("#!/bin/bash\ntrue\n", encoding="utf-8")
    local = sb.root / "repo"
    local.mkdir()
    (local / "install.sh").write_text("#!/bin/bash\ntrue\n", encoding="utf-8")

    script = f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\nprintf \'%s\\n\' "$FNMUSIC_REPO_DIR"\n'
    # 1) TRIM_APPDEST 命中优先
    out = sb.bash(script)
    assert out.stdout.strip() == str(sb.appdest / "repo")
    # 2) TRIM_APPDEST 空目录时回退 target/repo
    empty = sb.tmp / "emptydest"
    empty.mkdir()
    out = sb.bash(script, env=sb.env(TRIM_APPDEST=str(empty)))
    assert out.stdout.strip() == str(target)
    # 3) 全无候选（缺 install.sh 的目录不算 repo）→ FNMUSIC_REPO_DIR 为空
    (target / "install.sh").unlink()
    (local / "install.sh").unlink()
    out = sb.bash(script, env=sb.env(TRIM_APPDEST=str(empty)))
    assert out.stdout.strip() == ""


def test_common_saved_source_priority(sb):
    """.env 三布尔→--sources：musicbox > lxmusic > musicdl，未配置为空。"""
    cases = [
        ("FNMUSIC_NETEASE_ENABLED=true\n", "musicbox"),
        ("FNMUSIC_LX_ENABLED=true\n", "lxmusic"),
        ("FNMUSIC_MUSICDL_ENABLED=true\n", "musicdl"),
        # 三者并存取最高优先级，避免升级后源漂移
        ("FNMUSIC_NETEASE_ENABLED=true\nFNMUSIC_LX_ENABLED=true\nFNMUSIC_MUSICDL_ENABLED=true\n", "musicbox"),
        ("FNMUSIC_LX_ENABLED=true\nFNMUSIC_MUSICDL_ENABLED=true\n", "lxmusic"),
        ("FNMUSIC_MUSICDL_ENABLED=false\n", ""),
        ("", ""),
        # 兼容 WebUI 写入的单双引号、export 前缀与大小写
        ("FNMUSIC_LX_ENABLED='true'\n", "lxmusic"),
        ("FNMUSIC_NETEASE_ENABLED=\"true\"\n", "musicbox"),
        ("export FNMUSIC_MUSICDL_ENABLED='1'\n", "musicdl"),
        ("FNMUSIC_LX_ENABLED='yes'\n", "lxmusic"),
    ]
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_saved_source)"\n')
    for env_text, expected in cases:
        sb.make_repo(env_text=env_text or None)
        out = sb.bash(script)
        assert out.returncode == 0, out.stderr
        assert out.stdout == expected, (env_text, out.stdout)
        # 用完即弃，下一轮重建干净 repo
        shutil.rmtree(sb.appdest / "repo")


def test_common_saved_lx_url(sb):
    sb.make_repo(env_text="LX_SOURCE_URL=http://s/x.js\nOTHER=1\n")
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_saved_lx_url)"\n')
    out = sb.bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "http://s/x.js"
    # 重复键取最后一行（env_merge 增量合并的既有形态）
    sb.make_repo(env_text="LX_SOURCE_URL=http://old/x.js\nLX_SOURCE_URL=http://new/y.js\n")
    out = sb.bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "http://new/y.js"
    # 单双引号去壳与 export 前缀兼容
    sb.make_repo(env_text="export LX_SOURCE_URL='http://quoted/z.js'\n")
    out = sb.bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "http://quoted/z.js"


def test_common_saved_source_quotes_and_formats(sb, tmp_path):
    """覆盖真实 .env 引号、空白、export、重复键、大小写真值与非真值，且绝不执行命令替换。"""
    marker = tmp_path / "cmd-subst-ran"
    cases = [
        (render_env([("FNMUSIC_NETEASE_ENABLED", "true")], "test"), "musicbox"),
        (render_env([("FNMUSIC_LX_ENABLED", "true")], "test"), "lxmusic"),
        (render_env([("FNMUSIC_MUSICDL_ENABLED", "true")], "test"), "musicdl"),
        ('FNMUSIC_LX_ENABLED="TRUE"\n', "lxmusic"),
        ("FNMUSIC_NETEASE_ENABLED=true\n", "musicbox"),
        ("  export  FNMUSIC_LX_ENABLED =  ' Yes '  \n", "lxmusic"),
        ("FNMUSIC_MUSICDL_ENABLED='1'\n", "musicdl"),
        ('FNMUSIC_LX_ENABLED="on"\n', "lxmusic"),
        # 重复键以最后一次赋值为准
        (
            "FNMUSIC_LX_ENABLED='true'\n"
            "FNMUSIC_LX_ENABLED='false'\n"
            "FNMUSIC_MUSICDL_ENABLED='true'\n",
            "musicdl",
        ),
        # 非真值与恶意文本不得误判为启用或被执行
        ("FNMUSIC_LX_ENABLED='true-invalid'\n", ""),
        ("FNMUSIC_LX_ENABLED='false'\nFNMUSIC_NETEASE_ENABLED='0'\nFNMUSIC_MUSICDL_ENABLED='off'\n", ""),
        ("FNMUSIC_LX_ENABLED='no'\n", ""),
        ("FNMUSIC_LX_ENABLED=''\n", ""),
        (f"FNMUSIC_LX_ENABLED='$(touch {marker})'\n", ""),
    ]
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_saved_source)"\n')
    for env_text, expected in cases:
        sb.make_repo(env_text=env_text)
        out = sb.bash(script)
        assert out.returncode == 0, (env_text, out.stderr)
        assert out.stdout == expected, (env_text, out.stdout)
        shutil.rmtree(sb.appdest / "repo")
    assert not marker.exists()


def test_common_saved_lx_url_quotes_query_and_safety(sb, tmp_path):
    """LX_SOURCE_URL 支持单双引号/export/查询参数/空值，且不得执行命令替换。"""
    marker = tmp_path / "url-subst-ran"
    special_url = f"https://example.com/lx.js?q=$(touch {marker})&name=a'b#sec"
    cases = [
        (render_env([("LX_SOURCE_URL", "https://example.com/lx.js?token=a&v=1#frag")], "test"),
         "https://example.com/lx.js?token=a&v=1#frag"),
        ('LX_SOURCE_URL="https://example.com/a.js"\n', "https://example.com/a.js"),
        ("  export  LX_SOURCE_URL = 'https://example.com/b.js' \n", "https://example.com/b.js"),
        ("LX_SOURCE_URL='https://old/a.js'\nLX_SOURCE_URL='https://new/b.js'\n", "https://new/b.js"),
        ("LX_SOURCE_URL=''\n", ""),
        (render_env([("LX_SOURCE_URL", special_url)], "test"), special_url),
    ]
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_saved_lx_url)"\n')
    for env_text, expected in cases:
        sb.make_repo(env_text=env_text)
        out = sb.bash(script)
        assert out.returncode == 0, (env_text, out.stderr)
        assert out.stdout == expected, (env_text, out.stdout)
        shutil.rmtree(sb.appdest / "repo")
    assert not marker.exists()


def test_common_env_value_missing_vs_read_errors(sb):
    """区分缺失 .env（正常空值）与已存在 .env 读取/解码/解析器异常（非零且不泄露正文）。"""
    src_script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
                  'fnmusic_saved_source\n')
    url_script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
                  'fnmusic_saved_lx_url\n')

    # 1) .env 不存在 → 返回 0 且为空
    repo = sb.make_repo(env_text=None)
    out = sb.bash(src_script)
    assert out.returncode == 0 and out.stdout == ""
    out = sb.bash(url_script)
    assert out.returncode == 0 and out.stdout == ""

    # 2) 非法 UTF-8 → 必须失败，且不泄露敏感配置内容
    (repo / ".env").write_bytes(
        b"FNMUSIC_LX_ENABLED='true'\nFNMUSIC_INTERNAL_TOKEN='secret-do-not-leak'\n\xff\xfe\n"
    )
    for cmd_body in (src_script, url_script):
        out = sb.bash(cmd_body)
        assert out.returncode != 0
        assert "secret-do-not-leak" not in out.stdout + out.stderr

    # 3) 缺少 proxy/env_merge.py（即使从 REPO_ROOT 调用也不得误用工作目录模块）
    shutil.rmtree(repo / "proxy")
    (repo / ".env").write_text("FNMUSIC_LX_ENABLED='true'\n", encoding="utf-8")
    out = subprocess.run([BASH, "-c", src_script], env=sb.env(), cwd=REPO_ROOT,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode != 0

    # 4) .env 为目录 / 不可读 → 必须失败
    shutil.rmtree(sb.appdest / "repo")
    repo = sb.make_repo(env_text=None)
    (repo / ".env").mkdir()
    out = sb.bash(src_script)
    assert out.returncode != 0
    (repo / ".env").rmdir()
    if os.geteuid() != 0:
        (repo / ".env").write_text("FNMUSIC_LX_ENABLED='true'\n", encoding="utf-8")
        (repo / ".env").chmod(0o000)
        try:
            out = sb.bash(src_script)
            assert out.returncode != 0
        finally:
            (repo / ".env").chmod(0o600)


def test_common_data_items_only_existing(sb, tmp_path):
    repo = sb.make_repo(env_text="X=1\n")
    (repo / ".env.bak.20260101000000").write_text("X=0\n", encoding="utf-8")
    sb.add_data(repo)
    (repo / "online_favorites.json").write_text("{}", encoding="utf-8")
    # 诱饵 cwd：含有 .env.bak* 时 for 列表不得在 cwd 提前展开（曾致备份漏文件）
    decoy_cwd = tmp_path / "decoy-cwd"
    decoy_cwd.mkdir()
    (decoy_cwd / ".env.bak.FROM_CWD").write_text("", encoding="utf-8")
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_data_items)"\n')
    out = subprocess.run([BASH, "-c", script], env=sb.env(), cwd=decoy_cwd,
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    items = set(out.stdout.split())
    # 返回 repo 内真实文件名（已展开），不得带入调用方 cwd 的诱饵
    assert items == {".env", ".env.bak.20260101000000", "sources-data",
                     "play_history", "online_favorites.json"}
    assert "FROM_CWD" not in out.stdout
    assert ".env.bak*" not in items
    # 全空仓库 → 空串（后续 tar/归档直接跳过）
    shutil.rmtree(repo)
    sb.make_repo(env_text=None)
    out = sb.bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout == ""


# ------------------------------------------------------------ install_init ---

def _socket_variant(sb: Sandbox, sock: Path) -> None:
    """把 install_init 里硬编码的官方 socket 路径重定向到沙箱（逻辑不变）。"""
    text = (read(sb, "install_init")
            .replace("/var/run/trim_music.socket", str(sock))
            .replace("/var/run/trim_music_upstream.socket", str(sock) + ".upstream"))
    (sb.cmd / "install_init").write_text(text, encoding="utf-8")
    (sb.cmd / "install_init").chmod(0o755)


@pytest.fixture
def held_socket(tmp_path):
    """保持 inode 存活的临时 Unix socket（bind 后不关闭）。"""
    path = tmp_path / "trim_music.socket"
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    try:
        yield path
    finally:
        s.close()


def test_install_init_fails_without_docker(sb, tmp_path):
    _socket_variant(sb, tmp_path / "absent.sock")
    result = sb.run("install_init")
    assert result.returncode == 1
    assert "Docker" in result.stderr
    # 失败原因必须写入 TRIM_TEMP_LOGFILE（应用中心进度 UI 展示）
    assert "Docker" in (tmp_path / "trim-log.txt").read_text(encoding="utf-8")


def test_install_init_fails_without_official_socket(sb, tmp_path):
    sb.add_docker()
    _socket_variant(sb, tmp_path / "absent.sock")
    result = sb.run("install_init")
    assert result.returncode == 1
    assert "飞牛音乐" in result.stderr


def test_install_init_passes_with_both_prerequisites(sb, tmp_path, held_socket):
    sb.add_docker()
    _socket_variant(sb, held_socket)
    result = sb.run("install_init")
    assert result.returncode == 0, result.stderr


def test_install_init_fails_when_docker_daemon_not_running(sb, tmp_path, held_socket):
    sb.add_docker(rc=1)
    _socket_variant(sb, held_socket)
    result = sb.run("install_init")
    assert result.returncode == 1
    assert "Docker 服务未运行" in result.stderr


# -------------------------------------------------------- install_callback ---

def test_install_callback_defaults_invalid_source_to_musicdl(sb):
    sb.make_repo()
    result = sb.run("install_callback", wizard_sources="bogus", wizard_extend="true")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --sources musicdl --webui --adopt --extend"]


def test_install_callback_auto_source_omits_sources_arg(sb):
    """向导选择 auto 时不显式传递 --sources，由 install.sh 继承或回退。"""
    sb.make_repo()
    result = sb.run("install_callback", wizard_sources="auto", wizard_extend="true")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --webui --adopt --extend"]


def test_install_callback_empty_source_defaults_to_auto(sb):
    """向导未传递 wizard_sources 时缺省为 auto。"""
    sb.make_repo()
    result = sb.run("install_callback", wizard_extend="true")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --webui --adopt --extend"]


def test_install_callback_lx_without_url_installs_sourceless(sb):
    """向导不再索要洛雪源 URL：无值=无源安装（装后在管理页配置），不得失败。"""
    sb.make_repo()
    result = sb.run("install_callback", wizard_sources="lxmusic", wizard_lx_url="")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --sources lxmusic --webui --adopt --extend"]


def test_install_callback_lx_url_passthrough_and_extend_off(sb):
    sb.make_repo()
    result = sb.run("install_callback", wizard_sources="lxmusic",
                    wizard_lx_url="http://s/y.js", wizard_extend="false")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == [
        "--non-interactive --sources lxmusic --webui --adopt --lx-source-url http://s/y.js"]


def test_install_callback_legacy_lx_url_still_passthrough(sb):
    """旧版向导写入的向导值仍透传（升级兼容）；skip-verify 开关随向导字段一并移除。"""
    sb.make_repo()
    result = sb.run("install_callback", wizard_sources="lxmusic",
                    wizard_lx_url="http://s/y.js", wizard_lx_skip_verify="true")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == [
        "--non-interactive --sources lxmusic --webui --adopt --lx-source-url http://s/y.js --extend"]


def test_install_callback_lx_skip_verify_off_by_default(sb):
    sb.make_repo()
    result = sb.run("install_callback", wizard_sources="lxmusic",
                    wizard_lx_url="http://s/y.js", wizard_lx_skip_verify="false")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == [
        "--non-interactive --sources lxmusic --webui --adopt --lx-source-url http://s/y.js --extend"]


def test_install_callback_install_failure_tails_log(sb):
    sb.make_repo()
    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text("\n".join(f"line{i}" for i in range(1, 8)) + "\n", encoding="utf-8")
    result = sb.run("install_callback", wizard_sources="musicdl",
                    STUB_INSTALL_RC="7")
    assert result.returncode == 1
    assert "安装失败" in result.stderr
    # stderr 里带出日志尾部 5 行，应用中心 UI 可见失败原因
    for i in range(3, 8):
        assert f"line{i}" in result.stderr
    assert "line2" not in result.stderr


def test_install_callback_install_failure_surfaces_error_lines(sb):
    """安装失败：日志里的 [ERROR] 行必须进入弹窗文案（回滚会删除日志文件）。"""
    sb.make_repo()
    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text(
        "[INFO] ok step\n"
        "\033[31m[ERROR]\033[0m 洛雪源校验未通过（resolve）：源脚本解析失败\n"
        "\033[31m[ERROR]\033[0m 可更换源 URL 或勾选跳过校验\n",
        encoding="utf-8")
    result = sb.run("install_callback", wizard_sources="musicdl",
                    STUB_INSTALL_RC="7")
    assert result.returncode == 1
    # 错误行进入 stderr（fnmusic_fail），tail 原始日志允许带色码
    assert "洛雪源校验未通过（resolve）" in result.stderr
    # 失败原因写入 TRIM_TEMP_LOGFILE（应用中心弹窗文案），必须剥离 ANSI 色码
    trim_log = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    assert "洛雪源校验未通过（resolve）" in trim_log
    assert "\033[31m" not in trim_log


@pytest.mark.parametrize("stage", ["镜像构建失败", "容器启动失败"])
def test_install_callback_surfaces_docker_failure_stage(sb, stage):
    sb.make_repo(stub=f'''#!/bin/bash
echo 'original-docker-error' >&2
echo '[ERROR] Docker {stage}，请查看上方原始错误。' >&2
exit 7
''')
    result = sb.run("install_callback", wizard_extend="false")
    assert result.returncode == 1
    popup = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    assert stage in popup
    assert sb.durable_log.as_posix() in popup.replace("\\", "/")
    assert "original-docker-error" in sb.durable_log.read_text(encoding="utf-8")


def test_install_callback_ignores_buildkit_run_title_with_error_echo(sb):
    """BuildKit 步骤标题含 echo "[ERROR]" 时弹窗必须显示真实 [ERROR]，不能是 fix_dns。"""
    sb.make_repo()
    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text(
        "#18 [ 3/20] RUN set -eu;  fix_dns() { probe_host=\"deb.debian.org\"; "
        "echo \"[ERROR] apt 镜像源与官方源均未取到索引\"; }\n"
        "\033[31m[ERROR]\033[0m 等待 musicdl healthz 超时\n",
        encoding="utf-8")
    result = sb.run("install_callback", wizard_sources="musicdl",
                    STUB_INSTALL_RC="7")
    assert result.returncode == 1
    trim_log = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    assert "等待 musicdl healthz 超时" in trim_log
    assert "fix_dns" not in trim_log
    assert "apt 镜像源" not in trim_log


def test_install_callback_surfaces_buildkit_error_context_without_pollution(sb):
    """issue #109：镜像构建失败时弹窗必须显示真实构建错误，排除 BuildKit 回显行。

    BuildKit（plain 进度）在 RUN 失败时会回显三类非错误内容：
    步骤标题 `#18 [ 3/20] RUN …`、失败步骤头 ` > [4/7] RUN …`、带行号的
    Dockerfile 上下文 `  28 | # 注释`（含 `29 | >>> RUN …` 失败行）。其中上下文
    行会原样带出 Dockerfile 注释文字——注释里一旦出现字面 [ERROR] 就会被
    错误摘要误收，挤掉真正的构建错误（apt 双源失败引导 / failed to solve /
    apt 的 E: 行），安装失败弹窗只剩注释文字。
    """
    sb.make_repo()
    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text(
        "#18 3.2 ERROR: apt 镜像源与官方源均未取到索引：构建容器无法访问 Debian 源。\n"
        "#18 3.2 ERROR: 可在 Docker daemon.json 配置 \"dns\": [\"223.5.5.5\"] 并重启 Docker 后重试。\n"
        "#18 3.3 E: Unable to locate package ffmpeg\n"
        "  27 |     # 镜像源与官方源都取不到索引才判失败。安装完成后恢复官方源。\n"
        "  28 |     # 失败文案用 \"ERROR:\" 不用 \"[ERROR]\"：后者会被应用中心弹窗 grep 成整段 RUN 标题。\n"
        "  29 | >>> RUN set -eu; echo \"ERROR: apt 镜像源与官方源均未取到索引\"; exit 1\n"
        " > [4/7] RUN set -eu; echo \"ERROR: apt 镜像源与官方源均未取到索引\";\n"
        "ERROR: failed to solve: process \"/bin/sh -c apt-get\" did not complete successfully: exit code: 1\n"
        "\033[31m[ERROR]\033[0m Docker 镜像保障失败（复用或重建应用镜像未成功），请查看上方原始错误。\n"
        "\033[31m[ERROR]\033[0m 应用中心安装日志：/var/log/apps/fnmusic-ext-install.log。\n",
        encoding="utf-8")
    result = sb.run("install_callback", wizard_sources="musicdl",
                    STUB_INSTALL_RC="7")
    assert result.returncode == 1
    trim_log = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    # 真实构建错误必须进入弹窗：apt 失败引导、apt E: 行、BuildKit 汇总行
    assert "daemon.json" in trim_log
    assert "Unable to locate package" in trim_log
    assert "failed to solve" in trim_log
    # BuildKit 回显的上下文/失败行（含注释文字与整段 RUN 标题）不得污染弹窗
    assert "失败文案用" not in trim_log
    assert ">>> RUN" not in trim_log
    assert "> [4/7] RUN" not in trim_log


_BUILDKIT_RUN_NOISE = (
    'set -eu; fix_dns() { probe_host="deb.debian.org"; '
    + "retry_buildkit_dns; " * 24
    + 'echo "ERROR: buildkit-title-noise-must-not-win"; }'
)


def _run_buildkit_install_callback(sb, log_text: str):
    sb.make_repo()
    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text(log_text, encoding="utf-8")
    result = sb.run("install_callback", wizard_sources="musicdl",
                    STUB_INSTALL_RC="7")
    assert result.returncode == 1
    trim_log = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    return log, result, trim_log


@pytest.mark.parametrize(
    "step",
    [
        "#9 [4/10] RUN",
        "#9 [runtime-base  4/10] RUN",
        "#9\t[  runtime-base   4/10  ]\tRUN",
        "#9 [linux/arm64 4/10] RUN",
        "#9 [fnmusic-sources runtime-base linux/amd64 4/10] RUN",
        "fnmusic-sources | #9 [runtime-base 4/10] RUN",
    ],
    ids=["no-stage", "stage", "spacing", "platform", "service-platform-stage",
         "service-pipe"],
)
def test_install_callback_filters_buildkit_run_title_variants(sb, step):
    """有/无阶段、不同空格、平台/服务前缀的 RUN 标题不得挤掉真实弹窗错误。"""
    _, _, trim_log = _run_buildkit_install_callback(
        sb,
        f"{step} {_BUILDKIT_RUN_NOISE}\n"
        "\033[31m[ERROR]\033[0m real-buildkit-failure\n")
    assert "real-buildkit-failure" in trim_log
    assert "buildkit-title-noise-must-not-win" not in trim_log
    assert "fix_dns" not in trim_log


def test_install_callback_filters_buildkit_legacy_context_echoes(sb):
    """旧 Docker/上下文回显同样不得挤掉真实错误。"""
    noise = "context-noise-" * 40
    _, _, trim_log = _run_buildkit_install_callback(
        sb,
        f'  28 |     # echo "ERROR: {noise}"\n'
        f' > [4/7] RUN echo "ERROR: {noise}"\n'
        f'Step 4/10 : RUN echo "ERROR: {noise}"\n'
        "\033[31m[ERROR]\033[0m real-legacy-build-failure\n")
    assert "real-legacy-build-failure" in trim_log
    assert "context-noise" not in trim_log


@pytest.mark.parametrize(
    "real_line",
    [
        "ERROR: build #9 [runtime-base  4/10] RUN stays",
        "[ERROR] build #9 [linux/amd64 4/10] RUN stays",
        "E: build context Step 4/10 : RUN stays",
        "ERROR: failed to solve: build #9 [fnmusic-sources runtime-base 4/10] RUN stays",
        "#9 3.2 ERROR: failed to solve: see [runtime-base 4/10] RUN x",
    ],
    ids=["plain-error", "bracket-error", "apt-error", "solve-error",
         "numbered-solve-error"],
)
def test_install_callback_keeps_buildkit_real_marker_variants(sb, real_line):
    """真实错误中仅提到标题/上下文片段时必须原样保留，不能被锚点过滤误伤。"""
    _, _, trim_log = _run_buildkit_install_callback(sb, real_line + "\n")
    assert real_line in trim_log


def test_install_callback_buildkit_fallback_keeps_ordinary_tail(sb):
    """无真实标记回退时同样过滤标题，但保留普通尾行、路径和原始日志。"""
    title = f"#9 [runtime-base  4/10] RUN {_BUILDKIT_RUN_NOISE}"
    context_path = "/var/lib/fnmusic-ext/builder-context.log"
    log, result, trim_log = _run_buildkit_install_callback(
        sb,
        f"{title}\n"
        "ordinary-tail-line\n"
        f"builder context: {context_path}\n"
        "last ordinary line\n")
    assert "buildkit-title-noise-must-not-win" not in trim_log
    assert "fix_dns" not in trim_log
    assert "ordinary-tail-line" in trim_log
    assert context_path in trim_log
    assert "last ordinary line" in trim_log
    # 弹窗摘要不改写原始日志，stderr 仍能看到安装器原始尾行。
    assert title in result.stderr
    assert title in log.read_text(encoding="utf-8")


def test_common_buildkit_summaries_keep_length_limits(sb):
    """错误摘要/无标记回退继续保留原有 400/300 字符上限。"""
    long_error = "ERROR: " + "镜像构建真实失败原因" * 40
    long_ordinary = "普通尾行与日志路径：/var/log/apps/fnmusic-ext-install.log " * 12
    assert len(long_error) > 400
    assert len(long_ordinary) > 300

    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text(long_error + "\n", encoding="utf-8")
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_error_brief)"\n')
    out = sb.bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout == long_error[:400]

    log.write_text(long_ordinary + "\n", encoding="utf-8")
    script = (f'set -uo pipefail\nSELF_DIR="{sb.cmd}"\n. "{sb.cmd}/_common"\n'
              'printf \'%s\' "$(fnmusic_log_tail_brief)"\n')
    out = sb.bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout == long_ordinary[:300]


def test_install_callback_copies_output_to_durable_log(sb):
    """安装过程写到回滚删不掉的日志，弹窗给出该路径而不是 TRIM_PKGVAR。"""
    sb.make_repo(stub="""#!/bin/bash
echo "durable-marker"
echo -e "\\033[31m[ERROR]\\033[0m 容器健康检查失败"
exit 7
""")
    result = sb.run("install_callback", wizard_sources="musicdl", wizard_extend="false")
    assert result.returncode == 1
    durable = sb.durable_log.read_text(encoding="utf-8")
    assert "durable-marker" in durable
    assert "容器健康检查失败" in durable
    trim_log = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    assert sb.durable_log.as_posix() in trim_log.replace("\\", "/")
    assert "容器健康检查失败" in trim_log
    assert str(sb.pkgvar / "fnmusic-app.log") not in trim_log


def test_install_callback_requires_repo_payload(sb):
    result = sb.run("install_callback", wizard_sources="musicdl")
    assert result.returncode == 1
    assert "应用文件缺失" in result.stderr


def test_install_callback_cleans_foreign_unit(sb):
    """安装时若存在指向其他目录的残留 unit，应主动清理避免冲突。"""
    repo = sb.make_repo()
    sb.add_systemctl()
    stale = sb.tmp / "stale-unit.service"
    stale.write_text("[Service]\nWorkingDirectory=/vol1/other/repo\n", encoding="utf-8")
    result = sb.run("install_callback", wizard_sources="musicdl",
                    FNMUSIC_UNIT_FILE=str(stale))
    assert result.returncode == 0, result.stderr
    assert not stale.exists()


def test_install_callback_migrates_data_from_old_deployment(sb, tmp_path):
    """安装时若存在老部署记录且新目录无数据，平滑继承 .env 与数据文件。"""
    repo = sb.make_repo()
    old_repo = tmp_path / "old_repo"
    old_repo.mkdir()
    (old_repo / ".env").write_text("OLD_KEY=old_value\n", encoding="utf-8")
    (old_repo / "online_favorites.json").write_text('{"fav": true}\n', encoding="utf-8")

    dep_file = sb.tmp / "deployment"
    dep_file.parent.mkdir(parents=True, exist_ok=True)
    dep_file.write_text(f'{{"base": "{old_repo}"}}\n', encoding="utf-8")

    result = sb.run("install_callback", wizard_sources="musicdl",
                    FNMUSIC_DEPLOYMENT_FILE=str(dep_file))
    assert result.returncode == 0, result.stderr
    assert (repo / ".env").read_text(encoding="utf-8") == "OLD_KEY=old_value\n"
    assert (repo / "online_favorites.json").read_text(encoding="utf-8") == '{"fav": true}\n'


# ------------------------------------------------------------ upgrade_init ---

def test_upgrade_init_backup_ignores_caller_cwd_env_bak(sb, tmp_path):
    """调用方 cwd 有 .env.bak* 时，tar 不得按 cwd 展开导致备份失败。"""
    original_env = "FNMUSIC_MUSICDL_ENABLED=true\nFNMUSIC_NETEASE_PLAYLIST_USER_GUIDS='[\"user-a\"]'\n"
    repo = sb.make_repo(env_text=original_env)
    (repo / ".env.bak.20260101000000").write_text("X=0\n", encoding="utf-8")
    sb.add_data(repo)
    state_dirs = ('playlist_tracks', 'recommend_cache', 'nm_playlists_cache',
                  'public_playlists_cache', 'cache', 'musicbox-data', 'musicdl_outputs')
    state_files = ('llm_usage.json', 'album_registry.json', 'bind_registry.json')
    for name in state_dirs:
        (repo / name).mkdir()
        (repo / name / 'state.txt').write_text(name, encoding='utf-8')
    for name in state_files:
        (repo / name).write_text(name, encoding='utf-8')
    sb.add_systemctl()
    decoy = tmp_path / "decoy-cwd"
    decoy.mkdir()
    (decoy / ".env.bak.FROM_CWD").write_text("", encoding="utf-8")
    # FNMUSIC_UNIT_FILE 指向不存在的沙箱路径：开发机上 /etc 真有本服务 unit，
    # 不注入会让自愈逻辑删掉真实文件，且用例行为随宿主机漂移
    result = subprocess.run([str(sb.cmd / "upgrade_init")],
                            env=sb.env(FNMUSIC_UNIT_FILE=str(sb.tmp / "absent-unit.service")),
                            cwd=decoy,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    backup = sb.pkgvar / "upgrade-backup" / "data.tar.gz"
    assert backup.is_file()
    listing = subprocess.run(["tar", "-tzf", str(backup)],
                             capture_output=True, text=True, check=True).stdout
    assert ".env.bak.20260101000000" in listing.splitlines()
    assert "FROM_CWD" not in listing
    # The same real upgrade invocation also covers service stop and complete
    # backup contents; do not rerun the happy path with an otherwise clean cwd.
    assert "stop fnmusic-ext.service" in sb.ctl_log.read_text(encoding="utf-8")
    assert ".env" in listing.splitlines()
    assert any(entry.startswith("sources-data/") for entry in listing.splitlines())
    assert any(entry.startswith("play_history/") for entry in listing.splitlines())
    for name in state_dirs:
        assert f'{name}/state.txt' in listing.splitlines()
    for name in state_files:
        assert name in listing.splitlines()
    # 模拟应用中心替换 target 后再恢复，验证备份清单中的数据能真正读回。
    for name in (*state_dirs, "sources-data", "play_history"):
        shutil.rmtree(repo / name)
    for name in (*state_files, ".env", ".env.bak.20260101000000"):
        (repo / name).unlink()
    restored = sb.run("upgrade_callback")
    assert restored.returncode == 0, restored.stderr
    assert (repo / ".env").read_text(encoding="utf-8") == original_env
    assert (repo / "sources-data" / "keep.txt").read_text(encoding="utf-8") == "data"
    assert (repo / "play_history" / "u.json").read_text(encoding="utf-8") == "[]"
    for name in state_dirs:
        assert (repo / name / "state.txt").read_text(encoding="utf-8") == name
    for name in state_files:
        assert (repo / name).read_text(encoding="utf-8") == name
    assert not backup.exists()


def test_upgrade_init_tar_failure_aborts_and_cleans(sb):
    repo = sb.make_repo(env_text="X=1\n")
    sb.add_data(repo)
    sb.add_tar(rc=1)
    before = (repo / ".env").read_text(encoding="utf-8")
    result = sb.run("upgrade_init", FNMUSIC_UNIT_FILE=str(sb.tmp / "absent-unit.service"))
    assert result.returncode == 1
    assert "备份数据失败" in result.stderr
    # 失败后备份目录清理、原数据不动
    assert not (sb.pkgvar / "upgrade-backup").exists()
    assert (repo / ".env").read_text(encoding="utf-8") == before


def test_upgrade_init_no_repo_still_stops_service(sb):
    sb.add_systemctl()
    result = sb.run("upgrade_init")
    assert result.returncode == 0, result.stderr
    assert "stop fnmusic-ext.service" in sb.ctl_log.read_text(encoding="utf-8")


def test_upgrade_init_empty_repo_makes_no_backup(sb):
    sb.make_repo(env_text=None)
    sb.add_systemctl()
    result = sb.run("upgrade_init", FNMUSIC_UNIT_FILE=str(sb.tmp / "absent-unit.service"))
    assert result.returncode == 0, result.stderr
    assert not (sb.pkgvar / "upgrade-backup" / "data.tar.gz").exists()


def test_upgrade_init_removes_stale_unit_pointing_elsewhere(sb):
    """迁卷自愈：unit 指向其他目录时删掉失效 unit 并 daemon-reload，升级不再卡死。"""
    repo = sb.make_repo(env_text="FNMUSIC_LX_ENABLED=true\n")
    sb.add_data(repo)
    sb.add_systemctl()
    stale = sb.tmp / "stale-unit.service"
    stale.write_text("[Service]\nWorkingDirectory=/vol1/old/location\n", encoding="utf-8")
    result = sb.run("upgrade_init", FNMUSIC_UNIT_FILE=str(stale))
    assert result.returncode == 0, result.stderr
    assert not stale.exists()
    ctl = sb.ctl_log.read_text(encoding="utf-8")
    assert "stop fnmusic-ext.service" in ctl
    assert "daemon-reload" in ctl
    # 自愈不阻断备份
    assert (sb.pkgvar / "upgrade-backup" / "data.tar.gz").is_file()


def test_upgrade_init_keeps_unit_matching_this_repo(sb):
    """unit 属于本次安装目录：不删、不 daemon-reload，交由归属检查正常放行。"""
    repo = sb.make_repo(env_text="FNMUSIC_LX_ENABLED=true\n")
    sb.add_data(repo)
    sb.add_systemctl()
    unit = sb.tmp / "live-unit.service"
    unit.write_text(f"[Service]\nWorkingDirectory={repo}\n", encoding="utf-8")
    result = sb.run("upgrade_init", FNMUSIC_UNIT_FILE=str(unit))
    assert result.returncode == 0, result.stderr
    assert unit.exists()
    assert "daemon-reload" not in sb.ctl_log.read_text(encoding="utf-8")


# -------------------------------------------------------- upgrade_callback ---

def _make_backup(sb: Sandbox, repo: Path, env_text: str) -> None:
    (repo / ".env").write_text(env_text, encoding="utf-8")
    backup = sb.pkgvar / "upgrade-backup"
    backup.mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "-czf", str(backup / "data.tar.gz"),
                    "-C", str(repo), ".env"], check=True)


def test_upgrade_callback_restores_backup_and_reinstalls_lx(sb):
    repo = sb.make_repo(env_text="FNMUSIC_MUSICDL_ENABLED=true\n")  # 旧值，应被备份覆盖
    _make_backup(sb, repo, "FNMUSIC_LX_ENABLED='true'\nLX_SOURCE_URL='http://s/x.js'\n")
    sb.add_data(repo)
    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    # 备份里的 .env 已恢复（升级后音源与 URL 都来自备份）；
    # 升级跳过洛雪源可用性校验（--lx-skip-verify）：源服务器临时故障不得卡死升级
    assert "FNMUSIC_LX_ENABLED='true'" in (repo / ".env").read_text(encoding="utf-8")
    assert sb.install_args() == [
        "--non-interactive --webui --extend --adopt --lx-skip-verify"]
    # 成功后备份目录删除
    assert not (sb.pkgvar / "upgrade-backup").exists()


def test_upgrade_callback_corrupt_backup_fails_and_keeps_it(sb):
    repo = sb.make_repo(env_text="FNMUSIC_MUSICDL_ENABLED=true\n")
    backup = sb.pkgvar / "upgrade-backup"
    backup.mkdir()
    (backup / "data.tar.gz").write_bytes(b"not-a-tar")
    result = sb.run("upgrade_callback")
    assert result.returncode == 1
    assert "恢复用户数据失败" in result.stderr
    # 备份保留（用户逃生通道），install.sh 未被调用
    assert (backup / "data.tar.gz").is_file()
    assert sb.install_args() == []


def test_upgrade_callback_lx_without_url_still_upgrades(sb):
    """v2.2.7+ 无源安装（装后管理页配置）：.env 缺 LX_SOURCE_URL 不阻塞升级。"""
    repo = sb.make_repo()
    _make_backup(sb, repo, "FNMUSIC_LX_ENABLED=true\n")  # 备份缺 LX_SOURCE_URL
    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --webui --extend --adopt --lx-skip-verify"]
    # 升级成功后备份清理
    assert not (sb.pkgvar / "upgrade-backup" / "data.tar.gz").exists()


def test_upgrade_callback_without_backup_uses_current_env(sb):
    sb.make_repo(env_text="FNMUSIC_NETEASE_ENABLED=true\n")
    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --webui --extend --adopt"]


def test_upgrade_callback_install_failure_keeps_backup(sb):
    repo = sb.make_repo(env_text="FNMUSIC_MUSICDL_ENABLED=true\n")
    sb.add_data(repo)
    sb.add_docker()
    _make_backup(sb, repo, "FNMUSIC_MUSICDL_ENABLED=true\n")
    result = sb.run("upgrade_callback", STUB_INSTALL_RC="9")
    assert result.returncode == 1
    assert "升级失败" in result.stderr
    assert (sb.pkgvar / "upgrade-backup" / "data.tar.gz").is_file()
    # 失败后清理音源容器：回滚会原地重建 repo 目录（inode 更换），运行中容器
    # 绑旧 inode 变空挂载僵尸（占端口/容器名、healthcheck 永久失败），必须移除
    assert "rm -f fnmusic-sources" in sb.docker_log.read_text(encoding="utf-8")


def test_upgrade_callback_defaults_to_musicdl_when_env_silent(sb):
    sb.make_repo(env_text="SOME_OTHER_KEY=1\n")
    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --webui --extend --adopt"]


@pytest.mark.parametrize("provider", ["lxmusic", "musicbox", "musicdl"])
def test_upgrade_callback_preserves_provider_from_render_env(sb, provider):
    """issue #129：真实 render_env 写出的单引号配置升级后必须保留原音源与洛雪 URL。"""
    repo = sb.make_repo(env_text=render_env([("FNMUSIC_MUSICDL_ENABLED", "true")], "stale"))
    pairs = [
        ("FNMUSIC_MUSICDL_ENABLED", "true" if provider == "musicdl" else "false"),
        ("FNMUSIC_NETEASE_ENABLED", "true" if provider == "musicbox" else "false"),
        ("FNMUSIC_LX_ENABLED", "true" if provider == "lxmusic" else "false"),
    ]
    if provider == "lxmusic":
        pairs.append(("LX_SOURCE_URL", "https://example.com/lx.js?v=2"))
    _make_backup(sb, repo, render_env(pairs, "saved"))
    # 模拟升级替换文件后目标目录初始为空配置
    (repo / ".env").unlink()

    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    expected = "--non-interactive --webui --extend --adopt"
    if provider == "lxmusic":
        expected += " --lx-skip-verify"
    assert sb.install_args() == [expected]
    assert dict(parse_env_file(repo / ".env")[0]) == dict(pairs)
    assert not (sb.pkgvar / "upgrade-backup").exists()


def test_upgrade_callback_lx_url_single_arg_and_no_shell_exec(sb, tmp_path):
    """洛雪 URL 保存在 .env 而不透传，不得触发 shell 执行。"""
    marker = tmp_path / "argv-subst-ran"
    lx_url = f"https://example.com/lx.js?k=1&x=$(touch {marker})"
    argv_stub = """#!/bin/bash
python3 -c 'import json, os, sys; open(os.environ["STUB_INSTALL_LOG"], "a", encoding="utf-8").write(json.dumps(sys.argv[1:]) + "\\n")' "$@"
"""
    repo = sb.make_repo(stub=argv_stub)
    env_text = render_env([
        ("FNMUSIC_LX_ENABLED", "true"),
        ("LX_SOURCE_URL", lx_url),
    ], "saved")
    _make_backup(sb, repo, env_text)
    (repo / ".env").unlink()

    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    assert [json.loads(line) for line in sb.install_args()] == [[
        "--non-interactive", "--webui", "--extend", "--adopt", "--lx-skip-verify",
    ]]
    assert dict(parse_env_file(repo / ".env")[0])["LX_SOURCE_URL"] == lx_url


def test_upgrade_callback_lx_empty_url_skips_url_arg(sb):
    """FNMUSIC_LX_ENABLED='true' 且 LX_SOURCE_URL='' 时继续升级，不传空 --lx-source-url。"""
    repo = sb.make_repo()
    _make_backup(sb, repo, render_env([("FNMUSIC_LX_ENABLED", "true"), ("LX_SOURCE_URL", "")], "saved"))
    (repo / ".env").unlink()

    result = sb.run("upgrade_callback")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["--non-interactive --webui --extend --adopt --lx-skip-verify"]


def test_upgrade_callback_aborts_and_keeps_backup_on_env_read_errors(sb):
    """已存在 .env 读取/解码失败或缺少解析器时必须中止升级、保留备份且不泄露正文。"""
    repo = sb.make_repo()
    backup = sb.pkgvar / "upgrade-backup"

    # 1) 非法 UTF-8 .env
    (repo / ".env").write_bytes(
        b"FNMUSIC_LX_ENABLED='true'\nFNMUSIC_INTERNAL_TOKEN='secret-token-value'\n\xff\xfe\n"
    )
    backup.mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "-czf", str(backup / "data.tar.gz"), "-C", str(repo), ".env"], check=True)
    (repo / ".env").unlink()

    result = sb.run("upgrade_callback")
    assert result.returncode == 1
    assert (backup / "data.tar.gz").is_file()
    assert sb.install_args() == []
    popup = (sb.tmp / "trim-log.txt").read_text(encoding="utf-8")
    assert "读取现有配置失败" in popup
    assert "secret-token-value" not in result.stderr + popup

    # 2) 缺少解析模块 proxy/env_merge.py（从 REPO_ROOT 启动亦不得误用工作目录模块）
    shutil.rmtree(backup)
    _make_backup(sb, repo, render_env([("FNMUSIC_LX_ENABLED", "true")], "saved"))
    shutil.rmtree(repo / "proxy")
    result = subprocess.run([str(sb.cmd / "upgrade_callback")], env=sb.env(), cwd=REPO_ROOT,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert (backup / "data.tar.gz").is_file()
    assert sb.install_args() == []

    # 3) 不可读 .env（非 root 校验 chmod 000）
    if os.geteuid() != 0:
        shutil.rmtree(sb.appdest / "repo")
        shutil.rmtree(backup)
        repo = sb.make_repo()
        sb.add_data(repo)
        backup.mkdir(parents=True, exist_ok=True)
        subprocess.run(["tar", "-czf", str(backup / "data.tar.gz"), "-C", str(repo), "sources-data"], check=True)
        (repo / ".env").write_text(render_env([("FNMUSIC_LX_ENABLED", "true")], "saved"), encoding="utf-8")
        (repo / ".env").chmod(0o000)
        try:
            result = subprocess.run([str(sb.cmd / "upgrade_callback")], env=sb.env(),
                                    capture_output=True, text=True, timeout=60)
            assert result.returncode == 1
            assert (backup / "data.tar.gz").is_file()
            assert sb.install_args() == []
        finally:
            (repo / ".env").chmod(0o600)


def test_upgrade_roundtrip_preserves_lx_source_across_consecutive_upgrades(sb):
    """连续两次完整 upgrade_init → 替换目录 → upgrade_callback，均保留洛雪源、URL 与脚本数据。"""
    install_stub = """#!/bin/bash
set -euo pipefail
printf '%s\\n' "$*" >> "${STUB_INSTALL_LOG}"
python3 - "$@" <<'PY'
import os, pathlib, sys
sys.path.insert(0, os.getcwd())
from proxy.env_merge import parse_env_file, render_env
assert "--sources" not in sys.argv[1:] and "--lx-source-url" not in sys.argv[1:]
pairs, _ = parse_env_file(".env")
pathlib.Path(".env").write_text(render_env(pairs, "stub"), encoding="utf-8")
PY
"""
    repo = sb.make_repo(
        env_text=render_env([
            ("FNMUSIC_MUSICDL_ENABLED", "false"),
            ("FNMUSIC_NETEASE_ENABLED", "true"),
            ("FNMUSIC_LX_ENABLED", "true"),
            ("LX_SOURCE_URL", "https://example.com/my-lx.js?v=1"),
            ("FNMUSIC_INTERNAL_TOKEN", "tok123"),
        ], "user-choice"),
        stub=install_stub,
    )
    script_file = repo / "sources-data" / "lxmusic" / "uploads" / "custom.js"
    script_file.parent.mkdir(parents=True)
    script_file.write_text("// custom lx script", encoding="utf-8")
    sb.add_systemctl()

    for round_idx in (1, 2):
        init_res = sb.run("upgrade_init")
        assert init_res.returncode == 0, (round_idx, init_res.stderr)
        assert (sb.pkgvar / "upgrade-backup" / "data.tar.gz").is_file()

        # 模拟应用中心升级替换 target/repo：清掉用户数据再重建全新代码负载
        shutil.rmtree(repo)
        repo = sb.make_repo(env_text=None, stub=install_stub)

        cb_res = sb.run("upgrade_callback")
        assert cb_res.returncode == 0, (round_idx, cb_res.stderr)
        assert not (sb.pkgvar / "upgrade-backup").exists()
        assert script_file.read_text(encoding="utf-8") == "// custom lx script"
        saved_env = (repo / ".env").read_text(encoding="utf-8")
        assert "FNMUSIC_LX_ENABLED='true'" in saved_env
        assert "FNMUSIC_NETEASE_ENABLED='true'" in saved_env
        assert "FNMUSIC_MUSICDL_ENABLED='false'" in saved_env
        assert "LX_SOURCE_URL='https://example.com/my-lx.js?v=1'" in saved_env

    expected_cmd = "--non-interactive --webui --extend --adopt --lx-skip-verify"
    assert sb.install_args() == [expected_cmd, expected_cmd]


# ---------------------------------------------------------- uninstall_init ---

def test_uninstall_init_degrades_when_restore_fails(sb):
    """还原失败不再中止卸载：常规→--adopt 均失败后强制清理，数据归档照常完成。"""
    repo = sb.make_repo(with_restore=True)
    sb.add_data(repo)
    sb.add_tar()
    sb.add_systemctl()
    sb.add_docker()
    unit = sb.tmp / "sandbox-unit.service"
    unit.write_text(f"[Service]\nWorkingDirectory={repo}\n", encoding="utf-8")
    result = sb.run("uninstall_init", STUB_RESTORE_RC="3", FNMUSIC_UNIT_FILE=str(unit))
    assert result.returncode == 0, result.stderr
    # 两种还原方式都尝试过：常规 + --adopt
    calls = sb.install_log.read_text(encoding="utf-8").splitlines()
    assert any(line.strip() == "restore" for line in calls)
    assert "restore --adopt" in calls
    # 降级清理：停用并删除 unit 文件、删音源容器
    ctl = sb.ctl_log.read_text(encoding="utf-8")
    assert "stop fnmusic-ext.service" in ctl
    assert "daemon-reload" in ctl
    assert not unit.exists()
    assert "rm -f fnmusic-sources" in sb.docker_log.read_text(encoding="utf-8")
    # 数据归档没有被还原失败阻断
    assert "czf" in sb.tar_log.read_text(encoding="utf-8")


def test_uninstall_init_archives_to_volume_root(sb):
    repo = sb.make_repo(env_text="X=1\n", with_restore=True)
    sb.add_data(repo)
    sb.add_tar()
    # target symlink 解析到 /vol5/@appcenter/fnmusic-ext（桩 readlink）
    sb.add_readlink("/vol5/@appcenter/fnmusic-ext")
    result = sb.run("uninstall_init")
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    archive = lines[0]
    assert archive.startswith("/vol5/fnmusic-ext-backup-")
    assert archive.endswith(".tar.gz")
    # tar 参数：--ignore-failed-read（数据文件中途消失不中止卸载）+ 归档路径 +
    # 以 repo 为基点的数据项
    tar_args = sb.tar_log.read_text(encoding="utf-8")
    assert f"tar --ignore-failed-read -czf {archive} -C {repo}" in tar_args
    for item in (".env", "sources-data", "play_history"):
        assert item in tar_args


@pytest.mark.parametrize("keep", ["true", "false"])
def test_uninstall_init_without_repo_never_removes_root_logs(sb, keep):
    sb.add_tar()
    rm_log = sb.tmp / "rm.log"
    # Intercept every rm: the regression must detect /logs without ever actually
    # deleting a host path, including on the old vulnerable implementation.
    _write_stub(sb.bindir, "rm",
                f'#!/bin/bash\nprintf \'%s\\n\' "$@" >> "{rm_log}"\n')
    result = sb.run("uninstall_init", wizard_keep_data=keep)
    assert result.returncode == 0, result.stderr
    assert not sb.tar_log.exists()
    assert not rm_log.exists(), "empty payload must not invoke rm at all"


@pytest.mark.parametrize("invalid_repo", ["/", "//", "/missing/payload", "relative/path"])
def test_uninstall_init_invalid_repo_does_not_remove_logs(sb, invalid_repo):
    # Inject the invalid repo only after common's discovery (no real root marker
    # files are needed). Disable backups so this isolates the cleanup guard.
    with (sb.cmd / "_common").open("a") as common:
        common.write(f'\nFNMUSIC_REPO_DIR="{invalid_repo}"\n')
    rm_log = sb.tmp / "rm.log"
    _write_stub(sb.bindir, "rm",
                f'#!/bin/bash\nprintf \'%s\\n\' "$@" >> "{rm_log}"\n')
    result = sb.run("uninstall_init", wizard_keep_data="false")
    assert result.returncode == 0, result.stderr
    assert not rm_log.exists()


def test_uninstall_init_removes_only_payload_logs(sb):
    repo = sb.make_repo()
    logs = repo / "logs"
    logs.mkdir()
    (logs / "proxy.log.2026-10-09").write_text("runtime")
    (logs / "env_snapshot.txt").write_text("environment")
    (logs / "export.logzip").write_text("support")
    unrelated = sb.tmp / "unrelated"
    unrelated.mkdir()
    marker = unrelated / "keep"
    marker.write_text("keep")
    (logs / "outside").symlink_to(unrelated, target_is_directory=True)
    result = sb.run("uninstall_init", wizard_keep_data="false")
    assert result.returncode == 0, result.stderr
    assert not logs.exists()
    assert marker.read_text() == "keep"
    assert (repo / "install.sh").is_file()


def test_uninstall_init_removes_log_symlink_not_target(sb):
    repo = sb.make_repo()
    outside = sb.tmp / "outside-logs"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (repo / "logs").symlink_to(outside, target_is_directory=True)
    result = sb.run("uninstall_init", wizard_keep_data="false")
    assert result.returncode == 0, result.stderr
    assert not (repo / "logs").is_symlink()
    assert (outside / "keep").read_text() == "keep"


def test_uninstall_init_preserves_data_to_keep_dir(sb):
    repo = sb.make_repo(env_text="SAVED_VAR=test_val\n", with_restore=True)
    sb.add_data(repo)
    sb.add_tar()
    keep_dir = sb.tmp / "vol" / "fnmusic-ext-data"
    result = sb.run("uninstall_init", FNMUSIC_KEEP_DIR=str(keep_dir))
    assert result.returncode == 0, result.stderr
    assert keep_dir.is_dir()
    assert (keep_dir / ".env").is_file()
    assert "SAVED_VAR=test_val" in (keep_dir / ".env").read_text(encoding="utf-8")
    assert (keep_dir / "sources-data").is_dir()
    assert (keep_dir / "README.txt").is_file()
    assert "重新安装 fnmusic-ext 时将自动检测并恢复" in (keep_dir / "README.txt").read_text(encoding="utf-8")


def test_uninstall_init_keep_data_false_skips_archive_and_keep_dir(sb):
    repo = sb.make_repo(with_restore=True)
    sb.add_data(repo)
    sb.add_tar()
    keep_dir = sb.tmp / "vol" / "fnmusic-ext-data"
    result = sb.run("uninstall_init", wizard_keep_data="false", FNMUSIC_KEEP_DIR=str(keep_dir))
    assert result.returncode == 0, result.stderr
    assert not keep_dir.exists()
    assert not sb.tar_log.exists()


# ------------------------------------------------------ uninstall_callback ---

def test_uninstall_callback_never_fails_even_if_all_cleanup_fails(sb):
    sb.make_repo(with_compose=True)
    rm_log = sb.tmp / "logs" / "rm.log"
    # systemctl/docker 全部失败、rm 仅记录：既验证"永不失败"，又绝不触达宿主 /etc
    _write_stub(sb.bindir, "systemctl", "#!/bin/bash\nexit 1\n")
    _write_stub(sb.bindir, "docker", "#!/bin/bash\nexit 1\n")
    _write_stub(sb.bindir, "rm", f'#!/bin/bash\nprintf \'%s\\n\' "$*" >> "{rm_log}"\nexit 0\n')
    result = sb.run("uninstall_callback")
    assert result.returncode == 0, result.stderr
    assert "/etc/systemd/system/fnmusic-ext.service" in rm_log.read_text(encoding="utf-8")


def test_uninstall_callback_removes_deployment_file(sb):
    sb.make_repo()
    dep_file = sb.tmp / "deployment"
    dep_file.write_text('{"base": "/some/path"}\n', encoding="utf-8")
    result = sb.run("uninstall_callback", FNMUSIC_DEPLOYMENT_FILE=str(dep_file))
    assert result.returncode == 0, result.stderr
    assert not dep_file.exists()


# -------------------------------------------------------------------- main ---

def test_main_start_requires_env(sb):
    repo = sb.make_repo(env_text=None)
    result = sb.run("main", "start")
    assert result.returncode == 1
    assert "尚未完成安装配置" in result.stderr


def test_main_start_runs_idempotent_extend(sb):
    repo = sb.make_repo(env_text="X=1\n", stub=EXTEND_STUB)
    (repo / "extend.sh").write_text(EXTEND_STUB, encoding="utf-8")
    (repo / "extend.sh").chmod(0o755)
    result = sb.run("main", "start")
    assert result.returncode == 0, result.stderr
    assert sb.install_args() == ["extend"]


def test_main_start_failure_surfaces_log_tail(sb):
    sb.make_repo(env_text="X=1\n", stub=EXTEND_STUB)
    log = sb.pkgvar / "fnmusic-app.log"
    log.write_text("boom-detail\n", encoding="utf-8")
    result = sb.run("main", "start", STUB_EXTEND_RC="4")
    assert result.returncode == 1
    assert "启动失败" in result.stderr
    assert "boom-detail" in result.stderr


def test_main_stop_is_idempotent_even_when_all_fail(sb):
    sb.make_repo(with_compose=True)
    _write_stub(sb.bindir, "systemctl", "#!/bin/bash\nexit 1\n")
    _write_stub(sb.bindir, "docker", "#!/bin/bash\nexit 1\n")
    result = sb.run("main", "stop")
    assert result.returncode == 0, result.stderr


def test_main_status_exit_codes(sb):
    sb.make_repo()
    sb.add_systemctl()
    sb.is_active_rc = 0
    sb.add_systemctl()
    assert sb.run("main", "status").returncode == 0
    sb.is_active_rc = 3
    sb.add_systemctl()
    assert sb.run("main", "status").returncode == 3
    assert sb.run("main", "bogus").returncode == 1
