#!/usr/bin/env python3
"""音乐源规范 v1 一致性检查：对任意一个运行中的 /source/v1 端点执行。

单文件、仅标准库（Python >= 3.10），不依赖宿主仓库——第三方音乐源作者可以直接
把它拷到自己的仓库里做自测，宿主的安装命令也用它做冒烟检查。

用法：
    python3 check_source_contract.py --base-url http://127.0.0.1:8776 [--query 关键词]
                                      [--manifest path/to/manifest.json] [--json]
                                      [--skip-stream] [--probe-audio]

退出码：0 全部通过；1 存在失败项；2 无法连接或清单不合规。
按规范 docs/MUSIC_SOURCE_SPEC.md 检查，只读，不修改任何东西。
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

SPEC_VERSION = 1
PREFIX = "/source/v1"
CAPABILITIES = ("search", "track", "stream", "lyric", "catalog", "playlist_search",
                "recommend", "account", "platforms", "script_sources")
MAIN_CAPABILITIES = ("search", "stream")  # 可被选为主音源的最低要求；track 可选
ERROR_CODES = ("invalid_request", "unsupported", "not_found", "no_permission",
               "quality_unavailable", "rate_limited", "upstream_unavailable")
QUALITY_LEVELS = ("standard", "higher", "exhigh", "lossless", "hires", "jymaster", "sky")
STREAM_KINDS = ("url", "relay")
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$")
RESERVED = ("musicdl", "netease", "musicbox", "lxmusic", "lx", "official", "local", "builtin",
            "plugin", "all", "none", "auto", "source", "host", "system")
# 取流在这些错误码下属于「合理不可用」而非违约：账号/权益/档位取决于上游与登录状态
ACCEPTABLE_STREAM_CODES = ("no_permission", "quality_unavailable", "not_found", "rate_limited")
# 媒体探活只取有界前缀（≤ 64 KiB、≤ 5 s），遵循宿主对第三方源的验证约定
PROBE_BYTES = 65536
TIMEOUT_S = 20.0


class Row:
    def __init__(self, name: str, ok: bool, detail: str = "", *, skipped: bool = False) -> None:
        self.name = name
        self.ok = ok
        self.detail = detail
        self.skipped = skipped


class Check:
    def __init__(self, base_url: str, *, query: str, probe_audio: bool, skip_stream: bool) -> None:
        self.base_url = base_url.rstrip("/")
        self.query = query
        self.probe_audio = probe_audio
        self.skip_stream = skip_stream
        self.rows: list[Row] = []

    def request(self, method: str, path: str, body: dict | None = None, *,
                headers: dict | None = None, timeout: float = TIMEOUT_S) -> tuple[int, object, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base_url + path if path.startswith("/") else path, data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 仅 loopback
                raw = resp.read()
                return resp.status, _json(raw), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, _json(raw), dict(exc.headers)

    def add(self, name: str, ok: bool, detail: str = "", *, skipped: bool = False) -> bool:
        self.rows.append(Row(name, ok, detail, skipped=skipped))
        return ok

    # ---- 1. 清单 ---------------------------------------------------------
    def check_manifest(self, expect_manifest: str | None) -> dict | None:
        try:
            status, payload, _ = self.request("GET", f"{PREFIX}/manifest", timeout=5.0)
        except (urllib.error.URLError, OSError, socket.timeout) as exc:
            self.add("connect", False, f"无法连接 {self.base_url}：{type(exc).__name__}")
            return None
        if status != 200 or not isinstance(payload, dict):
            self.add("manifest", False, f"GET /source/v1/manifest 返回 HTTP {status}")
            return None
        errors = _manifest_errors(payload)
        if errors:
            self.add("manifest", False, "；".join(errors))
            return None
        if expect_manifest:
            try:
                with open(expect_manifest, encoding="utf-8") as handle:
                    local = json.load(handle)
                if local.get("id") != payload.get("id"):
                    self.add("manifest.id", False, f"运行中 id={payload.get('id')!r} 与本地清单不一致")
            except (OSError, ValueError) as exc:
                self.add("manifest.id", False, f"本地清单无法读取：{exc}")
        self.add("manifest", True, f"{payload['id']} v{payload.get('version')} 能力={','.join(payload['capabilities'])}")
        return payload

    # ---- 2. 健康 ---------------------------------------------------------
    def check_health(self) -> None:
        try:
            status, payload, _ = self.request("GET", f"{PREFIX}/health", timeout=5.0)
        except (urllib.error.URLError, OSError, socket.timeout) as exc:
            self.add("health", False, f"请求失败：{type(exc).__name__}")
            return
        if status != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
            self.add("health", False, f"/source/v1/health 未就绪（HTTP {status}，body={str(payload)[:120]}）")
        else:
            self.add("health", True)

    # ---- 3. 信封 ---------------------------------------------------------
    def check_envelopes(self, manifest: dict) -> None:
        for capability in manifest["capabilities"]:
            status, payload, _ = self.request("POST", f"{PREFIX}/{capability}", {})
            ok = isinstance(payload, dict) and isinstance(payload.get("ok"), bool)
            if ok and payload["ok"] is False:
                error = payload.get("error")
                ok = isinstance(error, dict) and error.get("code") in ERROR_CODES
                detail = f"HTTP {status} code={error.get('code') if isinstance(error, dict) else '?'}"
            else:
                detail = f"HTTP {status}"
            self.add(f"envelope.{capability}", ok, detail)

    # ---- 4-7. 数据链 -------------------------------------------------------
    def check_search(self, manifest: dict) -> list[dict]:
        if "search" not in manifest["capabilities"]:
            self.add("search", True, "未声明，跳过", skipped=True)
            return []
        status, payload, _ = self.request("POST", f"{PREFIX}/search",
                                          {"query": self.query, "limit": 5, "offset": 0, "page": 1})
        if status != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
            code = _error_code(payload)
            self.add("search", False, f"HTTP {status} code={code or '?'}（应为 ok:true）")
            return []
        items = payload.get("items")
        if not isinstance(items, list):
            self.add("search", False, "items 必须是数组")
            return []
        bad_ids = {str(item.get("id")) for item in items
                   if not isinstance(item, dict) or not str(item.get("id") or "") or ":" in str(item.get("id"))
                   or not str(item.get("title") or "")}
        self.add("search", not bad_ids, f"{len(items)} 条" + (f"；不合规 id：{sorted(bad_ids)[:3]}" if bad_ids else ""))
        return [item for item in items if isinstance(item, dict) and str(item.get("id")) not in bad_ids]

    def check_track(self, manifest: dict, item: dict) -> None:
        if "track" not in manifest["capabilities"]:
            self.add("track", True, "未声明，跳过", skipped=True)
            return
        if not item:
            self.add("track", True, "无样本曲目，跳过", skipped=True)
            return
        status, payload, _ = self.request("POST", f"{PREFIX}/track", {"track": item})
        track = payload.get("track") if isinstance(payload, dict) else None
        ok = status == 200 and isinstance(track, dict) and str(track.get("id")) == str(item.get("id"))
        self.add("track", bool(ok), f"HTTP {status} code={_error_code(payload) or '-'}")

    def check_stream(self, manifest: dict, item: dict) -> list[dict]:
        if "stream" not in manifest["capabilities"]:
            self.add("stream", True, "未声明，跳过", skipped=True)
            return []
        if self.skip_stream:
            self.add("stream", True, "--skip-stream，跳过", skipped=True)
            return []
        if not item:
            self.add("stream", True, "无样本曲目，跳过", skipped=True)
            return []
        locators: list[dict] = []
        unavailable = 0
        for tier in manifest["qualities"]:
            quality = tier["quality"]
            status, payload, _ = self.request("POST", f"{PREFIX}/stream",
                                              {"track": item, "quality": quality, "purpose": "playback"})
            code = _error_code(payload)
            if status != 200 or not isinstance(payload, dict) or payload.get("ok") is not True:
                ok = code in ACCEPTABLE_STREAM_CODES
                unavailable += int(ok)
                self.add(f"stream.{quality}", ok, f"HTTP {status} code={code or '?'}")
                continue
            locator = payload.get("locator")
            errors = _locator_errors(locator)
            if errors:
                self.add(f"stream.{quality}", False, "；".join(errors))
                continue
            self.add(f"stream.{quality}", True, f"kind={locator['kind']} storable={locator['storable']}"
                                                  f" quality={payload.get('quality') or locator.get('quality')}")
            locators.append(locator)
        if locators:
            self.check_download(manifest, item, locators[0])
        return locators

    def check_download(self, manifest: dict, item: dict, locator: dict) -> None:
        """purpose=download 只允许请求清单里的可存档位。"""
        storable = [tier["quality"] for tier in manifest["qualities"] if tier["storable"]]
        if not storable:
            self.add("stream.download", True, "清单无可存档位，跳过", skipped=True)
            return
        status, payload, _ = self.request("POST", f"{PREFIX}/stream",
                                          {"track": item, "quality": storable[0], "purpose": "download"})
        ok = status == 200 and isinstance(payload, dict) and payload.get("ok") is True
        detail = f"quality={storable[0]}"
        if ok:
            got = (payload.get("locator") or {}).get("storable")
            detail += f" storable={got}"
        else:
            detail += f" HTTP {status} code={_error_code(payload) or '?'}"
        self.add("stream.download", bool(ok), detail)

    def check_lyric(self, manifest: dict, item: dict) -> None:
        if "lyric" not in manifest["capabilities"]:
            self.add("lyric", True, "未声明，跳过", skipped=True)
            return
        if not item:
            self.add("lyric", True, "无样本曲目，跳过", skipped=True)
            return
        status, payload, _ = self.request("POST", f"{PREFIX}/lyric", {"track": item})
        ok = (status == 200 and isinstance(payload, dict) and payload.get("ok") is True
              and (payload.get("lyric") is None or isinstance(payload.get("lyric"), str)))
        self.add("lyric", bool(ok), f"HTTP {status} code={_error_code(payload) or '-'}")

    def check_audio(self, locators: list[dict]) -> None:
        if not self.probe_audio:
            self.add("audio", True, "未开启 --probe-audio，跳过", skipped=True)
            return
        if not locators:
            self.add("audio", True, "无可用取流结果，跳过", skipped=True)
            return
        locator = locators[0]
        if locator["kind"] == "relay":
            url = self.base_url + locator["path"]
        elif _same_host(locator["url"], self.base_url):
            url = locator["url"]
        else:
            self.add("audio", True, "直链不在音乐源自身，跳过（不访问外网）", skipped=True)
            return
        try:
            status, _, headers = self.request("GET", url, headers={
                "Range": f"bytes=0-{PROBE_BYTES - 1}", **locator.get("headers", {})}, timeout=5.0)
        except (urllib.error.URLError, OSError, socket.timeout) as exc:
            self.add("audio", False, f"取首字节失败：{type(exc).__name__}")
            return
        self.add("audio", status in (200, 206), f"HTTP {status} content-type={headers.get('Content-Type')}")

    # ---- 总入口 -----------------------------------------------------------
    def run(self, expect_manifest: str | None) -> int:
        manifest = self.check_manifest(expect_manifest)
        if manifest is None:
            return 2
        self.check_health()
        self.check_envelopes(manifest)
        items = self.check_search(manifest)
        item = items[0] if items else {}
        self.check_track(manifest, item)
        locators = self.check_stream(manifest, item)
        self.check_lyric(manifest, item)
        self.check_audio(locators)
        return 0 if all(row.ok for row in self.rows) else 1


def _json(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _error_code(payload: object) -> str:
    error = payload.get("error") if isinstance(payload, dict) else None
    return str(error.get("code") or "") if isinstance(error, dict) else ""


def _same_host(url: str, base_url: str) -> bool:
    return urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(base_url).netloc


def _manifest_errors(manifest: dict) -> list[str]:
    errors: list[str] = []
    if manifest.get("specVersion") != SPEC_VERSION:
        errors.append(f"specVersion 必须为 {SPEC_VERSION}")
    source_id = str(manifest.get("id") or "")
    if not ID_RE.match(source_id):
        errors.append(f"id 不合规：{source_id!r}")
    elif source_id in RESERVED:
        errors.append(f"id {source_id!r} 是内置音源或保留字")
    for key in ("name", "version"):
        if not str(manifest.get(key) or "").strip():
            errors.append(f"缺少 {key}")
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict) or runtime.get("kind") != "python":
        errors.append("runtime.kind 必须为 python")
    elif not ENTRY_RE.match(str(runtime.get("entry") or "")):
        errors.append("runtime.entry 必须形如 包.模块:变量")
    capabilities = manifest.get("capabilities")
    if (not isinstance(capabilities, list) or not capabilities
            or any(item not in CAPABILITIES for item in capabilities)):
        errors.append("capabilities 必须是规范内能力的非空数组")
    else:
        if len(set(capabilities)) != len(capabilities):
            errors.append("capabilities 含重复项")
        if "stream" in capabilities and not all(name in capabilities for name in MAIN_CAPABILITIES):
            errors.append("声明 stream 就必须同时声明 search（主音源最低要求）")
        settings = manifest.get("settings") or []
        if not isinstance(settings, list):
            errors.append("settings 必须是数组")
        else:
            for item in settings:
                if not isinstance(item, dict) or not re.match(r"^PLUGIN_[A-Z0-9_]{2,60}$", str(item.get("key") or "")):
                    errors.append("settings[].key 必须以 PLUGIN_ 开头")
                    break
    if "stream" in (capabilities or []):
        tiers = manifest.get("qualities")
        if not isinstance(tiers, list) or not tiers:
            errors.append("声明 stream 就必须声明 qualities")
        else:
            for tier in tiers:
                if (not isinstance(tier, dict) or tier.get("quality") not in QUALITY_LEVELS
                        or not isinstance(tier.get("storable"), bool)):
                    errors.append(f"qualities 每项必须是 {{quality: 七档之一, storable: true|false}}：{tier}")
                    break
        modes = manifest.get("streamModes")
        if not isinstance(modes, list) or not modes or any(mode not in STREAM_KINDS for mode in modes):
            errors.append("声明 stream 就必须声明非空 streamModes（url / relay）")
    return errors


def _locator_errors(locator: object) -> list[str]:
    if not isinstance(locator, dict):
        return ["locator 必须是对象"]
    errors: list[str] = []
    kind = locator.get("kind")
    if kind not in STREAM_KINDS:
        errors.append("locator.kind 必须是 url 或 relay")
    elif kind == "url" and not re.match(r"^https?://", str(locator.get("url") or "")):
        errors.append("locator.url 必须是 http(s) 直链")
    elif kind == "relay" and not str(locator.get("path") or "").startswith("/"):
        errors.append("locator.path 必须是绝对路径")
    if not isinstance(locator.get("storable"), bool):
        errors.append("locator.storable 必须显式给出 true / false（是否支持储存）")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="音乐源规范 v1 一致性检查")
    parser.add_argument("--base-url", required=True, help="音乐源地址，如 http://127.0.0.1:8776")
    parser.add_argument("--query", default="测试", help="搜索样本词（默认：测试）")
    parser.add_argument("--manifest", help="本地 manifest.json；给出时核对运行中 id 与之一致")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    parser.add_argument("--skip-stream", action="store_true", help="不取流（无需账号的快速检查）")
    parser.add_argument("--probe-audio", action="store_true",
                        help="对音乐源自身的中继/直链取有界前缀验证可读（≤ 64 KiB）")
    args = parser.parse_args(argv)
    check = Check(args.base_url, query=args.query, probe_audio=args.probe_audio,
                  skip_stream=args.skip_stream)
    code = check.run(args.manifest)
    if args.json:
        print(json.dumps({
            "ok": code == 0, "exit": code,
            "rows": [{"name": row.name, "ok": row.ok, "skipped": row.skipped, "detail": row.detail}
                     for row in check.rows],
        }, ensure_ascii=False, indent=2))
    else:
        for row in check.rows:
            mark = "SKIP" if row.skipped else ("PASS" if row.ok else "FAIL")
            print(f"[{mark}] {row.name}" + (f"  {row.detail}" if row.detail else ""))
        failed = [row.name for row in check.rows if not row.ok]
        print(f"=== {len(failed)} 项失败 / {len(check.rows)} 项 ===")
    return code


if __name__ == "__main__":
    sys.exit(main())
