"""manifest.json 校验与加载。

一个目录 = 一个音乐源，manifest.json 是唯一必需文件。校验信息面向插件作者，
逐条指明字段与原因；宿主与安装命令（sourcectl）共用这一份规则。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

try:
    from ..quality_policy import QUALITY_LEVELS
except ImportError:  # 脚本式启动（uvicorn --app-dir proxy，无包上下文）
    from quality_policy import QUALITY_LEVELS  # type: ignore
from .errors import ManifestError
from .spec import (
    BUILTIN_SOURCE_IDS, CAPABILITIES, MAIN_SOURCE_CAPABILITIES, RESERVED_SOURCE_IDS,
    SOURCE_ID_RE, SPEC_VERSION, STREAM_KINDS, TITLE_PREFIX_FORBIDDEN, TITLE_PREFIX_MAX,
    TITLE_PREFIX_RESERVED,
)

MANIFEST_FILE = "manifest.json"
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,31}$")
_ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$")
# 插件设置键：落 .env，统一 PLUGIN_ 前缀，避免与宿主及彼此的键冲突
_SETTING_KEY_RE = re.compile(r"^PLUGIN_[A-Z0-9_]{2,60}$")
SETTING_KINDS = ("bool", "int", "float", "str", "enum", "csv", "secret")
RUNTIME_KINDS = ("python", "builtin")


def _obj(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ManifestError(f"{where} 必须是对象")
    return value


def _str_list(value: object, where: str, *, allowed: tuple[str, ...] | None = None) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ManifestError(f"{where} 必须是非空字符串数组")
    if allowed is not None:
        unknown = [item for item in value if item not in allowed]
        if unknown:
            raise ManifestError(f"{where} 含未知取值 {unknown}，允许：{', '.join(allowed)}")
    if len(set(value)) != len(value):
        raise ManifestError(f"{where} 含重复项")
    return tuple(value)


def _text(data: Mapping[str, Any], key: str, *, required: bool, max_len: int) -> str:
    value = data.get(key)
    if value is None or value == "":
        if required:
            raise ManifestError(f"缺少必填字段 {key}")
        return ""
    if not isinstance(value, str):
        raise ManifestError(f"{key} 必须是字符串")
    value = value.strip()
    if required and not value:
        raise ManifestError(f"{key} 不能为空")
    if len(value) > max_len:
        raise ManifestError(f"{key} 超长（最多 {max_len} 字符）")
    return value


def _validate_settings(raw: object) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ManifestError("settings 必须是数组")
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        where = f"settings[{index}]"
        entry = _obj(item, where)
        key = _text(entry, "key", required=True, max_len=64)
        if not _SETTING_KEY_RE.match(key):
            raise ManifestError(f"{where}.key 必须形如 PLUGIN_<大写名>…（收到 {key!r}）")
        if key in seen:
            raise ManifestError(f"{where}.key 重复：{key}")
        seen.add(key)
        kind = _text(entry, "kind", required=True, max_len=16)
        if kind not in SETTING_KINDS:
            raise ManifestError(f"{where}.kind 必须是 {', '.join(SETTING_KINDS)} 之一")
        cleaned: dict[str, Any] = {
            "key": key, "kind": kind,
            "default": str(entry.get("default", "")),
            "label": _text(entry, "label", required=True, max_len=80),
        }
        if kind == "enum":
            cleaned["values"] = list(_str_list(entry.get("values"), f"{where}.values"))
            if cleaned["default"] not in cleaned["values"]:
                raise ManifestError(f"{where}.default 必须是 values 之一")
        for name in ("min", "max", "step"):
            if name in entry:
                if isinstance(entry[name], bool) or not isinstance(entry[name], (int, float)):
                    raise ManifestError(f"{where}.{name} 必须是数字")
                cleaned[name] = entry[name]
        reload = _text(entry, "reload", required=False, max_len=16) or "process"
        if reload not in ("hot", "process"):
            raise ManifestError(f"{where}.reload 必须是 hot 或 process")
        cleaned["reload"] = reload
        if entry.get("help"):
            cleaned["help"] = _text(entry, "help", required=False, max_len=400)
        result.append(cleaned)
    return tuple(result)


def _validate_title_prefix(raw: Mapping[str, Any]) -> str:
    """来源标记文字：可选；去掉首尾空白后 1-16 个字符，不含方括号与控制字符。"""
    value = _text(raw, "titlePrefix", required=False, max_len=TITLE_PREFIX_MAX)
    if not value:
        return ""
    if TITLE_PREFIX_FORBIDDEN.search(value):
        raise ManifestError("titlePrefix 不能包含方括号或控制字符（宿主会自己补成 [文字]）")
    if value.lower() in TITLE_PREFIX_RESERVED:
        raise ManifestError(
            f"titlePrefix 不能与内置标记相同（{', '.join(sorted(TITLE_PREFIX_RESERVED))}）：{value!r}")
    return value


@dataclass
class Manifest:
    spec_version: int
    id: str
    name: str
    version: str
    runtime_kind: str
    entry: str
    capabilities: tuple[str, ...]
    qualities: dict[str, bool]          # 档位 → 是否支持储存
    stream_modes: tuple[str, ...]
    pagination: bool
    description: str = ""
    author: str = ""
    homepage: str = ""
    license: str = ""
    settings: tuple[dict[str, Any], ...] = ()
    account: dict[str, tuple[str, ...]] = field(default_factory=dict)
    title_prefix: str = ""            # 清单 titlePrefix：搜索结果的来源标记文字，未声明为空
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def selectable(self) -> bool:
        """具备被选为主音源的最低要求（search + stream）。"""
        return all(name in self.capabilities for name in MAIN_SOURCE_CAPABILITIES)

    @property
    def title_tag(self) -> str:
        """搜索结果标题前的完整来源标记（如 "[QQ] "）；未声明 titlePrefix 时为空串。"""
        return f"[{self.title_prefix}] " if self.title_prefix else ""

    def has(self, capability: str, op: str | None = None) -> bool:
        """是否声明了该能力；带 op 时由后端自行判断是否实现（清单不枚举 op）。"""
        return capability in self.capabilities

    def storable(self, quality: str) -> bool:
        return self.qualities.get(quality, False) is True

    @property
    def storable_qualities(self) -> tuple[str, ...]:
        return tuple(q for q in QUALITY_LEVELS if self.qualities.get(q) is True)

    def to_json(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.raw, ensure_ascii=False))


def validate_manifest(data: object, *, builtin: bool = False) -> Manifest:
    """校验 manifest 数据。builtin=True 用于内置音源（允许保留 id 与 runtime.kind=builtin）。"""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as exc:
            raise ManifestError(f"manifest.json 不是合法 JSON：{exc}") from exc
    raw = _obj(data, "manifest")
    errors: list[str] = []

    def checked(compute: Any, fallback: Any) -> Any:
        try:
            return compute()
        except ManifestError as exc:
            errors.append(str(exc))
            return fallback

    spec_version = raw.get("specVersion")
    if spec_version != SPEC_VERSION:
        errors.append(f"specVersion 必须是 {SPEC_VERSION}（收到 {spec_version!r}）")

    source_id = checked(lambda: _text(raw, "id", required=True, max_len=32), "")
    if source_id and not SOURCE_ID_RE.match(source_id):
        errors.append(f"id 必须匹配 {SOURCE_ID_RE.pattern}（小写字母开头，2-32 位）")
    if source_id in RESERVED_SOURCE_IDS and not (builtin and source_id in BUILTIN_SOURCE_IDS):
        errors.append(f"id {source_id!r} 是内置音源或宿主保留字，第三方音乐源不得使用")

    runtime = checked(lambda: _obj(raw.get("runtime"), "runtime"), {})
    kind = checked(lambda: _text(runtime, "kind", required=True, max_len=16), "")
    entry = checked(lambda: _text(runtime, "entry", required=True, max_len=120), "")
    if kind and kind not in RUNTIME_KINDS:
        errors.append(f"runtime.kind 必须是 {', '.join(RUNTIME_KINDS)} 之一")
    if kind == "builtin" and not builtin:
        errors.append("runtime.kind=builtin 仅限宿主内置音源，第三方音乐源请用 python")
    if entry and not _ENTRY_RE.match(entry):
        errors.append("runtime.entry 必须形如 包.模块:变量（如 my_source.app:app）")

    capabilities = checked(lambda: _str_list(raw.get("capabilities"), "capabilities", allowed=CAPABILITIES), ())
    has_stream = "stream" in capabilities
    if has_stream and "search" not in capabilities:
        errors.append("声明了 stream 就必须同时声明 search（主音源最低要求）")

    qualities: dict[str, bool] = {}
    tiers = raw.get("qualities")
    if tiers is None:
        if has_stream:
            errors.append("声明了 stream 能力就必须声明 qualities（每档写明 storable）")
    elif not isinstance(tiers, list):
        errors.append("qualities 必须是数组")
    else:
        for index, tier in enumerate(tiers):
            where = f"qualities[{index}]"
            try:
                item = _obj(tier, where)
                quality = _text(item, "quality", required=True, max_len=16)
                if quality not in QUALITY_LEVELS:
                    raise ManifestError(f"{where}.quality 必须是七档之一：{', '.join(QUALITY_LEVELS)}")
                if quality in qualities:
                    raise ManifestError(f"{where}.quality 重复：{quality}")
                storable = item.get("storable")
                if not isinstance(storable, bool):
                    raise ManifestError(f"{where}.storable 必须显式写 true 或 false（是否支持储存）")
                qualities[quality] = storable
            except ManifestError as exc:
                errors.append(str(exc))
        if has_stream and not qualities:
            errors.append("qualities 不能为空")

    # 未声明 stream 的音源不关心交付模型；此时忽略空的 streamModes
    modes = checked(lambda: _str_list(raw.get("streamModes"), "streamModes", allowed=STREAM_KINDS)
                    if has_stream or raw.get("streamModes") else (), ())
    if has_stream and not modes:
        errors.append("声明了 stream 能力就必须声明非空 streamModes（url=直链，relay=中继）")

    settings = checked(lambda: _validate_settings(raw.get("settings")), ())
    account: dict[str, tuple[str, ...]] = {}
    if raw.get("account") is not None:
        def _account() -> dict[str, tuple[str, ...]]:
            data = _obj(raw.get("account"), "account")
            return {name: _str_list(data[name], f"account.{name}") for name in ("methods", "qrTypes") if data.get(name)}
        account = checked(_account, {})
    # 必须在汇总错误并抛出的那一行之前校验：之后的 checked() 捕获的错误不会被抛出
    title_prefix = checked(lambda: _validate_title_prefix(raw), "")
    version = checked(lambda: _validate_version(raw), "0.0.0")

    if errors:
        raise ManifestError("；".join(errors))

    return Manifest(
        spec_version=SPEC_VERSION,
        id=source_id,
        name=_text(raw, "name", required=True, max_len=40),
        version=version,
        runtime_kind=kind,
        entry=entry,
        capabilities=capabilities,
        qualities=qualities,
        stream_modes=modes,
        pagination=raw.get("pagination") is True,
        description=_text(raw, "description", required=False, max_len=400),
        author=_text(raw, "author", required=False, max_len=80),
        homepage=_text(raw, "homepage", required=False, max_len=200),
        license=_text(raw, "license", required=False, max_len=40),
        settings=settings,
        account=account,
        title_prefix=title_prefix,
        raw=dict(raw),
    )


def _validate_version(raw: Mapping[str, Any]) -> str:
    version = _text(raw, "version", required=True, max_len=32)
    if not _VERSION_RE.match(version):
        raise ManifestError(f"version 格式不合法：{version!r}")
    return version


def load_manifest(path: str | Path) -> Manifest:
    file = Path(path)
    try:
        text = file.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ManifestError(f"缺少 {MANIFEST_FILE}：{file}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"manifest.json 无法读取：{exc}") from exc
    return validate_manifest(text)


def dump_manifest(manifest: Manifest) -> str:
    """清单的规范化 JSON（冒烟检查 / 文档用）。"""
    return json.dumps(manifest.raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
