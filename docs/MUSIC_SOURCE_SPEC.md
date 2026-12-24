# 音乐源实现规范（Music Source Spec）v1

本规范约定「音乐源」与「fnmusic 扩展（应用主体）」之间的全部接口。照着它实现一个目录，
就能以插件形式装进 fnmusic 扩展，在管理页的「音乐源」里出现并被选为当前音源；
卸载后自动隐藏。

- 规范版本：`specVersion = 1`（常量的代码化对照见 `proxy/music_source/spec.py`，两者必须一致）
- 适用：fnmusic 扩展 3.5.0 及以上
- 内置的三个音源（musicdl / 网易云 / 洛雪）遵循同一份规范，可作为参考
- 第三方实现示例：<https://github.com/javycoder/fnmusic-qqmusic-source>（**仅供演示**，有其他音乐源需求请自行实现）

## 1. 职责边界

**音乐源只做三件事**：对接上游、把结果归一化成规范里的数据模型、如实申报每条流「是否支持储存」。

其余全部属于应用主体，音乐源**不得**自行实现，也没有途径实现：

| 归应用主体 | 说明 |
| :--- | :--- |
| 进程生命周期、健康检查 | 何时启动、何时停止、崩溃重启 |
| 超时、重试、熔断、缓存、去重 | 搜索聚合、深分页、空结果重试 |
| 音质阶梯与降档 | 某档不可用时逐级下降，不回升 |
| 钉链、播放直连、中转 | 取到地址后怎么拉字节 |
| **一切落盘决策** | 边听边存、播放缓存、曲库登记、APP 下载、收藏自动下载、歌词/封面自动下载 |
| 日志脱敏、管理页 | 界面与配置 |
| 安装、卸载 | `sourcectl.sh` |

音乐源与宿主是**两个进程**，只经 loopback HTTP 交流。宿主不导入音乐源的代码，音乐源也
读不到宿主的配置与数据：需要什么参数，宿主在每次请求里给出。

## 2. 包结构

一个目录 = 一个音乐源（zip 即该目录打包，`manifest.json` 必须在 zip 顶层或其下一级目录内）。

```
my-source/
├── manifest.json      # 必需，唯一必需文件
├── requirements.txt   # 可选：额外的 Python 依赖（PyPI 包名==版本）
└── my_source/         # Python 包，暴露一个 ASGI app
    └── app.py
```

约定：

- 运行时 Python ≥ 3.11（镜像内为 3.13）。只用标准库与 `requirements.txt` 里的依赖；宿主**不**预装
  FastAPI 之外的 Web 框架给音乐源（镜像里已有 fastapi / uvicorn / httpx，可以直接 import）。
- 依赖由安装命令装进 `<安装目录>/.lib/`，启动时加入 `PYTHONPATH`。**不要**依赖已安装到系统 site-packages 的包。
- 不得写入安装目录之外的任何位置；状态（登录凭据、缓存）只能写进 `FNMUSIC_SOURCE_DATA_DIR`
  指向的目录（已创建，属主为运行用户）。凭据文件权限请设为 `0600`。
- 只监听宿主指定的 `HOST` / `PORT` 环境变量（默认 `127.0.0.1:8006`），不要监听 `0.0.0.0`。
- 单个请求应当在合理时间内返回：宿主对每次能力调用有 20 s 超时，超时按失败处理（`upstream_unavailable`）。

## 3. manifest.json

```json
{
  "specVersion": 1,
  "id": "qqmusic",
  "name": "QQ 音乐",
  "version": "1.0.0",
  "description": "一句话说明（管理页显示）",
  "author": "yourname",
  "homepage": "https://github.com/you/your-source",
  "license": "GPL-3.0-only",
  "runtime": {"kind": "python", "entry": "qqmusic_source.app:app"},
  "capabilities": ["search", "track", "stream", "lyric", "catalog", "account"],
  "qualities": [
    {"quality": "standard", "storable": true},
    {"quality": "lossless", "storable": true}
  ],
  "streamModes": ["url"],
  "titlePrefix": "QQ",
  "pagination": true,
  "settings": [
    {"key": "PLUGIN_QQMUSIC_HINT", "kind": "str", "default": "", "label": "示例设置", "reload": "process"}
  ],
  "account": {"methods": ["qr"], "qrTypes": ["qq", "wx"]}
}
```

