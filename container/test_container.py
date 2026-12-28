"""容器组装离线测试：supervisord.conf / entrypoint 开关选择 / compose 单服务 / Dockerfile。

不依赖 docker：entrypoint 用假的 supervisord/supervisorctl 走真 shell 逻辑。
"""
import ast
import configparser
import hashlib
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

CONTAINER_DIR = Path(__file__).resolve().parent
REPO_ROOT = CONTAINER_DIR.parent


@pytest.fixture(scope="module")
def supervisord_conf():
    cp = configparser.ConfigParser()
    cp.read(CONTAINER_DIR / "supervisord.conf")
    return cp


def test_supervisord_programs_all_autostart_false(supervisord_conf):
    programs = sorted(s for s in supervisord_conf.sections() if s.startswith("program:"))
    assert programs == [
        "program:lxmusic", "program:lxserver", "program:musicdl", "program:netease",
        "program:source-plugin", "program:webui",
    ]
    for section in programs:
        assert supervisord_conf.get(section, "autostart") == "false"
        assert supervisord_conf.get(section, "autorestart") == "true"
        # 组内进程一起停，避免 uvicorn 子进程残留
        assert supervisord_conf.get(section, "stopasgroup") == "true"
        assert supervisord_conf.get(section, "killasgroup") == "true"
        assert supervisord_conf.get(section, "redirect_stderr") == "true"
        # 日志默认汇到容器 stdout（docker logs 聚合）。lxserver 是唯一例外：
        # issue #108 已证实 stdout 单向管道读不回来，管理页导出拿不到它的运行
        # 日志，因此改为落盘到共享日志根，详见 test_lxserver_logging.py。
        if section == "program:lxserver":
            assert supervisord_conf.get(section, "stdout_logfile").startswith("/data/logs/")
            continue
        assert supervisord_conf.get(section, "stdout_logfile") == "/dev/stdout"
        assert supervisord_conf.get(section, "stdout_logfile_maxbytes") == "0"


def test_supervisord_ports_and_directories(supervisord_conf):
    expected = {
        "musicdl": ("8001", "/srv/musicdl-service"),
        "lxmusic": ("8003", "/srv/lxmusic-service"),
        "webui": ("8004", "/srv/webui-service"),
        "source-plugin": ("8006", "/srv/container"),
    }
    for prog, (port, directory) in expected.items():
        section = f"program:{prog}"
        command = supervisord_conf.get(section, "command")
        assert f"--port {port}" in command
        assert supervisord_conf.get(section, "directory") == directory

    netease_sec = "program:netease"
    assert supervisord_conf.get(netease_sec, "directory") == "/srv/netease-service"
    assert "node app.js" in supervisord_conf.get(netease_sec, "command")
    assert 'PORT="8002"' in supervisord_conf.get(netease_sec, "environment")

    # lxserver 独立 node 进程，通过环境变量注入端口与路径
    lxserver_sec = "program:lxserver"
    assert supervisord_conf.get(lxserver_sec, "directory") == "/srv/lxserver"
    assert "node index.js" in supervisord_conf.get(lxserver_sec, "command")
    assert 'PORT="8005"' in supervisord_conf.get(lxserver_sec, "environment")
    assert 'DATA_PATH="/data/lxserver-meta"' in supervisord_conf.get(lxserver_sec, "environment")
    assert 'CONFIG_PATH="/data/lxserver/config.js"' in supervisord_conf.get(lxserver_sec, "environment")
    lxmusic_env = supervisord_conf.get("program:lxmusic", "environment")
    assert 'LXSERVER_DATA_DIR="/data/lxserver"' in lxmusic_env
    assert 'LXSERVER_DIR="/srv/lxserver"' in lxmusic_env
    assert 'FNMUSIC_NODE_BIN="/usr/local/bin/node"' in lxmusic_env


def test_supervisord_daemon_section(supervisord_conf):
    assert supervisord_conf.get("supervisord", "nodaemon") == "true"
    assert supervisord_conf.get("unix_http_server", "chmod") == "0700"
    assert supervisord_conf.get("supervisorctl", "serverurl") == "unix:///tmp/supervisor.sock"


# ---------------------------------------------------------------- env_flag.sh

def _run_env_flag(env_file: Path, key: str, env_extra: dict | None = None, default: str = "") -> str:
    """source env_flag.sh 后调用 env_flag key，返回标准化输出。"""
    lib = CONTAINER_DIR / "env_flag.sh"
    script = f'. "{lib}"; env_flag {key} {default}\n'
    env = {"PATH": os.environ["PATH"], "FNMUSIC_ENV_FILE": str(env_file)}
    env.update(env_extra or {})
    out = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, env=env, timeout=15,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


def test_env_flag_reads_quoted_and_export_lines(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FNMUSIC_LX_ENABLED='true'\n"
        "export FNMUSIC_WEBUI_ENABLED=\"true\"\n"
        "FNMUSIC_MUSICDL_ENABLED=false\n",
        encoding="utf-8",
    )
    assert _run_env_flag(env_file, "FNMUSIC_LX_ENABLED") == "true"
    assert _run_env_flag(env_file, "FNMUSIC_WEBUI_ENABLED") == "true"
    assert _run_env_flag(env_file, "FNMUSIC_MUSICDL_ENABLED") == "false"


def test_env_flag_env_var_and_default_fallback(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER_KEY=1\n", encoding="utf-8")
    # .env 无该键 → 进程环境变量
    assert _run_env_flag(env_file, "FNMUSIC_LX_ENABLED", {"FNMUSIC_LX_ENABLED": "yes"}) == "true"
    # 都没有 → 默认值
    assert _run_env_flag(env_file, "FNMUSIC_NETEASE_ENABLED") == "false"
    assert _run_env_flag(env_file, "FNMUSIC_NETEASE_ENABLED", default="true") == "true"
    # 非真值关键词一律 false
    assert _run_env_flag(env_file, "FNMUSIC_X", {"FNMUSIC_X": "随便"}) == "false"


def test_env_flag_last_definition_wins(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("FNMUSIC_LX_ENABLED=false\nFNMUSIC_LX_ENABLED=true\n", encoding="utf-8")
    assert _run_env_flag(env_file, "FNMUSIC_LX_ENABLED") == "true"


def test_export_source_env_from_env_file(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LX_SOURCE_URL='https://example.com/lx.js'\n"
        "LX_SOURCE_LIST='[{\"name\":\"a\",\"url\":\"https://example.com/lx.js\",\"active\":true}]'\n"
        "LX_SOURCES=kw,kg\n"
        "MUSICDL_SOURCES=kugou,netease\n",
        encoding="utf-8",
    )
    lib = CONTAINER_DIR / "env_flag.sh"
    script = (f'. "{lib}"; export_source_env; printenv LX_SOURCE_URL; printenv LX_SOURCE_LIST; '
              'printenv LX_SOURCES; printenv MUSICDL_SOURCES\n')
    out = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "FNMUSIC_ENV_FILE": str(env_file)}, timeout=15,
    )
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines == ["https://example.com/lx.js",
                     "[{\"name\":\"a\",\"url\":\"https://example.com/lx.js\",\"active\":true}]",
                     "kw,kg", "kugou,netease"]


