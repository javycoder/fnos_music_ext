"""container/install-ffmpeg.sh 的沙箱测试：真实脚本 + PATH 桩（curl / dpkg）。

背景：通用包现场构建曾因静态 ffmpeg 下载拖满 509 秒（issue #24）。本文件验证下载
链路的可观测行为——国内/海外源顺序、慢速熔断后切换、跨源断点续传、不支持 Range
从头重下、sha256 兜底、构建缓存命中与回填、FFMPEG_MIRRORS 覆盖、arm64 分支与退出码
约定。curl 与 dpkg 全部桩化，不访问网络，不碰系统目录。

日志约定一并守护：构建日志里带方括号的 ERROR 标记会被应用中心失败弹窗误收（#109），
而「各源全部失败」是调用方会接住并回退的正常分支，这一路径不得输出 ERROR: 行。
"""
import gzip
import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

CONTAINER_DIR = Path(__file__).resolve().parent
SCRIPT = CONTAINER_DIR / "install-ffmpeg.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="需要 bash")

# 脚本内部用到的真实工具；curl / dpkg 用桩覆盖
REAL_TOOLS = ("sha256sum", "awk", "gunzip", "head", "grep", "wc", "tr", "cp", "mv",
              "rm", "mkdir", "rmdir", "dirname", "cat", "tail", "basename")

# curl 桩：记录调用后按 CURL_STUB_RULES（"地址前缀=模式"，首个命中生效，未命中按
# http:404）模拟行为。续传偏移与真 curl -C - 一致，取输出文件已落盘的大小。
#   ok          正常服务，支持 Range（按偏移追加）
#   norange     忽略 Range：已有 .part 时像 curl 一样报 33，否则整份下发
#   stall:N     只发到第 N 字节就以超时退出（curl 28）；N 可写 half
#   bad-stall   写入与发行包不兼容的前半段后超时
#   drop:N      发到第 N 字节后连接中断（curl 18）；N 可写 half
#   flaky       从零开始的那次连接中断（drop:half），之后的续传正常
#   corrupt     退出码 0 但内容不对
#   http:CODE   HTTP 错误（curl 22）    dns  解析失败（curl 6）
CURL_STUB = r"""#!/usr/bin/env bash
out="" url="" pending="" resume=0
for arg in "$@"; do
    if [ -n "${pending}" ]; then
        [ "${pending}" = "-o" ] && out="${arg}"
        pending=""
        continue
    fi
    case "${arg}" in
        -o|--max-time|--connect-timeout|--speed-limit|--speed-time|-C) pending="${arg}" ;;
        -*) ;;
        *) url="${arg}" ;;
    esac
done
mode="${CURL_STUB_DEFAULT:-http:404}"
for rule in ${CURL_STUB_RULES}; do
    case "${url}" in "${rule%%=*}"*) mode="${rule#*=}"; break ;; esac
done
[ -f "${out}" ] && resume="$(wc -c < "${out}" | tr -d '[:space:]')"
printf 'call mode=%s resume=%s url=%s args=%s\n' "${mode}" "${resume:-0}" "${url}" "$*" >> "${CURL_STUB_LOG}"
content="${CURL_STUB_CONTENT_DIR}/$(basename "${url}")"
size="$(wc -c < "${content}" | tr -d '[:space:]')"
send_upto() {   # 把 content 的 [resume, 目标) 字节追加到 out
    [ "${resume:-0}" -lt "$1" ] || return 0
    head -c "$1" "${content}" | tail -c +"$(( ${resume:-0} + 1 ))" >> "${out}"
}
case "${mode}" in
    ok) send_upto "${size}" ;;
    norange)
        [ "${resume:-0}" -eq 0 ] || exit 33
        cat "${content}" > "${out}" ;;
    stall:*|drop:*|flaky)
        if [ "${mode}" = "flaky" ] && [ "${resume:-0}" -gt 0 ]; then
            send_upto "${size}"
            exit 0
        fi
        target="${mode#*:}"
        [ "${target}" != "half" ] && [ "${target}" != "flaky" ] || target="$(( size / 2 ))"
        send_upto "${target}"
        case "${mode}" in stall:*) exit 28 ;; *) exit 18 ;; esac ;;
    bad-stall)
        head -c "$(( size / 2 ))" "${content}" | tr '\000-\377' '\000' > "${out}"
        exit 28 ;;
    corrupt) printf 'corrupt %s' "$(basename "${url}")" > "${out}" ;;
    http:*) exit 22 ;;
    dns) exit 6 ;;
    *) echo "curl stub: unknown mode ${mode}" >&2; exit 99 ;;
esac
"""

