#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""供两个创建入口复用的独立 venv 创建、安装与验证逻辑。"""

import argparse
import hashlib
import tempfile
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import platform
import queue
import signal
import threading
import time
import traceback
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit
import subprocess
import sys

DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
CPU_INDEX = "https://download.pytorch.org/whl/cpu"
CUDA_CANDIDATES = [((12, 8), "cu128"), ((12, 6), "cu126"),
                   ((12, 4), "cu124"), ((12, 1), "cu121"), ((11, 8), "cu118")]
HERE = Path(__file__).resolve().parent
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TORCH_INFO = (
    "import json, torch, torchvision; "
    "print(json.dumps(dict(torch=torch.__version__, torchvision=torchvision.__version__, "
    "cuda_runtime=torch.version.cuda, cuda_available=torch.cuda.is_available())))"
)


def clean_environment(environ):
    """统一清理安装、依赖探测和推理进程继承的 QGIS 环境。"""
    env = dict(environ)
    roots = [env.get(key, "") for key in ("QGIS_PREFIX_PATH", "OSGEO4W_ROOT")]
    for key in list(env):
        upper = key.upper()
        if upper.startswith(("PYTHON", "GDAL_", "PROJ_", "DYLD_")) or upper in (
                "QGIS_PREFIX_PATH", "OSGEO4W_ROOT", "VIRTUAL_ENV", "GEOTIFF_CSV",
                "LD_LIBRARY_PATH", "LD_PRELOAD", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
            env.pop(key, None)
    parts = []
    for part in env.get("PATH", "").split(os.pathsep):
        normalized = part.replace("\\", "/").lower()
        if any(word in normalized for word in ("qgis", "osgeo4w")):
            continue
        if any(root and inside(part, root) for root in roots):
            continue
        if part:
            parts.append(part)
    env["PATH"] = os.pathsep.join(parts)
    env.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
               PYTHONNOUSERSITE="1", PYTHONUTF8="1", PYTHONUNBUFFERED="1",
               PYTHONIOENCODING="utf-8:backslashreplace")
    return env


def redact(text):
    """隐藏 URL 的认证、路径和查询凭据，保留主机及其余诊断。"""
    def mask(match):
        try:
            url = urlsplit(match.group())
            return urlunsplit((url.scheme, url.hostname or "[host]", "/[redacted]", "", ""))
        except ValueError:
            return "[redacted URL]"
    return re.sub(r"(?:https?|socks5h?|socks4)://[^\s<>\"']+", mask, text)


class LogStream:
    """将脱敏后的输出同时写入终端及日志文件。"""

    def __init__(self, stream, logfile):
        self.stream, self.logfile = stream, logfile

    def write(self, text):
        text = redact(text)
        self.stream.write(text)
        self.stream.flush()
        if self.logfile:
            self.logfile.write(text)
            self.logfile.flush()
        return len(text)

    def flush(self):
        self.stream.flush()
        if self.logfile:
            self.logfile.flush()


def check_cancelled():
    """界面通过文件协作取消，保留环境及诊断，不进行修复。"""
    cancel = os.environ.get("LCC_CANCEL_FILE")
    if cancel and Path(cancel).exists():
        raise InterruptedError("Installation cancelled by user; incomplete directories retained.")


def general_environment(environ):
    """保留用户通用索引；日志只报告来源，不输出可能含凭据的 URL。"""
    env = clean_environment(environ)
    source = "user-provided index" if env.get("PIP_INDEX_URL") else "default Tsinghua mirror"
    env["PIP_INDEX_URL"] = env.get("PIP_INDEX_URL") or DEFAULT_INDEX
    return env, source


def torch_environment(environ):
    """仅为 PyTorch 清除 pip 来源配置，禁用所有层级配置文件。"""
    env = dict(environ)
    for key in list(env):
        if key.upper().startswith("PIP_"):
            env.pop(key)
    env["PIP_CONFIG_FILE"] = os.devnull
    return env