# ---------------------------------------------------------------- entrypoint.sh

class FakeSupervisor:
    """假 supervisord/supervisorctl：记录调用，status 恒可用。

    env_dump 给定时，假 supervisord 把自己看到的 ADMIN_PASSWORD 写入该文件，
    用来断言 entrypoint 传给 lxserver 进程的管理密码。
    """

    def __init__(self, bindir: Path, log: Path, env_dump: Path | None = None):
        ctl = bindir / "supervisorctl"
        ctl.write_text(
            textwrap.dedent(f"""\
            #!/bin/sh
            echo "$@" >> "{log}"
            case "$1" in
              pid) exit 0 ;;
              *) exit 0 ;;
            esac
            """),
            encoding="utf-8",
        )
        ctl.chmod(0o755)
        daemon_lines = [
            "#!/bin/sh",
            f'echo "supervisord $*" >> "{log}"',
        ]
        if env_dump is not None:
            daemon_lines.append(f'{{ printenv ADMIN_PASSWORD || :; }} > "{env_dump}" 2>/dev/null')
        daemon_lines += [
            "sleep 0.3",
            "exit 0",
        ]
        daemon = bindir / "supervisord"
        daemon.write_text("\n".join(daemon_lines) + "\n", encoding="utf-8")
        daemon.chmod(0o755)


def _run_entrypoint(
    fake_bin: Path, env_file: Path, log: Path, tmp_path: Path | None = None,
    extra_env: dict | None = None,
) -> list[str]:
    """跑真实 entrypoint.sh，返回 supervisorctl 的调用序列（去掉 supervisord 行）。"""
    env = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "ENV_FLAG_LIB": str(CONTAINER_DIR / "env_flag.sh"),
        "SUPERVISOR_CONF": "/nonexistent/supervisord.conf",
        "FNMUSIC_ENV_FILE": str(env_file),
    }
    if tmp_path is not None:
        data_dir = tmp_path / "data"
        env["DATA_PATH"] = str(data_dir / "lxserver")
        env["LX_DATA_DIR"] = str(data_dir / "lxmusic")
        # 镜像容器形态的 XDG_DATA_HOME=/data：musicbox cookie 启发判断用
        env["XDG_DATA_HOME"] = str(data_dir)
        # 真实环境 Dockerfile ENV 与 native systemd unit 都导出日志根；
        # 宿主测试不设会落到只读 /repo，entrypoint 建目录即失败
        env["FNMUSIC_LOG_DIR"] = str(tmp_path / "logs")
    env.update(extra_env or {})
    proc = subprocess.run(
        ["sh", str(CONTAINER_DIR / "entrypoint.sh")],
        capture_output=True, text=True, timeout=30,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    calls = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("supervisord ")]
    calls = [c.replace("-c /nonexistent/supervisord.conf ", "") for c in calls]
    # 套接字就绪探测的 pid 轮询不算启动动作
    return [c for c in calls if c != "pid"]


@pytest.fixture()
def entrypoint_env(tmp_path):
    log = tmp_path / "ctl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    FakeSupervisor(fake_bin, log)
    env_file = tmp_path / ".env"

    def run(env_text: str) -> list[str]:
        env_file.write_text(env_text, encoding="utf-8")
        log.write_text("", encoding="utf-8")
        return _run_entrypoint(fake_bin, env_file, log, tmp_path)

    return run


@pytest.mark.parametrize("env_text,expected", [
    # 单源：只启动所选音源
    ("FNMUSIC_MUSICDL_ENABLED=true\n", ["start musicdl"]),
    ("FNMUSIC_NETEASE_ENABLED=true\n", ["start netease"]),
    ("FNMUSIC_LX_ENABLED=true\n", ["start lxserver", "start lxmusic"]),
    # WebUI 独立开关
    ("FNMUSIC_LX_ENABLED=true\nFNMUSIC_WEBUI_ENABLED=true\n", ["start lxserver", "start lxmusic", "start webui"]),
    ("FNMUSIC_WEBUI_ENABLED=true\n", ["start webui"]),
    # 旧多源并存：只取第一个命中（musicdl 优先），不重复拉起
    ("FNMUSIC_MUSICDL_ENABLED=true\nFNMUSIC_NETEASE_ENABLED=true\nFNMUSIC_LX_ENABLED=true\n",
     ["start musicdl"]),
    # 全关：什么源都不启动
    ("FNMUSIC_MUSICDL_ENABLED=false\n", []),
])
def test_entrypoint_starts_selected_programs(entrypoint_env, env_text, expected):
    assert entrypoint_env(env_text) == expected


def _entrypoint_with_env(tmp_path, env_text, extra_env):
    log = tmp_path / "ctl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    FakeSupervisor(fake_bin, log)
    env_file = tmp_path / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    log.write_text("", encoding="utf-8")
    return _run_entrypoint(fake_bin, env_file, log, tmp_path, extra_env=extra_env)


def test_entrypoint_plugin_source_starts_slot(tmp_path):
    """权威键指向已安装的第三方音源：只拉起插件槽位，内置音源进程不启动。"""
    data = tmp_path / "data"
    (data / "music-sources" / "qqmusic").mkdir(parents=True)
    calls = _entrypoint_with_env(
        tmp_path,
        "FNMUSIC_SOURCE=qqmusic\nFNMUSIC_MUSICDL_ENABLED=true\nFNMUSIC_WEBUI_ENABLED=false\n",
        {"SOURCES_DATA_DIR": str(data)})
    assert calls == ["start source-plugin"]


def test_entrypoint_authoritative_source_beats_legacy_flags(tmp_path):
    calls = _entrypoint_with_env(
        tmp_path, "FNMUSIC_SOURCE=netease\nFNMUSIC_MUSICDL_ENABLED=true\nFNMUSIC_WEBUI_ENABLED=false\n", {})
    assert calls == ["start netease"]


def test_entrypoint_unknown_plugin_source_starts_nothing(tmp_path):
    calls = _entrypoint_with_env(
        tmp_path, "FNMUSIC_SOURCE=ghost\nFNMUSIC_WEBUI_ENABLED=false\n",
        {"SOURCES_DATA_DIR": str(tmp_path / "data")})
    assert calls == []


