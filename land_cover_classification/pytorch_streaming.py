# -*- coding: utf-8 -*-
"""面向超大栅格的 PyTorch 流式推理与后处理。"""

import json
import math
import os
import sqlite3
import tempfile
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from threading import Lock


DEFAULT_BLOCK_SIZE = 512
PROBABILITY_HISTOGRAM_BINS = 10000
POSTPROCESS_PROGRESS_TOTAL = 1000000


class _PostprocessProgress:
    """把后处理各窗口 pass 汇总到统一、单调的 88%–98% 协议区间。"""

    PHASE_LABELS = {
        "threshold": "阈值化",
        "closing": "形态学闭运算",
        "fill_holes": "填洞",
        "smooth_boundary": "边界平滑",
        "opening": "形态学开运算",
        "connected_components": "连通域归并",
        "dem_rules": "DEM 规则统计",
        "component_decisions": "组件规则判定",
        "write_result": "写出类别栅格",
        "audit": "写出后处理审计",
    }

    def __init__(self, callback, config):
        self.callback = callback
        phases = [("threshold", 1.0)]
        if config.get("morph_closing", False):
            phases.append(("closing", 2.0))
        if config.get("fill_holes", False):
            phases.append(("fill_holes", 4.0))
        if config.get("smooth_boundary", False):
            phases.append(("smooth_boundary", 2.0))
        if config.get("morph_opening", True):
            phases.append(("opening", 2.0))
        phases.extend([
            ("connected_components", 2.0),
            ("dem_rules", 1.0),
            ("component_decisions", 0.25),
            ("write_result", 1.0),
            ("audit", 0.25),
        ])
        self._weights = dict(phases)
        self._offsets = {}
        offset = 0.0
        for name, weight in phases:
            self._offsets[name] = offset
            offset += weight
        self._total_weight = offset
        self._last_done = 0
        self._last_phase = None
        self._last_display_bucket = None

    def update(self, phase, done, total, pass_index=0, pass_count=1, **extra):
        if self.callback is None or phase not in self._weights:
            return
        ratio = min(1.0, max(0.0, float(done) / float(max(1, total))))
        pass_count = max(1, int(pass_count))
        pass_ratio = (min(max(0, int(pass_index)), pass_count - 1) + ratio) / pass_count
        completed = self._offsets[phase] + self._weights[phase] * pass_ratio
        scaled = int(round(POSTPROCESS_PROGRESS_TOTAL * completed / self._total_weight))
        previous_done = self._last_done
        scaled = max(self._last_done, min(POSTPROCESS_PROGRESS_TOTAL, scaled))
        self._last_done = scaled
        # QProgressBar 只显示整数百分比；窗口内仍逐次计算进度，但相同显示值不重复
        # 写入 JSON-line，避免超大影像后处理再制造数万条无可见变化的协议事件。
        display_bucket = int(10 * scaled / POSTPROCESS_PROGRESS_TOTAL)
        should_emit = (
            phase != self._last_phase
            or display_bucket != self._last_display_bucket
            or (scaled == POSTPROCESS_PROGRESS_TOTAL
                and previous_done < POSTPROCESS_PROGRESS_TOTAL)
        )
        if not should_emit:
            return
        self._last_phase = phase
        self._last_display_bucket = display_bucket
        payload = {
            "phase": phase,
            "status": self.PHASE_LABELS[phase],
        }
        payload.update(extra)
        self.callback(
            "postprocess", scaled, POSTPROCESS_PROGRESS_TOTAL, **payload)


def _window_count(width, height, block_size):
    return (
        int(math.ceil(float(width) / block_size))
        * int(math.ceil(float(height) / block_size))
    )


@dataclass(frozen=True)
class WindowPlan:
    tile_size: int
    core_size: int
    halo: int
    rows: int
    columns: int
    block_count: int


def _pixel_size_xy(transform):
    return abs(float(transform.a)), abs(float(transform.e))


def _crs_unit(crs):
    if crs is None:
        return None
    value = getattr(crs, "linear_units", None)
    if value:
        value = str(value).strip().lower()
        return "m" if value in {"m", "meter", "meters", "metre", "metres"} else value
    return None