def run(command, env, capture=False):
    """流式保留 stdout/stderr；静默安装期间也响应取消。"""
    check_cancelled()
    lines, pending = [], queue.Queue()
    previous_bytes, previous_time = 0, time.monotonic()
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace",
                          creationflags=HIDDEN, start_new_session=(os.name != "nt")) as process:
        def read_output():
            for line in process.stdout:
                pending.put(line)
            pending.put(None)
        threading.Thread(target=read_output, daemon=True).start()
        try:
            while True:
                check_cancelled()
                try:
                    line = pending.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line is None:
                    break
                progress = re.fullmatch(r"Progress (\d+) of (\d+)\s*", line)
                if capture:
                    lines.append(line)
                elif progress:
                    current, total = map(int, progress.groups())
                    now = time.monotonic()
                    rate = max(0, current - previous_bytes) / max(now - previous_time, 0.01)
                    print(f"[download] {current} {total} {rate / 2**20:.1f}", flush=True)
                    previous_bytes, previous_time = current, now
                else:
                    print(redact(line), end="", flush=True)
            code = process.wait()
        except BaseException:
            if os.name == "nt":
                subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=HIDDEN)
            else:
                # 整个进程组包含 pip 构建子进程，取消后不能继续写入环境。
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
    output = "".join(lines)
    if code:
        if capture:
            print(redact(output), end="", flush=True)
        raise RuntimeError("Subprocess failed (exit {}): {}. See original output above.".format(code, command[0]))
    return output if capture else None


def inside(path, parent):
    """比较解析后的目录，避免符号链接绕过目标保护。"""
    path, parent = Path(path).resolve(), Path(parent).resolve()
    return path == parent or parent in path.parents


def probe(target, link):
    """检查固定独立解释器及创建 venv 必需的标准库。"""
    print("Python: {}\nVersion: {}".format(sys.executable, sys.version), flush=True)
    if sys.maxsize <= 2**32:
        raise RuntimeError("需要 64 位 Python 解释器")
    if sys.version_info[:3] != (3, 12, 12) or sys.prefix != sys.base_prefix:
        raise RuntimeError("Base interpreter must be standalone CPython 3.12.12.")
    if any(inside(sys.executable, path) for path in (target, link)):
        raise RuntimeError("Base Python must be outside the venv.")
    import ssl
    import sqlite3
    import venv
    import ensurepip
    ssl.create_default_context()
    with sqlite3.connect(":memory:") as db:
        assert db.execute("select 40 + 2").fetchone()[0] == 42


def validate_target(target, link):
    """拒绝危险目录、相互包含以及指向其他环境的固定入口。"""
    for path in (target, link):
        resolved = path.resolve()
        protected = [Path.home(), Path.cwd(), Path(__file__).parent, Path(sys.base_prefix)]
        if resolved == Path(resolved.anchor) or any(inside(item, resolved) for item in protected):
            raise RuntimeError("Unsafe runtime path: {}".format(path))
    if target.resolve() != link.resolve():
        if inside(target, link) or inside(link, target):
            raise RuntimeError("Runtime paths must not contain one another.")
        if os.path.lexists(link):
            raise RuntimeError("Fixed entry already points to another location: {} -> {}".format(link, link.resolve()))


@contextmanager
def installation_lock(target):
    """原子创建目标旁的锁目录，绝不移除其他安装持有的锁。"""
    lock = target.parent / ("." + target.name + ".install-lock")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock.mkdir()
    except FileExistsError:
        raise RuntimeError("Another installation or interrupted lock exists: {}".format(lock))
    try:
        (lock / "owner.txt").write_text(str(os.getpid()), encoding="utf-8")
        yield
    finally:
        (lock / "owner.txt").unlink()
        lock.rmdir()


def venv_python(target):
    """返回目标平台的 venv 解释器。"""
    return str(target / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))


