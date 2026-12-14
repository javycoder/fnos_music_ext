#!/usr/bin/env bash
# ==============================================================================
# 静态 ffmpeg 安装：按锁定文件下载、校验并落位
# 只在镜像构建层内运行，由 container/Dockerfile 调用；不碰系统包管理器，
# 各源全部失败时以退出码 3 交还给调用方，由其决定是否回退发行版包。
#
# 为什么单独成脚本（2026-12-10 实测，issue #24）：通用包现场构建时，这一步曾耗
# 509 秒，占整次安装 660 秒的 77%。旧的内联下载段只有一份写死的源顺序、只有总
# 超时，既没有慢速熔断也没有断点续传——排在前面的坏源各拖满 300 秒，真正可用
# 的源排在最后。本脚本：
#   1. 先查构建缓存（BuildKit cache mount，跨版本复用）：sha256 与锁定值一致就
#      不再下载；
#   2. 按「发行目录基础 URL」列表依次尝试。国内构建（APT_MIRROR 非空）先走
#      npmmirror 托管的同一份发行产物（国内 CDN，不依赖 GitHub 代理站），再走
#      GitHub 代理站，官方直连兜底；海外构建保持官方直连优先；
#   3. 镜像站候选带速度下限，低于下限持续一段时间即放弃；官方直连不设下限，
#      弱网下慢但能成，不至于退化成发行版包回退；
#   4. 各候选共用一份 .part 断点续传。结果一律按锁定 sha256 校验；换源拼接校验
#      失败时，给当前源一次从头下载的机会。
#
# 日志约定：失败文案只用 "ERROR:" 前缀，不得写出带方括号的 ERROR 标记——应用
# 中心会从安装日志里抓这种行放进失败弹窗（#109），成功路径上的提示不能被误收。
#
# 用法: install-ffmpeg.sh --version-file FILE [--arch amd64|arm64] [--cache-dir DIR]
#                           [--dest PATH] [--license-dest PATH] [--work-dir DIR]
#   --version-file   版本锁定文件（必需）
#   --arch           目标架构，默认取 dpkg --print-architecture
#   --cache-dir      构建缓存目录；给出时先读缓存，成功后回填
#   --dest           二进制落位路径（默认 /usr/local/bin/ffmpeg）
#   --license-dest   许可文本落位路径
#   --work-dir       临时目录（默认 $TMPDIR/fnmusic-ffmpeg）
# 环境变量:
#   APT_MIRROR          非空 = 国内构建，决定链路顺序
#   FFMPEG_MIRROR       GitHub 代理站前缀（默认 https://ghfast.top），内置链路的一个候选
#   FFMPEG_MIRRORS      逃生口：空格分隔的「发行目录基础 URL」列表，非空时替换内置链路。
#                       每个基础 URL 下需有 ffmpeg-linux-<arch>.gz 与 linux-<arch>.LICENSE，
#                       例如 https://registry.npmmirror.com/-/binary/ffmpeg-static/b6.1.1
#                       或 <代理站>/https://github.com/eugeneware/ffmpeg-static/releases/download/b6.1.1
#   FFMPEG_SPEED_LIMIT  镜像站速度下限，字节/秒（默认 102400）
#   FFMPEG_SPEED_TIME   低于下限持续多少秒放弃（默认 20）
# 退出码: 0 = 已安装并通过版本断言
#         3 = 各源下载或 sha256 校验全部失败（调用方可回退发行版包）
#         1 = 配置或安装错误   2 = 用法错误
# ==============================================================================
set -eu

VERSION_FILE=""
ARCH=""
CACHE_DIR=""
DEST="/usr/local/bin/ffmpeg"
LICENSE_DEST="/usr/local/share/licenses/ffmpeg-static/LICENSE"
WORK_DIR="${TMPDIR:-/tmp}/fnmusic-ffmpeg"

log_info() { echo "[INFO] $*"; }
log_warn() { echo "[WARN] $*" >&2; }
log_err() { echo "ERROR: $*" >&2; }

usage() {
    echo "用法: $0 --version-file FILE [--arch amd64|arm64] [--cache-dir DIR] [--dest PATH] [--license-dest PATH] [--work-dir DIR]" >&2
}

