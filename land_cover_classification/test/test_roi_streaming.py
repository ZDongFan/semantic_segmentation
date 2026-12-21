# -*- coding: utf-8 -*-
"""画布范围 ROI 流式推理边界测试。"""

import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

from land_cover_classification.pytorch_streaming import (
    _expand_window,
    _initialize_roi_outputs,
    _morphology_pipeline,
    _output_profile,
    _postprocess_window,
    _validate_polygon_roi,
    _roi_pixel_window,
    _windows_in_window,
)


class _RasterShape:
    """提供 ROI 像素窗口换算所需的最小栅格接口。"""

    width = 100
    height = 80
    transform = from_origin(0, 80, 1, 1)


class RoiWindowTest(unittest.TestCase):
    """验证 canonical ROI 的像素裁剪与 halo 行为。"""

    def test_roi_rounds_outward_and_clips_to_image(self):
        """ROI 应向外取整到完整像素并裁剪到影像边界。"""
        window = _roi_pixel_window(_RasterShape(), {
            "mode": "canvas_intersection",
            "bounds": [20.2, 29.1, 50.7, 60.4],
            "crs_wkt": "test",
        })
        self.assertEqual(
            (window.col_off, window.row_off, window.width, window.height),
            (20, 19, 31, 32),
        )

        clipped = _roi_pixel_window(_RasterShape(), {
            "mode": "canvas_intersection",
            "bounds": [-10, 70, 10, 90],
            "crs_wkt": "test",
        })
        self.assertEqual(
            (clipped.col_off, clipped.row_off,
             clipped.width, clipped.height),
            (0, 0, 10, 10),
        )

    def test_roi_without_pixel_intersection_fails(self):
        """完全位于影像外的 ROI 不得退化为全图推理。"""
        with self.assertRaises(ValueError):
            _roi_pixel_window(_RasterShape(), {
                "mode": "canvas_intersection",
                "bounds": [110, 10, 120, 20],
                "crs_wkt": "test",
            })

    def test_core_windows_stay_in_roi_while_halo_can_leave_it(self):
        """核心窗口只覆盖 ROI，扩展读取可越过 ROI 边界。"""
        roi_window = Window(20, 10, 45, 30)
        cores = list(_windows_in_window(roi_window, 16))
        self.assertEqual(len(cores), 6)
        self.assertEqual(cores[0], Window(20, 10, 16, 16))
        self.assertEqual(cores[-1], Window(52, 26, 13, 14))

        expanded = _expand_window(cores[0], 5, 100, 80)
        self.assertEqual(expanded, Window(15, 5, 26, 26))


class DrawnPolygonProtocolTest(unittest.TestCase):
    """验证绘制范围协议和像素中心栅格化规则。"""

    def _roi(self, ring, bounds=(0, 0, 10, 10)):
        return {
            "mode": "drawn_polygon",
            "bounds": list(bounds),
            "crs_wkt": "test",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
        }

    def test_valid_polygon_is_normalized(self):
        """合法单外环 Polygon 应规范化为浮点坐标。"""
        geometry = _validate_polygon_roi(self._roi([
            [0, 0], [10, 0], [10, 10], [0, 10], [0, 0],
        ]))
        self.assertEqual(geometry["type"], "Polygon")
        self.assertEqual(geometry["coordinates"][0][0], [0.0, 0.0])

    def test_bounds_mismatch_is_rejected(self):
        """runner 不得盲目信任 UI 提供的 bounds。"""
        with self.assertRaisesRegex(ValueError, "bounds"):
            _validate_polygon_roi(self._roi([
                [0, 0], [10, 0], [10, 10], [0, 10], [0, 0],
            ], bounds=(0, 0, 9, 10)))

    def test_hole_and_open_ring_are_rejected(self):
        """孔洞和未闭合外环都必须明确失败。"""
        roi = self._roi([
            [0, 0], [10, 0], [10, 10], [0, 10], [0, 0],
        ])
        roi["geometry"]["coordinates"].append([
            [2, 2], [8, 2], [8, 8], [2, 8], [2, 2],
        ])
        with self.assertRaisesRegex(ValueError, "无孔洞"):
            _validate_polygon_roi(roi)
        with self.assertRaisesRegex(ValueError, "首尾闭合"):
            _validate_polygon_roi(self._roi([
                [0, 0], [10, 0], [10, 10], [0, 10],
            ]))

    def test_triangle_mask_uses_pixel_centers(self):
        """三角形外包矩形角落应无效，边界只按像素中心判断。"""
        from rasterio.features import geometry_mask

        # 斜边恰好压在中心时由 GDAL 决定边界归属，改为分别验证中心两侧。
        for edge in (9.9, 10.1):
            geometry = _validate_polygon_roi(self._roi([
                [0, 0], [edge, 0], [0, edge], [0, 0],
            ], bounds=(0, 0, edge, edge)))
            mask = geometry_mask(
                [geometry], out_shape=(10, 10),
                transform=from_origin(0, 10, 1, 1),
                invert=True, all_touched=False)
            rows, cols = np.indices(mask.shape)
            np.testing.assert_array_equal(mask, (cols + 0.5) + (9.5 - rows) < edge)


