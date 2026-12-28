"""安装链路深水区行为测试（真脚本/函数抽取 + PATH 桩执行）。

补 test_installation_reliability.py 未覆盖的四块「安装失败/搜索不了」高发区：
- extend.sh get_fnos_gateway_ports：网关端口解析（缺文件默认/JSON/嵌套/正则回退）
- extend.sh verify_acceptance：装完验收（401 快速路径、四级回退、搜索→取流、
  外部音源失败只告警不阻断、洛雪直链诊断）与 rollback 拒绝分支
- install.sh lx_verify_and_activate：docker exec 校验回路（成功激活→平台写回
  .env、非交互失败中止、交互重试、激活失败降级）
- ensure_base_image.sh：基础镜像源探测矩阵（不可用/手动指定/本地短路/缓存复用/
  官方缓存不提前/镜像回退/全军覆没）
- netease_login.sh：扫码登录脚本冒烟（未运行/已登录/803 成功/连续失败终止）

全部桩化外部命令，不触碰宿主 docker/systemd/网络。
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
if BASH is None:
    pytest.skip("bash 不可用", allow_module_level=True)


def function(text: str, name: str) -> str:
    start = text.index(name + "() {")
    return text[start:text.index("\n}", start) + 2] + "\n"


def run_bash(body: str, env: dict | None = None, cwd: Path | None = None,
             path: str | None = None) -> subprocess.CompletedProcess:
    env = dict(env or os.environ)
    if path:
        env["PATH"] = path
    return subprocess.run([BASH, "-c", body], env=env, cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)


def write_stub(bindir: Path, name: str, body: str) -> None:
    p = bindir / name
    if p.is_symlink() or p.exists():
        p.unlink()
    p.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    p.chmod(0o755)


def link_tools(bindir: Path, tools: tuple[str, ...]) -> None:
    for tool in tools:
        real = shutil.which(tool)
        if real:
            (bindir / tool).symlink_to(real)


@pytest.mark.parametrize("failure", ["", "ensure"])
def test_container_ensure_then_start_stops_at_failed_stage(tmp_path, failure):
    """执行真实安装函数；镜像保障/启动任一阶段失败都不能继续启动或进入健康检查，
    原始输出必须保留（ensure_image_current 内部行为见 test_build_fingerprint.py）。"""
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    script = r'''
set -euo pipefail
BASE_DIR="/test repo"
CONTAINER_NAME=fnmusic-sources
ENABLE_MUSICBOX=0
ENABLE_MUSICDL=1
ENABLE_LX=0
WEBUI_FLAG=false
log_info() { printf '[INFO] %s\n' "$*"; }
log_err() { printf '[ERROR] %s\n' "$*" >&2; }
cleanup_legacy_sources() { :; }
remove_conflicting_native_unit() { return 0; }
reclaim_container() { return 0; }
stage_begin() { :; }
stage_end() { :; }
# 3.0.0+：镜像保障统一入口 ensure_app_image（离线资产/现场构建分流见
# proxy/install_common.sh 与 test_image_bundle.py；此处只验证失败即停在
# 镜像阶段、不进入健康等待，原始错误保留）
ensure_app_image() {
    printf 'ensure-image\n' >> "$CALLS"
    if [ "$FAILURE" = ensure ]; then
        printf 'original-ensure-error\n' >&2
        return 7
    fi
}
env_newer_than_container() { return 1; }
wait_http() { printf 'wait %s\n' "$*" >> "$CALLS"; }
run_docker() {
    [ "$1" = compose ] && [ "$2" = -f ] && [ "$3" = "$BASE_DIR/docker-compose.yml" ] || return 99
    printf '%s\n' "$*" >> "$CALLS"
    if [ "$4" = "$FAILURE" ]; then
        printf 'original-%s-error\n' "$4" >&2
        return 7
    fi
}
''' + function(install, "install_sources_container") + '\ninstall_sources_container\n'
    calls = tmp_path / "calls"
    durable = tmp_path / "persistent-install.log"
    result = run_bash(script, env={**os.environ, "FAILURE": failure,
                                  "CALLS": str(calls), "FNMUSIC_DURABLE_LOG": str(durable)})
    expected = ['ensure-image']
    if not failure:
        expected.append('wait http://127.0.0.1:8768/healthz 90 2')
    assert calls.read_text().splitlines() == expected
    assert result.returncode == (1 if failure else 0), result.stderr
    if failure:
        assert f"original-{failure}-error" in result.stderr
        assert ("镜像保障失败" if failure == "ensure" else "容器启动失败") in result.stderr
        assert str(durable) in result.stderr
        assert "apt/pip" not in result.stderr


# ------------------------------------------------------ private shared logs ---

def logs_script(repo: Path) -> str:
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    return (f'set -euo pipefail\numask 0077\nBASE_DIR="{repo}"\n'
            f'APP_LOG_DIR="{repo}/logs"\n'
            + function(install, "configure_app_logs")
            + function(install, "log_install"))


@pytest.mark.parametrize("as_root", [False, True])
def test_installer_logs_private_shared_permissions(tmp_path, as_root):
    repo = tmp_path / "repo"
    logs = repo / "logs"
    nested = logs / "exports"
    nested.mkdir(parents=True)
    existing = logs / "proxy.log.2026-10-09"
    snapshot = logs / "env_snapshot.txt"
    export = nested / "support.logzip"
    for path in (existing, snapshot, export):
        path.write_text("private\n")
        path.chmod(0o600)
    unrelated = repo / "private.txt"
    unrelated.write_text("outside\n")
    unrelated.chmod(0o600)
    unrelated_before = unrelated.stat()
    (logs / "linked-file").symlink_to(unrelated)
    (logs / "linked-dir").symlink_to(repo, target_is_directory=True)
    os.link(unrelated, logs / "hardlink")
    # Do not silently escalate the non-root case on machines with sudo.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    write_stub(bindir, "sudo", "exit 1\n")
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    script = logs_script(repo) + 'configure_app_logs\nlog_install "shared install event"\n'
    ran_with_sudo = False
    try:
        if as_root and os.geteuid() != 0:
            sudo = shutil.which("sudo")
            if not sudo or subprocess.run([sudo, "-n", "true"], capture_output=True).returncode:
                pytest.skip("root permission regression requires passwordless sudo")
            if os.geteuid() != 0 and 1000 not in os.getgroups() and os.getgid() != 1000:
                pytest.skip('root permission regression requires membership in group 1000')
            result = subprocess.run([sudo, "-n", BASH, "-c", script], env=env,
                                    capture_output=True, text=True, timeout=30)
            ran_with_sudo = True
        else:
            if os.geteuid() != 0 and 1000 not in os.getgroups() and os.getgid() != 1000:
                pytest.skip("non-root sharing requires membership in group 1000")
            result = run_bash(script, env=env)
        assert result.returncode == 0, result.stderr
        for path in (logs, nested):
            assert path.stat().st_mode & 0o7777 == 0o2770
            assert path.stat().st_gid == 1000
            if as_root or os.geteuid() == 0:
                assert path.stat().st_uid == 0
        for path in (existing, snapshot, export, logs / "install.log"):
            assert path.stat().st_mode & 0o777 == 0o640
            assert path.stat().st_gid == 1000
        assert "shared install event" in (logs / "install.log").read_text()
        assert unrelated.stat().st_mode == unrelated_before.st_mode
        assert unrelated.stat().st_gid == unrelated_before.st_gid
        assert unrelated.read_text() == "outside\n"
        assert (logs / "linked-file").is_symlink()
        assert (logs / "linked-dir").is_symlink()
        # The setgid directory, not caller umask/gid, defines new runtime groups.
        created = logs / "new-runtime.log"
        created.write_text("runtime\n")
        assert created.stat().st_gid == 1000
    finally:
        if ran_with_sudo:
            subprocess.run(["sudo", "-n", "rm", "-rf", str(repo)], check=False)


def test_installer_logs_supports_symlink_checkout_path(tmp_path):
    repo = tmp_path / "physical-repo"
    repo.mkdir()
    alias = tmp_path / "checkout"
    alias.symlink_to(repo, target_is_directory=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    write_stub(bindir, "sudo", "exit 1\n")
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    result = run_bash(logs_script(alias) + 'configure_app_logs "symlink checkout"\n', env=env)
    assert result.returncode == 0, result.stderr
    assert "symlink checkout" in (repo / "logs" / "install.log").read_text()
    if os.geteuid() == 0 or 1000 in os.getgroups() or os.getgid() == 1000:
        assert (repo / "logs").stat().st_gid == 1000


@pytest.mark.parametrize("symlink_target", ["directory", "install-file", "install-hardlink"])
def test_installer_logs_refuses_symlink_targets(tmp_path, symlink_target):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "marker"
    marker.write_text("untouched")
    marker.chmod(0o600)
    before = marker.stat()
    if symlink_target == "directory":
        (repo / "logs").symlink_to(outside, target_is_directory=True)
    else:
        (repo / "logs").mkdir()
        if symlink_target == "install-hardlink":
            os.link(marker, repo / "logs" / "install.log")
        else:
            (repo / "logs" / "install.log").symlink_to(marker)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    write_stub(bindir, "sudo", "exit 1\n")
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    result = run_bash(logs_script(repo) + 'configure_app_logs "unsafe append"\n', env=env)
    assert result.returncode != 0
    assert marker.read_text() == "untouched"
    assert marker.stat().st_mode == before.st_mode
    assert marker.stat().st_gid == before.st_gid
    assert outside.stat().st_mode & 0o7777 != 0o2770


# ------------------------------------------------------ get_fnos_gateway_ports ---

def gateway_block(conf_path: Path) -> str:
    extend = (BASE / "extend.sh").read_text(encoding="utf-8")
    return function(extend, "get_fnos_gateway_ports").replace(
        "/usr/trim/etc/network_gateway_setting.conf", str(conf_path))


GW_TOOLS = ("cat", "python3")


def test_lx_cli_local_paths_preserve_internal_spaces(tmp_path):
    directory = tmp_path / "My Sources"
    directory.mkdir()
    script = directory / "My Source.js"
    script.write_text("/** @name Example */")
    text = (BASE / "install.sh").read_text()
    start = text.index('if [ "${ENABLE_LX}" -eq 1 ]; then', text.index("# 洛雪自定义源："))
    end = text.index("\nMDL_SUMMARY=", start)
    block = text[start:end]
    body = '''set -euo pipefail
ENABLE_LX=1
DEPLOY_MODE=docker
LX_SOURCE_URLS=""
log_info() { :; }
log_err() { printf '%s\\n' "$*" >&2; }
''' + block + '\nprintf "%s" "$LX_SOURCE_URLS"\n'
    env = dict(os.environ, BASE_DIR=str(tmp_path),
               LX_SOURCE_URL_CLI=f"  {script} , https://example.test/other.js  ")
    out = run_bash(body, env=env)
    assert out.returncode == 0, out.stderr
    assert out.stdout == "file:///data/lxmusic/uploads/My Source.js,https://example.test/other.js"
    assert (tmp_path / "sources-data/lxmusic/uploads/My Source.js").read_text() == script.read_text()


def test_gateway_ports_defaults_when_conf_missing(tmp_path):
    script = gateway_block(tmp_path / "absent.conf") + 'get_fnos_gateway_ports\n'
    out = run_bash(script)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "5666 5667"


@pytest.mark.parametrize("text,expected", [
    ('{"http_port": 8666, "https_port": 8667}\n', "8666 8667"),
    # 嵌套结构里只要键名含 http/https + port 且值是数字
    ('{"gateway": {"portal_http_port": "7001", "portal_https_port": 7002}}\n', "7001 7002"),
    # 非 JSON 文本走正则回退（等号/冒号都认）
    ('http_port = 7777\nhttps_port: 8888\n', "7777 8888"),
    # 无关键字的垃圾内容 → 默认端口
    ('not json at all\n', "5666 5667"),
])
def test_gateway_ports_parsing(tmp_path, text, expected):
    conf = tmp_path / "gateway.conf"
    conf.write_text(text, encoding="utf-8")
    out = run_bash(gateway_block(conf) + "get_fnos_gateway_ports\n")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == expected


# ---------------------------------------------------------- verify_acceptance ---

VERIFY_STUBS = """
log_info() { printf 'info %s\\n' "$*"; }
log_warn() { printf 'warn %s\\n' "$*"; }
log_err() { printf 'err %s\\n' "$*" >&2; }
warn_unregistered_mdl_platforms() { :; }
get_fnos_gateway_ports() { printf '5666 5667\\n'; }
# 以下用例锁的是 6b 外网搜索验收语义；3.0.0 起 6b 默认跳过，须显式开启
FNMUSIC_VERIFY_SEARCH=1
TARGET_SOCK=/tmp/verify.sock
MUSICDL_URL=http://mdl.test
MUSICBOX_URL=http://mb.test
LX_URL=http://lx.test
FNMUSIC_ONLINE_SOURCES=
LX_SOURCES=
ENABLE_MUSICDL=0
ENABLE_MUSICBOX=0
ENABLE_LX=0
"""


def curl_stub_body(bindir: Path) -> str:
    log = bindir / "curl.log"
    return f"""
