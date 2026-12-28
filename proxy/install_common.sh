#!/usr/bin/env bash
# Shared installation-only functions. Source after BASE_DIR and log_* definitions.
_INSTALL_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "${_INSTALL_COMMON_DIR}/runtime_common.sh" ]; then
    source "${_INSTALL_COMMON_DIR}/runtime_common.sh"
elif [ -n "${BASE_DIR:-}" ] && [ -f "${BASE_DIR}/proxy/runtime_common.sh" ]; then
    source "${BASE_DIR}/proxy/runtime_common.sh"
fi
# NOTE: installation_lock()/retire_hung_installers() run BEFORE the caller's
# log_* helpers are defined (install.sh acquires the lock at the very top), so
# they must print with plain echo instead of log_warn/log_err.
INSTALL_LOCK_FILE="${FNMUSIC_INSTALL_LOCK_FILE:-/run/fnmusic-ext-install/operation.lock}"

# ------------------------------------------------------------------------------
# 安装阶段计时（3.0.0+）：单槽顺序计时器，帮助把慢安装归因到具体阶段。
# 用法：stage_begin "代理依赖" … stage_end "代理依赖"
# ------------------------------------------------------------------------------
FNMUSIC_STAGE_T0=0
stage_begin() {
    FNMUSIC_STAGE_T0=${SECONDS}
    log_info "▶ 阶段开始: $1"
}
stage_end() {
    log_info "✔ 阶段完成: $1（耗时 $((SECONDS - FNMUSIC_STAGE_T0))s）"
}

restrict_source_data() {
    local root="$1"
    # 仅保留插件依赖中原本就能执行的命令。凭据和其他文件只让属主读写。
    find "${root}" -type d -exec chmod 0700 {} + 2>/dev/null || true
    find "${root}" -type f \( \
        -path "${root}/music-sources/*/.lib/bin/*" -perm -0100 -exec chmod 0700 {} + \
        -o -exec chmod 0600 {} + \) 2>/dev/null || true
}

installation_lock() {
    # flock parent holds this lock; --close prevents systemd/children inheriting it.
    # A chained install -> extend keeps the parent alive. Services never use it.
    case " ${*} " in *' --help '*|*' -h '*|*' --qr '*) return 0 ;; esac
    if [ "${FNMUSIC_INSTALL_LOCK_HELD:-0}" != 1 ]; then
        # Root creates one stable lock inode; retain the caller's uid/HOME/env.
        sudo /usr/bin/python3 "${BASE_DIR}/proxy/takeover.py" prepare-install-lock || return 1
        local attempt
        for attempt in 1 2 3; do
            if flock --exclusive --nonblock --close "${INSTALL_LOCK_FILE}" true 2>/dev/null; then
                # Tiny TOCTOU window vs. a concurrent taker is accepted: the
                # exec'd flock below fails loudly in that rare case (bash exits
                # with flock's non-zero status), same as the previous behavior.
                exec flock --exclusive --nonblock --close "${INSTALL_LOCK_FILE}" \
                    env FNMUSIC_INSTALL_LOCK_HELD=1 /bin/bash "$0" "$@"
            fi
            # Lock is taken: a hung installer from THIS checkout is retired
            # (an interactive wizard stuck on QR login is the common case);
            # foreign holders are reported and abort, never signalled.
            if ! retire_hung_installers; then
                return 1
            fi
            sleep 1
        done
        echo -e "\033[31m[ERROR]\033[0m 安装锁 ${INSTALL_LOCK_FILE} 仍被占用（已重试 3 次）。请确认没有其他安装/扩展/还原正在运行后重试。" >&2
        return 1
    fi
}

