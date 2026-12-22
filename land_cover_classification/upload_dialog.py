"""项目阶段浏览和当前影像滑坡上传。"""

import os

from qgis.PyQt import QtWidgets as W
from qgis.PyQt.QtCore import QAbstractItemModel, QModelIndex, Qt, QTimer
from qgis.core import QgsApplication, QgsCoordinateTransformContext, QgsProject

from . import upload_config as config
from .upload_client import UploadClient, valid_stage_id
from .upload_export import UploadExportTask, cleanup_directory


class Node:
    """保留父节点和原始编号，不依赖显示名称识别阶段。"""

    def __init__(self, data, parent):
        self.parent = parent
        self.depth = parent.depth + 1 if parent else 0
        self.label = str(data.get('label') or '').strip()
        self.identifier = str(data.get('id') or '')
        self.allowed = (self.depth == 2 and valid_stage_id(self.identifier)
                        and data.get('editPermission') is not False
                        and data.get('uploadFile') is not False)
        self.children = []
        self.row = 0


class StageModel(QAbstractItemModel):
    """按需提供树索引，迭代建立父子关系，搜索时保留祖先路径。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.root = Node({}, None)
        self.nodes = []
        self.query = ''

    def load(self, rows):
        nodes = []
        pending = [(self.root, item) for item in reversed(rows)]
        while pending:
            parent, item = pending.pop()
            if not isinstance(item, dict):
                raise ValueError('阶段树节点格式错误。')
            node = Node(item, parent)
            children = item.get('children')
            if children is None:
                children = []
            if not node.label or not isinstance(children, list):
                raise ValueError('阶段树缺少名称或子节点格式错误。')
            nodes.append(node)
            pending.extend((node, child) for child in reversed(children))
        self.search('', nodes)

    def search(self, query, nodes=None):
        self.beginResetModel()
        if nodes is not None:
            self.nodes = nodes
        self.query = query.strip().casefold()
        self.root.children.clear()
        for node in self.nodes:
            node.visible = self.query in node.label.casefold() or self.query == node.identifier
            node.children.clear()
        # 逆序向上标记匹配路径，再按原顺序重建可见子节点。
        for node in reversed(self.nodes):
            if node.visible:
                node.parent.visible = True
        for node in self.nodes:
            if node.visible:
                node.row = len(node.parent.children)
                node.parent.children.append(node)
        self.endResetModel()

    def columnCount(self, parent=QModelIndex()):
        return 1

    def rowCount(self, parent=QModelIndex()):
        return len((parent.internalPointer() if parent.isValid() else self.root).children)

    def index(self, row, column, parent=QModelIndex()):
        if not self.hasIndex(row, column, parent):
            return QModelIndex()
        node = parent.internalPointer() if parent.isValid() else self.root
        return self.createIndex(row, column, node.children[row])

    def parent(self, index):
        if not index.isValid():
            return QModelIndex()
        parent = index.internalPointer().parent
        if parent is self.root:
            return QModelIndex()
        return self.createIndex(parent.row, 0, parent)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        node = index.internalPointer()
        if role == Qt.DisplayRole:
            if node.depth == 2:
                return '{}  ·  阶段{}'.format(node.label, '' if node.allowed else '（不可上传）')
            return node.label
        if role == Qt.ToolTipRole:
            return node.identifier
        return None


class UploadDialog(W.QDialog):
    """每次打开独立认证，确认前不提交编辑或生成文件。"""

    def __init__(self, panel):
        super().__init__(panel)
        self.setModal(True)
        self.setWindowTitle('上传成果 · ' + ('测试环境' if config.DEBUG else '正式环境'))
        self.resize(760, 600)
        self.panel = panel
        self.identity = panel.upload_identity()
        self.client = UploadClient(self)
        self.task = self.directory = None
        self.closed = self.busy = False
        self.expanded = set()
        layout = W.QVBoxLayout(self)
        layer = panel.dialog._draft_layer
        info = W.QLabel()
        info.setTextFormat(Qt.PlainText)
        info.setWordWrap(True)
        info.setText('当前项目：{}    当前影像：{}\n当前草稿：{} 个要素{}。仅上传整层中的滑坡，确认时提交当前编辑。'.format(
            panel.project['name'], os.path.basename(panel.image['image_path']), layer.featureCount(),
            '，有未提交编辑' if layer.isModified() else ''))
        layout.addWidget(info)
        row = W.QHBoxLayout()
        self.search = W.QLineEdit()
        self.search.setPlaceholderText('搜索项目、阶段或下级节点名称，或输入完整节点 ID')
        self.search.setClearButtonEnabled(True)
        self.refresh = W.QPushButton('刷新列表')
        row.addWidget(self.search)
        row.addWidget(self.refresh)
        layout.addLayout(row)
        self.tree = W.QTreeView()
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        self.model = StageModel(self)
        self.tree.setModel(self.model)
        layout.addWidget(self.tree)
        self.selection = W.QLabel()
        self.status = W.QLabel()
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        for label in (self.selection, self.status):
            label.setWordWrap(True)
            label.setTextFormat(Qt.PlainText)
            layout.addWidget(label)
        self.progress = W.QProgressBar()
        layout.addWidget(self.progress)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Cancel)
        buttons.button(W.QDialogButtonBox.Cancel).setText('取消')
        self.confirm = buttons.addButton('确认上传', W.QDialogButtonBox.AcceptRole)
        layout.addWidget(buttons)
        for button in buttons.buttons() + [self.refresh]:
            button.setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        self.confirm.clicked.connect(self._confirm)
        self.refresh.clicked.connect(self.client.fetch_project_tree)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(250)
        self.search.textChanged.connect(self._search_changed)
        self.timer.timeout.connect(self._filter)
        self.tree.selectionModel().currentChanged.connect(self._select)
        self.client.status.connect(self._loading)
        self.client.tree_ready.connect(self._loaded)
        self.client.progress.connect(self._progress)
        self.client.uploaded.connect(self._success)
        self.client.failed.connect(self._failure)
        self._loading('正在获取访问凭证…')

    def _state(self, busy, message):
        self.busy = busy
        self.status.setText(message)
        self.progress.setVisible(busy)
        self.progress.setRange(0, 0)
        self.refresh.setEnabled(not busy)
        self.tree.setEnabled(not busy and bool(self.client.token))
        self.search.setEnabled(self.tree.isEnabled())
        self._select()

    def _loading(self, message):
        self.timer.stop()
        self.tree.setCurrentIndex(QModelIndex())
        self.model.load([])
        self._state(True, message)

    def _loaded(self, rows):
        self.search.clear()
        self.timer.stop()
        self.expanded.clear()
        try:
            self.model.load(rows)
        except ValueError as exc:
            self.model.load([])
            self._failure(str(exc))
            return
        available = any(node.allowed for node in self.model.nodes)
        self._state(False, self.client.auth_message or (
            '请选择项目下的第二层阶段。' if available else '暂无可选择阶段。'))
        self.client.auth_message = ''

    def _search_changed(self):
        self.confirm.setEnabled(False)
        self.timer.start()

    def _filter(self):
        query = self.search.text().strip()
        previous = self.tree.currentIndex().internalPointer()
        if not self.model.query and query:
            self.expanded = {node for node in self.model.nodes if node.children and
                             self.tree.isExpanded(self.model.createIndex(node.row, 0, node))}
        self.model.search(query)
        for node in self.model.nodes:
            if node.children and (query or node in self.expanded):
                self.tree.expand(self.model.createIndex(node.row, 0, node))
        if previous and previous.visible:
            self.tree.setCurrentIndex(self.model.createIndex(previous.row, 0, previous))
        self._select()
        self.status.setText('未找到匹配的节点。' if query and not self.model.rowCount()
                            else '请选择项目下的第二层阶段。')

    def _select(self):
        node = self.tree.currentIndex().internalPointer()
        allowed = bool(node and node.allowed)
        self.confirm.setEnabled(allowed and not self.busy and not self.timer.isActive()
                                and bool(self.client.token))
        self.selection.setText('已选阶段：{} > {}    阶段 ID：{}'.format(
            node.parent.label, node.label, node.identifier) if allowed else '请选择可上传的第二层阶段。')

    def _confirm(self):
        if not self.confirm.isEnabled():
            return
        self.stage_id = self.tree.currentIndex().internalPointer().identifier
        self._state(True, '正在生成滑坡 SHP 文件…')
        try:
            if self.panel.upload_identity() != self.identity:
                raise ValueError('项目、影像或草稿已切换，请重新打开上传窗口。')
            dialog = self.panel.dialog
            if not dialog._commit_layer_if_needed(dialog._draft_layer, preserve_edits=True):
                self._state(False, '草稿提交失败，请检查当前编辑。')
                return
            self.identity = self.panel.upload_identity()
            context = QgsCoordinateTransformContext(QgsProject.instance().transformContext())
            self.task = UploadExportTask(dialog._draft_session.generation_path, context,
                                         self.panel.image['image_path'])
            self.task.status.connect(self.status.setText)
            self.task.prepared.connect(self._prepared)
            if not QgsApplication.taskManager().addTask(self.task):
                raise RuntimeError('无法启动成果导出任务。')
        except Exception as exc:
            self.task = None
            self._failure(str(exc))

    def _prepared(self, directory, zip_path, error):
        self.task = None
        if self.closed:
            cleanup_directory(directory)
            return
        if directory is None:
            self._failure(error)
            return
        self.directory = directory
        try:
            if self.identity != self.panel.upload_identity():
                raise ValueError('当前草稿已切换，请重新打开上传窗口。')
            self.status.setText('正在上传…')
            self.client.upload_landslide(self.stage_id, zip_path)
        except Exception as exc:
            self._failure(str(exc))

    def _progress(self, sent, total):
        if total > 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(int(sent * 100 / total))

    def _cleanup(self):
        if self.directory:
            directory, self.directory = self.directory, None
            cleanup_directory(directory)

    def _failure(self, message):
        if not self.closed:
            self._cleanup()
            self._state(False, message)

    def _success(self):
        if not self.closed:
            self.accept()
            W.QMessageBox.information(self.panel, '提示', '上传成功')

    def done(self, result):
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        self.client.cancel()
        if self.task:
            self.task.cancel()
        self._cleanup()
        super().done(result)
