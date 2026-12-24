# 安装与部署指南

适用环境：飞牛 NAS（fnOS）已安装并启动「飞牛音乐」官方应用。本项目采用无侵入接管设计，**完全不修改**飞牛官方 nginx 配置、不 Patch 官方二进制、不改动官方数据库。

---

## 0. 前置准备

- **操作系统**：fnOS（Debian 12 基础系统）；
- **基础运行组件**：Python 3.11+ 及 `python3-venv`（核心代理运行在宿主机）：
  ```bash
  sudo apt-get update && sudo apt-get install -y python3 python3-venv git
  ```
- **管理员权限**：具备 `sudo` 执行权限的管理员账号（非交互安装需免密 sudo）；
- **官方音乐应用**：必须先在 fnOS「应用中心」安装并启动「飞牛音乐」（确保存在 `/var/run/trim_music.socket`）；
- **Docker（默认形态需要）**：默认部署形态为 Docker 单容器，需先在 fnOS「应用中心」安装 Docker，脚本绝不会擅自安装 Docker 引擎。无 Docker 的机器可改用**原生部署**（`./install.sh --deploy native`，见下文「方式 C」），功能与 Docker 形态完全一致。
- **CPU 架构**：支持 `x86_64` 与 `aarch64/ARM64`；ARM32（armv7/armhf）暂不支持。

克隆项目并进入根目录赋予执行权限（**仅脚本安装需要**，fpk 安装可跳过）：

```bash
git clone https://github.com/javycoder/fnos_music_ext.git fnmusic_ext
cd fnmusic_ext
chmod +x install.sh extend.sh restore.sh proxy/run_proxy.sh
```

---

## 1. 部署形态说明

v2.8.0 起支持两种音源部署形态（`.env` 的 `FNMUSIC_DEPLOY_MODE`），核心代理始终在宿主机 systemd 运行：

1. **核心代理（宿主机 systemd，两形态相同）**：`fnmusic-ext.service` 运行在项目内独立虚拟环境 `.venv-proxy`，负责零侵入接管 `/var/run/trim_music.socket`。核心代理必须在宿主机运行——塞入容器会面临跨容器 socket 权限穿透问题。
2. **音源 · Docker 单容器（默认）**：`fnmusic-sources` 一个容器内含 musicdl / musicbox / lxmusic / source-plugin（第三方音乐源槽位）/ WebUI（supervisor 管理），**按 `.env` 只启动当前所选音源进程**（内置音源或已安装的第三方插件），其余不驻留内存。运行期切源在 WebUI 内完成（写配置 + 同容器秒级 stop/start），无需重建容器。
3. **音源 · 原生宿主机（无 Docker）**：同一组程序由宿主机 systemd unit `fnmusic-sources.service` 内的 supervisord 按需拉起，代码直接运行在仓库目录，Python 依赖装在 `.venv-sources`，lxserver 预编译包落位 `.lxserver/`，进程套接字与日志在 `sources-native/`。音源直接监听与容器发布一致的 `127.0.0.1` 端口，对外契约（端口/接口/`.env`/数据目录）与 Docker 形态完全一致。

两种形态共用同一份 `.env` 与 `sources-data/` 数据目录；**同机互斥**，切换形态用 `./install.sh --deploy docker|native`（跨目录追加 `--adopt`）。

| 端口 | 绑定地址 | 用途 |
| :--- | :--- | :--- |
| 8768 | 127.0.0.1 | musicdl 音源（仅代理访问） |
| 8770 | 127.0.0.1 | musicbox 音源（仅本机；扫码走已登录的管理页） |
| 8772 | 127.0.0.1 | lxmusic 音源（仅代理访问） |
| 8774 | 127.0.0.1 | 管理 WebUI（仅本机；浏览器走飞牛网关，仅管理员） |
| 8776 | 127.0.0.1 | 第三方音乐源插件槽位（仅代理访问；同一时刻最多一个插件进程） |

数据卷：项目目录 `sources-data/`（网易登录态、洛雪源脚本缓存与状态）；仓库目录挂载到容器 `/repo`（WebUI 读写 `.env` 用）。容器无特权、不挂 docker.sock。

---

## 2. 一键安装与配置

### 方式 A：应用中心 fpk 安装（推荐）