retire_hung_installers() {
    # Inspect whoever holds the operation lock and terminate hung installer
    # trees from THIS checkout only. Double guard before any signal:
    #   1) the holder's command line references one of this project's scripts;
    #   2) the command line or its cwd resolves to THIS checkout (BASE_DIR).
    # Anything else (another checkout's copy, an unrelated process, or an
    # invisible root process) is preserved and reported instead.
    # Optional $1 supplies the lock-holders JSON (tests use this to inject).
    local payload holders_raw pid raw cmdline cwd pgid my_pgid killed=0
    if [ -n "${1:-}" ]; then
        payload="$1"
    else
        payload="$(sudo /usr/bin/python3 "${BASE_DIR}/proxy/takeover.py" lock-holders \
            --lock-file "${INSTALL_LOCK_FILE}" 2>/dev/null || true)"
    fi
    # One pid per line for holders with a usable identity.
    holders_raw="$(printf '%s' "${payload}" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for holder in data.get("holders", []):
    if holder.get("pid"):
        print(holder["pid"])
' 2>/dev/null || true)"
    if [ -z "${holders_raw}" ]; then
        echo -e "\033[31m[ERROR]\033[0m 安装锁被占用，但无法识别持有进程（可能是其他用户/根进程持有）。"
        echo -e "\033[31m[ERROR]\033[0m 请确认没有其他安装/扩展/还原正在运行，或手动排查: sudo fuser -v ${INSTALL_LOCK_FILE}" >&2
        return 1
    fi
    my_pgid="$(ps -o pgid= -p $$ 2>/dev/null | tr -d ' ' || true)"
    for pid in ${holders_raw}; do
        raw="$(cat "/proc/${pid}/cmdline" 2>/dev/null | tr '\0' ' ' || true)"
        cmdline="${raw}"
        cwd="$(readlink -f -- "/proc/${pid}/cwd" 2>/dev/null || true)"
        pgid="$(ps -o pgid= -p "${pid}" 2>/dev/null | tr -d ' ' || true)"
        case "${cmdline}" in
            *install.sh*|*extend.sh*|*restore.sh*|*netease_login.sh*|*ensure_base_image.sh*)
                if [ -n "${cmdline}" ] && [[ "${cmdline}" == *"$(readlink -f -- "${BASE_DIR}")"* \
                    || "${cwd}" = "$(readlink -f -- "${BASE_DIR}")" ]]; then
                    # Never signal our own process group (suicide guard).
                    if [ -n "${pgid}" ] && [ "${pgid}" = "${my_pgid}" ]; then
                        echo -e "\033[33m[WARN]\033[0m 锁持有进程与当前脚本同组，跳过终止 (PID ${pid})。"
                        return 1
                    fi
                    echo -e "\033[33m[WARN]\033[0m 终止挂起的本仓库安装进程 (PID ${pid}: ${cmdline})"
                    if [ -n "${pgid}" ]; then
                        kill -TERM -- "-${pgid}" 2>/dev/null || kill -TERM "${pid}" 2>/dev/null || true
                    else
                        kill -TERM "${pid}" 2>/dev/null || true
                    fi
                    killed=1
                else
                    echo -e "\033[31m[ERROR]\033[0m 安装锁由另一份仓库副本持有，保留不终止 (PID ${pid}: ${cmdline:-未知})。"
                    echo -e "\033[31m[ERROR]\033[0m 请到该副本目录处理，或等其结束后重试。" >&2
                    return 1
                fi
                ;;
            *)
                echo -e "\033[31m[ERROR]\033[0m 安装锁持有进程不是本工具脚本，保留不终止 (PID ${pid}: ${cmdline:-未知})。" >&2
                return 1
                ;;
        esac
    done
    if [ "${killed}" -eq 1 ]; then
        # Give the terminated tree a moment to release the lock fd.
        local waited=0
        while [ "${waited}" -lt 10 ]; do
            flock --exclusive --nonblock --close "${INSTALL_LOCK_FILE}" true 2>/dev/null && return 0
            sleep 0.5
            waited=$((waited + 1))
        done
        # Still holding: escalate to SIGKILL for the same guarded targets only.
        for pid in ${holders_raw}; do
            pgid="$(ps -o pgid= -p "${pid}" 2>/dev/null | tr -d ' ' || true)"
            [ -n "${pgid}" ] && [ "${pgid}" != "${my_pgid}" ] \
                && kill -KILL -- "-${pgid}" 2>/dev/null || true
        done
        sleep 1
        flock --exclusive --nonblock --close "${INSTALL_LOCK_FILE}" true 2>/dev/null && return 0
        echo -e "\033[31m[ERROR]\033[0m 已终止挂起进程但安装锁仍未释放，请手动排查: sudo fuser -v ${INSTALL_LOCK_FILE}" >&2
        return 1
    fi
    return 1
}