while [ $# -gt 0 ]; do
    option="$1"
    case "${option}" in
        --arch|--cache-dir|--dest|--license-dest|--version-file|--work-dir)
            if [ $# -lt 2 ]; then
                usage
                exit 2
            fi ;;
        -h|--help)
            usage
            exit 0 ;;
        *)
            usage
            exit 2 ;;
    esac
    case "${option}" in
        --arch) ARCH="$2" ;;
        --cache-dir) CACHE_DIR="$2" ;;
        --dest) DEST="$2" ;;
        --license-dest) LICENSE_DEST="$2" ;;
        --version-file) VERSION_FILE="$2" ;;
        --work-dir) WORK_DIR="$2" ;;
    esac
    shift 2
done

if [ -z "${VERSION_FILE}" ]; then
    usage
    exit 2
fi
if [ ! -f "${VERSION_FILE}" ]; then
    log_err "缺少版本锁定文件: ${VERSION_FILE}"
    exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
    log_err "构建环境缺少 curl，无法下载静态 ffmpeg。"
    exit 1
fi
# shellcheck disable=SC1090
. "${VERSION_FILE}"

if [ -z "${ARCH}" ]; then
    ARCH="$(dpkg --print-architecture)"
fi
case "${ARCH}" in
    amd64) FFMPEG_ARCH="x64"; FFMPEG_SHA="${FFMPEG_SHA256_X64:-}" ;;
    arm64) FFMPEG_ARCH="arm64"; FFMPEG_SHA="${FFMPEG_SHA256_ARM64:-}" ;;
    *) log_err "不支持的 ffmpeg 架构 ${ARCH}"; exit 1 ;;
esac

is_sha256() { printf '%s' "${1:-}" | grep -Eq '^[0-9a-f]{64}$'; }

if [ -z "${FFMPEG_TAG:-}" ] || [ -z "${FFMPEG_VERSION:-}" ] \
    || ! is_sha256 "${FFMPEG_SHA}" || ! is_sha256 "${FFMPEG_LICENSE_SHA256:-}"; then
    log_err "版本锁定文件 ${VERSION_FILE} 不完整：需要 FFMPEG_TAG、FFMPEG_VERSION、对应架构的 FFMPEG_SHA256_X64 / FFMPEG_SHA256_ARM64 与 FFMPEG_LICENSE_SHA256。"
    exit 1
fi

FFMPEG_SPEED_LIMIT="${FFMPEG_SPEED_LIMIT:-102400}"
FFMPEG_SPEED_TIME="${FFMPEG_SPEED_TIME:-20}"
case "${FFMPEG_SPEED_LIMIT}${FFMPEG_SPEED_TIME}" in
    ''|*[!0-9]*)
        log_err "FFMPEG_SPEED_LIMIT / FFMPEG_SPEED_TIME 必须是非负整数。"
        exit 1 ;;
esac
# 下限为 0 = 不熔断
[ "${FFMPEG_SPEED_LIMIT}" -gt 0 ] || FFMPEG_SPEED_LIMIT=""

# ---------------------------------------------------------------- 下载链路 ---

GITHUB_RELEASE="https://github.com/eugeneware/ffmpeg-static/releases/download/${FFMPEG_TAG}"
NPMMIRROR_RELEASE="https://registry.npmmirror.com/-/binary/ffmpeg-static/${FFMPEG_TAG}"
CHAIN=()

add_source() {
    # 去重：FFMPEG_MIRROR 可能与固定候选重复；空值不进链路
    local entry="${1%/}" existing
    [ -n "${entry}" ] || return 0
    for existing in ${CHAIN[@]+"${CHAIN[@]}"}; do
        [ "${existing}" != "${entry}" ] || return 0
    done
    CHAIN+=("${entry}")
}

if [ -n "${FFMPEG_MIRRORS:-}" ]; then
    # 逃生口：用户给的列表整体替换内置链路（空格分隔，按序尝试）
    # shellcheck disable=SC2086
    for entry in ${FFMPEG_MIRRORS}; do
        add_source "${entry}"
    done
fi
if [ "${#CHAIN[@]}" -eq 0 ]; then
    if [ -n "${FFMPEG_MIRRORS:-}" ]; then
        log_warn "FFMPEG_MIRRORS 里没有可用的地址，改用内置链路。"
    fi
    ffmpeg_proxy="${FFMPEG_MIRROR-https://ghfast.top}"
    if [ -n "${APT_MIRROR:-}" ]; then
        # 国内现场构建：国内 CDN 最先，官方直连兜底（不依赖 GitHub 代理站）
        add_source "${NPMMIRROR_RELEASE}"
        [ -n "${ffmpeg_proxy}" ] && add_source "${ffmpeg_proxy}/${GITHUB_RELEASE}"
        add_source "https://gh-proxy.com/${GITHUB_RELEASE}"
        add_source "https://github.moeyy.xyz/${GITHUB_RELEASE}"
        add_source "${GITHUB_RELEASE}"
    else
        # 海外构建（CI 打包）：官方直连最先，行为与改造前一致
        add_source "${GITHUB_RELEASE}"
        add_source "${NPMMIRROR_RELEASE}"
        [ -n "${ffmpeg_proxy}" ] && add_source "${ffmpeg_proxy}/${GITHUB_RELEASE}"
        add_source "https://gh-proxy.com/${GITHUB_RELEASE}"
    fi
