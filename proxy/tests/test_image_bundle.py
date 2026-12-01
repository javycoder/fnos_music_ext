"""3.0.0+：随包应用镜像资产（assets/image）的校验、复用与导入路径测试。

- image_bundle.py：清单字段/架构/归档 hash 的 fail-closed 校验；镜像已就绪时
  直接复用（不重新导入）；镜像按 ID 在场但引用缺失时仅补 tag；完全缺失时走
  docker load 导入并复核身份；架构不匹配默认拒绝、显式放行才继续。
- install.sh / extend.sh / install_common.sh：镜像保障统一走 ensure_app_image
  入口（离线资产优先，git 检出无资产时回落 ensure_image_current 现场构建）。

docker 调用全部桩化（monkeypatch），不触碰宿主 Docker、网络与运行中容器。
"""
import hashlib
import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location("ib", BASE / "proxy/image_bundle.py")
ib = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ib)

ARCHIVE_BYTES = b"fake-docker-save-archive"


def write_bundle(tmp_path: Path, **overrides) -> Path:
    bundle = tmp_path / "assets" / "image"
    bundle.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "app": "fnmusic-ext",
        "arch": "amd64",
        "image_tag": "fnmusic-sources:latest",
        "image_id": "sha256:" + "a" * 64,
        "rootfs_diff_ids": ["sha256:" + "b" * 64, "sha256:" + "c" * 64],
        "archive": "fnmusic-sources-image.tar.gz",
        "archive_sha256": hashlib.sha256(ARCHIVE_BYTES).hexdigest(),
        "archive_bytes": len(ARCHIVE_BYTES),
    }
    manifest.update(overrides)
    (bundle / "fnmusic-sources-image.tar.gz").write_bytes(ARCHIVE_BYTES)
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle


def matching_local(extra_os="linux", extra_arch="amd64"):
    return {
        "id": "sha256:" + "a" * 64,
        "diff_ids": ["sha256:" + "b" * 64, "sha256:" + "c" * 64],
        "os": extra_os,
        "arch": extra_arch,
    }


# ---------------------------------------------------------------- check 校验

def test_check_ok(tmp_path):
    bundle = write_bundle(tmp_path)
    manifest, archive = ib.check(bundle)
    assert manifest["arch"] == "amd64"
    assert archive.name == "fnmusic-sources-image.tar.gz"


def test_check_missing_manifest(tmp_path):
    with pytest.raises(ib.BundleError):
        ib.check(tmp_path / "assets" / "image")


def test_check_rejects_bad_schema_and_fields(tmp_path):
    bundle = write_bundle(tmp_path, schema=2)
    with pytest.raises(ib.BundleError, match="schema"):
        ib.check(bundle)
    bundle = write_bundle(tmp_path, archive_sha256="")
    with pytest.raises(ib.BundleError, match="缺少字段"):
        ib.check(bundle)


def test_check_rejects_size_or_hash_mismatch(tmp_path):
    bundle = write_bundle(tmp_path, archive_bytes=1)
    with pytest.raises(ib.BundleError, match="大小不符"):
        ib.check(bundle)
    bundle = write_bundle(tmp_path, archive_sha256="0" * 64)
    with pytest.raises(ib.BundleError, match="sha256 不符"):
        ib.check(bundle)


def test_check_arch_expectation(tmp_path):
    bundle = write_bundle(tmp_path, arch="arm64")
    assert ib.check(bundle, expect_arch="arm64")[0]["arch"] == "arm64"
    with pytest.raises(ib.BundleError, match="架构"):
        ib.check(bundle, expect_arch="amd64")


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    bundle = write_bundle(tmp_path)
    assert ib.main(["check", "--bundle-dir", str(bundle)]) == 0
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    monkeypatch.setattr(ib, "load_archive",
                        lambda *_a: (_ for _ in ()).throw(ib.BundleError("docker load 失败")))
    assert ib.main(["ensure", "--bundle-dir", str(bundle),
                    "--docker-cmd", "true"]) == 2
    assert "资产不可用" in capsys.readouterr().err


# ---------------------------------------------------------------- ensure 流程