从 [GitHub Releases](https://github.com/javycoder/fnos_music_ext/releases) 下载最新 `fnmusic-ext-<版本>.fpk`，在 fnOS「应用中心 → 手动安装」选择该文件：

1. 向导中选择**初始音源**（musicdl / musicbox / lxmusic，选 lxmusic 需填写源脚本 URL）；
2. 保持「安装完成后立即启用扩展」开启，安装即自动完成容器构建、代理接管与全链路验收；
3. 桌面出现「fnMusic 扩展管理」图标，用飞牛管理员点击打开管理页（`/app/fnmusic-ext`）。

日常启停在应用中心完成：「停止」秒级还原官方直连，「启动」恢复扩展。卸载会先自动备份配置与数据到存储卷根目录（`fnmusic-ext-backup-<时间戳>.tar.gz`）再清理。

命令行等价操作（需 root）：

```bash
sudo appcenter-cli install-fpk fnmusic-ext-<版本>.fpk   # 安装
sudo appcenter-cli list                                 # 查看状态
sudo appcenter-cli stop fnmusic-ext                     # 停止（还原官方直连）
sudo appcenter-cli start fnmusic-ext                    # 启动（恢复扩展）
sudo appcenter-cli uninstall fnmusic-ext                # 卸载（自动备份后清理）
```

> **已安装用户请手动升级。** 扩展管理页可以检查更新，但目前不会自动安装。请从 [GitHub Releases](https://github.com/javycoder/fnos_music_ext/releases) 下载适合的 FPK，在 fnOS「应用中心 → 手动安装」选择新包原地升级，无需先卸载。命令行 `install-fpk` 不会升级已安装的应用。升级脚本会自动备份并恢复用户数据（.env、网易云登录、收藏、播放历史）。

<a id="which-fpk"></a>
### 我该选择哪一个安装包？

| 安装包 | 说明 |
| :--- | :--- |
| `fnmusic-ext-x.y.z-N.fpk` | 通用安装包，同时适配 ARM64 和 amd64；安装时在本机现场构建应用镜像并联网下载依赖（首次通常 2–3 分钟），也是 moo 商店默认提供的包型。 |
| `fnmusic-ext-<版本>-prebuilt-arm64.fpk`（例如 `fnmusic-ext-3.0.0-1-prebuilt-arm64.fpk`） | 适配 ARM64 CPU 的预构建安装包；安装时无需下载依赖。 |
| `fnmusic-ext-<版本>-prebuilt-amd64.fpk`（例如 `fnmusic-ext-3.0.0-1-prebuilt-amd64.fpk`） | 适配 amd64 CPU 的预构建安装包；安装时无需下载依赖。 |

预构建包已经内置对应架构的应用镜像和 CPython 3.11/3.12/3.13 宿主机 wheel。宿主机 Python 不在支持范围、CPU 架构不匹配，或清单损坏、校验失败、声明的 wheel 缺失时，安装会明确失败或按包型规则回落，不会静默使用错误的架构文件。通用包没有这些预置文件，下载体积更小，也不绑定 CPU 架构。

环境变量 `FNMUSIC_IMAGE_BUNDLE` 可控制镜像来源：`auto`（默认，有归档走离线、无归档回落现场构建）、`0`（强制现场构建）、`1`（强制离线，归档缺失或校验不符时明确失败，不静默降级）。

预构建包内的应用镜像归档是 xz 压缩的（`fnmusic-sources-image.tar.xz`），安装时需要系统有 `xz` 命令或 Python 的 `lzma` 模块（fnOS 两者都自带）。两者都没有时安装会明确提示：可安装 `xz-utils`，或设置 `FNMUSIC_IMAGE_BUNDLE=0` 改为现场构建。

通用包的现场构建需要启用 Docker BuildKit，并联网下载 FFmpeg 与 Node：FFmpeg 优先从国内 CDN 下载，Node 先从官网下载；下载源连不上或过慢（低于 100 KB/s 持续 20 秒）时自动换下一个源，FFmpeg 还支持断点续传。下载物留在本机 Docker 构建缓存里，之后的升级如果需要重新构建，不必再下载。FFmpeg 的下载源不可用时，可在 `.env` 设置 `FNMUSIC_FFMPEG_MIRRORS` 自行指定（空格分隔的发行目录地址，内容仍按 sha256 校验），下次升级时生效；全部下载源都失败时回退为发行版的 FFmpeg 包。

> 曾用 git clone 脚本方式部署的用户：请先在原部署目录执行 `sudo ./restore.sh` 释放部署登记，再安装 fpk，否则安装会因部署冲突而中止（保护既有部署不被静默接管）。

### 方式 B：交互向导安装（脚本方式）

```bash
./install.sh
```

向导自动执行环境预检，依次引导：

1. **音源三选一**（v2.0.0 起互斥单选）：
   - `1` 网易云 musicbox：安装后自动进入扫码登录；
   - `2` musicdl：进入平台多选子菜单（默认精选酷我+咪咕；全部平台编号见 [../musicdl-service/PLATFORMS.md](../musicdl-service/PLATFORMS.md)）；
   - `3` 洛雪 lxmusic：直接安装（无源状态），源脚本装好在管理页 WebUI 配置；也可在安装命令附 `--lx-source-url`（URL / 本机 `.js` 路径），安装时进行「下载→初始化→搜索→解析→探活」全链路校验；
2. **是否安装管理 WebUI**（仅本机 8774，默认否；打开时走飞牛管理员登录）；
3. **大模型接口（可选）**：OpenAI 兼容 API；仅保存接口不会启用用途。安装后在管理页明确勾选「大模型用于猜你喜欢 / 每日推荐」，两个用途默认都关闭；
4. **一键启用**：确认后自动调用 `./extend.sh` 接管验收。

### 非交互静默部署（自动化脚本）

```bash
# 网易云 + WebUI
./install.sh --non-interactive --sources musicbox --webui --extend

# musicdl（酷我+咪咕；平台粒度用短名或编号）
./install.sh --non-interactive --sources musicdl-kuwo,musicdl-migu --extend

# 洛雪自定义源（--lx-source-url 可选：http(s) URL / 本机 .js 路径 / 留空无源安装）
./install.sh --non-interactive --sources lxmusic \
  --lx-source-url 'https://example.com/your-source.js' --extend
./install.sh --non-interactive --sources lxmusic \
  --lx-source-url "$HOME/scripts/my-source.js" --extend   # 本机路径自动复制进数据卷
./install.sh --non-interactive --sources lxmusic --webui --extend  # 无源安装，装后在管理页配置

# 保存大模型接口（密钥仅写入本地 .env，权限 600）；用途仍需在管理页明确启用
./install.sh --non-interactive --sources musicdl --enable-recommend \
  --llm-base-url 'https://api.openai.com/v1' \
  --llm-api-key '<KEY>' --llm-model 'gpt-4o-mini' --extend
```

常用参数：`--sources`（音源三选一）、`--lx-source-url`（可选：http(s) URL 或
宿主机 `.js` 路径，路径会自动复制进数据卷）、`--lx-skip-verify`
（跳过洛雪源可用性校验直接激活，源是否可用装好后在管理页 WebUI 查看）、
`--webui` / `--no-webui`、`--extend`（安装后自动接管）、`--deploy docker|native`
（部署形态，缺省 docker）、`--adopt`（迁移部署登记）、
`--qr`（仅扫码登录）。`--mode` 参数已随 host 模式移除。

### 方式 C：原生部署（无 Docker）

机器上没有 Docker（或不想依赖它）时，音源四程序以宿主机 systemd + supervisord
直接运行，功能与 Docker 形态完全一致：

```bash
# 交互安装（Docker 不可用时会主动询问是否改用原生模式）
./install.sh --deploy native

# 非交互原生部署（网易云 + WebUI）
./install.sh --non-interactive --deploy native --sources musicbox --webui --extend
```

原生形态前置要求与自动处理：

- **Python 3.11+**（需包含 `venv`、`ensurepip`、`ssl`、`sqlite3`）：
  解释器探测按「显式配置 `FNMUSIC_PYTHON_BIN` → fnOS 应用中心 `python312`（`/var/apps/python312`）→ 系统 Python」优先级自动选择。已有正常且版本合格的虚拟环境继续复用。
- **Node.js ≥ 22.13.0**（lxserver engines 契约要求）：
  Node 运行时按「显式配置 `FNMUSIC_NODE_BIN` → fnOS 应用中心 `nodejs_v22`（`/var/apps/nodejs_v22`）→ 系统 Node」优先级选择；自动探测仍缺失时尝试 `sudo apt-get` 自动补装，仍不满足时给出应用中心安装指引。
- **ffmpeg / ffprobe**：
  优先探测显式配置、系统 PATH 与 fnOS 核心媒体组件（`/usr/trim/lib/mediasrv/ffmpeg` 等）。缺失时尝试 `sudo apt-get` 自动补装；若环境仍缺少 ffmpeg，将安全降级运行：原文件播放与取流不受影响，标准音质转码与音频解码校验受限，musicdl 仍执行取流探针但不因缺少 ffmpeg 误判坏流或强转 MP3。
- **依赖缓存与快速跳过**：
  `.venv-proxy` 与 `.venv-sources` 记录解释器身份与依赖清单指纹，依赖未变且本地校验通过时秒级跳过联网；`./extend.sh` 每次校验依赖完整性，可使用 `FNMUSIC_REFRESH_DEPS=1` 强制重新安装。
- **fpk 升级不再重装代理依赖（3.0.0 起）**：
  应用中心安装的代理 venv 存放于应用持久目录（升级整体替换安装目录时不被清除），
  安装目录内保留同名兼容符号链接，升级后依赖与安装状态原样沿用；git 检出部署
  仍使用仓库内 `.venv-proxy` 目录，行为不变。
- **supervisor**：经 pip 装进 `.venv-sources`（无需系统包），所选 Node 及组件路径完整写入原生配置；
- **lxserver**：从 `container/lxserver-artifact/` 预置包或镜像加速链下载，sha256 校验后落位 `.lxserver/`，与 Docker 镜像同版本同补丁。

常用运维（原生形态）：

```bash
sudo systemctl status fnmusic-sources        # 音源服务状态（supervisord 按需加载）
sudo systemctl restart fnmusic-sources       # 手动改 .env 后重启对齐进程集
sudo journalctl -u fnmusic-sources -f        # 日志
ls sources-native/                           # supervisor 套接字与各程序日志
```

从 Docker 切换到原生（或反向）：同一目录直接 `./install.sh --deploy native` 即可，
`.env` 与 `sources-data/` 数据原样共用，洛雪源 `file://` 路径自动迁移；跨目录切换追加 `--adopt`。

---

## 3. 启用、切换与还原

遇到「管理页正常，但飞牛音乐搜不到在线歌曲」时，先在官方音乐顶栏搜索一次，
记录关键词和时间，再从扩展管理页「关于」导出日志。Docker 部署的日志包同时
包含音源日志和 `host/` 下的宿主 `proxy.log`、安装日志及环境快照；原生部署
共用一个日志目录，不重复打包。只收集最近 3 天的日志，导出前统一脱敏。

包中的 `log_collection.json` 会标明宿主日志缺失、无权读取或收集不完整；
`proxy_diagnostics.json` 通过私有维护通道核对官方 Socket 是否由当前代理接管，
并检查官方上游是否可达。维护通道不可达时标记 `unavailable`，不据此断言代理
未运行。导出诊断不会调用在线音源搜索，也不会使用用户登录态。

搜索诊断使用同一次请求的 `id` 串联 `search_received`、`search_source` 和
`search_finished`，记录音源结果数、耗时、合并后的在线条数、缓存及取消状态。
`upstream_http` / `upstream_rejected` 表示官方接口未放行，
`abandoned` 表示本次搜索未等到结果，`online_pool` 大于零而 `online_page` 为零
可用于排查分页显示。诊断不记录关键词正文、Token、Cookie 或完整音源错误正文。

```bash
# 启用扩展接管（含全链路验收，失败自动回滚）
./extend.sh

# 手动改 .env 后使其对容器生效（重启容器重选进程集 + 重新验收）
./extend.sh

# 还原官方原生直连（停止音源容器；保留 .env 与全部数据）
./restore.sh

# 彻底清理卸载（额外删除 .env、登录态、缓存、收藏、历史）
./restore.sh --full

# 显式诊断外网音源搜索可用性（默认不在接管验收关键路径内）
FNMUSIC_VERIFY_SEARCH=1 ./extend.sh
```

> `extend.sh` 的全链路验收只包含本地确定性检查（健康端点、代理接管、鉴权等）；
> 依赖外网音源服务的真实搜索验收默认跳过、只提示，避免外部服务波动拖慢甚至
> 卡住安装收尾。需要验证外网搜索时用上面的显式命令单独跑。

**运行期换源/调参**：用飞牛管理员打开桌面「fnMusic 扩展管理」（若已装 WebUI），
在「音乐源」分区单选切换——写配置与容器内进程切换一步完成，代理侧由热重载
同步，全程无需命令行。音质偏好、推荐开关、边听边存、储存目录（「储存 → 目录
设置」：歌曲缓存目录/下载目录，支持飞牛文件选择器选目录或粘贴路径）、LLM 同理。

**下载目录建议使用飞牛本地卷。** rclone/WebDAV 等网络盘可能同步临时文件，
也可能拒绝删除或重命名。升级不会自动删除旧版本留下的 `.fnmusic-fscheck-*`；
确认它们确为无用的空探测文件后，可在网络盘恢复正常时手动清理。

### 单机多副本约束与部署迁移（--adopt）

代理单元名、音源容器名与安装锁在本机全局唯一，且本机会登记当前部署目录
（`/var/lib/fnmusic-ext/deployment`）。因此：

- 请只维护一份部署目录。从**另一份仍存在的仓库副本**执行安装/扩展/还原会被
  拒绝，并提示先回到原部署目录操作；原目录执行 `./restore.sh` 释放部署后，
  新目录即可正常安装；
- 确认要把部署迁移到当前目录（例如旧目录准备废弃）时，追加 `--adopt`：
  ```bash
  ./install.sh --non-interactive --sources musicbox --webui --adopt --extend
  ```
  接管成功后登记自动指向当前目录。`--adopt` 同时作用于部署登记与代理 unit 的
  跨目录检查；`extend.sh` / `restore.sh` 同样支持 `--adopt`；
- 原登记目录或代理 unit 指向的目录已被删除时不拦截，任意目录可直接重新安装
  （无法保护的废弃部署会被自动接管）；
- 安装锁若被**本副本**挂起的旧进程占用（如向导停在扫码登录），新命令会自动
  终止旧进程并接管；锁若属于另一份副本或无关进程则绝不终止，仅报告后退出。

---

## 4. 网易云登录扫码（musicbox 源）

网易云部分 VIP 或无损音质曲目需要登录。任选其一：

```bash
# 终端交互式扫码（推荐；ASCII 二维码、过期自动刷新）
./install.sh --qr        # 或 ./netease_login.sh / ./extend.sh --qr
```

或登录管理页后在「音乐源」扫码。
登录凭证持久化在 `sources-data/`，无需重复扫码。

---

## 5. 洛雪自定义源（lxmusic 源）

播放解析依赖你提供的洛雪自定义源脚本（社区格式，`@name/@version` 头部注释的 JS）：

- **管理页配置（推荐）**：WebUI「音乐源 → 洛雪自定义源」提供三种方式——
  1. **粘贴 URL**：`http(s)://.../*.js`（原有方式）；
  2. **上传 .js 文件**：从电脑选择脚本上传，落盘到数据卷
     `sources-data/lxmusic/uploads/`，以 `file:///data/lxmusic/uploads/<名字>.js`
     形态参与后续流程（随数据卷持久化，重启/升级不丢）；
  3. **从 NAS 选择**：飞牛桌面内打开管理页时可用（走 fnOS 开放 API
     `pickUserFile` 文件选择器；直连 8774 的浏览器环境自动隐藏该按钮），
     选中 NAS 上的 `.js` 后由宿主侧网关代读内容，等效于上传。
  任一方式选定后点「测试」（下载→初始化→内置搜索→128k 解析→Range 探活），
  确认可用后点「添加」加入列表；列表支持**多源同时激活**——点各源的
  「激活」/「取消激活」做好标记，点「保存并生效」统一校验并应用（新激活的源
  会先自动校验，每个约需 1 分钟）。多个源同时启用时，解析失败会自动在启用的
  源之间接力切换；
- **安装时配置（可选）**：非交互 `--lx-source-url` 接受 `http(s)` URL 或宿主机
  `.js` 文件路径（自动复制进数据卷并转 `file://`），逗号分隔可一次配置多个源
  同时激活；安装器走 lxmusic 校验端点做全链路校验，失败按分类提示。不提供则
  无源安装，装好后在管理页配置；fpk 安装向导不再出现任何洛雪源输入项；
- **生效范围**：源脚本只在容器内 Node 沙箱中运行、仅可发起 HTTP 请求；
  搜索/歌词/热门榜单始终走内置平台接口，不依赖源脚本；
- 未配置源时 lxmusic 的播放解析不可用（搜索/榜单不受影响），`/healthz` 的
  `user_source` 字段与 `./extend.sh` 输出均会提示。

源脚本是第三方代码，请仅使用可信来源，并仅访问您有权收听的内容。

---

<a id="third-party-source"></a>

## 6. 第三方音乐源（插件）

除内置的 musicdl、网易云、洛雪外，可按 [音乐源实现规范 v1](MUSIC_SOURCE_SPEC.md) 实现并安装第三方音乐源。第三方音乐源**不打包成 fpk**，统一通过部署目录下的 `sourcectl.sh` 安装/卸载；管理页「音乐源（单选）」按已安装清单自动显示或隐藏，无需重启：

```bash
# 安装（zip / 目录 / URL 均可）：校验清单 → 装依赖到插件目录 .lib/ → 冒烟检查 → 失败自动回滚
sudo ./sourcectl.sh install <zip | 目录 | URL>
# 卸载（--purge 同时删除状态目录；默认保留登录态，重装可沿用）
sudo ./sourcectl.sh uninstall <id> [--purge]
# 查看内置与已安装音乐源
./sourcectl.sh list
./sourcectl.sh info <id>
# 原生部署（无 Docker）追加 --native
sudo ./sourcectl.sh --native install <目录>
```

- **安装位置**：代码与依赖在 `sources-data/music-sources/<id>/`，状态（登录凭据等）在 `sources-data/source-state/<id>/`，随数据卷持久化、迁移与备份；
- **不会自动启用**：安装后在管理页「音乐源（单选）」出现新卡片，选中并「保存并生效」才启用（保持单选）；点选未启用的第三方音乐源只提示「保存后生效」，不会临时启动进程；
- **搜索结果来源标记**：第三方音乐源在清单里声明 `titlePrefix` 才会在搜索结果标题前显示来源标记（如 `[QQ]`），不声明则不加任何标记；
- **升级**：对已安装的音乐源重新执行 `install` 即覆盖升级，状态目录（登录态）保留；升级的正是当前音源时，安装命令在冒烟检查通过后自动重启插件进程，新版本立即生效；
- **卸载当前音源**：自动改为未启用并停止插件进程；内置三个音源不能卸载（只能停用）；
- **插件槽位**：同一时刻最多运行一个第三方音乐源进程（容器内 `8006` → 宿主 `127.0.0.1:8776`），切源时由宿主负责停旧起新；
- **是否支持储存**：清单档位与取流结果都必须如实申报 `storable`；申报不可存的流（如原厂加密格式）照常播放，但不会边听边存、写入缓存或登记曲库，APP 下载与收藏自动下载只使用可存档位；内置三源现有行为不变。

**示例：QQ 音乐**（[javycoder/fnmusic-qqmusic-source](https://github.com/javycoder/fnmusic-qqmusic-source)，**仅供演示**，有其他音乐源需求请自行实现）。该仓库自带安装/卸载封装，需 fnmusic-ext 3.5.0 及以上：

```bash
git clone https://github.com/javycoder/fnmusic-qqmusic-source.git
cd fnmusic-qqmusic-source
sudo ./install.sh              # 自动定位部署目录并转调 sourcectl.sh install；可加 --prefix/--native/--base
sudo ./uninstall.sh [--purge]  # 转调 sourcectl.sh uninstall qqmusic
python3 tools/qq_login.py --type qq   # 插件 account 能力扫码登录（默认连 127.0.0.1:8776）
```

QQ 音乐示例只使用明文档位，权益跟随登录账号，不请求也不解密任何加密格式；未登录时可搜索与试听免费曲目，付费/高音质内容按账号权益返回。安装后管理页多出「QQ 音乐」卡片，卸载后自动隐藏。

---

## 7. 推荐歌单工作机制

用户登录飞牛音乐后，左侧歌单顶部显示每日、热门推荐及满足条件的猜你喜欢。每日与热门各有独立总开关（默认开启）；大模型的两个用途默认关闭，仅填写 API 接口不会自动启用。

**「每日推荐 MM-DD」**（`FNMUSIC_RECOMMEND_DAILY` 总开关控制），按账户隔离、按以下顺序补齐：

1. **音源原生推荐**：未启用大模型每日推荐、且 musicbox 源已扫码登录时，网易每日推荐每天由第一个打开的用户使用；
2. **大模型**：须明确设置 `FNMUSIC_LLM_DAILY_ENABLED=true` 且 Base URL / API Key 完整。启用后按当前用户的听歌记录和收藏生成，不再使用网易云自带的每日推荐；
3. **本地曲库兜底**：上面没有凑满时，从当前用户的本地曲库按最近没听过的曲目补齐，曲库为空时可能无曲目。

关闭每日推荐总开关会停用整个每日链路。只取消大模型每日用途时，恢复「网易云自带的每日推荐 → 本地曲库」的顺序。

**「热门推荐」**（`FNMUSIC_RECOMMEND_HOT` 控制），榜单原味、不排除已收藏曲目：

1. **网易热歌榜**：musicbox 源（免登录）；
2. **洛雪榜单**：lxmusic 源启用时聚合酷狗 TOP500 / 酷我飙升榜 / 网易新歌速递
   （按 `LX_SOURCES` 平台过滤）；全部榜单不可用时该歌单不显示。

**「猜你喜欢」**：未勾选大模型用途时保留原本的纯本地行为：当前账户排除本地收藏后至少有 20 首有效本地候选才展示，最多 20 首；首次读取生成，缓存 30 分钟后下次读取更新。在线收藏不作为本地候选排除条件。

在管理页「高级 · 大模型」填写 OpenAI 兼容 Base URL、API Key（模型默认 `gpt-4o-mini`），明确勾选「大模型用于猜你喜欢」后可设置：

- `FNMUSIC_LIKED_REFRESH_HOURS`：默认 `0.5` 小时，只接受有限数字且至少 0.5，没有最大值，也不是缓存过期时间。
- `FNMUSIC_LIKED_SIZE`：默认 `20`，只接受 0–100 的整数；`0` 在用途实际生效时停止生成且不展示猜你喜欢。有听歌记录、收藏或本地歌曲即可生成，不再要求本地未收藏歌曲凑满 20 首。优先从本地曲库挑选，不够的部分按歌手、风格、年代等从线上搜索补足，搜索会限速。
- 猜你喜欢和每日推荐都可以各自勾选「自定义提示词」。勾选后以当前模板为底编辑；改过再取消并重新勾选，会从上次保存的内容继续。文本留空则用内置模板。占位符只认 `{target}`、`{online_need}`、`{count}`。
- 保存生效后在后台预生成首批，无需先打开歌单；每批**首次被客户端获取**后开始计时，到设定间隔后在后台被动预生成下一批。后续反复获取不重置首次计时；尚未获取的批次不会按时间到期、轮换或仅因间隔耗尽而重建。
- 取消勾选会隐藏参数并保留已保存值，恢复旧纯本地链路；隐藏的无效编辑不会覆盖原值。勾选时空白、小数数量、越界及非有限值会阻止保存，而不是截断、钳制或恢复默认。
- 若任一用途已勾选但 Base URL / API Key 不完整，页面会明确警告：不调用模型，保留选项并沿用未启用大模型的链路（包括本地猜你喜欢；此时上述数量 0 不禁用旧链路）。两个用途可分别启用，互不代替。

只读访问官方曲库；推荐生成不会直接修改官方数据库。启用大模型会向所配 API 发送用于推荐的偏好、候选等信息，请仅使用可信接口。

**封面图标**：每日与热门歌单的封面都取列表里第一首带可用封面直链的曲目（依次向后找）；
全部曲目都没有封面时封面接口返回 404，客户端显示自带默认样式（不伪造占位图）。

---

## 8. 健康检查与验收

```bash
# 代理端点健康状态
curl -s --unix-socket /var/run/trim_music.socket http://localhost/_ext/healthz

# 各音源容器内健康端点
curl -s http://127.0.0.1:8768/healthz   # musicdl（若启用）
curl -s http://127.0.0.1:8770/healthz   # musicbox（若启用）
curl -s http://127.0.0.1:8772/healthz   # lxmusic（若启用；含 user_source 状态）
curl -s http://127.0.0.1:8774/healthz   # WebUI（若启用）
curl -s http://127.0.0.1:8776/healthz   # 第三方音乐源插件槽位（启用插件时 200；空闲时 503 idle）

# 本地自动化测试集（无需 Docker/飞牛环境）
python3 -m pytest
```

---

## 9. 常见问题排查

### 外网反向代理访问（issue #49）

通过域名把飞牛反代到公网/外网时，扩展下发的播放直链、HLS 分片与封面全部是**同源相对路径**（客户端用访问域名自己拼 URL），代理层不需要配置任何"外部地址"。实际链路通常是"公网反代 → 飞牛 nginx → 扩展"：扩展返回的 `X-Accel-Buffering: no` 会被飞牛 nginx 作为内部控制头处理，且不会继续传给公网反代，因此**用户自建外层反代必须显式关闭媒体响应缓冲**。

```nginx
# nginx 自建外层反代关键配置
location /music/ {
    proxy_pass http://127.0.0.1:<飞牛端口>;
    proxy_http_version 1.1;

    # 1) 必须显式关闭响应缓冲。扩展的 X-Accel-Buffering 已让飞牛内层透传，
    #    但该头到达外层前会被内层 nginx 隐藏，不能依赖它配置外层。
    proxy_buffering off;
    proxy_cache off;

    # 2) 放大读超时：转码分片在 ffmpeg 起动时最长等待 30 秒
    proxy_read_timeout 120s;
    proxy_send_timeout 120s;

    # 3) 透传必要请求头（Range 是拖动进度条/断点续传的关键；鉴权按实际登录方式保留）
    proxy_set_header Range $http_range;
    proxy_set_header If-Range $http_if_range;
    proxy_set_header Host $http_host;
    proxy_set_header Cookie $http_cookie;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header authx $http_authx;
    proxy_set_header X-Trim-Music-Temp-Token $http_x_trim_music_temp_token;

    # 4) 不要改写 Location 响应头（切源换曲 307 跳转是相对地址，改写会破坏跳转）
    proxy_redirect off;
}
```

其他排查要点：

- **封面看不到**：封面默认由代理同源直出字节（`FNMUSIC_COVER_MODE=proxy`），无需外链可达；若反代后仍看不到，检查反代是否剥离了 query 参数（`?coverId=`）。
- **热门推荐重启后不能播、第二天恢复**：先升级到 2.8.3 或更新版本；已修复洛雪 songInfo 只存内存导致重启后推荐曲目被当作“未知曲目”解析失败的问题。封面仍有 1 天客户端缓存，但不要把跨天等待当作处理办法。
- **入口差异**：自建 nginx/NPM 可按上方配置检查；HTTPS 端口映射保留客户端实际 Host 与端口；fn Connect 没有用户可配置的外层 nginx，遇到失败需结合日志继续定位。
- **仍异常**：WebUI「关于 → 运行日志」下载 `.zip`，或在飞牛 App / 飞牛桌面内「保存到 NAS」；附到 issue 的日志中 `stream_unresolved` / `stream_delivery` / `stream_abort_detail` / `cover_id_unresolved` 诊断标记可定位环节。

### 构建时报 `pass "--allow=network.host"`（issue #71）

旧版 Compose 配置强制使用宿主机网络构建，部分 BuildKit 构建器会要求额外的
`network.host` 授权并拒绝构建。修复后的配置使用默认构建网络，无需该授权；
构建中的 DNS 处理和 apt/pip 镜像源回退仍保留。

源码部署请更新代码后重新执行 `./install.sh`；应用中心部署请使用包含此修复的安装包。
自行维护的 Compose 配置需移除 `services.fnmusic-sources.build.network: host`。
若仍失败，先区分日志中的“镜像构建失败”和“容器启动失败”，再查看上方原始错误；
应用中心持久日志位于 `/var/log/apps/fnmusic-ext-install.log`，不可写时回退到
`/tmp/fnmusic-ext-install.log`。

### 启动时总是重新拉取 python 基础镜像（issue #70）

Python 基础镜像（如 `docker.m.daocloud.io/library/python:3.13-slim`）**只用于构建**
`fnmusic-sources` 应用镜像，实际运行的容器始终使用应用镜像，不会出现单独使用基础
镜像的容器，因此它删除与否不影响已构建好的应用镜像运行。

启动时的镜像保障按**构建指纹**工作：指纹汇总 Dockerfile、`.dockerignore`、`COPY`
进镜像的源码/依赖/静态资源/离线构建包与 Compose 构建参数，并记录在应用镜像的
`io.fnmusic-ext.build-fingerprint` 标签里。启动时与本地应用镜像标签比对——
一致就复用镜像（不探测、不拉取基础镜像，也无需构建）；代码或构建参数变化
（例如 `git pull` 升级后）、应用镜像缺失或旧版镜像没有指纹标签时，才探测基础
镜像并重建，因此升级后第一次启动会构建一次，属于正常现象。仅修改音源开关等
运行配置不会重建镜像，启动脚本仍会按需重启容器，使新配置生效。

已有基础镜像由用户自行管理，本项目不会自动删除镜像或执行全局镜像清理。
`--force` 仍只表示强制重启代理，不是强制重建应用镜像。

### 安装报「未检测到 docker」

v2.0.0 起仅支持 Docker 部署。请先在 fnOS「应用中心」安装 Docker 后重试；
`docker` 命令存在但 daemon 未运行时同样会报错退出。

### 升级自 v1.x 的音源切换问题

v2.0.0 结构变化较大（三容器→单容器、数据目录迁移、配置键增删），**推荐升级流程**：
`git pull` → `./restore.sh`（先还原官方直连并清理旧部署，兼容 v1.x 旧容器/宿主机服务；
`.env` 与数据保留）→ `./install.sh` 全新安装。直接原地升级同样支持。

v1.x 允许多音源并存，v2.0.0 起三音源互斥单选。升级安装时检测到旧 `.env` 多源
并存会要求重新三选一（非交互需 `--sources` 指定唯一音源）。此后换源在 WebUI
里秒级完成，不必重装。

### 洛雪源测试失败

WebUI 或安装向导的错误分类含义：**下载失败**（URL 不可达/超 9MB）、**格式无效**
（缺少洛雪源头部注释）、**格式不支持**（musicApi.json 类 JSON API 源——本项目只支持
洛雪桌面版自定义源 JS 脚本）、**初始化失败**（脚本运行报错，多为与主流源规范不兼容）、
**无可用平台**、**解析失败**（源声明平台均无法出直链）、**搜索取不到样本**（源脚本
初始化正常，但内置搜索接口限流/波动导致无法验证——不代表源不可用，稍后重试即可）。
报告里的"平台明细"按平台给出 ok/failed/untested 细分结论。依次检查 URL、换源后重试。

### fpk 安装一直卡在 55% 左右（issue #24）

55% 对应 fpk 安装器执行 `install.sh` 的阶段，这段时间应用中心不显示进度。**预构建包内置
离线镜像归档，不现场构建；通用包会在本机现场构建应用镜像**，需要联网下载依赖，首次
通常 2–3 分钟，网络差时更久——进度停在这里不等于卡死。3.3.0 至 3.4.0a 的通用包没有
慢速切换，遇到下载源过慢时可能在这一步停十多分钟；此后的版本会自动换源并续传。
设置了 `FNMUSIC_IMAGE_BUNDLE=0`（强制现场构建）时同样走这条链路。
排查步骤：

1. **看真实进度**：安装日志在 `/var/log/apps/fnmusic-ext-install.log`（卸载也不删）。
   现场构建时能看到 `尝试从 … 下载 …`、`通过 sha256 校验` 等行；v2.5.0 起拉取镜像/
   等待服务每 30 秒打一行心跳，能看到"仍在拉取…（已等 Ns）"即代表
   在正常推进，耐心等完即可。
2. **自测网络**（任一失败即网络受限）：
   ```bash
   curl -s -o /dev/null -m 8 -w '%{http_code}\n' https://mirrors.tencent.com/pypi/simple/
   curl -s -o /dev/null -m 8 -w '%{http_code}\n' https://docker.m.daocloud.io/v2/
   ```
3. **为 Docker 配代理后重试**（社区反馈最有效的解法）：编辑 Docker 的
   `daemon.json`（fnOS 上通常在 `/usr/local/apps/docker/config/daemon.json` 或
   fnOS Docker 设置界面）加 `proxies` 段，重启 Docker 后重新安装。
4. **手动换镜像源**：`FNMUSIC_DOCKER_MIRRORS="docker.m.daocloud.io docker.1ms.run"`
   或直接 `BASE_IMAGE=docker.m.daocloud.io/library/python:3.13-slim ./install.sh`。
   静态 FFmpeg 的下载源可用 `FNMUSIC_FFMPEG_MIRRORS` 指定，见
   [我该选择哪一个安装包？](#which-fpk)。
5. 反馈问题时运行 `bash scripts/collect_support_info.sh`，把输出整段贴到 issue
   （只读收集，不含任何密钥）。

### 构建时报 `failed to resolve source metadata for python:3.13-slim ... 401 Unauthorized` 或拉取超时

多为系统 Docker daemon 全局镜像加速器异常。安装脚本会在构建前自动探测可用源
（国内镜像直连优先、官方源兜底），结果缓存到 `.env` 的 `FNMUSIC_BASE_IMAGE`，
全程不修改系统 Docker 配置。手动指定：

```bash
BASE_IMAGE=docker.m.daocloud.io/library/python:3.13-slim ./install.sh
```

自定义镜像候选列表：环境变量 `FNMUSIC_DOCKER_MIRRORS`（空格分隔，按序尝试）。

### 容器日志刷 `PermissionError: [Errno 13] Permission denied: '/app/app.py'`

v1.2.1 及更早的已知问题（umask 077 检出导致镜像内非 root 用户读不了源码），
v1.2.2 起已修复。若遇旧镜像残留：`git pull && ./install.sh` 重建即可。