| 字段 | 必需 | 说明 |
| :--- | :---: | :--- |
| `specVersion` | ✓ | 恒为 `1` |
| `id` | ✓ | `^[a-z][a-z0-9_-]{1,31}$`。是 `.env` 里 `FNMUSIC_SOURCE` 的取值、状态目录名、在线 GUID 的源段。**不得**使用：`musicdl` `netease` `musicbox` `lxmusic` `lx` 及宿主保留字（`official` `local` `builtin` `plugin` `all` `none` `auto` `source` `host` `system`） |
| `name` | ✓ | 管理页显示名，≤ 40 字符 |
| `version` | ✓ | `^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$`，建议语义化版本 |
| `runtime.kind` | ✓ | 第三方音乐源恒为 `python`（`builtin` 仅宿主内置音源可用） |
| `runtime.entry` | ✓ | `包.模块:变量`，变量须是 ASGI app（`async def app(scope, receive, send)` 或 FastAPI 实例等） |
| `capabilities` | ✓ | 实现的能力接口，见 §4，不得为空、不得重复 |
| `qualities` | 有 `stream` 则必需 | 七档的子集，**每档必须显式写 `storable`**（见 §6） |
| `streamModes` | 有 `stream` 则必需 | `url`（直链）/ `relay`（中继）的非空子集，见 §4.3 |
| `pagination` | | `search` 是否支持翻页（`page` > 1）。默认 `false`；为 `false` 时宿主不做深分页 |
| `settings[]` | | 可选的管理页设置项，见 §8 |
| `account` | | 声明登录方式：`methods` 取值 `qr`；`qrTypes` 如 `["qq","wx"]`。宿主当前不读取这个字段，登录入口由音乐源自己提供（见 §4.4） |
| `titlePrefix` | | 可选。搜索结果的来源标记文字：宿主在搜索结果的标题前显示 `[titlePrefix]` 加一个空格，如 `[QQ] 晴天`。**不写则不加任何来源标记**。去掉首尾空白后 ≤ 16 字符，不含方括号与控制字符，不得与内置标记（`VIP` `dl` `music box` `lx`）相同。只影响搜索结果的显示：用户关闭「搜索结果显示来源」后不显示，曲库命名等处会自动去掉 |
| 其余字段 | | `description`（≤ 400）、`author`、`homepage`、`license` 仅作展示 |

未列出的顶层字段会被忽略（向前兼容）。校验失败时安装命令会逐条打印原因，不合规的目录不会出现在管理页。

## 4. 能力接口

音乐源按需实现一个或多个能力。**可被选为主音源的最低要求是 `search` + `stream`**（`track` 详情补全
为可选——搜索结果已自带完整信息时不需要）；只实现其他能力（例如仅 `lyric`）的插件可以安装，但管理页
不允许选为当前音源。

线协议统一为：

```
POST /source/v1/<capability>
Content-Type: application/json

→ 2xx  {"ok": true, ...结果字段}
→ 任一 {"ok": false, "error": {"code": "<错误码>", "message": "...", "retry_after": 5}}
```

- 单操作能力（`search` / `track` / `stream` / `lyric`）：请求体即参数对象。
- 多操作能力（`catalog` 等）：请求体带 `"op"`，其余为参数。
- 未实现的操作返回 `{"ok": false, "error": {"code": "unsupported"}}`。
- 错误码见 §7。宿主只按 `code` 决策，不解析 `message`。

### 4.1 数据模型

