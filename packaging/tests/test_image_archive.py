"""packaging/fpk/image_archive.py：docker save 归档重排 + xz 的离线单元测试（无 docker）。

用合成的 docker save 归档覆盖两种真实形态：containerd 存储导出的 gzip 层、
经典存储导出的未压缩层；重排后每个成员的位置、内容与命名都必须可由
config.rootfs.diff_ids 推出。压缩路径分别覆盖系统 xz（本机有则跑）与
Python lzma 回退。
"""
import gzip
import hashlib
import importlib.util
import io
import json
import lzma
import shutil
import subprocess
import tarfile
from argparse import Namespace
from pathlib import Path

import pytest

PACKAGING_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("image_archive", PACKAGING_DIR / "fpk" / "image_archive.py")
ia = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ia)

_bundle_spec = importlib.util.spec_from_file_location(
    "ib", PACKAGING_DIR.parent / "proxy" / "image_bundle.py")
ib = importlib.util.module_from_spec(_bundle_spec)
_bundle_spec.loader.exec_module(ib)


def _tar_bytes(seed: int, size: int = 4096) -> bytes:
    """确定性的真实 tar（成员内容按 seed 重复）。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        data = bytes([seed]) * size
        member = tarfile.TarInfo(f"layer{seed}/file.bin")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


def _add(tar: tarfile.TarFile, name: str, payload: bytes) -> None:
    member = tarfile.TarInfo(name)
    member.size = len(payload)
    tar.addfile(member, io.BytesIO(payload))


def _make_save(path: Path, layers: list[bytes], *, gzip_layers: bool,
               diff_ids=None, layer_names=None) -> dict:
    diff_ids = diff_ids or ["sha256:" + hashlib.sha256(b).hexdigest() for b in layers]
    config = {"architecture": "amd64", "os": "linux",
              "rootfs": {"type": "layers", "diff_ids": diff_ids}, "config": {}}
    config_bytes = json.dumps(config).encode()
    config_sha = hashlib.sha256(config_bytes).hexdigest()
    stored = []
    with tarfile.open(path, "w", format=tarfile.GNU_FORMAT) as tar:
        # containerd 存储的真实输出顺序：OCI 布局文件在前，manifest.json 在最后
        _add(tar, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        _add(tar, "index.json", b"{}")
        _add(tar, f"blobs/sha256/{config_sha}", config_bytes)
        for blob in layers:
            payload = gzip.compress(blob, mtime=0) if gzip_layers else blob
            name = f"blobs/sha256/{hashlib.sha256(payload).hexdigest()}"
            _add(tar, name, payload)
            stored.append(name)
        manifest = [{"Config": f"blobs/sha256/{config_sha}",
                     "RepoTags": ["fnmusic-sources:latest"],
                     "Layers": layer_names or stored}]
        _add(tar, "manifest.json", json.dumps(manifest).encode())
    return {"image_id": "sha256:" + config_sha, "diff_ids": diff_ids}


def _members(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        return {member.name: tar.extractfile(member).read() for member in tar}


@pytest.fixture
def layers() -> list[bytes]:
    # 含一个"空层"（零字节）以覆盖 WORKDIR 之类不产生内容的层
    return [_tar_bytes(1, 5120), b"", _tar_bytes(3, 3000)]


def test_normalize_gzip_layers(tmp_path, layers):
    save = tmp_path / "save.tar"
    made = _make_save(save, layers, gzip_layers=True)
    out = io.BytesIO()
    identity = ia.normalize(save, out, tag="fnmusic-sources:latest")
    data = out.getvalue()
    assert identity["image_id"] == made["image_id"]
    assert identity["diff_ids"] == made["diff_ids"]
    assert identity["arch"] == "amd64" and identity["os"] == "linux"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        names = tar.getnames()
    # 成员顺序：manifest.json → config → 各层；不再带 OCI 索引
    config_name = f"blobs/sha256/{made['image_id'].split(':')[1]}"
    layer_names = [f"blobs/sha256/{d.split(':')[1]}" for d in made["diff_ids"]]
    assert names == ["manifest.json", config_name, *layer_names]
    members = _members(data)
    for name, blob in zip(layer_names, layers):
        assert members[name] == blob, "层必须以未压缩内容落盘"
        assert hashlib.sha256(members[name]).hexdigest() == name.rsplit("/", 1)[1]
    manifest = json.loads(members["manifest.json"])
    assert manifest == [{"Config": config_name, "RepoTags": ["fnmusic-sources:latest"],
                         "Layers": layer_names}]


def test_normalize_plain_layers(tmp_path, layers):
    save = tmp_path / "save.tar"
    made = _make_save(save, layers, gzip_layers=False)
    out = io.BytesIO()
    identity = ia.normalize(save, out, tag="fnmusic-sources:latest")
    members = _members(out.getvalue())
    assert identity["diff_ids"] == made["diff_ids"]
    for diff in made["diff_ids"]:
        assert hashlib.sha256(members[f"blobs/sha256/{diff.split(':')[1]}"]).hexdigest() == diff.split(":")[1]


def test_normalize_rejects_diff_id_mismatch(tmp_path, layers):
    save = tmp_path / "save.tar"
    wrong = list(reversed(["sha256:" + hashlib.sha256(b).hexdigest() for b in layers]))
    _make_save(save, layers, gzip_layers=True, diff_ids=wrong)
    with pytest.raises(ia.ArchiveError, match="diff_ids 不符"):
        ia.normalize(save, io.BytesIO(), tag="x")


def test_normalize_rejects_legacy_layer_layout(tmp_path, layers):
    save = tmp_path / "save.tar"
    _make_save(save, layers, gzip_layers=False, layer_names=["abc/layer.tar"])
    with pytest.raises(ia.ArchiveError, match="层布局"):
        ia.normalize(save, io.BytesIO(), tag="x")


def test_normalize_rejects_two_images(tmp_path, layers):
    save = tmp_path / "save.tar"
    _make_save(save, layers, gzip_layers=False)
    with tarfile.open(save, "r:") as tar:
        existing = {m.name: tar.extractfile(m).read() for m in tar}
    with tarfile.open(save, "w", format=tarfile.GNU_FORMAT) as tar:
        for name, payload in existing.items():
            if name == "manifest.json":
                payload = json.dumps(json.loads(payload) * 2).encode()
            _add(tar, name, payload)
    with pytest.raises(ia.ArchiveError, match="恰好含一个镜像条目"):
        ia.normalize(save, io.BytesIO(), tag="x")


def test_read_identity_matches_plain_archive(tmp_path, layers):
    save = tmp_path / "save.tar"
    made = _make_save(save, layers, gzip_layers=True)
    archive = tmp_path / ia.ARCHIVE_NAME
    with lzma.LZMAFile(archive, "wb", format=lzma.FORMAT_XZ, preset=1) as sink:
        ia.normalize(save, sink, tag="fnmusic-sources:latest")
    assert archive.open("rb").read(6) == ia.XZ_MAGIC
    identity = ia.read_identity(archive)
    assert identity["image_id"] == made["image_id"]
    assert identity["diff_ids"] == made["diff_ids"]
    assert identity["repo_tags"] == ["fnmusic-sources:latest"]
    assert identity["layers"] == [f"blobs/sha256/{d.split(':')[1]}" for d in made["diff_ids"]]


def _fake_docker_save(monkeypatch, layers, gzip_layers: bool):
    def fake_run(cmd, **_kwargs):
        assert cmd[1] == "save" and cmd[2] == "-o"
        _make_save(Path(cmd[3]), layers, gzip_layers=gzip_layers)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    monkeypatch.setattr(ia.subprocess, "run", fake_run)


def _build_args(tmp_path: Path) -> Namespace:
    bundle = tmp_path / "assets" / "image"
    return Namespace(image="fnmusic-sources:latest", tag=None, arch="amd64",
                     out=str(bundle / ia.ARCHIVE_NAME), xz_level=1, docker_cmd="docker",
                     manifest_out=str(bundle / "manifest.json"), app_version="3.3.0-0",
                     source_commit="abc123", dockerfile_sha="f" * 64)


def test_build_falls_back_to_python_lzma(tmp_path, monkeypatch, layers):
    _fake_docker_save(monkeypatch, layers, gzip_layers=True)
    monkeypatch.setattr(ia.shutil, "which", lambda name: None)
    args = _build_args(tmp_path)
    assert ia.build(args) == 0
    archive = Path(args.out)
    assert archive.is_file() and archive.open("rb").read(6) == ia.XZ_MAGIC
    manifest = json.loads(Path(args.manifest_out).read_text(encoding="utf-8"))
    for field in ib.REQUIRED_FIELDS:
        assert manifest.get(field), f"清单缺少 {field}"
    assert manifest["archive"] == ia.ARCHIVE_NAME
    assert manifest["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert manifest["archive_bytes"] == archive.stat().st_size
    assert manifest["schema"] == 1 and manifest["app"] == "fnmusic-ext"
    assert manifest["platform"] == "linux/amd64"
    assert manifest["image_tag"] == "fnmusic-sources:latest"
    assert manifest["rootfs_diff_ids"] == ia.read_identity(archive)["diff_ids"]
    # 安装端 check() 必须直接接受这份清单与归档
    _, checked = ib.check(Path(args.out).parent)
    assert checked.name == ia.ARCHIVE_NAME
    # 中间文件不得残留
    leftovers = [p.name for p in archive.parent.iterdir() if p.name.startswith(".")]
    assert leftovers == []


@pytest.mark.skipif(shutil.which("xz") is None, reason="本机无 xz 命令")
def test_build_uses_system_xz(tmp_path, monkeypatch, layers):
    _fake_docker_save(monkeypatch, layers, gzip_layers=False)
    args = _build_args(tmp_path)
    assert ia.build(args) == 0
    archive = Path(args.out)
    assert archive.open("rb").read(6) == ia.XZ_MAGIC
    assert ia.read_identity(archive)["image_id"] == json.loads(
        Path(args.manifest_out).read_text(encoding="utf-8"))["image_id"]


def test_build_rejects_arch_mismatch_and_cleans_up(tmp_path, monkeypatch, layers):
    _fake_docker_save(monkeypatch, layers, gzip_layers=True)
    monkeypatch.setattr(ia.shutil, "which", lambda name: None)
    args = _build_args(tmp_path)
    args.arch = "arm64"
    assert ia.build(args) == 2
    bundle = Path(args.out).parent
    assert not Path(args.out).exists()
    assert not [p for p in bundle.iterdir() if p.name.startswith(".")], "失败时不得残留中间文件"


def test_cli_rejects_foreign_archive_name(tmp_path):
    with pytest.raises(SystemExit):
        ia.main(["build", "--image", "x", "--arch", "amd64",
                 "--out", str(tmp_path / "image.tar.gz")])