same_dir() {
    # One checkout is reachable as /home/admin/... and /vol2/home/admin/... on
    # fnOS: compare canonical paths so a symlinked spelling of the SAME directory
    # is never mistaken for a foreign deployment (which would block install/restore).
    local left right
    left="$(readlink -f -- "${1:-}" 2>/dev/null || true)"
    right="$(readlink -f -- "${2:-}" 2>/dev/null || true)"
    [ -n "${left}" ] && [ "${left}" = "${right}" ]
}

unit_working_dir() {
    # WorkingDirectory as recorded in a unit file (no systemd interaction needed).
    python3 - "$1" <<'PY'
import pathlib
import sys

try:
    for line in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("WorkingDirectory="):
            value = line.partition("=")[2].strip()
            if value[:1] in ("'", '"') and value[-1:] == value[:1]:
                value = value[1:-1]
            print(value.replace("%%", "%"))
            break
except OSError:
    pass
PY
}

check_proxy_unit_owner() {
    # Unit ownership is its WorkingDirectory. Accept the caller's "$@" so
    # --adopt (explicit migration) can bypass, mirroring check_deployment_owner.
    local file="/etc/systemd/system/fnmusic-ext.service" wd
    [ -f "${file}" ] || return 0
    wd="$(systemctl show fnmusic-ext.service -p WorkingDirectory --value 2>/dev/null || true)"
    if [ -z "${wd}" ]; then
        # systemctl show can fail or lag behind a manual unit edit; the unit
        # file itself is the ground truth for what would be overwritten.
        wd="$(unit_working_dir "${file}")"
    fi
    if [ -z "${wd}" ]; then
        log_err "无法读取 ${file} 的 WorkingDirectory，拒绝盲目接管该 unit。"
        log_err "请检查该 unit 文件后重试，或手动清理："
        log_err "  sudo systemctl disable --now fnmusic-ext.service && sudo rm '${file}'"
        return 1
    fi
    if same_dir "${wd}" "${BASE_DIR}"; then
        return 0
    fi
    if [ ! -d "${wd}" ]; then
        # Same semantics as takeover.py deployment_conflict for the registry:
        # a deleted checkout cannot be protected, this one may adopt it.
        log_warn "代理 unit 属于已不存在的目录 ${wd}，视为废弃部署，本次将直接接管。"
        return 0
    fi
    case " ${*} " in
        *' --adopt '*)
            log_warn "代理 unit 属于目录 ${wd}，按 --adopt 迁移部署到当前目录 ${BASE_DIR}。"
            return 0
            ;;
    esac
    log_err "代理 unit 属于其他目录 ${wd}（当前目录 ${BASE_DIR}），拒绝停止或覆盖。"
    log_err "  1) 到原目录 ${wd} 执行 ./restore.sh 释放部署；"
    log_err "  2) 确认要把部署迁移到当前目录：追加 --adopt 重新运行；"
    log_err "  3) 手动清理：sudo systemctl disable --now fnmusic-ext.service && sudo rm /etc/systemd/system/fnmusic-ext.service"
    return 1
}

check_deployment_owner() {
    # Machine-wide deployment registry: the unit name, container names and
    # installer lock are global; a second checkout must not silently become
    # the deployment. Pass the script's own "$@" so --adopt (explicit
    # migration) can skip the check. Run AFTER log_* helpers are defined.
    case " ${*} " in *' --adopt '*) return 0 ;; esac
    local out
    if ! out="$(/usr/bin/python3 "${BASE_DIR}/proxy/takeover.py" deployment-check --base "${BASE_DIR}" 2>/dev/null)"; then
        log_err "本机的 fnmusic-ext 部署属于另一目录: ${out}"
        log_err "请在原部署目录维护；若原目录已废弃，请先在其中执行 ./restore.sh 释放部署。"
        log_err "确认要把部署迁移到当前目录，请追加 --adopt 重新运行。"
        return 1
    fi
}

takeover() {
    sudo /usr/bin/python3 "${BASE_DIR}/proxy/takeover.py" "$@"
}

