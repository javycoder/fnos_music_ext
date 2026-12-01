#!/usr/bin/env python3
"""docker save 归档重排 + xz 压缩（预构建 FPK 的镜像归档瘦身）。

``docker save`` 的输出形态随 Docker 存储类型变化：containerd 存储导出的层 blob
已是 gzip（外层再 gzip 几乎压不动），经典存储导出的是未压缩 tar。本脚本把两者
统一重排成"只含 docker 格式"的归档：

    manifest.json                  第一个成员：Config / RepoTags / Layers
    blobs/sha256/<config sha256>   镜像 config JSON（字节与原归档一致）
    blobs/sha256/<diff_id> ...     每层未压缩 tar，文件名即 config.rootfs.diff_ids[i]

不再携带 OCI index.json / oci-layout；随后整体 xz 压缩。每层写入前校验
sha256(未压缩内容) == diff_ids[i]，任何不符即失败，不产出可安装的坏归档。

用法:
    image_archive.py build --image fnmusic-sources:latest --arch amd64 \
        --out <bundle>/fnmusic-sources-image.tar.xz [--xz-level 6] \
        [--manifest-out <bundle>/manifest.json --app-version V --source-commit C \
         --dockerfile-sha S]
    image_archive.py normalize --save <docker save 的 tar> --out <未压缩 tar>
        （调试/测试用：只做重排，不压缩）

Exit codes: 0 = 成功；2 = 归档不可用（docker save 失败、形态不符、diff_id 不符）。
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import hashlib
import json
import lzma
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import BinaryIO, Callable

ARCHIVE_NAME = "fnmusic-sources-image.tar.xz"
DEFAULT_XZ_LEVEL = 6
GZIP_MAGIC = b"\x1f\x8b"
XZ_MAGIC = b"\xfd7zXZ\x00"
_CHUNK = 4 * 1024 * 1024


class ArchiveError(Exception):
    """归档不可用；调用方决定是否回退。"""


def info(msg: str) -> None:
    print(f"[image-archive] {msg}", flush=True)


class _Prefixed:
    """把已经读出的头部字节接回后续读取（嗅探魔数后不丢数据）。"""

    def __init__(self, handle: BinaryIO, head: bytes) -> None:
        self._handle = handle
        self._head = head

    def read(self, size: int = -1) -> bytes:
        if not self._head:
            return self._handle.read(size)
        if size is None or size < 0:
            data, self._head = self._head, b""
            return data + self._handle.read()
        data, self._head = self._head[:size], self._head[size:]
        rest = self._handle.read(size - len(data))
        return data + rest


def _open_layer(handle: BinaryIO) -> tuple[BinaryIO, bool]:
    """按魔数识别层 blob：gzip 则解压，否则原样透传。返回 (读取端, 是否 gzip)。"""
    head = handle.read(2)
    prefixed = _Prefixed(handle, head)
    if head == GZIP_MAGIC:
        return gzip.GzipFile(fileobj=prefixed, mode="rb"), True
    return prefixed, False


def _measure(reader: BinaryIO) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = reader.read(_CHUNK)
        if not chunk:
            break
        digest.update(chunk)
        total += len(chunk)
    return total, "sha256:" + digest.hexdigest()


def _read_single_image(tar: tarfile.TarFile) -> tuple[dict, bytes, list]:
    member = tar.extractfile("manifest.json")
    if member is None:
        raise ArchiveError("docker save 归档缺少 manifest.json")
    saved = json.load(member)
    if not isinstance(saved, list) or len(saved) != 1:
        raise ArchiveError(f"docker save 归档应恰好含一个镜像条目: {saved!r}")
    entry = saved[0]
    config_path = entry.get("Config") or ""
    layers = entry.get("Layers")
    if not config_path:
        raise ArchiveError(f"归档 manifest.json 缺少 Config: {entry!r}")
    if not isinstance(layers, list) or not layers:
        raise ArchiveError(f"归档 manifest.json 缺少 Layers: {entry!r}")
    for layer in layers:
        if not isinstance(layer, str) or not layer.startswith("blobs/sha256/"):
            raise ArchiveError(f"不支持的层布局（仅支持 blobs/sha256）: {layer!r}")
    config_member = tar.extractfile(config_path)
    if config_member is None:
        raise ArchiveError(f"归档缺少 config blob: {config_path}")
    return entry, config_member.read(), layers


def _add_bytes(out: tarfile.TarFile, name: str, payload: bytes) -> None:
    import io

    member = tarfile.TarInfo(name)
    member.size = len(payload)
    member.mode = 0o644
    member.mtime = 0
    out.addfile(member, io.BytesIO(payload))


def normalize(save_path: Path, sink: BinaryIO, *, tag: str) -> dict:
    """把 docker save 归档重排后写入 ``sink``（已打开的二进制写端）。

    返回镜像身份：image_id（config 摘要）、diff_ids、os/arch。成员顺序固定为
    manifest.json → config → 各层，兼容按流顺序先读清单再找层的加载器。
    """
    with tarfile.open(save_path, "r:") as tar:
        entry, config_bytes, layers = _read_single_image(tar)
        config = json.loads(config_bytes)
        diff_ids = (config.get("rootfs") or {}).get("diff_ids")
        if not isinstance(diff_ids, list) or not diff_ids:
            raise ArchiveError(f"镜像 config 缺少 rootfs.diff_ids: {config.get('rootfs')!r}")
        if len(diff_ids) != len(layers):
            raise ArchiveError(
                f"层数不符：manifest.json {len(layers)} 层，config.diff_ids {len(diff_ids)} 层")
        config_sha = hashlib.sha256(config_bytes).hexdigest()
        image_id = "sha256:" + config_sha
        repo_tags = [tag] if tag else [str(t) for t in (entry.get("RepoTags") or []) if t]
        manifest = [{
            "Config": f"blobs/sha256/{config_sha}",
            "RepoTags": repo_tags,
            "Layers": [f"blobs/sha256/{diff.split(':', 1)[-1]}" for diff in diff_ids],
        }]
        out = tarfile.open(fileobj=sink, mode="w|", format=tarfile.GNU_FORMAT)
        try:
            _add_bytes(out, "manifest.json", json.dumps(manifest).encode("utf-8"))
            _add_bytes(out, manifest[0]["Config"], config_bytes)
            plain_total = 0
            stored_total = 0
            for index, (layer_path, diff_id) in enumerate(zip(layers, diff_ids), start=1):
                stored_member = tar.getmember(layer_path)
                probe = tar.extractfile(layer_path)
                assert probe is not None
                _, was_gzip = _open_layer(probe)

                def reopen(path: str = layer_path) -> BinaryIO:
                    handle = tar.extractfile(path)
                    assert handle is not None
                    return _open_layer(handle)[0]

                size, digest = _measure(reopen())
                if digest != diff_id:
                    raise ArchiveError(
                        f"第 {index}/{len(layers)} 层 sha256 与 config.rootfs.diff_ids 不符"
                        f"（实际 {digest}，期望 {diff_id}）")
                member = tarfile.TarInfo(manifest[0]["Layers"][index - 1])
                member.size = size
                member.mode = 0o644
                member.mtime = 0
                out.addfile(member, reopen())
                plain_total += size
                stored_total += stored_member.size
                info(f"层 {index}/{len(layers)}: {'gzip→tar' if was_gzip else 'tar'}"
                     f" 存储 {stored_member.size / 1048576:.1f}MB → 未压缩 {size / 1048576:.1f}MB，"
                     f"diff_id 一致")
        finally:
            out.close()
    info(f"层内容合计：存储 {stored_total / 1048576:.1f}MB，未压缩 {plain_total / 1048576:.1f}MB")
    return {
        "image_id": image_id,
        "diff_ids": list(diff_ids),
        "os": config.get("os"),
        "arch": config.get("architecture"),
        "layers": list(diff_ids),
    }


def read_identity(archive: Path) -> dict:
    """从已压缩归档的前两个成员读取身份（manifest.json 与 config），不解压各层。"""
    with tarfile.open(archive, "r:xz") as tar:
        member = tar.extractfile("manifest.json")
        if member is None:
            raise ArchiveError("归档第一个成员不是 manifest.json")
        saved = json.load(member)
        if not (isinstance(saved, list) and len(saved) == 1 and saved[0].get("Config")):
            raise ArchiveError(f"归档 manifest.json 应恰好含一个镜像条目: {saved!r}")
        config_bytes = tar.extractfile(saved[0]["Config"]).read()
    config = json.loads(config_bytes)
    return {
        "image_id": "sha256:" + hashlib.sha256(config_bytes).hexdigest(),
        "diff_ids": list((config.get("rootfs") or {}).get("diff_ids") or []),
        "os": config.get("os"),
        "arch": config.get("architecture"),
        "repo_tags": list(saved[0].get("RepoTags") or []),
        "layers": list(saved[0].get("Layers") or []),
    }


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _last_line(text: str) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return lines[-1] if lines else ""


def build(args: argparse.Namespace) -> int:
    docker = shlex.split(args.docker_cmd)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    save = out.parent / f".save-{os.getpid()}.tar"
    partial = out.parent / f".{out.name}.partial-{os.getpid()}"
    level = args.xz_level
    xz = shutil.which("xz")
    try:
        info(f"docker save {args.image} → 临时归档 ...")
        result = subprocess.run(docker + ["save", "-o", str(save), args.image],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if result.returncode != 0 or not save.is_file():
            raise ArchiveError(f"docker save 失败: {_last_line(result.stdout) or result.returncode}")
        info(f"重排层并压缩（{'xz -' + str(level) + ' -T0' if xz else 'Python lzma 单线程'}）...")
        if xz:
            with partial.open("wb") as target:
                compressor = subprocess.Popen(
                    [xz, "-c", f"-{level}", "-T0"], stdin=subprocess.PIPE,
                    stdout=target, stderr=subprocess.PIPE)
                assert compressor.stdin is not None
                try:
                    identity = normalize(save, compressor.stdin, tag=args.tag or args.image)
                finally:
                    compressor.stdin.close()
                stderr = compressor.stderr.read().decode(errors="replace") if compressor.stderr else ""
                if compressor.wait() != 0:
                    raise ArchiveError(f"xz 压缩失败 (rc={compressor.returncode}): {_last_line(stderr)}")
        else:
            with lzma.LZMAFile(partial, "wb", format=lzma.FORMAT_XZ, preset=level) as sink:
                identity = normalize(save, sink, tag=args.tag or args.image)
        if identity["arch"] != args.arch:
            raise ArchiveError(f"镜像架构 {identity['arch']!r} 与目标 {args.arch!r} 不符")
        verify = read_identity(partial)
        if verify["image_id"] != identity["image_id"] or verify["diff_ids"] != identity["diff_ids"]:
            raise ArchiveError("重排后的归档身份与 docker save 原始归档不一致")
        if verify["layers"] != [f"blobs/sha256/{diff.split(':', 1)[-1]}" for diff in identity["diff_ids"]]:
            raise ArchiveError("重排后的归档层清单与 diff_ids 不一致")
        with partial.open("rb") as handle:
            if handle.read(6) != XZ_MAGIC:
                raise ArchiveError("输出不是 xz 流")
        os.replace(partial, out)
    except ArchiveError as exc:
        print(f"[image-archive] 归档构建失败: {exc}", file=sys.stderr)
        return 2
    finally:
        for stale in (save, partial):
            try:
                stale.unlink()
            except OSError:
                pass
    archive_sha = _sha256_of(out)
    archive_bytes = out.stat().st_size
    identity["archive_sha256"] = archive_sha
    identity["archive_bytes"] = archive_bytes
    if getattr(args, "manifest_out", None):
        manifest = {
            "schema": 1,
            "app": "fnmusic-ext",
            "created": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "arch": args.arch,
            "platform": f"linux/{args.arch}",
            "image_tag": args.tag or args.image,
            "image_id": identity["image_id"],
            "rootfs_diff_ids": identity["diff_ids"],
            "archive": ARCHIVE_NAME,
            "archive_sha256": archive_sha,
            "archive_bytes": archive_bytes,
            "dockerfile_sha256": args.dockerfile_sha,
            "app_version": args.app_version,
            "source_commit": args.source_commit,
        }
        Path(args.manifest_out).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    info(f"镜像身份: {identity['image_id']} ({len(identity['diff_ids'])} 层, {identity['arch']}),"
         f" 归档 {archive_bytes / 1048576:.1f}MB → {out.name}")
    return 0


def normalize_command(args: argparse.Namespace) -> int:
    try:
        with Path(args.out).open("wb") as target:
            normalize(Path(args.save), target, tag=args.tag or "")
    except ArchiveError as exc:
        print(f"[image-archive] 重排失败: {exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fnmusic-ext 应用镜像归档重排与压缩")
    sub = parser.add_subparsers(dest="command", required=True)
    build_parser = sub.add_parser("build", help="docker save → 重排 → xz")
    build_parser.add_argument("--image", required=True, help="要导出的本地镜像引用")
    build_parser.add_argument("--tag", help="写入归档的 RepoTags（默认同 --image）")
    build_parser.add_argument("--arch", required=True, choices=("amd64", "arm64"))
    build_parser.add_argument("--out", required=True, help=f"输出归档路径（文件名 {ARCHIVE_NAME}）")
    build_parser.add_argument("--xz-level", type=int, default=DEFAULT_XZ_LEVEL,
                              help=f"xz 压缩等级（默认 {DEFAULT_XZ_LEVEL}）")
    build_parser.add_argument("--docker-cmd", default=os.environ.get("FNMUSIC_DOCKER_CMD", "docker"))
    build_parser.add_argument("--manifest-out", help="同时写出安装端清单 manifest.json")
    build_parser.add_argument("--app-version", default="")
    build_parser.add_argument("--source-commit", default="")
    build_parser.add_argument("--dockerfile-sha", default="")
    norm_parser = sub.add_parser("normalize", help="只重排为未压缩 tar（调试/测试）")
    norm_parser.add_argument("--save", required=True, help="docker save 输出的 tar")
    norm_parser.add_argument("--out", required=True, help="输出的未压缩 tar")
    norm_parser.add_argument("--tag", default="")
    args = parser.parse_args(argv)
    if args.command == "build":
        if not 0 <= args.xz_level <= 9:
            parser.error("--xz-level 取值 0..9")
        if Path(args.out).name != ARCHIVE_NAME:
            parser.error(f"--out 文件名必须是 {ARCHIVE_NAME}")
        return build(args)
    return normalize_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