**Track**（曲目；`search` / `track` 返回，`stream` / `lyric` 回传）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | string | **必填**。上游曲目 id，**不得含冒号 `:`**（在线 GUID 形如 `online:<源>:<id>`，冒号会把源段挤走） |
| `title` | string | **必填** |
| `version` | string | 版本信息，如「Live」「Remaster」 |
| `artist` | string | 主歌手名 |
| `artists` | string[] | 歌手列表 |
| `artist_id` | string | |
| `album` / `album_id` | string | |
| `duration_s` | number | 时长（秒） |
| `ext` | string | 预期容器扩展名（`mp3` / `flac` …），仅用于展示与兜底命名 |
| `file_size` | integer | 字节数，`0` = 未知 |
| `cover_url` | string | 封面 |
| `qualities` | string[] | 可选：本曲可提供的档位（七档 id） |
| `meta` | object | **音乐源私有字段**。宿主不解释、原样存下，并在 `track` / `stream` / `lyric` 请求里原样回传。取流需要的任何中间数据（中转 id、哈希、平台名、媒体 mid 等）都放这里 |

没有标题或 `id` 的曲目会被整条丢弃。`search` 结果里宿主会忽略自己不认识的字段——请把需要回传的东西放进 `meta`。

**StreamLocator**（`stream` 的结果）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `kind` | `"url"` \| `"relay"` | 见 §4.3 |
| `storable` | boolean | **必填**。是否支持储存，见 §6 |
| `url` | string | `kind=url` 时必填，`http://` 或 `https://` 直链 |
| `path` | string | `kind=relay` 时必填，音乐源服务自身的绝对路径（可带 query），如 `/audio/abc` |
| `headers` | object | 可选：宿主拉流时应附带的请求头（如 `User-Agent`、`Referer`） |
| `ext` | string | 可选：实际容器扩展名 |
| `mime` | string | 可选 |
| `size` | integer \| null | 可选：总字节数 |
| `quality` | string | **实际交付**的档位（可能与请求的不同） |
| `expires_at` | number \| null | 可选：直链过期时间（Unix 秒）。宿主据此钉链 |

### 4.2 能力一览

| 能力 | 操作 | musicdl | 网易云 | 洛雪 | 作用 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `search` | — | ✓ | ✓ | ✓ | 单曲搜索（分页） |
| `track` | — | | ✓ | ✓ | 曲目详情补全（封面、时长、可提供档位） |
| `stream` | — | ✓ | ✓ | ✓ | 取流地址 |
| `lyric` | — | ✓ | ✓ | ✓ | 歌词 |
| `catalog` | `search` `song_info` `song_detail` `album` `artist` `artist_kind` `catalog_album` `catalog_artist` `toplist` | | ✓ | ✓ | 专辑 / 歌手 / 榜单浏览 |
| `playlist_search` | `search` `capabilities` `categories` `detail` `tracks` `cover` | | ✓ | ✓ | 公共歌单搜索与同步 |
| `recommend` | `daily` `daily_songs` `toplist` `charts` | | ✓ | ✓ | 推荐与榜单 |
| `account` | `status` `qr_create` `qr_poll` `logout` `playlists` `playlist_tracks` | | ✓ | | 登录与账号歌单 |
| `platforms` | `list` | ✓ | | ✓ | 子平台枚举与启用 |
| `script_sources` | `list` `import` `upload` `verify` `set_enabled` `reorder` `delete` | | | ✓ | 脚本源管理 |

### 4.3 核心能力

**`search`** — 请求 `{"query", "limit", "offset"?, "page"?, "platforms"?}`

- `offset`（条偏移）与 `page`（页号，首页为 1）宿主都会给；音源按自己的上游能力取舍其一。
- `platforms`：宿主允许的子平台 id 列表；为空或缺失 = 不限制。
- 返回 `{"ok": true, "items": [Track], "has_more"?: bool, "total"?: int, "partial"?: bool}`
- `partial: true` 表示部分上游失败，宿主不会把这一页当作完整结果缓存。
- 某个平台超时不算整体失败：能返回多少返回多少，并置 `partial`。