log='{log}'
o_file=""; unix_probe=0; force_000=0
prev=""
for a in "$@"; do
  if [ "$prev" = "-o" ]; then o_file="$a"; prev=""; continue; fi
  if [ "$prev" = "--unix-socket" ]; then unix_probe=1; prev=""; continue; fi
  if [ "$prev" = "--max-time" ] || [ "$prev" = "-H" ] || [ "$prev" = "-X" ]; then prev=""; continue; fi
  case "$a" in
    -o|--unix-socket|--max-time|-H|-X) prev="$a" ;;
    http://*|https://*) url="$a" ;;
  esac
done
printf 'curl %s\\n' "${{url:-?}}" >> "$log"
case "${{url:-}}" in
  */search/track?keyword=test*)
    if [ "${{CURL_401_UNIX_000:-0}}" = "1" ] && [ "$unix_probe" = "1" ]; then printf '000 0.1'; exit 0; fi
    printf '%s %s' "${{CURL_401_CODE:-401}}" "${{CURL_401_TIME:-0.5}}"
    [ -n "$o_file" ] && printf '%s' "${{CURL_401_BODY:-INVALID TOKEN}}" > "$o_file"
    ;;
  */track/stream*)
    [ -n "$o_file" ] && head -c "${{STREAM_BYTES:-20000}}" /dev/zero | tr '\\0' 'x' > "$o_file"
    printf '%s' "${{STREAM_CODE:-206}}"
    ;;
  */api/v1/track/url*)
    printf 'diag-data'
    ;;
  $LX_URL/api/v1/search*)
    printf '%s' "${{SEARCH_LX_JSON:-}}"
    ;;
  $MUSICBOX_URL/api/v1/search*)
    printf '%s' "${{SEARCH_MB_JSON:-}}"
    ;;
  $MUSICDL_URL/search?keyword=*)
    printf '%s' "${{SEARCH_MDL_JSON:-}}"
    ;;
  *)
    printf '200 0.5'
    ;;
