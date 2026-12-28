"""音源注册表：发现内置音源与已安装的第三方音乐源。

内置三源（musicdl / 网易云 / 洛雪）随代码发布、只能停用不能卸载；第三方音乐源
安装在数据卷 music-sources/<id>/ 下，每次查询都重新扫描安装位置——命令行装完
即出现、卸载即隐藏，无需重启。revision 随清单内容变化，供管理页判断重绘。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from .errors import ManifestError
from .manifest import MANIFEST_FILE, Manifest, load_manifest, validate_manifest
from .spec import BUILTIN_SOURCE_IDS, PLUGIN_DIR_NAME, PLUGIN_STATE_NAME, canonical_source_id

KIND_BUILTIN = "builtin"
KIND_PLUGIN = "plugin"


def data_dir() -> str:
    """数据卷目录：容器 /data（SOURCES_DATA_DIR），宿主仓库 sources-data/。"""
    env = (os.environ.get("SOURCES_DATA_DIR") or "").strip()
    if env:
        return env
    home = (os.environ.get("FNMUSIC_HOME") or "").strip()
    if home:
        return os.path.join(home, "sources-data")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "sources-data")


def plugin_root(root: str | None = None) -> str:
    return os.path.join(root or data_dir(), PLUGIN_DIR_NAME)


def plugin_dir(source_id: str, root: str | None = None) -> str:
    return os.path.join(plugin_root(root), source_id)


def plugin_state_dir(source_id: str, root: str | None = None) -> str:
    return os.path.join(root or data_dir(), PLUGIN_STATE_NAME, source_id)


@dataclass
class SourceEntry:
    id: str
    kind: str
    manifest: Manifest | None = None
    path: str = ""
    installed_at: str = ""
    error: str = ""            # 非空 = 安装损坏或清单不合规：仍列出，便于卸载/重装
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def builtin(self) -> bool:
        return self.kind == KIND_BUILTIN

    @property
    def selectable(self) -> bool:
        """可被选为主音源：清单合规且具备 search + stream。"""
        return not self.error and self.manifest is not None and self.manifest.selectable

    def describe(self) -> dict[str, Any]:
        """管理页接口与 sourcectl list 共用的外部描述。"""
        manifest = self.manifest
        return {
            "id": self.id,
            "kind": self.kind,
            "builtin": self.builtin,
            "name": manifest.name if manifest else self.id,
            "version": manifest.version if manifest else "",
            "description": manifest.description if manifest else "",
            "capabilities": list(manifest.capabilities) if manifest else [],
            "qualities": [
                {"quality": quality, "storable": storable}
                for quality, storable in (manifest.qualities.items() if manifest else {})
            ],
            "streamModes": list(manifest.stream_modes) if manifest else [],
            "pagination": manifest.pagination if manifest else False,
            "selectable": self.selectable,
            "settings": list(manifest.settings) if manifest else [],
            "account": {key: list(value) for key, value in (manifest.account.items() if manifest else {})},
            "path": self.path,
            "installedAt": self.installed_at,
            "error": self.error,
            **self.extra,
        }


class SourceRegistry:
    """内置清单 + 安装位置扫描。只读；安装/卸载见 proxy/source_plugins.py。"""

    def __init__(self, *, data_root: str | None = None) -> None:
        self.data_root = data_root or data_dir()
        self._lock = threading.Lock()
        self._entries: dict[str, SourceEntry] = {}
        self._signature: tuple[Any, ...] | None = None

    @property
    def plugin_root(self) -> str:
        return plugin_root(self.data_root)

    def _builtins(self) -> dict[str, SourceEntry]:
        from .builtin import builtin_manifests  # 延迟导入：适配器经宿主注册，避免循环依赖
        return {source_id: SourceEntry(id=source_id, kind=KIND_BUILTIN, manifest=manifest)
                for source_id, manifest in builtin_manifests().items()}

    def _scan_signature(self) -> tuple[Any, ...]:
        root = self.plugin_root
        try:
            rows = []
            with os.scandir(root) as iterator:
                for entry in iterator:
                    if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False):
                        stat = entry.stat(follow_symlinks=False)
                        manifest_path = os.path.join(entry.path, MANIFEST_FILE)
                        try:
                            manifest_stat = os.stat(manifest_path)
                            rows.append((entry.name, stat.st_mtime_ns, manifest_stat.st_mtime_ns,
                                         manifest_stat.st_size))
                        except OSError:
                            rows.append((entry.name, stat.st_mtime_ns, 0, 0))
            return (root, tuple(sorted(rows)))
        except OSError:
            return (root, ())

    def reload(self, *, force: bool = False) -> dict[str, SourceEntry]:
        """重新扫描安装位置并返回 id → 条目（按 id 排序）。"""
        with self._lock:
            signature = self._scan_signature()
            if not force and signature == self._signature and self._entries:
                return self._entries
            entries = self._builtins()
            for name, _, _, _ in signature[1]:
                entries.setdefault(name, self._load_plugin(name))
            self._signature = signature
            self._entries = dict(sorted(entries.items()))
            return self._entries

    def _load_plugin(self, name: str) -> SourceEntry:
        path = os.path.join(self.plugin_root, name)
        source_id = canonical_source_id(name) or name
        entry = SourceEntry(id=source_id, kind=KIND_PLUGIN, path=path)
        if source_id in BUILTIN_SOURCE_IDS or source_id in self._builtins():
            entry.error = f"id {source_id!r} 与内置音源重名，不可用，请卸载"
            return entry
        try:
            entry.manifest = load_manifest(os.path.join(path, MANIFEST_FILE))
        except ManifestError as exc:
            entry.error = str(exc)
            return entry
        except Exception as exc:  # noqa: BLE001 - 损坏插件不得拖垮注册表
            entry.error = f"清单无法加载：{type(exc).__name__}"
            return entry
        if entry.manifest.id != source_id:
            entry.error = f"清单 id {entry.manifest.id!r} 与目录名 {name!r} 不一致"
            entry.manifest = None
            return entry
        entry.installed_at = _read_installed_at(path)
        return entry

    def entries(self) -> dict[str, SourceEntry]:
        return self.reload()

    def get(self, source_id: str) -> SourceEntry | None:
        return self.entries().get(canonical_source_id(source_id))

    def revision(self) -> str:
        """清单内容指纹：任一音源的增删、版本或合规状态变化都会改变。"""
        digest = hashlib.sha1()
        for source_id, entry in self.entries().items():
            digest.update(json.dumps([
                source_id, entry.kind, entry.error, entry.installed_at,
                entry.manifest.raw if entry.manifest else None,
            ], sort_keys=True, ensure_ascii=False).encode("utf-8"))
            digest.update(b"\n")
        return digest.hexdigest()[:16]


def _read_installed_at(path: str) -> str:
    try:
        with open(os.path.join(path, ".installed"), encoding="utf-8") as handle:
            rows = json.loads(handle.read())
        value = rows.get("installed_at") if isinstance(rows, dict) else None
        return str(value) if value else ""
    except (OSError, ValueError):
        return ""


__all__ = [
    "KIND_BUILTIN", "KIND_PLUGIN", "Manifest", "SourceEntry", "SourceRegistry",
    "ManifestError", "data_dir", "plugin_dir", "plugin_root", "plugin_state_dir",
    "validate_manifest",
]
