"""本地项目的 SAM3 试验工作区，模型与栅格运算全部由独立进程完成。"""
import json
from pathlib import Path
import tempfile
import uuid

from qgis.PyQt import QtWidgets as W
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.core import QgsGeometry, QgsMessageLog, Qgis

from .sam3_common import expanded_box, parse_targets, validate_targets, read_batch
from .sam3_map import Overlays, bounds
from .sam3_process import Sam3Process
from .sam3_results import Results
from .raster_input_adapter import source_fingerprint


class Sam3Panel(W.QWidget):
    def __init__(self, dialog):
        super().__init__(dialog.draftTab)
        self.d = dialog
        self.busy = False
        self.refining = self.queued = False
        self.binding = self.preview_binding = None
        self.preview_dir = None
        self.preparing = False
        self.adapter_check = QTimer(self)
        self.adapter_check.setSingleShot(True)
        self.adapter_check.timeout.connect(self.check_adapter)
        self.key = self.temp = self.preview = self.roi = self.replace = None
        self.history = []
        self.examples = {}
        self.map = Overlays(dialog.iface.mapCanvas())
        self.worker = Sam3Process(self)
        self.worker.progress.connect(self.progress)
        self.worker.completed.connect(self.complete)
        self.worker.failed.connect(self.fail)
        self._build()
        self.results = Results(dialog, self.combo, self.listing)
        dialog._project_panel.closing_requested.connect(self.reset)

    def _build(self):
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.toggle = W.QToolButton()
        self.toggle.setText('SAM3 智能识别（测试版）')
        self.toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.toggle.setCheckable(True)
        self.toggle.setArrowType(Qt.RightArrow)
        layout.addWidget(self.toggle)
        self.body = W.QWidget()
        layout.addWidget(self.body)
        self.body.hide()
        self.toggle.toggled.connect(self.expand)
        outer = W.QVBoxLayout(self.body)
        outer.setContentsMargins(0, 0, 0, 0)
        self.tabs = W.QTabWidget()
        self.tabs.setSizePolicy(W.QSizePolicy.Preferred, W.QSizePolicy.Maximum)
        outer.addWidget(self.tabs)
        pcs, pvs = W.QWidget(), W.QWidget()
        self.tabs.addTab(pcs, '概念识别')
        self.tabs.addTab(pvs, '单对象精修')
        self.tabs.currentChanged.connect(self.tab_changed)
        self.tabs.currentChanged.connect(self._adjust_tabs_height)
        grid = W.QGridLayout(pcs)
        self.input = W.QPlainTextEdit()
        self.input.setPlaceholderText('输入识别目标，如 滑坡、建筑、river')
        self.input.setFixedHeight(58)
        grid.addWidget(self.input, 0, 0, 1, 2)
        self.button(grid, 1, '解析目标', self.parse, '删除目标', self.delete)
        self.table = W.QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['目标名称', '英文提示词', '示例'])
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setMinimumSectionSize(42)
        self.table.horizontalHeader().setSectionResizeMode(W.QHeaderView.Stretch)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.table.setMaximumHeight(160)
        self.table.currentCellChanged.connect(self.redraw)
        self.table.itemChanged.connect(self.mark_prompt)
        grid.addWidget(self.table, 2, 0, 1, 2)
        self.button(grid, 3, '框选正例', lambda: self.tool('positive'),
                    '框选反例', lambda: self.tool('negative'))
        self.button(grid, 4, '撤销示例', self.undo_example, '清空示例', self.clear_examples)
        self.scope = W.QComboBox()
        self.scope.addItems(['整幅影像', '当前画布范围', '绘制范围'])
        grid.addWidget(W.QLabel('识别范围'), 5, 0)
        grid.addWidget(self.scope, 5, 1)
        self.button(grid, 6, '绘制范围', lambda: self.tool('roi'), '清除范围', self.clear_roi)
        self.threshold = W.QSlider(Qt.Horizontal)
        self.threshold.setRange(5, 95)
        label = W.QLabel()
        self.threshold.valueChanged.connect(lambda v: label.setText(f'置信度阈值 {v/100:.2f}'))
        self.threshold.setValue(50)
        grid.addWidget(label, 7, 0)
        grid.addWidget(self.threshold, 7, 1)
        note = W.QLabel('识别结果按类别自动合入当前草稿，不同类别用不同颜色显示。')
        note.setWordWrap(True)
        grid.addWidget(note, 8, 0, 1, 2)
        self.button(grid, 9, '开始识别', self.segment)
        grid = W.QGridLayout(pvs)
        hint = W.QLabel('框内外都可补点。左键加黄色＋，右键加红色×。按 Delete 可删除选中对象。')
        hint.setWordWrap(True)
        grid.addWidget(hint, 0, 0, 1, 2)
        self.button(grid, 1, '点选草稿对象', self.pick, '删除选中对象', self.delete_selected)
        self.name = W.QLineEdit('滑坡')
        self.name.setPlaceholderText('对象类别')
        self.name.setToolTip('精修保留原类别，新增对象可输入类别名称。')
        grid.addWidget(self.name, 2, 0)
        new_object = W.QPushButton('新增对象')
        new_object.clicked.connect(lambda: self.invoke(self.new_object))
        grid.addWidget(new_object, 2, 1)
        self.button(grid, 3, '恢复点选模式', lambda: self.tool('point'),
                    '矩形框选', lambda: self.tool('box'))
        self.button(grid, 4, '撤销提示', self.undo, '清空提示', self.reset_refine)
        self.button(grid, 5, '重新预测', self.predict, '确认写入草稿', self.confirm)
        self.controls = W.QWidget()
        grid = W.QGridLayout(self.controls)
        grid.setContentsMargins(0, 0, 0, 0)
        self.combo = W.QComboBox()
        self.combo.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        grid.addWidget(W.QLabel('识别历史 · 批次'), 0, 0)
        grid.addWidget(self.combo, 0, 1)
        self.listing = W.QListWidget()
        self.listing.setMaximumHeight(110)
        grid.addWidget(self.listing, 1, 0, 1, 2)
        self.button(grid, 2, '导入勾选类别到草稿', self.append,
                    '定位草稿对象', lambda: self.results.zoom())
        buttons = W.QHBoxLayout()
        self.cancel = W.QPushButton('取消识别')
        self.cancel.clicked.connect(self.cancel_job)
        self.stop = W.QPushButton('停止 SAM3')
        self.stop.clicked.connect(self.release)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.stop)
        outer.addLayout(buttons)
        self.bar = W.QProgressBar()
        outer.addWidget(self.bar)
        self.status = W.QLabel('请打开项目影像后选择识别模式。')
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        outer.addWidget(self.controls)
        self._adjust_tabs_height()

    def _adjust_tabs_height(self, index=None):
        """按当前页内容收紧选项卡，避免单对象精修留下概念识别页的空白高度。"""
        del index
        page = self.tabs.currentWidget()
        if page is None:
            return
        page_height = page.sizeHint().height()
        tab_height = self.tabs.tabBar().sizeHint().height()
        # QTabWidget 没有 QFrame 的 frameWidth，保留少量边框余量即可。
        self.tabs.setMaximumHeight(max(0, page_height + tab_height + 4))

    def button(self, grid, row, title, action, other=None, second=None):
        for column, (text, callback) in enumerate(((title, action), (other, second))):
            if text:
                btn = W.QPushButton(text)
                btn.clicked.connect(lambda checked=False, fn=callback: self.invoke(fn))
                grid.addWidget(btn, row, column, 1, 1 if other else 2)

    def invoke(self, fn):
        try:
            if not self.busy:
                return fn()
        except Exception as exc:
            self.status.setText(str(exc))
            return False

    def expand(self, opened):
        self.body.setVisible(opened)
        self.toggle.setArrowType(Qt.DownArrow if opened else Qt.RightArrow)
        if opened:
            self.redraw()
        else:
            self.release()

    def sync(self, image, busy):
        key = (image['project_id'], image['id']) if image else None
        if key != self.key:
            panel = self.d._project_panel
            following = key[0] if key else None
            if not key and panel.switching and panel.project:
                following = panel.project['id']
            self.reset(following=following)
            if image:
                try:
                    self.results.bind(image)
                    self.key = key
                    self.status.setText('已绑定当前影像，请解析目标或切换至单对象精修。')
                except Exception as exc:
                    self.status.setText(str(exc))
        self.tabs.setEnabled(bool(self.key) and not busy)
        self.controls.setEnabled(bool(self.key) and not busy)
        self.cancel.setEnabled((bool(self.worker.queue) and not self.worker.idle_project) or self.preparing)
        if self.preparing and not self.d._adapter_busy:
            self.adapter_check.start(0)
        self.stop.setEnabled(not busy)
        self.toggle.setEnabled(not self.busy and not self.preparing)

    def release(self, *, following=None):
        self.map.stop()
        self.map.clear()
        self.worker.unbind(self.key[0] if self.key else None, following)
        if self.preview_dir:
            self.preview_dir.cleanup()
            self.preview_dir = None
        self.binding = self.preview_binding = None
        self.refining = self.queued = False
        self.preview = None
        self.status.setText('SAM3 已停止。')

    def reset(self, *, following=None):
        self.adapter_check.stop()
        self.release(following=following)
        self.cleanup()
        self.key = self.roi = self.replace = None
        self.history.clear()
        self.name.setReadOnly(False)
        self.name.setText('滑坡')
        self.examples.clear()
        self.table.setRowCount(0)
        self.combo.clear()
        self.scope.setCurrentIndex(0)
        self.input.clear()
        self.busy = self.preparing = False
        self.bar.setValue(0)

    def mark_prompt(self, item):
        if item.column() == 1:
            missing = not item.text().strip()
            self.table.blockSignals(True)
            try:
                item.setToolTip('待补充英文提示词，或框选正例' if missing else '')
                item.setData(Qt.BackgroundRole, Qt.yellow if missing else None)
            finally:
                self.table.blockSignals(False)

    def parse(self):
        for name, text in parse_targets(self.input.toPlainText()):
            if name.casefold() in self.examples:
                continue
            i = self.table.rowCount()
            self.examples[name.casefold()] = []
            self.table.insertRow(i)
            item = W.QTableWidgetItem(name)
            item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            item.setCheckState(Qt.Checked)
            self.table.setItem(i, 0, item)
            prompt = W.QTableWidgetItem(text)
            self.table.setItem(i, 1, prompt)
            count = W.QTableWidgetItem('0+/0-')
            count.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self.table.setItem(i, 2, count)
        if self.table.rowCount() and self.table.currentRow() < 0:
            self.table.setCurrentCell(0, 0)
        self.status.setText('双击修改英文提示词，空白时需要正例框。')

    def selected_examples(self):
        item = self.table.item(self.table.currentRow(), 0)
        if not item:
            raise ValueError('请先选中一个目标。')
        return self.examples[item.text().casefold()]

    def delete(self):
        i = self.table.currentRow()
        if i >= 0:
            name = self.table.item(i, 0).text()
            self.table.removeRow(i)
            del self.examples[name.casefold()]
            self.redraw()

    def undo_example(self):
        items = self.selected_examples()
        if items:
            items.pop()
        self.redraw()

    def clear_examples(self):
        self.selected_examples().clear()
        self.redraw()

    def clear_roi(self):
        self.roi = None
        self.map.stop()
        self.redraw()

    def tab_changed(self):
        self.map.stop()
        self.redraw()

    def redraw(self):
        self.map.clear()
        if not self.key:
            return
        crs = self.results.crs
        if self.tabs.currentIndex() == 0:
            if self.roi:
                self.map.show(self.roi, crs, '#266bd5', 20)
            if self.table.currentRow() >= 0 and self.table.item(self.table.currentRow(), 2):
                examples = self.selected_examples()
                pos = sum(ex['positive'] for ex in examples)
                self.table.item(self.table.currentRow(), 2).setText(f'{pos}+/{len(examples)-pos}-')
                for ex in examples:
                    self.map.show(ex['box'], crs, '#19bc58' if ex['positive'] else '#ea3434')
        else:
            if self.preview:
                self.map.show(self.preview, crs, '#00ddeb', 90)
            prompts = self.prompts()
            if prompts['box']:
                rect = expanded_box(prompts['box'], prompts['points'], bounds(self.results.extent))
                self.map.show(rect, crs, '#008e47', 0)
            self.map.show_points(prompts['points'], crs)

    def exclusive(self, validate=True):
        d = self.d
        if d._workflow_ui.busy():
            raise ValueError('请先等待当前操作完成。')
        if d._ai_worker or d._ai_tool:
            d._stop_ai_editing(silent=True)
        d._finish_roi_tool()
        d._workflow_ui.inspector.stop_pick()
        if validate:
            self.results.validate()

    def tool(self, mode):
        if mode in ('positive', 'negative'):
            self.selected_examples()
        self.exclusive()
        self.map.start(mode, self.on_capture)
        self.status.setText({'point': '左键添加正点，右键添加负点，Esc 退出。',
                             'pick': '请在当前草稿的面内单击，Esc 退出。',
                             'roi': '左键绘制，右键完成，Esc 取消。'}.get(mode, '拖动左键绘制矩形，Esc 退出。'))

    def on_capture(self, mode, geometry, positive):
        try:
            if mode == 'delete':
                return self.invoke(self.delete_selected)
            if not self.busy or (mode == 'point' and self.refining and not self.worker.cancelled):
                return self.capture(mode, geometry, positive)
        except Exception as exc:
            self.status.setText(str(exc))
        return False

    def capture(self, mode, geometry, positive):
        g = self.map.image_geometry(geometry, self.results.crs)
        extent = self.results.extent
        if mode == 'pick':
            self.edit_feature(self.results.pick(g))
            return True
        if mode == 'point':
            p = g.asPoint()
            if not extent.contains(p):
                raise ValueError('点不在影像内。')
            self.history.append(('point', [p.x(), p.y(), int(positive)]))
        else:
            g = g.intersection(QgsGeometry.fromRect(extent))
            if g.isEmpty() or not g.isGeosValid() or g.area() <= 0:
                raise ValueError('范围与影像没有有效交集。')
            self.map.stop()
            if mode == 'roi':
                self.roi = g
                self.scope.setCurrentIndex(2)
            elif mode == 'box':
                self.history.append(('box', bounds(g)))
                self.map.start('point', self.on_capture)
            else:
                self.selected_examples().append(dict(box=bounds(g), positive=positive))
        if mode in ('point', 'box'):
            if self.refining:
                self.queued = True
                self.redraw()
            else:
                self.predict()
        else:
            self.redraw()
        return True

    def segment(self):
        targets = []
        for i in range(self.table.rowCount()):
            item = self.table.item(i, 0)
            if item.checkState() == Qt.Checked:
                targets.append(dict(name=item.text(), text=self.table.item(i, 1).text().strip(),
                                    examples=self.examples[item.text().casefold()]))
        validate_targets(targets)
        self.results.draft(required=False)
        roi = dict(mode='full')
        if self.scope.currentIndex() == 1:
            roi = self.d._canvas_intersection_roi(self.d._input_path)
            if not roi:
                raise ValueError('当前画布与影像没有有效交集。')
        elif self.scope.currentIndex() == 2:
            if not self.roi:
                raise ValueError('请先绘制有效范围。')
            roi = dict(mode='drawn_polygon', geometry=json.loads(self.roi.asJson(16)))
        self.map.stop()
        self.reset_refine()
        self.submit([dict(op='set_prompts', targets=targets),
                     dict(op='segment', config=dict(roi=roi, threshold=self.threshold.value()/100))])

    def reset_refine(self):
        self.history.clear()
        self.replace = self.preview = None
        self.preview_binding = None
        self.name.setReadOnly(False)
        self.name.setText('滑坡')
        self.redraw()

    def new_object(self):
        name = self.name.text()
        layer = self.results.draft(required=False)
        if layer is not None:
            layer.removeSelection()
        self.reset_refine()
        self.name.setText(name)
        self.tool('point')

    def pick(self):
        self.results.draft()
        self.tool('pick')

    def delete_selected(self):
        self.exclusive()
        reference, _ = self.results.deletion_target()
        self.busy = True
        try:
            self.d._workflow_ui.refresh()
            self.results.delete_selected(reference)
            self.map.stop()
            self.reset_refine()
            self.status.setText(f'已从草稿删除选中的「{label}」对象。')
        finally:
            self.finish()

    def edit_feature(self, feature):
        self.reset_refine()
        self.replace = (self.d._draft_session.generation_path, feature['feature_uuid'])
        self.name.setText('滑坡' if feature['class_id'] == 1 else feature['class_name'])
        self.name.setReadOnly(True)
        self.history.append(('box', bounds(feature.geometry())))
        self.tool('point')
        self.predict()

    def undo(self):
        if self.history:
            self.history.pop()
        self.preview = None
        self.redraw()
        if self.history:
            self.predict()

    def prompts(self):
        points = [v for kind, v in self.history if kind == 'point']
        rect = next((v for kind, v in reversed(self.history) if kind == 'box'), None)
        return dict(points=points, box=rect)

    def predict(self):
        self.preview = None
        self.redraw()
        prompts = self.prompts()
        if not prompts['box'] and not any(p[2] for p in prompts['points']):
            raise ValueError('请添加正点或矩形框。')
        self.submit([dict(op='refine', **prompts)])

    def confirm(self):
        name = self.name.text().strip()
        if not name or not self.preview:
            raise ValueError('请填写类别并先生成有效预览。')
        # publish 会在写入前核验项目、影像指纹和空间参考。
        self.exclusive(validate=False)
        if self.preview_binding != self.input_key():
            raise ValueError('输入影像或波段已变化，请重新预测。')
        selecting = self.replace is not None
        self.busy = True
        try:
            self.d._workflow_ui.refresh()
            self.results.publish([(name, self.preview)], self.replace)
            self.reset_refine()
            self.name.setText(name)
        finally:
            self.finish()
        # 延续本次操作，精修后选下一个对象，新增后从空提示开始。
        mode = 'pick' if selecting else 'point'
        if self.map.canvas.mapTool() is not self.map.tool or getattr(self.map.tool, 'mode', None) != mode:
            self.map.start(mode, self.on_capture)
        hint = '请点选下一个草稿对象。' if selecting else '可继续点选新增对象。'
        self.status.setText(f'已将「{name}」写入当前草稿。{hint}')

    def input_key(self):
        return (self.key, self.d._input_adapter_request_id, source_fingerprint(self.d._input_path),
                tuple(self.d._selected_sam_rgb_bands() or ()))

    def submit(self, commands):
        # 同一进程内只登记一次影像。转换缓存、文件或波段变化时必须重新探测。
        self.exclusive(validate=False)
        if (self.worker.process is not None and self.binding == self.input_key()
                and self.runtime_path.is_file()):
            self.launch(commands)
            return
        self.results.validate()
        self.status.setText('正在检查输入影像…')
        self.preparing = True
        def ready(path, _):
            if self.preparing:
                self.launch(commands, path)
        try:
            self.d._prepare_runtime_input(self.d._input_path, ready)
        finally:
            if not self.d._adapter_busy:
                self.check_adapter()

    def check_adapter(self):
        if self.preparing and not self.d._adapter_busy:
            self.preparing = False
            self.status.setText('影像适配未完成，请检查输入和运行环境。')
            self.d._workflow_ui.schedule()

    def launch(self, commands, path=None):
        self.preparing = False
        try:
            if path:
                self.results.validate()
                self.binding = self.input_key()
                self.runtime_path = Path(path)
                commands.insert(0, dict(op='set_image', image=self.results.expected, path=path,
                                        bands=self.d._selected_sam_rgb_bands()))
            self.refining = commands[-1]['op'] == 'refine'
            if self.refining:
                if not self.preview_dir:
                    self.preview_dir = tempfile.TemporaryDirectory(prefix='sam3-preview-', ignore_cleanup_errors=True)
                self.preview_path = Path(self.preview_dir.name) / 'preview.wkb'
                commands[-1]['preview'] = str(self.preview_path)
            else:
                self.results.validate()
                root = self.results.root
                root.mkdir(exist_ok=True, parents=True)
                self.temp = tempfile.TemporaryDirectory(prefix='.working-', dir=root, ignore_cleanup_errors=True)
                self.stage = Path(self.temp.name) / uuid.uuid4().hex
                self.stage.mkdir()
                commands[-1]['directory'] = str(self.stage)
            self.busy = True
            self.bar.setValue(0)
            self.status.setText('正在预测…' if self.worker.process else '正在启动 SAM3…')
            self.d._workflow_ui.refresh()
            self.d._release_idle_inference()
            self.worker.start(commands)
            self.cancel.setEnabled(True)
        except Exception as exc:
            self.fail(str(exc))

    def progress(self, data):
        total = data.get('total', 0)
        message = data['stage']
        if total:
            n = data['window']
            message += f" {data.get('category', '')} · 窗口 {n}/{total} · 候选 {data['count']}"
            self.bar.setValue(int((n-1)*95/total))
        self.status.setText(message)

    def cancel_job(self):
        self.queued = False
        if self.preparing:
            self.preparing = False
            self.d._input_adapter.cancel()
            self.status.setText('已取消 SAM3 影像适配。')
            return
        else:
            self.worker.cancel()
        self.status.setText('正在取消…')

    def predict_queued(self):
        # 忽略过期预览，仅补发一次包含所有新点的最新请求。
        self.queued = False
        self.launch([dict(op='refine', **self.prompts())])

    def complete(self, response):
        if response['op'] == 'refine' and self.queued:
            self.predict_queued()
            return
        try:
            if response['op'] == 'refine':
                geometry = QgsGeometry()
                geometry.fromWkb(self.preview_path.read_bytes())
                if geometry.isEmpty() or not geometry.isGeosValid():
                    raise ValueError('预览几何无效。')
                self.preview = geometry
                self.preview_binding = self.binding
                self.redraw()
                text = f"预览评分 {response['score']:.3f}，确认后写入草稿。"
            else:
                self.results.validate()
                read_batch(self.stage, self.results.expected)
                key = self.stage.name
                self.stage.rename(self.results.root / key)
                self.results.scan(key)
                if self.combo.currentData() != key:
                    raise ValueError('当前识别批次校验失败。')
                self.cancel.setEnabled(False)
                count = self.results.import_batch(automatic=True)
                text = f"已将 {count} 个识别对象按类别合入草稿。" if count else '未识别到对象，草稿保持不变。'
            self.status.setText(f"{text} {response['stats']['device']} · {response['elapsed']:.2f} 秒")
            self.bar.setValue(100)
            QgsMessageLog.logMessage(json.dumps(response, ensure_ascii=False), 'SAM3', Qgis.Info)
        except Exception as exc:
            self.status.setText(f'处理结果失败，已保存的历史批次保留。{exc}')
        finally:
            self.finish()

    def cleanup(self):
        if self.temp:
            self.temp.cleanup()
            self.temp = None

    def finish(self):
        self.cleanup()
        self.refining = self.queued = False
        self.busy = False
        self.d._workflow_ui.refresh()

    def fail(self, message):
        if self.queued and self.worker.process is not None and not self.worker.cancelled:
            self.predict_queued()
            return
        self.preview = None
        self.redraw()
        self.status.setText(message)
        self.finish()

    def append(self):
        self.exclusive()
        self.map.stop()
        self.busy = True
        try:
            self.d._workflow_ui.refresh()
            count = self.results.import_batch()
            if count:
                self.reset_refine()
                self.status.setText(f'已将 {count} 个历史对象按类别合入草稿。')
        finally:
            self.finish()