**`track`** — 请求 `{"track": Track}`；返回 `{"ok": true, "track": Track}`。查不到返回 `not_found`。

**`stream`** — 请求 `{"track": Track, "quality": "<七档之一>", "purpose": "playback" | "download"}`；
返回 `{"ok": true, "quality": "<实际档位>", "locator": StreamLocator}`。

- `quality` 是宿主按用户音质偏好与储存约束选定的**目标档位**（见 §6）。该档不可用时返回
  `quality_unavailable`，宿主会带着更低的档位再请求；**不要**自行换成别的档位。
- `purpose=download` 表示这条流会被落盘；宿主只会请求清单里 `storable: true` 的档位。
- 未登录 / 无权益返回 `no_permission`（不要返回一个只能试听的地址来冒充成功）。

**`lyric`** — 请求 `{"track": Track}`；返回 `{"ok": true, "lyric", "tlyric"?, "klyric"?, "lyric_user"?, "trans_user"?}`
（LRC 文本；`tlyric` 为翻译，`klyric` 为逐字歌词）。宿主当前只使用 `lyric` 正文。没有歌词返回 `{"ok": true, "lyric": null}`。

#### 交付模型

- **`url`（直链）**：音乐源只负责解析出地址，宿主自己去 CDN 拉字节并负责钉链、探活、Range。
  适合上游给出可直接访问的文件地址。
- **`relay`（中继）**：音乐源在自己的服务上提供一个路径，由音乐源从上游取字节并转发。
  宿主请求 `http://<音乐源>/<<locator.path>>` 并透传 `Range`。音乐源的中继端点必须支持
  `Range` 请求（返回 `206` 与 `Content-Range`），并如实返回 `Content-Type` / `Content-Length`。
  适合上游地址有时效、需要签名、或必须经音乐源改写的场景。中继会占用音乐源进程的带宽。

### 4.4 扩展能力（多操作）

多操作能力的请求体带 `op`。**v1 的结果形状沿用内置服务既有的归一化响应**——网易云各操作见
`netease-service/service.js` 对应路由的 `data`，洛雪各操作见 `lxmusic-service/app.py` 的
`/api/v1/catalog/*`、`/api/v1/toplist`、`/api/v1/source*`。实现这些能力时以内置适配器
（`proxy/music_source/builtin/`）为准。