def test_healthcheck_plugin_source_requires_slot(tmp_path):
    """第三方音源启用时：健康检查看 source-plugin 进程与 8006 健康端点，旧内置开关不要求。"""
    log = tmp_path / "ctl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ctl = fake_bin / "supervisorctl"
    ctl.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{log}"\n'
        'case "$1" in pid) exit 0 ;; esac\n'
        'case " $* " in *" status source-plugin "*) echo "source-plugin RUNNING pid 1" ;; esac\n'
        "exit 0\n",
        encoding="utf-8",
    )
    ctl.chmod(0o755)
    data = tmp_path / "data"
    (data / "music-sources" / "qqmusic").mkdir(parents=True)
    env_file = tmp_path / ".env"
    env_file.write_text("FNMUSIC_SOURCE=qqmusic\nFNMUSIC_LX_ENABLED=true\n", encoding="utf-8")
    curl = fake_bin / "curl"
    curl.write_text("#!/bin/sh\nprintf 200\n", encoding="utf-8")
    curl.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "ENV_FLAG_LIB": str(CONTAINER_DIR / "env_flag.sh"),
        "SUPERVISOR_CONF": "/nonexistent/supervisord.conf",
        "FNMUSIC_ENV_FILE": str(env_file),
        "SOURCES_DATA_DIR": str(data),
    }
    proc = subprocess.run(["sh", str(CONTAINER_DIR / "healthcheck.sh")],
                          capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    calls = log.read_text(encoding="utf-8")
    assert "status source-plugin" in calls
    assert "status lxmusic" not in calls


@pytest.mark.parametrize("provider", ["musicdl", "qqmusic"])
@pytest.mark.parametrize("state,healthy", [("RUNNING", True), ("BACKOFF", False), ("FATAL", False)])
def test_healthcheck_resident_netease_crash_loop(tmp_path, state, healthy, provider):
    """非网易音源 + 歌单常驻：常驻进程 FATAL/BACKOFF（崩溃循环）时健康检查必须失败。

    这段判断原先因续行被写坏（`[ ... ] n && ...` 恒为假）而静默失效，此前没有用例覆盖。
    """
    log = tmp_path / "ctl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ctl = fake_bin / "supervisorctl"
    ctl.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{log}"\n'
        'case "$1" in pid) exit 0 ;; esac\n'
        'case " $* " in *" status netease "*|*" status musicbox "*) '
        f'echo "netease {state} pid 1" ;; esac\n'
        'echo "musicdl RUNNING pid 1"\n'
        'echo "source-plugin RUNNING pid 2"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    ctl.chmod(0o755)
    curl = fake_bin / "curl"
    curl.write_text("#!/bin/sh\nprintf 200\n", encoding="utf-8")
    curl.chmod(0o755)
    env_file = tmp_path / ".env"
    (tmp_path / "data/music-sources/qqmusic").mkdir(parents=True)
    env_file.write_text(
        f"FNMUSIC_SOURCE={provider}\nFNMUSIC_MUSICDL_ENABLED={str(provider == 'musicdl').lower()}\n"
        "FNMUSIC_NETEASE_ENABLED=false\n"
        "FNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\nFNMUSIC_NETEASE_MY_PLAYLISTS=true\n"
        "FNMUSIC_WEBUI_ENABLED=false\n",
        encoding="utf-8",
    )
    env = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "ENV_FLAG_LIB": str(CONTAINER_DIR / "env_flag.sh"),
        "SUPERVISOR_CONF": "/nonexistent/supervisord.conf",
        "FNMUSIC_ENV_FILE": str(env_file),
        "SOURCES_DATA_DIR": str(tmp_path / "data"),
    }
    proc = subprocess.run(["sh", str(CONTAINER_DIR / "healthcheck.sh")],
                          capture_output=True, text=True, timeout=30, env=env)
    output = proc.stderr + proc.stdout
    assert "status netease" in log.read_text(encoding="utf-8"), output
    if healthy:
        assert proc.returncode == 0, output
    else:
        assert proc.returncode == 1, output
        assert "常驻进程崩溃循环" in proc.stderr


def test_shell_scripts_use_real_line_continuations():
    """续行必须是真实的换行。脚本里出现字面的「反斜杠 n + 缩进 + 管道 / && / ||」，
    说明补丁把换行写坏了：轻则给命令多传一个叫 n 的参数，重则让 `[` 条件恒为假
    （healthcheck 的常驻崩溃循环检查就这样静默失效过）。"""
    suspicious = re.compile(re.escape("\\") + r"n[ \t]{2,}(?:\||&&|\|\|)")
    offenders = []
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [name for name in dirnames
                       if not name.startswith(".") and name not in ("node_modules", "sources-data")]
        for filename in filenames:
            if not filename.endswith(".sh"):
                continue
            path = Path(dirpath) / filename
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.split("\n"), 1):
                if suspicious.search(line):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
    assert not offenders, "续行被写成了字面的反斜杠 n：" + ", ".join(offenders)


# ---------------------------------------------------------------- 网易云歌单常驻

def _seed_musicbox_cookie(tmp_path) -> None:
    cookie = tmp_path / "data" / "netease-musicbox" / "cookie.txt"
    cookie.parent.mkdir(parents=True, exist_ok=True)
    cookie.write_text("MUSIC_U=stub;", encoding="utf-8")


def test_entrypoint_resident_starts_musicbox_with_cookie(entrypoint_env, tmp_path):
    """非 musicbox 音源 + 常驻开启 + 盘上有 cookie：拉起 musicbox 供网易账号歌单。"""
    _seed_musicbox_cookie(tmp_path)
    env_text = ("FNMUSIC_MUSICDL_ENABLED=true\n"
                "FNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\n"
                "FNMUSIC_NETEASE_MY_PLAYLISTS=true\n")
    assert entrypoint_env(env_text) == ["start musicdl", "start netease"]


def test_entrypoint_resident_skips_without_cookie(entrypoint_env, tmp_path):
    """常驻开启但盘上无 cookie（未登录）：不拉起，登录后由 webui 对账兜底。"""
    env_text = ("FNMUSIC_MUSICDL_ENABLED=true\n"
                "FNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\n"
                "FNMUSIC_NETEASE_MY_PLAYLISTS=true\n")
    assert entrypoint_env(env_text) == ["start musicdl"]


@pytest.mark.parametrize("mapping,needs_musicbox", [
    ({"a": [], "b": [{"provider": "musicbox", "source": "netease",
                     "kind": "chart", "id": "3778678"}]}, True),
    ({"a": [], "b": []}, False),
    ({}, False),
])
def test_entrypoint_public_resident_considers_every_user(entrypoint_env, mapping, needs_musicbox):
    import json
    env_text = ("FNMUSIC_MUSICDL_ENABLED=true\n"
                "FNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\n"
                "FNMUSIC_PUBLIC_PLAYLISTS_ENABLED=true\n"
                "FNMUSIC_PUBLIC_PLAYLISTS_BY_USER='" + json.dumps(mapping) + "'\n")
    assert entrypoint_env(env_text) == ["start musicdl"] + (["start netease"] if needs_musicbox else [])