wait_http() {
    local url="$1" tries="${2:-60}" delay="${3:-2}"
    # timeout bounds the whole loop, including slow responses, not only sleeps.
    # 心跳（issue #24）：fpk 安装 55% 阶段长时间无输出让用户以为卡死——等待环
    # 每 30s 打一行已等秒数（随外层 tee 进 fnmusic-app.log / 安装弹窗日志）
    timeout --foreground "$((tries * delay))s" /bin/bash -c '
        start=$(date +%s)
        while ! curl --fail --silent --max-time 4 "$1" >/dev/null 2>&1; do
            sleep "$2"
            now=$(date +%s)
            if (( now - start >= 30 && (now - start) % 30 < $2 )); then
                echo "[INFO] 仍在等待服务就绪 ${3}（已等 $((now - start))s，属首次安装拉起慢的正常现象）..."
            fi
        done
    ' wait-http "${url}" "${delay}" "${url}"
}

reclaim_container() {
    # Compose can reconcile its own containers without destructive rm -f.
    # When --adopt is passed (explicit migration), remove the foreign container
    # so the current checkout's Compose can recreate it cleanly.
    local name="$1" owner="" adopt=0
    case " ${*} " in *' --adopt '*) adopt=1 ;; esac
    if ! run_docker container inspect "${name}" >/dev/null 2>&1; then
        return 0
    fi
    owner="$(run_docker container inspect "${name}" \
        --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' 2>/dev/null || true)"
    if ! same_dir "${owner}" "${BASE_DIR}"; then
        if [ "${adopt}" -eq 1 ]; then
            log_warn "容器 ${name} 属于原目录 ${owner:-未知}，按 --adopt 移除并由当前目录接管。"
            run_docker rm -f "${name}" >/dev/null 2>&1 || true
            return 0
        fi
        log_err "容器 ${name} 不属于当前目录；保留并拒绝接管。请先解决名称/端口冲突。"
        return 1
    fi
}

remove_owned_container() {
    local name="$1"
    if ! run_docker container inspect "${name}" >/dev/null 2>&1; then
        return 0
    fi
    reclaim_container "$@" || return 1
    run_docker rm -f "${name}"
}

APP_IMAGE="fnmusic-sources:latest"
BUILD_FINGERPRINT_LABEL="io.fnmusic-ext.build-fingerprint"

# ------------------------------------------------------------------------------
# 应用镜像保障入口（3.0.0+）：优先随包离线镜像资产，缺失时回落现场构建。
# 2026-11-03 实测：NAS 现场构建中 apt(88.6s)+pip(131.3s) 占 begin→done 261s 的
# 约 84%；FPK 内置 CI 预构建归档后，正常安装不再进入 BuildKit。
# FNMUSIC_IMAGE_BUNDLE: auto（默认，有 assets/image 走离线）| 1（强制离线，资产
# 不可用即失败）| 0（强制现场构建，兼容旧流程的逃生口）。
# ------------------------------------------------------------------------------
# 资产目录在调用时解析（本文件可能在 BASE_DIR 设置前被 source，set -u 下顶层
# 展开 ${BASE_DIR} 会让纯函数测试直接失败）
fnmusic_image_bundle_dir() {
    printf '%s' "${FNMUSIC_IMAGE_BUNDLE_DIR:-${BASE_DIR}/assets/image}"
}

fnmusic_docker_prefix() {
    if docker info >/dev/null 2>&1; then
        printf '%s' "docker"
    elif command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
        printf '%s' "sudo docker"
    else
        return 1
    fi
}

app_image_bundle_mode() {
    case "${FNMUSIC_IMAGE_BUNDLE:-auto}" in
        1|true|yes) echo "bundle" ;;
        0|false|no) echo "build" ;;
        *) [ -f "$(fnmusic_image_bundle_dir)/manifest.json" ] && echo "bundle" || echo "build" ;;
    esac
}