def check_venv(target):
    """拒绝不完整环境和继承系统包的环境，保留原目录。"""
    cfg = (target / "pyvenv.cfg").read_text(encoding="utf-8")
    if not re.search(r"^include-system-site-packages\s*=\s*false\s*$", cfg, re.M | re.I):
        raise RuntimeError("venv must set include-system-site-packages=false: {}".format(target))
    if not Path(venv_python(target)).is_file():
        raise RuntimeError("Incomplete venv: {}".format(target))


def create_venv(target, link, env):
    """解释器和 venv 从一开始就放在最终位置，不覆盖已有目录。"""
    validate_target(target, link)
    if os.path.lexists(target):
        raise RuntimeError("Existing venv retained; validation only is allowed: {}".format(target))
    target.mkdir(parents=True)
    print("[stage] 正在创建独立环境： {}".format(target), flush=True)
    run([sys.executable, "-m", "venv", str(target)], env)
    check_venv(target)
    return venv_python(target)


def cuda_indexes(env):
    """沿用驱动能力对应的官方 CUDA wheel 候选顺序。"""
    if env.get("SAM_TORCH_CUDA_INDEX"):
        return [env["SAM_TORCH_CUDA_INDEX"]]
    if env.get("SAM_TORCH_CUDA_INDEXES"):
        return env["SAM_TORCH_CUDA_INDEXES"].split()
    version = (99, 99)
    try:
        output = subprocess.run(["nvidia-smi"], env=env, creationflags=HIDDEN, timeout=10, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding="utf-8", errors="replace").stdout
        match = re.search(r"CUDA Version:\s*(\d+)\.(\d+)", output)
        if match:
            version = tuple(map(int, match.groups()))
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ["https://download.pytorch.org/whl/" + name
            for required, name in CUDA_CANDIDATES if version >= required]


def torch_info(python, env):
    """读取安装版本与真实 CUDA 状态。"""
    output = run([python, "-c", TORCH_INFO], env, capture=True)
    info = json.loads(output.strip().splitlines()[-1])
    print("PyTorch: " + json.dumps(info), flush=True)
    return info


def torch_packages(env):
    """仅接受包及版本约束，防止覆盖专用索引或注入安装选项。"""
    packages = shlex.split(env.get("SAM_TORCH_PACKAGES") or "torch torchvision")
    pattern = r"(?:torch|torchvision)(?:(?:===|==|~=|!=|>=|<=|>|<)[A-Za-z0-9.*+!_-]+(?:,(?:==|~=|!=|>=|<=|>|<)[A-Za-z0-9.*+!_-]+)*)?"
    if len(packages) != 2 or not all(re.fullmatch(pattern, item) for item in packages):
        raise RuntimeError("SAM_TORCH_PACKAGES accepts torch and torchvision package/version requirements only.")
    if {re.split(r"[=~!<>]", item)[0] for item in packages} != {"torch", "torchvision"}:
        raise RuntimeError("SAM_TORCH_PACKAGES must specify both torch and torchvision.")
    return packages


def install_torch(python, env):
    """保留 macOS 独立的官方 PyPI 安装路径。"""
    packages = torch_packages(env)
    isolated = torch_environment(env)
    if sys.platform == "darwin":
        if env.get("SAM_TORCH_CUDA_INDEX") or env.get("SAM_TORCH_CUDA_INDEXES") or re.search(r"/cu[0-9]+(?:/|$)", env.get("SAM_TORCH_CPU_INDEX", "")):
            raise RuntimeError("CUDA-specific indexes are not applicable to macOS.")
        print("macOS: official PyPI Torch wheels; CPU validation; SAM2 CUDA extension disabled.", flush=True)
        if platform.machine() == "x86_64":
            raise RuntimeError(
                "Dependency conflict on macOS Intel: official Torch x86_64 wheels stop at 2.2.2; "
                "SAM2 1.1.0 requires torch>=2.5.1 and torchvision>=0.20.1. "
                "No compatible official wheel combination. Python is available, full AI environment is unsupported.")
        run([python, "-m", "pip", "--isolated", "install", "--only-binary=:all:"] +
            packages + ["--index-url", "https://pypi.org/simple"], isolated)
        return "cpu", torch_info(python, env)
    raise RuntimeError("Windows/Linux 必须使用已锁定的安装清单")