esac
"""


def acceptance_bindir(tmp_path: Path, **env: str) -> tuple[Path, dict]:
    bindir = tmp_path / "abin"
    bindir.mkdir(exist_ok=True)
    link_tools(bindir, ("python3", "mktemp", "wc", "awk", "tr", "head", "grep", "cat", "rm"))
    write_stub(bindir, "curl", curl_stub_body(bindir))
    # URL 变量必须进环境：curl 桩是独立进程，靠 env 里的 URL 做 case 匹配
    defaults = {"LX_URL": "http://lx.test", "MUSICDL_URL": "http://mdl.test",
                "MUSICBOX_URL": "http://mb.test"}
    defaults.update(env)
    env_full = {**os.environ, "PATH": str(bindir), **defaults}
    return bindir, env_full


def acceptance_script(tmp_path: Path, flags: str, **env: str) -> subprocess.CompletedProcess:
    extend = (BASE / "extend.sh").read_text(encoding="utf-8")
    _, env_full = acceptance_bindir(tmp_path, **env)
    script = ("set -uo pipefail\n" + VERIFY_STUBS + flags + "\n"
              + function(extend, "verify_acceptance") + "verify_acceptance\n")
    return run_bash(script, env=env_full)


def test_acceptance_401_fast_path_then_empty_search_warns_not_fails(tmp_path):
    # 6a 401 秒回 + 所有源搜索为空 → 只告警不阻断（外部网络波动不回滚）
    result = acceptance_script(
        tmp_path, "ENABLE_MUSICDL=1",
        SEARCH_MDL_JSON=json.dumps({"items": []}))
    assert result.returncode == 0, result.stderr
    assert "验收 6a 通过" in result.stdout
    assert "搜索结果均为空" in result.stdout
    assert "不阻断" not in result.stdout  # 告警文案本身不含该词，靠 rc 锁行为
    assert "err " not in result.stderr


def test_acceptance_musicdl_search_success(tmp_path):
    result = acceptance_script(
        tmp_path, "ENABLE_MUSICDL=1",
        SEARCH_MDL_JSON=json.dumps({"items": [{"id": "mdl-1"}]}),
        STREAM_CODE="206", STREAM_BYTES="20000")
    assert result.returncode == 0, result.stderr
    assert "验收 6b 通过：音源 musicdl" in result.stdout


def test_acceptance_search_never_probes_stream_size(tmp_path):
    # 安装只验搜索；即使媒体不可用，也不自动取流触发下载。
    result = acceptance_script(
        tmp_path, "ENABLE_MUSICDL=1",
        SEARCH_MDL_JSON=json.dumps({"items": [{"id": "mdl-1"}]}),
        STREAM_CODE="206", STREAM_BYTES="100")
    assert result.returncode == 0, result.stderr
    assert "验收 6b 通过" in result.stdout
    log = (tmp_path / "abin" / "curl.log").read_text(encoding="utf-8")
    assert "/track/stream" not in log


def test_acceptance_401_wrong_status_fails(tmp_path):
    result = acceptance_script(tmp_path, "ENABLE_MUSICDL=1", CURL_401_CODE="200",
                               CURL_401_BODY='{"code":0}')
    assert result.returncode == 1
    assert "验收 6a 失败" in result.stderr


def test_acceptance_401_too_slow_fails(tmp_path):
    result = acceptance_script(tmp_path, "ENABLE_MUSICDL=1", CURL_401_TIME="4.2")
    assert result.returncode == 1
    assert "耗时过长" in result.stderr


def test_acceptance_socket_probe_falls_back_to_gateway(tmp_path):
    # socket 探测 000 → 回退网关 https 仍拿 401 → 6a 通过
    result = acceptance_script(tmp_path, "ENABLE_MUSICDL=1", CURL_401_UNIX_000="1")
    assert result.returncode == 0, result.stderr
    assert "验收 6a 通过" in result.stdout


def test_acceptance_lx_search_does_not_resolve_or_stream(tmp_path):
    # 搜索可用即完成安装验收，不解析直链或经代理取流。
    result = acceptance_script(
        tmp_path, "ENABLE_MUSICDL=0 ENABLE_LX=1",
        SEARCH_LX_JSON=json.dumps({"items": [{"id": "lx:kg:abc"}]}),
        STREAM_CODE="404", STREAM_BYTES="0")
    assert result.returncode == 0, result.stderr
    assert "验收 6b 通过" in result.stdout
    log = (tmp_path / "abin" / "curl.log").read_text(encoding="utf-8")
    assert "/api/v1/track/url?" not in log
    assert "/track/stream" not in log


def test_rollback_refuses_when_restore_plan_unverifiable(tmp_path):
    """restore-plan 无法确认身份时绝不停止服务（保留代理运行状态）。"""
    extend = (BASE / "extend.sh").read_text(encoding="utf-8")
    stubs = """