fi

limits_for() {
    # limits_for <基础 URL> → MAX_TIME / SPEED_FLOOR
    # 官方直连是最后兜底：不设速度下限，给足 600 秒；镜像站候选超时或慢于下限就让位
    case "$1" in
        https://github.com/*) MAX_TIME=600; SPEED_FLOOR="" ;;
        *) MAX_TIME=300; SPEED_FLOOR="${FFMPEG_SPEED_LIMIT}" ;;
    esac
}

sha256_of() { sha256sum "$1" | awk '{print $1}'; }
size_of() { [ -e "$1" ] && wc -c < "$1" | tr -d '[:space:]' || printf '0'; }

# 连接层就失败（解析、拒绝、连接超时，一个字节都没收到）的源：本轮内不再重试，
# 否则主包和许可文本要在它上面各等一次连接超时
DEAD=()
is_dead() {
    local entry
    for entry in ${DEAD[@]+"${DEAD[@]}"}; do
        [ "${entry}" != "$1" ] || return 0
    done
    return 1
}

fetch() {
    # fetch <url> <part>：curl 退出码原样返回；续传偏移由 curl 按 .part 已落盘的大小决定
    local url="$1" part="$2" rc=0
    local -a floor_args=()
    if [ -n "${SPEED_FLOOR}" ] && [ "${FFMPEG_SPEED_TIME}" -gt 0 ]; then
        floor_args=(--speed-limit "${SPEED_FLOOR}" --speed-time "${FFMPEG_SPEED_TIME}")
    fi
    curl -fsSL --connect-timeout 10 --max-time "${MAX_TIME}" -C - ${floor_args[@]+"${floor_args[@]}"} \
        -o "${part}" "${url}" || rc=$?
    return "${rc}"
}

keep_file() {
    # keep_file <文件名> <已校验文件> <落位路径>：先回填缓存（原子替换），再落位
    local name="$1" verified="$2" out="$3"
    if [ -n "${CACHE_DIR}" ]; then
        # 缓存只是加速手段：写不进去不影响本次安装
        if ! mkdir -p "${CACHE_DIR}" 2>/dev/null \
            || ! cp -f "${verified}" "${CACHE_DIR}/${name}.tmp" 2>/dev/null \
            || ! mv -f "${CACHE_DIR}/${name}.tmp" "${CACHE_DIR}/${name}" 2>/dev/null; then
            rm -f "${CACHE_DIR}/${name}.tmp"
            log_warn "写入构建缓存 ${CACHE_DIR} 失败，本次安装不受影响。"
        fi
    fi
    mv -f "${verified}" "${out}"
}