def verify_torch(before, after, mode):
    """禁止通用依赖替换专用 wheel，并保留最终 CUDA 校验。"""
    if any(before[key] != after[key] for key in ("torch", "torchvision", "cuda_runtime")):
        raise RuntimeError("General dependencies replaced PyTorch. Resolve the version conflict using SAM_TORCH_PACKAGES.")
    if mode == "cuda" and not (after["cuda_runtime"] and after["cuda_available"]):
        raise RuntimeError("Expected CUDA PyTorch, but CUDA is unavailable after dependency installation.")


def manifest():
    return json.loads((HERE / "runtime_manifest.json").read_text("utf8"))


def platform_key(system, machine, bits, libc=""):
    if bits != 64 or machine.lower() not in ("amd64", "x86_64") or system not in ("Windows", "Linux"):
        raise RuntimeError(f"当前平台 {system} {machine} {bits} 位不支持此安装清单")
    if system == "Linux" and (not re.fullmatch(r"\d+\.\d+", libc) or tuple(map(int, libc.split("."))) < (2, 35)):
        raise RuntimeError("Linux 候选环境要求 glibc 2.35 或更新版本")
    return system.lower() + "-x86_64"


def local_platform():
    libc, version = platform.libc_ver()
    return platform_key(platform.system(), platform.machine(), 64 if sys.maxsize > 2**32 else 32,
                        version if libc == "glibc" else "")


def check_regular_file(path):
    if path.is_symlink() or not path.is_file() or getattr(path.stat(), "st_file_attributes", 0) & 1024:
        raise ValueError(f"拒绝异常文件 {path}")


def checksum(path):
    check_regular_file(path)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(2**20):
            check_cancelled()
            digest.update(chunk)
    return digest.hexdigest()


def locked_rows(info):
    """仅将依赖锁的 CRLF 还原为生成时的 LF，直接解析通过校验的字节。"""
    relative = Path(info["file"])
    if relative.parts[:1] != ("locks",) or ".." in relative.parts or relative.suffix != ".txt":
        raise ValueError(f"无效依赖锁路径 {relative}")
    path = HERE / relative
    check_regular_file(path)
    check_cancelled()
    content = path.read_bytes().replace(b"\r\n", b"\n")
    actual = hashlib.sha256(content).hexdigest()
    if actual != info["sha256"]:
        raise ValueError(
            f"依赖锁校验失败 {path}，清单预期 SHA-256 {info['sha256']}，标准化后实际 SHA-256 {actual}。"
            "文件可能已损坏或与当前运行环境清单版本不一致。"
        )
    rows = content.decode("utf8").splitlines()
    if not rows or not all(re.fullmatch(r"[\w-]+==[\w.+-]+ --hash=sha256:[a-f0-9]{64}", r) for r in rows):
        raise ValueError(f"无效依赖锁 {path}")
    return rows


def check_cache(folder, rows):
    """下载前拒绝损坏缓存，下载后逐项确认所有文件的内容。"""
    remaining = {row.rsplit(":", 1)[1]: row for row in rows}
    for path in folder.iterdir():
        if path.suffix != ".whl" or not remaining.pop(checksum(path), None):
            raise ValueError(f"缓存文件与锁不符，已停止并保留 {path}")
    return list(remaining.values())


def locked_pip(python, env, rows, args):
    if not rows:
        return
    with tempfile.TemporaryDirectory() as temp:
        pins = Path(temp) / "locked.txt"
        pins.write_text("\n".join(rows) + "\n", encoding="utf8")
        run([python, "-m", "pip", "--isolated", "--disable-pip-version-check"] + args +
            ["--only-binary=:all:", "--no-deps", "--require-hashes", "-r", str(pins)], torch_environment(env))