log_info() { printf 'info %s\\n' "$*"; }
log_warn() { printf 'warn %s\\n' "$*"; }
log_err() { printf 'err %s\\n' "$*" >&2; }
takeover() { if [ "$1" = "restore-plan" ]; then return 1; fi; }
sudo() { printf 'sudo %s\\n' "$*" >&2; exit 99; }
"""
    result = run_bash("set -uo pipefail\n" + stubs + function(extend, "rollback")
                      + "rollback")
    assert result.returncode == 1
    assert "无法在停止前确认可恢复身份" in result.stderr
    # systemctl stop 绝不能被调用
    assert "sudo systemctl stop" not in result.stderr


# ------------------------------------------------------ lx_verify_and_activate ---

LX_STUBS = """
log_info() { printf 'info %s\\n' "$*"; }
log_warn() { printf 'warn %s\\n' "$*"; }
log_err() { printf 'err %s\\n' "$*" >&2; }
prompt() { printf '%s' "${PROMPT_ANSWER:-${2:-}}"; }
curl() {
  printf 'curl %s\\n' "$*" >> "${STUB_STATE_DIR}/curl.log"
  case "$*" in
    *"/api/v1/source/verify"*)
      # 校验请求：按轮次返回 VERIFY_REPORT_1 / VERIFY_REPORT_2
      n="$(cat "${STUB_STATE_DIR}/n" 2>/dev/null || echo 0)"
      n=$((n + 1)); echo "$n" > "${STUB_STATE_DIR}/n"
      if [ "$n" -eq 1 ]; then printf '%s' "${VERIFY_REPORT_1}"; else printf '%s' "${VERIFY_REPORT_2:-${VERIFY_REPORT_1}}"; fi
      return 0
      ;;
  esac
  return "${ACTIVATE_RC:-0}"
}
"""


def lx_activation_script(tmp_path: Path, env_url: str, env_path: Path) -> str:
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    state = tmp_path / "lxstate"
    state.mkdir()
    return ("set -uo pipefail\n" + LX_STUBS
            + function(install, "dotenv_escape")
            + function(install, "lx_source_list_json")
            + function(install, "lx_verify_request")
            + function(install, "lx_report_ok")
            + function(install, "lx_report_platforms")
            + function(install, "lx_report_field")
            + function(install, "lx_merge_csv")
            + f'NON_INTERACTIVE=1\nCONTAINER_NAME=fnmusic-sources\n'
            f'BASE_DIR="{BASE}"\nENV_PATH="{env_path}"\n'
            f'STUB_STATE_DIR="{state}"\nLX_SOURCE_URL_CLI="{env_url}"\n'
            + function(install, "lx_verify_and_activate")
            + f'lx_verify_and_activate "{env_url}"\n')


def test_lx_activation_success_writes_platforms_to_env(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LX_SOURCE_URL='http://s/x.js'\nFNMUSIC_LX_ENABLED=true\n",
                        encoding="utf-8")
    report = json.dumps({"ok": True, "data": {"platforms": ["kg", "wy"]}})
    result = run_bash(lx_activation_script(tmp_path, "http://s/x.js", env_file),
                      env={**os.environ,
                           "VERIFY_REPORT_1": report,
                           "STUB_STATE_DIR": str(tmp_path / "lxstate"),
                           "PATH": os.environ["PATH"]})
    assert result.returncode == 0, result.stderr
    # 校验与激活都走 HTTP（lxmusic 8772）
    curl_log = (tmp_path / "lxstate" / "curl.log").read_text(encoding="utf-8")
    assert "/api/v1/source/verify" in curl_log
    assert "-X POST http://127.0.0.1:8772/api/v1/source " in curl_log
    assert "http://s/x.js" in curl_log
    # 平台并集与多源激活种子写回 .env（真实 env_merge 增量合并）
    content = env_file.read_text(encoding="utf-8")
    assert "LX_SOURCES='kg,wy'" in content
    assert "LX_SOURCE_URL='http://s/x.js'" in content
    assert json.loads(content.split("LX_SOURCE_LIST='")[1].split("'")[0]) == [
        {"name": "x.js", "url": "http://s/x.js", "active": True}]
    assert "已写回" in result.stdout


def test_lx_activation_multi_url_activates_all(tmp_path):
    """逗号分隔多 URL：逐个校验、逐个激活，平台并集与全部源写回 .env。"""
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    urls = "http://s/a.js,http://s/b.js"
    result = run_bash(lx_activation_script(tmp_path, urls, env_file),
                      env={**os.environ,
                           "VERIFY_REPORT_1": json.dumps({"ok": True, "data": {"platforms": ["kg"]}}),
                           "VERIFY_REPORT_2": json.dumps({"ok": True, "data": {"platforms": ["wy", "kw"]}}),
                           "STUB_STATE_DIR": str(tmp_path / "lxstate")})
    assert result.returncode == 0, result.stderr
    curl_log = (tmp_path / "lxstate" / "curl.log").read_text(encoding="utf-8")
    # 每个源各一次校验 + 一次激活
    assert curl_log.count("/api/v1/source/verify") == 2
    assert curl_log.count("-X POST http://127.0.0.1:8772/api/v1/source ") == 2
    assert "http://s/a.js" in curl_log and "http://s/b.js" in curl_log
    content = env_file.read_text(encoding="utf-8")
    assert "LX_SOURCES='kg,wy,kw'" in content
    assert "LX_SOURCE_URL='http://s/a.js'" in content
    assert json.loads(content.split("LX_SOURCE_LIST='")[1].split("'")[0]) == [
        {"name": "a.js", "url": "http://s/a.js", "active": True},
        {"name": "b.js", "url": "http://s/b.js", "active": True},
    ]
    assert "平台并集: kg,wy,kw" in result.stdout


def test_lx_activation_noninteractive_failure_aborts(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LX_SOURCE_URL='http://bad/x.js'\n", encoding="utf-8")
    report = json.dumps({"ok": False, "category": "music_url", "message": "源脚本解析失败"})
    result = run_bash(lx_activation_script(tmp_path, "http://bad/x.js", env_file),
                      env={**os.environ, "VERIFY_REPORT_1": report,
                           "STUB_STATE_DIR": str(tmp_path / "lxstate")})
    assert result.returncode == 1
    # 错误分类与报告原文都透出（install_callback 会把 [ERROR] 行顶进应用中心弹窗）
    assert "校验未通过（music_url）" in result.stdout
    assert "源脚本解析失败" in result.stderr
    assert "--lx-skip-verify" in result.stderr  # 给出可操作的跳过校验指引


def test_lx_activation_skip_verify_activates_without_probe(tmp_path):
    """--lx-skip-verify：不做全链路校验，直接 POST 激活并继续。"""
    env_file = tmp_path / ".env"
    env_file.write_text("LX_SOURCE_URL='http://s/x.js'\n", encoding="utf-8")
    state = tmp_path / "lxstate"
    state.mkdir()
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    script = ("set -uo pipefail\n" + LX_STUBS
              + function(install, "dotenv_escape")
              + function(install, "lx_source_list_json")
              + function(install, "lx_verify_request")
              + function(install, "lx_report_ok")
              + function(install, "lx_report_platforms")
              + function(install, "lx_report_field")
              + function(install, "lx_merge_csv")
              + f'NON_INTERACTIVE=1\nCONTAINER_NAME=fnmusic-sources\nLX_SKIP_VERIFY=1\n'
              f'BASE_DIR="{BASE}"\nENV_PATH="{env_file}"\n'
              f'STUB_STATE_DIR="{state}"\nLX_SOURCE_URL_CLI="http://s/x.js"\n'
              + function(install, "lx_verify_and_activate")
              + 'lx_verify_and_activate "http://s/x.js"\n')
    result = run_bash(script, env={**os.environ, "STUB_STATE_DIR": str(state)})
    assert result.returncode == 0, result.stderr
    assert "跳过洛雪源可用性校验" in result.stdout
    # 未走 HTTP 校验（校验次数文件不存在），只有激活 POST
    assert not (state / "n").exists()
    assert "-X POST http://127.0.0.1:8772/api/v1/source " in (
        state / "curl.log").read_text(encoding="utf-8")


def test_lx_activation_empty_report_aborts(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    result = run_bash(lx_activation_script(tmp_path, "http://x/y.js", env_file),
                      env={**os.environ, "VERIFY_REPORT_1": "",
                           "STUB_STATE_DIR": str(tmp_path / "lxstate")})
    assert result.returncode == 1
    assert "校验未通过（无输出）" in result.stdout


def test_lx_activation_interactive_retry_recovers(tmp_path):
    """交互模式：第一次校验失败，重输 URL 后成功并写回新 URL。"""
    env_file = tmp_path / ".env"
    env_file.write_text("LX_SOURCE_URL='http://old/x.js'\n", encoding="utf-8")
    state = tmp_path / "lxstate"
    state.mkdir()
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    ok_report = json.dumps({"ok": True, "data": {"platforms": ["kw"]}})
    script = ("set -uo pipefail\n" + LX_STUBS
              + function(install, "dotenv_escape")
              + function(install, "lx_source_list_json")
              + function(install, "lx_verify_request")
              + function(install, "lx_report_ok")
              + function(install, "lx_report_platforms")
              + function(install, "lx_report_field")
              + function(install, "lx_merge_csv")
              + f'NON_INTERACTIVE=0\nCONTAINER_NAME=fnmusic-sources\n'
              f'BASE_DIR="{BASE}"\nENV_PATH="{env_file}"\n'
              f'STUB_STATE_DIR="{state}"\nLX_SOURCE_URL_CLI="http://old/x.js"\n'
              f'PROMPT_ANSWER="http://new/y.js"\n'
              + function(install, "lx_verify_and_activate")
              + 'lx_verify_and_activate "http://old/x.js"\n')
    result = run_bash(script, env={**os.environ,
                                   "VERIFY_REPORT_1": json.dumps({"ok": False, "category": "search"}),
                                   "VERIFY_REPORT_2": ok_report,
                                   "STUB_STATE_DIR": str(state)})
    assert result.returncode == 0, result.stderr
    # HTTP 校验确实重试了两轮
    assert (state / "n").read_text(encoding="utf-8").strip() == "2"
    content = env_file.read_text(encoding="utf-8")
    assert "LX_SOURCE_URL='http://new/y.js'" in content
    assert "LX_SOURCES='kw'" in content


def test_lx_activation_post_failure_degrades_but_persists_platforms(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("LX_SOURCE_URL='http://s/x.js'\n", encoding="utf-8")
    result = run_bash(lx_activation_script(tmp_path, "http://s/x.js", env_file),
                      env={**os.environ,
                           "VERIFY_REPORT_1": json.dumps({"ok": True, "data": {"platforms": ["kg"]}}),
                           "ACTIVATE_RC": "7",
                           "STUB_STATE_DIR": str(tmp_path / "lxstate")})
    assert result.returncode == 0, result.stderr
    assert "激活请求失败" in result.stdout
    # 校验已通过：平台与激活种子仍写回 .env（容器首启按种子自愈激活）
    content = env_file.read_text(encoding="utf-8")
    assert "LX_SOURCES='kg'" in content
    assert "LX_SOURCE_URL='http://s/x.js'" in content


# ---------------------------------------------------------- ensure_base_image ---

DOCKER_STUB = """
printf 'docker %s\\n' "$*" >> "${STUB_STATE_DIR}/docker.log"
sub="${1:-}"
case "$sub" in
  info) exit ${DOCKER_INFO_RC:-0} ;;
  image)
    # docker image inspect <ref>：$3=ref
    for r in ${DOCKER_LOCAL_REFS:-}; do
      [ "$3" = "$r" ] && exit 0
    done
    exit 1
    ;;
  pull)
    for r in ${DOCKER_PULL_OK_REFS:-}; do
      [ "$3" = "$r" ] && exit 0
    done
    exit 1
    ;;
