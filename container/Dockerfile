# fnmusic-sources 统一镜像：musicdl + musicbox + lxmusic + webui 四进程（supervisor 管理，按需启动）
# 基础镜像引用可由 build args 覆盖（默认官方源；国内网络自动回退见根目录 ensure_base_image.sh）
ARG BASE_IMAGE=python:3.13-slim
FROM ${BASE_IMAGE} AS runtime-base

ARG PIP_INDEX_URL=https://mirrors.tencent.com/pypi/simple/
ARG APT_MIRROR="https://mirrors.tencent.com"
ARG NODE_VERSION=v24.19.0
ARG NODE_DIST_MIRROR="https://nodejs.org/dist"
ARG FFMPEG_MIRROR="https://ghfast.top"
# 逃生口：空格分隔的「发行目录基础 URL」列表，非空时替换 install-ffmpeg.sh 的内置链路
ARG FFMPEG_MIRRORS=""

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    XDG_DATA_HOME=/data \
    XDG_CACHE_HOME=/data/cache \
    XDG_CONFIG_HOME=/data/config \
    LX_DATA_DIR=/data/lxmusic \
    WEBUI_REPO_DIR=/repo \
    FNMUSIC_LOG_DIR=/data/logs

WORKDIR /srv

# 静态 ffmpeg 的版本与 sha256 锁定文件（构建层内校验后删除，不留在最终镜像）
COPY container/ffmpeg.version /srv/ffmpeg.version
# 下载脚本只在构建层内使用，安装后同一 RUN 内删除，不留在最终文件系统里
COPY container/install-ffmpeg.sh /usr/local/bin/install-fnmusic-ffmpeg