NPM = "https://registry.npmmirror.com/"
GHFAST = "https://ghfast.top/"
GITHUB = "https://github.com/"

FAKE_X64 = b"""#!/bin/sh
echo "ffmpeg version 7.0.2-static https://johnvansickle.com/ffmpeg/  Copyright (c) 2000-2024 the FFmpeg developers"
echo "built with gcc 10 (Debian 10.2.1-6) 20200916"
"""
FAKE_ARM64 = FAKE_X64.replace(b"7.0.2-static https", b"7.0.2-static arm64 https")
LICENSE_TEXT = "Fake GPL license text for the static ffmpeg build.\n"
LICENSE_BYTES = LICENSE_TEXT.encode("utf-8")
GZ_HALF = len(gzip.compress(FAKE_X64, mtime=0)) // 2


def _gz(payload: bytes) -> bytes:
    return gzip.compress(payload, mtime=0)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Run:
    def __init__(self, result, calls):
        self.result = result
        self.calls = calls

    @property
    def rc(self):
        return self.result.returncode

    @property
    def out(self):
        return self.result.stdout

    @property
    def err(self):
        return self.result.stderr

    def calls_for(self, suffix=".gz"):
        return [c for c in self.calls if c["url"].endswith(suffix)]

    def hosts(self, suffix=".gz"):
        return [urlsplit(c["url"]).netloc for c in self.calls_for(suffix)]

    def offsets(self, suffix=".gz"):
        return [c["resume"] for c in self.calls_for(suffix)]

    def call(self, host, suffix=".gz", index=0):
        return [c for c in self.calls_for(suffix) if urlsplit(c["url"]).netloc == host][index]