def prepare_wheels(python, env, key, group, index=None):
    data = manifest()
    info = data["platforms"][key]["locks"][group]
    rows = locked_rows(info)
    local = set()
    if group == "common":
        for filename, asset in data["wheels"].items():
            if checksum(HERE / "wheels" / filename) != asset["sha256"]:
                raise ValueError(f"预置 wheel 损坏 {filename}")
            local.add(asset["sha256"])
    remote = [r for r in rows if r.rsplit(":", 1)[1] not in local]
    folder = HERE
    for part in ("downloads", key, group + "-" + info["sha256"][:16]):
        folder = folder / part
        folder.mkdir(exist_ok=True)
        if folder.is_symlink() or getattr(folder.stat(), "st_file_attributes", 0) & 1024:
            raise ValueError(f"拒绝链接缓存目录 {folder}")
    missing = check_cache(folder, remote)
    for torch_only, source in [(False, env["PIP_INDEX_URL"]), (True, index)]:
        needed = [r for r in missing if r.startswith(("torch==", "torchvision==")) == torch_only]
        if not needed:
            continue
        if not source or urlsplit(source).scheme != "https":
            raise ValueError("依赖索引必须使用 HTTPS")
        print(f"[stage] 下载并校验 {group} 依赖，共 {len(needed)} 项", flush=True)
        locked_pip(python, env, needed, ["download", "--progress-bar", "raw", "--retries", "3", "--dest", str(folder),
                                        "--index-url", source])
    if missing and check_cache(folder, remote):
        raise RuntimeError("依赖下载不完整")
    return rows, folder


def candidates(env, nvidia, locks):
    """仅尝试清单中有锁的 CUDA 组合，保留自定义镜像优先级。"""
    requested = env.get("SAM_TORCH_CUDA_INDEX") or env.get("SAM_TORCH_CUDA_INDEXES")
    if nvidia:
        for index in cuda_indexes(env):
            mode = urlsplit(index).path.rstrip("/").split("/")[-1]
            if mode in ("cu126", "cu128") and mode in locks:
                yield mode, index
            elif requested:
                raise ValueError("自定义 CUDA 索引路径应以已锁定的 cu128 或 cu126 结尾")
    yield "cpu", env.get("SAM_TORCH_CPU_INDEX") or CPU_INDEX


def compatible_packages(requested, info):
    pins = [r.split()[0] for r in locked_rows(info) if r.startswith(("torch==", "torchvision=="))]
    return all(any(item in (p, p.split("+")[0], p.split("==")[0]) for p in pins) for item in requested)