def test_ensure_reuses_loaded_image_without_load(tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    monkeypatch.setattr(ib, "inspect_image", lambda docker, ref: matching_local())

    def _no_load(*_a, **_k):
        raise AssertionError("已就绪镜像不得重新导入")
    monkeypatch.setattr(ib, "load_archive", _no_load)
    manifest = ib.ensure(bundle, docker_cmd="docker")
    assert manifest["image_id"] == "sha256:" + "a" * 64


def test_ensure_repairs_missing_tag_by_id(tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    calls = []

    def fake_run(cmd, **_k):
        calls.append(cmd)

    def fake_inspect(docker, ref):
        # 引用已丢（tag 查不到），但镜像本体按 ID 仍在
        return matching_local() if ref.startswith("sha256:") else None
    monkeypatch.setattr(ib, "run", fake_run)
    monkeypatch.setattr(ib, "inspect_image", fake_inspect)
    monkeypatch.setattr(ib, "load_archive",
                        lambda *_a: (_ for _ in ()).throw(AssertionError("不应导入")))
    ib.ensure(bundle, docker_cmd="docker")
    assert ["docker", "tag", "sha256:" + "a" * 64, "fnmusic-sources:latest"] in calls


def test_ensure_loads_and_verifies(tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    loaded = {"n": 0}

    def fake_inspect(docker, ref):
        # 前两次（tag / by-id）都不存在；load_archive 之后第三次返回匹配镜像
        loaded["n"] += 1
        return matching_local() if loaded["n"] >= 3 else None

    load_calls = []
    monkeypatch.setattr(ib, "inspect_image", fake_inspect)
    monkeypatch.setattr(ib, "load_archive",
                        lambda docker, archive: load_calls.append(archive.name))
    ib.ensure(bundle, docker_cmd="docker")
    assert load_calls == ["fnmusic-sources-image.tar.gz"]


def test_ensure_rejects_identity_drift_after_load(tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    monkeypatch.setattr(ib, "inspect_image",
                        lambda docker, ref: {**matching_local(), "id": "sha256:" + "d" * 64}
                        if "latest" in str(ref) else None)
    monkeypatch.setattr(ib, "load_archive", lambda *_a: None)
    # 经典存储语义：Id 漂移时也须 re-export 复核，返回同样不符即拒绝
    monkeypatch.setattr(ib, "reexport_config_digest",
                        lambda *_a: {"image_id": "sha256:" + "d" * 64, "arch": "amd64"})
    with pytest.raises(ib.BundleError, match="身份与清单不符"):
        ib.ensure(bundle, docker_cmd="docker")


def test_ensure_accepts_inspect_without_diff_ids(tmp_path, monkeypatch):
    """containerd image store 的 inspect 不暴露 RootFS.DiffIds。

    image_id（config 摘要）+ os/arch 匹配即视为同一镜像，不得因 inspect
    缺字段而误判不符、反复导入。
    """
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    monkeypatch.setattr(
        ib, "inspect_image",
        lambda docker, ref: {k: v for k, v in matching_local().items()
                             if k != "diff_ids"})
    monkeypatch.setattr(ib, "load_archive",
                        lambda *_a: (_ for _ in ()).throw(AssertionError("不应导入")))
    ib.ensure(bundle, docker_cmd="docker")


def test_ensure_containerd_manifest_digest_accepted_via_reexport(tmp_path, monkeypatch):
    """containerd image store：load 后 inspect Id 是 manifest 摘要而非 config 摘要。

    必须以 re-export 提取的 config 摘要裁决身份，通过后记录 marker；不能因
    Id 不等就误判导入失败（GH Actions containerd runner 上的真实回归）。
    """
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    manifest_digest = "sha256:" + "f" * 64
    state = {"n": 0}

    def fake_inspect(docker, ref):
        state["n"] += 1
        if state["n"] >= 3:  # load 之后的 inspect：Id 是 manifest 摘要
            return {**matching_local(), "id": manifest_digest, "diff_ids": []}
        return None

    monkeypatch.setattr(ib, "inspect_image", fake_inspect)
    monkeypatch.setattr(ib, "load_archive", lambda *_a: None)
    monkeypatch.setattr(ib, "reexport_config_digest",
                        lambda docker, ref, bd: {
                            "image_id": "sha256:" + "a" * 64,
                            "arch": "amd64"})
    reexport_refs = []

    def tracking_reexport(docker, ref, bd):
        reexport_refs.append(ref)
        return {"image_id": "sha256:" + "a" * 64, "arch": "amd64"}
    monkeypatch.setattr(ib, "reexport_config_digest", tracking_reexport)
    ib.ensure(bundle, docker_cmd="docker")
    assert reexport_refs == ["fnmusic-sources:latest"]
    marker = json.loads((bundle / ".loaded-id.json").read_text())
    assert marker["image_id"] == "sha256:" + "a" * 64
    assert marker["loaded_id"] == manifest_digest

    # 第二次 ensure：镜像仍在（同 manifest 摘要），按 marker 幂等复用，不再导入
    monkeypatch.setattr(ib, "load_archive",
                        lambda *_a: (_ for _ in ()).throw(AssertionError("不得重复导入")))
    monkeypatch.setattr(ib, "reexport_config_digest",
                        lambda *_a: (_ for _ in ()).throw(AssertionError("marker 命中时无需 re-export")))
    state["n"] = 3  # 首次 inspect 即返回已加载形态
    ib.ensure(bundle, docker_cmd="docker")


def test_ensure_containerd_reexport_mismatch_rejected(tmp_path, monkeypatch):
    """re-export 出的 config 摘要与清单不符（同名 tag 被其他镜像冒用）必须拒绝。"""
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    state = {"n": 0}

    def fake_inspect(docker, ref):
        state["n"] += 1
        if state["n"] >= 3:
            return {"id": "sha256:" + "f" * 64, "diff_ids": [],
                    "os": "linux", "arch": "amd64"}
        return None

    monkeypatch.setattr(ib, "inspect_image", fake_inspect)
    monkeypatch.setattr(ib, "load_archive", lambda *_a: None)
    monkeypatch.setattr(ib, "reexport_config_digest",
                        lambda *_a: {"image_id": "sha256:" + "9" * 64, "arch": "amd64"})
    with pytest.raises(ib.BundleError, match="身份与清单不符"):
        ib.ensure(bundle, docker_cmd="docker")


def test_ensure_rejects_diff_ids_drift_when_inspect_provides(tmp_path, monkeypatch):
    """inspect 提供了 diff_ids 且与清单不一致（同 id 不同层描述）时不得按已就绪放行。"""
    bundle = write_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    loads = []
    monkeypatch.setattr(ib, "inspect_image", lambda docker, ref: {
        **matching_local(), "diff_ids": ["sha256:" + "e" * 64]})
    monkeypatch.setattr(ib, "load_archive", lambda *_a: loads.append(1))
    monkeypatch.setattr(ib, "reexport_config_digest",
                        lambda *_a: (_ for _ in ()).throw(ib.BundleError("re-export 不可用")))
    with pytest.raises(ib.BundleError):
        ib.ensure(bundle, docker_cmd="docker")
    assert loads == [1]  # 未走"已就绪跳过"，而是重新导入并交由 re-export 裁决


def test_ensure_arch_mismatch_guarded(tmp_path, monkeypatch):
    bundle = write_bundle(tmp_path, arch="arm64")
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    state = {"n": 0}

    def fake_inspect(_docker, ref):
        state["n"] += 1
        return matching_local(extra_arch="arm64") if state["n"] >= 3 else None

    monkeypatch.setattr(ib, "inspect_image", fake_inspect)
    monkeypatch.setattr(ib, "load_archive", lambda *_a: None)
    with pytest.raises(ib.BundleError, match="架构"):
        ib.ensure(bundle, docker_cmd="docker")
    ib.ensure(bundle, docker_cmd="docker", allow_mismatch=True)  # 显式放行


# ---------------------------------------------------------- .tar.xz 归档导入

def _xz_archive(path: Path, payload: bytes) -> Path:
    import lzma
    with lzma.LZMAFile(path, "wb", format=lzma.FORMAT_XZ, preset=1) as handle:
        handle.write(payload)
    return path


def write_xz_bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "assets" / "image"
    bundle.mkdir(parents=True)
    archive = _xz_archive(bundle / "fnmusic-sources-image.tar.xz", b"docker-save-tar-bytes")
    manifest = {
        "schema": 1,
        "app": "fnmusic-ext",
        "arch": "amd64",
        "image_tag": "fnmusic-sources:latest",
        "image_id": "sha256:" + "a" * 64,
        "rootfs_diff_ids": ["sha256:" + "b" * 64],
        "archive": archive.name,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "archive_bytes": archive.stat().st_size,
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle


def test_check_accepts_tar_xz_bundle(tmp_path):
    manifest, archive = ib.check(write_xz_bundle(tmp_path))
    assert manifest["archive"] == "fnmusic-sources-image.tar.xz"
    assert archive.name == "fnmusic-sources-image.tar.xz"


def test_decompress_command_dispatch(monkeypatch):
    monkeypatch.setattr(ib.shutil, "which", lambda name: "/usr/bin/xz")
    assert ib.decompress_command(Path("a.tar.gz")) == ["gzip", "-dc", "a.tar.gz"]
    assert ib.decompress_command(Path("a.tar.xz")) == ["xz", "-dc", "a.tar.xz"]
    # 没有 xz 命令：返回 None，由 load_archive 改走 Python lzma
    monkeypatch.setattr(ib.shutil, "which", lambda name: None)
    assert ib.decompress_command(Path("a.tar.xz")) is None
    assert ib.decompress_command(Path("a.tar.gz")) == ["gzip", "-dc", "a.tar.gz"]
    with pytest.raises(ib.BundleError, match="仅支持"):
        ib.decompress_command(Path("a.tar.zst"))


class _Sink:
    """docker load 的 stdin 替身：只收集字节。"""

    def __init__(self, sink: bytearray) -> None:
        self._sink = sink

    def write(self, data) -> int:
        self._sink += data
        return len(data)

    def close(self) -> None:
        pass


def test_load_archive_xz_uses_system_xz(monkeypatch, tmp_path):
    archive = _xz_archive(tmp_path / "fnmusic-sources-image.tar.xz", b"ignored")
    seen = {}

    class FakeDecompressor:
        def __init__(self, cmd, **_kwargs):
            seen["cmd"] = cmd
            self.returncode = 0
            self.stdout = io.BytesIO(b"plain-tar-stream")
            self.stderr = io.BytesIO(b"")

        def wait(self):
            return 0

    def fake_run(cmd, **kwargs):
        seen["load"] = (cmd, kwargs["stdin"].read())
        return subprocess.CompletedProcess(cmd, 0, stdout="Loaded image", stderr=None)

    monkeypatch.setattr(ib.shutil, "which", lambda name: "/usr/bin/xz")
    monkeypatch.setattr(ib.subprocess, "Popen", FakeDecompressor)
    monkeypatch.setattr(ib.subprocess, "run", fake_run)
    ib.load_archive(["docker"], archive)
    assert seen["cmd"] == ["xz", "-dc", str(archive)]
    assert seen["load"] == (["docker", "load"], b"plain-tar-stream")


def test_load_archive_gzip_keeps_legacy_pipeline(monkeypatch, tmp_path):
    seen = {}

    class FakeDecompressor:
        def __init__(self, cmd, **_kwargs):
            seen["cmd"] = cmd
            self.returncode = 0
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def wait(self):
            return 0

    monkeypatch.setattr(ib.subprocess, "Popen", FakeDecompressor)
    monkeypatch.setattr(ib.subprocess, "run",
                        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=None))
    ib.load_archive(["docker"], tmp_path / "fnmusic-sources-image.tar.gz")
    assert seen["cmd"] == ["gzip", "-dc", str(tmp_path / "fnmusic-sources-image.tar.gz")]


def _fake_docker_load(received: bytearray, *, returncode=0, output=b"Loaded image"):
    class FakeLoader:
        def __init__(self, cmd, **kwargs):
            assert cmd == ["docker", "load"] and kwargs["stdin"] is subprocess.PIPE
            self.stdin = _Sink(received)
            self.stdout = io.BytesIO(output)
            self.returncode = None

        def wait(self):
            self.returncode = returncode
            return returncode

    return FakeLoader


def test_load_archive_xz_without_xz_binary_pumps_python_lzma(monkeypatch, tmp_path):
    """系统无 xz 命令：Python lzma 流式解压后原样喂给 docker load（跨越拷贝缓冲区）。"""
    payload = bytes(range(256)) * 4000 + b"tail"
    archive = _xz_archive(tmp_path / "fnmusic-sources-image.tar.xz", payload)
    received = bytearray()
    monkeypatch.setattr(ib.shutil, "which", lambda name: None)
    monkeypatch.setattr(ib.subprocess, "Popen", _fake_docker_load(received))
    ib.load_archive(["docker"], archive)
    assert bytes(received) == payload


def test_load_archive_reports_docker_failure(monkeypatch, tmp_path):
    archive = _xz_archive(tmp_path / "fnmusic-sources-image.tar.xz", b"tar")
    monkeypatch.setattr(ib.shutil, "which", lambda name: None)
    monkeypatch.setattr(ib.subprocess, "Popen", _fake_docker_load(
        bytearray(), returncode=1, output=b"Error processing tar: invalid tar header"))
    with pytest.raises(ib.BundleError, match="docker load 失败:.*invalid tar header"):
        ib.load_archive(["docker"], archive)


def test_load_archive_reports_truncated_xz(monkeypatch, tmp_path):
    """xz 流被截断：即使 docker 没报错也必须按解压失败处理，不能记成导入成功。"""
    whole = _xz_archive(tmp_path / "whole.xz", b"z" * 300000).read_bytes()
    archive = tmp_path / "fnmusic-sources-image.tar.xz"
    archive.write_bytes(whole[: int(len(whole) * 0.6)])
    monkeypatch.setattr(ib.shutil, "which", lambda name: None)
    monkeypatch.setattr(ib.subprocess, "Popen", _fake_docker_load(bytearray()))
    with pytest.raises(ib.BundleError, match="docker load 失败"):
        ib.load_archive(["docker"], archive)


def test_load_archive_rejects_unknown_suffix(tmp_path):
    with pytest.raises(ib.BundleError, match="仅支持"):
        ib.load_archive(["docker"], tmp_path / "image.tar.zst")


def test_ensure_loads_tar_xz_bundle(tmp_path, monkeypatch):
    bundle = write_xz_bundle(tmp_path)
    monkeypatch.setattr(ib, "host_arch", lambda: "amd64")
    state = {"n": 0}

    def fake_inspect(docker, ref):
        state["n"] += 1
        return {**matching_local(), "diff_ids": ["sha256:" + "b" * 64]} if state["n"] >= 3 else None

    loads = []
    monkeypatch.setattr(ib, "inspect_image", fake_inspect)
    monkeypatch.setattr(ib, "load_archive", lambda docker, archive: loads.append(archive.name))
    manifest = ib.ensure(bundle, docker_cmd="docker")
    assert loads == ["fnmusic-sources-image.tar.xz"]
    assert manifest["archive"] == "fnmusic-sources-image.tar.xz"


# ------------------------------------------------- 安装入口接线（防回归）

def test_install_entrypoints_use_ensure_app_image():
    install = (BASE / "install.sh").read_text(encoding="utf-8")
    extend = (BASE / "extend.sh").read_text(encoding="utf-8")
    common = (BASE / "proxy/install_common.sh").read_text(encoding="utf-8")
    assert "ensure_app_image" in common and "ensure_image_current\n}" in common.replace("    ", "")
    assert "if ! ensure_app_image; then" in install
    assert "ensure_app_image || exit 1" in extend
    # 逃生口与强制开关必须同时存在
    assert "FNMUSIC_IMAGE_BUNDLE" in common


def test_extend_search_verification_opt_in():
    extend = (BASE / "extend.sh").read_text(encoding="utf-8")
    # 3.0.0+：外网搜索验收默认跳过，只有 FNMUSIC_VERIFY_SEARCH=1 才执行
    assert 'FNMUSIC_VERIFY_SEARCH:-0' in extend
    assert extend.index("验收 6b 跳过") < extend.index("验收 6b: 验证音源搜索连通性")