ensure_app_image() {
    if [ "$(app_image_bundle_mode)" = "bundle" ]; then
        if ! fnmusic_docker_prefix >/dev/null; then
            log_err "镜像资产模式要求 Docker 可用，但当前无法访问 docker。"
            return 1
        fi
        log_info "使用随包预构建应用镜像（离线路径，跳过现场构建）。"
        if ! python3 "${BASE_DIR}/proxy/image_bundle.py" ensure \
                --bundle-dir "$(fnmusic_image_bundle_dir)" \
                --docker-cmd "$(fnmusic_docker_prefix)"; then
            log_err "随包镜像资产校验/导入失败（回退现场构建请设 FNMUSIC_IMAGE_BUNDLE=0）。"
            return 1
        fi
        run_docker compose -f "${BASE_DIR}/docker-compose.yml" up -d --no-build --pull never || return 1
        return 0
    fi
    ensure_image_current
}

compute_build_fingerprint() {
    # Compose 自己解析插值/合并；Python 只哈希最终 build 配置与构建输入，
    # 排除运行配置及指纹标签，避免自我依赖。分开检查命令状态，不依赖调用方 pipefail。
    local config
    config="$(run_docker compose -f "${BASE_DIR}/docker-compose.yml" config --format json)" || return 1
    python3 "${BASE_DIR}/proxy/build_fingerprint.py" --repo "${BASE_DIR}" <<< "${config}"
}

app_image_fingerprint() {
    run_docker image inspect "${APP_IMAGE}" \
        --format "{{index .Config.Labels \"${BUILD_FINGERPRINT_LABEL}\"}}" 2>/dev/null || true
}

env_value() {
    # 只读 .env 里单个键的值（供探测后同步 compose 参数），不展开其他键
    [ -f "${BASE_DIR}/.env" ] || return 0
    local raw
    raw="$(sed -n "s/^[[:space:]]*\(export[[:space:]]\+\)\?${1}=//p" "${BASE_DIR}/.env" 2>/dev/null | tail -1)"
    raw="${raw#\"}"; raw="${raw%\"}"
    raw="${raw#\'}"; raw="${raw%\'}"
    printf '%s\n' "${raw}"
}

ensure_image_current() {
    # 应用镜像保障（issue #70）：构建输入未变时复用本地镜像，跳过基础镜像探测与
    # 拉取（python 基础镜像只参与构建，运行的是 fnmusic-sources 镜像）；镜像缺失、
    # 旧镜像无指纹标签或构建输入变化时才探测基础镜像并重建。
    local fingerprint stored manual_base
    manual_base="${BASE_IMAGE:-}"
    fingerprint="$(compute_build_fingerprint)" || {
        log_err "无法计算应用镜像构建指纹。"
        return 1
    }
    stored="$(app_image_fingerprint)"
    # 手动指定的 BASE_IMAGE 与 .env 缓存不同 = 构建输入变化：跳过复用走探测，
    # 让手动引用写入 .env 后重建（与旧版"安装必验证手动引用"的语义一致）
    if [ "${stored}" = "${fingerprint}" ] \
       && { [ -z "${manual_base}" ] || [ "${manual_base}" = "$(env_value FNMUSIC_BASE_IMAGE)" ]; }; then
        log_info "应用镜像构建输入未变化，复用 ${APP_IMAGE}（跳过基础镜像探测与拉取）。"
        FNMUSIC_BUILD_FINGERPRINT="${fingerprint}" \
            run_docker compose -f "${BASE_DIR}/docker-compose.yml" up -d --no-build --pull never || return 1
        return 0
    fi
    if ! BASE_IMAGE="${manual_base}" \
         FNMUSIC_DOCKER_MIRRORS="${FNMUSIC_DOCKER_MIRRORS:-${DOCKER_IMAGE_MIRRORS:-}}" \
         bash "${BASE_DIR}/ensure_base_image.sh"; then
        log_err "基础镜像源探测失败，无法构建容器。可设置 BASE_IMAGE 环境变量手动指定可用镜像源后重试。"
        return 1
    fi
    # 探测可能更新了 .env 的 FNMUSIC_BASE_IMAGE：重读并导出，覆盖启动脚本早已
    # source 进环境的旧值（否则 compose 插值与指纹都会被旧值遮蔽），再重算指纹
    FNMUSIC_BASE_IMAGE="$(env_value FNMUSIC_BASE_IMAGE)"
    export FNMUSIC_BASE_IMAGE
    fingerprint="$(compute_build_fingerprint)" || {
        log_err "无法根据选定基础镜像计算应用镜像构建指纹。"
        return 1
    }
    stored="$(app_image_fingerprint)"
    if [ "${stored}" = "${fingerprint}" ]; then
        log_info "基础镜像已就绪且应用镜像匹配最新构建输入，复用 ${APP_IMAGE}（不重建）。"
        FNMUSIC_BUILD_FINGERPRINT="${fingerprint}" \
            run_docker compose -f "${BASE_DIR}/docker-compose.yml" up -d --no-build --pull never || return 1
        return 0
    fi
    log_info "应用镜像缺失或构建输入变化，重建 ${APP_IMAGE}..."
    # 通用包在这一步联网下载依赖，应用中心进度会长时间停在 55% 不动（issue #24）。
    # 进度条期间没有任何输出，先把耗时预期和看真实进度的位置说清楚，免得被当成卡死。
    log_info "现场构建需联网下载依赖，通常 2–3 分钟，网络差时更久；应用中心进度在此期间不推进属正常。"
    log_info "真实进度可看安装日志：${FNMUSIC_DURABLE_LOG:-/var/log/apps/fnmusic-ext-install.log}。"
    # issue #24：非 tty 下构建进度条会被压成静默（fpk 安装看似"卡在 55%"），默认 plain
    export BUILDKIT_PROGRESS="${BUILDKIT_PROGRESS:-plain}"
    FNMUSIC_BUILD_FINGERPRINT="${fingerprint}" \
        run_docker compose -f "${BASE_DIR}/docker-compose.yml" up -d --build || return 1
    stored="$(app_image_fingerprint)"
    if [ "${stored}" != "${fingerprint}" ]; then
        log_err "新应用镜像的构建指纹缺失或与预期不符。"
        return 1
    fi
}