| 能力 | 操作 | 参数 | 内置实现（上游路由） |
| :--- | :--- | :--- | :--- |
| `catalog` | `search` | `keyword, type, limit, offset` | 网易 `/api/v1/search`；洛雪 `/api/v1/catalog/search` |
| | `song_info` | `id` | 网易 `/api/v1/song/{id}/info`；洛雪 `/api/v1/track/info` |
| | `song_detail` | `ids: [string]` | 网易 `/api/v1/songs/detail` |
| | `album` | `id` | 网易 `/api/v1/album/{id}` |
| | `artist` | `id` | 网易 `/api/v1/artist/{id}` |
| | `artist_kind` | `id, kind` | 网易 `/api/v1/artist/{id}/{kind}`；洛雪 `/api/v1/catalog/artist/{kind}` |
| | `catalog_album` | `source?, id` | 洛雪 `/api/v1/catalog/album` |
| | `catalog_artist` | `source?, id` | 洛雪 `/api/v1/catalog/artist` |
| | `toplist` | `index?, limit?` | 网易 / 洛雪 `/api/v1/toplist` |
| `playlist_search` | `search` | `keyword, limit, offset, …` | 网易 `/api/v1/public-playlists` |
| | `capabilities` | — | 网易 `/api/v1/public-playlists/capabilities` |
| | `categories` | … | 网易 / 洛雪 `/api/v1/public-playlists/categories` |
| | `detail` | `id` | 网易 `/api/v1/public-playlists/{id}` |
| | `tracks` | `id, …` | 网易 / 洛雪 `/api/v1/public-playlists/{id}/tracks` |
| | `cover` | `id` | 网易 `/api/v1/public-playlists/{id}/cover` |
| `recommend` | `daily` | `limit?` | 网易 `/api/v1/recommend` |
| | `daily_songs` | `limit` | 网易 `/api/v1/recommend/songs` |
| | `toplist` | `index, limit` | 网易 `/api/v1/toplist` |
| | `charts` | `limit, sources?` | 洛雪榜单（`fetch_lx_charts`） |
| `account` | `status` | — | 网易 `/api/v1/auth/status` |
| | `qr_create` | `type: "qq" \| "wx"` | 返回 `{"identifier", "data": "<base64 PNG>", "img"?}` |
| | `qr_poll` | `identifier` | 返回 `{"event": 0..}`，`0` = 已确认 |
| | `logout` | — | |
| | `playlists` | `limit?` | 网易 `/api/v1/user/playlists` |
| | `playlist_tracks` | `id, limit, offset` | 网易 `/api/v1/user/playlists/{id}/tracks` |
| `platforms` | `list` | — | 启用中的子平台 |
| `script_sources` | `list` `import` `upload` `verify` `set_enabled` `reorder` `delete` | 见洛雪 `/api/v1/source*` |

**宿主当前只调用四个核心能力**：`search`、`track`、`stream`、`lyric`（§4.3）。本节的多操作能力
是为对齐内置服务预留的接口形状：内置音源的榜单、歌单、推荐、账号功能由管理页直接访问各自的
内置服务，不经这套接口。当前音源是第三方音乐源时，这些面板按网易 / 洛雪的启用开关隐藏，代理对
相关的官方接口沿用「该音源未启用」时的既有回退（走官方上游）。第三方音乐源可以实现这些能力，
供音乐源自己的工具或后续版本的宿主使用；宿主暂不调用。**没有实现的操作不要在清单里声明能力**；
声明了却没有实现，宿主按 `unsupported` 处理并在日志里记一条。

## 5. 运行环境

启动器（宿主的 `container/run_source_plugin.py`）在启动音乐源进程时：

1. 读取并再次校验 `manifest.json`；
2. 把 `<安装目录>` 与 `<安装目录>/.lib` 加入 `PYTHONPATH`；
3. 注入环境变量：

| 变量 | 说明 |
| :--- | :--- |
| `HOST` / `PORT` | 监听地址，**必须使用**（容器内 `127.0.0.1:8006`，映射到宿主 `127.0.0.1:8776`） |
| `FNMUSIC_SOURCE_ID` | 清单里的 `id` |
| `FNMUSIC_SOURCE_DATA_DIR` | 专属状态目录（可写）。登录凭据等只能写在这里 |
| `FNMUSIC_SOURCE_DIR` | 安装目录（只读使用，升级时会被整体替换） |
| `PLUGIN_*` | `.env` 中 `settings[]` 声明过的设置项，以环境变量形式传入 |
| `FNMUSIC_LOG_DIR` | 宿主导出的日志目录，随环境透传（容器内 `/data/logs`）；本机直接调试时可能没有，要容忍它不存在 |

4. 导入 `runtime.entry` 指向的 ASGI app，用 uvicorn 提供服务；
5. 在同一端口上代答 `GET /source/v1/manifest`（清单原文）与 `GET /healthz`。

音乐源自己只需实现 `POST /source/v1/<capability>` 路由，以及：

- `GET /source/v1/health` → `{"ok": true}`。**必须在依赖就绪后才返回 `ok: true`**（例如需要
  初始化上游会话时）；未就绪返回 `{"ok": false}` 与 HTTP 503。安装时的冒烟检查会调用它。