@pytest.mark.parametrize("sync_all,selection,personal,needs_musicbox", [
    (True, [{"provider": "musicbox", "source": "netease",
             "kind": "chart", "id": "100"}], [], True),
    (True, [], [{"provider": "musicbox", "source": "netease",
                 "kind": "chart", "id": "200"}], False),
    (False, [{"provider": "musicbox", "source": "netease",
              "kind": "chart", "id": "100"}],
     [{"provider": "musicbox", "source": "netease",
       "kind": "chart", "id": "200"}], True),
    (False, [{"provider": "musicbox", "source": "netease",
              "kind": "chart", "id": "100"}], [], False),
])
def test_entrypoint_public_resident_follows_active_mode(
        entrypoint_env, sync_all, selection, personal, needs_musicbox):
    import json
    by_user = json.dumps({"a": personal})
    env_text = ("FNMUSIC_MUSICDL_ENABLED=true\n"
                "FNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\n"
                "FNMUSIC_PUBLIC_PLAYLISTS_ENABLED=true\n"
                f"FNMUSIC_PUBLIC_PLAYLISTS_SYNC_ALL={'true' if sync_all else 'false'}\n"
                f"FNMUSIC_PUBLIC_PLAYLISTS_SELECTION='{json.dumps(selection)}'\n"
                f"FNMUSIC_PUBLIC_PLAYLISTS_BY_USER='{by_user}'\n")
    assert entrypoint_env(env_text) == ["start musicdl"] + (["start netease"] if needs_musicbox else [])


def test_entrypoint_resident_requires_my_playlists_flag(entrypoint_env, tmp_path):
    """常驻为账号歌单供数：账号歌单开关未开时不空跑 musicbox。"""
    _seed_musicbox_cookie(tmp_path)
    env_text = "FNMUSIC_MUSICDL_ENABLED=true\nFNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\n"
    assert entrypoint_env(env_text) == ["start musicdl"]


def test_entrypoint_musicbox_provider_not_duplicated_by_resident(entrypoint_env, tmp_path):
    """musicbox 本就是当前音源：常驻分支不重复 start。"""
    _seed_musicbox_cookie(tmp_path)
    env_text = ("FNMUSIC_NETEASE_ENABLED=true\n"
                "FNMUSIC_NETEASE_PLAYLIST_RESIDENT=true\n"
                "FNMUSIC_NETEASE_MY_PLAYLISTS=true\n")
    assert entrypoint_env(env_text) == ["start netease"]


# ---------------------------------------------------------------- compose / Dockerfile

def test_compose_single_service_layout():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert list(compose["services"]) == ["fnmusic-sources"]
    svc = compose["services"]["fnmusic-sources"]
    assert svc["build"]["dockerfile"] == "container/Dockerfile"
    assert svc["image"] == "fnmusic-sources:latest"
    # 音源和管理页都只发布在 127.0.0.1；浏览器走飞牛网关
    assert sorted(svc["ports"]) == sorted([
        "127.0.0.1:8768:8001",
        "127.0.0.1:8770:8002",
        "127.0.0.1:8772:8003",
        "127.0.0.1:8774:8004",
        "127.0.0.1:8776:8006",
    ])
    raw = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "0.0.0.0:8770" not in raw
    assert "0.0.0.0:8774" not in raw
    assert "./sources-data:/data" in svc["volumes"]
    assert any(v.startswith(".:/repo") for v in svc["volumes"])
    assert svc["restart"] == "unless-stopped"
    assert svc["healthcheck"]["test"] == ["CMD", "/usr/local/bin/healthcheck.sh"]


def test_compose_build_args_mirror_passthrough():
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    build = compose["services"]["fnmusic-sources"]["build"]
    args = build["args"]
    for name in ("BASE_IMAGE", "PIP_INDEX_URL", "APT_MIRROR", "FFMPEG_MIRRORS"):
        assert name in args and "${" in args[name], f"构建参数 {name} 需从 .env 透传"
    # issue #71：默认构建不依赖 BuildKit 的 network.host 授权。
    # 静态 ffmpeg 下载源逃生口：留空即内置链路，不能写死某个镜像站
    assert args["FFMPEG_MIRRORS"] == "${FNMUSIC_FFMPEG_MIRRORS:-}"
    assert build.get("network", "default") == "default"
    assert not build.get("entitlements")


