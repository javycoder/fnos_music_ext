#!/usr/bin/env bash
# fnmusic-ext 第三方音乐源管理命令（规范 v1，docs/MUSIC_SOURCE_SPEC.md §9）。
#
# 用法（在应用部署目录执行；逻辑在 proxy/source_plugins.py）：
#   sudo ./sourcectl.sh install <zip | 目录 | URL>
#   sudo ./sourcectl.sh uninstall <id> [--purge]
#   ./sourcectl.sh list | info <id>
#
# 形态自动选择：Docker 形态用运行中的 fnmusic-sources 容器（同镜像内执行，数据卷 /data
# 与仓库 /repo 同一份）；容器未运行时用 docker run 临时挂载同一数据卷；原生形态用
# .venv-sources 的解释器。--base <安装目录> 可指向任意隔离目录（测试 / 多部署排查）。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="${FNMUSIC_HOME:-${SCRIPT_DIR}}"
CONTAINER_NAME="${FNMUSIC_CONTAINER_NAME:-fnmusic-sources}"
DATA_DIR="${SOURCES_DATA_DIR:-${BASE_DIR}/sources-data}"
ENV_PATH="${FNMUSIC_ENV_FILE:-${BASE_DIR}/.env}"
NATIVE=0
export FNMUSIC_SOURCECTL_ISOLATED=0
ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --base)
            [ $# -ge 2 ] || { echo "[sourcectl] --base 需要一个目录参数" >&2; exit 2; }
            FNMUSIC_SOURCECTL_ISOLATED=1
            BASE_DIR="$2"; DATA_DIR="${2}/sources-data"; ENV_PATH="${2}/.env"; shift 2 ;;
        --native) NATIVE=1; shift ;;
        --env-file)
            [ $# -ge 2 ] || { echo "[sourcectl] --env-file 需要一个文件参数" >&2; exit 2; }
            ENV_PATH="$2"; shift 2 ;;
        -h|--help)
            sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) ARGS+=("$1"); shift ;;
    esac
done

if [ "${#ARGS[@]}" -eq 0 ]; then
    echo "[sourcectl] 缺少子命令（install | uninstall | list | info），--help 查看用法" >&2
    exit 2
fi

run_docker() {
    if docker info >/dev/null 2>&1; then
        docker "$@"
    elif command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
        sudo docker "$@"
    else
        return 127
    fi
}

# 原生形态：.venv-sources 的解释器（与音源服务同一份依赖）
native_python() {
    local venv="${FNMUSIC_VENV_SOURCES_DIR:-${BASE_DIR}/.venv-sources}"
    if [ -x "${venv}/bin/python" ]; then
        printf '%s' "${venv}/bin/python"
        return 0
    fi
    return 1
}

run_native() {
    local py
    py="$(native_python)" || {
        echo "[sourcectl] 找不到原生运行时 ${BASE_DIR}/.venv-sources/bin/python；请先完成 fnmusic-ext 原生安装" >&2
        return 1
    }
    # 原生形态的 supervisord 控制命令与日志目录由 unit 环境与 FNMUSIC_HOME 推导
    SOURCES_DATA_DIR="${DATA_DIR}" \
    FNMUSIC_ENV_FILE="${ENV_PATH}" \
    FNMUSIC_DEPLOY_MODE="native" \
    FNMUSIC_HOME="${BASE_DIR}" \
    FNMUSIC_SOURCE_PYTHON="${FNMUSIC_SOURCE_PYTHON:-${py}}" \
    FNMUSIC_SOURCE_LAUNCHER="${FNMUSIC_SOURCE_LAUNCHER:-${SCRIPT_DIR}/container/run_source_plugin.py}" \
    PYTHONPATH="${BASE_DIR}/proxy${PYTHONPATH:+:${PYTHONPATH}}" \
        "${py}" "${BASE_DIR}/proxy/source_plugins.py" --env-file "${ENV_PATH}" --data-root "${DATA_DIR}" "$@"
}