def _factor_radius(postprocess, transform, crs_unit):
    if crs_unit != "m":
        return 1
    x_size, y_size = _pixel_size_xy(transform)
    radius = 1
    for name in ("tpi", "relief"):
        config = (postprocess.get("dem_factors") or {}).get(name) or {}
        window_m = float(config.get("window_m", 0) or 0)
        if window_m <= 0:
            continue
        window_y = max(1, int(round(window_m / y_size)))
        window_x = max(1, int(round(window_m / x_size)))
        if window_y % 2 == 0:
            window_y += 1
        if window_x % 2 == 0:
            window_x += 1
        radius = max(radius, window_y // 2, window_x // 2)
    return radius


def build_window_plan(width, height, tile_size, overlap, factor_radius):
    tile_size = max(32, int(tile_size))
    halo = max(1, int(overlap), int(factor_radius))
    if halo * 2 >= tile_size:
        raise ValueError(
            "tile_size={} 不能容纳两侧 halo={}；请增大推理块尺寸。".format(tile_size, halo))
    core_size = tile_size - halo * 2
    rows = int(math.ceil(float(height) / core_size))
    columns = int(math.ceil(float(width) / core_size))
    return WindowPlan(tile_size, core_size, halo, rows, columns, rows * columns)


def _windows(width, height, block_size):
    from rasterio.windows import Window

    for row in range(0, height, block_size):
        for col in range(0, width, block_size):
            yield Window(col, row, min(block_size, width - col), min(block_size, height - row))


def _windows_in_window(bounds_window, block_size):
    """在指定像素窗口内生成保持影像绝对偏移的核心窗口。"""
    from rasterio.windows import Window

    col_start = int(bounds_window.col_off)
    row_start = int(bounds_window.row_off)
    col_end = col_start + int(bounds_window.width)
    row_end = row_start + int(bounds_window.height)
    for row in range(row_start, row_end, block_size):
        for col in range(col_start, col_end, block_size):
            yield Window(
                col, row,
                min(block_size, col_end - col),
                min(block_size, row_end - row),
            )


def _postprocess_window(width, height, roi):
    """将 ROI 向外扩一圈背景并对齐全图分块，保持填孔边界和前景编号。"""
    from rasterio.windows import Window

    if roi is None:
        return None
    size = DEFAULT_BLOCK_SIZE
    left = max(0, (int(roi.col_off) - 1) // size * size)
    top = max(0, (int(roi.row_off) - 1) // size * size)
    right = min(width, (int(roi.col_off + roi.width) // size + 1) * size)
    bottom = min(height, (int(roi.row_off + roi.height) // size + 1) * size)
    return Window(left, top, right - left, bottom - top)


def _postprocess_blocks(src, bounds):
    if bounds is None:
        return (_window_count(src.width, src.height, DEFAULT_BLOCK_SIZE),
                _windows(src.width, src.height, DEFAULT_BLOCK_SIZE))
    return (_window_count(bounds.width, bounds.height, DEFAULT_BLOCK_SIZE),
            _windows_in_window(bounds, DEFAULT_BLOCK_SIZE))


def _roi_pixel_window(image_src, roi):
    """把输入影像 CRS 下的 ROI 转为裁剪后的整像素窗口。"""
    if not roi:
        return None
    import numpy as np
    from rasterio.windows import Window, from_bounds

    if str(roi.get("mode", "")) not in {"canvas_intersection", "drawn_polygon"}:
        raise ValueError("不支持的 ROI 推理模式。")
    bounds = roi.get("bounds")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("ROI bounds 必须包含 xmin、ymin、xmax、ymax。")
    values = [float(value) for value in bounds]
    if not all(np.isfinite(values)):
        raise ValueError("ROI bounds 包含非有限数值。")
    xmin, ymin, xmax, ymax = values
    if xmin >= xmax or ymin >= ymax:
        raise ValueError("ROI bounds 不是有效矩形。")
    fractional = from_bounds(
        xmin, ymin, xmax, ymax, transform=image_src.transform)
    col0 = max(0, int(math.floor(float(fractional.col_off))))
    row0 = max(0, int(math.floor(float(fractional.row_off))))
    col1 = min(
        int(image_src.width),
        int(math.ceil(float(fractional.col_off + fractional.width))))
    row1 = min(
        int(image_src.height),
        int(math.ceil(float(fractional.row_off + fractional.height))))
    if col0 >= col1 or row0 >= row1:
        raise ValueError("ROI 与输入影像没有有效像素交集。")
    return Window(col0, row0, col1 - col0, row1 - row0)


def _validate_polygon_roi(roi):
    """校验绘制范围协议并返回规范化 Polygon。"""
    import numpy as np
    geometry = roi.get("geometry")
    if not isinstance(geometry, dict) or geometry.get("type") != "Polygon":
        raise ValueError("绘制范围 geometry 必须是 Polygon。")
    rings = geometry.get("coordinates")
    if not isinstance(rings, (list, tuple)) or len(rings) != 1:
        raise ValueError("绘制范围只能包含一个无孔洞外环。")
    ring = rings[0]
    if not isinstance(ring, (list, tuple)) or len(ring) < 4:
        raise ValueError("绘制范围外环至少需要三个顶点并首尾闭合。")
    coordinates = []
    for point in ring:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("绘制范围坐标必须是 [x, y]。")
        try:
            coordinate = [float(point[0]), float(point[1])]
        except (TypeError, ValueError):
            raise ValueError("绘制范围包含非数值坐标。")
        if not np.isfinite(coordinate).all():
            raise ValueError("绘制范围包含非有限数值。")
        coordinates.append(coordinate)
    if coordinates[0] != coordinates[-1]:
        raise ValueError("绘制范围外环必须首尾闭合。")
    if len({tuple(point) for point in coordinates[:-1]}) < 3:
        raise ValueError("绘制范围至少需要三个不同顶点。")
    area_twice = sum(start[0] * end[1] - end[0] * start[1] for start, end in zip(coordinates, coordinates[1:]))
    if abs(area_twice) <= np.finfo("float64").eps:
        raise ValueError("绘制范围面积必须大于零。")
    geometry_bounds = [min(point[0] for point in coordinates[:-1]), min(point[1] for point in coordinates[:-1]), max(point[0] for point in coordinates[:-1]), max(point[1] for point in coordinates[:-1])]
    supplied_bounds = [float(value) for value in roi.get("bounds") or []]
    if len(supplied_bounds) != 4:
        raise ValueError("ROI bounds 必须包含 xmin、ymin、xmax、ymax。")
    tolerance = 1e-9 * max(1.0, *(abs(value) for value in geometry_bounds))
    if any(abs(actual - supplied) > tolerance for actual, supplied in zip(geometry_bounds, supplied_bounds)):
        raise ValueError("绘制范围 bounds 与 geometry 不一致。")
    return {"type": "Polygon", "coordinates": [coordinates]}


def _window_audit(window):
    if window is None:
        return None
    return {
        "col_off": int(window.col_off),
        "row_off": int(window.row_off),
        "width": int(window.width),
        "height": int(window.height),
    }


def _expand_window(window, halo, width, height):
    from rasterio.windows import Window

    col0 = max(0, int(window.col_off) - halo)
    row0 = max(0, int(window.row_off) - halo)
    col1 = min(width, int(window.col_off + window.width) + halo)
    row1 = min(height, int(window.row_off + window.height) + halo)
    return Window(col0, row0, col1 - col0, row1 - row0)


def _crop_to_core(array, expanded, core):
    row = int(core.row_off - expanded.row_off)
    col = int(core.col_off - expanded.col_off)
    return array[..., row:row + int(core.height), col:col + int(core.width)]


def _output_profile(source_profile, dtype, count=1, nodata=0, sparse=False):
    from land_cover_classification.pytorch_inference_core import (
        build_geotiff_profile,
    )

    profile = build_geotiff_profile(
        source_profile, dtype, count=count, nodata=nodata,
        preferred_block_size=DEFAULT_BLOCK_SIZE)
    if sparse:
        # 仅内部 ROI 栅格使用稀疏块。未分配块由 GTiff 按显式 NoData 读取。
        profile["sparse_ok"] = True
    elif profile["width"] * profile["height"] >= 2048 ** 2 and "GDAL_NUM_THREADS" not in os.environ:
        # 大图保留原有分块和无损压缩，只让 GTiff 并行压缩已完成的块。
        threads = min(4, (os.cpu_count() or 1) // 2)
        if threads > 1:
            profile["num_threads"] = threads
    return profile


@lru_cache(maxsize=1)
def _supports_zstd():
    """按当前 GTiff 驱动实测一次无损读写，不能仅根据 GDAL 版本判断。"""
    import numpy as np
    from rasterio.errors import RasterioError
    from rasterio.io import MemoryFile
    from rasterio.transform import from_origin
    from rasterio.windows import Window

    grid = dict(width=16, height=16, transform=from_origin(10, 10, 1, 1))
    profile = _output_profile(grid, "float32")
    profile.update(compress="zstd", zstd_level=1)
    sample = np.arange(256, dtype="float32").reshape(16, 16)
    window = Window(0, 0, 16, 16)
    try:
        with MemoryFile() as file:
            with file.open(**profile) as dst:
                dst.write(sample, 1, window=window)
            with file.open() as src:
                return (src.profile.get("compress") == "zstd"
                        and np.array_equal(src.read(1, window=window), sample))
    except (RasterioError, OSError, ValueError, RuntimeError):
        return False


def _scratch_profile(source, dtype, nodata, sparse):
    """仅优化大图的临时磁盘流，交付类别栅格仍使用统一 LZW profile。"""
    profile = _output_profile(source, dtype, nodata=nodata, sparse=sparse)
    if (not sparse and profile["width"] * profile["height"] >= 2048 ** 2
            and _supports_zstd()):
        profile.update(compress="zstd", zstd_level=1)
    return profile


def _align_dem_window(dem_src, dst_crs, dst_transform, height, width):
    import numpy as np
    from rasterio.windows import Window, from_bounds
    from rasterio.warp import transform_bounds
    from rasterio.warp import Resampling, reproject

    height = int(height)
    width = int(width)
    if height <= 0 or width <= 0 or height * width > 16 * 1024 * 1024:
        raise ValueError("DEM destination 必须是有限的局部窗口。")
    if dem_src.crs is None:
        raise ValueError("DEM 缺少 CRS，无法与输入影像对齐。")
    if dst_crs is None:
        raise ValueError("输入影像缺少 CRS，无法对齐 DEM。")
    # 只有坐标系、像元尺度和窗口仿射变换完全相同才走直读。
    # 半像素偏移、边缘部分覆盖及异 CRS 仍经原有双线性重投影。
    source_grid = dem_src.transform
    if (dem_src.crs == dst_crs and source_grid.b == source_grid.d == 0
            and source_grid.a == dst_transform.a and source_grid.e == dst_transform.e
            and source_grid.a > 0 and source_grid.e < 0):
        col = round((dst_transform.c - source_grid.c) / source_grid.a)
        row = round((dst_transform.f - source_grid.f) / source_grid.e)
        aligned = Window(col, row, width, height)
        if (col >= 0 and row >= 0 and col + width <= dem_src.width
                and row + height <= dem_src.height
                and dem_src.window_transform(aligned) == dst_transform):
            values = dem_src.read(1, window=aligned, masked=True)
            return _fill_dem_window(values.astype("float32", copy=False).filled(np.nan))
    destination = np.full((height, width), np.nan, dtype="float32")
    left = float(dst_transform.c)
    top = float(dst_transform.f)
    right = left + float(dst_transform.a) * width
    bottom = top + float(dst_transform.e) * height
    src_left, src_bottom, src_right, src_top = transform_bounds(
        dst_crs, dem_src.crs,
        min(left, right), min(bottom, top), max(left, right), max(bottom, top),
        densify_pts=21,
    )
    source_window = from_bounds(
        src_left, src_bottom, src_right, src_top, transform=dem_src.transform)
    source_window = Window(
        source_window.col_off - 2,
        source_window.row_off - 2,
        source_window.width + 4,
        source_window.height + 4,
    ).round_offsets().round_lengths()
    try:
        source_window = source_window.intersection(
            Window(0, 0, dem_src.width, dem_src.height))
    except Exception:
        return destination, np.ones((height, width), dtype=bool)
    if source_window.width <= 0 or source_window.height <= 0:
        return destination, np.ones((height, width), dtype=bool)

    source_masked = dem_src.read(1, window=source_window, masked=True)
    source = source_masked.astype("float32").filled(np.nan)
    if not np.isfinite(source).any():
        return destination, np.ones((height, width), dtype=bool)
    reproject(
        source=source,
        destination=destination,
        src_transform=dem_src.window_transform(source_window),
        src_crs=dem_src.crs,
        src_nodata=np.nan,
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        dst_nodata=np.nan,
        resampling=Resampling.bilinear,
    )
    return _fill_dem_window(destination)


def _fill_dem_window(destination):
    import numpy as np

    filled = ~np.isfinite(destination)
    if filled.all():
        destination.fill(np.nan)
        return destination, filled
    if filled.any():
        from scipy import ndimage
        nearest = ndimage.distance_transform_edt(
            filled, return_distances=False, return_indices=True)
        destination = destination[tuple(nearest)]
    return destination.astype("float32", copy=False), filled


def _capture_invalidated(error):
    """兼容带 CUDA 错误码的异常和只提供错误名称的旧版 PyTorch。"""
    return (getattr(error, "error_code", None) == 901
            or "cudaErrorStreamCaptureInvalidated" in str(error))


def _check_cuda_after_capture(device):
    """图捕获失效后，先确认当前流可正常执行，再交回常规推理。"""
    import torch

    # 部分运行时会在下一个核函数启动时再次报告 901，单独同步不能检出。
    try:
        torch.ones(1, device=device).item()
    except RuntimeError as exc:
        if not _capture_invalidated(exc):
            raise
        torch.ones(1, device=device).item()


class _WindowPredictor:
    """固定尺寸 CUDA 输入复用校验过的计算图，CPU 与短任务直接前向。"""

    def __init__(self, model, bundle, device_cfg, plan, stack, graph_cache=None):
        import torch
        from land_cover_classification.pytorch_inference_core import _use_dual_inputs

        self.model = model
        self.device = device_cfg["device"]
        self.use_amp = device_cfg["use_amp"]
        self.dual = _use_dual_inputs(model, bundle)
        self.class_id = int(bundle.landslide_class_id)
        self.graph = None
        self.cache = graph_cache if plan.tile_size <= 512 else None
        self.key = (id(model), str(self.device), plan.tile_size, self.class_id, self.dual)
        self.calls = 0
        self.capture = (plan.block_count >= 12 and self.use_amp
                        and getattr(self.device, "type", None) == "cuda"
                        and os.environ.get("LCC_CUDA_GRAPHS", "1") != "0"
                        and hasattr(torch.cuda, "CUDAGraph") and hasattr(torch.cuda, "graph"))
        if self.capture:
            saved = None
            if self.cache is not None:
                saved = self.cache.pop(self.key, None)
                self.cache.clear()
            if saved is not None:
                self.graph, self.buffers, self.output, self.stream = saved
                # 每次换景都用首个有效窗口与常规前向重新逐值比较。
                self.calls = 4
            try:
                if saved is None:
                    self.stream = torch.cuda.Stream(device=self.device)
                self.stream.wait_stream(torch.cuda.current_stream(self.device))
                stack.enter_context(torch.cuda.stream(self.stream))
            except (RuntimeError, TypeError):
                self._disable_graph()

    @property
    def can_pin_memory(self):
        """首次捕获结束前，预取线程只准备普通 CPU 内存，避免并发调用 CUDA。"""
        return not self.capture or self.graph is not None

    def save_graph(self):
        """仅保存一份成功验证的计算图，清空输入输出并等到写入完成。"""
        if self.cache is None or self.graph is None or self.calls < 5:
            return
        for item in self.buffers:
            item.zero_()
        self.output.zero_()
        self.stream.synchronize()
        self.cache[self.key] = self.graph, self.buffers, self.output, self.stream

    def _forward(self, inputs):
        import torch
        from land_cover_classification.pytorch_inference_core import _amp_autocast, _forward_model

        if self.use_amp:
            with _amp_autocast(torch):
                logits = _forward_model(self.model, inputs)
        else:
            logits = _forward_model(self.model, inputs)
        if self.class_id >= logits.shape[1]:
            raise ValueError("landslide_class_id 超出模型输出通道数。")
        return torch.softmax(logits, dim=1)[0, self.class_id]

    def _disable_graph(self):
        self.capture = False
        self.graph = self.buffers = self.output = None

    def __call__(self, inputs):
        import torch

        self.calls += 1
        if not self.capture or self.calls <= 3:
            return self._forward(inputs)
        # 前三个真实窗口用于预热。捕获及随后换入新窗口时，均逐值核验。
        reference = self._forward(inputs) if self.calls <= 5 else None
        try:
            if self.graph is None:
                self.buffers = tuple(t.clone() for t in inputs)
                graph = torch.cuda.CUDAGraph()
                with torch.cuda.graph(graph, stream=torch.cuda.current_stream(self.device)):
                    self.output = self._forward(self.buffers)
                # 退出捕获上下文后才允许预取线程分配页锁定内存。
                self.graph = graph
            else:
                if len(self.buffers) != len(inputs):
                    self._disable_graph()
                    return reference if reference is not None else self._forward(inputs)
                for buffer, tensor in zip(self.buffers, inputs):
                    if buffer.shape != tensor.shape or buffer.dtype != tensor.dtype:
                        self._disable_graph()
                        return reference if reference is not None else self._forward(inputs)
                    buffer.copy_(tensor)
            self.graph.replay()
            if reference is not None and not torch.equal(reference, self.output):
                self._disable_graph()
                return reference
            return self.output
        except (RuntimeError, TypeError) as exc:
            # 部分第三方模型含主机同步算子，或当前驱动不支持图捕获。
            if self.graph is None and _capture_invalidated(exc):
                _check_cuda_after_capture(self.device)
            self._disable_graph()
            return reference if reference is not None else self._forward(inputs)


def _host_inputs(image, dem_stack, dual, pin):
    """在预处理线程拼好输入，页锁定内存不可用时沿用普通 CPU 缓冲。"""
    from land_cover_classification.pytorch_inference_core import _build_model_inputs

    inputs = _build_model_inputs(image, dem_stack, dual, "cpu")
    if pin:
        try:
            return tuple(item.pin_memory() for item in inputs)
        except RuntimeError:
            pass
    return inputs


def _predict_probability(predictor, host_inputs, expanded, core):
    inputs = tuple(item.to(predictor.device, non_blocking=True) for item in host_inputs)
    probability = _crop_to_core(predictor(inputs), expanded, core)
    return probability.detach().cpu().numpy().astype("float32")


def _window_workers(plan, device, band_count):
    """只对常规尺寸 CUDA 输入并行准备窗口，大块或多波段输入限制额外内存。"""
    if getattr(device, "type", None) != "cuda" or plan.block_count <= 1 or plan.tile_size > 1024:
        return 0
    limit = 1
    if plan.tile_size <= 512 and band_count <= 4 and plan.block_count >= 12:
        limit = min(3, max(1, (os.cpu_count() or 1) // 4))
    setting = os.environ.get("LCC_WINDOW_WORKERS")
    return min(limit, int(setting)) if setting in ("0", "1", "2", "3") else limit


def _prepared_windows(windows, prepare, executor, ahead=1):
    """保持输入顺序，消费当前块时最多提前准备 ahead 个块，避免一次提交整景。"""
    if executor is None:
        for window in windows:
            yield window, prepare(window)
        return
    pending = deque()
    for window in windows:
        pending.append((window, executor.submit(prepare, window)))
        if len(pending) > ahead:
            previous, item = pending.popleft()
            yield previous, item.result()
    while pending:
        previous, item = pending.popleft()
        yield previous, item.result()


def _initialize_roi_outputs(
        probability_dst, dem_filled_dst, valid_data_dst, width, height, bounds=None):
    """以有界磁盘块显式初始化 ROI 外的输出值。"""
    import numpy as np

    windows = (_windows_in_window(bounds, DEFAULT_BLOCK_SIZE) if bounds is not None
               else _windows(width, height, DEFAULT_BLOCK_SIZE))
    shape = (min(height, DEFAULT_BLOCK_SIZE), min(width, DEFAULT_BLOCK_SIZE))
    invalid = np.zeros(shape, dtype="uint8")
    nodata = np.full(shape, np.nan, dtype="float32")
    for window in windows:
        h, w = int(window.height), int(window.width)
        probability_dst.write(nodata[:h, :w], 1, window=window)
        dem_filled_dst.write(invalid[:h, :w], 1, window=window)
        valid_data_dst.write(invalid[:h, :w], 1, window=window)


def _write_probability_raster(params, bundle, model, device_cfg, probability_path,
                              dem_filled_path, valid_data_path,
                              progress_callback=None, graph_cache=None):
    import contextlib
    import numpy as np
    import rasterio
    import torch
    from rasterio.windows import Window, transform as window_transform
    from land_cover_classification.pytorch_inference_core import (
        _crs_unit as core_crs_unit,
        _factor_config,
        _model_uses_dem,
        _merge_postprocess_config,
        _normalize_image,
        _pad_tile,
        _prepare_dem_stack,
        compute_dem_factors,
        resolve_image_bands,
        resolve_sam_rgb_bands,
    )

    config = _merge_postprocess_config(bundle, params.get("postprocess_overrides") or {})
    dem_path = params.get("dem_path") or None
    with contextlib.ExitStack() as stack:
        image_src = stack.enter_context(rasterio.open(params["input_path"]))
        dem_src = stack.enter_context(rasterio.open(dem_path)) if dem_path else None
        image_bands = resolve_image_bands(bundle, image_src.count)
        try:
            sam_rgb_bands = resolve_sam_rgb_bands(
                bundle.preprocess, image_src.count, image_src.colorinterp)
        except ValueError:
            # 主推理不依赖 SAM RGB；双波段影像在 AI 启动时再给出明确提示。
            sam_rgb_bands = None
        input_adapter = dict(params.get("input_adapter") or {})
        input_adapter.update({
            "source_band_count": int(
                input_adapter.get("source_band_count") or image_src.count),
            "model_bands": list(image_bands),
            "sam_rgb_bands": (
                list(sam_rgb_bands) if sam_rgb_bands is not None else None),
        })
        params["input_adapter"] = input_adapter
        factor_radius = (
            _factor_radius(config, image_src.transform, core_crs_unit(image_src.crs))
            if dem_src else 0
        )
        tile_size = int(
            params.get("tile_size")
            or bundle.manifest.get("input_size")
            or device_cfg["tile_size"])
        overlap = int(params.get("overlap") or max(32, tile_size // 8))
        roi = params.get("roi")
        roi_window = _roi_pixel_window(image_src, roi)
        roi_mode = str((roi or {}).get("mode") or "")
        polygon_geometry = (_validate_polygon_roi(roi) if roi_mode == "drawn_polygon" else None)
        inference_window = roi_window or Window(
            0, 0, image_src.width, image_src.height)
        plan = build_window_plan(
            int(inference_window.width), int(inference_window.height),
            tile_size, overlap, factor_radius)
        profile = _scratch_profile(image_src.profile, "float32", nodata=np.nan, sparse=roi_window is not None)
        mask_profile = _scratch_profile(image_src.profile, "uint8", nodata=0, sparse=roi_window is not None)
        valid_pixel_count = 0
        dem_valid_pixel_count = 0
        fallback_pixel_count = 0
        roi_valid_pixel_count = 0
        skipped_core_count = 0
        use_dem = _model_uses_dem(model, bundle)
        factor_cfg = _factor_config(bundle)
        unit = core_crs_unit(image_src.crs)
        predictor = _WindowPredictor(model, bundle, device_cfg, plan, stack, graph_cache)
        workers = _window_workers(plan, device_cfg["device"], len(image_bands))
        executor = None
        if workers:
            from concurrent.futures import ThreadPoolExecutor
            executor = stack.enter_context(ThreadPoolExecutor(max_workers=workers))
        # 同一个 GDAL 句柄不能并发访问，锁外只处理当前窗口的独立数组。
        image_lock, dem_lock = Lock(), Lock()
        grid, crs = image_src.transform, image_src.crs
        width, height = image_src.width, image_src.height

        def prepare(core):
            core_mask = None
            if polygon_geometry:
                from rasterio.features import geometry_mask
                core_mask = geometry_mask(
                    [polygon_geometry], out_shape=(int(core.height), int(core.width)),
                    transform=window_transform(core, grid),
                    invert=True, all_touched=False)
                if not core_mask.any():
                    return None
            expanded = _expand_window(core, plan.halo, width, height)
            with image_lock:
                masked = image_src.read(indexes=image_bands, window=expanded, masked=True)
            valid = ~np.ma.getmaskarray(masked).any(axis=0)
            core_valid = _crop_to_core(valid, expanded, core)
            if core_mask is not None:
                core_valid &= core_mask
            roi_count = int(np.count_nonzero(core_mask)) if core_mask is not None else 0
            if not core_valid.any():
                return expanded, roi_count, core_valid, core_valid, None

            image = _normalize_image(np.asarray(masked.filled(0)), bundle.preprocess)
            factors = dem_valid = None
            if dem_src is not None:
                transform = window_transform(expanded, grid)
                with dem_lock:
                    dem, filled = _align_dem_window(
                        dem_src, crs, transform, int(expanded.height), int(expanded.width))
                dem_valid = ~filled
                core_filled = _crop_to_core(filled, expanded, core) & core_valid
                if use_dem and dem_valid.any():
                    factors = compute_dem_factors(bundle, dem, transform, config, unit)
            else:
                core_filled = core_valid
            dem_stack = _prepare_dem_stack(
                factors, bundle, factor_cfg, image.shape[1:], valid_mask=dem_valid, use_dem=use_dem)
            inputs = _host_inputs(_pad_tile(image, plan.tile_size), _pad_tile(dem_stack, plan.tile_size),
                                  predictor.dual, pin=workers > 1 and predictor.can_pin_memory)
            return expanded, roi_count, core_valid, core_filled, inputs

        with rasterio.open(probability_path, "w", **profile) as probability_dst, \
                rasterio.open(dem_filled_path, "w", **mask_profile) as dem_filled_dst, \
                rasterio.open(valid_data_path, "w", **mask_profile) as valid_data_dst:
            if roi_window is not None:
                _initialize_roi_outputs(
                    probability_dst, dem_filled_dst, valid_data_dst,
                    image_src.width, image_src.height,
                    _postprocess_window(image_src.width, image_src.height, roi_window))
            if progress_callback is not None:
                progress_callback("dem", 1, 1, status=(
                    "未选择 DEM，使用中性输入" if dem_src is None else "正在对齐 DEM"))
            windows = _windows_in_window(inference_window, plan.core_size)
            with torch.no_grad():
                pending = _prepared_windows(windows, prepare, executor, workers)
                for done, (core, prepared) in enumerate(pending, 1):
                    if prepared is None:
                        skipped_core_count += 1
                    else:
                        expanded, roi_count, core_valid, core_filled, inputs = prepared
                        roi_valid_pixel_count += roi_count
                        if inputs is None:
                            probability = np.full(core_valid.shape, np.nan, dtype="float32")
                        else:
                            probability = _predict_probability(predictor, inputs, expanded, core)
                            probability[~core_valid] = np.nan
                        probability_dst.write(probability, 1, window=core)
                        dem_filled_dst.write(core_filled.view("uint8"), 1, window=core)
                        valid_data_dst.write(core_valid.view("uint8"), 1, window=core)
                        valid_count = int(np.count_nonzero(core_valid))
                        fallback = int(np.count_nonzero(core_filled))
                        valid_pixel_count += valid_count
                        dem_valid_pixel_count += valid_count - fallback
                        fallback_pixel_count += fallback
                    if progress_callback is not None:
                        progress_callback("predict", done, plan.block_count)
                predictor.save_graph()
        if dem_src is None:
            dem_info = None
            mode = "not_provided"
        elif dem_valid_pixel_count == 0:
            dem_info = {
                "resolution": None,
                "crs_unit": core_crs_unit(dem_src.crs),
            }
            mode = "no_coverage"
        else:
            dem_info = {
                "resolution": float(sum(abs(value) for value in dem_src.res) / 2.0)
                if core_crs_unit(dem_src.crs) == "m" else None,
                "crs_unit": core_crs_unit(dem_src.crs),
            }
            mode = "partial_coverage" if fallback_pixel_count else "full_coverage"
        dem_usage = {
            "mode": mode,
            "fallback": "normalized_zero",
            "valid_pixel_count": int(dem_valid_pixel_count),
            "fallback_pixel_count": int(fallback_pixel_count),
            "valid_fraction": (
                float(dem_valid_pixel_count) / float(valid_pixel_count)
                if valid_pixel_count else 0.0),
            "component_rule_min_valid_fraction": 0.5,
        }
        if polygon_geometry and roi_valid_pixel_count == 0:
            raise ValueError("绘制范围栅格化后没有有效像素。")
        inference_audit = {
            "mode": roi_mode if roi_window is not None else "full_image",
            "bounds": list(roi.get("bounds") or []) if roi_window is not None else None,
            "crs_wkt": roi.get("crs_wkt") if roi_window is not None else None,
            "geometry": polygon_geometry,
            "pixel_window": _window_audit(roi_window),
            "halo": plan.halo,
            "mask_rule": "pixel_center",
            "roi_valid_pixel_count": int(roi_valid_pixel_count if polygon_geometry else valid_pixel_count),
            "skipped_core_count": int(skipped_core_count),
        }
        return image_src.profile.copy(), config, dem_info, plan, inference_audit, dem_usage


def _square_morphology(size, operations):
    """使用可分离矩形核，偶数边长时分别指定膨胀和腐蚀的中心，与 SciPy 对齐。"""
    import cv2
    import numpy as np

    kernel = np.ones((size, size), dtype="uint8")

    def apply(mask):
        for operation in operations:
            dilate = operation == "dilate"
            anchor = (size - 1) // 2 if dilate else size // 2
            mask = (cv2.dilate if dilate else cv2.erode)(
                mask, kernel, anchor=(anchor, anchor),
                borderType=cv2.BORDER_CONSTANT, borderValue=0)
        return mask

    return apply


def _stream_binary_operation(source_path, output_path, operation, halo,
                             valid_data_path=None, progress_callback=None, bounds=None):
    import numpy as np
    import rasterio
    from contextlib import ExitStack

    count = 0
    with rasterio.open(source_path) as src, ExitStack() as stack:
        total_windows, windows = _postprocess_blocks(src, bounds)
        profile = _scratch_profile(src.profile, "uint8", nodata=0, sparse=bounds is not None)
        valid_src = stack.enter_context(rasterio.open(valid_data_path)) if valid_data_path else None
        with rasterio.open(output_path, "w", **profile) as dst:
            for done, core in enumerate(windows, 1):
                expanded = _expand_window(core, halo, src.width, src.height)
                mask = src.read(1, window=expanded)
                processed = operation(mask) if mask.any() else mask
                core_mask = _crop_to_core(processed, expanded, core)
                if valid_src is not None:
                    core_mask &= valid_src.read(1, window=core) != 0
                count += int(np.count_nonzero(core_mask))
                dst.write(core_mask, 1, window=core)
                if progress_callback is not None:
                    progress_callback(done, total_windows)
    return count


def _threshold_probability(probability_path, mask_path, threshold,
                           progress_callback=None, bounds=None):
    import numpy as np
    import rasterio

    histogram = np.zeros(PROBABILITY_HISTOGRAM_BINS, dtype="int64")
    total = 0
    finite_count = 0
    minimum = None
    maximum = None
    total_probability = 0.0
    with rasterio.open(probability_path) as src:
        total_windows, windows = _postprocess_blocks(src, bounds)
        profile = _scratch_profile(src.profile, "uint8", nodata=0, sparse=bounds is not None)
        with rasterio.open(mask_path, "w", **profile) as dst:
            for done, window in enumerate(windows, 1):
                probability = src.read(1, window=window)
                valid = np.isfinite(probability)
                finite = probability.ravel() if valid.all() else probability[valid]
                if finite.size:
                    minimum = float(finite.min()) if minimum is None else min(minimum, float(finite.min()))
                    maximum = float(finite.max()) if maximum is None else max(maximum, float(finite.max()))
                    total_probability += float(finite.sum(dtype="float64"))
                    finite_count += int(finite.size)
                    indexes = np.minimum(
                        PROBABILITY_HISTOGRAM_BINS - 1,
                        np.maximum(0, (finite * PROBABILITY_HISTOGRAM_BINS).astype("int32")))
                    histogram += np.bincount(indexes, minlength=PROBABILITY_HISTOGRAM_BINS)
                mask = valid & (probability >= threshold)
                total += int(np.count_nonzero(mask))
                dst.write(mask.view("uint8"), 1, window=window)
                if progress_callback is not None:
                    progress_callback(done, total_windows)
    def percentile(percent):
        if not finite_count:
            return None
        target = int(math.ceil(finite_count * percent / 100.0))
        index = int(np.searchsorted(np.cumsum(histogram), target, side="left"))
        return float((index + 0.5) / PROBABILITY_HISTOGRAM_BINS)
    stats = {
        "min": minimum,
        "max": maximum,
        "mean": total_probability / finite_count if finite_count else None,
        "p50": percentile(50),
        "p90": percentile(90),
        "p95": percentile(95),
        "p99": percentile(99),
    }
    return total, stats


class _DisjointSet:
    def __init__(self):
        self.parent = {}

    def add(self, value):
        self.parent.setdefault(int(value), int(value))

    def find(self, value):
        value = int(value)
        parent = self.parent[value]
        while parent != value:
            grandparent = self.parent[parent]
            self.parent[value] = grandparent
            value, parent = parent, grandparent
        return value

    def union(self, left, right):
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root != right_root:
            if left_root > right_root:
                left_root, right_root = right_root, left_root
            self.parent[right_root] = left_root


def _union_pairs(disjoint, left, right):
    import numpy as np

    valid = (left > 0) & (right > 0) & (left != right)
    if not valid.any():
        return
    pairs = np.unique(np.stack([left[valid], right[valid]], axis=1), axis=0)
    for first, second in pairs:
        disjoint.union(int(first), int(second))


def _label_components_stream(mask_path, labels_path, foreground=True, connectivity=8,
                             progress_callback=None, local_counts=None, border_labels=None,
                             bounds=None):
    import numpy as np
    import rasterio
    from scipy import ndimage
    from rasterio.windows import Window

    disjoint = _DisjointSet()
    next_id = 1
    structure = np.ones((3, 3), dtype="uint8") if connectivity == 8 else None
    with rasterio.open(mask_path) as src:
        total_windows, windows = _postprocess_blocks(src, bounds)
        profile = _scratch_profile(src.profile, "int32", nodata=0, sparse=bounds is not None)
        region = bounds or Window(0, 0, src.width, src.height)
        x0, y0 = region.col_off, region.row_off
        x1, y1 = x0 + region.width, y0 + region.height
        with rasterio.open(labels_path, "w+", **profile) as dst:
            for done, window in enumerate(windows, 1):
                values = src.read(1, window=window)
                target = values if foreground else (values == 0)
                if target.any():
                    local, count = ndimage.label(target, structure=structure)
                else:
                    local, count = np.zeros(target.shape, dtype="int32"), 0
                if count:
                    # 块内编号从 1 连续递增，偏移前计数无需全图大小的直方图。
                    if local_counts is not None:
                        local_counts.extend(np.bincount(local.ravel())[1:].tolist())
                    if next_id > 1:
                        np.add(local, next_id - 1, out=local, where=local != 0)
                    if border_labels is not None:
                        if window.row_off == y0:
                            border_labels.update(local[0].tolist())
                        if window.col_off == x0:
                            border_labels.update(local[:, 0].tolist())
                        if window.row_off + window.height == y1:
                            border_labels.update(local[-1].tolist())
                        if window.col_off + window.width == x1:
                            border_labels.update(local[:, -1].tolist())
                    for value in range(next_id, next_id + count):
                        disjoint.add(value)
                if count and window.col_off > x0:
                    left = dst.read(1, window=Window(window.col_off - 1, window.row_off, 1, window.height))[:, 0]
                    _union_pairs(disjoint, local[:, 0], left)
                    if connectivity == 8:
                        _union_pairs(disjoint, local[1:, 0], left[:-1])
                        _union_pairs(disjoint, local[:-1, 0], left[1:])
                if count and window.row_off > y0:
                    top = dst.read(1, window=Window(window.col_off, window.row_off - 1, window.width, 1))[0]
                    _union_pairs(disjoint, local[0], top)
                    if connectivity == 8:
                        _union_pairs(disjoint, local[0, 1:], top[:-1])
                        _union_pairs(disjoint, local[0, :-1], top[1:])
                if count and connectivity == 8 and window.col_off > x0 and window.row_off > y0:
                    corner = dst.read(
                        1, window=Window(window.col_off - 1, window.row_off - 1, 1, 1))[0, 0]
                    if local[0, 0] and corner:
                        disjoint.union(int(local[0, 0]), int(corner))
                # 上一行块已写完，四块交点还需连接左下块的右上角与右上块的左下角。
                right = window.col_off + window.width
                if connectivity == 8 and window.row_off > y0 and right < x1 and local[0, -1]:
                    corner = dst.read(1, window=Window(right, window.row_off - 1, 1, 1))[0, 0]
                    if corner:
                        disjoint.union(int(local[0, -1]), int(corner))
                dst.write(local, 1, window=window)
                next_id += count
                if progress_callback is not None:
                    progress_callback(done, total_windows)
    roots = {value: disjoint.find(value) for value in disjoint.parent}
    return roots


def _root_lookup(roots, decisions=None):
    """原始标签连续编号，先按组件建表，每个窗口只做一次索引。"""
    import numpy as np

    lookup = np.zeros(len(roots) + 1, dtype="int32" if decisions is None else "uint8")
    for label, root in roots.items():
        lookup[label] = root if decisions is None else decisions[root]
    return lookup


def _sum_components(local_counts, roots):
    counts = {}
    for label, count in enumerate(local_counts, 1):
        root = roots[label]
        counts[root] = counts.get(root, 0) + count
    return counts


def _fill_small_holes(mask_path, output_path, max_pixels, temp_dir,
                      valid_data_path=None, progress_callback=None, bounds=None):
    import numpy as np
    import rasterio
    from contextlib import ExitStack

    labels_path = os.path.join(temp_dir, "hole_labels.tif")
    local_counts, border_labels = [], set()
    roots = _label_components_stream(
        mask_path, labels_path, foreground=False, connectivity=4,
        local_counts=local_counts, border_labels=border_labels, bounds=bounds,
        progress_callback=(
            (lambda done, total: progress_callback(done, total, 0, 2))
            if progress_callback is not None else None))
    counts = _sum_components(local_counts, roots)
    border = {roots[label] for label in border_labels if label}
    lookup = _root_lookup(roots, {
        root: root not in border and count <= max_pixels for root, count in counts.items()})
    has_holes = lookup.any()
    current_count = 0
    with rasterio.open(mask_path) as src, ExitStack() as stack:
        valid_src = stack.enter_context(rasterio.open(valid_data_path)) if valid_data_path else None
        labels_src = stack.enter_context(rasterio.open(labels_path)) if has_holes else None
        total_windows, windows = _postprocess_blocks(src, bounds)
        profile = _scratch_profile(src.profile, "uint8", nodata=0, sparse=bounds is not None)
        with rasterio.open(output_path, "w", **profile) as dst:
            for done, window in enumerate(windows, 1):
                mask = src.read(1, window=window)
                if has_holes:
                    mask |= lookup[labels_src.read(1, window=window)]
                if valid_src is not None:
                    mask &= valid_src.read(1, window=window) != 0
                current_count += int(np.count_nonzero(mask))
                dst.write(mask, 1, window=window)
                if progress_callback is not None:
                    progress_callback(done, total_windows, 1, 2)
    try:
        os.remove(labels_path)
    except OSError:
        pass
    return current_count


def _morphology_pipeline(probability_path, config, temp_dir,
                         valid_data_path=None, progress=None, bounds=None):
    current = os.path.join(temp_dir, "threshold.tif")
    if progress is not None:
        progress.update("threshold", 0, 1)
    current_count, prob_stats = _threshold_probability(
        probability_path, current, float(config.get("threshold", 0.5)), bounds=bounds,
        progress_callback=(
            (lambda done, total: progress.update("threshold", done, total))
            if progress is not None else None))
    counts = {"threshold_pixel_count": current_count}

    def advance(output):
        nonlocal current
        previous = current
        current = output
        if previous != current and os.path.dirname(previous) == os.path.abspath(temp_dir):
            try:
                os.remove(previous)
            except OSError:
                pass

    def morph(phase, size, operations):
        nonlocal current_count
        # 空掩膜经闭运算、开运算或填洞后仍为空，保留所有阶段的审计计数。
        if not current_count:
            if progress is not None:
                progress.update(phase, 1, 1)
            return
        size = max(1, int(size))
        output = os.path.join(temp_dir, phase + ".tif")
        if progress is not None:
            progress.update(phase, 0, 1)
        current_count = _stream_binary_operation(
            current, output, _square_morphology(size, operations),
            len(operations) * (size // 2), valid_data_path, bounds=bounds,
            progress_callback=(
                (lambda done, total: progress.update(phase, done, total))
                if progress is not None else None))
        advance(output)

    closing = ("dilate", "erode")
    opening = ("erode", "dilate")
    if config.get("morph_closing", False):
        morph("closing", config.get("morph_close_size", 5), closing)
    counts["post_closing_pixel_count"] = current_count
    if config.get("fill_holes", False) and current_count:
        import rasterio
        with rasterio.open(current) as src:
            pixel_area = abs(float(src.transform.a * src.transform.e))
        max_pixels = max(1, int(float(config.get("max_hole_area_m2", 0) or 0) / pixel_area))
        output = os.path.join(temp_dir, "filled.tif")
        if progress is not None:
            progress.update("fill_holes", 0, 1)
        current_count = _fill_small_holes(
            current, output, max_pixels, temp_dir, valid_data_path, bounds=bounds,
            progress_callback=(
                (lambda done, total, pass_index, pass_count: progress.update(
                    "fill_holes", done, total, pass_index, pass_count))
                if progress is not None else None))
        advance(output)
    elif progress is not None:
        progress.update("fill_holes", 1, 1)
    counts["post_fill_holes_pixel_count"] = current_count
    if config.get("smooth_boundary", False):
        morph("smooth_boundary", config.get("smooth_size", 3), closing + opening)
    counts["post_smooth_pixel_count"] = current_count
    if config.get("morph_opening", True):
        morph("opening", config.get("morph_open_size", 3), opening)
    counts["post_opening_pixel_count"] = current_count
    return current, counts, prob_stats


def _write_audit_json(path, summary, components_path, component_count=0,
                      progress_callback=None):
    with open(path, "w", encoding="utf-8") as output:
        output.write("{\n")
        items = list(summary.items())
        for index, (key, value) in enumerate(items):
            output.write(json.dumps(str(key), ensure_ascii=False) + ": ")
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write(",\n")
        output.write('"components": [\n')
        first = True
        with open(components_path, "r", encoding="utf-8") as components:
            for done, line in enumerate(components, 1):
                if not first:
                    output.write(",\n")
                output.write(line.strip())
                first = False
                if progress_callback is not None:
                    progress_callback(done, max(1, component_count))
        output.write("\n]\n}\n")
    if progress_callback is not None:
        progress_callback(max(1, component_count), max(1, component_count))


def _chunk_median(database, key, count):
    """每次只读一个块。跨大斑块按浮点有序位分段选秩，保持精确中位数。"""
    import numpy as np

    def chunks():
        for (data,) in database.execute(
                "SELECT data FROM samples WHERE root=? AND rule=?", key):
            yield np.frombuffer(data, dtype="float64")

    lower, upper = (count - 1) // 2, count // 2
    if count <= DEFAULT_BLOCK_SIZE ** 2:
        values = np.concatenate(list(chunks()))
        values.partition((lower, upper))
        return (float(values[lower]) + float(values[upper])) / 2

    # 正数翻转符号位，负数取反，得到按数值递增的无符号整数键。
    sign = np.uint64(1 << 63)
    ones = np.uint64((1 << 64) - 1)
    ranks = [(0, lower), (0, upper)]
    for shift in (48, 32, 16, 0):
        histograms = {prefix: np.zeros(65536, dtype="int64") for prefix, _ in ranks}
        for values in chunks():
            bits = values.view("uint64")
            ordered = bits ^ np.where(bits & sign, ones, sign)
            digits = ordered >> shift
            for prefix, histogram in histograms.items():
                matched = digits if shift == 48 else digits[(digits >> 16) == prefix]
                histogram += np.bincount((matched & 65535).astype("int32"), minlength=65536)
        next_ranks = []
        for prefix, index in ranks:
            cumulative = np.cumsum(histograms[prefix])
            digit = int(cumulative.searchsorted(index, side="right"))
            skipped = int(cumulative[digit - 1]) if digit else 0
            next_ranks.append(((prefix << 16) | digit, index - skipped))
        ranks = next_ranks
    keys = np.array([prefix for prefix, _ in ranks], dtype="uint64")
    pair = (keys ^ np.where(keys & sign, sign, ones)).view("float64")
    return (float(pair[0]) + float(pair[1])) / 2


def _group_pixels(labels, valid):
    """仅对有效前景稳定分组，保留每个组件原有的行优先求和顺序。"""
    import numpy as np

    indices = np.flatnonzero(valid & (labels != 0))
    if not indices.size:
        return
    ids = labels.ravel()[indices]
    if ids.min() == ids.max():
        yield int(ids[0]), indices
        return
    order = np.argsort(ids, kind="stable")
    ids, indices = ids[order], indices[order]
    starts = np.flatnonzero(ids[1:] != ids[:-1]) + 1
    start = 0
    for end in (*starts, len(ids)):
        yield int(ids[start]), indices[start:end]
        start = end


def _component_rule_statistics(labels_path, roots, dem_filled_path, params, bundle, config,
                               temp_dir, counts, dem_usage, progress_callback=None, bounds=None):
    from contextlib import ExitStack, closing
    import numpy as np
    import rasterio
    from rasterio.windows import transform as window_transform
    from land_cover_classification.pytorch_inference_core import (
        _crs_unit,
        _factor_config,
        _factors_to_dict,
        _ordered_rule_items,
        compute_dem_factors,
    )

    enabled_rules = [(name, rule) for name, rule in _ordered_rule_items(config) if rule["enabled"]]
    mode = (dem_usage or {}).get("mode")
    dem_path = params.get("dem_path") if enabled_rules else None
    if not counts or mode in ("not_provided", "no_coverage"):
        return dict.fromkeys(counts, 1.0), dict.fromkeys(counts, 0.0), {}
    if not dem_path and mode == "full_coverage":
        return dict.fromkeys(counts, 0.0), dict.fromkeys(counts, 1.0), {}

    fill_counts = {}
    aggregates = {}
    median_counts = {}
    lookup = _root_lookup(roots)
    with ExitStack() as stack:
        labels_src = stack.enter_context(rasterio.open(labels_path))
        filled_src = (stack.enter_context(rasterio.open(dem_filled_path))
                      if mode != "full_coverage" else None)
        dem_src = stack.enter_context(rasterio.open(dem_path)) if dem_path else None
        if dem_src:
            unit = _crs_unit(labels_src.crs)
            factor_radius = _factor_radius(config, labels_src.transform, unit)
        database = None
        if dem_src and any(rule["stat"] == "median" for _, rule in enabled_rules):
            database = stack.enter_context(closing(sqlite3.connect(
                os.path.join(temp_dir, "component_values.sqlite"))))
            database.execute("PRAGMA journal_mode=OFF")
            database.execute("PRAGMA synchronous=OFF")
            database.execute("CREATE TABLE samples(root INTEGER, rule TEXT, data BLOB)")
        total_windows, windows = _postprocess_blocks(labels_src, bounds)
        stats_pass_count = 2 if database is not None else 1
        for done, core in enumerate(windows, 1):
            raw = labels_src.read(1, window=core)
            if raw.any():
                labels = lookup[raw]
                if filled_src is not None:
                    filled = filled_src.read(1, window=core) != 0
                    ids, sizes = np.unique(labels[filled & (labels != 0)], return_counts=True)
                    for root, size in zip(ids.tolist(), sizes.tolist()):
                        fill_counts[root] = fill_counts.get(root, 0) + size
                if dem_src:
                    expanded = _expand_window(core, factor_radius, labels_src.width, labels_src.height)
                    transform = window_transform(expanded, labels_src.transform)
                    dem, aligned_filled = _align_dem_window(
                        dem_src, labels_src.crs, transform, int(expanded.height), int(expanded.width))
                    valid = ~_crop_to_core(aligned_filled, expanded, core)
                    if np.any(valid & (labels != 0)):
                        raw_factors = compute_dem_factors(bundle, dem, transform, config, unit)
                        factors = _factors_to_dict(raw_factors, _factor_config(bundle, config))
                        arrays = [(name, rule["stat"], _crop_to_core(
                            factors[rule["factor"]], expanded, core).ravel())
                            for name, rule in enabled_rules]
                        for root, indices in _group_pixels(labels, valid):
                            for name, stat, array in arrays:
                                values = array[indices]
                                values = values[np.isfinite(values)]
                                if values.size:
                                    _aggregate_values(
                                        (root, name), stat, values, aggregates, median_counts, database)
            if progress_callback is not None:
                progress_callback(done, total_windows, 0, stats_pass_count)
        observed = {key: value[0] / value[1] if isinstance(value, tuple) else value
                    for key, value in aggregates.items()}
        if database is not None:
            database.execute("CREATE INDEX samples_lookup ON samples(root, rule)")
            for done, (key, count) in enumerate(median_counts.items(), 1):
                observed[key] = _chunk_median(database, key, count)
                if progress_callback is not None:
                    progress_callback(done, len(median_counts), 1, 2)
            if progress_callback is not None and not median_counts:
                progress_callback(1, 1, 1, 2)

    fill_fraction = {root: fill_counts.get(root, 0) / count for root, count in counts.items()}
    valid_fraction = {root: (count - fill_counts.get(root, 0)) / count for root, count in counts.items()}
    return fill_fraction, valid_fraction, observed


def _aggregate_values(key, stat, values, aggregates, median_counts, database):
    import numpy as np

    if stat == "mean":
        total, size = aggregates.get(key, (0.0, 0))
        aggregates[key] = total + float(values.sum(dtype="float64")), size + int(values.size)
    elif stat == "min":
        value = float(values.min())
        aggregates[key] = min(aggregates.get(key, value), value)
    elif stat == "max":
        value = float(values.max())
        aggregates[key] = max(aggregates.get(key, value), value)
    elif stat == "median":
        # 每个组件和规则在一个窗口内只写一行，避免逐像元 SQL 插入和排序。
        data = np.ascontiguousarray(values, dtype="float64")
        database.execute("INSERT INTO samples VALUES (?,?,?)", (*key, memoryview(data)))
        median_counts[key] = median_counts.get(key, 0) + int(values.size)


def _component_decisions(counts, pixel_area, config, fill_fraction,
                         valid_fraction, observed, dem_usage=None,
                         progress_callback=None):
    from land_cover_classification.pytorch_inference_core import (
        _compare_rule,
        _ordered_rule_items,
        _rule_threshold_value,
    )

    min_area = float(config.get("min_area_m2", 500.0))
    decisions = {}
    records = {}
    ordered_rules = _ordered_rule_items(config)
    enabled_rules = any(rule["enabled"] for _, rule in ordered_rules)
    total_components = max(1, len(counts))
    usage_mode = (dem_usage or {}).get("mode")
    for done, (root, count) in enumerate(counts.items(), 1):
        area = float(count * pixel_area)
        evaluations = []
        keep = True
        decision_rule = None
        rules_skipped = None
        if area < min_area:
            keep = False
            decision_rule = "min_area"
        elif enabled_rules and valid_fraction.get(root, 0.0) < 0.5:
            if usage_mode == "not_provided":
                rules_skipped = "dem_not_provided"
            elif usage_mode == "no_coverage":
                rules_skipped = "dem_no_coverage"
            else:
                rules_skipped = "dem_valid_fraction_lt_0.5"
        else:
            for rule_name, rule in ordered_rules:
                if not rule["enabled"]:
                    continue
                threshold = float(_rule_threshold_value(rule_name, rule))
                value = observed.get((root, rule_name))
                passed = _compare_rule(value, str(rule["operator"]), threshold)
                evaluation = {
                    "rule": rule_name,
                    "factor": str(rule["factor"]),
                    "stat": str(rule["stat"]),
                    "operator": str(rule["operator"]),
                    "threshold_value": threshold,
                    "observed_value": value,
                    "passed": bool(passed),
                }
                evaluations.append(evaluation)
                if not passed:
                    keep = False
                    decision_rule = rule_name
                    break
        decisions[root] = keep
        records[root] = {
            "area_m2": area,
            "fill_fraction": fill_fraction.get(root, 0.0),
            "valid_fraction": valid_fraction.get(root, 0.0),
            "rule_evaluations": evaluations,
            "rule": decision_rule,
            "rules_skipped": rules_skipped,
        }
        if progress_callback is not None:
            progress_callback(done, total_components)
    if progress_callback is not None and not counts:
        progress_callback(1, 1)
    return decisions, records, min_area


def _finalize_components(mask_path, output_path, dem_filled_path, params, bundle, config,
                         temp_dir, probability_stats,
                         stage_counts, runtime_metadata, inference_audit,
                         dem_usage, progress=None, bounds=None):
    import numpy as np
    import rasterio

    labels_path = os.path.join(temp_dir, "foreground_labels.tif")
    if progress is not None:
        progress.update("connected_components", 0, 1)
    local_counts = []
    roots = {}
    if stage_counts.get("post_opening_pixel_count") != 0:
        roots = _label_components_stream(
            mask_path, labels_path, foreground=True, connectivity=8, local_counts=local_counts,
            bounds=bounds,
            progress_callback=(
                (lambda done, total: progress.update("connected_components", done, total))
                if progress is not None else None))
    counts = _sum_components(local_counts, roots)
    with rasterio.open(mask_path) as src:
        pixel_area = abs(float(src.transform.a * src.transform.e))
        profile = _output_profile(src.profile, "uint8", nodata=0)
    if progress is not None:
        progress.update("dem_rules", 0, 1)
    fill_fraction, valid_fraction, observed = _component_rule_statistics(
        labels_path, roots, dem_filled_path, params, bundle, config, temp_dir,
        counts, dem_usage, bounds=bounds,
        progress_callback=(
            (lambda done, total, pass_index, pass_count: progress.update(
                "dem_rules", done, total, pass_index, pass_count))
            if progress is not None else None))
    if progress is not None:
        progress.update("component_decisions", 0, 1, 0, 2)
    decisions, records, min_area = _component_decisions(
        counts, pixel_area, config, fill_fraction, valid_fraction, observed,
        dem_usage=dem_usage, progress_callback=(
            (lambda done, total: progress.update(
                "component_decisions", done, total, 0, 2))
            if progress is not None else None))
    kept = sum(1 for keep in decisions.values() if keep)
    dropped = len(decisions) - kept
    components_path = os.path.join(temp_dir, "components.jsonl")
    with open(components_path, "w", encoding="utf-8") as handle:
        total_components = max(1, len(counts))
        for comp_id, root in enumerate(sorted(counts), 1):
            area = float(counts[root] * pixel_area)
            component = {
                "comp_id": comp_id,
                "pixel_count": counts[root],
                "area_m2": area,
                "threshold": float(config.get("threshold", 0.5)),
                "rule_evaluations": records[root]["rule_evaluations"],
                "dem_fill_fraction": records[root]["fill_fraction"],
                "dem_valid_fraction": records[root]["valid_fraction"],
                "decision": "keep" if decisions[root] else "drop",
            }
            if not decisions[root]:
                rule_name = records[root]["rule"]
                component["rule"] = rule_name
                if rule_name == "min_area":
                    component["threshold"] = min_area
                elif records[root]["rule_evaluations"]:
                    component.update(records[root]["rule_evaluations"][-1])
            elif records[root]["rules_skipped"]:
                component["rules_skipped"] = records[root]["rules_skipped"]
            handle.write(json.dumps(component, ensure_ascii=False) + "\n")
            if progress is not None:
                progress.update(
                    "component_decisions", comp_id, total_components, 1, 2)
    if progress is not None and not counts:
        progress.update("component_decisions", 1, 1, 1, 2)
    if progress is not None:
        progress.update("write_result", 0, 1)
    # 全部保留或全部丢弃时可跳过标签读取，零标签仍按窗口显式写出。
    lookup = _root_lookup(roots, decisions) if kept and dropped else None
    source_path = labels_path if lookup is not None else mask_path
    with rasterio.open(source_path) as src, rasterio.open(output_path, "w", **profile) as dst:
        total_windows, windows = _postprocess_blocks(src, bounds)
        for done, window in enumerate(windows, 1):
            if not kept:
                output = np.zeros((int(window.height), int(window.width)), dtype="uint8")
            else:
                output = src.read(1, window=window)
                if lookup is not None:
                    output = lookup[output]
            dst.write(output, 1, window=window)
            if progress is not None:
                progress.update("write_result", done, total_windows)
    summary = {
        "schema_version": int(config.get("schema_version", 1)),
        "contract": "explicit_dem_factors_v3",
        "dem_factors": config["dem_factors"],
        "training_data": config["training_data"],
        "runtime_resolution": runtime_metadata.get("runtime_resolution", {}),
        "resolution_warnings": runtime_metadata.get("resolution_warnings", []),
        "inference": inference_audit,
        "input_adapter": dict(params.get("input_adapter") or {}),
        "dem_usage": dem_usage,
        "rules": config.get("rules", {}),
        "rule_order": config.get("rule_order", list((config.get("rules") or {}).keys())),
        "threshold": float(config.get("threshold", 0.5)),
        "prob_stats": probability_stats,
        "prob_stats_method": "streaming_histogram_10000_bins",
        **stage_counts,
        "min_area_m2": min_area,
        "component_count": len(counts),
        "kept": kept,
        "dropped": dropped,
    }
    audit_path = output_path + ".postprocess.json"
    if progress is not None:
        progress.update("audit", 0, 1, kept=kept, dropped=dropped)
    _write_audit_json(
        audit_path, summary, components_path, len(counts),
        progress_callback=(
            (lambda done, total: progress.update(
                "audit", done, total, kept=kept, dropped=dropped))
            if progress is not None else None))
    summary["postprocess_path"] = audit_path
    return summary


def run_streaming_inference(params, progress_callback=None, *, model_loader=None):
    """执行不持有整图数组的推理、后处理与 GeoTIFF 写出。"""
    from land_cover_classification.pytorch_inference_core import (
        _crs_unit,
        _runtime_metadata,
        build_model,
        load_bundle,
        select_device,
    )
    import rasterio

    bundle = load_bundle(params["model_path"])
    device_cfg = select_device()
    if progress_callback is not None:
        progress_callback("load", 1, 1, device=device_cfg["name"])
    model = (model_loader or build_model)(bundle, device_cfg)
    output_path = os.path.abspath(params["output_path"])
    output_dir = os.path.dirname(output_path)
    os.makedirs(output_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lcc_stream_", dir=output_dir) as temp_dir:
        probability_path = os.path.join(temp_dir, "probability.tif")
        dem_filled_path = os.path.join(temp_dir, "dem_filled.tif")
        valid_data_path = os.path.join(temp_dir, "valid_data.tif")
        image_profile, config, dem_info, plan, inference_audit, dem_usage = _write_probability_raster(
            params, bundle, model, device_cfg, probability_path, dem_filled_path,
            valid_data_path,
            progress_callback, graph_cache=getattr(model_loader, "graph_cache", None))
        with rasterio.open(params["input_path"]) as image_src:
            runtime_metadata = _runtime_metadata(
                config, image_src.transform, _crs_unit(image_src.crs), dem_info)
            runtime_metadata["dem_usage"] = dem_usage
        postprocess_progress = _PostprocessProgress(progress_callback, config)
        bounds = None
        if inference_audit["pixel_window"] is not None:
            from rasterio.windows import Window
            bounds = _postprocess_window(
                image_profile["width"], image_profile["height"], Window(**inference_audit["pixel_window"]))
        mask_path, stage_counts, probability_stats = _morphology_pipeline(
            probability_path, config, temp_dir, valid_data_path,
            postprocess_progress, bounds=bounds)
        summary = _finalize_components(
            mask_path, output_path, dem_filled_path, params, bundle, config,
            temp_dir, probability_stats,
            stage_counts, runtime_metadata, inference_audit, dem_usage,
            postprocess_progress, bounds=bounds)
    if progress_callback is not None:
        progress_callback("write", 1, 1)
    return {
        "label_path": output_path,
        "postprocess_path": summary["postprocess_path"],
        "device": device_cfg["name"],
        "kept": summary["kept"],
        "dropped": summary["dropped"],
        "streaming": True,
        "tile_size": plan.tile_size,
        "core_size": plan.core_size,
        "halo": plan.halo,
        "roi": inference_audit if params.get("roi") else None,
        "dem_usage": dem_usage,
    }