# Node 在 pip 层之后从官方发行包安装固定版本，并在同层校验完整版本号。24.19.0 与
# musicdl 依赖 nodejs-wheel 所带的 Node 同版（lxserver v2.2.1 要求 >=22.13.0）：
# pip 层先卸载 nodejs-wheel，官方 Node 最后安装，运行时只剩这一个 Node，
# 版本与升级前实际运行的一致。
# ffmpeg 只用于 musicdl 解码探针：改用锁定 sha256 的静态单文件（ffmpeg-static b6.1.1，
# 内含 FFmpeg 7.0.2），不装 Debian ffmpeg（它会连带 LLVM/Mesa，压缩后多占 100MB 以上）；
# 下载、续传与校验见 container/install-ffmpeg.sh，所有下载源都失败才回退发行版包。
# supervisor 仍走发行版包。
# apt 源默认国内镜像（与 pip 同策略，APT_MIRROR 可覆盖），仅在本构建层内临时替换。
# 构建容器无法复用"指向本机"的宿主 DNS（Docker 会剔除 127.x 并回退 8.8.8.8，国内不可达），
# 因此不探测、始终把国内可达的公共 DNS 写到最前（写入失败不中断）；apt-get update
# 对 DNS 失败只报 W: 警告且退出码为 0，回退判定看「索引是否真正落地」而非退出码；
# 镜像源与官方源都取不到索引才判失败。安装完成后恢复官方源，宿主机与最终镜像不受影响。
# 失败文案统一用 "ERROR:" 前缀，不得写出带方括号的 ERROR 标记（注释里也不行）：
# BuildKit 失败时按行号回显本文件上下文，该字样会被应用中心弹窗错误摘要误收（#109）。
# ffmpeg 与 Node 两个下载步骤各挂一个 BuildKit 缓存目录（cache mount）：下载物留在
# 本机 Docker 构建缓存里跨版本复用，不进入镜像层，被 Docker 回收后只是
# 重新下载。不写 syntax 指令——它要求先拉取前端镜像，国内不可靠；内置前端已支持
# --mount。国内现场构建曾因 ffmpeg 下载源拖满 509 秒（issue #24）：源顺序、慢速熔断
# 与断点续传见 container/install-ffmpeg.sh。
RUN --mount=type=cache,id=fnmusic-ffmpeg,target=/var/cache/fnmusic/ffmpeg,sharing=locked \
    set -eu; \
    fix_dns() { \
        { \
            printf 'nameserver 223.5.5.5\nnameserver 119.29.29.29\n'; \
            grep -vE '^[[:space:]]*nameserver[[:space:]]+(127\.|::1|localhost)' /etc/resolv.conf 2>/dev/null || true; \
        } > /tmp/resolv.fnmusic 2>/dev/null || true; \
        cat /tmp/resolv.fnmusic > /etc/resolv.conf 2>/dev/null || true; \
    }; \
    swap_apt_host() { \
        for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
            [ -f "${f}" ] && sed -i -E "s#${1}#${2}#g" "${f}" || true; \
        done; \
    }; \
    apt_update() { apt-get update -o Acquire::Retries=1 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 || true; }; \
    lists_fetched() { [ -n "$(find /var/lib/apt/lists -name '*Packages*' -print -quit 2>/dev/null || true)" ]; }; \
    fix_dns; \
    if [ -n "${APT_MIRROR}" ]; then swap_apt_host 'https?://deb\.debian\.org' "${APT_MIRROR}"; fi; \
    rm -rf /var/lib/apt/lists/*; \
    apt_update; \
    if ! lists_fetched; then \
        echo "[WARN] apt 镜像源未取到任何索引，回退官方源 deb.debian.org 重试..." >&2; \
        fix_dns; \
        rm -rf /var/lib/apt/lists/*; \
        if [ -n "${APT_MIRROR}" ]; then swap_apt_host "${APT_MIRROR}" 'http://deb.debian.org'; fi; \
        apt_update; \
    fi; \
    if ! lists_fetched; then \
        if ! grep -q '^nameserver 223\.5\.5\.5' /etc/resolv.conf 2>/dev/null; then \
            echo "ERROR: 构建容器备用 DNS 注入未生效（/etc/resolv.conf 不可改写或被覆盖）。" >&2; \
        fi; \
        echo "ERROR: apt 镜像源与官方源均未取到索引：构建容器无法访问 Debian 源。" >&2; \
        echo "ERROR: 若宿主机 /etc/resolv.conf 的 DNS 指向本机（127.x），Docker 容器无法复用，" >&2; \
        echo "ERROR: 可在 Docker daemon.json 配置 \"dns\": [\"223.5.5.5\"] 并重启 Docker 后重试。" >&2; \
        exit 1; \
    fi; \
    apt-get install -y --no-install-recommends supervisor ca-certificates unzip curl xz-utils; \
    ffmpeg_rc=0; \
    bash /usr/local/bin/install-fnmusic-ffmpeg --version-file /srv/ffmpeg.version \
        --cache-dir /var/cache/fnmusic/ffmpeg --dest /usr/local/bin/ffmpeg || ffmpeg_rc=$?; \
    case "${ffmpeg_rc}" in \
        0) ;; \
        3) \
            echo "[WARN] 静态 ffmpeg 下载或 sha256 校验全部失败，回退 Debian ffmpeg 包（镜像会增大约 120MB）" >&2; \
            apt-get install -y --no-install-recommends ffmpeg; \
            ffmpeg -version | head -n 1 ;; \
        *) exit "${ffmpeg_rc}" ;; \
    esac; \
    rm -f /usr/local/bin/install-fnmusic-ffmpeg /srv/ffmpeg.version; \
    if [ -n "${APT_MIRROR}" ]; then swap_apt_host "${APT_MIRROR}" 'http://deb.debian.org'; fi; \
    rm -rf /var/lib/apt/lists/*

# 四个服务的 Python 依赖并集（各自 requirements 独立演进，镜像统一安装）
# 构建容器 DNS 失败自愈同 apt 步骤（resolv.conf 改写不跨 RUN 层持久，需每步自带）；
# 镜像源安装失败自动回退官方 PyPI 重试
# musicdl 声明的 av（PyAV，只有它的下载/转封装路径用到）与 nodejs-wheel（第二个
# Node，其启动器会覆盖 /usr/local/bin/node）本项目都不使用——只用 MusicClient 搜索。
# 安装后在同一层卸载，三者不落盘并断言确实不在。pip 卸载 nodejs-wheel 会连带删掉
# 被它覆盖的 /usr/local/bin/node（2026-12-01 实测），所以官方 Node 必须在本层之后装。
COPY musicdl-service/requirements.txt /srv/req.musicdl
COPY lxmusic-service/requirements.txt /srv/req.lxmusic
COPY webui-service/requirements.txt /srv/req.webui
# pip 不挂缓存目录：这一步的时间花在逐个取索引页并解析上（2026-12-10 实测，国内镜像只
# 提供 HTML 索引页，67 个包约 11MB），wheel 是否命中缓存对耗时没有影响，只会多占磁盘。
RUN set -eu; \
    fix_dns() { \
        { \
            printf 'nameserver 223.5.5.5\nnameserver 119.29.29.29\n'; \
            grep -vE '^[[:space:]]*nameserver[[:space:]]+(127\.|::1|localhost)' /etc/resolv.conf 2>/dev/null || true; \
        } > /tmp/resolv.fnmusic 2>/dev/null || true; \
        cat /tmp/resolv.fnmusic > /etc/resolv.conf 2>/dev/null || true; \
    }; \
    fix_dns; \
    pip install --no-cache-dir -r /srv/req.musicdl -r /srv/req.lxmusic -r /srv/req.webui \
    || { echo "[WARN] pip 镜像源（${PIP_INDEX_URL}）安装失败，回退官方 PyPI 重试..." >&2; \
         pip install --no-cache-dir -i https://pypi.org/simple \
            -r /srv/req.musicdl -r /srv/req.lxmusic -r /srv/req.webui; } \
    && pip uninstall -y av nodejs-wheel nodejs-wheel-binaries >/dev/null \
    && python -c 'import importlib.util as u, sys; left = [n for n in ("av", "nodejs_wheel") if u.find_spec(n) is not None]; sys.exit(f"卸载后仍在镜像中: {left}" if left else 0)' \
    && rm -f /srv/req.*

# Node 发行包同时校验官方 SHASUMS256；镜像仅改变下载源，不改变被校验的文件名。
# 必须排在 pip 层之后（原因见上）：官方 Node 最后安装，并断言 /usr/local/bin/node
# 是官方 ELF 二进制而不是 pip 启动器、完整版本号等于锁定值。
# 有缓存包才先获取 SHASUMS256 校验；下载时逐源用同一镜像的 SHASUMS256 校验
# .part，通过才写入缓存。下载带速度下限，慢源很快让位给下一个镜像。
RUN --mount=type=cache,id=fnmusic-node,target=/var/cache/fnmusic/node,sharing=locked \
    set -eu; \
    case "$(dpkg --print-architecture)" in \
        amd64) node_arch="x64" ;; \
        arm64) node_arch="arm64" ;; \
        *) echo "ERROR: 不支持的 Node 架构 $(dpkg --print-architecture)" >&2; exit 1 ;; \
    esac; \
    node_file="node-${NODE_VERSION}-linux-${node_arch}.tar.xz"; \
    node_cache="/var/cache/fnmusic/node"; \
    node_shasums="/tmp/SHASUMS256.txt"; \
    node_mirrors="${NODE_DIST_MIRROR} https://npmmirror.com/mirrors/node"; \
    node_fetch_shasums() { \
        for mirror in ${node_mirrors}; do \
            curl -fsSL --connect-timeout 15 --max-time 60 "${mirror%/}/${NODE_VERSION}/SHASUMS256.txt" -o "${node_shasums}" && return 0; \
        done; \
        return 1; \
    }; \
    node_verified() { \
        [ -s "${node_cache}/$1" ] && [ -s "${node_shasums}" ] \
        && (cd "${node_cache}" && awk -v file="${node_file}" -v target="$1" \
                'substr($0, 65) == "  " file {print substr($0, 1, 64) "  " target}' "${node_shasums}" \
            | sha256sum -c - >/dev/null 2>&1); \
    }; \
    node_ok=0; \
    if [ -s "${node_cache}/${node_file}" ] && node_fetch_shasums && node_verified "${node_file}"; then \
        echo "[INFO] 构建缓存里的 ${node_file} 通过 SHASUMS256 校验，跳过下载。"; \
        node_ok=1; \
    else \
        rm -f "${node_cache}/${node_file}" "${node_cache}/${node_file}.part"; \
        for mirror in ${node_mirrors}; do \
            echo "[INFO] 尝试从 ${mirror%/}/${NODE_VERSION} 下载 ${node_file}..."; \
            if curl -fsSL --connect-timeout 15 --max-time 300 --speed-limit 102400 --speed-time 20 \
                    "${mirror%/}/${NODE_VERSION}/${node_file}" -o "${node_cache}/${node_file}.part" \
                && curl -fsSL --connect-timeout 15 --max-time 60 "${mirror%/}/${NODE_VERSION}/SHASUMS256.txt" -o "${node_shasums}"; then \
                if node_verified "${node_file}.part"; then \
                    mv -f "${node_cache}/${node_file}.part" "${node_cache}/${node_file}"; \
                    node_ok=1; \
                    break; \
                fi; \
                echo "[WARN] ${mirror%/}/${NODE_VERSION} 的 ${node_file} 未通过 SHASUMS256 校验，尝试下一个镜像。" >&2; \
            fi; \
            rm -f "${node_cache}/${node_file}.part"; \
        done; \
    fi; \
    if [ "${node_ok}" -ne 1 ]; then \
        echo "ERROR: Node 发行包下载或 SHASUMS256 校验失败（${NODE_DIST_MIRROR} 与 npmmirror 均未成功）" >&2; \
        exit 1; \
    fi; \
    find "${node_cache}" -mindepth 1 -maxdepth 1 ! -name "${node_file}" -exec rm -rf {} +; \
    tar -xJf "${node_cache}/${node_file}" -C /usr/local --strip-components=1; \
    [ "$(head -c 4 /usr/local/bin/node | od -An -tx1 | tr -d ' \n')" = "7f454c46" ] \
        || { echo "ERROR: /usr/local/bin/node 不是官方二进制（被 pip 启动器覆盖）" >&2; exit 1; }; \
    node -e 'const want = "'"${NODE_VERSION}"'"; if (process.version !== want) { console.error(`Node ${process.version} != ${want}`); process.exit(1); }'; \
    node --version; \
    npm --version; \
    rm -f "${node_shasums}"; \
    rm -rf /root/.npm \
        /usr/local/include/node /usr/local/share/doc/node \
        /usr/local/share/man/man1/node.1 \
        /usr/local/CHANGELOG.md /usr/local/README.md; \
    npm cache clean --force

RUN groupadd -g 1000 appuser \
    && useradd -m -u 1000 -g 1000 appuser \
    && mkdir -p /data/cache /data/config /data/lxmusic /data/lxserver /data/lxserver-meta /data/logs \
    && chown -R appuser:appuser /data

# 洛雪发行包只留在准备阶段。最终镜像只复制解压后的运行目录，
# 避免 ZIP 和原生模块压缩包留在镜像层里。
FROM runtime-base AS lx-prepare

# 构建上下文优先（预置离线 zip）+ 多镜像加速回退链
ARG LXSERVER_MIRROR="https://ghfast.top"
COPY container/lxserver.version /srv/lxserver.version
COPY container/lxserver-artifact/ /srv/lxserver-artifact/
COPY container/ensure_lxserver_native.sh /usr/local/bin/ensure-lxserver-native
RUN set -eu; \
    . /srv/lxserver.version; \
    TARGET_ZIP="/srv/lxserver-artifact/${LXSERVER_ZIP_NAME}"; \
    if [ ! -s "${TARGET_ZIP}" ]; then \
        echo "[INFO] 预置包不存在或为空，通过镜像下载 ${LXSERVER_ZIP_NAME}..."; \
        DOWNLOAD_OK=0; \
        if [ -z "${APT_MIRROR:-}" ]; then \
            _chain="\"\" ${LXSERVER_MIRROR} https://gh-proxy.com"; \
        else \
            _chain="${LXSERVER_MIRROR} https://gh-proxy.com https://github.moeyy.xyz \"\""; \
        fi; \
        for mirror in ${_chain}; do \
            if [ "${mirror}" = "\"\"" ] || [ -z "${mirror}" ]; then \
                URL="https://github.com/XCQ0607/lxserver/releases/download/${LXSERVER_TAG}/${LXSERVER_ZIP_NAME}"; \
            else \
                URL="${mirror}/https://github.com/XCQ0607/lxserver/releases/download/${LXSERVER_TAG}/${LXSERVER_ZIP_NAME}"; \
            fi; \
            echo "[INFO] 尝试从 ${URL} 下载..."; \
            if curl -fSL --connect-timeout 10 --max-time 180 "${URL}" -o "${TARGET_ZIP}"; then \
                if [ -s "${TARGET_ZIP}" ]; then DOWNLOAD_OK=1; break; fi; \
            fi; \
        done; \
        if [ "${DOWNLOAD_OK}" -ne 1 ]; then \
            echo "ERROR: lxserver release zip 下载失败，请预先放置于 container/lxserver-artifact/" >&2; \
            exit 1; \
        fi; \
    fi; \
    ACTUAL_SHA="$(sha256sum "${TARGET_ZIP}" | awk '{print $1}')"; \
    if [ -n "${LXSERVER_SHA256:-}" ] && [ "${ACTUAL_SHA}" != "${LXSERVER_SHA256}" ]; then \
        echo "ERROR: lxserver zip 校验和不符 (${ACTUAL_SHA} != ${LXSERVER_SHA256})" >&2; \
        exit 1; \
    fi; \
    mkdir -p /srv/lxserver; \
    unzip -q -o "${TARGET_ZIP}" -d /srv/lxserver-tmp; \
    if [ -d "/srv/lxserver-tmp/lx-music-sync-server" ]; then \
        cp -a /srv/lxserver-tmp/lx-music-sync-server/. /srv/lxserver/; \
    else \
        cp -a /srv/lxserver-tmp/. /srv/lxserver/; \
    fi; \
    test -f /srv/lxserver/server/server/sources/userApi.js; \
    node -e 'const u=require("/srv/lxserver/server/server/sources/userApi.js"); if (typeof u.loadUserApi !== "function" || typeof u.extractMetadata !== "function") process.exit(1)'; \
    chmod 0755 /usr/local/bin/ensure-lxserver-native; \
    /usr/local/bin/ensure-lxserver-native \
        --artifact-dir /srv/lxserver-artifact \
        --lxserver-dir /srv/lxserver \
        --version-file /srv/lxserver.version; \
    rm -rf /srv/lxserver-tmp /srv/lxserver-artifact; \
    chown -R appuser:appuser /srv/lxserver

FROM runtime-base

COPY --from=lx-prepare --chown=appuser:appuser /srv/lxserver /srv/lxserver

# netease-service npm 依赖
COPY --chown=appuser:appuser netease-service/package.json netease-service/package-lock.json /srv/netease-service/
RUN set -eu; \
    cd /srv/netease-service; \
    npm ci --omit=dev --ignore-scripts; \
    npm cache clean --force; \
    rm -rf /root/.npm /tmp/npm-* /home/appuser/.npm; \
    chown -R appuser:appuser /srv/netease-service
COPY --chown=appuser:appuser netease-service/service.js netease-service/app.js /srv/netease-service/

# --chown+chmod：镜像权限不依赖构建上下文的 umask/属主
COPY --chown=appuser:appuser musicdl-service/app.py musicdl-service/hardening.py musicdl-service/search_core.py musicdl-service/search_engines.py musicdl-service/worker.py /srv/musicdl-service/
# 音质 + 播放编排新模块随本轮一并分发：
#   proxy/quality_policy.py        —— A 组（主智能体）共享七档音质策略
#   lxmusic-service/playback_policy.py —— B 组（洛雪）播放编排
# 两个文件属其他并行分支，本轮合入前文件可能尚不存在：那时 COPY 会失败，
# 这是刻意保留的硬失败——不能删掉 COPY 行绕过，否则容器里缺少模块会在
# 运行期才报 ModuleNotFoundError。集成时请先确认两个文件已落盘。
COPY --chown=appuser:appuser \
    lxmusic-service/app.py \
    lxmusic-service/lxserver_client.py \
    lxmusic-service/managed_client.py \
    lxmusic-service/playback_policy.py \
    lxmusic-service/source_cpu.py \
    lxmusic-service/source_runtime.py \
    lxmusic-service/verify_source.py \
    lxmusic-service/source_worker.cjs \
    lxmusic-service/lx_vm_bridge.cjs \
    /srv/lxmusic-service/
COPY --chown=appuser:appuser webui-service/app.py webui-service/config_jobs.py /srv/webui-service/
COPY --chown=appuser:appuser webui-service/static/ /srv/webui-service/static/
# webui/lxmusic/musicbox 复用 proxy 模块（.env 安全合并 + 统一日志 fnlog），必须随镜像分发
COPY --chown=appuser:appuser proxy/__init__.py proxy/direct_play.py proxy/env_merge.py proxy/fnlog.py proxy/llm_prompts.py proxy/llm_usage.py proxy/media_url.py proxy/netease_legacy.py proxy/playback_cache_policy.py proxy/publicplaylists.py proxy/quality_policy.py proxy/userstorage.py proxy/version.py /srv/proxy/
COPY --chown=appuser:appuser VERSION RELEASE_CHANNEL /srv/
# 音乐源抽象层（服务与 WebUI 共用）+ 插件安装命令 + 插件槽位启动器
COPY --chown=appuser:appuser proxy/music_source/ /srv/proxy/music_source/
COPY --chown=appuser:appuser proxy/source_plugins.py /srv/proxy/
COPY --chown=appuser:appuser container/run_source_plugin.py /srv/container/
RUN chmod 0644 /srv/VERSION /srv/RELEASE_CHANNEL \
    && find /srv -type f \( -name "*.py" -o -name "*.cjs" \) -exec chmod 0644 {} + \
    && mkdir -p /repo \
    && chmod 0755 /repo /data

COPY container/supervisord.conf /etc/supervisor/supervisord.conf
COPY container/env_flag.sh container/entrypoint.sh container/healthcheck.sh /usr/local/bin/
# COPY 保留上下文文件 mode：umask 077 检出下 supervisord.conf 会以 600 进镜像，
# appuser 读不了配置导致容器起不来；权限全部显式规范化，不依赖构建上下文
RUN chmod 0755 /usr/local/bin/env_flag.sh /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.sh \
    && chmod 0644 /etc/supervisor/supervisord.conf

USER appuser
EXPOSE 8001 8002 8003 8004 8006

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD ["/usr/local/bin/healthcheck.sh"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