esac
exit 0
"""


def base_image_bindir(tmp_path: Path) -> Path:
    bindir = tmp_path / "ebin"
    bindir.mkdir()
    # dirname 必须在 PATH：脚本靠它定位 BASE_DIR，缺失会让 .env 写入逃逸沙箱
    link_tools(bindir, ("dirname", "timeout", "mktemp", "date", "chmod", "cp", "rm",
                        "cat", "grep", "cut", "tr", "tail", "sed", "python3"))
    (bindir / "sudo").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    (bindir / "sudo").chmod(0o755)
    write_stub(bindir, "docker", DOCKER_STUB)
    return bindir


def run_base_image(tmp_path: Path, env_text: str | None = None, **env: str
                   ) -> tuple[subprocess.CompletedProcess, Path]:
    # 脚本沙箱副本：BASE_DIR 指向 tmp（proxy/env_merge.py 用真实实现）
    sandbox = tmp_path / "bisandbox"
    (sandbox / "proxy").mkdir(parents=True)
    shutil.copy2(BASE / "ensure_base_image.sh", sandbox / "ensure_base_image.sh")
    (sandbox / "proxy" / "env_merge.py").symlink_to(BASE / "proxy" / "env_merge.py")
    if env_text is not None:
        (sandbox / ".env").write_text(env_text, encoding="utf-8")
    state = tmp_path / "estate"
    state.mkdir(exist_ok=True)
    bindir = base_image_bindir(tmp_path)
    full_env = {**os.environ, "PATH": str(bindir),
                "STUB_STATE_DIR": str(state), "PULL_TIMEOUT": "5",
                **{k: str(v) for k, v in env.items()}}
    # 金丝雀：真实仓库 .env 绝不能被沙箱运行触碰（cwd 兜底同样指向 tmp）
    real_env = BASE / ".env"
    canary = (real_env.exists(), real_env.stat().st_mtime_ns if real_env.exists() else None)
    result = subprocess.run([BASH, str(sandbox / "ensure_base_image.sh")],
                            env=full_env, cwd=str(tmp_path),
                            capture_output=True, text=True, timeout=90)
    if canary[0]:
        assert real_env.stat().st_mtime_ns == canary[1], "沙箱逃逸：真实 .env 被修改！"
    return result, sandbox / ".env"


def docker_log(tmp_path: Path) -> str:
    log = tmp_path / "estate" / "docker.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def test_base_image_docker_unavailable_exits(tmp_path):
    result, _ = run_base_image(tmp_path, DOCKER_INFO_RC=1)
    assert result.returncode == 1
    assert "Docker daemon 不可用" in result.stderr


def test_base_image_manual_reference_only(tmp_path):
    # BASE_IMAGE 手动指定：仅验证该引用，不轮询镜像源
    result, env_file = run_base_image(tmp_path, env_text=None, BASE_IMAGE="reg.local/py:3.13",
                                      DOCKER_PULL_OK_REFS="reg.local/py:3.13")
    assert result.returncode == 0, result.stderr
    log = docker_log(tmp_path)
    assert "pull --quiet reg.local/py:3.13" in log
    assert "docker.1ms.run" not in log
    assert "FNMUSIC_BASE_IMAGE='reg.local/py:3.13'" in env_file.read_text(encoding="utf-8")
    assert (env_file.stat().st_mode & 0o777) == 0o640


def test_base_image_local_short_circuits_pull(tmp_path):
    # 本地已有镜像：零 pull 直接选中
    result, env_file = run_base_image(
        tmp_path, env_text=None,
        DOCKER_LOCAL_REFS="docker.1ms.run/library/python:3.13-slim")
    assert result.returncode == 0, result.stderr
    assert "pull" not in docker_log(tmp_path)
    assert "docker.1ms.run/library/python:3.13-slim" in env_file.read_text(encoding="utf-8")


def test_base_image_cached_mirror_reused_without_rewrite(tmp_path):
    cached = "docker.m.daocloud.io/library/python:3.13-slim"
    result, env_file = run_base_image(
        tmp_path, env_text=f"FNMUSIC_BASE_IMAGE='{cached}'\nOTHER='keep'\n",
        DOCKER_PULL_OK_REFS=cached)
    assert result.returncode == 0, result.stderr
    # 选定==缓存：不重写 .env、不产生备份
    assert env_file.read_text(encoding="utf-8") == f"FNMUSIC_BASE_IMAGE='{cached}'\nOTHER='keep'\n"
    assert not list(tmp_path.glob(".env.bak*")) and not list(
        (tmp_path / "bisandbox").glob(".env.bak*"))
    # 缓存源是第一个被尝试的候选
    assert "pull --quiet docker.m.daocloud.io/library/python:3.13-slim" in docker_log(tmp_path)


def test_base_image_cached_official_ref_not_prioritized(tmp_path):
    # 缓存的官方 docker.io 引用不提前，首个尝试来自默认国内镜像
    result, _ = run_base_image(
        tmp_path, env_text="FNMUSIC_BASE_IMAGE='docker.io/library/python:3.13-slim'\n",
        DOCKER_PULL_OK_REFS="docker.1ms.run/library/python:3.13-slim")
    assert result.returncode == 0, result.stderr
    log = docker_log(tmp_path)
    first_pull = next(line for line in log.splitlines() if " pull " in line)
    assert "docker.1ms.run" in first_pull


def test_base_image_falls_through_failed_mirrors(tmp_path):
    # 第一个镜像失败 → 自动切换下一个入列候选成功；未入列的镜像与官方兜底不会被尝试
    good = "docker.m.daocloud.io/library/python:3.13-slim"
    result, env_file = run_base_image(
        tmp_path, env_text=None,
        FNMUSIC_DOCKER_MIRRORS="docker.1ms.run docker.m.daocloud.io hub.rat.dev",
        FNMUSIC_MIRROR_TRIES="2",
        DOCKER_PULL_OK_REFS=good)
    assert result.returncode == 0, result.stderr
    pulls = [line for line in docker_log(tmp_path).splitlines() if " pull " in line]
    assert len(pulls) == 2  # 1ms 失败一次后 daocloud 命中
    assert "pull --quiet docker.1ms.run" in pulls[0]
    assert "pull --quiet docker.m.daocloud.io" in pulls[1]
    assert "hub.rat.dev" not in docker_log(tmp_path)      # 未入镜像源上限
    assert "pull --quiet python:3.13-slim" not in docker_log(tmp_path)  # 官方兜底未触发
    assert f"FNMUSIC_BASE_IMAGE='{good}'" in env_file.read_text(encoding="utf-8")


def test_base_image_all_candidates_fail_exits_with_hint(tmp_path):
    result, _ = run_base_image(tmp_path, env_text=None, BASE_IMAGE="reg.invalid/py:3.13")
    assert result.returncode == 1
    assert "所有基础镜像候选均拉取失败" in result.stderr
    assert "BASE_IMAGE" in result.stderr  # 给出可操作的手动指定提示


def test_base_image_write_preserves_existing_env(tmp_path):
    # 写入 FNMUSIC_BASE_IMAGE 走 env_merge：其他键原样保留
    result, env_file = run_base_image(
        tmp_path, env_text="LX_SOURCE_URL='http://s/x.js'\nSECRET_KEY='keep-me'\n",
        DOCKER_PULL_OK_REFS="docker.1ms.run/library/python:3.13-slim")
    assert result.returncode == 0, result.stderr
    content = env_file.read_text(encoding="utf-8")
    assert "LX_SOURCE_URL='http://s/x.js'" in content
    assert "SECRET_KEY='keep-me'" in content
    assert "FNMUSIC_BASE_IMAGE='docker.1ms.run/library/python:3.13-slim'" in content


# ----------------------------------------------------------- netease_login.sh ---

NETEASE_TOOLS = ("dirname", "grep", "cut", "tr", "tail", "date", "cat", "jq", "printf")


def netease_curl_stub(bindir: Path) -> str:
    # 普通字符串（f-string 会把 JSON 花括号当替换字段）；默认 JSON 放在变量赋值
    # 里而不是 ${VAR:-默认} 展开内（否则花括号被 bash 提前截断）
    body = """