env_newer_than_container() {
    # .env 比容器启动新（安装/切源/升级恢复改了开关）且镜像未变时，compose 不会
    # 重建容器：需要显式重启让 entrypoint 重读 .env 重选进程集。
    local started epoch_start epoch_env
    started="$(run_docker inspect -f '{{.State.StartedAt}}' "${CONTAINER_NAME}" 2>/dev/null)" || return 1
    epoch_start="$(date -u -d "${started}" +%s 2>/dev/null)" || return 1
    epoch_env="$(stat -c %Y "${BASE_DIR}/.env" 2>/dev/null)" || return 1
    [ "${epoch_env}" -gt "${epoch_start}" ]
}

diagnose_sources_container() {
    # healthz 超时取证：supervisor 进程状态 + 容器日志尾部随安装日志落盘，
    # 让「进程集与 .env 不一致 / 程序启动失败」一眼可辨（issue 反馈可直接贴）。
    local name="$1" line
    log_warn "采集 ${name} 诊断信息（supervisorctl status / 容器日志尾部）..."
    while IFS= read -r line; do
        [ -n "${line}" ] && log_warn "  [supervisor] ${line}"
    done < <(run_docker exec "${name}" supervisorctl -c /etc/supervisor/supervisord.conf status 2>/dev/null || true)
    while IFS= read -r line; do
        [ -n "${line}" ] && log_warn "  [container-log] ${line}"
    done < <(run_docker logs --tail 40 "${name}" 2>&1 || true)
}

owned_source_unit() {
    local unit="$1" file="/etc/systemd/system/${1}.service"
    [ -f "${file}" ] || return 1
    # 原生音源 unit（v2.8.0a+）：WorkingDirectory 即仓库目录本身。
    # 容器形态下同名 unit 从不存在，此分支不影响 Docker 链路判定。
    if [ "${unit}" = "${NATIVE_UNIT_NAME}" ] && same_dir "$(unit_working_dir "${file}")" "${BASE_DIR}"; then
        return 0
    fi
    same_dir "$(unit_working_dir "${file}")" "${BASE_DIR}/${unit#fnmusic-}-service"
}

stop_owned_source_unit() {
    local unit="$1"
    if owned_source_unit "${unit}"; then
        sudo systemctl disable --now "${unit}.service"
    elif systemctl is-active --quiet "${unit}.service"; then
        case " ${*} " in
            *' --adopt '*)
                log_warn "宿主机 unit ${unit} 属于其他目录，按 --adopt 停止并禁用。"
                sudo systemctl disable --now "${unit}.service"
                ;;
            *)
                log_err "宿主机 unit ${unit} 不属于当前目录；保留。"
                return 1
                ;;
        esac
    fi
}