def _version_file(path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith("#"):
            values[key.strip()] = value.strip()
    return values


def test_dockerfile_slimming_contract():
    """镜像瘦身契约：静态 ffmpeg 逐架构锁定、去重 Node/PyAV、官方 Node 最后安装。"""
    text = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    downloader = (CONTAINER_DIR / "install-ffmpeg.sh").read_text(encoding="utf-8")
    lock = _version_file(CONTAINER_DIR / "ffmpeg.version")
    # 锁定文件：tag + 两架构 gzip 包 sha256 + 许可文本 sha256，均为完整十六进制
    assert lock["FFMPEG_TAG"], "ffmpeg.version 缺少 FFMPEG_TAG"
    for key in ("FFMPEG_SHA256_X64", "FFMPEG_SHA256_ARM64", "FFMPEG_LICENSE_SHA256"):
        assert len(lock[key]) == 64 and all(c in "0123456789abcdef" for c in lock[key]), key
    assert lock["FFMPEG_SHA256_X64"] != lock["FFMPEG_SHA256_ARM64"]
    # 发行包标签不是 FFmpeg 版本号：锁定文件单独给出二进制的真实版本，安装后断言首行
    assert re.fullmatch(r"\d+\.\d+\.\d+", lock["FFMPEG_VERSION"]), lock.get("FFMPEG_VERSION")
    assert '"ffmpeg version ${FFMPEG_VERSION}"[!0-9.]*' in downloader
    # apt 主安装行不再带 Debian ffmpeg；静态包由独立脚本按锁定文件逐架构校验，失败才回退 apt
    assert "COPY container/ffmpeg.version /srv/ffmpeg.version" in text
    assert "COPY container/install-ffmpeg.sh /usr/local/bin/install-fnmusic-ffmpeg" in text
    assert "apt-get install -y --no-install-recommends supervisor ca-certificates unzip curl xz-utils;" in text
    assert "apt-get install -y --no-install-recommends ffmpeg supervisor" not in text
    assert ". /srv/ffmpeg.version;" not in text
    assert '"${FFMPEG_SHA256_X64:-}"' in downloader and '"${FFMPEG_SHA256_ARM64:-}"' in downloader
    assert '"${FFMPEG_LICENSE_SHA256:-}"' in downloader
    assert "eugeneware/ffmpeg-static/releases/download/${FFMPEG_TAG}" in downloader
    assert "/usr/local/bin/ffmpeg" in text
    # 下载链全部失败时的唯一回退：发行版 ffmpeg，回退前给出醒目 WARN
    call = text.index("bash /usr/local/bin/install-fnmusic-ffmpeg --version-file /srv/ffmpeg.version")
    fallback = text.index("apt-get install -y --no-install-recommends ffmpeg;")
    assert call < fallback
    assert text.rfind("[WARN] 静态 ffmpeg 下载或 sha256 校验全部失败", 0, fallback) != -1
    # 只有「各源全部失败」（退出码 3）才回退；架构不支持等硬错误原样失败，不得被回退掩盖
    install_block = text[call:text.index("rm -f /usr/local/bin/install-fnmusic-ffmpeg /srv/ffmpeg.version;")]
    assert '3)' in install_block and '*) exit "${ffmpeg_rc}" ;;' in install_block
    # 下载脚本只在构建层内使用：不留在最终文件系统里
    assert "rm -f /usr/local/bin/install-fnmusic-ffmpeg /srv/ffmpeg.version;" in text
    # 去重：pip 层安装后卸载 av / nodejs-wheel 三件套并断言不在
    assert "pip uninstall -y av nodejs-wheel nodejs-wheel-binaries" in text
    assert 'u.find_spec(n) is not None' in text
    # 官方 Node：锁定 24.19.0，必须在卸载 nodejs-wheel 之后安装（卸载会删掉被覆盖的 node）
    assert "ARG NODE_VERSION=v24.19.0" in text
    pip_uninstall = text.index("pip uninstall -y av nodejs-wheel nodejs-wheel-binaries")
    node_install = text.index('node_file="node-${NODE_VERSION}-linux-${node_arch}.tar.xz"')
    assert pip_uninstall < node_install
    assert text.count("process.version !== want") == 1
    # /usr/local/bin/node 必须是官方 ELF 二进制，而不是 pip 启动器脚本
    assert '"7f454c46"' in text
    assert text.index('"7f454c46"') > text.index('tar -xJf "${node_cache}/${node_file}"')


def test_dockerfile_build_cache_mounts():
    """ffmpeg 与 Node 的下载物进 BuildKit 缓存目录：跨版本复用，不进镜像层。

    通用包现场构建曾因 ffmpeg 下载拖满 509 秒（issue #24）；缓存命中后这一步连同
    Node 的下载都不再发生。缓存目录只是加速手段：镜像运行期行为不变。pip 不在其中：
    它的时间花在索引页上，wheel 缓存不缩短构建（2026-12-10 实测）。
    """
    text = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    mounts = re.findall(r"RUN --mount=type=cache,id=([\w-]+),target=(\S+?),sharing=locked", text)
    assert mounts == [
        ("fnmusic-ffmpeg", "/var/cache/fnmusic/ffmpeg"),
        ("fnmusic-node", "/var/cache/fnmusic/node"),
    ]
    assert text.count("RUN --mount=") == len(mounts)
    # 不写 syntax 指令：它要求先从 Docker Hub 拉前端镜像，国内不可靠
    assert "# syntax=" not in text
    # ffmpeg 脚本读写的缓存目录必须就是挂载点，否则缓存落不下来
    ffmpeg_step = text.split("RUN --mount=type=cache,id=fnmusic-ffmpeg")[1].split("\nRUN ")[0]
    assert "--cache-dir /var/cache/fnmusic/ffmpeg" in ffmpeg_step
    # 运行期不写 pip 缓存的行为不变
    env_block = text.split("ENV ", 1)[1].split("\n\n", 1)[0]
    assert "PIP_NO_CACHE_DIR=1" in env_block
    # Node：发行包落进缓存目录后再解压，缓存包先用新取的 SHASUMS256 校验
    node_step = text.split("RUN --mount=type=cache,id=fnmusic-node")[1].split("\nRUN ")[0]
    assert 'node_cache="/var/cache/fnmusic/node";' in node_step
    assert 'if [ -s "${node_cache}/${node_file}" ] && node_fetch_shasums' in node_step
    assert node_step.index('node_verified "${node_file}.part"') < node_step.index('mv -f "${node_cache}/${node_file}.part"')
    assert node_step.rindex("sha256sum -c -") < node_step.index("tar -xJf")


_NODE_DOWNLOAD_STUBS = """
dpkg() { printf '%s\\n' "${TEST_ARCH}"; }
curl() {
    url= out= next_is_out=0
    for arg do
        if [ "${next_is_out}" -eq 1 ]; then out="${arg}"; next_is_out=0; continue; fi
        case "${arg}" in https://*) url="${arg}" ;; -o) next_is_out=1 ;; esac
    done
    case "${url}" in
        "${NODE_DIST_MIRROR}/${NODE_VERSION}/"*) origin=official ;;
        "https://npmmirror.com/mirrors/node/${NODE_VERSION}/"*) origin=mirror ;;
        *) return 99 ;;
    esac
    asset="${url##*/}"
    printf '%s/%s\\n' "${origin}" "${asset}" >> "${TEST_LOG}"
    cp "${TEST_FIXTURES}/${origin}/${asset}" "${out}"
}
"""


def _run_node_download(tmp_path, arch, *, official, mirror, cached=None):
    """执行真实 Node RUN 的获取/校验段，curl 全部桩化，不解压、不读写系统目录。"""
    dockerfile = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    step = dockerfile.split("RUN --mount=type=cache,id=fnmusic-node", 1)[1].split("\n", 1)[1]
    step = step.split('\n    find "${node_cache}"', 1)[0].removesuffix(" \\")
    step = step.replace('node_cache="/var/cache/fnmusic/node"', 'node_cache="${TEST_CACHE}"')
    step = step.replace('node_shasums="/tmp/SHASUMS256.txt"', 'node_shasums="${TEST_SHASUMS}"')
    assert '/var/cache/fnmusic/node' not in step and '/tmp/SHASUMS256.txt' not in step
    assert "tar -xJf" not in step

    version = re.search(r"^ARG NODE_VERSION=(\S+)$", dockerfile, re.M)[1]
    node_arch = {"amd64": "x64", "arm64": "arm64"}[arch]
    name = f"node-{version}-linux-{node_arch}.tar.xz"
    other_name = f"node-{version}-linux-s390x.tar.xz"
    good = b"expected Node archive bytes"
    cache = tmp_path / "cache"
    cache.mkdir()
    if cached is not None:
        (cache / name).write_bytes(cached)
    fixtures = tmp_path / "fixtures"
    for origin, kind in [("official", official), ("mirror", mirror)]:
        folder = fixtures / origin
        folder.mkdir(parents=True)
        (folder / name).write_bytes(b"corrupt bytes" if kind == "corrupt" else good)
        manifest_name = other_name if kind == "missing_entry" else name
        checksum = hashlib.sha256(good).hexdigest()
        (folder / "SHASUMS256.txt").write_bytes(f"{checksum}  {manifest_name}\n".encode("ascii"))
    log = tmp_path / "curl.log"
    log.touch()
    result = subprocess.run(
        ["sh", "-c", _NODE_DOWNLOAD_STUBS + step], capture_output=True, text=True, encoding="utf-8",
        env={"PATH": os.environ["PATH"], "NODE_VERSION": version,
             "NODE_DIST_MIRROR": "https://node.example.test/dist", "TEST_ARCH": arch,
             "TEST_CACHE": cache.as_posix(), "TEST_FIXTURES": fixtures.as_posix(),
             "TEST_LOG": log.as_posix(), "TEST_SHASUMS": (tmp_path / "shasums").as_posix()},
        timeout=15,
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    return result, calls, cache, name, good


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
@pytest.mark.parametrize("bad_first", ["corrupt", "missing_entry"])
def test_dockerfile_node_rejects_invalid_mirror_before_caching(tmp_path, arch, bad_first):
    result, calls, cache, name, good = _run_node_download(tmp_path, arch, official=bad_first, mirror="ok")
    assert result.returncode == 0, result.stderr
    # 冷缓存只随实际下载请求相同镜像的校验文件，不先做一轮 SHASUMS256 探测。
    assert calls == [f"official/{name}", "official/SHASUMS256.txt",
                     f"mirror/{name}", "mirror/SHASUMS256.txt"]
    assert "未通过 SHASUMS256 校验" in result.stderr
    assert list(cache.iterdir()) == [cache / name]
    assert (cache / name).read_bytes() == good


def test_dockerfile_node_all_mirrors_invalid_leaves_no_archive(tmp_path):
    result, calls, cache, name, _ = _run_node_download(tmp_path, "amd64", official="corrupt", mirror="corrupt")
    assert result.returncode == 1
    assert calls == [f"official/{name}", "official/SHASUMS256.txt",
                     f"mirror/{name}", "mirror/SHASUMS256.txt"]
    assert not list(cache.iterdir())


def test_dockerfile_node_cache_hit_only_fetches_shasums(tmp_path):
    result, calls, cache, name, good = _run_node_download(
        tmp_path, "amd64", official="ok", mirror="corrupt", cached=b"expected Node archive bytes",
    )
    assert result.returncode == 0, result.stderr
    assert calls == ["official/SHASUMS256.txt"]
    assert (cache / name).read_bytes() == good


def test_dockerfile_assembly():
    text = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    # 单镜像运行时：python + node(lx 沙箱) + ffmpeg(musicdl 试听) + supervisor
    for pkg in ("nodejs", "ffmpeg", "supervisor"):
        assert pkg in text
    for req in ("musicdl-service/requirements.txt",
                "lxmusic-service/requirements.txt", "webui-service/requirements.txt"):
        assert req in text
    assert "netease-service/package.json" in text
    assert "container/lxserver.version" in text
    assert "container/ensure_lxserver_native.sh" in text
    assert "container/install-ffmpeg.sh" in text
    assert "ensure-lxserver-native" in text
    assert "FROM runtime-base AS lx-prepare" in text
    assert "COPY --from=lx-prepare --chown=appuser:appuser /srv/lxserver /srv/lxserver" in text
    assert text.rfind("\nFROM runtime-base\n") > text.rfind("FROM runtime-base AS lx-prepare")
    assert "npm cache clean --force" in text
    assert "/usr/local/include/node" in text
    assert "/usr/local/include " not in text
    assert "/usr/local/include\n" not in text
    assert "lxmusic-service/lxserver_client.py" in text
    for module in ("managed_client.py", "source_runtime.py", "source_cpu.py",
                   "source_worker.cjs", "lx_vm_bridge.cjs"):
        assert f"lxmusic-service/{module}" in text
    assert "lxserver_compat" not in text
    assert "lxmusic-service/js/bridge.js" not in text
    assert text.count("HEALTHCHECK") >= 1
    assert 'ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]' in text
    assert "EXPOSE 8001 8002 8003 8004" in text
    # 非特权运行
    assert "USER appuser" in text
    # 数据卷与仓库挂载点；目录不可 world-writable（bind 挂载后跟宿主机权限）
    assert "/data" in text and "/repo" in text
    assert "chmod 0777" not in text
    # COPY 保留上下文 mode：umask 077 检出下 supervisord.conf 会以 600 进镜像，
    # appuser 读不了配置导致容器起不来；必须显式规范化权限
    assert "chmod 0644 /etc/supervisor/supervisord.conf" in text


def test_container_logging_root_contract():
    text = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    env_block = text.split("ENV ", 1)[1].split("\n\n", 1)[0]
    assert "FNMUSIC_LOG_DIR=/data/logs" in env_block
    assert "groupadd -g 1000 appuser" in text
    assert "useradd -m -u 1000 -g 1000 appuser" in text
    assert "USER appuser" in text
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    service = compose["services"]["fnmusic-sources"]
    assert ".:/repo" in service["volumes"]
    # Host .env values must not replace the image's container-only log root.
    assert "env_file" not in service
    assert "FNMUSIC_LOG_DIR" not in service.get("environment", {})
    env_lib = (CONTAINER_DIR / "env_flag.sh").read_text()
    exports = env_lib.split("export_source_env()", 1)[1]
    assert "FNMUSIC_LOG_DIR" not in exports
    assert "FNMUSIC_HOME" not in exports


def test_dockerfile_network_fallback_resilience():
    """构建容器网络自愈：始终注入备用公共 DNS；apt 回退看索引落地而非退出码；pip 回退官方源。

    背景：宿主 DNS 指向本机（127.x）时 Docker 构建容器回退 8.8.8.8（国内不可达），
    apt-get update 对 DNS 失败只报 W: 警告且退出码为 0，旧版 `if ! apt-get update`
    的回退永远不触发，最终误报 Unable to locate package。getent 探测本身依赖
    DNS/NSS，缺失或失败还可能被 set -e 打死，因此改为不探测、始终注入。
    """
    text = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    apt_step = text.split("# 四个服务的 Python 依赖并集")[0]
    # DNS 自愈：始终注入备用公共 DNS（仅本构建层内生效），不依赖 getent
    assert "getent hosts" not in apt_step
    assert "223.5.5.5" in apt_step and "119.29.29.29" in apt_step
    assert "cat /tmp/resolv.fnmusic" in apt_step
    # 回退触发不能依赖 apt-get update 退出码，必须校验索引真正落地
    assert "if ! apt-get update" not in text
    assert "lists_fetched" in apt_step and "/var/lib/apt/lists" in apt_step
    assert "|| true)" in apt_step  # find 失败不得被 set -e 打死
    # 镜像源与官方源双失败要给出带排查建议的明确错误；禁止 [ERROR] 污染弹窗 grep。
    # 全文件（含注释）不得出现字面 [ERROR]：BuildKit 失败时会带行号回显 Dockerfile
    # 上下文，注释里的字面 [ERROR] 同样会被应用中心弹窗错误摘要误收（issue #109）。
    assert "均未取到索引" in apt_step
    assert "daemon.json" in apt_step
    assert "[ERROR]" not in text
    # ffmpeg 下载脚本在构建层内运行，它的输出同样会进安装日志
    assert "[ERROR]" not in (CONTAINER_DIR / "install-ffmpeg.sh").read_text(encoding="utf-8")
    # 双源失败时必须报告备用 DNS 注入是否真正生效，区分「注入失败」与「源不可达」
    assert "注入未生效" in apt_step
    # pip 步骤：同样自带 DNS 自愈（resolv.conf 改写不跨 RUN 层）+ 官方 PyPI 回退
    pip_step = text.split("# 四个服务的 Python 依赖并集")[1]
    assert "getent hosts" not in pip_step
    assert "223.5.5.5" in pip_step
    assert "https://pypi.org/simple" in pip_step


def test_dockerignore_whitelist_build_context():
    text = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
    code_lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    # 白名单模式：先忽略一切，再放行四个服务目录与 container/
    assert code_lines[0] == "*"
    for keep in ("!musicdl-service/", "!netease-service/", "!lxmusic-service/", "!webui-service/", "!container/"):
        assert keep in code_lines


def _imported_proxy_modules(path: Path, *, relative_to_proxy: bool = False) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "proxy" and len(parts) > 1:
                    modules.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            if relative_to_proxy and node.level == 1:
                if node.module:
                    modules.add(node.module.split(".")[0])
                else:
                    modules.update(alias.name for alias in node.names)
            elif node.module:
                parts = node.module.split(".")
                if parts[0] == "proxy" and len(parts) > 1:
                    modules.add(parts[1])
                elif parts[0] == "proxy":
                    modules.update(alias.name for alias in node.names)
    return modules


def test_dockerfile_copies_proxy_modules_imported_by_services():
    """镜像内服务允许 import proxy.*（webui 复用 .env 安全合并）。

    回归：v2.0.0 首次安装时 webui 进程在容器内 ModuleNotFoundError 崩溃——
    Dockerfile 没有 COPY proxy/，.dockerignore 白名单也没放行。
    """
    text = (CONTAINER_DIR / "Dockerfile").read_text(encoding="utf-8")
    copied = " ".join(ln for ln in text.splitlines() if ln.startswith("COPY"))
    ignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    # proxy/app.py 按部署形态动态导入公共歌单模块；正则扫描静态 import 不容易覆盖。
    required = {"publicplaylists"} | set(re.findall(r"\bproxy/([A-Za-z_]\w*)\.py\b", copied))
    origins: dict[str, str] = {"publicplaylists": "动态导入（proxy/app.py）"}
    for service_dir in ("musicdl-service", "lxmusic-service", "webui-service"):
        for py in sorted((REPO_ROOT / service_dir).glob("*.py")):
            # 测试文件（test_*/conftest）不进镜像、不随服务运行：其跨目录 import
            # （如 lxmusic 测试比对 proxy 的 UA 常量）不构成镜像依赖
            if py.name.startswith("test_") or py.name == "conftest.py":
                continue
            for module_name in _imported_proxy_modules(py):
                required.add(module_name)
                origins.setdefault(module_name, f"{service_dir}/{py.name}")

    pending = set(required)
    while pending:
        module_name = pending.pop()
        proxy_file = REPO_ROOT / "proxy" / f"{module_name}.py"
        if not proxy_file.is_file():
            continue
        for dependency in _imported_proxy_modules(proxy_file, relative_to_proxy=True):
            if dependency not in required:
                required.add(dependency)
                origins.setdefault(dependency, f"proxy/{module_name}.py")
                pending.add(dependency)

    for module_name in sorted(required):
        origin = origins.get(module_name, "Dockerfile COPY")
        if (REPO_ROOT / "proxy" / f"{module_name}.py").is_file():
            module = f"proxy/{module_name}.py"
            assert module in copied, f"{origin} 依赖 {module}，Dockerfile 需 COPY 进镜像"
            assert f"!{module}" in ignore, f"{origin} 依赖 {module}，.dockerignore 需放行构建上下文"
            continue
        # 子包按目录放行（proxy/<pkg>/ 与 proxy/<pkg>/** 都放行才算完整）
        package = f"proxy/{module_name}/"
        assert package in copied, f"{origin} 依赖子包 {package}，Dockerfile 需 COPY 进镜像"
        assert f"!{package}" in ignore and f"!{package}**" in ignore,             f"{origin} 依赖子包 {package}，.dockerignore 需放行目录与其中文件"


def test_entrypoint_creates_log_root_before_supervisord(tmp_path):
    """日志根不存在时 supervisord 因 logfile 目录缺失整体启动失败（CI 实证）。

    entrypoint 必须在拉起 supervisord 前先建日志根；Docker 与 native 共用
    此入口，目录取 FNMUSIC_LOG_DIR（容器 /data/logs，native 为仓库 logs）。
    """
    log = tmp_path / "ctl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    FakeSupervisor(fake_bin, log)
    env_file = tmp_path / ".env"
    env_file.write_text("FNMUSIC_MUSICDL_ENABLED=true\n", encoding="utf-8")
    # 深层不存在的日志根：验证 mkdir -p 语义，而非仅一层目录
    log_root = tmp_path / "repo-root" / "nested" / "logs"
    env = {
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "ENV_FLAG_LIB": str(CONTAINER_DIR / "env_flag.sh"),
        "SUPERVISOR_CONF": "/nonexistent/supervisord.conf",
        "FNMUSIC_ENV_FILE": str(env_file),
        "FNMUSIC_LOG_DIR": str(log_root),
        # 重定向数据目录：宿主 macOS 上 /data 只读，容器外测试必须指到临时目录
        "DATA_PATH": str(tmp_path / "data" / "lxserver"),
        "LXSERVER_META_DATA_DIR": str(tmp_path / "data" / "lxserver-meta"),
        "LX_DATA_DIR": str(tmp_path / "data" / "lxmusic"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
    }
    proc = subprocess.run(
        ["sh", str(CONTAINER_DIR / "entrypoint.sh")],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert log_root.is_dir(), "entrypoint 应在 supervisord 启动前创建日志根目录"
    meta_root = tmp_path / "data" / "lxserver-meta"
    assert (meta_root / "users" / "source" / "_open").is_dir(), (
        "共享元数据 lxserver 应使用独立 DATA_PATH，不扫描用户源目录"
    )


# ---------------------------------------------------------------- lxserver 管理密码

def _lx_config_file(tmp_path: Path) -> Path:
    return tmp_path / "data" / "lxserver" / "config.js"


def _admin_password_seen_by_supervisord(tmp_path: Path, env_text: str, extra_env: dict | None = None) -> str:
    """跑真实 entrypoint.sh，返回 supervisord（lxserver 的父进程）看到的 ADMIN_PASSWORD。"""
    log = tmp_path / "ctl.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    dump = tmp_path / "admin_password.env"
    FakeSupervisor(fake_bin, log, env_dump=dump)
    env_file = tmp_path / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    _run_entrypoint(fake_bin, env_file, log, tmp_path, extra_env=extra_env)
    return dump.read_text(encoding="utf-8").strip("\r\n")


@pytest.mark.parametrize(
    "env_text,extra_env,expected",
    [
        # 未配置自定义密码：上游默认值
        ("FNMUSIC_LX_ENABLED=true\n", None, "123456"),
        # .env 的 LXSERVER_ADMIN_PASSWORD：与 healthcheck、lxmusic 服务同源
        ("FNMUSIC_LX_ENABLED=true\nLXSERVER_ADMIN_PASSWORD='s3cret'\n", None, "s3cret"),
        # 原样传递，不做 JS 转义（特殊字符走环境变量，不经配置文件）
        ("FNMUSIC_LX_ENABLED=true\nLXSERVER_ADMIN_PASSWORD='p\"ass\\wor$d'\n", None, 'p"ass\\wor$d'),
        # 进程环境已有该变量时不被 .env 覆盖（沿用 export_source_env 的优先级）
        ("FNMUSIC_LX_ENABLED=true\nLXSERVER_ADMIN_PASSWORD='from-env-file'\n",
         {"LXSERVER_ADMIN_PASSWORD": "from-process"}, "from-process"),
        # 直接给了上游变量名：保持上游原生语义，原样透传
        ("FNMUSIC_LX_ENABLED=true\n", {"ADMIN_PASSWORD": "upstream-native"}, "upstream-native"),
    ],
)
def test_entrypoint_passes_admin_password_to_lxserver(tmp_path, env_text, extra_env, expected):
    """lxserver 只认 ADMIN_PASSWORD 环境变量：读完配置文件后才应用，优先级最高。

    容器与原生的 lxserver 进程都由 supervisord 拉起，只能继承入口脚本的环境。
    此前密码只写进 config.js 且键名写错，自定义密码从未生效。
    """
    assert _admin_password_seen_by_supervisord(tmp_path, env_text, extra_env) == expected


@pytest.mark.parametrize(
    "env_text,expected_pw",
    [
        ("FNMUSIC_LX_ENABLED=true\n", "123456"),
        # 双引号与反斜杠按 JS 字符串字面量转义，否则生成的配置文件语法错误
        ("FNMUSIC_LX_ENABLED=true\nLXSERVER_ADMIN_PASSWORD='p\"ass\\word'\n", 'p\\"ass\\\\word'),
    ],
)
def test_entrypoint_writes_admin_password_key_into_lxserver_config(entrypoint_env, tmp_path, env_text, expected_pw):
    """初始配置用上游 v2.2 起的键名 admin.password。

    此前写的 frontend.password 是 v2.1 的键名：上游对未知键不报错，静默回落到
    默认密码 123456。
    """
    entrypoint_env(env_text)
    text = _lx_config_file(tmp_path).read_text(encoding="utf-8")
    assert f'"admin.password": "{expected_pw}"' in text
    assert "frontend.password" not in text
    # 对外服务与不安全 VM 保持关闭
    for key in ("player.enableAuth", "subsonic.enable", "webdav.enable", "system.allowUnsafeVM"):
        assert f'"{key}": false' in text, key


@pytest.mark.parametrize("existing", [
    # 上游保存设置后回写的整份配置
    'module.exports = {\n  "serverName": "mine",\n  "admin.password": "123456",\n'
    '  "player.enableAuth": true\n};\n',
    # 修复前生成的旧模板（键名已失效）：升级后原样保留，密码由环境变量纠正
    'module.exports = {\n  serverName: "fnmusic-lxserver",\n  "frontend.password": "old-in-file"\n};\n',
])
def test_entrypoint_keeps_existing_lxserver_config(entrypoint_env, tmp_path, existing):
    """点键格式的既有配置一律不动：用户改过设置，上游也会回写整份配置。"""
    cfg = _lx_config_file(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(existing, encoding="utf-8")
    entrypoint_env("FNMUSIC_LX_ENABLED=true\nLXSERVER_ADMIN_PASSWORD='new-pw'\n")
    assert cfg.read_text(encoding="utf-8") == existing


def test_entrypoint_migrates_legacy_nested_lxserver_config(entrypoint_env, tmp_path):
    """v2.1 的嵌套写法仍迁移为点键模板并使用新键名；迁移后再启动不重复改写。"""
    cfg = _lx_config_file(tmp_path)
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        'module.exports = {\n  frontend: {\n    password: "old"\n  }\n};\n', encoding="utf-8",
    )
    env_text = "FNMUSIC_LX_ENABLED=true\nLXSERVER_ADMIN_PASSWORD='new-pw'\n"
    entrypoint_env(env_text)
    migrated = cfg.read_text(encoding="utf-8")
    assert '"admin.password": "new-pw"' in migrated
    assert "frontend.password" not in migrated
    cfg.write_text(migrated + "// touched by user\n", encoding="utf-8")
    entrypoint_env(env_text)
    assert cfg.read_text(encoding="utf-8").endswith("// touched by user\n")


def _install_function(name):
    text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    start = text.index(name + "() {")
    return text[start:text.index("\n}\n", start) + 3]


def _safe_install_shell(tmp_path, body):
    # shell 的 cwd 位于独占临时目录，且所有参数使用正斜杠路径。
    # 禁止把 Windows 反斜杠路径插入 bash 源码（会吞反斜杠并在仓库内写坏路径）。
    script = "set -euo pipefail\n" + _install_function("read_dotenv_value") + body
    return subprocess.run(
        ["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True,
        timeout=15, env=os.environ.copy(),
    )


def test_install_missing_dotenv_key_is_empty_not_failure(tmp_path):
    (tmp_path / ".env").write_text("CUSTOM_KEY='keep'\n", encoding="utf-8")
    result = _safe_install_shell(tmp_path, '\nvalue="$(read_dotenv_value .env FNMUSIC_LX_ENABLED)"\nprintf "ok:%s" "$value"\n')
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok:"


@pytest.mark.parametrize("enabled", ["true", "1", "yes", "on", "TRUE"])
def test_install_preserves_partial_existing_source_flags(tmp_path, enabled):
    (tmp_path / ".env").write_text(
        f'export FNMUSIC_NETEASE_ENABLED = "{enabled}"\r\n', encoding="utf-8")
    body = _install_function("parse_sources") + '''
BASE_DIR="$PWD"
log_info() { :; }
parse_sources ""
printf '%s:%s:%s:%s' "$ENABLE_MUSICDL" "$ENABLE_MUSICBOX" "$ENABLE_LX" "$KEEP_SOURCES_FROM_ENV"
'''
    result = _safe_install_shell(tmp_path, body)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "0:1:0:1"


def test_install_does_not_unlink_shared_env_lock():
    text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'rm -f "${ENV_PATH}.lock"' not in text