printf 'curl %s\\n' "$*" >> '__LOG__'
url=""; method="GET"; prev=""
for a in "$@"; do
  if [ "$prev" = "-X" ]; then method="$a"; prev=""; continue; fi
  case "$a" in
    -X) prev="$a" ;;
    --max-time) prev="$a" ;;
    http://*|https://*) url="$a" ;;
  esac
done
STATUS_JSON="${NETEASE_STATUS_JSON:-}"
LOGIN_JSON="${NETEASE_LOGIN_JSON:-}"
CHECK_JSON="${NETEASE_CHECK_JSON:-}"
[ -n "$STATUS_JSON" ] || STATUS_JSON='{"ok":true,"data":{"logged_in":false}}'
[ -n "$LOGIN_JSON" ] || LOGIN_JSON='{"ok":true,"data":{"unikey":"u1","qr_ascii":"QR-CODE"}}'
[ -n "$CHECK_JSON" ] || CHECK_JSON='{"ok":true,"data":{"code":803}}'
case "$url" in
  */healthz) [ "${NETEASE_HEALTHZ_OK:-1}" = "1" ] && exit 0 || exit 7 ;;
  */auth/status) printf '%s' "$STATUS_JSON" ;;
  */auth/login)
    if [ "$method" = "POST" ]; then
      if [ "${NETEASE_LOGIN_OK:-1}" = "1" ]; then
        printf '%s' "$LOGIN_JSON"
      else
        printf 'garbage'
      fi
    fi
    ;;
  */auth/login/check*) printf '%s' "$CHECK_JSON" ;;