# ============================================================================
# 原生（无 Docker）音源部署共享函数（v2.8.0a+，FNMUSIC_DEPLOY_MODE=native）。
# 与容器形态的对应关系见 container/supervisord-native.conf.in 头注；
# 仅在 native 分支被调用，Docker 链路不经过这里。
# ============================================================================
NATIVE_UNIT_NAME="fnmusic-sources"

native_venv_dir() {
    printf '%s' "${FNMUSIC_VENV_SOURCES_DIR:-${BASE_DIR}/.venv-sources}"
}

native_run_dir() {
    printf '%s' "${BASE_DIR}/sources-native"
}

native_sup_conf() {
    printf '%s/%s' "$(native_run_dir)" "supervisord.conf"
}

render_native_placeholders() {
    # $1 = 模板文件；输出渲染后的 systemd/supervisor 配置。
    if command -v choose_node_bin >/dev/null 2>&1; then
        choose_node_bin || true
    fi
    if [ -z "${FNMUSIC_SELECTED_NODE:-}" ]; then
        FNMUSIC_SELECTED_NODE="$(command -v node 2>/dev/null || true)"
        FNMUSIC_NODE_SOURCE="system node"
    fi
    if command -v choose_media_bins >/dev/null 2>&1; then
        choose_media_bins || true
    fi
    local node_bin="${FNMUSIC_SELECTED_NODE}" node_dir=""
    if [ -n "${node_bin}" ]; then
        node_dir="$(dirname "${node_bin}")"
    fi
    python3 - "$1" "${BASE_DIR}" "$(native_venv_dir)" \
        "${BASE_DIR}/sources-data" "$(native_run_dir)" \
        "${node_bin}" "${node_dir}" "${FNMUSIC_SELECTED_FFMPEG:-}" \
        "${FNMUSIC_SELECTED_FFPROBE:-}" <<'PY'
import pathlib
import sys

template, *paths = sys.argv[1:]
repo, venv, data, run, node, node_dir, ffmpeg, ffprobe = paths
# These paths cross INI environment, shell argv and systemd parsers. Fail clearly
# on ambiguous quoting rather than install a malformed unit or command.
if any(any(c in path for c in "\n\r\"'\\") for path in paths):
    raise SystemExit("原生部署路径不能包含换行、引号或反斜杠")

path_dirs = []
if node_dir and node_dir not in path_dirs:
    path_dirs.append(node_dir)
if venv:
    venv_bin = f"{venv}/bin"
    if venv_bin not in path_dirs:
        path_dirs.append(venv_bin)
if ffmpeg:
    ffmpeg_dir = str(pathlib.Path(ffmpeg).parent)
    if ffmpeg_dir not in path_dirs and ffmpeg_dir not in ("/usr/bin", "/bin"):
        path_dirs.append(ffmpeg_dir)
standard_dirs = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
for d in standard_dirs:
    if d not in path_dirs:
        path_dirs.append(d)
sources_path = ":".join(path_dirs)

text = pathlib.Path(template).read_text(encoding="utf-8")
for key, value in zip(("REPO", "VENV", "DATA", "RUN", "NODE", "NODE_BIN_DIR", "FFMPEG", "FFPROBE"), paths):
    # Both supervisor's interpolation and systemd's specifiers use percent.
    text = text.replace("@" + key + "@", value.replace("%", "%%"))
text = text.replace("@SOURCES_PATH@", sources_path.replace("%", "%%"))

if pathlib.Path(template).name == "supervisord-native.conf.in":
    text = text.replace('WEBUI_SUPERVISORCTL="supervisorctl -c ',
                        'WEBUI_SUPERVISORCTL="supervisorctl -c \'')
    text = text.replace('/supervisord.conf"', '/supervisord.conf\'"')
sys.stdout.write(text)
PY
}

render_native_supervisor_conf() {
    mkdir -p "$(native_run_dir)"
    render_native_placeholders "${BASE_DIR}/container/supervisord-native.conf.in" \
        > "$(native_sup_conf)"
    chmod 0644 "$(native_sup_conf)"
}

