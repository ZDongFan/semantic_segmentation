"""按固定白名单和源码哈希检查候选包，解压前拒绝额外条目和链接。"""
import argparse
import configparser
import hashlib
import json
from pathlib import Path
import stat
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "land_cover_classification"
SRC = ROOT / PLUGIN
DIST = ROOT / "dist"
RT = "vendor/sam_runtime/"
ARCHIVE = "cpython-3.12.12+20251014-x86_64-pc-windows-msvc-install_only.tar.gz"
WHEELS = {
    "antlr4_python3_runtime-4.9.3-py3-none-any.whl", "efficientnet_pytorch-0.7.1-py3-none-any.whl",
    "iopath-0.1.10-py3-none-any.whl", "pretrainedmodels-0.7.4-py3-none-any.whl",
    "sam2-1.1.0-py3-none-any.whl",
}
DOCS = {
    "安装与使用说明.md": "docs/deployment.md", "模型放置说明.txt": "docs/models.txt",
    "常见问题及故障排查.md": "docs/troubleshooting.md", "兼容性与验收报告.md": "docs/compatibility.md",
    "第三方组件及许可说明.md": PLUGIN + "/" + RT + "NOTICE.txt",
}


def sha(path):
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def checked(path):
    for part in [path, *path.parents]:
        if part == ROOT:
            break
        if part.is_symlink() or getattr(part.lstat(), "st_file_attributes", 0) & 1024:
            raise ValueError(f"禁止打包链接或重解析点 {part}")
    return path


def sources():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(checked(SRC / "pb_tool.cfg"), encoding="utf-8-sig")
    modules = cfg["files"]["python_files"].split()
    if len(set(modules)) != len(modules) or set(modules) != {
            p.name for p in checked(SRC).glob("*.py") if p.name != "plugin_upload.py"}:
        raise ValueError("请核对顶层模块与 pb_tool.cfg 的白名单差异")
    files = modules + ["metadata.txt", "icon.png", "resources.qrc", "land_cover_classification_dialog_base.ui",
                       "sam3_keys.json", "i18n/af.ts"]
    files.extend(f"models/{s}/.gitkeep" for s in ("semantic_segmentation", "sam2", "sam3"))
    files.extend(RT + s for s in ("runtime_setup.py", "runtime_manifest.json", "create_sam_venv.bat",
                                  "create_sam_venv.sh", "requirements-sam.txt", "NOTICE.txt", "README.md",
                                  "assets/clip.gz", "wheels/.gitkeep", "cpython_packages/.gitkeep",
                                  "cpython_packages/" + ARCHIVE))
    files.extend(RT + "licenses/" + name + ".txt" for name in ("CLIP", "ANTLR", "PretrainedModels", "EfficientNet"))
    files.extend(RT + "wheels/" + name for name in WHEELS)
    lock_files = [f"{RT}locks/{os_name}-x86_64/{group}.txt" for os_name in ("windows", "linux")
                  for group in ("common", "cpu", "cu126", "cu128")]
    files.extend(lock_files)
    result = {name: checked(SRC / name) for name in files}
    result["LICENSE"] = checked(ROOT / "LICENSE")
    data = json.loads(result[RT + "runtime_manifest.json"].read_text("utf8"))
    if set(data["wheels"]) != WHEELS:
        raise ValueError("预置 wheel 清单异常")
    for wheel in WHEELS:
        with zipfile.ZipFile(result[RT + "wheels/" + wheel]) as archive:
            for member in archive.namelist():
                if member.lower().endswith((".pt", ".pth", ".onnx", ".safetensors", ".dll", ".so", ".pyd", ".exe")):
                    raise ValueError(f"基础 wheel 存在禁止成员 {member}")
    expected = {RT + "cpython_packages/" + ARCHIVE: data["platforms"]["windows-x86_64"]["sha256"]}
    expected.update({RT + "wheels/" + n: v["sha256"] for n, v in data["wheels"].items()})
    for name in ("sam3_keys.json", RT + "assets/clip.gz"):
        expected[name] = data["assets"][name]["sha256"]
    locks = {RT + item["file"]: item["sha256"] for spec in data["platforms"].values()
             for item in spec["locks"].values()}
    if locks.keys() != set(lock_files):
        raise ValueError("依赖锁清单与发布白名单不符")
    # 仅核对清单中的锁时兼容 CRLF，ZIP 与源码仍逐字节比对。
    for name, digest in locks.items():
        actual = hashlib.sha256(result[name].read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        if actual != digest:
            raise ValueError(
                f"依赖锁校验失败 {result[name]}，清单预期 SHA-256 {digest}，标准化后实际 SHA-256 {actual}。"
                "文件可能已损坏或与当前运行环境清单版本不一致。"
            )
    for name, digest in expected.items():
        if sha(result[name]) != digest:
            raise ValueError(f"发布资源校验失败 {name}")
    metadata = result["metadata.txt"].read_text("utf-8-sig").splitlines()
    if "version=" + data["plugin"] not in metadata or "experimental=True" not in metadata:
        raise ValueError("候选包版本或试验状态异常")
    return data["plugin"], result


def verify(path):
    version, mapping = sources()
    files = {PLUGIN + "/" + k: sha(p) for k, p in mapping.items()}
    with zipfile.ZipFile(checked(path)) as archive, tempfile.TemporaryDirectory() as tmp:
        if len(archive.infolist()) != len(files) or set(archive.namelist()) != files.keys():
            raise ValueError("ZIP 存在重复、缺失或白名单外的文件")
        for member in archive.infolist():
            if stat.S_ISLNK(member.external_attr >> 16) or member.file_size != mapping[member.filename.split("/", 1)[1]].stat().st_size:
                raise ValueError(member.filename)
        archive.extractall(tmp)
        for name, expected in files.items():
            if sha(Path(tmp) / name) != expected:
                raise ValueError(name)
    return dict(version=version, archive=path.name, sha256=sha(path), files=files)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path, nargs="?")
    args = parser.parse_args()
    result = verify(args.path or next(DIST.glob("LandCoverClassification-*.zip")))
    if not args.path:
        if result != json.loads((DIST / "release-manifest.json").read_text("utf8")):
            raise ValueError("发布清单不符")
        remaining = {*DOCS, result["archive"], "release-manifest.json"}
        for line in (DIST / "SHA256SUMS.txt").read_text("utf8").splitlines():
            digest, name = line.split("  ", 1)
            if name not in remaining or sha(checked(DIST / name)) != digest:
                raise ValueError("交付文件校验失败")
            remaining.remove(name)
        if remaining:
            raise ValueError(f"缺少校验项 {remaining}")
    print(result["archive"], len(result["files"]), result["sha256"])
