# -*- coding: utf-8 -*-
"""使用真实 QGIS 控件验证工作区状态和交互边界。"""

import os
import shutil
import unittest
from unittest.mock import Mock, patch

from qgis.PyQt import QtWidgets
from qgis.PyQt.QtCore import Qt
from qgis.core import QgsApplication, QgsGeometry, QgsPointXY, QgsProject
from . import test_project_workflow as fixtures


class WorkflowUiTest(unittest.TestCase):
    """复用合成影像和真实本地项目，不启动推理或修改用户项目。"""

    setUpClass = classmethod(fixtures.ProjectWorkflowTest.setUpClass.__func__)
    setUp = fixtures.ProjectWorkflowTest.setUp
    tearDown = fixtures.ProjectWorkflowTest.tearDown
    add_feature = fixtures.ProjectWorkflowTest.add_feature

    def test_roi_candidate_clips_raster_and_preserves_manual_and_outside_features(self):
        """四邻域构面、ROI 窗口坐标、人工优先及旧推理外部区域须同时成立。"""
        from osgeo import gdal
        from qgis.core import QgsFeature, QgsRectangle, QgsVectorLayer
        from ..draft_session import layer_uri

        self.add_feature()
        d = self.dialog
        session = d._draft_session
        composer = d._draft_composer
        path = os.path.join(self.root, "进度测试.tif")
        source = gdal.Open(self.image_path)
        dst = gdal.GetDriverByName("GTiff").Create(path, 100, 100, 1, gdal.GDT_Byte,
                                                   options=["TILED=YES", "BIGTIFF=YES"])
        dst.SetGeoTransform(source.GetGeoTransform())
        dst.SetProjection(source.GetProjection())
        band = dst.GetRasterBand(1)
        band.SetNoDataValue(0)
        # ROI 内两个仅角点相邻的面，另有一个完全位于 ROI 外的面。
        for x, y in ((20, 70), (40, 50), (75, 10)):
            band.WriteRaster(x, y, 20, 20, bytes([1]) * 400)
        dst = source = None
        window = dict(col_off=10, row_off=40, width=50, height=55)
        candidate = composer.build_inference_candidate(session, path, 1, "new", pixel_window=window)
        layer = QgsVectorLayer(candidate, "候选", "ogr")
        self.assertTrue(layer.isValid())
        self.assertEqual(layer.featureCount(), 2)
        self.assertEqual(layer.extent(), QgsRectangle(500020, 3000010, 500060, 3000050))
        self.assertEqual({f["source_id"] for f in layer.getFeatures()}, {1, 2})
        self.assertEqual({f["origin"] for f in layer.getFeatures()}, {"inference"})
        layer = None
        # 通过独立图层构造旧推理记录，避免画布的手工编辑钩子把测试要素标记为 user。
        initial = QgsVectorLayer(layer_uri(session.generation_path), "旧推理", "ogr")
        self.assertTrue(initial.startEditing())
        old = QgsFeature(initial.fields())
        old.setGeometry(QgsGeometry.fromRect(QgsRectangle(500050, 3000030, 500080, 3000050)))
        for key, value in dict(class_id=1, class_name="landslide", source_id=2, feature_uuid="old-feature",
                               origin="inference", run_id="old").items():
            old[key] = value
        self.assertTrue(initial.addFeature(old))
        self.assertTrue(initial.commitChanges())
        initial = None
        roi = QgsGeometry.fromRect(QgsRectangle(500010, 3000005, 500060, 3000060))
        before = session.generation_path
        generation = composer.merge_inference_candidate_in_extent(session, candidate, roi, "new")
        self.assertEqual(session.generation_path, before)
        output = QgsVectorLayer(layer_uri(generation), "融合", "ogr")
        records = list(output.getFeatures())
        output = None
        self.assertEqual(sum(f.geometry().area() for f in records if f["origin"] == "user"), 400)
        self.assertEqual(sum(f.geometry().area() for f in records if f["run_id"] == "old"), 400)
        self.assertEqual(sum(f.geometry().area() for f in records if f["run_id"] == "new"), 600)
        self.assertEqual(len({f["feature_uuid"] for f in records}), len(records))
        self.assertTrue(all(f.geometry().isGeosValid() for f in records))
        with self.assertRaisesRegex(ValueError, "超出"):
            composer.build_inference_candidate(session, path, 1, "bad", pixel_window=dict(window, width=95))

    def test_idle_inference_completion_cannot_publish_after_cancel(self):
        d = self.dialog
        previous, current = Mock(), Mock()
        d._process = current
        d._inference_done = True
        try:
            with patch.object(d, "_on_process_completed") as completed:
                d._finish_reusable_inference(previous)
                d._cancel_requested = True
                d._finish_reusable_inference(current)
                completed.assert_not_called()
        finally:
            d._process = None

    def test_mismatched_result_and_early_exit_do_not_publish(self):
        from qgis.PyQt.QtCore import QProcess

        d = self.dialog
        d._reuse_inference = True
        d._label_path = os.path.join(self.root, "当前.tif")
        d._process = Mock()
        try:
            with patch.object(d, "_on_process_completed") as completed, \
                    patch.object(d, "_log_inference_error") as log, \
                    patch.object(d, "_on_process_output"), patch.object(d, "_cleanup_process"):
                d._on_process_finished(0, QProcess.NormalExit)
                self.assertIn("完成事件", log.call_args.args[0])
                d._consume_process_output('LCC_EVENT {"event":"done","label_path":"旧.tif"}\n')
                d._process.kill.assert_called_once()
                d._on_process_finished(0, QProcess.NormalExit)
                self.assertIn("不匹配", log.call_args.args[0])
                completed.assert_not_called()
        finally:
            d._process = None

    def test_split_utf8_and_final_fragment_keep_diagnostics(self):
        from .. import land_cover_classification_dialog as dialog_module

        d = self.dialog
        data = ('重复诊断\r\n重复诊断\n'
                'LCC_EVENT {"event":"progress","value":91,"stage":"postprocess","status":"后处理"}\n'
                'LCC_EVENT {"event":"error","message":"推理失败",'
                '"details":["外层","底层异常"],"traceback":"异常栈"}').encode("utf-8")
        for start in range(0, len(data), 5):
            d._consume_process_output(data[start:start+5])
        self.assertEqual(d.progressBar.value(), 91)
        self.assertFalse(d._process_error_message)
        d._consume_process_output(b"", final=True)
        self.assertEqual(d._process_error_details, ["外层", "底层异常"])
        self.assertEqual(d._process_output_buffer, b"")
        with patch.object(dialog_module, "QgsMessageLog") as logger:
            d._log_inference_error(d._inference_error_text(2))
            message = logger.logMessage.call_args.args[0]
        self.assertEqual(message.count("重复诊断"), 1)
        for entry in ("推理失败", "外层", "底层异常", "异常栈"):
            self.assertIn(entry, message)

    def test_fresh_profile_without_language(self):
        """首次启用插件时，用户配置可能还没有语言设置。"""
        from .. import classFactory
        with patch("land_cover_classification.land_cover_classification.QSettings") as settings:
            settings.return_value.value.return_value = None
            self.assertIs(classFactory(self.iface).iface, self.iface)

    def test_runtime_dialog_is_lightweight(self):
        """不安装、不导入依赖，复用窗口并检查分片日志和进度。"""
        from .. import pytorch_deps_check
        with patch.object(pytorch_deps_check, "venv_ready", return_value=False), \
                patch.object(pytorch_deps_check, "check_runtime", side_effect=AssertionError("启动时探测了依赖")):
            self.dialog.check_runtime_on_startup()
            installer = self.dialog._runtime_install_dialog
            self.assertNotIn("运行环境", [button.text() for button in
                                       self.dialog.findChildren(QtWidgets.QPushButton)])
            self.dialog.check_runtime_on_startup()
            self.assertIs(self.dialog._runtime_install_dialog, installer)
            self.assertTrue(installer._start.isEnabled())
            self.assertFalse(installer._running)
            self.assertIn("SAM3", installer._models.text())
            raw = "下载 https://user:secret@example.org/path?key=hidden\n".encode()
            with patch.object(installer._process, "readAllStandardOutput",
                              side_effect=[raw[:2], raw[2:19], raw[19:]]):
                for _ in range(3):
                    installer._read_output()
            self.assertIn("下载", installer._output.toPlainText())
            self.assertNotIn("secret", installer._output.toPlainText())
            self.assertNotIn("hidden", installer._output.toPlainText())
            installer._append("[download] 4 10 0.5")
            self.assertEqual(installer._progress.value(), 40)
            installer.close()

    def test_empty_generation_is_actionable(self):
        self.dialog._ensure_draft_session(self.image_path)
        self.dialog._publish_draft_generation(self.dialog._draft_session.generation_path)
        self.dialog._workflow_ui.refresh()
        self.assertEqual(self.dialog._draft_layer.featureCount(), 0)
        for name in ("save", "preview"):
            self.assertTrue(self.panel.buttons[name].isEnabled(), name)
        self.assertFalse(self.panel.buttons['upload_results'].isEnabled())
        self.panel.save()
        ui = self.dialog._workflow_ui
        ui.refresh()
        self.assertFalse(self.panel.buttons['upload_results'].isEnabled())
        self.assertTrue(self.dialog.exportRasterBtn.isEnabled())

    def test_missing_draft_disables_only_current_draft_actions(self):
        self.panel.image = None
        self.dialog._workflow_ui.refresh()
        self.assertFalse(self.panel.buttons["save"].isEnabled())
        self.assertFalse(self.panel.buttons["preview"].isEnabled())
        self.assertFalse(self.panel.buttons['upload_results'].isEnabled())
        self.assertFalse(self.dialog.aiStartBtn.isEnabled())

    def test_busy_blocks_mutations_and_recovers_from_real_conditions(self):
        self.add_feature()
        ui = self.dialog._workflow_ui
        self.panel.busy = True
        ui.refresh()
        self.assertFalse(self.panel.buttons["save"].isEnabled())
        self.assertFalse(self.dialog.exportRasterBtn.isEnabled())
        self.assertFalse(self.dialog.inputGroup.isEnabled())
        self.panel.busy = False
        self.panel.image = None
        ui.refresh()
        self.assertFalse(self.panel.buttons["save"].isEnabled())
        self.assertFalse(self.dialog.runBtn.isEnabled())

    def test_model_and_export_feedback_are_isolated(self):
        ui = self.dialog._workflow_ui
        ui.refresh()
        self.dialog.exportStatusLabel.setText("导出结果")
        self.dialog._refresh_models()
        self.assertEqual(self.dialog.exportStatusLabel.text(), "导出结果")
        self.dialog.statusLabel.setText("推理阶段")
        self.assertEqual(self.dialog.exportStatusLabel.text(), "导出结果")
        self.assertTrue(self.dialog.progressBar.isHidden())

    def test_project_failure_and_recovery_stay_in_project(self):
        ui = self.dialog._workflow_ui
        ui.refresh()
        self.dialog.exportStatusLabel.setText("导出结果")
        self.dialog.statusLabel.setText("推理结果")
        failure = Mock(side_effect=RuntimeError("连接失败"))
        self.panel.invoke(failure)
        self.assertIn("连接失败", self.panel.label.text())
        self.assertEqual(self.dialog.exportStatusLabel.text(), "导出结果")
        self.assertEqual(self.dialog.statusLabel.text(), "推理结果")
        self.panel.invoke(self.panel.refresh)
        self.assertNotIn("连接失败", self.panel.label.text())

    def test_save_marker_invalidates_after_edit(self):
        self.add_feature()
        self.panel.save()
        ui = self.dialog._workflow_ui
        ui.refresh()
        self.assertIn("已本地保存", ui.summary.text())
        layer = self.dialog._draft_layer
        layer.startEditing()
        feature = next(layer.getFeatures())
        layer.changeGeometry(feature.id(), QgsGeometry.fromWkt(
            "MULTIPOLYGON (((500011 3000010,500030 3000010,500030 3000030,500011 3000010)))"))
        ui.refresh()
        self.assertIn("尚未提交", ui.summary.text())
        layer.commitChanges()
        ui.refresh()
        self.assertIn("待保存", ui.summary.text())

    def test_single_run_dispatch_and_drawn_roi_guard(self):
        d = self.dialog
        ui = d._workflow_ui
        d.modelCombo.clear()
        d.modelCombo.addItem("测试模型", {"manifest": {"class_names": ["background", "landslide"]}})
        with patch("land_cover_classification.workflow_ui.pytorch_deps_check.venv_ready", return_value=True):
            with patch.object(d, "_on_run") as full, patch.object(d, "_on_run_canvas_extent") as canvas, patch.object(d, "_on_run_drawn_roi") as drawn:
                ui.scope.setCurrentIndex(0)
                ui.run()
                full.assert_called_once()
                ui.scope.setCurrentIndex(1)
                ui.run()
                canvas.assert_called_once()
                ui.scope.setCurrentIndex(2)
                ui.run()
                drawn.assert_not_called()
                d._drawn_roi_geometry = QgsGeometry.fromPolygonXY([[
                    QgsPointXY(0, 0), QgsPointXY(1, 0), QgsPointXY(0, 1), QgsPointXY(0, 0)]])
                d._drawn_roi_input_path = self.image_path
                ui.run()
                drawn.assert_called_once()
                d._drawn_roi_input_path = "another-image"
                ui.refresh()
                self.assertFalse(d.runBtn.isEnabled())

    def test_failed_or_cancelled_run_does_not_enable_undo(self):
        self.add_feature()
        d = self.dialog
        d._create_fusion_snapshot()
        d._workflow_ui.refresh()
        self.assertFalse(d.undoFusionBtn.isEnabled())
        d._fusion_undo_available = True
        d._workflow_ui.refresh()
        self.assertTrue(d.undoFusionBtn.isEnabled())
        d._invalidate_fusion_undo()
        d._workflow_ui.refresh()
        self.assertFalse(d.undoFusionBtn.isEnabled())

    def test_default_draft_display_survives_generation_publish(self):
        self.add_feature()
        d = self.dialog
        node = QgsProject.instance().layerTreeRoot().findLayer(d._draft_layer.id())
        self.assertTrue(node.itemVisibilityChecked())
        self.assertAlmostEqual(d._draft_layer.opacity(), 1.0)
        d._publish_draft_generation(d._draft_session.generation_path)
        self.assertTrue(node.itemVisibilityChecked())
        self.assertAlmostEqual(d._draft_layer.opacity(), 1.0)

    def test_input_and_model_details_stay_expanded_after_state_changes(self):
        d = self.dialog
        for busy in (False, True, False):
            self.panel.busy = busy
            d._workflow_ui.refresh()
            for widget in (d.inputGroup, d.modelRootLabel, d.modelRootEdit,
                           d.browseModelRootBtn, d.refreshModelsBtn, d.modelStatusLabel):
                self.assertFalse(widget.isHidden())
            self.assertEqual(d.inputGroup.isEnabled(), not busy)
            self.assertEqual(d.modelGroup.isEnabled(), not busy)

    def test_common_fields_keep_full_values_and_headers(self):
        self.add_feature()
        preview = self.panel._create_result_preview()
        try:
            table = preview.findChild(QtWidgets.QTableWidget, "resultAttributesTable")
            combo = preview.findChild(QtWidgets.QComboBox, "attributeFieldView")
            self.assertEqual(table.columnCount(), 24)
            visible = [table.horizontalHeaderItem(i).data(Qt.UserRole)
                       for i in range(table.columnCount()) if not table.isColumnHidden(i)]
            self.assertEqual(set(visible), {"class_name", "mj", "perimeter_m", "center_lon", "center_lat", "ztz", "source_id"})
            names = [table.horizontalHeaderItem(i).data(Qt.UserRole) for i in range(table.columnCount())]
            longitude = table.item(0, names.index("center_lon"))
            latitude = table.item(0, names.index("center_lat"))
            self.assertAlmostEqual(longitude.data(Qt.UserRole), 117.0002, places=3)
            self.assertAlmostEqual(latitude.data(Qt.UserRole), 27.1226, places=3)
            self.assertEqual(longitude.text(), '{:.7f}'.format(longitude.data(Qt.UserRole)))
            self.assertEqual(latitude.text(), '{:.7f}'.format(latitude.data(Qt.UserRole)))
            combo.setCurrentIndex(1)
            self.assertFalse(any(table.isColumnHidden(i) for i in range(24)))
        finally:
            preview.deleteLater()

    def test_selecting_image_keeps_current_tab(self):
        """通过真实文件输入信号切换影像，项目页和推理页均保持当前位置。"""
        d = self.dialog
        for index in range(2):
            if index == 0:
                d.mainTabWidget.setCurrentIndex(0)
            else:
                d.mainTabWidget.setCurrentWidget(d.inferenceTab.property('workflow_scroll') or d.inferenceTab)
            current = d.mainTabWidget.currentWidget()
            path = os.path.join(self.root, 'selected_{}.tif'.format(index))
            shutil.copyfile(self.image_path, path)
            d.inputFileWidget.setFilePath(path)
            QgsApplication.processEvents()
            self.assertEqual(os.path.normcase(d._input_path), os.path.normcase(path))
            self.assertIs(d.mainTabWidget.currentWidget(), current)

    def test_successful_fusion_keeps_current_tab(self):
        """融合完成仍更新进度和撤销状态，但不切换用户所在页签。"""
        self.add_feature()
        d = self.dialog
        d.mainTabWidget.setCurrentWidget(d.inferenceTab.property('workflow_scroll') or d.inferenceTab)
        current = d.mainTabWidget.currentWidget()
        d._dem_usage = {'mode': 'not_provided'}
        with patch.object(d, '_merge_inference_candidate_with_retry') as merge:
            d._finish_inference_fusion('candidate.gpkg', 'test-run')
        merge.assert_called_once_with('candidate.gpkg', 'test-run')
        self.assertIs(d.mainTabWidget.currentWidget(), current)
        self.assertEqual(d.progressBar.value(), 100)
        self.assertTrue(d._fusion_undo_available)
        self.assertIn('已融合', d.statusLabel.text())

    def test_tab_navigation_and_narrow_layout(self):
        self.add_feature()
        d = self.dialog
        d._workflow_ui.refresh()
        d.resize(400, 780)
        d.show()
        QgsApplication.processEvents()
        d._switch_to_draft_tab()
        self.assertIs(d.mainTabWidget.currentWidget().widget(), d.draftTab)
        d._switch_to_export_tab()
        self.assertIs(d.mainTabWidget.currentWidget().widget(), d.exportTab)
        self.assertGreater(d.maximumWidth(), 480)
        folder = os.environ.get("LCC_UI_SCREENSHOTS")
        if folder:
            os.makedirs(folder, exist_ok=True)
            for index in range(d.mainTabWidget.count()):
                d.mainTabWidget.setCurrentIndex(index)
                QgsApplication.processEvents()
                d.grab().save(os.path.join(folder, "tab_{}.png".format(index)))
            preview = self.panel._create_result_preview()
            preview.show()
            QgsApplication.processEvents()
            preview.grab().save(os.path.join(folder, "attributes.png"))
            preview.close()
            preview.deleteLater()


    def test_canvas_roi_transforms_crs_and_rejects_disjoint_extent(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsRectangle
        canvas = self.iface.mapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem(4326))
        converter = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem(32650), QgsCoordinateReferenceSystem(4326),
            QgsProject.instance())
        canvas.setExtent(converter.transformBoundingBox(QgsRectangle(500020, 3000020, 500040, 3000040)))
        roi = self.dialog._canvas_intersection_roi(self.image_path)
        self.assertEqual(roi["mode"], "canvas_intersection")
        self.assertLess(roi["bounds"][0], roi["bounds"][2])
        canvas.setExtent(QgsRectangle(0, 0, 1, 1))
        self.assertIsNone(self.dialog._canvas_intersection_roi(self.image_path))

    def test_cancelled_process_does_not_fuse_or_report_failure(self):
        d = self.dialog
        d._process = Mock()
        d._cancel_requested = True
        with patch.object(d, "_on_process_output"), patch.object(d, "_consume_process_output"), \
                patch.object(d, "_on_process_completed") as completed, \
                patch.object(d, "_log_inference_error") as error, \
                patch.object(d, "_cleanup_process"):
            d._on_process_finished(1, 1)
            completed.assert_not_called()
            error.assert_not_called()
            self.assertIn("已取消", d.statusLabel.text())
        d._process = None


    def test_real_buttons_preserve_zero_argument_slot_signatures(self):
        """点击真实 QPushButton，捕获 Qt 槽异常而非直接调用业务方法。"""
        d = self.dialog
        errors = []
        with patch("sys.excepthook", side_effect=lambda *args: errors.append(args)):
            with patch.object(d._ai_controller, "startable", return_value="测试前置条件"):
                d.aiStartBtn.setEnabled(True)
                d.aiStartBtn.click()
                d._warn.assert_called_with("测试前置条件")
            d._warn.reset_mock()
            d.exportRasterBtn.setEnabled(True)
            d.exportRasterBtn.click()
            d._warn.assert_called_with("当前没有可导出的草稿。")
            d.refreshModelsBtn.click()
            d.aiAppendDraftBtn.setEnabled(True)
            d.aiAppendDraftBtn.click()
            self.assertIn("没有有效", d.aiStatusLabel.text())
            QgsApplication.processEvents()
        self.assertEqual(errors, [])


    def test_destroyed_panel_disconnects_external_canvas_signal(self):
        """窗口销毁后真实画布切换工具不得再访问旧定时器。"""
        from qgis.PyQt import sip
        from qgis.gui import QgsMapToolPan
        d = fixtures.LandCoverClassificationDialog(self.iface)
        d._project_panel._started = True
        ui = d._workflow_ui
        timer = ui.timer
        errors = []
        with patch("sys.excepthook", side_effect=lambda *args: errors.append(args)):
            sip.delete(d)
            self.assertTrue(sip.isdeleted(timer))
            pan = QgsMapToolPan(self.iface.canvas)
            self.iface.canvas.setMapTool(pan)
            QgsApplication.processEvents()
            ui.schedule()
            self.iface.canvas.unsetMapTool(pan)
        self.assertEqual(errors, [])


    def test_ai_append_button_reuses_binding_without_self_blocking(self):
        """真实按钮进入追加状态后仍可写入同一影像的下一代草稿。"""
        self.add_feature()
        d = self.dialog
        d._ai_preview_geometry = QgsGeometry.fromWkt(
            "MULTIPOLYGON (((500050 3000050,500060 3000050,500060 3000060,500050 3000060,500050 3000050)))")
        generation = d._draft_session.generation_path
        d.aiAppendDraftBtn.setEnabled(True)
        with patch.object(d._draft_composer, "_run", side_effect=AssertionError("单对象不应整层合成")):
            d.aiAppendDraftBtn.click()
        self.assertNotEqual(d._draft_session.generation_path, generation)
        self.assertIsNone(d._ai_preview_geometry)
        self.assertTrue(any(f["origin"] == "user" for f in d._draft_layer.getFeatures()))

    def test_ai_recovery_does_not_block_next_object(self):
        """阻塞快照写入期间仍能继续编辑，保存等待最后版本并复用已完成的快照。"""
        from threading import Event
        from ..local_project import LocalProject
        from ..recovery import validate_source

        d = self.dialog
        d._workflow_ui.refresh()
        results = d._workflow_ui.sam3.results
        started, resume = Event(), Event()
        writer = LocalProject._write_recovery

        def delayed(*args):
            started.set()
            if not resume.wait(10):
                raise TimeoutError("写入草稿阻塞了主线程")
            return writer(*args)

        geometry = QgsGeometry.fromWkt("POLYGON ((500010 3000010,500020 3000010,"
                                       "500020 3000020,500010 3000020,500010 3000010))")
        with patch.object(LocalProject, "_write_recovery", staticmethod(delayed)):
            try:
                d._write_ai_geometry_to_draft(geometry, 1)
                self.assertTrue(started.wait(2))
                geometry.translate(30, 0)
                results.publish([("建筑", geometry)])
                self.assertEqual(d._draft_layer.featureCount(), 2)
                self.assertFalse(self.panel.is_saved)
                self.assertIsNone(d._draft_session.revision)
                d._workflow_ui.refresh()
                self.assertIn("正在写入自动恢复快照", d._workflow_ui.summary.text())
            finally:
                resume.set()
            self.panel.save()
        self.assertIsNone(self.panel._pending_recovery)
        self.assertTrue(self.panel.is_saved)
        row = self.panel.image
        working = self.panel.store.internal_path(row["active_generation"])
        self.assertEqual(str(working.parent), self.panel.store.working_directory(row["id"]))
        self.assertEqual(validate_source(self.panel, str(working)), 2)
        self.assertEqual(validate_source(self.panel, self.panel.store.snapshot(row["id"], row["draft_id"])), 2)

    def test_ai_close_reopens_latest_pending_edit(self):
        """连续写入后直接退出，重开项目仍要恢复最后一次写入的对象和类别。"""
        d = self.dialog
        d._workflow_ui.refresh()
        results = d._workflow_ui.sam3.results
        geometry = QgsGeometry.fromWkt("POLYGON ((500010 3000010,500020 3000010,"
                                       "500020 3000020,500010 3000020,500010 3000010))")
        for name in ("滑坡", "建筑", "河流"):
            results.publish([(name, geometry)])
            geometry.translate(25, 0)
        self.assertIsNotNone(self.panel._pending_recovery)
        expected = {f["feature_uuid"]: f["class_name"] for f in d._draft_layer.getFeatures()}
        self.assertEqual(len(expected), 3)
        d.close()
        self.assertIsNone(self.panel._pending_recovery)
        self.panel.reset_close_state()
        self.panel.refresh_images()
        self.panel.images.setCurrentIndex(1)
        self.panel.open_image()
        self.assertEqual({f["feature_uuid"]: f["class_name"] for f in d._draft_layer.getFeatures()}, expected)
        self.assertTrue(self.panel.is_saved)

    def test_ai_background_failure_retains_working_file(self):
        """自动恢复失败要告知用户，保留编辑结果并允许手动重试。"""
        from ..local_project import LocalProject
        self.add_feature()
        d = self.dialog
        with patch.object(LocalProject, "_write_recovery", side_effect=OSError("磁盘已满")):
            d._write_ai_geometry_to_draft(next(d._draft_layer.getFeatures()).geometry(), 1)
            self.panel.finish_recovery()
        self.assertTrue(self.panel._save_error)
        self.assertFalse(self.panel.is_saved)
        self.assertTrue(os.path.isfile(d._draft_session.generation_path))
        self.panel.save()
        self.assertTrue(self.panel.is_saved)

    def test_single_ai_write_preserves_unrelated_objects_and_rolls_back(self):
        """连续追加只融合相交同类面，保留推理来源、异类对象和失败前的版本。"""
        import uuid
        from qgis.core import QgsFeature, QgsRectangle, QgsVectorLayer
        from ..draft_session import layer_uri

        def rect(left, right):
            return QgsGeometry.fromRect(QgsRectangle(500000 + left, 3000010, 500000 + right, 3000020))

        d = self.dialog
        d._workflow_ui.refresh()
        results = d._workflow_ui.sam3.results
        self.assertTrue(d._ensure_draft_session())
        session = d._draft_session
        initial = QgsVectorLayer(layer_uri(session.generation_path), "推理草稿", "ogr")
        self.assertTrue(initial.startEditing())
        for index, geometry in enumerate([rect(10, 30), rect(40, 50)], 1):
            feature = QgsFeature(initial.fields())
            feature.setGeometry(geometry)
            for key, value in dict(class_id=1, class_name="landslide", source_id=index,
                                   feature_uuid=uuid.uuid4().hex, origin="inference", run_id="run").items():
                feature[key] = value
            self.assertTrue(initial.addFeature(feature))
        self.assertTrue(initial.commitChanges())
        initial = None
        d._publish_draft_generation(session.generation_path)
        layer = d._draft_layer
        with patch.object(d._draft_composer, "_run", side_effect=AssertionError("单对象不应整层合成")):
            d._write_ai_geometry_to_draft(rect(20, 50), 1)
            d._warn.assert_not_called()
            results.publish([("建筑", rect(18, 23))])
            building = next(f for f in layer.getFeatures() if f["class_name"] == "建筑")
            results.publish([("滑坡", rect(15, 25))])
        self.assertIs(d._draft_layer, layer)
        features = list(layer.getFeatures())
        self.assertEqual(len(features), 3)
        self.assertEqual(len({f["feature_uuid"] for f in features}), 3)
        self.assertEqual(len({f["source_id"] for f in features}), 3)
        self.assertEqual({(f["origin"], f["class_id"]): f.geometry().area() for f in features},
                         {("user", 1): 350, ("user", 2): 50, ("inference", 1): 50})
        self.assertEqual(next(f["run_id"] for f in features if f["origin"] == "inference"), "run")
        self.assertEqual(next(f["feature_uuid"] for f in features if f["class_id"] == 2),
                         building["feature_uuid"])
        def fail_write(*args):
            raise IOError("模拟写入失败")

        before = session.generation_path
        with patch.object(d._draft_composer, "_add_user_feature", new=fail_write):
            with self.assertRaisesRegex(IOError, "模拟写入失败"):
                results.publish([("滑坡", rect(10, 50))])
        self.assertEqual(session.generation_path, before)
        self.assertEqual({f["feature_uuid"] for f in layer.getFeatures()},
                         {f["feature_uuid"] for f in features})

    def test_busy_still_rejects_changing_image_binding(self):
        self.dialog._ai_appending = True
        try:
            with self.assertRaisesRegex(RuntimeError, "等待"):
                self.panel.bind_input(self.image_path + ".other")
        finally:
            self.dialog._ai_appending = False


    def test_placeholder_has_no_remote_actions(self):
        """项目页不再暴露远程发布、对比或请求线程入口。"""
        self.assertNotIn('publish', self.panel.buttons)
        self.assertNotIn('history', self.panel.buttons)
        self.assertFalse(hasattr(self.panel, '_client'))
        self.assertFalse(hasattr(self.panel, 'call'))


if __name__ == "__main__":
    unittest.main()