- 启动阶段不要阻塞：耗时的初始化放到后台，期间 `/health` 返回 503。

标准输出会进入容器日志（管理页「日志导出」可见）。**不要**打印 Cookie、令牌、签名直链。

## 6. 是否支持储存（`storable`）

「储存」指应用主体把音频字节写入 NAS 磁盘的任何途径：边听边存、播放缓存、曲库登记、APP 下载、
收藏自动下载。

- **明文音频**（mp3 / flac / m4a / ogg 等可直接解码的容器）：`storable: true`。
- **原厂加密格式**（需要专用密钥或客户端才能解码的容器）：`storable: false`。这类流可以播放
  （如果音乐源提供了中继），但宿主保证不落盘。

申报位置有两处，都必须如实：

1. 清单 `qualities[].storable`：该档位**整体**是否可存。宿主据此决定下载与收藏自动下载可以
   请求哪些档位。
2. `StreamLocator.storable`：**本次实际交付**的这条流是否可存。字段**缺失按 `false` 处理**
   （对第三方音乐源从严）。同一档位既有明文又有加密时，清单里写 `false`，由逐条的
   `StreamLocator.storable` 决定播放缓存的资格。

宿主的执行方式（单一流级开关，播放不受影响）：

| 路径 | `storable=false` 时 |
| :--- | :--- |
| 边听边存 / 滚动播放缓存 / 曲库登记 / 后台整轨 / 续传 / 直连保存 | 不写任何盘，纯透传 |
| APP 下载 | 只在可存档位里逐级选；没有可用档位则明确失败，不回落到不可存档位 |
| 收藏自动绑定下载 | 没有可存档位则跳过并负缓存，不反复重试 |
| 歌词 / 封面自动下载 | 随音频一并跳过 |

宿主请求 `purpose=download` 的流时只会使用清单里的可存档位；`purpose=playback` 的流按用户
音质偏好取档，取回后若 `storable=false` 则只播不存。

**本规范不要求、也不建议音乐源提供任何加密格式的解密。** 音乐源只需如实申报；是否可播、
是否可存，由音乐源对自己上游能力的判断决定。

## 7. 错误码

| code | 含义 | 宿主的行为 |
| :--- | :--- | :--- |
| `invalid_request` | 请求不合约 | 记日志；不重试 |
| `unsupported` | 能力或操作未实现 | 回退（如走官方上游） |
| `not_found` | 曲目 / 资源不存在 | 上报客户端，不重试 |
| `no_permission` | 未登录或账号无权益 | 管理页提示登录；不重试 |
| `quality_unavailable` | 请求的档位不可用 | 带更低档位重试（阶梯见 `proxy/quality_policy.py`） |
| `rate_limited` | 被上游限流 | 冷却（`retry_after` 秒，缺省 30 s）后重试 |
| `upstream_unavailable` | 上游故障、超时、未知异常 | 计入熔断；搜索按失败源处理 |

HTTP 状态码不是契约的一部分，但建议：`400` / `401` `403` / `404` / `409` / `429` / `5xx`。响应不是
JSON、或不是 2xx 且没有给出 `error.code` 时，宿主按状态码映射，映射不到的一律 `upstream_unavailable`。

## 8. 设置项（`settings[]`）

管理页按清单渲染设置表单，值写进 `.env`，启动音乐源进程时以环境变量传入。

```json
{"key": "PLUGIN_QQMUSIC_HINT", "kind": "str", "default": "", "label": "提示", "help": "可选说明",
 "reload": "process"}
```

- `key`：必须以 `PLUGIN_` 开头（`^PLUGIN_[A-Z0-9_]{2,60}$`），避免与宿主及彼此的键冲突。
- `kind`：`bool` `int` `float` `str` `enum` `csv` `secret` 之一；`enum` 必须给 `values`。
- `min` / `max` / `step`：数值项可选。
- `reload`：`hot` = 改完即生效（音乐源需要自己在每次请求里重新读环境变量或文件）；
  `process`（默认）= 改完需要重启音乐源进程，管理页会自动重启。

