"""音乐源规范 v1：常量与线协议约定。

规范正文见 docs/MUSIC_SOURCE_SPEC.md；本模块是它的代码化对照，宿主与音乐源
两边都只认这里的常量。改动任何取值都属于规范变更，须同步规范文档与 specVersion。
"""
from __future__ import annotations

import re

SPEC_VERSION = 1

# 线协议前缀（音乐源进程监听 loopback，宿主唯一入口）
WIRE_PREFIX = "/source/v1"
MANIFEST_PATH = f"{WIRE_PREFIX}/manifest"
HEALTH_PATH = f"{WIRE_PREFIX}/health"

# 能力接口（音乐源按需实现一个或多个）
CAPABILITIES = (
    "search",           # 单曲搜索（分页）
    "track",            # 曲目详情补全
    "stream",           # 取播放地址（直链或中继）
    "lyric",            # 歌词
    "catalog",          # 歌单 / 专辑 / 歌手 / 榜单浏览
    "playlist_search",  # 歌单搜索
    "recommend",        # 推荐榜单
    "account",          # 登录与账号歌单
    "platforms",        # 子平台枚举
    "script_sources",   # 脚本源导入 / 校验 / 排序 / 删除
)
# 可被选为主音源的最低要求；track（详情补全）可选——搜索结果已自带完整信息时不需要
MAIN_SOURCE_CAPABILITIES = ("search", "stream")

# 统一错误码：宿主据此做档位阶梯、熔断与回退，不解析错误文案
ERROR_CODES = (
    "invalid_request",       # 请求不合约
    "unsupported",           # 该能力或操作未实现
    "not_found",
    "no_permission",         # 账号无权益 / 未登录
    "quality_unavailable",   # 该档位不可用（宿主逐级降档）
    "rate_limited",
    "upstream_unavailable",  # 上游故障、超时、未知异常
)

STREAM_KINDS = ("url", "relay")
# playback=边播边传（含边听边存）；download=明确下载（APP 下载、收藏自动绑定）
STREAM_PURPOSES = ("playback", "download")

# 清单 titlePrefix：第三方音乐源声明的搜索结果来源标记文字，宿主显示为 "[文字] "。
# 方括号与结尾空格由宿主补齐，文字本身不得带方括号或控制字符（带了会与其它标记粘连，剥离不了）
TITLE_PREFIX_MAX = 16
TITLE_PREFIX_FORBIDDEN = re.compile(r"[\[\]\x00-\x1f\x7f]")
# 宿主已在使用的标记文字：第三方音乐源沿用会与内置音源、VIP 标记混淆
TITLE_PREFIX_RESERVED = frozenset({"vip", "dl", "music box", "lx"})

# 源 id：小写字母开头，2-32 位
SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
BUILTIN_SOURCE_IDS = ("musicdl", "netease", "lxmusic")
# 兼容旧叫法：安装器与管理页历史使用 musicbox / lxmusic / lx
SOURCE_ID_ALIASES = {"musicbox": "netease", "lx": "lxmusic"}
# 第三方插件不得占用的 id（与内置重名或与宿主保留字冲突）
RESERVED_SOURCE_IDS = (
    "musicdl", "netease", "musicbox", "lxmusic", "lx", "official", "local", "builtin",
    "plugin", "all", "none", "auto", "source", "host", "system",
)

# .env 权威键：当前主音源 id（单选）。三个旧开关继续可读，用于向后兼容。
SOURCE_ENV_KEY = "FNMUSIC_SOURCE"
LEGACY_FLAG_KEYS = {
    "musicdl": "FNMUSIC_MUSICDL_ENABLED",
    "netease": "FNMUSIC_NETEASE_ENABLED",
    "lxmusic": "FNMUSIC_LX_ENABLED",
}

# 音乐源进程的监听约定（容器内端口 → 宿主 loopback 端口）
PLUGIN_CONTAINER_PORT = 8006
PLUGIN_HOST_PORT = 8776
PLUGIN_URL_ENV_KEY = "FNMUSIC_SOURCE_PLUGIN_URL"
DEFAULT_PLUGIN_URL = f"http://127.0.0.1:{PLUGIN_HOST_PORT}"

# 安装位置（数据卷内，随卷持久化与迁移）
PLUGIN_DIR_NAME = "music-sources"     # <data>/music-sources/<id>/   代码与依赖
PLUGIN_STATE_NAME = "source-state"    # <data>/source-state/<id>/   登录凭据等状态
PLUGIN_DATA_ENV = "FNMUSIC_SOURCE_DATA_DIR"


def canonical_source_id(raw: object) -> str:
    """归一化音源 id：去空白、转小写、折叠历史别名；不合法返回空串。"""
    text = str(raw or "").strip().lower()
    text = SOURCE_ID_ALIASES.get(text, text)
    return text if SOURCE_ID_RE.match(text) and len(text) <= 32 else ""


def is_builtin(source_id: str) -> bool:
    return canonical_source_id(source_id) in BUILTIN_SOURCE_IDS