esac
exit 0
"""
    return body.replace("__LOG__", str(bindir / "netease-curl.log"))


def run_netease(tmp_path: Path, **env: str) -> subprocess.CompletedProcess:
    bindir = tmp_path / "nbin"
    bindir.mkdir(exist_ok=True)
    link_tools(bindir, NETEASE_TOOLS)
    write_stub(bindir, "curl", netease_curl_stub(bindir))
    write_stub(bindir, "sleep", "exit 0\n")
    # 沙箱副本：BASE_DIR 内的 .env 读取指向 tmp
    sandbox = tmp_path / "nsandbox"
    sandbox.mkdir(exist_ok=True)
    shutil.copy2(BASE / "netease_login.sh", sandbox / "netease_login.sh")
    full_env = {**os.environ, "PATH": str(bindir), "FNMUSIC_MUSICBOX_URL": "http://mb.test", **env}
    return subprocess.run([BASH, str(sandbox / "netease_login.sh")],
                          env=full_env, capture_output=True, text=True, timeout=60)


def test_netease_login_prefers_new_url_from_environment_and_config(tmp_path):
    env_dir = tmp_path / "environment"
    env_dir.mkdir()
    result = run_netease(env_dir, NETEASE_HEALTHZ_OK="0",
                         FNMUSIC_NETEASE_URL="http://new.test",
                         FNMUSIC_MUSICBOX_URL="http://old.test")
    assert result.returncode == 0
    log = (env_dir / "nbin" / "netease-curl.log").read_text(encoding="utf-8")
    assert "http://new.test/healthz" in log
    config_dir = tmp_path / "config"
    sandbox = config_dir / "nsandbox"
    sandbox.mkdir(parents=True)
    (sandbox / ".env").write_text(
        "FNMUSIC_MUSICBOX_URL=http://old-config.test\n"
        "FNMUSIC_NETEASE_URL=http://new-config.test\n",
        encoding="utf-8",
    )
    result = run_netease(config_dir, NETEASE_HEALTHZ_OK="0",
                         FNMUSIC_NETEASE_URL="", FNMUSIC_MUSICBOX_URL="")
    assert result.returncode == 0
    log = (config_dir / "nbin" / "netease-curl.log").read_text(encoding="utf-8")
    assert "http://new-config.test/healthz" in log


@pytest.mark.skipif(shutil.which("jq") is None, reason="需要 jq")
def test_netease_login_service_down_exits_gracefully(tmp_path):
    result = run_netease(tmp_path, NETEASE_HEALTHZ_OK="0")
    assert result.returncode == 0, result.stderr
    assert "musicbox 音源未运行" in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="需要 jq")
def test_netease_login_already_logged_in(tmp_path):
    result = run_netease(tmp_path, NETEASE_STATUS_JSON=(
        '{"ok":true,"data":{"logged_in":true,"nickname":"tester"}}'))
    assert result.returncode == 0, result.stderr
    assert "网易云已登录：tester" in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="需要 jq")
def test_netease_login_qrcode_flow_success(tmp_path):
    result = run_netease(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "QR-CODE" in result.stdout          # 二维码已展示
    assert "网易云登录成功：已登录用户" in result.stdout  # check 803 → status 兜底昵称


@pytest.mark.skipif(shutil.which("jq") is None, reason="需要 jq")
def test_netease_login_consecutive_failures_terminate(tmp_path):
    result = run_netease(tmp_path, NETEASE_LOGIN_OK="0")
    assert result.returncode == 0, result.stderr
    assert "网络请求连续失败" in result.stdout
    log = (tmp_path / "nbin" / "netease-curl.log").read_text(encoding="utf-8")
    assert log.count("-X POST") == 5  # 恰好 5 次失败后终止


def test_parse_sources_preserves_env_only_when_not_explicit(tmp_path):
    """覆盖安装测试：未显式指定音源时保留存量 .env，显式 --sources 必须优先。"""
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FNMUSIC_LX_ENABLED='true'\nFNMUSIC_MUSICDL_ENABLED='false'\nFNMUSIC_NETEASE_ENABLED='false'\n",
        encoding="utf-8",
    )

    # 提取 parse_sources 及依赖函数
    helpers = r'''
set -eu
log_info() { :; }
log_err() { echo "$*" >&2; }
lx_alias() { echo "kg"; }
lx_merge() { :; }
mdl_merge() { :; }
mdl_platform_lookup() { echo "musicdl kuwo 酷我"; }
source_lookup_by_id() { echo "musicbox netease 网易"; }
apply_source_row() { :; }
'''
    script = (
        helpers
        + f'BASE_DIR="{tmp_path}"\n'
        + function(install, "read_dotenv_value")
        + function(install, "parse_sources")
        + r'''
# 场景 1：未显式指定音源（入参为空串），应沿用存量 .env 中的 lx
parse_sources ""
echo "IMPLICIT: MDL=$ENABLE_MUSICDL BOX=$ENABLE_MUSICBOX LX=$ENABLE_LX KEEP=$KEEP_SOURCES_FROM_ENV"

# 场景 1b：显式指定 auto，同样应沿用存量 .env 中的 lx
parse_sources "auto"
echo "AUTO_ENV: MDL=$ENABLE_MUSICDL BOX=$ENABLE_MUSICBOX LX=$ENABLE_LX KEEP=$KEEP_SOURCES_FROM_ENV"

# 场景 2：显式传入参数（例如 --sources musicbox），必须优先采用显式选择
parse_sources "musicbox"
echo "EXPLICIT: MDL=$ENABLE_MUSICDL BOX=$ENABLE_MUSICBOX LX=$ENABLE_LX KEEP=$KEEP_SOURCES_FROM_ENV"
'''
    )
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert "IMPLICIT: MDL=0 BOX=0 LX=1 KEEP=1" in lines[0]
    assert "AUTO_ENV: MDL=0 BOX=0 LX=1 KEEP=1" in lines[1]
    assert "EXPLICIT: MDL=0 BOX=1 LX=0 KEEP=0" in lines[2]


@pytest.mark.parametrize("script_name", ["install.sh", "extend.sh"])
def test_upgrade_keeps_only_existing_plugin_tools_executable(tmp_path, script_name):
    data = tmp_path / "sources-data"
    tools = data / "music-sources/qqmusic/.lib/bin"
    tools.mkdir(parents=True)
    modes = {tools / "tool": (0o755, 0o700), tools / "data": (0o644, 0o600),
             data / "credential": (0o755, 0o600)}
    for path, (initial, _) in modes.items():
        path.touch(mode=initial)
    text = (BASE / script_name).read_text(encoding="utf-8")
    section = text.split("# 数据卷权限收紧", 1)[1].split("\n", 1)[1].split("\n\n", 1)[0]
    result = run_bash(
        f'BASE_DIR="{tmp_path}"\nSOURCES_DATA_DIR="{data}"\nDEPLOY_MODE=native\n'
        f'source "{BASE}/proxy/install_common.sh"\nchown() {{ :; }}\n' + section)
    assert result.returncode == 0, result.stderr
    for path, (_, expected) in modes.items():
        assert path.stat().st_mode & 0o777 == expected


def test_upgrade_preserves_installed_plugin_until_explicit_switch(tmp_path):
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    plugin = tmp_path / "sources-data/music-sources/qqmusic"
    plugin.mkdir(parents=True)
    (plugin / "manifest.json").write_text('{"id":"qqmusic"}', encoding="utf-8")
    (tmp_path / ".env").write_text(
        "FNMUSIC_SOURCE='qqmusic'\nFNMUSIC_MUSICDL_ENABLED=false\n"
        "FNMUSIC_NETEASE_ENABLED=false\nFNMUSIC_LX_ENABLED=false\n", encoding="utf-8")
    script = (
        'set -eu\nlog_info() { :; }\nlog_err() { echo "$*" >&2; }\n'
        + f'BASE_DIR="{tmp_path}"\nWEBUI_FLAG=false\n'
        + function(install, "read_dotenv_value")
        + function(install, "parse_sources")
        + function(install, "sources_quick_ready")
        + '''
exec 3>&1
curl() { echo "probe $*" >&3; }
parse_sources auto
echo "AUTO $KEEP_SOURCES_FROM_ENV $ENABLE_MUSICDL $ENABLE_MUSICBOX $ENABLE_LX"
sources_quick_ready
SOURCES_EXPLICIT=1
parse_sources musicdl
echo "EXPLICIT $KEEP_SOURCES_FROM_ENV $ENABLE_MUSICDL $ENABLE_MUSICBOX $ENABLE_LX"
sources_quick_ready
''')
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    assert "AUTO 1 0 0 0" in result.stdout
    assert "EXPLICIT 0 1 0 0" in result.stdout
    assert result.stdout.count(":8776/healthz") == result.stdout.count(":8768/healthz") == 1


@pytest.mark.parametrize("mode", ["native", "docker"])
def test_extend_checks_selected_plugin_without_builtin_flags(tmp_path, mode):
    extend = (BASE / "extend.sh").read_text(encoding="utf-8")
    plugin = tmp_path / "sources-data/music-sources/qqmusic"
    plugin.mkdir(parents=True)
    (plugin / "manifest.json").write_text('{"id":"qqmusic"}', encoding="utf-8")
    selection = extend[extend.index("ENABLE_MUSICDL=0"):extend.index("\nrun_docker()")]
    readiness = extend[extend.index("need_start=0"):extend.index("\n# --- 原生形态")]
    waits = extend[extend.index("wait_source() {"):extend.index("\n# 洛雪用户源状态")]
    script = (
        f'set -eu\nBASE_DIR="{tmp_path}"\nFNMUSIC_DEPLOY_MODE={mode}\n'
        'FNMUSIC_SOURCE=qqmusic\nFNMUSIC_MUSICDL_ENABLED=false\n'
        'FNMUSIC_NETEASE_ENABLED=false\nFNMUSIC_LX_ENABLED=false\n'
        'log_err() { echo "$*" >&2; }\nlog_info() { :; }\n'
        'source_healthy() { echo "check $1"; return 1; }\n'
        'wait_http() { echo "wait $1"; }\n'
        + function(extend, "is_enabled") + selection + readiness
        + '\n[ "$need_start" -eq 1 ]\n' + waits)
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "check http://127.0.0.1:8776", "wait http://127.0.0.1:8776/healthz"]


def test_parse_sources_auto_defaults_to_musicdl_when_no_env(tmp_path):
    """全新安装（无 .env）且使用 auto 时默认回退到 musicdl。"""
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    helpers = r'''
set -eu
log_info() { :; }
log_err() { echo "$*" >&2; }
lx_alias() { echo "kg"; }
lx_merge() { :; }
mdl_merge() { :; }
mdl_platform_lookup() { echo "musicdl kuwo 酷我"; }
source_lookup_by_id() { echo "musicbox netease 网易"; }
apply_source_row() { :; }
'''
    script = (
        helpers
        + f'BASE_DIR="{tmp_path}"\n'
        + function(install, "read_dotenv_value")
        + function(install, "parse_sources")
        + r'''
parse_sources "auto"
echo "CLEAN_AUTO: MDL=$ENABLE_MUSICDL BOX=$ENABLE_MUSICBOX LX=$ENABLE_LX KEEP=$KEEP_SOURCES_FROM_ENV"
'''
    )
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    assert "CLEAN_AUTO: MDL=1 BOX=0 LX=0 KEEP=0" in result.stdout.strip()


def test_restore_keep_data_restores_before_deploy_mode(tmp_path):
    """验证 restore_keep_data 能在全新目录下从保留目录成功恢复 .env 与数据项。"""
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    base_dir = tmp_path / "repo"
    keep_dir = tmp_path / "fnmusic-ext-data"
    keep_dir.mkdir(parents=True)
    (keep_dir / ".env").write_text("FNMUSIC_LX_ENABLED='true'\nFNMUSIC_DEPLOY_MODE=native\n", encoding="utf-8")
    (keep_dir / "sources-data").mkdir()
    (keep_dir / "sources-data" / "test.txt").write_text("hello", encoding="utf-8")
    (keep_dir / "README.txt").write_text("ignore", encoding="utf-8")

    stubs = r'''
set -eu
log_info() { printf '[INFO] %s\n' "$*"; }
log_warn() { printf '[WARN] %s\n' "$*"; }
log_err() { printf '[ERROR] %s\n' "$*" >&2; }
'''
    restore_fn = function(install, "restore_keep_data")
    base_str = str(base_dir).replace("\\", "/")
    keep_str = str(keep_dir).replace("\\", "/")
    script = (
        stubs
        + f'BASE_DIR="{base_str}"\n'
        + f'FNMUSIC_KEEP_DIR="{keep_str}"\n'
        + 'RESTORED_FROM_KEEP_DIR=""\n'
        + restore_fn
        + 'restore_keep_data\n'
        + 'echo "RESTORED: $RESTORED_FROM_KEEP_DIR"\n'
    )
    result = run_bash(script)
    assert result.returncode == 0, result.stderr
    assert f"RESTORED: {keep_str}" in result.stdout
    assert (base_dir / ".env").is_file()
    assert "FNMUSIC_LX_ENABLED='true'" in (base_dir / ".env").read_text(encoding="utf-8")
    assert (base_dir / "sources-data" / "test.txt").read_text(encoding="utf-8") == "hello"
    assert not (base_dir / "README.txt").exists()

