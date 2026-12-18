"""使用目标机统一 venv 运行验收。--models 仅在已准备好可信权重时使用。"""
import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time


def run(*args, payload=None):
    start = time.monotonic()
    proc = subprocess.run([sys.executable, *args], input=payload, text=True, encoding="utf8",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
    print(args[0], round(time.monotonic() - start, 2), "秒", proc.stdout[-1800:], flush=True)
    proc.check_returncode()
    return proc.stdout


def models(plugin):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    with tempfile.TemporaryDirectory() as tmp:
        image = str(Path(tmp) / "测试影像.tif")
        y, x = np.ogrid[:640, :640]
        circle = (x - 256)**2 + (y - 256)**2 < 120**2
        with rasterio.open(image, "w", driver="GTiff", width=640, height=640, count=3,
                           crs="EPSG:32648", transform=from_origin(500000, 3000000, 1, 1), dtype="uint8") as ds:
            for band in range(1, 4):
                ds.write(np.where(circle & (band != 1), 0, 255).astype("uint8"), band)
        bundles = sorted((plugin / "models/semantic_segmentation").glob("*/manifest.json"))
        if not bundles:
            raise RuntimeError("请先准备主模型 bundle")
        for bundle in bundles:
            output = Path(tmp) / (bundle.parent.name + ".tif")
            params = Path(tmp) / "params.json"
            params.write_text(json.dumps(dict(input_path=image, output_path=str(output),
                                              model_path=str(bundle.parent))), encoding="utf8")
            run(plugin / "pytorch_inference_runner.py", "--params", params)
            with rasterio.open(output) as result:
                print("输出尺寸和分块", result.shape, result.block_shapes)
                with output.open("rb") as stream:
                    if stream.read(4) not in (b"II+\0", b"MM\0+"):
                        raise RuntimeError("输出不是 BigTIFF")
                if result.shape != (640, 640) or not result.is_tiled:
                    raise RuntimeError("主推理输出尺寸或分块异常")
        commands = [dict(op="init", model_path=str(plugin / "models/sam2/sam2.1_hiera_base_plus.pt")),
                    dict(op="set_image", image_path=image),
                    dict(op="predict", positive_points=[[256, 256]], negative_points=[[50, 50]]),
                    dict(op="clear_context"), dict(op="quit")]
        payload = "".join(json.dumps(dict(c, id=i)) + "\n" for i, c in enumerate(commands))
        lines = run(plugin / "sam_worker.py", payload=payload)
        results = [json.loads(line) for line in lines.splitlines() if line.startswith("{")]
        if not results or results.pop(0) != {"event": "ready"}:
            raise RuntimeError("SAM2 缺少就绪事件")
        if ([r.get("id") for r in results] != list(range(len(commands))) or
                not all(r["ok"] for r in results) or not results[2]["polygons"] or not results[-1]["bye"]):
            raise RuntimeError("SAM2 协议验证失败")
        run(plugin / "sam3_deps_check.py", "--json")
        sys.path.insert(0, str(plugin))
        from sam3_deps_check import ASSETS, require_model
        from sam3_model import Model
        import torch
        start = time.monotonic()
        model = Model(require_model(), ASSETS)
        print("SAM3 加载秒数", round(time.monotonic() - start, 2))
        with rasterio.open(image) as src:
            rgb = src.read(window=((0, 640), (0, 640))).transpose(1, 2, 0)
        detected = list(model.detect(model.encode(rgb), model.prompts("red circle", []), circle.shape, .5))
        if not any(mask[256, 256] and not mask[50, 50] for mask, score in detected):
            raise RuntimeError("SAM3 文本检测未找到测试圆形")
        features = model.encode_refine(rgb)
        start = time.monotonic()
        mask, score = model.refine(features, circle.shape, [(.4, .4, 1), (.1, .1, 0)], None)
        print("精修秒数", round(time.monotonic() - start, 3), "得分", score,
              "峰值显存字节", torch.cuda.max_memory_allocated() if torch.cuda.is_available() else 0)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("plugin", type=Path)
    parser.add_argument("--models", action="store_true")
    parser.add_argument("--mode", choices=["auto", "cpu", "cuda"], default="auto")
    args = parser.parse_args()
    plugin = args.plugin.resolve()
    sys.path.insert(0, str(plugin))
    import sam_deps_check
    if not Path(sys.prefix).samefile(plugin / "vendor/sam_runtime/venv"):
        raise RuntimeError("请用被验收插件的统一 venv 运行")
    env = sam_deps_check.runtime_environment()
    os.environ.clear()
    os.environ.update(env)
    print(platform.platform(), platform.machine(), sys.version)
    run(plugin / "vendor/sam_runtime/runtime_setup.py", "--functional-check", "--mode", args.mode)
    run("-m", "pip", "check")
    run(plugin / "pytorch_deps_check.py", "--json")
    if args.models:
        run(plugin / "sam_deps_check.py", "--backend", "sam2")
        models(plugin)


if __name__ == "__main__":
    main()