class Sandbox:
    """沙箱：PATH 桩目录 + 假发行产物 + 按真实内容生成 sha256 的锁定文件。"""

    def __init__(self, tmp_path: Path):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for tool in REAL_TOOLS:
            real = shutil.which(tool)
            if real:
                try:
                    (self.bin / tool).symlink_to(real)
                except OSError:
                    pass
        (self.bin / "curl").write_text(CURL_STUB, encoding="utf-8", newline="\n")
        (self.bin / "curl").chmod(0o755)
        (self.bin / "dpkg").write_text(
            '#!/usr/bin/env bash\nprintf \'%s\\n\' "${STUB_DPKG_ARCH:-amd64}"\n',
            encoding="utf-8", newline="\n")
        (self.bin / "dpkg").chmod(0o755)
        # 检出可能是 CRLF（Windows autocrlf），统一成 LF 再执行
        self.script = tmp_path / "install-ffmpeg.sh"
        self.script.write_bytes(SCRIPT.read_bytes().replace(b"\r\n", b"\n"))
        self.content = tmp_path / "content"
        self.content.mkdir()
        self.assets = {
            "ffmpeg-linux-x64.gz": _gz(FAKE_X64),
            "ffmpeg-linux-arm64.gz": _gz(FAKE_ARM64),
            # 许可文本两个架构是同一份（锁定文件里也只有一个 FFMPEG_LICENSE_SHA256）
            "linux-x64.LICENSE": LICENSE_BYTES,
            "linux-arm64.LICENSE": LICENSE_BYTES,
        }
        for name, data in self.assets.items():
            (self.content / name).write_bytes(data)
        self.lock = tmp_path / "ffmpeg.version"
        self.write_lock()
        self.cache = tmp_path / "cache"
        self.work = tmp_path / "work"
        self.dest = tmp_path / "usr-local-bin" / "ffmpeg"
        self.license = tmp_path / "licenses" / "ffmpeg-static" / "LICENSE"
        self.log = tmp_path / "curl.log"

    def write_lock(self, *, x64_sha=None, version="7.0.2", extra=""):
        x64_sha = x64_sha or _sha(self.assets["ffmpeg-linux-x64.gz"])
        self.lock.write_text(
            "FFMPEG_TAG=b6.1.1\n"
            f"FFMPEG_VERSION={version}\n"
            f"FFMPEG_SHA256_X64={x64_sha}\n"
            f"FFMPEG_SHA256_ARM64={_sha(self.assets['ffmpeg-linux-arm64.gz'])}\n"
            f"FFMPEG_LICENSE_SHA256={_sha(self.assets['linux-x64.LICENSE'])}\n"
            f"{extra}",
            encoding="utf-8", newline="\n")

    def run(self, rules=None, env=None, *, arch=None, cache=True, extra_args=()):
        script_env = {k: v for k, v in os.environ.items()
                      if not k.startswith(("FFMPEG_", "APT_MIRROR", "STUB_", "CURL_STUB_"))}
        # 与 NAS 现场构建一致：默认国内链路；用例要海外顺序时显式传 APT_MIRROR=""
        script_env.update({
            "PATH": os.pathsep.join([str(self.bin), os.environ.get("PATH", "")]),
            "APT_MIRROR": "https://mirrors.tencent.com",
            "CURL_STUB_RULES": " ".join(f"{prefix}={mode}" for prefix, mode in (rules or {}).items()),
            "CURL_STUB_CONTENT_DIR": self.content.as_posix(),
            "CURL_STUB_LOG": self.log.as_posix(),
        })
        script_env.update(env or {})
        self.log.write_text("", encoding="utf-8", newline="\n")
        # Git Bash 下用正斜杠，避免 sha256sum 为带反斜杠的文件名在哈希前加转义标记。
        command = [BASH, self.script.as_posix(), "--version-file", self.lock.as_posix(),
                   "--dest", self.dest.as_posix(), "--license-dest", self.license.as_posix(),
                   "--work-dir", self.work.as_posix()]
        if cache:
            command += ["--cache-dir", self.cache.as_posix()]
        if arch:
            command += ["--arch", arch]
        command += list(extra_args)
        result = subprocess.run(command, env=script_env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        calls = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            if not line.startswith("call mode="):
                continue
            mode, rest = line[len("call mode="):].split(" resume=", 1)
            resume, rest = rest.split(" url=", 1)
            url, args = rest.split(" args=", 1)
            calls.append({"mode": mode, "resume": int(resume), "url": url, "args": args})
        return Run(result, calls)


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


# ------------------------------------------------------------- 源顺序与覆盖 ---

def test_cn_chain_tries_sources_in_order(box):
    """国内构建：国内 CDN 最先，GitHub 代理站居中，官方直连兜底。"""
    run = box.run()
    assert run.rc == 3
    assert run.hosts() == [
        "registry.npmmirror.com", "ghfast.top", "gh-proxy.com", "github.moeyy.xyz", "github.com",
    ]
    # 主包都拿不到，就不必再取许可文本
    assert run.hosts(".LICENSE") == []


def test_intl_chain_keeps_github_first(box):
    """海外构建（APT_MIRROR 为空，CI 打包）：官方直连优先，行为与改造前一致。"""
    run = box.run(env={"APT_MIRROR": ""})
    assert run.rc == 3
    assert run.hosts() == ["github.com", "registry.npmmirror.com", "ghfast.top", "gh-proxy.com"]


def test_ffmpeg_mirror_env_swaps_proxy_candidate(tmp_path):
    run = Sandbox(tmp_path / "swap").run(env={"FFMPEG_MIRROR": "https://my-proxy.example/"})
    assert run.hosts() == [
        "registry.npmmirror.com", "my-proxy.example", "gh-proxy.com", "github.moeyy.xyz", "github.com",
    ]
    # 置空 = 去掉这一候选
    run = Sandbox(tmp_path / "blank").run(env={"FFMPEG_MIRROR": ""})
    assert run.hosts() == ["registry.npmmirror.com", "gh-proxy.com", "github.moeyy.xyz", "github.com"]
    # 与固定候选重复的代理站只出现一次
    run = Sandbox(tmp_path / "dup").run(env={"FFMPEG_MIRROR": "https://gh-proxy.com"})
    assert run.hosts() == ["registry.npmmirror.com", "gh-proxy.com", "github.moeyy.xyz", "github.com"]


def test_ffmpeg_mirrors_override_replaces_builtin_chain(box):
    """逃生口：用户给的列表整体替换内置链路，不受国内/海外顺序影响。"""
    run = box.run(rules={"https://a.example/rel/": "ok"}, env={
        "FFMPEG_MIRRORS": "https://a.example/rel https://b.example/rel/"})
    assert run.rc == 0, run.err
    assert run.hosts() == ["a.example"]
    assert {urlsplit(c["url"]).netloc for c in run.calls} == {"a.example"}
    assert run.call("a.example")["url"] == "https://a.example/rel/ffmpeg-linux-x64.gz"
    # 非官方直连的候选一律带速度下限
    assert "--speed-limit 102400 --speed-time 20" in run.call("a.example")["args"]


def test_blank_mirror_override_falls_back_to_builtin_chain(box):
    run = box.run(env={"FFMPEG_MIRRORS": "   "})
    assert run.rc == 3
    assert run.hosts()[0] == "registry.npmmirror.com"
    assert "改用内置链路" in run.err


def test_github_direct_is_the_patient_last_resort(box):
    """官方直连不设速度下限、给足 600 秒：弱网下慢但能成，不退化成发行版包回退。"""
    run = box.run(rules={GITHUB: "ok"})
    assert run.rc == 0, run.err
    assert run.hosts() == [
        "registry.npmmirror.com", "ghfast.top", "gh-proxy.com", "github.moeyy.xyz", "github.com",
    ]
    direct = run.call("github.com")
    assert "--max-time 600" in direct["args"]
    assert "--speed-limit" not in direct["args"]
    # 前面的镜像站候选：总超时 300 秒 + 速度下限 + 断点续传
    mirror = run.call("registry.npmmirror.com")
    assert "--max-time 300" in mirror["args"]
    assert "--speed-limit 102400 --speed-time 20" in mirror["args"]
    assert "--connect-timeout 10" in mirror["args"]


def test_every_candidate_resumes_from_the_shared_part_file(box):
    run = box.run()
    assert run.rc == 3
    assert run.calls
    assert all("-C -" in c["args"] for c in run.calls)


def test_speed_floor_can_be_tuned_or_disabled(box):
    tuned = box.run(rules={NPM: "ok"}, env={"FFMPEG_SPEED_LIMIT": "204800", "FFMPEG_SPEED_TIME": "5"})
    assert tuned.rc == 0, tuned.err
    assert "--speed-limit 204800 --speed-time 5" in tuned.call("registry.npmmirror.com")["args"]
    # 下限为 0 = 不熔断
    disabled = box.run(rules={NPM: "ok"}, env={"FFMPEG_SPEED_LIMIT": "0"}, cache=False)
    assert disabled.rc == 0, disabled.err
    assert "--speed-limit" not in disabled.call("registry.npmmirror.com")["args"]
    invalid = box.run(rules={NPM: "ok"}, env={"FFMPEG_SPEED_LIMIT": "fast"})
    assert invalid.rc == 1
    assert invalid.calls == []
    assert "ERROR: FFMPEG_SPEED_LIMIT" in invalid.err


# --------------------------------------------------------------- 熔断与续传 ---

def test_slow_source_yields_and_next_source_resumes(box):
    """本次事故的形态：首个源很慢（低于下限被熔断），下一个源从断点接着传。"""
    run = box.run(rules={NPM: "stall:half", GHFAST: "ok"})
    assert run.rc == 0, run.err
    assert run.hosts() == ["registry.npmmirror.com", "ghfast.top"]
    assert run.offsets() == [0, GZ_HALF]
    # 超时类失败不在同一个源上重试：慢源只付一次熔断等待
    assert run.hosts().count("registry.npmmirror.com") == 1
    assert box.dest.read_bytes() == FAKE_X64
    assert run.out.count("通过 sha256 校验") == 2


def test_dropped_connection_retries_same_source_once(box):
    run = box.run(rules={NPM: "flaky"})
    assert run.rc == 0, run.err
    assert run.hosts() == ["registry.npmmirror.com"] * 2
    assert run.offsets() == [0, GZ_HALF]


def test_range_unsupported_restarts_from_zero(box):
    run = box.run(rules={NPM: "drop:half", GHFAST: "norange"})
    assert run.rc == 0, run.err
    # npm 两次中断 → 换 ghfast：带着 .part 报 33 → 删 .part 从头重下成功
    assert run.hosts() == ["registry.npmmirror.com"] * 2 + ["ghfast.top"] * 2
    assert run.offsets() == [0, GZ_HALF, GZ_HALF, 0]
    assert "不支持断点续传" in run.err
    assert box.dest.read_bytes() == FAKE_X64


def test_sha256_mismatch_discards_file_and_moves_on(box):
    run = box.run(rules={NPM: "corrupt", GHFAST: "ok"})
    assert run.rc == 0, run.err
    # 内容不对的源不重试；坏文件已丢弃，下一个源从零开始
    assert run.hosts() == ["registry.npmmirror.com", "ghfast.top"]
    assert run.offsets() == [0, 0]
    assert box.dest.read_bytes() == FAKE_X64
    assert "sha256 不符" in run.err


def test_incompatible_partial_retries_healthy_source_from_zero(box):
    """后一个源正确支持 Range，但不能和前一个源留下的坏前缀拼用。"""
    run = box.run(rules={NPM: "bad-stall", GHFAST: "ok"})
    assert run.rc == 0, run.err
    assert run.hosts() == ["registry.npmmirror.com", "ghfast.top", "ghfast.top"]
    assert run.offsets() == [0, GZ_HALF, 0]
    assert box.dest.read_bytes() == FAKE_X64
    assert (box.cache / "ffmpeg-linux-x64.gz").read_bytes() == box.assets["ffmpeg-linux-x64.gz"]


def test_corrupt_resume_and_clean_retry_are_rejected(box):
    """续传结果和从头重试的结果都不对：不再重试该源，也不安装或缓存坏文件。"""
    run = box.run(rules={NPM: "drop:half", GHFAST: "corrupt"})
    assert run.rc == 3
    assert run.hosts() == ["registry.npmmirror.com"] * 2 + ["ghfast.top"] * 2 + [
        "gh-proxy.com", "github.moeyy.xyz", "github.com",
    ]
    assert run.offsets() == [0, GZ_HALF, GZ_HALF, 0, 0, 0, 0]
    assert not box.dest.exists()
    assert not box.cache.exists()
    assert not box.work.exists()
    assert "sha256 不符" in run.err


def test_exhausted_sources_is_reported_without_error_marker(box):
    """「各源全部失败」是调用方会接住并回退的正常分支：退出码 3，日志只有 WARN。"""
    run = box.run()
    assert run.rc == 3
    assert "换下一个源" in run.err
    assert "ERROR:" not in run.out + run.err
    assert "[ERROR]" not in run.out + run.err
    assert box.dest.exists() is False
    assert not box.work.exists()


def test_failed_license_download_leaves_no_partial_install(box):
    license_rule = NPM + "-/binary/ffmpeg-static/b6.1.1/linux-x64.LICENSE"
    run = box.run(rules={license_rule: "dns", NPM: "ok"})
    assert run.rc == 3
    assert run.hosts() == ["registry.npmmirror.com"]
    assert run.hosts(".LICENSE") == ["registry.npmmirror.com", "ghfast.top", "gh-proxy.com",
                                     "github.moeyy.xyz", "github.com"]
    assert box.dest.exists() is False
    # 没装成就不能把 29MB 的下载物留在镜像层里
    assert not box.work.exists()


def test_unreachable_source_is_waited_for_once(box):
    """首个源连不上（一个字节都没收到）：许可文本不在它上面再等一次连接超时。"""
    run = box.run(rules={GHFAST + "rel/": "dns", NPM + "-/binary/ffmpeg-static/b6.1.1": "ok"}, env={
        "FFMPEG_MIRRORS": f"{GHFAST}rel/ {NPM}-/binary/ffmpeg-static/b6.1.1"})
    assert run.rc == 0, run.err
    assert run.hosts() == ["ghfast.top", "registry.npmmirror.com"]
    assert run.hosts(".LICENSE") == ["registry.npmmirror.com"]
    assert "跳过 https://ghfast.top/rel（本轮连接失败）" in run.out
    assert box.dest.read_bytes() == FAKE_X64


@pytest.mark.parametrize("mode", ["dns", "http:404"])
def test_no_bytes_received_is_not_a_shell_error(box, mode):
    """连接失败或 HTTP 错误时 curl 不落盘：统计已收字节数不能冒出 shell 的「文件不存在」。"""
    run = box.run(rules={"https://a.example/rel": mode}, env={"FFMPEG_MIRRORS": "https://a.example/rel"})
    assert run.rc == 3
    assert "No such file or directory" not in run.out + run.err
    assert "已收到 0 字节" in run.err


# ------------------------------------------------------------------- 缓存 ---

def test_cache_hit_skips_download_entirely(box):
    box.cache.mkdir()
    (box.cache / "ffmpeg-linux-x64.gz").write_bytes(box.assets["ffmpeg-linux-x64.gz"])
    (box.cache / "linux-x64.LICENSE").write_bytes(box.assets["linux-x64.LICENSE"])
    run = box.run(rules={NPM: "ok"})
    assert run.rc == 0, run.err
    assert run.calls == []
    assert run.out.count("跳过下载") == 2
    assert box.dest.read_bytes() == FAKE_X64
    assert box.license.read_bytes() == box.assets["linux-x64.LICENSE"]


def test_stale_cache_entry_is_replaced(box):
    box.cache.mkdir()
    (box.cache / "ffmpeg-linux-x64.gz").write_bytes(b"stale bytes from an older release")
    (box.cache / "linux-x64.LICENSE").write_bytes(box.assets["linux-x64.LICENSE"])
    run = box.run(rules={NPM: "ok"})
    assert run.rc == 0, run.err
    # 只重下已过期的那个文件
    assert run.hosts() == ["registry.npmmirror.com"]
    assert run.hosts(".LICENSE") == []
    assert (box.cache / "ffmpeg-linux-x64.gz").read_bytes() == box.assets["ffmpeg-linux-x64.gz"]
    assert "锁定版本已变化" in run.err


def test_successful_download_backfills_cache(box):
    run = box.run(rules={NPM: "ok"})
    assert run.rc == 0, run.err
    assert sorted(p.name for p in box.cache.iterdir()) == ["ffmpeg-linux-x64.gz", "linux-x64.LICENSE"]
    assert (box.cache / "ffmpeg-linux-x64.gz").read_bytes() == box.assets["ffmpeg-linux-x64.gz"]
    # 回填的文件下一次直接命中：各源都已不可用也照样装得上
    second = box.run()
    assert second.rc == 0, second.err
    assert second.calls == []


def test_unwritable_cache_does_not_fail_the_install(box):
    box.cache.write_bytes(b"not a directory")
    run = box.run(rules={NPM: "ok"})
    assert run.rc == 0, run.err
    assert "写入构建缓存" in run.err
    assert box.dest.read_bytes() == FAKE_X64


def test_without_cache_dir_nothing_is_cached(box):
    run = box.run(rules={NPM: "ok"}, cache=False)
    assert run.rc == 0, run.err
    assert not box.cache.exists()
    assert not box.work.exists()


# ------------------------------------------------------------- 架构与退出码 ---

def test_arm64_downloads_arm64_assets(box):
    run = box.run(rules={NPM: "ok"}, arch="arm64")
    assert run.rc == 0, run.err
    assert [urlsplit(c["url"]).path.rsplit("/", 1)[1] for c in run.calls] == [
        "ffmpeg-linux-arm64.gz", "linux-arm64.LICENSE"]
    assert box.dest.read_bytes() == FAKE_ARM64
    assert box.license.read_bytes() == LICENSE_BYTES


def test_arch_defaults_to_dpkg(box):
    run = box.run(rules={NPM: "ok"}, env={"STUB_DPKG_ARCH": "arm64"})
    assert run.rc == 0, run.err
    assert run.hosts(".gz") == ["registry.npmmirror.com"]
    assert run.calls[0]["url"].endswith("/ffmpeg-linux-arm64.gz")


def test_unsupported_arch_exits_1(box):
    run = box.run(arch="i386")
    assert run.rc == 1
    assert run.calls == []
    assert "ERROR: 不支持的 ffmpeg 架构 i386" in run.err
    assert "[ERROR]" not in run.err


@pytest.mark.parametrize("printed", ["6.1.1", "7.0.22", "7.0.2.1"])
def test_version_mismatch_exits_1(tmp_path, printed):
    """sha256 只证明「下载到了锁定的文件」；二进制真实版本由 FFMPEG_VERSION 单独断言。

    静态包首行是 "ffmpeg version 7.0.2-static https://..."（版本号后直接跟后缀），
    断言既不能要求版本号后是空格，也不能让 7.0.2 误配 7.0.22。
    """
    other = Sandbox(tmp_path / printed)
    fake = FAKE_X64.replace(b"version 7.0.2", f"version {printed}".encode())
    other.assets["ffmpeg-linux-x64.gz"] = _gz(fake)
    (other.content / "ffmpeg-linux-x64.gz").write_bytes(_gz(fake))
    other.write_lock()
    run = other.run(rules={NPM: "ok"})
    assert run.rc == 1
    assert "ERROR: 静态 ffmpeg 版本与锁定值 7.0.2 不符" in run.err
    assert not other.work.exists()


def test_incomplete_lock_file_exits_1(box):
    box.lock.write_text("FFMPEG_TAG=b6.1.1\nFFMPEG_VERSION=7.0.2\n", encoding="utf-8", newline="\n")
    run = box.run(rules={NPM: "ok"})
    assert run.rc == 1
    assert run.calls == []
    assert "不完整" in run.err


def test_usage_errors(box):
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(("FFMPEG_", "APT_MIRROR"))}
    assert subprocess.run([BASH, str(box.script)], env=base_env, capture_output=True).returncode == 2
    assert subprocess.run([BASH, str(box.script), "--bogus"], env=base_env,
                          capture_output=True).returncode == 2
    # 锁定文件路径不存在是配置错误，不是「下载失败」：不得触发发行版包回退
    assert subprocess.run([BASH, str(box.script), "--version-file", str(box.bin / "missing")],
                          env=base_env, capture_output=True).returncode == 1


def test_script_never_prints_bracketed_error_marker():
    """构建日志里带方括号的 ERROR 标记会被应用中心失败弹窗误收（#109）。"""
    assert "[ERROR]" not in SCRIPT.read_text(encoding="utf-8")