def install_dependencies(python, target, env):
    """仅全新环境执行。离线安装禁止解析额外依赖，失败的 GPU 候选可回退。"""
    if sys.platform == "darwin":
        return install_mac_dependencies(python, target, env)
    key = local_platform()
    env, source = general_environment(env)
    locks = manifest()["platforms"][key]["locks"]
    nvidia = bool(shutil.which("nvidia-smi", path=env.get("PATH")) or Path("/proc/driver/nvidia").is_dir())
    options = list(candidates(env, nvidia, locks))
    requested = torch_packages(env)
    options = [(group, url) for group, url in options if compatible_packages(requested, locks[group])]
    if not options:
        raise ValueError("SAM_TORCH_PACKAGES 与当前平台候选锁版本冲突")
    total = locks["common"]["download_bytes"] + locks[options[0][0]]["download_bytes"]
    if shutil.disk_usage(target).free < max(2**31, total * 3):
        raise ValueError("运行环境磁盘空间不足，请预留约 {:.1f} GiB".format(total * 3 / 2**30))
    common, folder = prepare_wheels(python, env, key, "common")
    print("[stage] 离线安装构建工具与影像、地理空间依赖", flush=True)
    later = ("sam2==", "transformers==", "segmentation-models-pytorch==", "timm==")
    args = ["install", "--no-index", "--find-links", str(folder), "--find-links", str(HERE / "wheels")]
    locked_pip(python, env, [r for r in common if not r.startswith(later)], args)
    for group, index in options:
        mode = "cpu" if group == "cpu" else "cuda"
        try:
            rows, cache = prepare_wheels(python, env, key, group, index)
            print(f"[stage] 安装并验证 PyTorch {group}", flush=True)
            locked_pip(python, env, rows, ["install", "--no-index", "--find-links", str(cache)])
            before = torch_info(python, env)
            if mode == "cuda":
                verify_torch(before, before, mode)
                run([python, "-c", "import torch,torchvision; x=torch.ones(8,device='cuda'); "
                     "assert (x+x).sum().item()==16; "
                     "assert torchvision.ops.nms(x[:4].view(1,4),x[:1],0.5).numel()==1; torch.cuda.synchronize()"], env)
            elif before["cuda_runtime"]:
                raise RuntimeError("CPU 构建异常")
            break
        except (RuntimeError, json.JSONDecodeError) as exc:
            if mode == "cpu":
                raise
            print(f"{group} 验证失败，尝试下一候选或 CPU。{exc}", flush=True)
    else:
        raise RuntimeError("所有指定 CUDA 构建均不可用，版本限制排除了 CPU 构建。")
    print("[stage] 离线安装主模型、SAM2 和 SAM3 组件", flush=True)
    locked_pip(python, env, [r for r in common if r.startswith(later)], args)
    if (mode == "cuda" and env.get("SAM2_BUILD_CUDA") == "1" and shutil.which("nvcc") and
            (shutil.which("cl" if os.name == "nt" else "gcc") or shutil.which("clang"))):
        asset = manifest()["wheels"]["sam2-1.1.0-py3-none-any.whl"]
        run([python, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "--no-cache-dir",
             "--force-reinstall", asset["source"] + "#sha256=" + asset["source_sha256"]], torch_environment(env))
    verify_torch(before, torch_info(python, env), mode)
    run([python, "-m", "pip", "check"], env)
    return source, mode


def install_mac_dependencies(python, target, env):
    """先装专用 wheel，再用精确约束安装通用包，冲突时让 pip 明确失败。"""
    env, source = general_environment(env)
    print("General dependencies: " + source, flush=True)

    def general(arguments):
        try:
            run([python, "-m", "pip", "install", "--index-url", env["PIP_INDEX_URL"]] + arguments, env)
        except RuntimeError:
            print("General dependency installation failed. Check compatibility/network; "
                  "set PIP_INDEX_URL=https://pypi.org/simple or another trusted mirror and retry.", flush=True)
            raise

    print("[stage] Installing pip build tools", flush=True)
    general(["--upgrade", "pip", "setuptools", "wheel"])
    print("[stage] Installing Torch/torchvision", flush=True)
    mode, before = install_torch(python, env)
    constraints = target / "torch-constraints.txt"
    constraints.write_text("torch=={}\ntorchvision=={}\n".format(before["torch"], before["torchvision"]), encoding="utf-8")
    env["SAM2_BUILD_CUDA"] = "0"
    print("SAM2_BUILD_CUDA=" + env["SAM2_BUILD_CUDA"], flush=True)
    # 复用已安装的构建工具与专用 PyTorch，避免隔离构建从通用源另装 torch。
    env["PIP_CONSTRAINT"] = str(constraints)
    print("[stage] Installing shared dependencies with exact Torch constraints", flush=True)
    packages = [p for p in (HERE / "requirements-sam.txt").read_text().splitlines()
                if not p.startswith(("torch", "pip", "setuptools", "wheel"))]
    general(["--no-build-isolation", "--constraint", str(constraints)] + packages)
    verify_torch(before, torch_info(python, env), mode)
    run([python, "-c", "import torch, torchvision, sam2, cv2, numpy, PIL, rasterio, scipy, yaml, timm, segmentation_models_pytorch; print('plugin runtime ok')"], env)
    run([python, "-m", "pip", "check"], env)
    return source, mode


