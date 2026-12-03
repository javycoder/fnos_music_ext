#!/usr/bin/env bash
# scripts/update_lxserver.sh - 更新或预下载 lxserver release 包
# 用法:
#   ./scripts/update_lxserver.sh [TAG] [CACHE_DIR]
#   例如: ./scripts/update_lxserver.sh v2.2.1
# 说明:
#   - 预编译包默认保存在打包构建缓存目录 packaging/fpk/.build/cache/ 中（已被 gitignore），
#     确保本项目源码树保持纯净，不携带任何二进制预编译包；
#   - 本脚本同时负责更新 container/lxserver.version 版本锁定文本文件。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION_FILE="${REPO_ROOT}/container/lxserver.version"
TARGET_TAG="${1:-}"
CACHE_DIR="${2:-${REPO_ROOT}/packaging/fpk/.build/cache}"

mkdir -p "${CACHE_DIR}"

# music-tag-native 平台绑定与 lxserver 发行版独立演进。更新 lxserver 时保留
# 当前锁定值，保证 ARM64 包始终经过 sha256 校验，不会被版本重写意外移除。
LXSERVER_NATIVE_VERSION="${LXSERVER_NATIVE_VERSION:-0.2.5}"
LXSERVER_NATIVE_ARM64_SHA256="${LXSERVER_NATIVE_ARM64_SHA256:-d3cfe25fc2e6f5d4d11861dadd54a62701b60c4a9901988befcdf4551c886461}"

if [ -f "${VERSION_FILE}" ]; then
    # 显式指定上游 tag 时也只更新 lxserver 三项；native 锁定值必须从现场继承。
    # shellcheck disable=SC1090
    source "${VERSION_FILE}"
fi

if [ -z "${TARGET_TAG}" ]; then
    TARGET_TAG="${LXSERVER_TAG:-v2.2.1}"
    EXPECTED_SHA="${LXSERVER_SHA256:-}"
else
    # 已核实发行包的摘要固定在此处；未知 tag 只允许下载后记录计算值。
    case "${TARGET_TAG}" in
        v2.2.0) EXPECTED_SHA="a4bf30a6f3e9437961cbbcba1eb4b88cbe6737c485a2b5a00b72e4e4580ba9d8" ;;
        v2.2.1) EXPECTED_SHA="763bfcd6bd7ac0d23dfe3b8be420cc5a5956f30517d8a016a4ca1e0ec59314b8" ;;
        *) EXPECTED_SHA="" ;;
    esac
fi

ZIP_NAME="lx-music-sync-server-${TARGET_TAG}-server.zip"
TARGET_FILE="${CACHE_DIR}/${ZIP_NAME}"

# 若构建缓存已存在且符合预期 sha256，则跳过下载
if [ -f "${TARGET_FILE}" ] && [ -n "${EXPECTED_SHA}" ]; then
    ACTUAL_SHA="$(sha256sum "${TARGET_FILE}" | awk '{print $1}')"
    if [ "${ACTUAL_SHA}" = "${EXPECTED_SHA}" ]; then
        echo "[INFO] 构建缓存中已存在校验合格的 lxserver 预编译包: ${TARGET_FILE}"
        exit 0
    else
        echo "[WARN] 缓存预编译包 sha256 不符，将重新下载 (${ACTUAL_SHA} != ${EXPECTED_SHA})"
    fi
fi

echo "[INFO] 准备拉取 lxserver ${TARGET_TAG} 预编译包至构建缓存..."

if [ "${CI:-}" = "true" ] || [ "${GITHUB_ACTIONS:-}" = "true" ]; then
    # CI 环境（海外网络）：优先官方直连，国内镜像兜底
    MIRRORS=(
        ""
        "https://ghfast.top"
        "https://gh-proxy.com"
    )
else
    # 国内普通构建环境：优先镜像加速，官方直连兜底
    MIRRORS=(
        "https://ghfast.top"
        "https://gh-proxy.com"
        "https://github.moeyy.xyz"
        ""
    )
fi

BASE_RELEASE="https://github.com/XCQ0607/lxserver/releases/download/${TARGET_TAG}/${ZIP_NAME}"
DOWNLOAD_OK=0
TEMP_FILE="$(mktemp -p "${CACHE_DIR}" .tmp-lxserver-XXXXXX.zip)"

cleanup() {
    rm -f "${TEMP_FILE}"
}
trap cleanup EXIT

for mirror in "${MIRRORS[@]}"; do
    if [ -n "${mirror}" ]; then
        URL="${mirror}/${BASE_RELEASE}"
    else
        URL="${BASE_RELEASE}"
    fi
    echo "[INFO] 尝试下载: ${URL}"
    if curl -fSL --connect-timeout 10 --max-time 300 "${URL}" -o "${TEMP_FILE}"; then
        if [ -s "${TEMP_FILE}" ]; then
            DOWNLOAD_OK=1
            echo "[INFO] 下载成功: ${URL}"
            break
        fi
    fi
    echo "[WARN] 当前镜像拉取失败，尝试下一个..."
done

if [ "${DOWNLOAD_OK}" -ne 1 ]; then
    echo "ERROR: 所有镜像均拉取失败，请检查网络或手动下载 ${BASE_RELEASE} 到 ${TARGET_FILE}" >&2
    exit 1
fi

CALCULATED_SHA="$(sha256sum "${TEMP_FILE}" | awk '{print $1}')"

if [ -n "${EXPECTED_SHA}" ] && [ "${CALCULATED_SHA}" != "${EXPECTED_SHA}" ]; then
    echo "ERROR: sha256 校验失败 (计算: ${CALCULATED_SHA}, 期望: ${EXPECTED_SHA})" >&2
    exit 1
fi

mv "${TEMP_FILE}" "${TARGET_FILE}"
chmod 0644 "${TARGET_FILE}"

# 更新锁定文件
cat <<EOF > "${VERSION_FILE}"
# lxserver 版本锁定与完整性校验文件
# 由 scripts/update_lxserver.sh 维护；Dockerfile 构建与 CI 打包时自动校验
LXSERVER_TAG=${TARGET_TAG}
LXSERVER_ZIP_NAME=${ZIP_NAME}
LXSERVER_SHA256=${CALCULATED_SHA}
LXSERVER_NATIVE_VERSION=${LXSERVER_NATIVE_VERSION}
LXSERVER_NATIVE_ARM64_SHA256=${LXSERVER_NATIVE_ARM64_SHA256}
EOF

echo "[INFO] lxserver ${TARGET_TAG} 缓存与版本锁定更新成功！"
echo "[INFO] 文件: ${TARGET_FILE}"
echo "[INFO] SHA256: ${CALCULATED_SHA}"