native_unit_installed_owned() {
    local file="/etc/systemd/system/${NATIVE_UNIT_NAME}.service"
    [ -f "${file}" ] && same_dir "$(unit_working_dir "${file}")" "${BASE_DIR}"
}

native_unit_started_epoch() {
    local started epoch
    started="$(systemctl show "${NATIVE_UNIT_NAME}.service" -p ActiveEnterTimestamp --value 2>/dev/null)" || return 1
    [ -n "${started}" ] || return 1
    epoch="$(date -u -d "${started}" +%s 2>/dev/null)" || return 1
    printf '%s' "${epoch}"
}

env_newer_than_native_unit() {
    # .env 比原生 unit 最近一次启动新（安装/切源/升级改了开关）：entrypoint 只在
    # 启动读一次 .env，需要显式重启让音源开关生效（等价 docker restart 语义）。
    local epoch_start epoch_env
    epoch_start="$(native_unit_started_epoch)" || return 1
    epoch_env="$(stat -c %Y "${BASE_DIR}/.env" 2>/dev/null)" || return 1
    [ "${epoch_env}" -gt "${epoch_start}" ]
}

native_code_or_env_newer() {
    # 代码或配置比原生 unit 启动新（git pull 升级后服务代码原地生效需重启进程，
    # 对应 Docker 形态的 ensure_image_current 镜像重建触发器）。
    local epoch_start target
    epoch_start="$(native_unit_started_epoch)" || return 1
    for target in "${BASE_DIR}/.env" \
                  "${BASE_DIR}/musicdl-service" "${BASE_DIR}/netease-service" \
                  "${BASE_DIR}/lxmusic-service" "${BASE_DIR}/webui-service" \
                  "${BASE_DIR}/.lxserver"; do
        [ -e "${target}" ] || continue
        if [ -f "${target}" ]; then
            [ "$(stat -c %Y "${target}")" -gt "${epoch_start}" ] && return 0
        else
            find "${target}" -type f \( -name '*.py' -o -name '*.js' -o -name '*.cjs' -o -name '*.json' \
                -o -name '*.html' -o -name '*.css' -o -name '*.txt' \) \
                -not -path '*/__pycache__/*' -newermt "@${epoch_start}" \
                -print -quit 2>/dev/null | grep -q . && return 0
        fi
    done
    return 1
}

diagnose_native() {
    # healthz 超时取证（原生形态对应 diagnose_sources_container）：
    # supervisor 进程状态 + unit journal 尾部随安装日志落盘。
    local line
    log_warn "采集原生音源服务诊断信息（supervisorctl status / journalctl 尾部）..."
    while IFS= read -r line; do
        [ -n "${line}" ] && log_warn "  [supervisor] ${line}"
    done < <("$(native_venv_dir)/bin/supervisorctl" -c "$(native_sup_conf)" status 2>/dev/null || true)
    while IFS= read -r line; do
        [ -n "${line}" ] && log_warn "  [journal] ${line}"
    done < <(sudo journalctl -u "${NATIVE_UNIT_NAME}.service" -n 25 --no-pager -o cat 2>/dev/null || true)
}

remove_conflicting_native_unit() {
    # 形态互斥：Docker 安装遇到原生音源 unit 时让路（native→docker 切换）。
    # 本目录的 unit 直接停用移除；其他目录的拒绝（走 --adopt 迁移或先还原）。
    local file="/etc/systemd/system/${NATIVE_UNIT_NAME}.service"
    [ -f "${file}" ] || return 0
    if ! native_unit_installed_owned && [ "${ADOPT:-0}" -ne 1 ]; then
        log_err "检测到属于其他目录的原生音源 unit ${file}；与 Docker 部署互斥。"
        log_err "请先在原目录执行 ./restore.sh，或追加 --adopt 把部署迁移到当前目录。"
        return 1
    fi
    log_info "移除原生音源 unit（切换为 Docker 部署，数据目录原样共用）..."
    sudo systemctl disable --now "${NATIVE_UNIT_NAME}.service" 2>/dev/null || true
    sudo rm -f "${file}"
    sudo systemctl daemon-reload 2>/dev/null || true
}