def publish_link(target, link):
    """验证成功后才发布固定入口，失败时保留已创建的实体环境。"""
    if target.resolve() == link.resolve():
        return
    if os.name == "nt":
        # 通过环境传递路径，避免把用户目录拼入 PowerShell 命令文本。
        env = os.environ.copy()
        env["LCC_LINK"], env["LCC_TARGET"] = str(link), str(target)
        powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command",
                                 "New-Item -ItemType Junction -Path $env:LCC_LINK -Target $env:LCC_TARGET -ErrorAction Stop | Out-Null"], env=env, creationflags=HIDDEN)
        if result.returncode:
            print('Manual junction command: mklink /J "{}" "{}"'.format(link, target))
            raise RuntimeError("Failed to create runtime junction; physical venv retained.")
    else:
        link.symlink_to(target, target_is_directory=True)


def check_versions(torch_version):
    """逐项对照安装结果，旧环境只读诊断，不就地更新。"""
    from importlib import metadata
    locks = manifest()["platforms"][local_platform()]["locks"]
    group = torch_version.partition("+")[2]
    if group not in ("cpu", "cu126", "cu128"):
        raise RuntimeError(f"旧环境或未锁定的 Torch 构建 {torch_version}")
    errors = []
    for row in locked_rows(locks["common"]) + locked_rows(locks[group]):
        name, expected = row.split()[0].split("==")
        try:
            actual = metadata.version(name)
        except metadata.PackageNotFoundError:
            actual = "缺失"
        if actual != expected:
            errors.append(f"{name} 需要 {expected}，当前 {actual}")
    if errors:
        raise RuntimeError("依赖与候选锁不符，原环境保留。\n" + "\n".join(errors))


def functional_check(mode):
    """按 worker 的独立启动条件测试原生能力；不要求或下载模型。"""
    import ssl
    import sqlite3
    os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    sys.path.insert(0, str(HERE.parents[1]))
    import sam3_deps_check
    sam3_deps_check.check_assets()
    import numpy as np
    import torch
    import torchvision
    import cv2
    import PIL
    import scipy
    import yaml
    import timm
    import segmentation_models_pytorch
    if sys.platform != "darwin":
        check_versions(torch.__version__)
    from sam2.build_sam import build_sam2
    from rasterio.io import MemoryFile
    from rasterio.transform import from_origin
    from rasterio.warp import transform
    assert sys.version_info[:2] == (3, 12), sys.version
    assert sys.prefix != sys.base_prefix, "Expected isolated venv"
    ssl.create_default_context()
    with sqlite3.connect(":memory:") as db:
        assert db.execute("select 6 * 7").fetchone()[0] == 42
    data = np.arange(16, dtype=np.float32).reshape(4, 4)
    assert np.matmul(data, np.eye(4)).sum() == 120
    assert (torch.ones(4) * 2).sum().item() == 8
    boxes = torch.tensor([[0., 0., 2., 2.], [0., 0., 2., 2.]])
    assert torchvision.ops.nms(boxes, torch.tensor([0.9, 0.8]), 0.5).tolist() == [0]
    model = build_sam2("configs/sam2.1/sam2.1_hiera_t.yaml", ckpt_path=None, device="cpu")
    assert model is not None
    del model
    sam3_deps_check.check_api()
    sam3_deps_check.check_geo()
    print("SAM3 API、CLIP 离线分词、Shapely、Pyproj 和 GeoPackage 读写通过")
    with MemoryFile() as memory:
        with memory.open(driver="GTiff", width=4, height=4, count=1, dtype="float32",
                         crs="EPSG:4326", transform=from_origin(100, 30, 0.01, 0.01)) as ds:
            ds.write(data, 1)
        with memory.open() as ds:
            np.testing.assert_array_equal(ds.read(1), data)
    x, y = transform("EPSG:4326", "EPSG:3857", [100.], [30.])
    assert abs(x[0] - 11131949.079) < 1 and abs(y[0] - 3503549.844) < 1
    if mode == "cuda" or (mode == "auto" and torch.cuda.is_available()):
        assert (torch.ones(8, device="cuda") * 2).sum().item() == 16
        assert torchvision.ops.nms(boxes.cuda(), torch.tensor([0.9, 0.8], device="cuda"), 0.5).tolist() == [0]
        torch.cuda.synchronize()
        print("CUDA tensor operation: OK")
    print("SQLite, SSL, NumPy, Torch CPU, torchvision NMS, SAM2 build, Rasterio IO/CRS: OK")