class RoiOutputInitializationTest(unittest.TestCase):
    """验证 ROI 外输出符合全尺寸 GeoTIFF 契约。"""

    def test_sparse_roi_matches_full_scan_with_edge_holes_and_diagonal(self):
        """验证稀疏区域外为 NoData，边界连通背景不会被当成内部小孔。"""
        with tempfile.TemporaryDirectory() as directory, patch(
                "land_cover_classification.pytorch_streaming.DEFAULT_BLOCK_SIZE", 32):
            base = dict(width=263, height=245, crs="EPSG:32650",
                        transform=from_origin(500000, 3000000, 2, 2))
            prob, dem, valid = [os.path.join(directory, n + ".tif") for n in ("p", "d", "v")]
            p_profile = _output_profile(base, "float32", nodata=np.nan, sparse=True)
            m_profile = _output_profile(base, "uint8", nodata=0, sparse=True)
            roi = Window(96, 64, 64, 96)
            bounds = _postprocess_window(263, 245, roi)
            self.assertEqual(bounds, Window(64, 32, 128, 160))
            self.assertEqual(_postprocess_window(263, 245, Window(256, 238, 7, 7)), Window(224, 224, 39, 21))
            data = np.full((96, 64), .9, dtype="float32")
            data[:24, 9:21] = .1
            data[20:25, 30:35] = .1
            data[31, 31] = np.nan
            with rasterio.open(prob, "w", **p_profile) as pd, rasterio.open(
                    dem, "w", **m_profile) as dd, rasterio.open(valid, "w", **m_profile) as vd:
                _initialize_roi_outputs(pd, dd, vd, 263, 245, bounds)
                pd.write(data, 1, window=roi)
                vd.write(np.isfinite(data).astype("uint8"), 1, window=roi)
            with rasterio.open(prob) as pd, rasterio.open(dem) as dd, rasterio.open(valid) as vd:
                outside = Window(0, 0, 32, 32)
                self.assertTrue(np.isnan(pd.read(1, window=outside)).all())
                self.assertFalse(dd.read(1, window=outside).any())
                self.assertFalse(vd.read(1, window=outside).any())
            config = dict(morph_closing=True, morph_close_size=4, smooth_boundary=True,
                          smooth_size=3, fill_holes=True, max_hole_area_m2=1e7, morph_opening=True)
            results = []
            for region in (None, bounds):
                path, counts, stats = _morphology_pipeline(prob, config, directory, valid, bounds=region)
                with rasterio.open(path) as ds:
                    results.append((ds.read(1), counts, stats))
            self.assertEqual(results[0][1:], results[1][1:])
            np.testing.assert_array_equal(results[0][0], results[1][0])
            self.assertEqual(results[1][0][64+8, 96+15], 0)
            self.assertEqual(results[1][0][64+22, 96+32], 1)
            self.assertEqual(results[1][0][64+31, 96+31], 0)

    def test_probability_is_nodata_and_masks_are_invalid(self):
        """未执行模型计算的区域必须显式写为 nodata 和无效。"""
        with tempfile.TemporaryDirectory(prefix="lcc_roi_test_") as directory:
            probability_path = os.path.join(directory, "probability.tif")
            filled_path = os.path.join(directory, "filled.tif")
            valid_path = os.path.join(directory, "valid.tif")
            base = {
                "driver": "GTiff",
                "width": 23,
                "height": 17,
                "count": 1,
                "transform": from_origin(0, 17, 1, 1),
                "crs": "EPSG:3857",
                "tiled": True,
                "blockxsize": 16,
                "blockysize": 16,
            }
            probability_profile = dict(
                base, dtype="float32", nodata=np.nan)
            mask_profile = dict(base, dtype="uint8", nodata=0)
            with rasterio.open(
                    probability_path, "w", **probability_profile) as probability,                     rasterio.open(filled_path, "w", **mask_profile) as filled,                     rasterio.open(valid_path, "w", **mask_profile) as valid:
                _initialize_roi_outputs(
                    probability, filled, valid, base["width"], base["height"])

            with rasterio.open(probability_path) as probability,                     rasterio.open(filled_path) as filled,                     rasterio.open(valid_path) as valid:
                self.assertEqual((probability.width, probability.height), (23, 17))
                self.assertTrue(np.isnan(probability.read(1)).all())
                self.assertFalse(filled.read(1).any())
                self.assertFalse(valid.read(1).any())


if __name__ == "__main__":
    unittest.main()