## 9. 安装位置、安装与卸载

| 位置 | Docker 形态（默认） | 原生形态 |
| :--- | :--- | :--- |
| 安装目录（代码 + `.lib/` 依赖） | `<仓库>/sources-data/music-sources/<id>/`（容器内 `/data/music-sources/<id>/`） | 同左 |
| 状态目录（凭据等） | `<仓库>/sources-data/source-state/<id>/` | 同左 |
| 当前音源 | `.env` 的 `FNMUSIC_SOURCE=<id>`（单选） | 同左 |

两个目录都在数据卷 `sources-data/` 下，随卷持久化、迁移与备份。

**唯一的安装 / 卸载入口是宿主的 `sourcectl.sh`**（逻辑在 `proxy/source_plugins.py`）：

```bash
# Docker 形态
sudo ./sourcectl.sh install  <zip | 目录 | URL>   # 解包校验 → 装依赖 → 落位 → 冒烟检查 → 失败回滚
sudo ./sourcectl.sh uninstall <id> [--purge]      # 内置音源拒绝卸载；--purge 才删状态目录
./sourcectl.sh list | info <id>
# 原生形态
sudo ./sourcectl.sh --native install …            # 用 .venv-sources 的解释器
```

- 安装**不会**自动启用：装完在管理页「音乐源」里出现，由用户选择（单选）。命令结束时会提示。
- 卸载的正是当前音源时，自动改为未启用并停止其进程；默认保留状态目录（登录态），`--purge` 才删除。
- 同一时刻只运行一个第三方音乐源进程（插件槽位：容器 `8006` → 宿主 `127.0.0.1:8776`）。
  切换音源时宿主负责停旧起新。

音乐源作者若想给用户一条命令，在自己的仓库里包一层薄封装即可——定位宿主安装目录
（`/var/lib/fnmusic-ext/deployment` 登记的 `base`），把本仓库目录交给 `sourcectl.sh install`。
参考实现见 QQ 音乐示例仓库的 `install.sh` / `uninstall.sh`。

## 10. 实现检查清单

- [ ] 清单能被宿主解析：安装时 `sourcectl.sh` 会校验 `manifest.json`；也可以先对运行中的音乐源做一致性检查（可独立运行）：
      `python3 tools/check_source_contract.py --base-url <音乐源地址> --manifest manifest.json`
- [ ] `id` 不含冒号、不与内置重名；目录名与 `id` 一致
- [ ] `search` 返回的每个 `Track` 有 `id` 与 `title`，取流所需字段都在 `meta` 里
- [ ] 需要在搜索结果里标明来源时写 `titlePrefix`（不写不加标记；不要带方括号）
- [ ] `stream` 只在真正拿到可播放地址时返回成功；无权益返回 `no_permission`
- [ ] 每个 `StreamLocator` 都带 `storable`；清单里每个档位都写了 `storable`
- [ ] `GET /source/v1/health` 在依赖就绪后才返回 `ok: true`
- [ ] 监听 `HOST` / `PORT`；状态只写 `FNMUSIC_SOURCE_DATA_DIR`；不打印凭据与签名直链
- [ ] 不实现、不请求任何加密格式的解密；仅提供登录账号有权收听的内容

## 11. 版本与兼容

- 破坏性变更（删除能力、改字段语义）→ 提升 `specVersion`，宿主拒绝安装不认识的版本。
- 新增能力 / 操作 / 可选字段 → 不改 `specVersion`，宿主对未知字段一律忽略。
- 音乐源自身的版本写在 `version`，重新安装同一 `id` 即升级：每次安装都在暂存目录里重新装一遍依赖；
  替换旧版本后做冒烟检查，失败自动回滚到上一版。