def verify_environment(target, env, mode="auto"):
    """已有环境只执行完整验证；不修改包、不下载模型。"""
    print("[stage] 正在验证运行环境： {}".format(target), flush=True)
    check_venv(target)
    python = venv_python(target)
    run([python, str(Path(__file__).resolve()), "--functional-check", "--mode", mode], env)
    run([python, "-m", "pip", "check"], env)


def main():
    """由平台入口启动公共安装，或独立执行环境验收。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--target")
    parser.add_argument("--link")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--functional-check", action="store_true")
    parser.add_argument("--mode", choices=("auto", "cpu", "cuda"), default="auto")
    args = parser.parse_args()
    logfile = None
    if os.environ.get("LCC_LOG_PATH") and os.environ.get("LCC_LOG_CAPTURED") != "1":
        logfile = open(os.environ["LCC_LOG_PATH"], "a", encoding="utf-8")
    original = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = LogStream(sys.stdout, logfile), LogStream(sys.stderr, logfile)
    try:
        if args.functional_check:
            functional_check(args.mode)
            return 0
        if not args.target or not args.link:
            parser.error("--target and --link are required")
        target, link = Path(os.path.abspath(args.target)), Path(os.path.abspath(args.link))
        env = clean_environment(os.environ)
        # 子进程输出由当前进程统一落盘，避免一条日志写入两次。
        env["LCC_LOG_CAPTURED"] = "1"
        print("Target: {}\nFixed entry: {}".format(target, link), flush=True)
        validate_target(target, link)
        with installation_lock(target):
            if os.path.lexists(target):
                if (target / ".installing").exists():
                    raise RuntimeError("已有未完成环境，目录已保留，请人工检查。")
                verify_environment(target, env, args.mode)
            elif args.verify_only:
                raise RuntimeError("Missing venv: {}".format(target))
            else:
                check_cancelled()
                probe(target, link)
                python = create_venv(target, link, env)
                marker = target / ".installing"
                marker.touch(exist_ok=False)
                source, mode = install_dependencies(python, target, env)
                verify_environment(target, env, mode)
                check_cancelled()
                state = dict(version=manifest()["version"], mode=mode, source=source)
                (target / "runtime-state.json").write_text(json.dumps(state), encoding="utf8")
                marker.unlink()
                print("[stage] 已验证计算模式 " + mode.upper(), flush=True)
            check_cancelled()
            publish_link(target, link)
        print("[stage] Complete: {}. Models are provided externally.".format(link), flush=True)
        return 0
    except BaseException as exc:
        print(redact(traceback.format_exc()), file=sys.stderr, end="", flush=True)
        print("Runtime setup stopped: {}\nLog: {}".format(exc, os.environ.get("LCC_LOG_PATH", "terminal")), flush=True)
        return 130 if isinstance(exc, (KeyboardInterrupt, InterruptedError)) else 1
    finally:
        sys.stdout, sys.stderr = original
        if logfile:
            logfile.close()


if __name__ == "__main__":
    sys.exit(main())
