"""内置三源的清单（musicdl / 网易云 / 洛雪）。

内置音源随应用发布：只能停用，不能卸载。清单经与第三方插件同一套
validate_manifest 校验（builtin=True 仅放行保留 id 与 runtime.kind=builtin），
保证内置与第三方遵循同一份规范。适配器实现见同目录各模块。
"""
from __future__ import annotations

from typing import Any

from ..manifest import Manifest, validate_manifest

# 内置三源今天交付的每一条流都是明文音频，全部如实申报为可存储（storable=true）：
# - musicdl：加密容器在搜索阶段整条剔除、取流阶段 409 拒绝（search_core.ENCRYPTED_EXTS）
# - 洛雪：直链按明文音频签名探活，非明文判失败并顺延（lxmusic-service probe_url）
# - 网易云：五个档位全部是明文 mp3/flac（netease-service QUALITY_SLOTS）


def _host_version() -> str:
    try:
        try:
            from ...version import get_version
        except ImportError:  # 脚本式启动（无包上下文）
            from version import get_version  # type: ignore
        return str(get_version() or "0.0.0")
    except Exception:  # noqa: BLE001 - 版本读不到不应阻止音源清单加载
        return "0.0.0"


def _tiers(*qualities: str) -> list[dict]:
    return [{"quality": quality, "storable": True} for quality in qualities]


_MUSICDL = {
    "specVersion": 1,
    "id": "musicdl",
    "name": "musicdl 聚合音源",
    "version": _host_version(),
    "description": "酷我 / 咪咕等多平台聚合搜索，免登录，中继传输。",
    "runtime": {"kind": "builtin", "entry": "proxy.music_source.builtin.musicdl:MusicdlBackend"},
    "capabilities": ["search", "stream", "lyric", "platforms"],
    "qualities": _tiers("standard", "higher", "exhigh", "lossless"),
    "streamModes": ["relay"],
    "pagination": False,
}

_NETEASE = {
    "specVersion": 1,
    "id": "netease",
    "name": "网易云音乐",
    "version": _host_version(),
    "description": "网易云音乐（musicbox）：扫码登录后按账号权益播放与下载。",
    "runtime": {"kind": "builtin", "entry": "proxy.music_source.builtin.netease:NeteaseBackend"},
    "capabilities": ["search", "track", "stream", "lyric", "catalog", "playlist_search",
                     "recommend", "account"],
    "qualities": _tiers("standard", "higher", "exhigh", "lossless", "hires", "sky"),
    "streamModes": ["url"],
    "pagination": True,
    "account": {"methods": ["qr"]},
}

_LXMUSIC = {
    "specVersion": 1,
    "id": "lxmusic",
    "name": "洛雪自定义源",
    "version": _host_version(),
    "description": "洛雪自定义源：运行用户导入的 LX 源脚本，多平台可选。",
    "runtime": {"kind": "builtin", "entry": "proxy.music_source.builtin.lxmusic:LxmusicBackend"},
    "capabilities": ["search", "track", "stream", "lyric", "catalog", "playlist_search",
                     "recommend", "platforms", "script_sources"],
    "qualities": _tiers("standard", "higher", "exhigh", "lossless", "hires", "jymaster", "sky"),
    "streamModes": ["url"],
    "pagination": True,
}

_CACHE: dict[str, Manifest] | None = None

# 清单 runtime.entry 指向的适配器类；测试经 adapter_entry() 逐条核对两者一致
_ADAPTERS = {
    "musicdl": "proxy.music_source.builtin.musicdl:MusicdlBackend",
    "netease": "proxy.music_source.builtin.netease:NeteaseBackend",
    "lxmusic": "proxy.music_source.builtin.lxmusic:LxmusicBackend",
}


def builtin_manifests() -> dict[str, Manifest]:
    """id → 清单（已校验）。导入期即校验：内置清单不合规属于构建错误。"""
    global _CACHE
    if _CACHE is None:
        raw = {"musicdl": _MUSICDL, "netease": _NETEASE, "lxmusic": _LXMUSIC}
        _CACHE = {source_id: validate_manifest(data, builtin=True) for source_id, data in raw.items()}
    return dict(_CACHE)


def builtin_backends(host: Any) -> list[Any]:
    """按清单实例化三个内置适配器（顺序同 builtin_manifests）。host 是应用主体的
    晚绑定通道：适配器经它调用既有的取数函数。"""
    from .lxmusic import LxmusicBackend
    from .musicdl import MusicdlBackend
    from .netease import NeteaseBackend

    classes: dict[str, type] = {
        "musicdl": MusicdlBackend, "netease": NeteaseBackend, "lxmusic": LxmusicBackend,
    }
    return [classes[source_id](manifest, host)
            for source_id, manifest in builtin_manifests().items()]


def adapter_entry(source_id: str) -> str:
    """适配器实际的限定名（测试据此核对清单 runtime.entry 没有写偏）。"""
    return _ADAPTERS[source_id]


__all__ = ["builtin_manifests", "builtin_backends", "adapter_entry"]
