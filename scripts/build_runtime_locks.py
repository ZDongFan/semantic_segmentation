"""维护者使用 uv 和 packaging 为 CPython 3.12 生成平台候选锁。"""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile

from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

ROOT = Path(__file__).resolve().parents[1] / "land_cover_classification"
RT = ROOT / "vendor/sam_runtime"
MODES = ("cpu", "cu126", "cu128")
PLATFORMS = {"windows-x86_64": "windows", "linux-x86_64": "x86_64-manylinux_2_35"}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@lru_cache(None)
def fetch(url):
    return subprocess.check_output(["curl", "-fsSL", "--retry", "3", "--max-time", "45", url]).decode()


@lru_cache(None)
def tags(platform):
    platforms = ["win_amd64"] if platform.startswith("windows") else [
        f"manylinux_2_{n}_x86_64" for n in range(35, 4, -1)] + [
            "manylinux2014_x86_64", "manylinux2010_x86_64", "manylinux1_x86_64"]
    return list(cpython_tags((3, 12), ["cp312"], platforms)) + list(
        compatible_tags((3, 12), "cp312", platforms))


def resolve(platform, requirement):
    name, version = requirement.split("==")
    if name in ("torch", "torchvision"):
        mode = version.split("+")[1]
        index = f"https://download.pytorch.org/whl/{mode}/{name}/"
        suffix = "win_amd64" if platform.startswith("windows") else "manylinux_2_28_x86_64"
        filename = f"{name}-{version}-cp312-cp312-{suffix}.whl"
        sha, = re.findall(re.escape(filename) + r"#sha256=([a-f0-9]{64})", fetch(index).replace("%2B", "+"))
        url, = re.findall('href="([^"]+/' + re.escape(filename) + ')#sha256=', fetch(index).replace("%2B", "+"))
        headers = subprocess.check_output(["curl", "-fsSIL", "--retry", "2", "--max-time", "30",
                                           url.replace("+", "%2B")]).decode()
        sizes = re.findall(r"(?im)^content-length: *(\d+)", headers)
        return sha, int(sizes[-1]) if sizes else 0
    data = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
    wheels = {tag: item for item in data["urls"] if not item["yanked"] and item["filename"].endswith(".whl")
              for tag in parse_wheel_filename(item["filename"])[3]}
    for tag in tags(platform):
        if tag in wheels:
            item = wheels[tag]
            return item["digests"]["sha256"], item["size"]
    raise ValueError(f"{platform} 无兼容 wheel {requirement}")


def build():
    manifest = dict(version="1.0.0-rc1", plugin="1.0.0-rc1", python="3.12.12", abi="cp312",
                    build="20251014", platforms={}, assets={}, wheels={})
    assets = [ROOT / "sam3_keys.json", RT / "assets/clip.gz"]
    for path, source in zip(assets, ["https://github.com/huggingface/transformers/tree/v5.5.0/src/transformers/models/sam3_video",
                                     "https://github.com/openai/CLIP/blob/main/clip/bpe_simple_vocab_16e6.txt.gz"]):
        manifest["assets"][path.relative_to(ROOT).as_posix()] = dict(source=source, sha256=digest(path))
    local = {}
    for file in sorted((RT / "wheels").glob("*.whl")):
        name, version, _, _ = parse_wheel_filename(file.name)
        with zipfile.ZipFile(file) as archive:
            if not file.name.endswith("-py3-none-any.whl") or any(
                    re.search(r"\.(dll|so|exe|pyd|dylib)(\.|$)", n, re.I) for n in archive.namelist()):
                raise ValueError(file)
        data = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
        source, = [item for item in data["urls"] if item["packagetype"] == "sdist"]
        manifest["wheels"][file.name] = dict(source=source["url"], source_sha256=source["digests"]["sha256"],
                                             sha256=digest(file))
        local[f"{name}=={version}"] = digest(file)

    for platform, target in PLATFORMS.items():
        windows = platform.startswith("windows")
        script = (RT / ("create_sam_venv.bat" if windows else "create_sam_venv.sh")).read_text("utf8")
        asset = re.search(r"cpython-3\.12\.12\+20251014-x86_64-.*?install_only.tar.gz", script)[0]
        sha = re.search(r"[a-f0-9]{64}", script)[0]
        base = "https://github.com/astral-sh/python-build-standalone/releases/download/20251014/"
        info = dict(archive=asset, sha256=sha, url=base + asset.replace("+", "%2B"), locks={})
        if not windows:
            info["glibc"] = "2.35"
        manifest["platforms"][platform] = info
        matrix = {}
        for mode in MODES:
            output = subprocess.check_output([
                "uv", "pip", "compile", str(RT / "requirements-sam.txt"), "--python-version", "3.12.12",
                "--python-platform", target, "--default-index", "https://pypi.org/simple",
                "--torch-backend", mode, "--find-links", str(RT / "wheels"), "--only-binary", ":all:",
                "--no-annotate", "--no-header", "--system-certs"], text=True)
            matrix[mode] = set(output.splitlines())
        common = set.intersection(*matrix.values())
        packages = sorted(set.union(*matrix.values()) - local.keys())
        with ThreadPoolExecutor(8) as pool:
            pins = dict(zip(packages, pool.map(lambda req: resolve(platform, req), packages)))
        for mode, group in dict(common=common, **matrix).items():
            group = group if mode == "common" else group - common
            path = RT / "locks" / platform / (mode + ".txt")
            path.parent.mkdir(exist_ok=True, parents=True)
            lines = []
            for req in sorted(group):
                sha = local[req] if req in local else pins[req][0]
                lines.append(f"{req} --hash=sha256:{sha}\n")
            path.write_bytes("".join(lines).encode())
            info["locks"][mode] = dict(file=path.relative_to(RT).as_posix(), sha256=digest(path),
                                       download_bytes=sum(pins[r][1] for r in group if r in pins),
                                       size_known=all(pins[r][1] for r in group if r in pins))
    (RT / "runtime_manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode())


if __name__ == "__main__":
    build()