obtain_file() {
    # obtain_file <文件名> <锁定 sha256> <落位路径>
    # 返回 0 = 已落位；3 = 各源全部失败（.part 已清理）
    local name="$1" sha="$2" out="$3"
    local base url part rc attempt resuming size have
    if [ -n "${CACHE_DIR}" ] && [ -f "${CACHE_DIR}/${name}" ] \
        && [ "$(sha256_of "${CACHE_DIR}/${name}")" = "${sha}" ]; then
        cp -f "${CACHE_DIR}/${name}" "${out}"
        log_info "构建缓存里的 ${name} 与锁定 sha256 一致，跳过下载。"
        return 0
    fi
    if [ -n "${CACHE_DIR}" ] && [ -s "${CACHE_DIR}/${name}" ]; then
        log_warn "构建缓存里的 ${name} 与锁定 sha256 不一致（锁定版本已变化），重新下载。"
    fi
    part="${WORK_DIR}/${name}.part"
    rm -f "${part}"
    for base in ${CHAIN[@]+"${CHAIN[@]}"}; do
        if is_dead "${base}"; then
            log_info "${name} 跳过 ${base}（本轮连接失败）。"
            continue
        fi
        url="${base}/${name}"
        limits_for "${base}"
        for attempt in 1 2; do
            # 上一轮可能已经把文件收齐（curl 报了中断，但字节其实到全了）：先验，够数就不再下载
            have="$(sha256_of "${part}" 2>/dev/null || true)"
            if [ "${have}" = "${sha}" ]; then
                keep_file "${name}" "${part}" "${out}"
                log_info "${name} 已收齐并通过 sha256 校验。"
                return 0
            fi
            resuming=0
            [ ! -s "${part}" ] || resuming=1
            log_info "尝试从 ${url} 下载 ${name}..."
            rc=0
            fetch "${url}" "${part}" || rc=$?
            have="$(sha256_of "${part}" 2>/dev/null || true)"
            if [ "${rc}" -eq 0 ]; then
                if [ "${have}" = "${sha}" ]; then
                    keep_file "${name}" "${part}" "${out}"
                    log_info "${name} 下载完成并通过 sha256 校验。"
                    return 0
                fi
                rm -f "${part}"
                if [ "${resuming}" -eq 1 ] && [ "${attempt}" -eq 1 ]; then
                    log_warn "${url} 续传后的内容与锁定 sha256 不符，从头重新下载..."
                    continue
                fi
                log_warn "${url} 返回的内容与锁定 sha256 不符，丢弃后换下一个源。"
                break
            fi
            if [ "${rc}" -eq 33 ]; then
                # 服务端不支持 Range（或已有 .part 与它的内容对不上）：从头重来
                log_warn "${url} 不支持断点续传，从头重新下载..."
                rm -f "${part}"
                continue
            fi
            size="$(size_of "${part}")"
            case "${rc}" in
                6|7|28|35|60)
                    # 一个字节都没收到就连不上：下一个文件不再在这个源上重等一次超时
                    if [ "${size}" -eq 0 ]; then
                        is_dead "${base}" || DEAD+=("${base}")
                    fi ;;
            esac
            case "${rc}" in
                # 传输中途断开：同一个源续传重试一次
                18|52|55|56|92)
                    if [ "${size}" -gt 0 ] && [ "${attempt}" -eq 1 ]; then
                        log_warn "${url} 传输中断（curl ${rc}，已收到 ${size} 字节），续传重试..."
                        continue
                    fi ;;
            esac
            # 超时（含低于速度下限，curl 28）不重试同一个源：已收到的字节留给下一个源续传
            log_warn "放弃 ${url}（curl 退出码 ${rc}，已收到 ${size} 字节），换下一个源。"
            break
        done
    done
    rm -f "${part}"
    return 3
}

# ------------------------------------------------------------------- 安装 ---

mkdir -p "${WORK_DIR}" "$(dirname "${DEST}")" "$(dirname "${LICENSE_DEST}")"
trap 'rm -f "${WORK_DIR}/ffmpeg.gz" "${WORK_DIR}/ffmpeg.LICENSE"; rmdir "${WORK_DIR}" 2>/dev/null || true' EXIT

obtain_file "ffmpeg-linux-${FFMPEG_ARCH}.gz" "${FFMPEG_SHA}" "${WORK_DIR}/ffmpeg.gz" || exit "$?"
obtain_file "linux-${FFMPEG_ARCH}.LICENSE" "${FFMPEG_LICENSE_SHA256}" "${WORK_DIR}/ffmpeg.LICENSE" || exit "$?"

gunzip -c "${WORK_DIR}/ffmpeg.gz" > "${DEST}"
chmod 0755 "${DEST}"
mv -f "${WORK_DIR}/ffmpeg.LICENSE" "${LICENSE_DEST}"

# 锁定文件里的 FFMPEG_VERSION 是二进制的真实版本，与发行包标签（b6.1.1）不是一回事。
# 静态包的首行形如 "ffmpeg version 7.0.2-static https://..."：版本号后不能紧跟数字或点，
# 避免 7.0.2 误配 7.0.22。
version_line="$("${DEST}" -version 2>/dev/null | head -n 1 || true)"
case "${version_line}" in
    "ffmpeg version ${FFMPEG_VERSION}"|"ffmpeg version ${FFMPEG_VERSION} "|"ffmpeg version ${FFMPEG_VERSION}"[!0-9.]*)
        log_info "${version_line}" ;;
    *)
        log_err "静态 ffmpeg 版本与锁定值 ${FFMPEG_VERSION} 不符（实际输出：${version_line:-无}）"
        exit 1 ;;
esac