if [ "${NATIVE}" -eq 1 ]; then
    run_native "${ARGS[@]}"
    exit $?
fi

# 宿主目录不一定挂进了容器。先完成打包再发送，避免目录读取失败时安装半份插件。
send_package() {
    if [ -f "$1" ]; then
        cat -- "$1"
        return
    fi
    python3 -I - "$1" <<'PY'
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

root = Path(sys.argv[1])
excluded = {"__pycache__", ".git", ".lib", ".state", ".pytest_cache", ".venv"}
total = 0
with tempfile.TemporaryFile() as package:
    with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for folder, dirs, files in os.walk(root):
            dirs[:] = [name for name in dirs if name not in excluded]
            for name in files:
                if name in ("REQUIREMENTS.md", ".env"):
                    continue
                path = Path(folder) / name
                if path.is_symlink() or not path.is_file():
                    sys.exit(f"[sourcectl] 只允许普通文件：{path}")
                total += path.stat().st_size
                if total > 200 * 1024 * 1024 or len(archive.filelist) >= 5000:
                    sys.exit("[sourcectl] 安装目录体积或文件数超限")
                archive.write(path, path.relative_to(root))
    package.seek(0)
    shutil.copyfileobj(package, sys.stdout.buffer)
PY
}

run_container() {
    local cmd=(/srv/proxy/source_plugins.py --env-file /repo/.env --data-root /data)
    if [ "$(run_docker container inspect -f '{{.State.Running}}' "${CONTAINER_NAME}" 2>/dev/null || true)" = "true" ]; then
        run_docker exec -i -u appuser "${CONTAINER_NAME}" python3 "${cmd[@]}" "$@"
    else
        run_docker run --rm -i --entrypoint python3 -u appuser \
            -v "${DATA_DIR}:/data" -v "${BASE_DIR}:/repo" \
            "fnmusic-sources:latest" "${cmd[@]}" "$@"
    fi
}

# --base 指向隔离目录时不能误用默认容器绑定的线上数据卷。
if [ "${FNMUSIC_SOURCECTL_ISOLATED}" -eq 0 ] && run_docker container inspect "${CONTAINER_NAME}" >/dev/null 2>&1; then
    if [ "${ARGS[0]}" = install ] && [ "${#ARGS[@]}" -eq 2 ] && [ -e "${ARGS[1]}" ]; then
        send_package "${ARGS[1]}" | run_container install -
    else
        run_container "${ARGS[@]}" </dev/null
    fi
    exit $?
fi

# 没有容器：如存在原生运行时则走原生
if [ -x "${FNMUSIC_VENV_SOURCES_DIR:-${BASE_DIR}/.venv-sources}/bin/python" ]; then
    run_native "${ARGS[@]}"
    exit $?
fi

# 最后回退：仓库检出（开发 / 本机测试）直接用脚本所在目录的 proxy/source_plugins.py 与本机 python3
if [ -f "${SCRIPT_DIR}/proxy/source_plugins.py" ] && command -v python3 >/dev/null 2>&1; then
    SOURCES_DATA_DIR="${DATA_DIR}" FNMUSIC_DEPLOY_MODE="${FNMUSIC_DEPLOY_MODE:-docker}" \
    FNMUSIC_SOURCE_PYTHON="${FNMUSIC_SOURCE_PYTHON:-$(command -v python3)}" \
    FNMUSIC_SOURCE_LAUNCHER="${FNMUSIC_SOURCE_LAUNCHER:-${SCRIPT_DIR}/container/run_source_plugin.py}" \
    PYTHONPATH="${SCRIPT_DIR}/proxy${PYTHONPATH:+:${PYTHONPATH}}" \
        python3 "${SCRIPT_DIR}/proxy/source_plugins.py" --env-file "${ENV_PATH}" --data-root "${DATA_DIR}" "${ARGS[@]}"
    exit $?
fi

echo "[sourcectl] 找不到 fnmusic-sources 容器或原生运行时；请在已部署的 fnmusic-ext 3.5.0+ 目录执行" >&2
exit 1
