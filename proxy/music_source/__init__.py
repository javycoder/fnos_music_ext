"""音乐源抽象层（规范 v1，docs/MUSIC_SOURCE_SPEC.md）。

- spec      常量与线协议路径（规范的代码化对照）
- models    Track / StreamLocator 等数据模型与容错解析
- manifest  manifest.json 校验
- client    /source/v1 线协议的 HTTP 实现
- backend   SourceBackend 抽象接口；HttpSourceBackend（第三方进程）
- registry  内置清单 + 已安装第三方音乐源的发现
- gateway   应用主体调用音乐源的唯一入口
- builtin   内置三源（musicdl / 网易云 / 洛雪）的清单与进程内适配器
"""
from __future__ import annotations

from .backend import HttpSourceBackend, SourceBackend
from .builtin import builtin_manifests
from .client import SourceClient
from .errors import ManifestError, SourceError, UnsupportedCapability
from .gateway import SourceGateway, enabled_ids
from .manifest import Manifest, load_manifest, validate_manifest
from .models import (
    Lyrics, SearchPage, StreamLocator, StreamResult, item_from_wire, merge_track, stub_info,
    track_to_wire,
)
from .registry import (
    KIND_BUILTIN, KIND_PLUGIN, SourceEntry, SourceRegistry, data_dir, plugin_dir, plugin_root,
    plugin_state_dir,
)
from .stream import is_storable

__version__ = "1"

__all__ = [
    "HttpSourceBackend", "SourceBackend", "SourceClient", "ManifestError", "SourceError",
    "UnsupportedCapability", "SourceGateway", "enabled_ids", "Manifest", "load_manifest",
    "validate_manifest", "Lyrics", "SearchPage", "StreamLocator", "StreamResult",
    "item_from_wire", "merge_track", "stub_info", "track_to_wire", "is_storable",
    "KIND_BUILTIN", "KIND_PLUGIN", "SourceEntry",
    "SourceRegistry", "data_dir", "plugin_dir", "plugin_root", "plugin_state_dir",
    "builtin_manifests",
]
