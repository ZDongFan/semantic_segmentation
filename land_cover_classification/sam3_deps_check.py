"""轻量路径检查及独立运行环境诊断。"""
import argparse
import hashlib
import importlib
import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile

if __package__:
    from . import pytorch_deps_check, sam_deps_check
else:
    import pytorch_deps_check
    import sam_deps_check

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "vendor/sam_runtime"
ASSETS = RUNTIME / "assets"
default_python_executable = sam_deps_check.default_python_executable


def default_model_path():
    return ROOT / "models/sam3/sam3.pt"


def require_model():
    path = default_model_path()
    if not path.is_file() or not path.stat().st_size:
        legacy = (ROOT / "models/sam2/sam3.pt").is_file()
        hint = "发现旧目录中的权重，请手动复制到" if legacy else "请将有效的 sam3.pt 放到"
        raise FileNotFoundError(f"未找到可用的 SAM3 权重。{hint} {path}")
    return path


def check_assets():
    manifest = json.loads((RUNTIME / "runtime_manifest.json").read_text("utf8"))
    for path in (ASSETS / "clip.gz", ROOT / "sam3_keys.json"):
        expected = manifest["assets"][path.relative_to(ROOT).as_posix()]["sha256"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"资源校验失败，请重新核对插件包 {path.name}")


def check_geo():
    """在子进程实际读写 GeoPackage，检查原生库和坐标转换。"""
    import numpy as np
    from pyogrio import raw
    from pyproj import Transformer
    from shapely import from_wkb, box, orient_polygons

    shape = orient_polygons(box(0, 0, 2, 2).intersection(box(1, 1, 3, 3)))
    x, _ = Transformer.from_crs(4326, 3857, always_xy=True).transform(1, 0)
    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / "check.gpkg")
        raw.write(path, np.array([shape.wkb], dtype=object), [], [], driver="GPKG",
                  layer="check_layer", geometry_type="Polygon", crs="EPSG:4326")
        if abs(x - 111319.49) > 1 or from_wkb(raw.read(path)[2][0]).area != 1:
            raise ValueError("地理运算或 GeoPackage 读写结果异常")


def check_api():
    """仅在统一环境子进程内执行，避免加载任何权重。"""
    import regex
    import tokenizers
    import transformers
    from sam3_model import Sam3Model, Sam3TrackerModel, _tokenizer

    if transformers.__version__ != "5.5.0":
        raise RuntimeError("SAM3 需要 transformers 5.5.0")
    for fn, names in [(Sam3Model.forward, ("vision_embeds", "text_embeds", "attention_mask")),
                      (Sam3Model.get_text_features, ("input_ids", "attention_mask")),
                      (Sam3TrackerModel.forward, ("image_embeddings", "input_boxes", "input_points", "input_labels")),
                      (Sam3TrackerModel.get_image_embeddings, ("pixel_values",))]:
        missing = set(names) - inspect.signature(fn).parameters.keys()
        if missing:
            raise RuntimeError(f"{fn.__qualname__} 缺少参数 {sorted(missing)}")
    if not _tokenizer(ASSETS / "clip.gz")("railway").input_ids:
        raise ValueError("CLIP 离线分词失败")


def probe():
    """各组件独立报告，GPU 或某个模型缺失不阻断其他检查。"""
    def imports(items):
        for _, module in items:
            importlib.import_module(module)

    def gpu():
        import torch
        if not torch.cuda.is_available():
            return "CUDA 不可用，使用 CPU"
        if (torch.ones(4, device="cuda") * 2).sum().item() != 8:
            raise RuntimeError("GPU 计算异常")
        torch.cuda.synchronize()
        return torch.cuda.get_device_name()

    result = {"python": sys.version.split()[0]}
    for key, fn in (("torch", lambda: importlib.import_module("torch").__version__), ("gpu", gpu), ("torchvision", lambda: importlib.import_module("torchvision").__version__),
                    ("main", lambda: imports(pytorch_deps_check.PYTORCH_REQUIREMENTS)),
                    ("sam2", lambda: imports(sam_deps_check.SAM_REQUIREMENTS)),
                    ("geo", check_geo), ("sam3", check_api)):
        try:
            result[key] = fn() or "OK"
        except Exception as exc:
            result[key] = f"失败 {exc}"
    return result


def diagnose():
    exe = default_python_executable()
    result = {"python_path": exe, "environment": "缺少统一解释器", "assets": "OK", "model": "OK"}
    for key, fn in (("model", require_model), ("assets", check_assets)):
        try:
            fn()
        except Exception as exc:
            result[key] = str(exc)
    if Path(exe).is_file():
        try:
            proc = subprocess.run([exe, __file__, "--probe"], env=sam_deps_check.runtime_environment(exe),
                                  capture_output=True, encoding="utf8", errors="replace", timeout=180,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode:
                raise RuntimeError(proc.stderr[-1200:])
            result.update(json.loads(proc.stdout.splitlines()[-1]), environment="OK")
        except Exception as exc:
            result["environment"] = str(exc)
    result["ok"] = all(result[k] == "OK" for k in ("environment", "assets", "model", "sam3", "geo"))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    status = probe() if options.probe else diagnose()
    print(json.dumps(status, ensure_ascii=not options.json))
    sys.exit(0 if status.get("ok", True) else 1)
