# -*- coding: utf-8 -*-
"""LandCoverClassification 对话框。"""

import codecs
import platform
from pathlib import Path
import json
import shlex
import math
import os
import shutil
import sys
import tempfile
import uuid

from qgis.PyQt import sip, uic
from qgis.PyQt import QtWidgets
from qgis.PyQt.QtCore import (
    QProcess,
    QProcessEnvironment,
    QSettings,
    Qt,
    QTimer,
    QUrl,
    QVariant,
)
from qgis.PyQt.QtGui import QColor, QDesktopServices

from qgis.core import (
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsFillSymbol,
    QgsGeometry,
    QgsMapLayerProxyModel,
    QgsMessageLog,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsRendererCategory,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
    Qgis,
)
from qgis.gui import QgsFileWidget, QgsRubberBand

from . import pytorch_deps_check
from . import sam_deps_check, sam3_deps_check
from .vendor.sam_runtime.runtime_setup import clean_environment, redact
from .ai_edit_controller import AiEditController
from .ai_segment_tool import AiSegmentMapTool
from .inference_roi_tool import InferenceRoiMapTool
from .draft_session import (
    DraftComposer,
    DraftSession,
    layer_uri,
    validated_draft_layer,
)
from .export_service import ExportService
from .project_panel import ProjectPanel
from .workflow_ui import WorkflowUi, refresh_workflow
from .inference_controller import BundleContractError, InferenceController
from .pytorch_inference_core import GEOTIFF_CREATION_OPTIONS, is_georeferenced
from .pytorch_inference_runner import BoundedDiagnostics, decode_process_line
from .raster_input_adapter import (
    RasterInputError,
    RasterInputSession,
    create_conversion_task,
    inspect_with_qgis_gdal,
    resolve_source_path,
    same_source_path,
)
from .model_scan import get_model_info
from .model_scan import scan as scan_models

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__),
                 "land_cover_classification_dialog_base.ui"))

SETTINGS_GROUP = "LandCoverClassification"
FIELD_CLASS_ID = "class_id"
FIELD_CLASS_NAME = "class_name"
FIELD_SOURCE_ID = "source_id"
BACKGROUND_CLASS_NAMES = {"background"}
DRAFT_SIMPLIFY_PIXEL_TOLERANCE = 5
DRAFT_SMOOTH_ITERATIONS = 1
DRAFT_SMOOTH_OFFSET = 0.25
AI_GEOMETRY_SIMPLIFY_PIXEL_TOLERANCE = 2
AI_GEOMETRY_SMOOTH_ITERATIONS = 1
AI_GEOMETRY_SMOOTH_OFFSET = 0.25
AI_GEOMETRY_MAX_VERTICES = 2000
AI_PREVIEW_SIMPLIFY_PIXEL_TOLERANCE = 8
AI_PREVIEW_MAX_VERTICES = 6000
OUTPUT_FORMAT_RASTER = "raster"
OUTPUT_FORMAT_VECTOR = "vector"
OUTPUT_FORMAT_DXF = "dxf"
DXF_LAYER_FIELD = "Layer"
DXF_DEFAULT_LAYER_NAME = "landslide"

LANDSLIDE_CLASS_NAME = "landslide"
DRAFT_LAYER_NAME = "地物分类草稿"
DRAFT_LAYER_MARKER = "land_cover_classification/session_draft"
DRAFT_LAYER_MARKER_VALUE = "1"
DIALOG_PANEL_WIDTH = 400
FUSION_MAX_ATTEMPTS = 3

INFERENCE_STAGE_LABELS = {
    "start": "正在准备推理",
    "load": "正在加载模型",
    "dem": "正在对齐 DEM",
    "predict": "正在执行模型预测",
    "postprocess": "正在执行后处理",
    "write": "正在写出结果",
    "done": "推理完成",
}

def _default_model_root():
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "models", "semantic_segmentation")

def _python_executable():
    candidates = [sys.executable]
    osgeo_root = _osgeo4w_root()
    if osgeo_root:
        candidates.insert(0, os.path.join(osgeo_root, "bin", "python.exe"))
        apps_dir = os.path.join(osgeo_root, "apps")
        if os.path.isdir(apps_dir):
            for name in sorted(os.listdir(apps_dir)):
                if name.lower().startswith("python"):
                    candidates.append(os.path.join(apps_dir, name,
                                                   "python.exe"))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return sys.executable

def _osgeo4w_root():
    root = os.environ.get("OSGEO4W_ROOT")
    if root and os.path.isfile(os.path.join(root, "bin", "o4w_env.bat")):
        return root

    candidates = []
    prefix = _qgis_prefix_path()
    if prefix:
        apps_dir = os.path.dirname(prefix)
        candidates.append(os.path.dirname(apps_dir))
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidates.append(os.path.dirname(exe_dir))
    for path in os.environ.get("PATH", "").split(os.pathsep):
        if os.path.basename(path).lower() == "bin":
            candidates.append(os.path.dirname(path))

    for candidate in candidates:
        if candidate and os.path.isfile(os.path.join(candidate, "bin",
                                                    "o4w_env.bat")):
            return candidate
    return None

def _qgis_prefix_path():
    prefix = QgsApplication.prefixPath() or os.environ.get("QGIS_PREFIX_PATH")
    if prefix and os.path.isdir(prefix):
        return prefix

    root = os.environ.get("OSGEO4W_ROOT")
    apps_dir = os.path.join(root, "apps") if root else None
    if apps_dir and os.path.isdir(apps_dir):
        for name in sorted(os.listdir(apps_dir)):
            candidate = os.path.join(apps_dir, name)
            if name.lower().startswith("qgis") and os.path.isdir(candidate):
                return candidate
    return None

def _qgis_relative_path(*parts):
    prefix = _qgis_prefix_path()
    if prefix:
        path = os.path.join(prefix, *parts)
        if os.path.isdir(path):
            return path
    return None

def _qgis_pkg_data_path():
    try:
        path = QgsApplication.pkgDataPath()
    except AttributeError:
        path = None
    return path if path and os.path.isdir(path) else None

def _qgis_qt_plugin_path():
    return _qgis_relative_path("qtplugins")

def _qgis_python_path():
    candidates = [
        _qgis_relative_path("python"),
        os.path.join(_qgis_prefix_path() or "", "share", "qgis", "python"),
        os.path.join(_qgis_pkg_data_path() or "", "python"),
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate):
            return candidate
    return None

def _cmd_executable():
    system_root = os.environ.get("SystemRoot")
    candidate = (os.path.join(system_root, "System32", "cmd.exe")
                 if system_root else None)
    if candidate and os.path.exists(candidate):
        return candidate
    return "cmd.exe"

def _cuda_paths():
    roots = []
    for key, value in os.environ.items():
        if key in ("CUDA_PATH", "CUDA_HOME") or key.startswith("CUDA_PATH_"):
            if value and os.path.isdir(value) and value not in roots:
                roots.append(value)
    for path in os.environ.get("PATH", "").split(os.pathsep):
        parent = os.path.dirname(path)
        if "cuda" in path.lower() and os.path.isdir(parent):
            root = parent if os.path.basename(path).lower() == "bin" else path
            if root not in roots:
                roots.append(root)

    paths = []
    for root in roots:
        for rel in ("bin", "libnvvp"):
            path = os.path.join(root, rel)
            if os.path.isdir(path) and path not in paths:
                paths.append(path)
    return roots, paths

def _prepend_env_paths(env, key, parts):
    existing = env.value(key) or os.environ.get(key, "")
    merged = []
    for path in parts + existing.split(os.pathsep):
        if path and path not in merged:
            merged.append(path)
    env.insert(key, os.pathsep.join(merged))

def _prepend_path_parts(env, parts):
    _prepend_env_paths(env, "PATH", parts)

def _insert_existing(env, key, value):
    if value:
        env.insert(key, value)

def _env_passthrough_keys():
    keys = [
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "USERNAME",
        "USERDOMAIN",
        "HOMEDRIVE",
        "HOMEPATH",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "GDAL_DATA",
        "GDAL_DRIVER_PATH",
        "GEOTIFF_CSV",
        "PROJ_LIB",
        "QT_PLUGIN_PATH",
        "QGIS_PREFIX_PATH",
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
        "PYTHONHOME",
        "PYTHONPATH",
    ]
    for key in os.environ:
        if key.startswith(("CUDA", "CUDNN", "NVIDIA")):
            keys.append(key)
    return keys

def _shape_base_files(path):
    base, _ext = os.path.splitext(path)
    return [
        base + ext for ext in (
            ".shp", ".shx", ".dbf", ".prj", ".cpg", ".qpj", ".sbn", ".sbx")
    ]

def _remove_existing_shapefile(path):
    for candidate in _shape_base_files(path):
        if os.path.exists(candidate):
            os.remove(candidate)

class RuntimeInstallDialog(QtWidgets.QDialog):
    """用与手动安装相同的入口异步安装，持续展示并保存脱敏日志。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("AI 运行环境")
        self.resize(760, 480)
        self.setModal(False)
        self._running = False
        self._installed_mode = ""
        self._cancelled = False
        self._buffer = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._logfile = None
        self._cancel_file = None
        self._log_path = ""
        self._script = pytorch_deps_check._create_script_path()
        layout = QtWidgets.QVBoxLayout(self)
        self._device = QtWidgets.QLabel()
        self._device.setWordWrap(True)
        layout.addWidget(self._device)
        self._models = QtWidgets.QLabel()
        self._models.setWordWrap(True)
        layout.addWidget(self._models)
        self._progress = QtWidgets.QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.hide()
        layout.addWidget(self._progress)
        self._stage = QtWidgets.QLabel(
            "安装独立 Python、PyTorch、SAM2.1、SAM3 和地理处理组件。首次安装需联网，模型另行放置。")
        self._stage.setWordWrap(True)
        layout.addWidget(self._stage)
        self._output = QtWidgets.QPlainTextEdit()
        self._output.setReadOnly(True)
        layout.addWidget(self._output)
        buttons = QtWidgets.QHBoxLayout()
        self._start = QtWidgets.QPushButton("开始安装")
        self._copy = QtWidgets.QPushButton("复制手动安装命令")
        self._close = QtWidgets.QPushButton("关闭")
        self._check = QtWidgets.QPushButton("检查环境")
        self._check.clicked.connect(self._diagnose)
        actions = QtWidgets.QHBoxLayout()
        for label, slot in (
                ("打开模型目录", lambda: self._open(sam3_deps_check.ROOT / "models")),
                ("刷新模型", self._refresh_models),
                ("查看日志", self._open_logs),
                ("复制诊断", lambda: QtWidgets.QApplication.clipboard().setText(self._output.toPlainText()))):
            action = QtWidgets.QPushButton(label)
            action.clicked.connect(slot)
            actions.addWidget(action)
        layout.addLayout(actions)
        for button in (self._start, self._check, self._copy, self._close):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self._start.clicked.connect(self._begin)
        self._copy.clicked.connect(self._copy_command)
        self._close.clicked.connect(self.reject)
        self._process = QProcess(self)
        self._process.setProcessChannelMode(QProcess.MergedChannels)
        self._process.readyReadStandardOutput.connect(self._read_output)
        self._process.finished.connect(self._finished)
        self._process.errorOccurred.connect(self._error)

        self._model_status()
        self._gpu = QProcess(self)
        self._gpu.finished.connect(self._device_info)
        self._gpu.errorOccurred.connect(self._device_info)
        self._device_info()
        if shutil.which("nvidia-smi"):
            self._gpu.start("nvidia-smi", ["--query-gpu=name,driver_version", "--format=csv,noheader"])
            QTimer.singleShot(10000, self._gpu.kill)
        self._diagnostic = QProcess(self)
        self._diagnostic.finished.connect(self._diagnosed)
        self._diagnostic.errorOccurred.connect(self._diagnostic_error)
        self._buttons()

    def _device_info(self, *_):
        gpu = bytes(self._gpu.readAllStandardOutput()).decode("utf8", "replace").strip()
        mode = "CUDA（计算验证失败时回退 CPU）" if gpu else "CPU（未检测到 NVIDIA）"
        label = f"{platform.system()} {platform.release()} · {platform.machine()} · {64 if sys.maxsize > 2**32 else 32} 位 · QGIS {Qgis.QGIS_VERSION}"
        try:
            from .vendor.sam_runtime.runtime_setup import local_platform, manifest
            locks = manifest()["platforms"][local_platform()]["locks"]
            groups = [locks["common"], locks["cu128" if gpu else "cpu"]]
            if all(group["size_known"] for group in groups):
                size = sum(group["download_bytes"] for group in groups) / 2**30
                label += f"\n预计依赖下载 {size:.2f} GiB，建议预留 {max(2, size * 3):.1f} GiB（未计缓存与回退）"
        except (OSError, KeyError, ValueError, RuntimeError) as exc:
            label += f"\n清单提示 {exc}"
        self._device.setText(f"{label}\n{gpu} 推荐 {mode}")

    def _buttons(self):
        ready = pytorch_deps_check.venv_ready()
        busy = self._running or self._diagnostic.state() != QProcess.NotRunning
        self._check.setEnabled(ready and not busy)
        self._start.setEnabled(not ready and not busy)
        if ready and not busy and not self._log_path:
            root = sam3_deps_check.RUNTIME / "venv"
            state = "已发现旧版或未登记的独立解释器"
            if (root / ".installing").exists():
                state = "安装未完成，已保留目录"
            elif (root / "runtime-state.json").is_file():
                try:
                    data = json.loads((root / "runtime-state.json").read_text("utf8"))
                    state = f"已安装 {data['version']} · {data['mode'].upper()}"
                except (KeyError, AttributeError, TypeError, ValueError, OSError):
                    state = "环境状态记录异常"
            self._stage.setText(f"{state}。请点击检查环境查看可用组件。")

    def _refresh_models(self):
        self.parent()._refresh_models()
        self._model_status()

    def _model_status(self):
        count = self.parent().modelCombo.count()
        sam2 = "已放置" if sam_deps_check.model_ready() else "缺少 models/sam2/sam2.1_hiera_base_plus.pt"
        try:
            sam3_deps_check.require_model()
            sam3 = "已放置"
        except OSError as exc:
            sam3 = str(exc)
        self._models.setText(f"模型文件  ·  主模型清单 {count} 个  ·  SAM2 {sam2}\nSAM3 {sam3}")

    def _open(self, path):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self._append(f"无法打开 {path}")

    def _open_logs(self):
        root = (Path(os.getenv("LOCALAPPDATA", "")) / "LCCRuntime" if os.name == "nt"
                else sam3_deps_check.RUNTIME)
        if (root / "logs").is_dir():
            self._open(root / "logs")
        else:
            self._append("尚无安装日志。")

    def _diagnose(self):
        env = QProcessEnvironment()
        for key, value in sam_deps_check.runtime_environment().items():
            env.insert(key, value)
        self._diagnostic.setProcessEnvironment(env)
        self._diagnostic.start(sam3_deps_check.default_python_executable(),
                               [sam3_deps_check.__file__, "--json"])
        self._append("正在独立子进程中检查环境……")
        self._buttons()

    def _diagnostic_error(self, *_):
        self._append(self._diagnostic.errorString())
        self._buttons()

    def _diagnosed(self, *_):
        raw = bytes(self._diagnostic.readAllStandardOutput()).decode("utf8", "replace")
        try:
            values = json.loads(raw)
            labels = dict(environment="运行环境", main="主推理", geo="地理组件", gpu="GPU",
                          model="SAM3 权重", assets="离线资源", python_path="解释器")
            for name, value in values.items():
                if name != "ok":
                    self._append(f"{labels.get(name, name)}  {value}")
        except ValueError:
            self._append(raw + bytes(self._diagnostic.readAllStandardError()).decode("utf8", "replace"))
        self._buttons()

    def _copy_command(self):
        """Windows 命令可直接粘贴到 PowerShell，其他系统显式使用 Bash。"""
        command = ("& '" + self._script.replace("'", "''") + "'" if os.name == "nt"
                   else "bash " + shlex.quote(self._script))
        QtWidgets.QApplication.clipboard().setText(command)

    def _append(self, text):
        """只显示完整解码后的脱敏行，防止分块边界泄漏 URL 凭据。"""
        if text.startswith("[download] "):
            fields = text.split()
            if len(fields) == 4 and all(n.isdigit() for n in fields[1:3]):
                current, total = map(int, fields[1:3])
                self._progress.setRange(0, 100 if total else 0)
                if total:
                    self._progress.setValue(min(100, current * 100 // total))
                self._stage.setText(f"当前文件已下载 {current / 2**20:.1f} MiB · {fields[3]} MiB/s")
                return
        text = redact(text)
        self._output.appendPlainText(text.rstrip("\r\n"))
        if self._logfile:
            self._logfile.write(text.rstrip("\r\n") + "\n")
            self._logfile.flush()
        if text.startswith("[stage] 已验证计算模式 "):
            self._installed_mode = text.split()[-1]
        if text.startswith("[stage]"):
            self._progress.setRange(0, 0)
            self._stage.setText(text.strip())

    def _begin(self):
        """QProcess 启动脚本，QGIS 主进程只接收文本日志。"""
        if self._running or self._diagnostic.state() != QProcess.NotRunning:
            return
        try:
            log_dir = (os.path.join(os.environ["LOCALAPPDATA"], "LCCRuntime", "logs")
                       if os.name == "nt" else os.path.join(os.path.dirname(self._script), "logs"))
            os.makedirs(log_dir, exist_ok=True)
            self._log_path = os.path.join(log_dir, "qgis-install-{}.log".format(uuid.uuid4().hex))
            self._logfile = open(self._log_path, "w", encoding="utf-8")
            self._cancel_file = self._log_path + ".cancel"
        except (KeyError, OSError) as exc:
            self._append("无法创建安装日志: {}".format(exc))
            return
        env = QProcessEnvironment()
        for key, value in clean_environment(os.environ).items():
            env.insert(key, value)
        env.insert("LCC_CANCEL_FILE", self._cancel_file)
        self._process.setProcessEnvironment(env)
        self._process.setWorkingDirectory(os.path.dirname(self._script))
        self._cancelled = False
        self._decoder.reset()
        self._installed_mode = ""
        self._running = True
        self._buttons()
        self._progress.show()
        self._close.setText("取消安装")
        self._append("界面日志: {}".format(self._log_path))
        self._stage.setText("正在启动安装入口……")
        if os.name == "nt":
            # 工作目录已固定到脚本目录，避免 cmd 对含空格完整路径的二次解析。
            self._process.start(_cmd_executable(),
                                ["/d", "/c", "create_sam_venv.bat", "--non-interactive"])
        else:
            self._process.start("bash", [self._script, "--non-interactive"])

    def _read_output(self):
        """持续读取合并的 stdout/stderr，UTF-8 字符跨块时保留解码状态。"""
        self._buffer += self._decoder.decode(bytes(self._process.readAllStandardOutput()))
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._append(line)

    def _error(self, error):
        """保留 QProcess 原始错误；无法启动时也完成日志收尾。"""
        self._append("QProcess 错误 {}: {}".format(error, self._process.errorString()))
        if error == QProcess.FailedToStart:
            self._finished(-1, QProcess.CrashExit)

    def _finished(self, exit_code, exit_status):
        """安装成功只刷新状态，不自动开始推理。"""
        self._read_output()
        self._buffer += self._decoder.decode(b"", final=True)
        if self._buffer:
            self._append(self._buffer)
            self._buffer = ""
        self._running = False
        success = (not self._cancelled and exit_code == 0 and
                   exit_status == QProcess.NormalExit and pytorch_deps_check.venv_ready())
        result = "安装完成，环境已就绪；可关闭后手动运行推理。" if success else (
            "安装已取消，已保留目录及日志。" if self._cancelled else "安装未完成，请查看上方原始错误。")
        self._progress.hide()
        self._buttons()
        if success:
            if self._installed_mode:
                result = f"安装完成，已通过 {self._installed_mode} 验证。请放置模型并刷新。"
            self.parent()._workflow_ui.refresh()
        self._stage.setText(result)
        self._append("{}\n退出码: {}；进程状态: {}\n日志: {}".format(
            result, exit_code, exit_status, self._log_path))
        self.parent().statusLabel.setText(result)
        self._close.setText("关闭")
        self._close.setEnabled(True)
        if self._logfile:
            self._logfile.close()
            self._logfile = None
        if self._cancel_file and os.path.isfile(self._cancel_file):
            os.remove(self._cancel_file)

    def reject(self):
        """安装中关闭或按 Esc 视为取消，等待子进程停止后保留对话框。"""
        if self._running:
            try:
                with open(self._cancel_file, "w", encoding="utf-8") as handle:
                    handle.write("cancel\n")
            except OSError as exc:
                self._append("无法写入取消请求: {}".format(exc))
                return
            self._cancelled = True
            self._stage.setText("正在取消并停止安装子进程……")
            self._close.setEnabled(False)
            return
        super().reject()

    def closeEvent(self, event):
        """窗口关闭按钮遵循同样的取消语义。"""
        if self._running:
            self.reject()
            event.ignore()
        else:
            event.accept()


class LandCoverClassificationDialog(QtWidgets.QDialog, FORM_CLASS):

    def _configure_layout_constraints(self):
        self.setMinimumWidth(340)
        self.resize(DIALOG_PANEL_WIDTH, self.height())

        ignored = QtWidgets.QSizePolicy.Ignored
        preferred = QtWidgets.QSizePolicy.Preferred
        fixed = QtWidgets.QSizePolicy.Fixed
        compact_widgets = (
            self.layerCombo,
            self.inputFileWidget, self.mDemFile, self.outputDirWidget,
            self.outputFileWidget, self.rasterFileWidget,
            self.minAreaSpinBox,
        )
        for widget in compact_widgets:
            widget.setMinimumWidth(0)
            widget.setSizePolicy(ignored, fixed)

        for widget in (self.modelRootEdit, self.modelCombo):
            widget.setMinimumWidth(0)
            widget.setSizePolicy(QtWidgets.QSizePolicy.Expanding, fixed)
        self.thresholdSlider.setMinimumWidth(80)
        self.thresholdSlider.setSizePolicy(
            QtWidgets.QSizePolicy.Expanding, fixed)
        self.thresholdValueLabel.setFixedWidth(30)

        model_label_width = max(
            self.modelRootLabel.sizeHint().width(),
            self.modelLabel.sizeHint().width(),
        )
        for label in (self.modelRootLabel, self.modelLabel):
            label.setFixedWidth(model_label_width)

        postprocess_label_width = max(
            self.thresholdLabel.sizeHint().width(),
            self.minAreaLabel.sizeHint().width(),
        )
        for label in (self.thresholdLabel, self.minAreaLabel):
            label.setFixedWidth(postprocess_label_width)

        status_labels = (
            self.statusLabel, self.exportStatusLabel,
            self.aiStatusLabel, self.workflowHintLabel, self.aiHintLabel,
        )
        for label in status_labels:
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            label.setSizePolicy(ignored, preferred)

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.setupUi(self)
        self._configure_workflow_tabs()
        self._configure_layout_constraints()
        self._adapter_busy = False
        self._export_busy = False
        self._cancel_requested = False
        self._fusion_undo_available = False
        self.iface = iface
        self._process = None
        self._idle_inference = None
        self._reuse_inference = False
        self._inference_done = False
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.timeout.connect(self._release_idle_inference)
        self._active_inference_roi = None
        self._drawn_roi_geometry = None
        self._drawn_roi_input_path = None
        self._drawn_roi = None
        self._roi_tool = None
        self._roi_previous_tool = None
        self._roi_preview_band = None
        self._params_file = None
        self._launcher_file = None
        self._process_error_message = ""
        self._process_error_details = []
        self._process_error_traceback = ""
        self._process_output_buffer = b""
        self._process_diagnostics = BoundedDiagnostics()
        self._label_path = None
        self._label_pixel_window = None
        self._draft_session = DraftSession()
        self._draft_composer = DraftComposer()
        self._inference_controller = InferenceController()
        self._ai_controller = AiEditController()
        self._export_service = ExportService()
        self._input_adapter = RasterInputSession()
        self._input_adapter_request_id = 0
        self._draft_commit_completed = False
        self._working_image_change_in_progress = False
        self._stale_cleanup_scheduled = False
        self._connected_draft_layer_ids = set()
        self._draft_path = None
        self._draft_layer = None
        self._draft_layer_id = None
        self._input_layer = None
        self._input_path = None
        self._class_labels = []

        self._ai_tool = None
        self._ai_previous_tool = None
        self._ai_worker = None
        self._ai_worker_ready = False
        self._ai_request_seq = 0
        self._ai_pending_id = None
        self._ai_responses = {}
        self._ai_image_path = None
        self._ai_image_loaded = False
        self._ai_image_size = None
        self._ai_image_geotransform = None
        self._ai_image_crs = None
        self._ai_preview_geometry = None
        self._draft_layer_original_name = None
        self._ai_buffer = ""
        self._ai_predicting = False
        self._ai_appending = False
        self._ai_queued_points = None
        self._ai_prompt_layer_points = {"positive": [], "negative": []}

        self._init_defaults()
        self._wire_signals()
        self._refresh_models()
        self._project_panel = ProjectPanel(self)
        project_scroll = QtWidgets.QScrollArea(self.mainTabWidget)
        project_scroll.setWidgetResizable(True)
        project_scroll.setWidget(self._project_panel)
        self.mainTabWidget.insertTab(0, project_scroll, "项目")
        self.mainTabWidget.removeTab(self.mainTabWidget.indexOf(self.inferenceTab))
        self.mainTabWidget.insertTab(1, self.inferenceTab, "模型推理")
        self.mainTabWidget.setCurrentIndex(0)
        self._workflow_ui = WorkflowUi(self)

    def _configure_workflow_tabs(self):
        """把界面组织为当前草稿、推理和导出三个独立工作区。"""
        self.inferenceLayout.removeWidget(self.inputGroup)
        self.rootLayout.insertWidget(0, self.inputGroup)

        self.draftTab = QtWidgets.QWidget(self.mainTabWidget)
        self.draftLayout = QtWidgets.QVBoxLayout(self.draftTab)
        self.draftLayout.setContentsMargins(0, 0, 0, 0)
        self.exportLayout.removeWidget(self.aiEditGroup)
        self.draftLayout.addWidget(self.aiEditGroup)

        self.drawRoiBtn = QtWidgets.QPushButton("绘制推理范围", self.inferenceTab)
        self.clearRoiBtn = QtWidgets.QPushButton("清除范围", self.inferenceTab)
        self.runDrawnRoiBtn = QtWidgets.QPushButton("按绘制范围推理", self.inferenceTab)
        self.clearRoiBtn.setEnabled(False)
        self.runDrawnRoiBtn.setEnabled(False)
        self.canvasInferenceBtn = QtWidgets.QPushButton(
            "按当前画布范围推理", self.inferenceTab)
        self.undoFusionBtn = QtWidgets.QPushButton(
            "撤销上次模型推理", self.inferenceTab)
        self.undoFusionBtn.setEnabled(False)
        self.inferenceButtonsLayout.insertWidget(2, self.canvasInferenceBtn)
        self.inferenceButtonsLayout.insertWidget(3, self.undoFusionBtn)

        self.roiButtonsLayout = QtWidgets.QHBoxLayout()
        self.roiButtonsLayout.setContentsMargins(0, 0, 0, 0)
        expanding = QtWidgets.QSizePolicy.Expanding
        roi_widgets = (
            (self.drawRoiBtn, 6),
            (self.clearRoiBtn, 4),
            (self.runDrawnRoiBtn, 7),
        )
        for widget, stretch in roi_widgets:
            widget.setMinimumWidth(0)
            widget.setSizePolicy(
                expanding, QtWidgets.QSizePolicy.Preferred)
            self.roiButtonsLayout.addWidget(widget, stretch)
        buttons_index = self.inferenceLayout.indexOf(
            self.inferenceButtonsLayout)
        self.inferenceLayout.insertLayout(
            max(0, buttons_index), self.roiButtonsLayout)

        self.modelStatusLabel = QtWidgets.QLabel(self.modelGroup)
        self.modelStatusLabel.setWordWrap(True)
        self.modelLayout.addWidget(self.modelStatusLabel)
        self.draftLayout.addStretch(1)
        self.mainTabWidget.insertTab(0, self.draftTab, "草稿编辑")
        self.mainTabWidget.setTabText(
            self.mainTabWidget.indexOf(self.inferenceTab), "模型推理")
        self.mainTabWidget.setTabText(
            self.mainTabWidget.indexOf(self.exportTab), "导出")
    def _init_defaults(self):
        self.mainTabWidget.setCurrentIndex(0)
        settings = QSettings()
        default_root = _default_model_root()
        saved_root = settings.value(
            "{}/model_root".format(SETTINGS_GROUP), default_root)
        self.modelRootEdit.setText(saved_root)

        self.layerCombo.setFilters(QgsMapLayerProxyModel.RasterLayer)

        self.refreshModelsBtn.setText("")
        self.refreshModelsBtn.setIcon(
            self.style().standardIcon(QtWidgets.QStyle.SP_BrowserReload))
        self.refreshModelsBtn.setToolTip("刷新模型列表")
        for button in (self.browseModelRootBtn, self.refreshModelsBtn):
            button.setFixedSize(32, 22)

        try:
            self.refreshModelsBtn.setAutoRaise(True)
        except AttributeError:
            pass

        self.inputFileWidget.setStorageMode(QgsFileWidget.GetFile)
        self.inputFileWidget.setFilter(
            "影像文件 (*.tif *.tiff *.png *.jpg *.jpeg *.dat *.img *.ige)")
        self.outputDirWidget.setStorageMode(QgsFileWidget.GetDirectory)
        self.mDemFile.setStorageMode(QgsFileWidget.GetFile)
        self.mDemFile.setFilter("DEM 文件 (*.tif *.tiff *.vrt)")
        self.mDemFile.setDialogTitle("选择 DEM 文件")
        self.mDemFile.setToolTip("可不选择 DEM；允许只覆盖输入影像或当前画布范围的一部分。")
        last_dem_dir = settings.value("{}/last_dem_dir".format(SETTINGS_GROUP), "")
        if last_dem_dir:
            try:
                self.mDemFile.setDefaultRoot(last_dem_dir)
            except AttributeError:
                pass
        self.outputFileWidget.setFilter("Shapefile 文件 (*.shp)")
        self.outputFormatCombo.setItemData(0, OUTPUT_FORMAT_RASTER)
        self.outputFormatCombo.setItemData(1, OUTPUT_FORMAT_VECTOR)
        self.outputFormatCombo.setItemData(2, OUTPUT_FORMAT_DXF)
        self.rasterFileWidget.setFilter("GeoTIFF 影像 (*.tif *.tiff)")

        self.thresholdSlider.setRange(0, 10)
        self.thresholdSlider.setSingleStep(1)
        self.thresholdSlider.valueChanged.connect(
            self._on_threshold_slider_changed)
        self.minAreaSpinBox.setRange(0.0, 1000000000000.0)
        self.minAreaSpinBox.setDecimals(1)
        self.minAreaSpinBox.setSingleStep(100.0)

        self.layerRadio.setChecked(True)
        self.exportRasterBtn.setEnabled(False)
        self._on_input_source_changed()

    def _wire_signals(self):
        self.browseModelRootBtn.clicked.connect(self._on_browse_model_root)
        self.refreshModelsBtn.clicked.connect(self._refresh_models)
        self.modelRootEdit.editingFinished.connect(self._on_model_root_edited)
        self.modelCombo.currentIndexChanged.connect(self._on_model_changed)

        self.layerRadio.toggled.connect(self._on_input_source_changed)
        self.fileRadio.toggled.connect(self._on_input_source_changed)
        self.layerCombo.layerChanged.connect(self._suggest_output_paths)
        self.inputFileWidget.fileChanged.connect(self._suggest_output_paths)
        self.layerCombo.layerChanged.connect(self._on_working_image_changed)
        self.inputFileWidget.fileChanged.connect(self._on_working_image_changed)
        self.mDemFile.fileChanged.connect(self._on_dem_file_changed)

        self.runBtn.clicked.connect(self._on_run)
        self.canvasInferenceBtn.clicked.connect(
            self._on_run_canvas_extent)
        self.drawRoiBtn.clicked.connect(self._on_draw_inference_roi)
        self.clearRoiBtn.clicked.connect(self._clear_drawn_roi)
        self.runDrawnRoiBtn.clicked.connect(self._on_run_drawn_roi)
        self.cancelBtn.clicked.connect(self._on_cancel)
        self.exportRasterBtn.clicked.connect(self._on_export_raster)
        self.closeBtn.clicked.connect(self.close)
        self.exportCloseBtn.clicked.connect(self.close)

        self.aiStartBtn.clicked.connect(self._on_ai_start)
        self.aiStopBtn.clicked.connect(self._on_ai_stop)
        self.aiReactivateBtn.clicked.connect(self._on_ai_reactivate)
        self.aiUndoPointBtn.clicked.connect(self._on_ai_undo_point)
        self.aiClearPointsBtn.clicked.connect(self._on_ai_clear_points)
        self.aiAppendDraftBtn.clicked.connect(self._on_ai_append_draft)
        self.undoFusionBtn.clicked.connect(self._on_undo_fusion)

        QgsProject.instance().layersWillBeRemoved.connect(
            self._on_layers_will_be_removed)

    def _persist_model_root(self):
        QSettings().setValue(
            "{}/model_root".format(SETTINGS_GROUP), self.modelRootEdit.text())

    def _on_dem_file_changed(self, path):
        path = self._normalize_input_path(path)
        if path and os.path.exists(path):
            QSettings().setValue(
                "{}/last_dem_dir".format(SETTINGS_GROUP),
                os.path.dirname(path),
            )

        panel = getattr(self, "_project_panel", None)
        if panel and panel.active and not panel.switching:
            try:
                panel.bind_input(panel.image["image_path"])
            except Exception as exc:
                panel._set_inputs(panel.image["image_path"], panel.image["dem_path"])
                self._warn(str(exc))

    def _resolve_dem_path(self):
        path = self._normalize_input_path(self.mDemFile.filePath().strip())
        if not path:
            return None
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            self._warn("DEM 文件不存在或不可读: {}".format(path))
            return False
        QSettings().setValue(
            "{}/last_dem_dir".format(SETTINGS_GROUP), os.path.dirname(path))
        return path

    def _model_path_from_entry(self, entry):
        if isinstance(entry, dict):
            return entry.get("path")
        return entry

    def _pytorch_process_environment(self):
        env = QProcessEnvironment()
        for key, value in pytorch_deps_check.runtime_environment().items():
            env.insert(key, value)
        return env
    @refresh_workflow
    def _refresh_models(self):
        self.modelCombo.blockSignals(True)
        self.modelCombo.clear()
        root = self.modelRootEdit.text().strip()
        if not root or not os.path.isdir(root):
            self.modelCombo.blockSignals(False)
            self._set_postprocess_parameter_defaults(0.5, 500.0)
            self.modelStatusLabel.setText("模型根目录不存在:{}".format(root))
            return
        models = scan_models(root)
        if not models:
            self.modelCombo.blockSignals(False)
            self._set_postprocess_parameter_defaults(0.5, 500.0)
            self.modelStatusLabel.setText("目录 {} 下未发现可用的分割模型".format(root))
            return
        for entry in models:
            self.modelCombo.addItem(entry["name"], entry)
        self.modelCombo.blockSignals(False)
        self._on_model_changed()
        self.modelStatusLabel.setText("已发现 {} 个模型".format(len(models)))

    @staticmethod
    def _finite_float(value, fallback):
        """把模型配置值转换为有限浮点数，异常值使用回退值。"""
        number = LandCoverClassificationDialog._configured_float(value)
        return float(fallback) if number is None else number

    @staticmethod
    def _configured_float(value):
        """读取配置中的有限浮点数，无法读取时返回空值。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    def _set_postprocess_parameter_defaults(self, threshold, min_area_m2):
        """更新界面参数默认值，不保存到模型或跨会话持久化。"""
        threshold = min(max(self._finite_float(threshold, 0.5), 0.0), 1.0)
        min_area_m2 = max(self._finite_float(min_area_m2, 500.0), 0.0)
        self.thresholdSlider.setValue(int(round(threshold * 10)))
        self._on_threshold_slider_changed(self.thresholdSlider.value())
        self.minAreaSpinBox.setValue(min_area_m2)
        self._parameter_defaults = (self.thresholdSlider.value(), self.minAreaSpinBox.value())

    def _model_postprocess_defaults(self, entry):
        """按 postprocess.json、manifest.json 的优先级读取界面默认值。"""
        manifest = entry.get("manifest", {}) if isinstance(entry, dict) else {}
        model_path = self._model_path_from_entry(entry)
        postprocess = {}
        if model_path:
            postprocess_name = manifest.get("postprocess", "postprocess.json")
            if not isinstance(postprocess_name, str) or not postprocess_name:
                postprocess_name = "postprocess.json"
            try:
                postprocess_path = os.path.join(model_path, postprocess_name)
                with open(postprocess_path, "r", encoding="utf-8-sig") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    postprocess = loaded
            except (OSError, TypeError, ValueError):
                postprocess = {}

        threshold = self._configured_float(postprocess.get("threshold"))
        if threshold is None:
            threshold = self._configured_float(manifest.get("threshold"))
        min_area_m2 = self._configured_float(postprocess.get("min_area_m2"))
        return (0.5 if threshold is None else threshold), (500.0 if
                min_area_m2 is None else min_area_m2)

    @refresh_workflow
    def _on_model_changed(self, *args):
        """模型切换或刷新后恢复该 bundle 的默认后处理参数。"""
        entry = self.modelCombo.currentData()
        if not entry:
            self._set_postprocess_parameter_defaults(0.5, 500.0)
            return
        self._set_postprocess_parameter_defaults(*self._model_postprocess_defaults(entry))

    def _on_threshold_slider_changed(self, value):
        """同步显示概率阈值滑块的一位小数值。"""
        self.thresholdValueLabel.setText("{:.1f}".format(float(value) / 10.0))
    def _postprocess_overrides(self):
        """校验并返回当前会话的后处理参数覆盖字典。"""
        threshold = self.thresholdSlider.value() / 10.0
        min_area_m2 = self._finite_float(self.minAreaSpinBox.value(), float("nan"))
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            self._warn("概率阈值必须在 0 到 1 之间。")
            return None
        if not math.isfinite(min_area_m2) or min_area_m2 < 0.0:
            self._warn("滑坡最小保留面积必须是非负数。")
            return None
        return {
            "threshold": float(threshold),
            "min_area_m2": float(min_area_m2),
        }

    def _on_browse_model_root(self):
        current = self.modelRootEdit.text().strip() or _default_model_root()
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self, "选择模型根目录", current)
        if chosen:
            self.modelRootEdit.setText(chosen)
            self._persist_model_root()
            self._refresh_models()

    def _on_model_root_edited(self):
        self._persist_model_root()
        self._refresh_models()

    def _on_input_source_changed(self):
        layer_mode = self.layerRadio.isChecked()
        self.layerCombo.setEnabled(layer_mode)
        self.inputFileWidget.setEnabled(not layer_mode)
        self._suggest_output_paths()
        self._on_working_image_changed()

    def _draft_layer_source_path(self, layer):
        """返回草稿层 GeoPackage 路径，非 draft 子图层时返回空值。"""
        try:
            if str(layer.providerType()).lower() != "ogr":
                return None
            source = str(layer.source() or "")
            source_path, separator, layer_spec = source.partition("|")
            if not separator or "layername=draft" not in layer_spec.lower():
                return None
            source_path = os.path.abspath(source_path)
            if not source_path.lower().endswith(".gpkg"):
                return None
            return source_path
        except Exception:
            return None

    def _is_plugin_session_draft_layer(self, layer):
        """只按插件标记或受控临时路径识别草稿层。"""
        source_path = self._draft_layer_source_path(layer)
        if not source_path:
            return False
        try:
            marker = str(layer.customProperty(
                DRAFT_LAYER_MARKER, "") or "")
        except Exception:
            marker = ""
        if marker == DRAFT_LAYER_MARKER_VALUE:
            return True

        file_name = os.path.basename(source_path).lower()
        parent_path = os.path.dirname(source_path)
        session_dir = os.path.basename(parent_path).lower()
        if session_dir.startswith("lcc_draft_session_"):
            return True

        temp_root = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
        parent_path = os.path.normcase(os.path.realpath(parent_path))
        return (
            file_name.startswith("lcc_draft_")
            and parent_path == temp_root
        )

    def _protected_draft_layer_ids(self):
        """返回清理时必须保留的当前草稿层和活动图层 ID。"""
        protected = set()

        def protect(layer):
            try:
                if layer is not None and not sip.isdeleted(layer):
                    protected.add(layer.id())
            except Exception:
                pass

        protect(self._draft_layer)
        protect(self._draft_session.layer)
        if self._draft_layer_id:
            protected.add(self._draft_layer_id)
        try:
            protect(self.iface.activeLayer() if self.iface is not None else None)
        except Exception:
            pass
        return protected

    def _remove_stale_session_draft_layers(self, defer=False):
        """移除旧插件临时草稿层，始终保护当前层和活动层。"""
        if defer:
            if self._stale_cleanup_scheduled:
                return
            self._stale_cleanup_scheduled = True
            QTimer.singleShot(0, self._run_stale_session_draft_cleanup)
            return

        project = QgsProject.instance()
        protected_ids = self._protected_draft_layer_ids()
        stale_ids = [
            layer.id()
            for layer in project.mapLayers().values()
            if layer.id() not in protected_ids
            and self._is_plugin_session_draft_layer(layer)
        ]
        if stale_ids:
            project.removeMapLayers(stale_ids)
        self._remove_orphaned_draft_layer_tree_nodes()

    def _remove_orphaned_draft_layer_tree_nodes(self):
        """移除没有对应 QgsMapLayer 的插件草稿树节点。"""
        project = QgsProject.instance()
        layer_ids = set(project.mapLayers().keys())
        for node in list(project.layerTreeRoot().findLayers()):
            if node.layerId() in layer_ids:
                continue
            try:
                marker = str(node.customProperty(
                    DRAFT_LAYER_MARKER, "") or "")
            except Exception:
                marker = ""
            normalized_name = "".join(
                str(node.name() or "").lower().split())
            is_legacy_draft = (
                normalized_name == "".join(DRAFT_LAYER_NAME.lower().split())
                or ("ai" in normalized_name and "mask" in normalized_name)
            )
            if marker != DRAFT_LAYER_MARKER_VALUE and not is_legacy_draft:
                continue
            parent = node.parent()
            if parent is not None:
                parent.removeChildNode(node)

    def _run_stale_session_draft_cleanup(self):
        """在当前 Qt 图层模型信号返回后执行遗留草稿清理。"""
        try:
            self._remove_stale_session_draft_layers()
        finally:
            self._stale_cleanup_scheduled = False

    @refresh_workflow
    def _on_working_image_changed(self, *args, **kwargs):
        """影像通过基础校验后只加载或切换底图，不创建草稿层。"""
        ui = getattr(self, "_workflow_ui", None)
        if ui and ui.busy():
            return
        sender = self.sender()
        if sender is self.layerCombo and not self.layerRadio.isChecked():
            return
        if sender is self.inputFileWidget and not self.fileRadio.isChecked():
            return
        if self._working_image_change_in_progress:
            return
        self._working_image_change_in_progress = True
        try:
            self._initialize_working_image()
        finally:
            self._working_image_change_in_progress = False

    def _initialize_working_image(self):
        """只加载工作影像；会话草稿在首次产生结果时延迟创建。"""
        input_path = self._resolve_input_path()
        if not input_path or not os.path.isfile(input_path):
            return
        try:
            input_metadata = inspect_with_qgis_gdal(input_path)
            input_path = input_metadata["source_path"]
        except RasterInputError as exc:
            self._warn(str(exc))
            return
        panel = getattr(self, "_project_panel", None)
        if panel and not panel.switching:
            try:
                panel.bind_input(input_path)
            except Exception as exc:
                if panel.image:
                    panel._set_inputs(panel.image["image_path"], panel.image["dem_path"])
                self._warn(str(exc))
                return
        self._remove_stale_session_draft_layers(defer=True)

        if self._draft_session.is_active and (
                same_source_path(self._draft_session.input_path, input_path)):
            self._input_path = input_path
            self._input_layer = self._resolve_input_layer()
            if self._load_reference_input_layer() is None:
                self._warn("无法将工作影像加载到 QGIS 画布。")
            return

        if (not self._draft_session.is_active
                and same_source_path(self._input_path, input_path)):
            self._input_layer = self._resolve_input_layer()
            if self._load_reference_input_layer() is None:
                self._warn("无法将工作影像加载到 QGIS 画布。")
            return

        if self._draft_session.is_dirty:
            answer = QtWidgets.QMessageBox.question(
                self, "切换工作影像",
                "当前会话草稿尚未导出，切换影像后将丢失。是否继续？")
            if answer != QtWidgets.QMessageBox.Yes:
                return

        self._stop_ai_editing(silent=True)
        self._clear_drawn_roi()
        self._discard_draft_session()
        self._input_adapter.clear()
        self._input_adapter_request_id += 1
        try:
            self._input_path = input_path
            self._input_layer = self._resolve_input_layer()
            if self._load_reference_input_layer() is None:
                raise IOError("无法将工作影像加载到 QGIS 画布。")
            self._class_labels = ["background", LANDSLIDE_CLASS_NAME]
            self._draft_path = None
            self._label_path = None
            self._label_pixel_window = None
            self.exportRasterBtn.setEnabled(False)
            self.undoFusionBtn.setEnabled(False)
            self.statusLabel.setText(
                "工作影像已加载，可启动 AI 编辑或运行模型推理。")
        except Exception as exc:  # noqa: BLE001
            self._warn("加载工作影像失败: {}".format(exc))

    def _ensure_draft_session(self, input_path=None):
        """首次需要持久化结果时创建磁盘会话，但暂不加载 QGIS 图层。"""
        path = input_path or self._input_path or self._resolve_input_path()
        path = self._normalize_input_path(path)
        if not path or not os.path.isfile(path):
            self._warn("请先选择有效的工作影像。")
            return False
        path = os.path.abspath(path)
        panel = getattr(self, "_project_panel", None)
        if panel and not panel.switching:
            try:
                panel.bind_input(path)
            except Exception as exc:
                self._warn(str(exc))
                return False

        if self._draft_session.is_active:
            if same_source_path(self._draft_session.input_path, path):
                return True
            self._warn("当前会话草稿属于另一张影像，请先切换工作影像。")
            return False

        if self._load_reference_input_layer() is None:
            self._warn("无法将工作影像加载到 QGIS 画布。")
            return False
        try:
            generation = self._draft_session.begin(
                path, self._draft_composer.create_empty,
                directory=(panel.store.working_directory(panel.image['id'])
                           if panel and panel.active else None))
        except Exception as exc:  # noqa: BLE001
            self._warn("创建会话草稿失败: {}".format(exc))
            return False

        self._input_path = path
        self._class_labels = ["background", LANDSLIDE_CLASS_NAME]
        self._draft_path = generation
        self._draft_layer = None
        self._draft_layer_id = None
        return True

    @refresh_workflow
    def _discard_draft_session(self, preserve=False):
        """解除画布引用；退出保存失败时保留磁盘目录供人工恢复。"""
        if getattr(self, "_project_panel", None):
            self._project_panel.finish_recovery()
        if preserve and getattr(self, "_project_panel", None):
            self._project_panel.record_recovery('退出保存未完成')
        if preserve and self._layer_is_usable(self._draft_layer):
            self._draft_layer.blockSignals(True)
        layer_id = self._draft_layer_id
        if layer_id:
            self._connected_draft_layer_ids.discard(layer_id)
            try:
                QgsProject.instance().removeMapLayer(layer_id)
            except Exception:
                pass
        self._draft_layer = None
        self._draft_layer_id = None
        self._draft_path = None
        self._draft_session.layer = None
        try:
            QgsApplication.processEvents()
        except Exception:
            pass
        if preserve:
            directory = self._draft_session.active_directory
            self._draft_session = DraftSession()
            panel = getattr(self, "_project_panel", None)
            if panel and directory:
                panel.exit_notice("未确认保存成功，已保留草稿目录供人工恢复：{}".format(directory))
            return
        residue = self._draft_session.close()
        if residue:
            QTimer.singleShot(
                100, lambda path=residue: shutil.rmtree(path, ignore_errors=True))

    def _validate_draft_generation(self, generation):
        """校验 generation 文件、draft 子图层和固定字段契约。"""
        validated_draft_layer(generation)
        return os.path.abspath(generation)

    def _draft_layer_belongs_to_current_session(self, layer):
        """判断已加载草稿层是否来自当前 DraftSession 工作目录。"""
        source_path = self._draft_layer_source_path(layer)
        directory = self._draft_session.active_directory
        if not source_path or not directory:
            return False
        return (
            os.path.normcase(os.path.realpath(os.path.dirname(source_path)))
            == os.path.normcase(os.path.realpath(directory))
        )

    def _find_reusable_session_draft_layer(self):
        """优先返回当前会话已加载且仍注册在项目中的草稿层。"""
        project = QgsProject.instance()
        registered = project.mapLayers()
        candidates = [self._draft_layer, self._draft_session.layer]
        if self._draft_layer_id:
            candidates.append(registered.get(self._draft_layer_id))

        seen = set()
        for layer in candidates:
            try:
                layer_id = layer.id()
            except Exception:
                continue
            if layer_id in seen or layer_id not in registered:
                continue
            seen.add(layer_id)
            if (self._layer_is_usable(layer)
                    and self._is_plugin_session_draft_layer(layer)):
                return layer

        for layer in registered.values():
            if (self._layer_is_usable(layer)
                    and self._is_plugin_session_draft_layer(layer)
                    and self._draft_layer_belongs_to_current_session(layer)):
                return layer
        return None

    def _mark_session_draft_layer(self, layer):
        """在图层及树节点上写入插件草稿标记。"""
        try:
            layer.setCustomProperty(
                DRAFT_LAYER_MARKER, DRAFT_LAYER_MARKER_VALUE)
        except Exception:
            pass
        try:
            node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
            if node is not None:
                node.setCustomProperty(
                    DRAFT_LAYER_MARKER, DRAFT_LAYER_MARKER_VALUE)
        except Exception:
            pass

    def _connect_session_draft_layer(self, layer):
        """每个可见草稿层只连接一次原生编辑快照回调。"""
        layer_id = layer.id()
        if layer_id in self._connected_draft_layer_ids:
            return
        layer.editingStarted.connect(self._on_draft_editing_started)
        layer.beforeCommitChanges.connect(self._on_draft_before_commit)
        layer.afterCommitChanges.connect(self._on_draft_after_commit)
        layer.editingStopped.connect(self._on_draft_editing_stopped)
        self._connected_draft_layer_ids.add(layer_id)

    def _load_session_draft_layer(self, generation):
        """仅在没有可复用层时创建并注册一个新的可见草稿层。"""
        layer = QgsVectorLayer(
            layer_uri(generation), DRAFT_LAYER_NAME, "ogr")
        if not layer.isValid():
            raise IOError("无法加载会话草稿: {}".format(generation))
        self._mark_session_draft_layer(layer)
        project = QgsProject.instance()
        project.addMapLayer(layer, False)
        try:
            if layer.id() not in project.mapLayers():
                raise IOError("无法把会话草稿注册到 QGIS 项目。")
            self._connect_session_draft_layer(layer)
        except Exception:
            try:
                project.removeMapLayer(layer.id())
            except Exception:
                pass
            raise
        return layer

    @refresh_workflow
    def _publish_draft_generation(self, generation, background_recovery=False):
        """校验并发布 generation，始终复用同一个可见草稿层。"""
        generation = self._validate_draft_generation(generation)
        layer = self._find_reusable_session_draft_layer()
        created_layer = layer is None
        previous_style = None
        if created_layer:
            layer = self._load_session_draft_layer(generation)
        else:
            self._connect_session_draft_layer(layer)
            # setDataSource 可能重置渲染器，先保存当前分类的勾选状态和符号。
            renderer = layer.renderer()
            if isinstance(renderer, QgsCategorizedSymbolRenderer) and renderer.classAttribute() == FIELD_CLASS_ID:
                previous_style = renderer.clone()

        try:
            self._draft_session.activate_generation(generation, layer)
        except Exception:
            if created_layer:
                self._connected_draft_layer_ids.discard(layer.id())
                try:
                    QgsProject.instance().removeMapLayer(layer.id())
                except Exception:
                    pass
            raise

        self._draft_layer = layer
        self._draft_layer_id = layer.id()
        self._draft_path = generation
        self._draft_session.layer = layer
        panel = getattr(self, "_project_panel", None)
        if panel:
            panel.record_recovery(background=background_recovery)
        self._mark_session_draft_layer(layer)

        try:
            self._apply_vector_style(layer, draft=True, previous_style=previous_style)
            self._place_layer_above_input(layer)
            self._mark_session_draft_layer(layer)
            self._activate_layer(layer)
        except Exception as exc:  # noqa: BLE001
            QgsMessageLog.logMessage(
                "草稿 generation 已发布，但更新图层显示失败: {}".format(exc),
                SETTINGS_GROUP,
                Qgis.Warning,
            )
        try:
            self._remove_stale_session_draft_layers()
        except Exception as exc:  # noqa: BLE001
            QgsMessageLog.logMessage(
                "草稿 generation 已发布，但清理旧草稿层失败: {}".format(exc),
                SETTINGS_GROUP,
                Qgis.Warning,
            )
        ui = getattr(self, "_workflow_ui", None)
        if ui:
            try:
                ui.bind_layer(layer)
            except Exception as exc:
                QgsMessageLog.logMessage(
                    "草稿已发布，但显示控制刷新失败: {}".format(exc), SETTINGS_GROUP, Qgis.Warning)
        return layer

    def _attach_session_draft_layer(self, generation):
        """兼容旧调用；统一通过 generation 发布入口挂接草稿层。"""
        return self._publish_draft_generation(generation)

    def _on_draft_editing_started(self):
        if not self._draft_session.is_replacing:
            self._draft_commit_completed = False
            self._draft_session.begin_edit_snapshot()

    def _on_draft_before_commit(self):
        if self._draft_session.is_replacing:
            return
        try:
            self._project_panel.finish_recovery()
            self._draft_composer.mark_manual_changes(
                self._draft_layer, self._draft_session.edit_snapshot_path)
        except Exception as exc:  # noqa: BLE001
            self._warn("规范化草稿编辑失败: {}".format(exc))

    def _on_draft_after_commit(self):
        if self._draft_session.is_replacing:
            return
        try:
            generation = self._draft_composer.compose_current(self._draft_session)
            self._publish_draft_generation(generation)
            self._draft_commit_completed = True
            self._invalidate_fusion_undo()
        except Exception as exc:  # noqa: BLE001
            self._warn("保存草稿 generation 失败: {}".format(exc))
        finally:
            self._draft_session.clear_edit_snapshot()

    @refresh_workflow
    def _on_draft_editing_stopped(self):
        if not self._draft_commit_completed:
            self._draft_session.clear_edit_snapshot()

    @refresh_workflow
    def _invalidate_fusion_undo(self):
        """后续编辑或新 generation 会使一次性融合回退失效。"""
        self._draft_session.fusion_snapshot_path = None
        self._fusion_undo_available = False
        self.undoFusionBtn.setEnabled(False)

    @refresh_workflow
    def _on_undo_fusion(self):
        """仅在未发生后续修改时回到最近一次融合前的 generation。"""
        snapshot = self._draft_session.fusion_snapshot_path
        if not snapshot or not os.path.isfile(snapshot):
            self._warn("没有可撤销的上次模型推理。")
            self.undoFusionBtn.setEnabled(False)
            return
        try:
            self._publish_draft_generation(snapshot)
            self._draft_session.fusion_snapshot_path = None
            self._fusion_undo_available = False
            self.undoFusionBtn.setEnabled(False)
            self.statusLabel.setText("已撤销上次模型推理。")
        except Exception as exc:  # noqa: BLE001
            self._warn("撤销上次模型推理失败: {}".format(exc))
    def _switch_to_draft_tab(self):
        index = self.mainTabWidget.indexOf(self.draftTab.property("workflow_scroll") or self.draftTab)
        if index >= 0:
            self.mainTabWidget.setCurrentIndex(index)

    def _resolve_input_path(self):
        if self.layerRadio.isChecked():
            layer = self.layerCombo.currentLayer()
            if layer is None:
                return None
            return self._normalize_input_path(layer.source())
        path = self.inputFileWidget.filePath().strip()
        return self._normalize_input_path(path) or None

    def _normalize_input_path(self, path):
        if not path:
            return None
        candidate = path.split("|", 1)[0]
        try:
            return resolve_source_path(candidate)
        except RasterInputError:
            return candidate or path

    def _resolve_input_layer(self):
        if self.layerRadio.isChecked():
            return self.layerCombo.currentLayer()
        return None

    def _read_class_labels(self, model_path):
        try:
            info = get_model_info(model_path)
            labels = (info.get("class_names") or info.get("classes") or info.get("labels") or info.get("_Attributes", {}).get("labels") or [])
            return [str(label) for label in labels]
        except Exception:
            return []

    @staticmethod
    def _input_adapter_audit(source_metadata, runtime_metadata, mode):
        """生成不包含临时文件绝对路径的输入适配审计信息。"""
        return {
            "source_driver": source_metadata.get("driver") or "",
            "mode": mode,
            "source_band_count": int(source_metadata.get("band_count") or 0),
            "color_interpretations": list(
                runtime_metadata.get("color_interpretations") or []),
            "runtime_driver": runtime_metadata.get("driver") or "",
            "qgis_gdal_version": source_metadata.get("gdal_version") or "",
            "runtime_gdal_version": runtime_metadata.get("gdal_version") or "",
            "runtime_rasterio_version": (
                runtime_metadata.get("rasterio_version") or ""),
        }

    @refresh_workflow
    def _set_adapter_busy(self, busy, message=None):
        """同步输入转换期间的按钮和状态。"""
        self._adapter_busy = bool(busy)
        if message:
            self.statusLabel.setText(message)
        if getattr(self, "_workflow_ui", None):
            self._workflow_ui.refresh()

    def _prepare_runtime_input(self, source_path, on_ready):
        """探测统一 runtime；必要时异步转换为会话级 BigTIFF。"""
        try:
            source_metadata = inspect_with_qgis_gdal(source_path)
        except RasterInputError as exc:
            self._warn(str(exc))
            return
        source_path = source_metadata["source_path"]
        python_executable = pytorch_deps_check.default_python_executable()
        environment = pytorch_deps_check.runtime_environment()
        direct = self._input_adapter.probe(
            python_executable, source_path, environment=environment)
        if direct.get("ok"):
            on_ready(
                source_path,
                self._input_adapter_audit(
                    source_metadata, direct, "direct"))
            return

        cached = self._input_adapter.cached_path(source_path)
        if cached:
            cached_probe = self._input_adapter.probe(
                python_executable, cached, environment=environment)
            if cached_probe.get("ok"):
                on_ready(
                    cached,
                    self._input_adapter_audit(
                        source_metadata, cached_probe, "converted"))
                return

        request_id = self._input_adapter_request_id = (
            self._input_adapter_request_id + 1)
        direct_error = direct.get("error") or "runtime 未返回失败原因。"
        self._set_adapter_busy(
            True, "统一 runtime 无法直接读取，正在转换为临时 BigTIFF...")

        def _conversion_finished(converted_path, error):
            if request_id != self._input_adapter_request_id or sip.isdeleted(self):
                return
            if error or not converted_path:
                self._set_adapter_busy(False)
                self._warn(
                    "输入适配失败。源驱动: {}，QGIS GDAL: {}，runtime GDAL: {}；"
                    "直接读取错误: {}；转换错误: {}".format(
                        source_metadata.get("driver") or "未知",
                        source_metadata.get("gdal_version") or "未知",
                        direct.get("gdal_version") or "未知",
                        direct_error,
                        error or "未知错误"))
                return
            converted_probe = self._input_adapter.probe(
                python_executable, converted_path, environment=environment)
            if not converted_probe.get("ok"):
                self._set_adapter_busy(False)
                self._warn(
                    "临时 BigTIFF 转换完成，但统一 runtime 仍无法读取。"
                    "源驱动: {}，QGIS GDAL: {}，runtime 错误: {}".format(
                        source_metadata.get("driver") or "未知",
                        source_metadata.get("gdal_version") or "未知",
                        converted_probe.get("error") or "未知错误"))
                return
            self._set_adapter_busy(False)
            on_ready(
                converted_path,
                self._input_adapter_audit(
                    source_metadata, converted_probe, "converted"))

        task = create_conversion_task(
            self._input_adapter, source_path, source_metadata,
            _conversion_finished)
        task.progressChanged.connect(
            lambda value: self.progressBar.setValue(int(value)))
        QgsApplication.taskManager().addTask(task)

    @refresh_workflow
    def _start_inference_process(
            self, model_path, input_path, dem_path, georef, roi=None,
            postprocess_overrides=None, runtime_input_path=None,
            input_adapter=None):
        self._process_error_message = ""
        self._process_error_details = []
        self._process_error_traceback = ""
        self._process_output_buffer = b""
        self._process_diagnostics = BoundedDiagnostics()
        self._dem_usage = None
        self._inference_done = False
        self._label_pixel_window = None
        if not self._draft_session.is_active:
            raise RuntimeError("推理会话尚未初始化。")
        self._label_path = os.path.join(
            self._draft_session.directory,
            "latest_label_{}.tif".format(uuid.uuid4().hex))
        params = {
            "model_path": model_path,
            "input_path": runtime_input_path or input_path,
            "output_path": self._label_path,
            "dem_path": dem_path,
            "postprocess_overrides": dict(postprocess_overrides or {}),
            "input_adapter": dict(input_adapter or {}),
        }
        if roi:
            params["roi"] = roi
        self._active_inference_roi = roi
        self._params_file = os.path.join(
            self._draft_session.directory,
            "pytorch_params_{}.json".format(uuid.uuid4().hex))
        with open(self._params_file, "w", encoding="utf-8") as handle:
            json.dump(params, handle, ensure_ascii=False)

        self.runBtn.setEnabled(False)
        self.canvasInferenceBtn.setEnabled(False)
        self.drawRoiBtn.setEnabled(False)
        self.clearRoiBtn.setEnabled(False)
        self.runDrawnRoiBtn.setEnabled(False)
        self.cancelBtn.setEnabled(True)
        self.exportRasterBtn.setEnabled(False)
        self._cancel_requested = False
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(0)
        mode_label = "当前画布范围" if roi else (
            "带地理坐标" if georef else "普通图像")
        dem_status = (
            "未选择 DEM，使用中性输入" if not dem_path
            else "已选择 DEM，按实际覆盖范围使用")
        self.statusLabel.setText(
            "PyTorch 推理运行中({}模式)：{}...".format(mode_label, dem_status))

        executable = pytorch_deps_check.default_python_executable()
        self._reuse_inference = os.environ.get("LCC_KEEP_RUNNER", "1") != "0"
        self._idle_timer.stop()
        if (self._reuse_inference and self._idle_inference is not None
                and self._idle_inference.state() == QProcess.Running
                and self._idle_inference.program() == executable):
            self._process, self._idle_inference = self._idle_inference, None
            self._process.readAllStandardOutput()
            request = (json.dumps({"params": self._params_file}, ensure_ascii=False) + "\n").encode("utf-8")
            if self._process.write(request) == len(request):
                return
            self._idle_inference, self._process = self._process, None
        self._release_idle_inference()
        self._process = QProcess(self)
        self._process.setProcessChannelMode(QProcess.MergedChannels)
        self._process.setProcessEnvironment(self._pytorch_process_environment())
        self._process.setWorkingDirectory(tempfile.gettempdir())
        self._process.readyReadStandardOutput.connect(self._on_process_output)
        self._process.finished.connect(self._on_process_finished)
        self._process.errorOccurred.connect(self._on_process_error)
        runner = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "pytorch_inference_runner.py")
        arguments = [runner, "--params", self._params_file]
        if self._reuse_inference:
            arguments.append("--keep-alive")
        self._process.start(executable, arguments)

    def _release_idle_inference(self):
        """释放空闲子进程，不干扰正在运行或正在取消的任务。"""
        self._idle_timer.stop()
        process, self._idle_inference = self._idle_inference, None
        if process is not None:
            if process.state() == QProcess.NotRunning:
                process.deleteLater()
            else:
                process.finished.connect(process.deleteLater)
                process.kill()

    def _finish_reusable_inference(self, process):
        """完成事件只属于当前任务，取消或退出信号仍走原有结束路径。"""
        if (self._process is not process or self._cancel_requested or not self._inference_done
                or process.state() != QProcess.Running):
            return
        if self._process_error_message:
            process.kill()
            return
        try:
            self._on_process_completed()
        finally:
            if self._process is process:
                self._idle_inference, self._process = process, None
                self._idle_timer.start(300000)
                self._cleanup_process()

    def _clean_process_environment(self):
        env = QProcessEnvironment()
        for key in _env_passthrough_keys():
            value = os.environ.get(key)
            if value:
                env.insert(key, value)

        root = _osgeo4w_root()
        _insert_existing(env, "OSGEO4W_ROOT", root)
        _insert_existing(env, "QGIS_PREFIX_PATH", _qgis_prefix_path())

        cuda_roots, cuda_paths = _cuda_paths()
        if cuda_roots:
            env.insert("CUDA_PATH", cuda_roots[0])

        system_root = os.environ.get("SystemRoot")
        path_parts = [
            os.path.join(system_root, "System32") if system_root else None,
            system_root,
            os.path.join(system_root, "System32", "Wbem")
            if system_root else None,
            os.path.join(root, "bin") if root else None,
            _qgis_relative_path("bin"),
            os.path.join(root, "apps", "Qt5", "bin") if root else None,
        ] + cuda_paths
        _prepend_path_parts(env, [path for path in path_parts if path])
        qgis_python = _qgis_python_path()
        if qgis_python:
            _prepend_env_paths(env, "PYTHONPATH", [qgis_python])
        qt_plugin_paths = [
            _qgis_qt_plugin_path(),
            os.path.join(root, "apps", "qt5", "plugins") if root else None,
        ]
        _prepend_env_paths(
            env, "QT_PLUGIN_PATH",
            [path for path in qt_plugin_paths if path and os.path.isdir(path)])
        return env

    def _create_windows_launcher(self, runner, params_file):
        if os.name != "nt":
            return None
        root = _osgeo4w_root()
        if not root:
            return None
        fd, self._launcher_file = tempfile.mkstemp(
            prefix="lcc_runner_", suffix=".bat")
        os.close(fd)
        qgis_prefix = _qgis_prefix_path()
        qgis_bin = _qgis_relative_path("bin")
        qgis_plugins = _qgis_qt_plugin_path()
        qgis_python = _qgis_python_path()
        qt_bin = os.path.join(root, "apps", "Qt5", "bin")
        qt_plugins = os.path.join(root, "apps", "qt5", "plugins")
        cuda_roots, cuda_paths = _cuda_paths()
        extra_path_value = ";".join(
            path for path in [qgis_bin, qt_bin] + cuda_paths
            if path and os.path.isdir(path))
        qt_plugin_value = ";".join(
            path for path in [qgis_plugins, qt_plugins]
            if path and os.path.isdir(path))
        cuda_root_value = cuda_roots[0] if cuda_roots else ""
        lines = [
            "@echo off",
            "setlocal",
            'set "QGIS_ROOT={}"'.format(root),
            'set "PYTHONPATH="',
            'call "%QGIS_ROOT%\\bin\\o4w_env.bat"',
        ]
        if cuda_root_value:
            lines.append('set "CUDA_PATH={}"'.format(cuda_root_value))
        if extra_path_value:
            lines.append('set "PATH={};%PATH%"'.format(extra_path_value))
        if qgis_prefix:
            lines.append('set "QGIS_PREFIX_PATH={}"'.format(
                qgis_prefix.replace("\\", "/")))
        if qt_plugin_value:
            lines.append('set "QT_PLUGIN_PATH={}"'.format(qt_plugin_value))
        if qgis_python:
            lines.append('set "PYTHONPATH={};%PYTHONPATH%"'.format(
                qgis_python))
        lines.extend([
            'set "GDAL_FILENAME_IS_UTF8=YES"',
            'set "VSI_CACHE=TRUE"',
            'set "VSI_CACHE_SIZE=1000000"',
            '"%QGIS_ROOT%\\bin\\python.exe" "{}" --params "{}"'.format(
                runner, params_file),
            "exit /b %ERRORLEVEL%",
        ])
        with open(self._launcher_file, "w", encoding="mbcs") as handle:
            handle.write("\r\n".join(lines))
        return self._launcher_file

    def _on_cancel(self):
        self._cancel_requested = True
        if self._input_adapter.active_task is not None:
            self._input_adapter.cancel()
            self.statusLabel.setText("正在取消输入影像转换...")
        if self._process is not None:
            self._process.kill()
            self.statusLabel.setText("正在取消...")

    def _on_process_output(self):
        if self._process is None or (isinstance(self.sender(), QProcess) and self.sender() is not self._process):
            return
        data = bytes(self._process.readAllStandardOutput())
        self._consume_process_output(data)

    def _consume_process_output(self, data, final=False):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._process_output_buffer += data
        lines = self._process_output_buffer.split(b"\n")
        if final:
            self._process_output_buffer = b""
        else:
            self._process_output_buffer = lines.pop()
        for line in lines:
            self._handle_process_line(decode_process_line(line.rstrip(b"\r")))

    def _handle_process_line(self, line):
        if not line:
            return
        if not line.startswith("LCC_EVENT "):
            self._process_diagnostics.append(line)
            return
        try:
            payload = json.loads(line[len("LCC_EVENT "):])
        except ValueError:
            self._process_diagnostics.append(line)
            return
        event = payload.get("event")
        if event == "progress":
            value = max(0, min(100, int(payload.get("value", 0))))
            self.progressBar.setValue(min(value, 99))
            stage = str(payload.get("stage", ""))
            status = payload.get("status") or INFERENCE_STAGE_LABELS.get(stage)
            if status:
                if stage == "postprocess":
                    self.statusLabel.setText("后处理：{}（{}%）".format(status, value))
                else:
                    self.statusLabel.setText("{}（{}%）".format(status, value))
        elif event == "error":
            self._process_error_message = payload.get("message", "")
            self._process_error_details = payload.get("details") or []
            self._process_error_traceback = payload.get("traceback", "")
        elif event == "done":
            if self._reuse_inference and self._process is not None:
                if self._inference_done or payload.get("label_path") != os.path.abspath(self._label_path):
                    self._process_error_message = "推理结果与当前任务不匹配。"
                    self._process.kill()
                    return
                # 等待当前 stdout 缓冲整批解析完成后再开始融合。
                process = self._process
                QTimer.singleShot(0, lambda: self._finish_reusable_inference(process))
            self._inference_done = True
            self._label_path = payload.get("label_path", self._label_path)
            self._dem_usage = payload.get("dem_usage") or None
            self._label_pixel_window = (payload.get("roi") or {}).get("pixel_window")

    def _inference_error_text(self, exit_code):
        message = self._process_error_message
        if not message:
            message = "推理子进程异常退出(exit_code={})。".format(exit_code)
        if self._process_error_details:
            root_cause = self._process_error_details[-1]
            if root_cause and root_cause not in message:
                message = "{}\n底层错误：{}".format(message, root_cause)
        return message

    def _log_inference_error(self, message):
        sections = [message]
        if self._process_error_details:
            sections.append("异常链\n" + "\n".join(map(str, self._process_error_details)))
        if self._process_error_traceback:
            sections.append(self._process_error_traceback)
        if self._process_diagnostics:
            sections.append("子进程输出：\n{}".format(
                "\n".join(self._process_diagnostics.as_lines())))
        QgsMessageLog.logMessage(
            "\n\n".join(sections), SETTINGS_GROUP, Qgis.Critical)

    def _on_process_finished(self, exit_code, exit_status):
        if isinstance(self.sender(), QProcess) and self.sender() is not self._process:
            if self.sender() is self._idle_inference:
                self._release_idle_inference()
            return
        if self._process is None:
            return
        self._on_process_output()
        self._consume_process_output(b"", final=True)
        if self._cancel_requested:
            self.statusLabel.setText("推理已取消，原草稿保持不变。")
        elif (exit_code == 0 and exit_status == QProcess.NormalExit and not self._process_error_message
              and (self._inference_done or not self._reuse_inference)):
            self._on_process_completed()
        else:
            if self._reuse_inference and exit_code == 0 and not self._process_error_message:
                self._process_error_message = "推理进程已退出，未收到本次任务的完成事件。"
            msg = self._inference_error_text(exit_code)
            self._log_inference_error(msg)
            self.statusLabel.setText(msg)
            self.iface.messageBar().pushCritical("地物分类", msg)
        self._cleanup_process()

    def _create_fusion_snapshot(self):
        """为本次候选融合保存一次性回退 generation。"""
        current = self._draft_session.fusion_snapshot_path
        if current and os.path.isfile(current):
            try:
                os.remove(current)
            except OSError:
                pass
        snapshot = os.path.join(
            self._draft_session.directory,
            "fusion_snapshot_{}.gpkg".format(uuid.uuid4().hex))
        shutil.copy2(self._draft_session.generation_path, snapshot)
        self._draft_session.fusion_snapshot_path = snapshot

    def _active_roi_geometry(self):
        """根据启动时保存的 canonical ROI 构造真实融合范围。"""
        roi = self._active_inference_roi
        if not roi:
            return None
        if roi.get("mode") == "drawn_polygon":
            geometry = roi.get("geometry") or {}
            rings = geometry.get("coordinates") or []
            if geometry.get("type") != "Polygon" or len(rings) != 1:
                raise ValueError("绘制范围缺少有效的单面 geometry。")
            try:
                ring = [QgsPointXY(float(x), float(y)) for x, y in rings[0]]
            except (TypeError, ValueError) as exc:
                raise ValueError("绘制范围坐标无效。") from exc
            polygon = QgsGeometry.fromPolygonXY([ring])
            if polygon.isEmpty() or not polygon.isGeosValid():
                raise ValueError("绘制范围 geometry 无效。")
            return polygon
        bounds = roi.get("bounds") or []
        if len(bounds) != 4:
            raise ValueError("局部推理上下文缺少有效 bounds。")
        return QgsGeometry.fromRect(QgsRectangle(*[
            float(value) for value in bounds]))
    def _finish_inference_fusion(self, candidate_path, run_id):
        """合成已保存的候选并在成功后切换可见草稿。"""
        self._merge_inference_candidate_with_retry(candidate_path, run_id)

        self._draft_session.last_postprocess_path = (
            self._label_path + ".postprocess.json" if self._label_path else None)
        self.exportRasterBtn.setEnabled(True)
        self.undoFusionBtn.setEnabled(True)
        self._fusion_undo_available = True
        usage = self._dem_usage or {}
        mode = usage.get("mode")
        if mode == "not_provided":
            dem_text = "未选择 DEM，已使用中性输入"
        elif mode == "no_coverage":
            dem_text = "DEM 无有效覆盖，已使用中性输入"
        elif mode in ("partial_coverage", "full_coverage"):
            dem_text = "DEM 有效覆盖 {:.1%}".format(
                float(usage.get("valid_fraction", 0.0)))
        else:
            dem_text = "DEM 使用情况未知"
        message = "推理结果已融合到会话草稿；{}。".format(dem_text)
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(100)
        self.statusLabel.setText(message)
        self.iface.messageBar().pushSuccess(
            "地物分类", "{} 人工和 AI 草稿区域保持优先。".format(message))

    def _merge_inference_candidate_with_retry(self, candidate_path, run_id):
        """在原草稿保持不变的前提下自动重试候选融合和发布。"""
        for attempt in range(1, FUSION_MAX_ATTEMPTS + 1):
            try:
                roi_geometry = self._active_roi_geometry()
                if roi_geometry is None:
                    generation = self._draft_composer.merge_inference_candidate(
                        self._draft_session, candidate_path, run_id)
                else:
                    generation = (
                        self._draft_composer
                        .merge_inference_candidate_in_extent(
                            self._draft_session, candidate_path,
                            roi_geometry, run_id))
                self._publish_draft_generation(generation)
                return generation
            except Exception as exc:  # noqa: BLE001
                QgsMessageLog.logMessage(
                    "模型推理融合第 {}/{} 次尝试失败: {}".format(
                        attempt, FUSION_MAX_ATTEMPTS, exc),
                    SETTINGS_GROUP,
                    Qgis.Warning,
                )
                if attempt >= FUSION_MAX_ATTEMPTS:
                    raise

    def _on_process_completed(self):
        candidate = None
        try:
            self.statusLabel.setText("正在将最新推理融合到会话草稿...")
            self.progressBar.setRange(0, 0)
            self._load_reference_input_layer()
            if not self._draft_session.is_active:
                raise RuntimeError("当前工作影像的会话草稿已失效。")
            candidate = self._draft_composer.build_inference_candidate(
                self._draft_session,
                self._label_path,
                self._inference_controller.landslide_class_id,
                self._inference_controller.run_id,
                pixel_window=self._label_pixel_window,
            )

        except Exception as exc:  # noqa: BLE001

            self._warn("准备模型推理融合失败，原草稿未改变: {}".format(exc), scope="inference")
            return

        try:
            self._finish_inference_fusion(
                candidate, self._inference_controller.run_id)
        except Exception as exc:  # noqa: BLE001

            self._warn(
                "模型推理融合自动尝试 {} 次后仍失败，原草稿未改变: {}".format(
                    FUSION_MAX_ATTEMPTS, exc), scope="inference")

    def _switch_to_export_tab(self):
        try:
            export_index = self.mainTabWidget.indexOf(self.exportTab.property("workflow_scroll") or self.exportTab)
            if export_index >= 0:
                self.mainTabWidget.setCurrentIndex(export_index)
        except AttributeError:
            pass

    def _load_reference_input_layer(self):
        """确保当前工作影像已作为可见底图加载到 QGIS 画布。"""
        input_path = self._input_path or self._resolve_input_path()
        if not input_path:
            return None
        input_path = os.path.abspath(input_path)
        normalized_path = os.path.normcase(os.path.normpath(input_path))

        def matches_working_image(layer):
            if layer is None or not layer.isValid():
                return False
            try:
                source_path = self._normalize_input_path(layer.source())
            except Exception:
                return False
            if not source_path:
                return False
            source_path = os.path.normcase(os.path.normpath(
                os.path.abspath(source_path)))
            return source_path == normalized_path

        layer = self._input_layer
        if not matches_working_image(layer):
            layer = None
            for candidate in QgsProject.instance().mapLayers().values():
                if matches_working_image(candidate):
                    layer = candidate
                    break
        created_layer = False
        if layer is None:
            name = os.path.splitext(os.path.basename(input_path))[0]
            layer = self.iface.addRasterLayer(input_path, name)
            created_layer = True
        if layer is None or not layer.isValid():
            return None

        self._input_layer = layer
        root = QgsProject.instance().layerTreeRoot()
        node = root.findLayer(layer.id())
        if node is not None:
            node.setItemVisibilityChecked(True)
        canvas = self.iface.mapCanvas() if self.iface is not None else None
        # 只有首次把输入影像加入项目时才自动定位到整幅影像，避免覆盖用户已有的缩放范围。
        if canvas is not None and created_layer:
            canvas.setExtent(layer.extent())
            canvas.refresh()
        return layer

    def _create_draft_layer(self, label_path):
        draft_fd, self._draft_path = tempfile.mkstemp(
            prefix="lcc_draft_", suffix=".gpkg")
        os.close(draft_fd)
        if os.path.exists(self._draft_path):
            os.remove(self._draft_path)
        self._polygonize_to_gpkg(label_path, self._draft_path)
        layer = QgsVectorLayer(
            "{}|layername=draft".format(self._draft_path),
            "地物分类草稿",
            "ogr")
        if not layer.isValid():
            raise IOError("无法加载草稿图层:{}".format(self._draft_path))
        QgsProject.instance().addMapLayer(layer, False)
        self._draft_layer_id = layer.id()
        self._prepare_draft_fields(layer)
        self._apply_vector_style(layer, draft=True)
        return layer
    def _polygonize_to_gpkg(self, label_path, gpkg_path):
        from osgeo import gdal, ogr, osr

        src = gdal.Open(label_path)
        if src is None:
            raise IOError("无法打开类别栅格:{}".format(label_path))
        driver = ogr.GetDriverByName("GPKG")
        ds = driver.CreateDataSource(gpkg_path)
        if ds is None:
            src = None
            raise IOError("无法创建草稿 GeoPackage:{}".format(gpkg_path))
        srs = None
        proj = src.GetProjection()
        if proj:
            srs = osr.SpatialReference()
            srs.ImportFromWkt(proj)
        layer = ds.CreateLayer("draft", srs=srs, geom_type=ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn(FIELD_CLASS_ID, ogr.OFTInteger))
        field_index = layer.GetLayerDefn().GetFieldIndex(FIELD_CLASS_ID)
        class_band = src.GetRasterBand(1)
        result = gdal.Polygonize(class_band, class_band, layer,
                                 field_index, [], callback=None)
        ds = None
        src = None
        if result != 0:
            raise IOError("类别栅格矢量化失败。")

    def _prepare_draft_fields(self, layer):
        provider = layer.dataProvider()
        existing = [field.name() for field in layer.fields()]
        new_fields = []
        if FIELD_CLASS_NAME not in existing:
            new_fields.append(QgsField(FIELD_CLASS_NAME, QVariant.String,
                                       "", 80))
        if FIELD_SOURCE_ID not in existing:
            new_fields.append(QgsField(FIELD_SOURCE_ID, QVariant.Int))
        if new_fields:
            provider.addAttributes(new_fields)
            layer.updateFields()

        updates = []
        background_fids = []
        geometry_updates = []
        tolerance = self._draft_simplify_tolerance()
        for feature in layer.getFeatures():
            class_id = self._safe_int(feature[FIELD_CLASS_ID], 0)
            if self._is_background_class_id(class_id):
                background_fids.append(feature.id())
                continue
            geometry = self._simplified_draft_geometry(feature.geometry(),
                                                       tolerance)
            if geometry is not None:
                geometry_updates.append((feature.id(), geometry))
            updates.append({
                "fid": feature.id(),
                FIELD_CLASS_NAME: self._class_name(class_id),
                FIELD_SOURCE_ID: int(feature.id()),
            })
        if updates or background_fids or geometry_updates:
            layer.startEditing()
            if background_fids:
                layer.deleteFeatures(background_fids)
            for fid, geometry in geometry_updates:
                layer.changeGeometry(fid, geometry)
            for item in updates:
                fid = item.pop("fid")
                for name, value in item.items():
                    layer.changeAttributeValue(
                        fid, layer.fields().indexFromName(name), value)
            layer.commitChanges()

    def _draft_simplify_tolerance(self):
        from osgeo import gdal

        if not self._label_path:
            return float(DRAFT_SIMPLIFY_PIXEL_TOLERANCE)
        ds = gdal.Open(self._label_path)
        if ds is None:
            return float(DRAFT_SIMPLIFY_PIXEL_TOLERANCE)
        gt = ds.GetGeoTransform()
        ds = None
        if gt is None:
            return float(DRAFT_SIMPLIFY_PIXEL_TOLERANCE)
        pixel_width = (gt[1] ** 2 + gt[2] ** 2) ** 0.5
        pixel_height = (gt[4] ** 2 + gt[5] ** 2) ** 0.5
        pixel_size = max(pixel_width, pixel_height)
        if pixel_size <= 0:
            return float(DRAFT_SIMPLIFY_PIXEL_TOLERANCE)
        return DRAFT_SIMPLIFY_PIXEL_TOLERANCE * pixel_size

    def _simplified_draft_geometry(self, geometry, tolerance):
        if geometry is None or geometry.isEmpty() or tolerance <= 0:
            return None
        simplified = geometry.simplify(tolerance)
        if simplified is None or simplified.isEmpty():
            return None
        if not simplified.isGeosValid():
            simplified = simplified.makeValid()
        if simplified is None or simplified.isEmpty():
            return None
        try:
            smoothed = simplified.smooth(
                DRAFT_SMOOTH_ITERATIONS,
                DRAFT_SMOOTH_OFFSET)
        except Exception:
            return simplified
        if smoothed is None or smoothed.isEmpty():
            return simplified
        if not smoothed.isGeosValid():
            smoothed = smoothed.makeValid()
        if smoothed is None or smoothed.isEmpty():
            return simplified
        return smoothed

    def _ai_preview_simplify_tolerance(self):
        gt = self._ai_image_geotransform
        if gt:
            pixel_width = (gt[1] ** 2 + gt[2] ** 2) ** 0.5
            pixel_height = (gt[4] ** 2 + gt[5] ** 2) ** 0.5
            pixel_size = max(pixel_width, pixel_height)
            if pixel_size > 0:
                return AI_PREVIEW_SIMPLIFY_PIXEL_TOLERANCE * pixel_size
        return float(AI_PREVIEW_SIMPLIFY_PIXEL_TOLERANCE)

    def _ai_geometry_simplify_tolerance(self):
        gt = self._ai_image_geotransform
        if gt:
            pixel_width = (gt[1] ** 2 + gt[2] ** 2) ** 0.5
            pixel_height = (gt[4] ** 2 + gt[5] ** 2) ** 0.5
            pixel_size = max(pixel_width, pixel_height)
            if pixel_size > 0:
                return AI_GEOMETRY_SIMPLIFY_PIXEL_TOLERANCE * pixel_size
        return float(AI_GEOMETRY_SIMPLIFY_PIXEL_TOLERANCE)

    def _place_layer_above_input(self, layer):
        root = QgsProject.instance().layerTreeRoot()
        current_node = root.findLayer(layer.id())
        if current_node is not None:
            return
        input_node = (root.findLayer(self._input_layer.id())
                      if self._input_layer is not None else None)
        if input_node is None:
            root.insertLayer(0, layer)
            return
        parent = input_node.parent()
        index = parent.children().index(input_node)
        parent.insertLayer(index, layer)

    def _activate_layer(self, layer):
        if not self._layer_is_usable(layer) or self.iface is None:
            return
        try:
            self.iface.setActiveLayer(layer)
        except AttributeError:
            pass
        try:
            self.iface.layerTreeView().setCurrentLayer(layer)
        except AttributeError:
            pass

    def _ensure_draft_layer(self):
        if not self._layer_is_usable(self._draft_layer):
            self._warn("当前没有可用的草稿图层。")
            return False
        return True

    def _commit_layer_if_needed(self, layer, *, preserve_edits=False):
        if not self._layer_is_usable(layer):
            return False
        if layer.isEditable():
            if not layer.commitChanges():
                self._warn("提交草稿层编辑失败:{}".format(layer.commitErrors()))
                panel = getattr(self, "_project_panel", None)
                if not preserve_edits and not (panel and panel._close_running):
                    layer.rollBack()
                return False
            if layer is self._draft_layer and not self._draft_commit_completed:
                self._warn("草稿 generation 发布失败，未确认编辑已保存。")
                return False
        return True

    def _layer_is_usable(self, layer):
        if layer is None:
            return False
        try:
            if sip.isdeleted(layer):
                return False
        except (RuntimeError, TypeError):
            pass
        try:
            return layer.isValid()
        except (AttributeError, RuntimeError):
            return False

    def _on_layers_will_be_removed(self, layer_ids):
        for layer_id in layer_ids:
            self._connected_draft_layer_ids.discard(layer_id)
        if self._draft_layer_id in layer_ids:
            self._draft_layer = None
            self._draft_layer_id = None
            self._draft_layer_original_name = None
            self._draft_session.layer = None

    def _selected_output_format(self):
        value = self.outputFormatCombo.currentData()
        return value or OUTPUT_FORMAT_RASTER

    def _output_directory_path(self):
        return self.outputDirWidget.filePath().strip()

    def _output_base_name(self):
        src = self._resolve_input_path() or self._input_path
        if not src:
            return "land_cover_result"
        return os.path.splitext(os.path.basename(src))[0]

    def _vector_output_path(self):
        out_dir = self._output_directory_path()
        if not out_dir:
            return ""
        return os.path.join(out_dir, "{}_final.shp".format(
            self._output_base_name()))

    def _raster_output_path(self):
        out_dir = self._output_directory_path()
        if not out_dir:
            return ""
        return os.path.join(out_dir, "{}_final.tif".format(
            self._output_base_name()))

    def _dxf_output_path(self):
        out_dir = self._output_directory_path()
        if not out_dir:
            return ""
        return os.path.join(out_dir, "{}_final.dxf".format(
            self._output_base_name()))

    def _suggest_output_paths(self, *args, **kwargs):
        src = self._resolve_input_path()
        if not src or not os.path.exists(src):
            return
        panel = getattr(self, "_project_panel", None)
        out_dir = (os.path.join(panel.project['directory'], "output")
                   if panel and panel.project else os.path.dirname(src))
        if out_dir and not self.outputDirWidget.filePath().strip():
            os.makedirs(out_dir, exist_ok=True)
            self.outputDirWidget.setFilePath(out_dir)
        self.outputFileWidget.setFilePath(self._vector_output_path())
        self.rasterFileWidget.setFilePath(self._raster_output_path())

    def check_runtime_on_startup(self):
        """打开插件时只检查 venv 解释器是否存在，缺少时立即引导安装。"""
        if not pytorch_deps_check.venv_ready():
            self._show_runtime_installer()

    def _show_runtime_installer(self):
        """重复点击复用安装窗口，避免同一界面启动多个安装。"""
        dialog = getattr(self, "_runtime_install_dialog", None)
        if dialog is None or not dialog.isVisible():
            dialog = RuntimeInstallDialog(self)
            self._runtime_install_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _ensure_pytorch_venv_available(self):
        if pytorch_deps_check.venv_ready():
            return True
        self.statusLabel.setText("缺少插件运行环境，请重新打开插件完成安装。")
        return False

    def _prepare_inference_context(self):
        """校验并收集全图与局部推理共用参数。"""
        if getattr(self, "_workflow_ui", None):
            if self._workflow_ui.sam3.busy:
                return None
            self._workflow_ui.sam3.release()
        if self.modelCombo.count() == 0:
            self._warn("尚未选择模型。")
            return None
        model_entry = self.modelCombo.currentData()
        model_path = self._model_path_from_entry(model_entry)
        if not model_path or not os.path.isdir(model_path):
            self._warn("所选模型路径无效。")
            return None
        input_path = self._resolve_input_path()
        if not input_path or not os.path.isfile(input_path):
            self._warn("请选择有效的输入图层或影像文件。")
            return None
        input_path = os.path.abspath(input_path)
        self._on_working_image_changed()
        if not same_source_path(self._input_path, input_path):
            self._warn("当前工作影像未成功加载。")
            return None
        dem_path = self._resolve_dem_path()
        if dem_path is False:
            return None
        postprocess_overrides = self._postprocess_overrides()
        if postprocess_overrides is None:
            return None
        try:
            manifest = get_model_info(model_path)
            self._inference_controller.prepare(manifest, uuid.uuid4().hex)
        except BundleContractError as exc:
            self._warn("模型不满足 landslide 草稿契约: {}".format(exc))
            return None
        except Exception as exc:  # noqa: BLE001
            self._warn("读取模型 manifest 失败: {}".format(exc))
            return None
        return {
            "model_path": model_path,
            "input_path": input_path,
            "dem_path": dem_path,
            "georef": is_georeferenced(input_path),
            "postprocess_overrides": postprocess_overrides,
        }

    def _canvas_intersection_roi(self, input_path):
        """把当前画布范围转换为输入影像 CRS 下的 canonical ROI。"""
        if not is_georeferenced(input_path):
            self._warn("输入影像没有有效地理参考，不能按当前画布范围推理。")
            return None
        image_layer = QgsRasterLayer(input_path, "roi_reference")
        if (not image_layer.isValid() or not image_layer.crs().isValid()
                or image_layer.extent().isEmpty()):
            self._warn("无法读取输入影像的有效 CRS 或空间范围，局部推理不可用。")
            return None
        try:
            canvas = self.iface.mapCanvas()
            canvas_extent = QgsRectangle(canvas.extent())
            canvas_crs = canvas.mapSettings().destinationCrs()
            image_crs = image_layer.crs()
            if canvas_crs != image_crs:
                transform = QgsCoordinateTransform(
                    canvas_crs, image_crs, QgsProject.instance())
                canvas_extent = transform.transformBoundingBox(canvas_extent)
        except Exception as exc:  # noqa: BLE001
            self._warn("无法把当前画布范围转换到输入影像 CRS: {}".format(exc))
            return None

        image_extent = image_layer.extent()
        if not canvas_extent.intersects(image_extent):
            self._warn("当前画布范围与输入影像没有交集。")
            return None
        intersection = QgsRectangle(
            max(canvas_extent.xMinimum(), image_extent.xMinimum()),
            max(canvas_extent.yMinimum(), image_extent.yMinimum()),
            min(canvas_extent.xMaximum(), image_extent.xMaximum()),
            min(canvas_extent.yMaximum(), image_extent.yMaximum()),
        )
        if intersection.width() <= 0 or intersection.height() <= 0:
            self._warn("当前画布范围与输入影像没有有效面积交集。")
            return None
        return {
            "mode": "canvas_intersection",
            "bounds": [
                intersection.xMinimum(), intersection.yMinimum(),
                intersection.xMaximum(), intersection.yMaximum(),
            ],
            "crs_wkt": image_layer.crs().toWkt(),
        }

    def _remove_roi_preview(self):
        band = self._roi_preview_band
        self._roi_preview_band = None
        if band is None:
            return
        try:
            if band.scene() is not None:
                band.scene().removeItem(band)
        except RuntimeError:
            pass

    def _show_roi_preview(self, geometry, crs):
        self._remove_roi_preview()
        canvas = self.iface.mapCanvas()
        band = QgsRubberBand(canvas, QgsWkbTypes.PolygonGeometry)
        band.setColor(QColor(30, 100, 220, 230))
        band.setFillColor(QColor(30, 100, 220, 70))
        band.setWidth(2)
        band.setToGeometry(geometry, crs)
        self._roi_preview_band = band
    @refresh_workflow
    def _clear_drawn_roi(self, restore_tool=True):
        tool, previous = self._roi_tool, self._roi_previous_tool
        self._roi_tool = self._roi_previous_tool = None
        if tool is not None:
            try:
                tool.dispose()
            except Exception:
                pass
        if restore_tool and previous is not None and self.iface is not None:
            try:
                self.iface.mapCanvas().setMapTool(previous)
            except Exception:
                pass
        self._drawn_roi_geometry = None
        self._drawn_roi_input_path = None
        self._drawn_roi = None
        self._remove_roi_preview()
        self.drawRoiBtn.setText("绘制推理范围")
        self.clearRoiBtn.setEnabled(False)
        self.runDrawnRoiBtn.setEnabled(False)

    def _finish_roi_tool(self, restore=True):
        tool, previous = self._roi_tool, self._roi_previous_tool
        self._roi_tool = self._roi_previous_tool = None
        if tool is not None:
            try:
                tool.dispose()
            except Exception:
                pass
        if restore and previous is not None:
            try:
                self.iface.mapCanvas().setMapTool(previous)
            except Exception:
                pass

    def _on_draw_inference_roi(self):
        if getattr(self, "_workflow_ui", None):
            if self._workflow_ui.sam3.busy:
                return
            self._workflow_ui.sam3.release()
        input_path = self._resolve_input_path()
        if not input_path or not os.path.isfile(input_path):
            self._warn("请先选择有效的输入影像。")
            return
        input_path = os.path.abspath(input_path)
        if not is_georeferenced(input_path):
            self._warn("输入影像没有有效地理参考，不能绘制推理范围。")
            return
        self._stop_ai_editing(silent=True)
        self._finish_roi_tool()
        canvas = self.iface.mapCanvas()
        self._roi_previous_tool = canvas.mapTool()
        self._roi_tool = InferenceRoiMapTool(
            canvas, self._on_drawn_roi_finished,
            self._on_drawn_roi_cancelled)
        canvas.setMapTool(self._roi_tool)
        self.statusLabel.setText("正在绘制推理范围，Esc 可取消并保留原范围。")

    @refresh_workflow
    def _on_drawn_roi_cancelled(self):
        self._finish_roi_tool()
        self.statusLabel.setText(
            "已取消重画。" if self._drawn_roi_geometry else "已取消绘制范围。")

    @refresh_workflow
    def _on_drawn_roi_finished(self, canvas_geometry):
        input_path = os.path.abspath(self._resolve_input_path() or "")
        layer = QgsRasterLayer(input_path, "drawn_roi_reference")
        try:
            geometry = QgsGeometry(canvas_geometry)
            canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
            if canvas_crs != layer.crs():
                geometry.transform(QgsCoordinateTransform(
                    canvas_crs, layer.crs(), QgsProject.instance()))
            geometry = geometry.intersection(QgsGeometry.fromRect(layer.extent()))
            if geometry.isEmpty() or not geometry.isGeosValid():
                raise ValueError("范围为空或存在自相交。")
            if QgsWkbTypes.isMultiType(geometry.wkbType()):
                raise ValueError("裁剪后形成多个面。")
            polygon = geometry.asPolygon()
            if len(polygon) != 1 or len(polygon[0]) < 4:
                raise ValueError("范围必须是无孔洞简单面。")
            if len(polygon[0]) > 10001 or geometry.area() <= 0:
                raise ValueError("范围顶点过多或面积无效。")
            coordinates = [[[float(p.x()), float(p.y())] for p in polygon[0]]]
            bounds = geometry.boundingBox()
            self._drawn_roi_geometry = geometry
            self._drawn_roi_input_path = input_path
            self._drawn_roi = {
                "mode": "drawn_polygon",
                "bounds": [bounds.xMinimum(), bounds.yMinimum(),
                           bounds.xMaximum(), bounds.yMaximum()],
                "crs_wkt": layer.crs().toWkt(),
                "geometry": {"type": "Polygon", "coordinates": coordinates},
            }
            self.drawRoiBtn.setText("重新绘制")
            self.clearRoiBtn.setEnabled(True)
            self.runDrawnRoiBtn.setEnabled(True)
            self._show_roi_preview(geometry, layer.crs())
            self.statusLabel.setText("绘制范围已就绪。")
            self._finish_roi_tool()
            return True
        except Exception as exc:
            self._warn("绘制范围无效，已保留上一个有效范围: {}".format(exc))
            QTimer.singleShot(500, self._finish_roi_tool)
            return False


    def _on_run_drawn_roi(self):
        context = self._prepare_inference_context()
        if not context:
            return
        if (not self._drawn_roi_geometry
                or not same_source_path(self._drawn_roi_input_path, context["input_path"])):
            self._clear_drawn_roi()
            self._warn("绘制范围不属于当前输入影像，请重新绘制。")
            return
        context["roi"] = dict(self._drawn_roi)
        self._launch_inference_context(context, publish_empty=True)
    def _launch_inference_context(self, context, publish_empty=False):
        """完成 runtime 能力探测，并继续会话准备与子进程启动。"""
        if not context or not self._ensure_pytorch_venv_available():
            return
        self._prepare_runtime_input(
            context["input_path"],
            lambda runtime_path, adapter_info: (
                self._launch_prepared_inference_context(
                    context, publish_empty, runtime_path, adapter_info)),
        )

    def _launch_prepared_inference_context(
            self, context, publish_empty, runtime_path, adapter_info):
        """在输入已适配后创建会话快照并启动推理。"""
        if (self._layer_is_usable(self._draft_layer)
                and not self._commit_layer_if_needed(self._draft_layer)):
            return
        self._stop_ai_editing(silent=True)
        if not self._ensure_draft_session(context["input_path"]):
            return
        if publish_empty and not self._layer_is_usable(self._draft_layer):
            try:
                self._publish_draft_generation(
                    self._draft_session.generation_path)
            except Exception as exc:  # noqa: BLE001
                self._warn("发布空会话草稿失败: {}".format(exc))
                return
        self._invalidate_fusion_undo()
        try:
            self._create_fusion_snapshot()
            self._start_run_after_validation(
                context, runtime_path, adapter_info)
        except Exception as exc:  # noqa: BLE001
            self._warn("启动模型推理失败: {}".format(exc))

    def _on_run(self):
        context = self._prepare_inference_context()
        if context:
            self._launch_inference_context(context)

    def _on_run_canvas_extent(self):
        context = self._prepare_inference_context()
        if not context:
            return
        if (self._layer_is_usable(self._draft_layer)
                and not self._commit_layer_if_needed(self._draft_layer)):
            return
        self._stop_ai_editing(silent=True)
        roi = self._canvas_intersection_roi(context["input_path"])
        if not roi:
            return
        context["roi"] = roi
        self._launch_inference_context(context, publish_empty=True)

    def _start_run_after_validation(
            self, context, runtime_path=None, adapter_info=None):
        if not context:
            self._warn("运行参数已丢失，请重新点击运行。")
            return
        model_path = context["model_path"]
        input_path = context["input_path"]
        dem_path = context["dem_path"]
        georef = context["georef"]
        self._class_labels = self._read_class_labels(model_path)
        self._input_layer = self._resolve_input_layer()
        self._input_path = input_path
        self._start_inference_process(
            model_path, input_path, dem_path, georef,
            context.get("roi"), context.get("postprocess_overrides"),
            runtime_input_path=runtime_path,
            input_adapter=adapter_info)
    @refresh_workflow
    def _on_export_raster(self):
        ui = getattr(self, "_workflow_ui", None)
        if ui and ui.busy():
            self.exportStatusLabel.setText("请等待当前操作完成后导出。")
            return
        if not self._draft_session.is_active or not self._layer_is_usable(
                self._draft_layer):
            self._warn("当前没有可导出的草稿。")
            return
        if not self._commit_layer_if_needed(self._draft_layer):
            return
        output_format = self._selected_output_format()
        paths = {
            OUTPUT_FORMAT_VECTOR: self._vector_output_path(),
            OUTPUT_FORMAT_DXF: self._dxf_output_path(),
            OUTPUT_FORMAT_RASTER: self._raster_output_path(),
        }
        path = paths[output_format]
        if not path:
            self._warn("请选择导出目录。")
            return
        self._export_busy = True
        self.exportStatusLabel.setText("正在导出当前影像草稿…")
        try:
            context = (self._project_panel.export_context()
                       if output_format == OUTPUT_FORMAT_VECTOR else {})
            self._export_service.export(
                self._draft_session, output_format, path, **context)
            audit = self._draft_session.last_postprocess_path
            if audit and os.path.isfile(audit):
                shutil.copy2(audit, path + ".postprocess.json")
            self._draft_session.mark_exported()
            if output_format == OUTPUT_FORMAT_RASTER:
                self.rasterFileWidget.setFilePath(path)
                self.iface.addRasterLayer(
                    path, os.path.splitext(os.path.basename(path))[0])
            self.exportStatusLabel.setText("当前影像草稿已导出: {}".format(path))
            if ui:
                ui.last_export = path
            self.iface.messageBar().pushSuccess("地物分类", "导出成功: {}".format(path))
        except Exception as exc:  # noqa: BLE001
            self.exportStatusLabel.setText("导出失败: {}".format(exc))
            self._warn("导出失败: {}".format(exc))
        finally:
            self._export_busy = False
    def _export_draft_vector(self, path):
        """所有 Shapefile 入口共用成果属性和最终几何计算。"""
        self._export_service.export(
            self._draft_session, OUTPUT_FORMAT_VECTOR, path,
            **self._project_panel.export_context())

    def _export_draft_dxf(self, path):
        layer = self._draft_layer
        if not self._layer_is_usable(layer):
            raise IOError("当前没有可导出的草稿图层。")
        crs = layer.crs()
        uri = "LineString"
        if crs.isValid() and crs.authid():
            uri = "{}?crs={}".format(uri, crs.authid())
        output = QgsVectorLayer(uri, "dxf_template", "memory")
        if crs.isValid():
            output.setCrs(crs)
        provider = output.dataProvider()
        provider.addAttributes([
            QgsField(DXF_LAYER_FIELD, QVariant.String, "", 80),
        ])
        output.updateFields()

        exported_count = 0
        for feature in layer.getFeatures():
            class_id = self._safe_int(feature[FIELD_CLASS_ID], 0)
            if self._is_background_class_id(class_id):
                continue
            class_name = self._feature_class_name(feature, class_id)
            layer_name = self._dxf_layer_name(class_name, class_id)
            for ring in self._feature_outer_rings(feature):
                line = self._closed_line_geometry(ring)
                if line is None or line.isEmpty():
                    continue
                new_feature = QgsFeature(output.fields())
                new_feature.setGeometry(line)
                new_feature.setAttribute(DXF_LAYER_FIELD, layer_name)
                if provider.addFeature(new_feature):
                    exported_count += 1

        output.updateExtents()
        if exported_count == 0:
            raise IOError("草稿图层没有可导出的边界线。")
        self._write_vector_layer(output, path, "DXF", "DXF")
    def _dxf_layer_name(self, class_name, class_id):
        name = (class_name or "").strip()
        if not name:
            name = ("class_{}".format(class_id)
                    if class_id else DXF_DEFAULT_LAYER_NAME)
        invalid_chars = '<>\\/":;?*|=`,'
        cleaned = "".join(
            "_" if char in invalid_chars else char
            for char in name)
        cleaned = cleaned.strip() or DXF_DEFAULT_LAYER_NAME
        return cleaned[:80]

    def _feature_class_name(self, feature, class_id):
        try:
            value = feature[FIELD_CLASS_NAME]
        except (KeyError, IndexError):
            value = None
        class_name = str(value).strip() if value is not None else ""
        return class_name or self._class_name(class_id)

    def _feature_outer_rings(self, feature):
        for polygon in self._polygon_parts_xy(feature.geometry()):
            if polygon and polygon[0]:
                yield polygon[0]

    def _closed_line_geometry(self, ring):
        if len(ring) < 3:
            return QgsGeometry()
        points = [QgsPointXY(point) for point in ring]
        first = points[0]
        last = points[-1]
        if first.x() != last.x() or first.y() != last.y():
            points.append(QgsPointXY(first))
        if len(points) < 4:
            return QgsGeometry()
        return QgsGeometry.fromPolylineXY(points)

    def _write_vector_layer(self, layer, path, driver_name="ESRI Shapefile",
                            label="Shapefile"):
        out_dir = os.path.dirname(path) or "."
        if not os.path.isdir(out_dir):
            os.makedirs(out_dir, exist_ok=True)
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = driver_name
        options.fileEncoding = "UTF-8"
        options.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteFile
        result = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, path, QgsProject.instance().transformContext(), options)
        if isinstance(result, tuple):
            error = result[0]
            message = result[1] if len(result) > 1 else ""
        else:
            error = result
            message = ""
        if error != QgsVectorFileWriter.NoError:
            detail = str(message).strip()
            if detail:
                raise IOError("写出 {} 失败:{} ({})".format(label, detail, path))
            raise IOError("写出 {} 失败:{}".format(label, path))

        if driver_name.upper() == "DXF":
            self._fit_dxf_initial_view(path, layer.extent())

    def _fit_dxf_initial_view(self, path, extent):
        if extent is None or extent.isEmpty():
            return

        xmin = extent.xMinimum()
        ymin = extent.yMinimum()
        xmax = extent.xMaximum()
        ymax = extent.yMaximum()
        width = max(xmax - xmin, 1.0)
        height = max(ymax - ymin, 1.0)
        padding = max(width, height) * 0.02
        view_width = width + padding * 2
        view_height = height + padding * 2
        center_x = (xmin + xmax) / 2.0
        center_y = (ymin + ymax) / 2.0

        header_values = {
            "$EXTMIN": {"10": xmin, "20": ymin},
            "$EXTMAX": {"10": xmax, "20": ymax},
            "$LIMMIN": {"10": xmin - padding, "20": ymin - padding},
            "$LIMMAX": {"10": xmax + padding, "20": ymax + padding},
        }
        active_vport_values = {
            "12": center_x,
            "22": center_y,
            "40": view_height,
            "41": max(view_width / view_height, 0.001),
        }
        fd, temp_path = tempfile.mkstemp(
            prefix="lcc_dxf_", suffix=".tmp", dir=os.path.dirname(path) or ".")
        os.close(fd)
        try:
            self._rewrite_dxf_view_streaming(
                path, temp_path, header_values, active_vport_values)
            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def _rewrite_dxf_view_streaming(self, source_path, output_path,
                                    header_values, active_vport_values):
        current_header = None
        entity = []
        buffering_vport = False

        with open(source_path, "r", encoding="utf-8", errors="replace") as source, \
                open(output_path, "w", encoding="utf-8", newline="\n") as output:
            while True:
                code_line = source.readline()
                if not code_line:
                    break
                value_line = source.readline()
                if not value_line:
                    output.write(code_line.rstrip("\r\n") + "\n")
                    break
                pair = [code_line.rstrip("\r\n"), value_line.rstrip("\r\n")]
                code = pair[0].strip()
                value = pair[1].strip()

                if buffering_vport and code == "0":
                    self._write_dxf_entity(output, entity, active_vport_values)
                    entity = []
                    buffering_vport = False
                if not buffering_vport and code == "0" and value == "VPORT":
                    buffering_vport = True
                    entity = pair
                    continue
                if buffering_vport:
                    entity.extend(pair)
                    continue

                if code == "9":
                    current_header = value if value in header_values else None
                elif current_header and code in header_values[current_header]:
                    pair[1] = self._format_dxf_float(
                        header_values[current_header][code])
                output.write(pair[0] + "\n" + pair[1] + "\n")

            if buffering_vport:
                self._write_dxf_entity(output, entity, active_vport_values)

    def _write_dxf_entity(self, output, lines, active_vport_values):
        active = self._dxf_range_has_value(
            lines, 0, len(lines), "2", "*Active")
        if active:
            for code, value in active_vport_values.items():
                self._replace_dxf_value_in_range(
                    lines, 0, len(lines), code, value)
        output.write("\n".join(lines) + "\n")

    def _replace_dxf_header_xy(self, lines, variable_name, x_value, y_value):
        for index, line in enumerate(lines):
            if line.strip() != variable_name:
                continue
            end = self._next_dxf_header_variable_index(lines, index + 1)
            self._replace_dxf_value_in_range(lines, index + 1, end,
                                             "10", x_value)
            self._replace_dxf_value_in_range(lines, index + 1, end,
                                             "20", y_value)
            return

    def _next_dxf_header_variable_index(self, lines, start):
        for index in range(start, len(lines) - 1, 2):
            if lines[index].strip() == "9":
                return index
        return len(lines)

    def _replace_active_vport_value(self, lines, code, value):
        start, end = self._active_dxf_vport_range(lines)
        if start is None:
            return
        self._replace_dxf_value_in_range(lines, start, end, code, value)

    def _active_dxf_vport_range(self, lines):
        index = 0
        while index < len(lines) - 1:
            if (lines[index].strip() != "0" or
                    lines[index + 1].strip() != "VPORT"):
                index += 1
                continue
            start = index + 2
            end = self._next_dxf_entity_index(lines, start)
            if self._dxf_range_has_value(lines, start, end, "2", "*Active"):
                return start, end
            index = end
        return None, None

    def _next_dxf_entity_index(self, lines, start):
        for index in range(start, len(lines) - 1, 2):
            if lines[index].strip() == "0":
                return index
        return len(lines)

    def _dxf_range_has_value(self, lines, start, end, code, value):
        for index in range(start, min(end, len(lines) - 1), 2):
            if (lines[index].strip() == code and
                    lines[index + 1].strip() == value):
                return True
        return False

    def _replace_dxf_value_in_range(self, lines, start, end, code, value):
        for index in range(start, min(end, len(lines) - 1), 2):
            if lines[index].strip() == code:
                lines[index + 1] = self._format_dxf_float(value)
                return

    def _format_dxf_float(self, value):
        return "{:.12g}".format(float(value))

    def _rasterize_draft_layer(self, path):
        from osgeo import gdal

        template = gdal.Open(self._input_path)
        if template is None:
            raise IOError("无法打开输入影像作为栅格模板:{}".format(
                self._input_path))
        driver = gdal.GetDriverByName("GTiff")
        dst = driver.Create(
            path,
            template.RasterXSize,
            template.RasterYSize,
            1,
            gdal.GDT_Byte,
            list(GEOTIFF_CREATION_OPTIONS),
        )
        if dst is None:
            template = None
            raise IOError("无法创建栅格图像:{}".format(path))
        gt = template.GetGeoTransform()
        proj = template.GetProjection()
        if gt is not None:
            dst.SetGeoTransform(gt)
        if proj:
            dst.SetProjection(proj)
        band = dst.GetRasterBand(1)
        band.Fill(self._background_class_id())
        vector_ds = gdal.OpenEx(self._draft_path, gdal.OF_VECTOR)
        if vector_ds is None:
            dst = None
            template = None
            raise IOError("无法打开草稿矢量图层:{}".format(self._draft_path))
        vector_layer = vector_ds.GetLayer(0)
        result = gdal.RasterizeLayer(
            dst, [1], vector_layer,
            options=["ATTRIBUTE={}".format(FIELD_CLASS_ID)])
        vector_ds = None
        dst.FlushCache()
        dst = None
        template = None
        if result != 0:
            raise IOError("草稿矢量图层栅格化失败。")
    def _apply_vector_style(self, layer, draft, previous_style=None):
        categories = []
        labels = self._draft_class_labels(layer)
        previous = {c.value(): c for c in previous_style.categories()} if previous_style else {}
        if previous and {key: c.label() for key, c in previous.items()} == labels:
            layer.setRenderer(previous_style)
            layer.triggerRepaint()
            return
        for class_id, label in sorted(labels.items()):
            if class_id in previous and previous[class_id].label() == label:
                categories.append(previous[class_id])
                continue
            color = self._class_color(class_id)
            alpha = "90" if draft else "170"
            symbol = QgsFillSymbol.createSimple({
                "color": "{},{},{},{}".format(
                    color.red(), color.green(), color.blue(), alpha),
                "outline_color": color.darker(125).name(),
                "outline_width": "0.3",
            })
            categories.append(QgsRendererCategory(class_id, symbol, label))
        renderer = QgsCategorizedSymbolRenderer(FIELD_CLASS_ID, categories)
        layer.setRenderer(renderer)
        layer.triggerRepaint()

    def _draft_class_labels(self, layer):
        """仅取分类属性构建图例，类别编号和颜色随草稿持久化。"""
        values = {}
        request = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
        request.setSubsetOfAttributes([FIELD_CLASS_ID, FIELD_CLASS_NAME], layer.fields())
        for feature in layer.getFeatures(request):
            class_id = self._safe_int(feature[FIELD_CLASS_ID], 0)
            if not self._is_background_class_id(class_id):
                values[class_id] = '滑坡' if class_id == 1 else self._feature_class_name(feature, class_id)
        return values or {1: '滑坡'}

    def _class_name(self, class_id):
        if class_id == 0:
            return "background"
        if class_id == 1:
            return LANDSLIDE_CLASS_NAME
        return str(class_id)
    def _is_background_class_id(self, class_id):
        return (
            self._class_name(class_id).strip().lower()
            in BACKGROUND_CLASS_NAMES
        )

    def _background_class_id(self):
        return 0
    def _class_color(self, class_id):
        colors = [
            QColor(230, 25, 75),
            QColor(255, 255, 0),
            QColor(0, 130, 200),
            QColor(245, 130, 48),
            QColor(145, 30, 180),
            QColor(70, 240, 240),
            QColor(240, 50, 230),
            QColor(210, 245, 60),
            QColor(250, 190, 190),
            QColor(0, 128, 128),
        ]
        if class_id < len(colors):
            return colors[class_id]
        return QColor.fromHsv((class_id * 137) % 360, 190, 220)

    def _safe_int(self, value, default):
        try:
            if value is None:
                return default
            return int(value)
        except (TypeError, ValueError):
            return default

    def _on_process_error(self, error):
        if isinstance(self.sender(), QProcess) and self.sender() is not self._process:
            return
        if error == QProcess.Crashed:
            return
        msg = "无法启动推理子进程:{}".format(error)
        self.statusLabel.setText(msg)
        self.iface.messageBar().pushCritical("地物分类", msg)
        self._cleanup_process()

    @refresh_workflow
    def _cleanup_process(self):
        self.progressBar.setRange(0, 100)
        if self._params_file and os.path.exists(self._params_file):
            try:
                os.remove(self._params_file)
            except OSError:
                pass
        self._params_file = None
        if self._launcher_file and os.path.exists(self._launcher_file):
            try:
                os.remove(self._launcher_file)
            except OSError:
                pass
        self._launcher_file = None
        if self._process is not None:
            self._process.deleteLater()
        self._process = None
        self._active_inference_roi = None

    def _warn(self, message, scope=None):
        panel = getattr(self, "_project_panel", None)
        if panel and (panel._close_running or panel._closed or panel._host_closing):
            panel.exit_notice(message)
            return
        current = self.mainTabWidget.currentWidget()
        if scope == "export" or (scope is None and current is self.exportTab.property("workflow_scroll")):
            self.exportStatusLabel.setText(message)
        elif scope == "ai" or (scope is None and current is self.draftTab.property("workflow_scroll")):
            self.aiStatusLabel.setText(message)
        else:
            self.statusLabel.setText(message)
        self.iface.messageBar().pushMessage(
            "地物分类", message,
            level=Qgis.Warning, duration=5)

    def keyPressEvent(self, event):
        """Escape 也走关闭保存路径，避免 QDialog 默认 reject 绕过项目持久化。"""
        if event.key() == Qt.Key_Escape and getattr(self, "_project_panel", None):
            ui = getattr(self, "_workflow_ui", None)
            if ui and ui.inspector.isVisible():
                ui.inspector.close()
                event.accept()
                return
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        panel = getattr(self, "_project_panel", None)
        if panel and panel._close_running:
            event.accept()
            return
        if panel and panel._closed:
            event.accept()
            return
        host_exit = bool(panel and panel._host_closing)
        if self._draft_session.is_dirty and not (panel and panel.active) and not host_exit:
            answer = QtWidgets.QMessageBox.question(
                self, "关闭插件", "当前会话草稿尚未导出，关闭后将丢失。是否关闭？")
            if answer != QtWidgets.QMessageBox.Yes:
                event.ignore()
                return
        outcome = panel.save_on_exit() if panel else "empty"
        preserve = outcome in ("failed", "skipped")
        if panel:
            panel._closed = True
            panel.closing_requested.emit()

        def cleanup(operation):
            try:
                operation()
            except Exception as exc:
                if panel:
                    panel.exit_notice("关闭清理未完成：{}".format(exc))

        if self._process is not None:
            cleanup(self._process.kill)
        cleanup(self._release_idle_inference)
        cleanup(lambda: self._stop_ai_editing(silent=True))
        cleanup(self._clear_drawn_roi)
        cleanup(lambda: self._discard_draft_session(preserve=preserve))
        if panel:
            cleanup(panel.release_project)
        self._input_adapter_request_id += 1
        cleanup(self._input_adapter.close)
        if panel:
            panel.image = None
            cleanup(lambda: panel.label.setText(
                "项目草稿已保存；重新选择影像可恢复。" if outcome == "saved" else
                "已关闭；本次未确认保存成功，请查看日志中的保留路径。"))
        event.accept()
        super().closeEvent(event)

    # AI 辅助编辑相关
    # ------------------------------------------------------------------

    @refresh_workflow
    def _on_ai_start(self):
        self._release_idle_inference()
        if getattr(self, "_workflow_ui", None):
            if self._workflow_ui.sam3.busy:
                return
            self._workflow_ui.sam3.release()
        image_path = self._input_path or self._resolve_input_path()
        message = self._ai_controller.startable(self._draft_session, image_path)
        if message:
            self._warn(message)
            return
        self._remove_stale_session_draft_layers(defer=True)
        self._input_path = image_path
        if self._load_reference_input_layer() is None:
            self._warn("无法将工作影像加载到 QGIS 画布，无法启动 AI 编辑。")
            return
        canvas = self.iface.mapCanvas() if self.iface is not None else None
        canvas_extent = None
        if canvas is not None:
            try:
                extent = canvas.extent()
                if not extent.isEmpty():
                    canvas_extent = extent
            except Exception:
                pass

        draft_layer = self._find_reusable_session_draft_layer()
        created_draft_layer = False
        has_reusable_draft_layer = (
            self._draft_session.is_active
            and draft_layer is not None
            and self._draft_layer_belongs_to_current_session(draft_layer)
        )
        if not has_reusable_draft_layer:
            if not self._ensure_draft_session(image_path):
                return
            try:
                # 只有没有可复用草稿层时，才为 AI 会话发布空 generation。
                self._publish_draft_generation(
                    self._draft_session.generation_path)
                created_draft_layer = True
            except Exception as exc:  # noqa: BLE001
                self._warn("无法创建 AI 会话草稿层: {}".format(exc))
                return
        else:
            # 已有草稿层时只补齐会话引用，不重新发布或切换数据源。
            self._draft_layer = draft_layer
            self._draft_layer_id = draft_layer.id()
            self._draft_path = self._draft_session.generation_path
            self._draft_session.layer = draft_layer

        if created_draft_layer and canvas_extent is not None:
            try:
                canvas.setExtent(canvas_extent)
                canvas.refresh()
            except Exception:
                pass
        if not sam_deps_check.venv_ready():
            self.aiStatusLabel.setText("缺少插件运行环境，请重新打开插件完成安装。")
            return
        ok, message = sam_deps_check.ensure_ready()
        if not ok:
            QtWidgets.QMessageBox.warning(self, "SAM 环境未就绪", message)
            return
        self._prepare_runtime_input(
            image_path,
            lambda runtime_path, adapter_info: self._start_ai_with_runtime_input(
                image_path, runtime_path, adapter_info),
        )

    def _selected_sam_rgb_bands(self):
        """读取当前 bundle 的可选 SAM RGB 波段声明。"""
        entry = self.modelCombo.currentData()
        model_path = self._model_path_from_entry(entry)
        if not model_path:
            return None
        try:
            with open(
                    os.path.join(model_path, "preprocess.json"),
                    "r", encoding="utf-8-sig") as handle:
                preprocess = json.load(handle)
        except (OSError, ValueError):
            return None
        return preprocess.get("sam_rgb_bands")

    @refresh_workflow
    def _start_ai_with_runtime_input(
            self, source_path, runtime_path, _adapter_info):
        """使用已探测或转换的 runtime 输入启动 SAM worker。"""
        if not self._start_ai_worker():
            return
        self._ai_image_path = source_path
        self._ai_image_loaded = False
        try:
            self._load_ai_image_metadata(source_path)
        except Exception as exc:  # noqa: BLE001
            self._warn("无法读取工作影像元数据: {}".format(exc))
            self._stop_ai_editing(silent=True)
            return
        set_image = {
            "op": "set_image",
            "image_path": runtime_path,
        }
        rgb_bands = self._selected_sam_rgb_bands()
        try:
            from .pytorch_inference_core import resolve_sam_rgb_bands
            metadata = inspect_with_qgis_gdal(source_path)
            rgb_bands = resolve_sam_rgb_bands(
                {"sam_rgb_bands": rgb_bands}
                if rgb_bands is not None else {},
                metadata["band_count"],
                metadata.get("color_interpretations"),
            )
        except Exception as exc:  # noqa: BLE001 - AI 启动时给出可操作提示。
            self._warn("SAM 无法为当前影像构造 RGB 波段: {}".format(exc))
            self._stop_ai_editing(silent=True)
            return
        set_image["rgb_bands"] = rgb_bands
        if not self._send_ai_command(set_image):
            self._stop_ai_editing(silent=True)
            return
        self._ai_image_loaded = True
        canvas = self.iface.mapCanvas()
        self._ai_previous_tool = canvas.mapTool()
        self._ai_tool = AiSegmentMapTool(
            canvas, self._on_ai_points_changed, self._on_ai_append_draft)
        canvas.setMapTool(self._ai_tool)
        self._mark_draft_layer_ai_preview()
        self._remove_legacy_ai_preview_layers()
        self._ai_controller.active = True
        self.aiStartBtn.setEnabled(False)
        self.aiStopBtn.setEnabled(True)
        self.aiReactivateBtn.setEnabled(True)
        self.aiUndoPointBtn.setEnabled(True)
        self.aiClearPointsBtn.setEnabled(True)
        self.aiAppendDraftBtn.setEnabled(False)
        self.aiStatusLabel.setText("AI 编辑已启动，预览满意后可添加到滑坡草稿。")
        self.iface.messageBar().pushInfo(
            "地物分类", "AI 编辑已启动，请在画布中标注正负样本点。")
    def _on_ai_stop(self):
        self._stop_ai_editing(silent=False)

    def _on_ai_reactivate(self):
        if self._ai_tool is None:
            return
        canvas = self.iface.mapCanvas() if self.iface else None
        if canvas is None:
            return
        current_tool = canvas.mapTool()
        if current_tool is not self._ai_tool:
            self._ai_previous_tool = current_tool
            canvas.setMapTool(self._ai_tool)
        self.aiStatusLabel.setText(
            "已回到 AI 点选模式。左键添加正点，右键添加负点，按 E 确认追加。")
    @refresh_workflow
    def _stop_ai_editing(self, silent=False):
        canvas = self.iface.mapCanvas() if self.iface else None
        self._clear_ai_preview()
        self._restore_draft_layer_name()
        ai_tool = self._ai_tool
        previous_tool = self._ai_previous_tool
        self._ai_tool = None
        self._ai_previous_tool = None
        if ai_tool is not None:
            try:
                ai_tool.dispose()
            except Exception:
                pass
        if canvas is not None and previous_tool is not None:
            try:
                canvas.setMapTool(previous_tool)
            except Exception:
                pass
        self._ai_preview_geometry = None
        self._ai_controller.stop()
        self._ai_pending_id = None

        if self._ai_worker is not None:
            try:
                self._send_ai_command({"op": "quit"}, expect_response=False)
            except Exception:
                pass
            try:
                if self._ai_worker.state() != QProcess.NotRunning:
                    self._ai_worker.waitForFinished(2000)
            except Exception:
                pass
            try:
                self._ai_worker.kill()
            except Exception:
                pass
            try:
                self._ai_worker.deleteLater()
            except Exception:
                pass
        self._ai_worker = None
        self._ai_worker_ready = False
        self._ai_responses = {}
        self._ai_image_loaded = False
        self._ai_preview_geometry = None
        self._ai_buffer = ""
        self._ai_predicting = False
        self._ai_appending = False
        self._ai_queued_points = None

        self.aiStartBtn.setEnabled(True)
        self.aiStopBtn.setEnabled(False)
        self.aiReactivateBtn.setEnabled(False)
        self.aiUndoPointBtn.setEnabled(False)
        self.aiClearPointsBtn.setEnabled(False)
        self.aiAppendDraftBtn.setEnabled(False)
        if not silent:
            self.aiStatusLabel.setText("AI 编辑已停止。")

    def _on_ai_undo_point(self):
        if self._ai_tool is None:
            return
        self._ai_tool.undo_last_point()

    def _on_ai_clear_points(self):
        if self._ai_tool is None:
            return
        self._ai_tool.clear_points()
        self._clear_ai_preview()
        self.aiAppendDraftBtn.setEnabled(False)
        self.aiStatusLabel.setText("已清空提示点。")

    @refresh_workflow
    def _on_ai_append_draft(self):
        if self._ai_predicting:
            self.aiStatusLabel.setText("正在生成预览，请稍候。")
            return
        if self._ai_appending:
            self.aiStatusLabel.setText("正在追加 landslide 草稿对象，请稍候。")
            return
        geometry = self._ai_preview_geometry
        if geometry is None or geometry.isEmpty():
            self.aiStatusLabel.setText("当前没有有效的 landslide 预览。")
            return
        self._ai_appending = True
        try:
            class_id = self._ai_landslide_class_id()
            self._write_ai_geometry_to_draft(geometry, class_id)
        finally:
            self._ai_appending = False

    def _ai_landslide_class_id(self):
        """工作区类别固定为 background=0、landslide=1。"""
        return 1
    def _write_ai_geometry_to_draft(self, geometry, class_id):
        layer = self._draft_layer
        geometry = self._coerce_ai_geometry_for_layer(geometry, layer)
        if geometry is None or geometry.isEmpty():
            self._warn("当前没有可写入的 AI 预览几何。")
            return
        if not self._ensure_draft_session():
            return

        layer = self._draft_layer
        if (self._layer_is_usable(layer)
                and not self._commit_layer_if_needed(layer)):
            return
        try:
            generation = self._draft_composer.append_user_geometry(
                self._draft_session, geometry)
            self._publish_draft_generation(generation, background_recovery=True)
            self.exportRasterBtn.setEnabled(True)
            self._invalidate_fusion_undo()
        except Exception as exc:  # noqa: BLE001
            self._warn("写入 AI 草稿失败，原草稿未改变: {}".format(exc))
            return
        if self._ai_tool is not None:
            self._ai_tool.clear_points()
        self._clear_ai_preview()
        self._restore_draft_layer_name()
        self.aiAppendDraftBtn.setEnabled(False)
        self.aiStatusLabel.setText("已追加 landslide 草稿对象。")
        self.iface.messageBar().pushSuccess(
            "地物分类", "AI 编辑结果已写入会话草稿。")

    def _next_draft_source_id(self, layer):
        max_source = 0
        for feature in layer.getFeatures():
            source_id = self._safe_int(feature[FIELD_SOURCE_ID], 0)
            if source_id > max_source:
                max_source = source_id
        return max_source + 1

    # ------------------------------------------------------------------
    # AI Worker 子进程
    # ------------------------------------------------------------------

    def _start_ai_worker(self):
        worker_script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "sam_worker.py")
        python_exe = sam_deps_check.default_python_executable()
        if not os.path.isfile(python_exe):
            self._warn("找不到 SAM 子进程解释器:{}".format(python_exe))
            return False

        self._ai_worker = QProcess(self)
        self._ai_responses = {}
        self._ai_pending_id = None
        self._ai_image_loaded = False
        self._ai_worker.setProcessChannelMode(QProcess.SeparateChannels)
        env = QProcessEnvironment()
        for key, value in sam_deps_check.runtime_environment(
                python_exe).items():
            env.insert(key, value)
        self._ai_worker.setProcessEnvironment(env)
        self._ai_worker.readyReadStandardOutput.connect(
            self._on_ai_worker_output)
        self._ai_worker.readyReadStandardError.connect(
            self._on_ai_worker_stderr)
        self._ai_worker.finished.connect(self._on_ai_worker_finished)
        self._ai_worker.errorOccurred.connect(self._on_ai_worker_error)
        self._ai_worker.start(python_exe, [worker_script])
        if not self._ai_worker.waitForStarted(5000):
            self._warn("SAM 子进程启动失败。")
            self._ai_worker = None
            return False

        self.aiStatusLabel.setText("正在加载 SAM 模型...")
        QgsApplication.processEvents()
        if not self._send_ai_command({
                "op": "init",
                "model_path": sam_deps_check.default_model_path(),
                "config_path": sam_deps_check.default_config_path(),
                "model_type": sam_deps_check.default_model_type(),
        }):
            return False
        self._ai_worker_ready = True
        return True

    def _send_ai_command(self, payload, expect_response=True, timeout_ms=60000):
        if self._ai_worker is None:
            return False
        if self._ai_worker.state() != QProcess.Running:
            return False
        self._ai_request_seq += 1
        req_id = self._ai_request_seq
        self._ai_responses.pop(req_id, None)
        payload = dict(payload)
        payload["id"] = req_id
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        bytes_written = self._ai_worker.write(data)
        if bytes_written < 0:
            return False
        self._ai_worker.waitForBytesWritten(2000)
        if not expect_response:
            return True

        self._ai_pending_id = req_id
        elapsed = 0
        while req_id not in self._ai_responses and elapsed < timeout_ms:
            if self._ai_worker.state() != QProcess.Running:
                self._ai_pending_id = None
                self._warn("SAM 子进程已退出。")
                return False
            if self._ai_worker.waitForReadyRead(500):
                self._on_ai_worker_output()
            elapsed += 500
            QgsApplication.processEvents()
        if req_id not in self._ai_responses:
            self._ai_pending_id = None
            self._warn("SAM 子进程响应超时。")
            return False
        response = self._ai_responses.pop(req_id)
        if self._ai_pending_id == req_id:
            self._ai_pending_id = None
        if not response.get("ok", True):
            error = response.get("error", "SAM 子进程返回错误。")
            self._warn("SAM 子进程错误:{}".format(error))
            return False
        return True
    def _on_ai_worker_output(self):
        if self._ai_worker is None:
            return
        data = bytes(self._ai_worker.readAllStandardOutput()).decode(
            "utf-8", errors="replace")
        self._ai_buffer += data
        while "\n" in self._ai_buffer:
            line, self._ai_buffer = self._ai_buffer.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            self._handle_ai_message(message)

    def _on_ai_worker_stderr(self):
        if self._ai_worker is None:
            return
        data = bytes(self._ai_worker.readAllStandardError()).decode(
            "utf-8", errors="replace").strip()
        if data:
            QgsApplication.messageLog().logMessage(
                data, "LandCoverClassification", Qgis.Warning)

    @refresh_workflow
    def _handle_ai_message(self, message):
        if message.get("event") == "ready":
            return
        req_id = message.get("id")
        if req_id is not None:
            self._ai_responses[req_id] = message
            if req_id == self._ai_pending_id:
                self._ai_pending_id = None
        if not message.get("ok", True):
            if req_id is None:
                error = message.get("error", "SAM 子进程返回错误。")
                self._warn("SAM 子进程错误:{}".format(error))
            return

        if "polygons" in message:
            geometry = self._build_geometry_from_message(message)
            geometry = self._refined_ai_geometry(geometry)
            self._ai_preview_geometry = (
                QgsGeometry(geometry) if geometry is not None
                and not geometry.isEmpty() else None)
            self._ai_controller.set_preview(self._ai_preview_geometry)
            enabled = self._ai_preview_geometry is not None
            if enabled:
                self._show_ai_preview_on_draft(self._ai_preview_geometry)
            else:
                self._clear_ai_preview()
            self.aiAppendDraftBtn.setEnabled(enabled)
            score = message.get("score")
            if enabled and score is not None:
                self.aiStatusLabel.setText(
                    "已生成 mask 预览,score={:.3f}".format(float(score)))
            elif enabled:
                self.aiStatusLabel.setText("已生成 mask 预览。")
            else:
                self.aiStatusLabel.setText("当前点提示未生成有效 mask。")
    @refresh_workflow
    def _on_ai_worker_finished(self, exit_code, exit_status):
        self._ai_worker_ready = False
        self._ai_image_loaded = False
        self._ai_preview_geometry = None
        self.aiStatusLabel.setText("AI 进程已结束；停止 AI 编辑后可重新启动。")
        if exit_status != QProcess.NormalExit or exit_code != 0:
            QgsApplication.messageLog().logMessage(
                "SAM worker exited with code {}".format(exit_code),
                "LandCoverClassification", Qgis.Warning)

    @refresh_workflow
    def _on_ai_worker_error(self, error):
        if self._ai_worker is None:
            return
        QgsApplication.messageLog().logMessage(
            "SAM worker error: {}".format(error),
            "LandCoverClassification", Qgis.Warning)

    # ------------------------------------------------------------------
    # 影像 / 几何坐标转换
    # ------------------------------------------------------------------

    def _load_ai_image_metadata(self, image_path):
        from osgeo import gdal, osr

        ds = gdal.Open(image_path)
        if ds is None:
            raise IOError("无法打开影像:{}".format(image_path))
        try:
            width = ds.RasterXSize
            height = ds.RasterYSize
            gt = ds.GetGeoTransform()
            proj = ds.GetProjection()
        finally:
            ds = None

        self._ai_image_size = (width, height)
        self._ai_image_geotransform = gt if gt and gt != (0, 1, 0, 0, 0, 1) \
            else None
        if proj:
            srs = osr.SpatialReference()
            srs.ImportFromWkt(proj)
            authid = None
            try:
                code = srs.GetAuthorityCode(None)
                if code:
                    authid = "{}:{}".format(
                        srs.GetAuthorityName(None) or "EPSG", code)
            except Exception:
                authid = None
            self._ai_image_crs = QgsCoordinateReferenceSystem(authid) \
                if authid else QgsCoordinateReferenceSystem.fromWkt(proj)
        else:
            self._ai_image_crs = QgsCoordinateReferenceSystem()

    def _map_point_to_image(self, map_point):
        """把地图坐标转换为影像像素坐标。"""
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        image_crs = self._ai_image_crs

        if (image_crs is not None and image_crs.isValid()
                and canvas_crs.isValid() and image_crs != canvas_crs):
            transform = QgsCoordinateTransform(
                canvas_crs, image_crs, QgsProject.instance())
            image_point = transform.transform(QgsPointXY(map_point))
        else:
            image_point = QgsPointXY(map_point)

        gt = self._ai_image_geotransform
        if gt is None:
            # 没有地理坐标的影像,直接把地图坐标视作像素坐标
            return (float(image_point.x()), float(image_point.y()))

        det = gt[1] * gt[5] - gt[2] * gt[4]
        if abs(det) < 1e-12:
            return None
        x = image_point.x() - gt[0]
        y = image_point.y() - gt[3]
        px = (gt[5] * x - gt[2] * y) / det
        py = (-gt[4] * x + gt[1] * y) / det
        return (float(px), float(py))

    def _map_point_to_draft_layer(self, map_point):
        """把画布地图坐标转换为草稿层坐标。"""
        point = QgsPointXY(map_point)
        if not self._layer_is_usable(self._draft_layer):
            return point
        canvas_crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        layer_crs = self._draft_layer.crs()
        if (canvas_crs.isValid() and layer_crs.isValid()
                and canvas_crs != layer_crs):
            transform = QgsCoordinateTransform(
                canvas_crs, layer_crs, QgsProject.instance())
            point = transform.transform(point)
        return point

    def _ai_canvas_scale_factor(self):
        """按当前 QGIS 画布分辨率估算 SAM crop 的源影像读取尺度。"""
        canvas = self.iface.mapCanvas()
        extent = canvas.extent()
        corners = [
            QgsPointXY(extent.xMinimum(), extent.yMinimum()),
            QgsPointXY(extent.xMinimum(), extent.yMaximum()),
            QgsPointXY(extent.xMaximum(), extent.yMinimum()),
            QgsPointXY(extent.xMaximum(), extent.yMaximum()),
        ]
        mapped = [
            self._map_point_to_image(point)
            for point in corners
        ]
        mapped = [point for point in mapped if point is not None]
        if len(mapped) < 2:
            return 1.0
        xs = [point[0] for point in mapped]
        ys = [point[1] for point in mapped]
        canvas_width = max(1, int(canvas.width()))
        canvas_height = max(1, int(canvas.height()))
        scale_x = (max(xs) - min(xs)) / float(canvas_width)
        scale_y = (max(ys) - min(ys)) / float(canvas_height)
        scale = max(scale_x, scale_y, 0.25)
        return max(0.25, min(8.0, float(scale)))

    def _image_point_to_layer(self, px, py):
        gt = self._ai_image_geotransform
        if gt is None:
            return QgsPointXY(px, py)
        x = gt[0] + gt[1] * px + gt[2] * py
        y = gt[3] + gt[4] * px + gt[5] * py
        point = QgsPointXY(x, y)
        layer_crs = (self._draft_layer.crs()
                     if self._draft_layer is not None else None)
        image_crs = self._ai_image_crs
        if (image_crs is not None and image_crs.isValid()
                and layer_crs is not None and layer_crs.isValid()
                and image_crs != layer_crs):
            transform = QgsCoordinateTransform(
                image_crs, layer_crs, QgsProject.instance())
            point = transform.transform(point)
        return point

    def _closed_ring(self, points):
        if points and points[0] != points[-1]:
            points = list(points) + [QgsPointXY(points[0])]
        return points

    def _build_geometry_from_message(self, message):
        polygons = message.get("polygons") or []
        if not polygons:
            return QgsGeometry()
        polygons = sorted(
            polygons,
            key=lambda polygon: self._pixel_ring_area(
                polygon.get("shell") or []),
            reverse=True)[:1]
        multi_polygon = []
        for polygon in polygons:
            shell = polygon.get("shell") or []
            holes = polygon.get("holes") or []
            shell_pts = [self._image_point_to_layer(p[0], p[1])
                         for p in shell]
            if len(shell_pts) < 3:
                continue
            rings = [self._closed_ring(shell_pts)]
            for hole in holes:
                hole_pts = [self._image_point_to_layer(p[0], p[1])
                            for p in hole]
                if len(hole_pts) >= 3:
                    rings.append(self._closed_ring(hole_pts))
            multi_polygon.append(rings)
        if not multi_polygon:
            return QgsGeometry()
        if len(multi_polygon) == 1:
            geometry = QgsGeometry.fromPolygonXY(multi_polygon[0])
        else:
            geometry = QgsGeometry.fromMultiPolygonXY(multi_polygon)
        return self._polygon_only_geometry(geometry, make_valid=False)

    def _pixel_ring_area(self, ring):
        if not ring:
            return 0.0
        area = 0.0
        for idx, point in enumerate(ring):
            previous = ring[idx - 1]
            area += float(previous[0]) * float(point[1])
            area -= float(point[0]) * float(previous[1])
        return abs(area) * 0.5

    def _refined_ai_geometry(self, geometry):
        original = self._largest_single_polygon_geometry(
            self._polygon_only_geometry(geometry, make_valid=False))
        if original is None or original.isEmpty():
            return QgsGeometry()

        tolerance = self._ai_geometry_simplify_tolerance()
        simplified = self._accepted_ai_geometry(
            self._simplify_ai_geometry(original, tolerance), original)
        smoothed = None
        if simplified is not None:
            smoothed = self._accepted_ai_geometry(
                self._smooth_ai_geometry(simplified), original)

        for candidate in (smoothed, simplified):
            if candidate is not None:
                return candidate
        return original

    def _simplify_ai_geometry(self, geometry, tolerance):
        if geometry is None or geometry.isEmpty() or tolerance <= 0:
            return QgsGeometry()
        try:
            simplified = geometry.simplify(tolerance)
        except Exception:
            return QgsGeometry()
        return self._valid_largest_ai_geometry(simplified)

    def _smooth_ai_geometry(self, geometry):
        if geometry is None or geometry.isEmpty():
            return QgsGeometry()
        try:
            smoothed = geometry.smooth(
                AI_GEOMETRY_SMOOTH_ITERATIONS,
                AI_GEOMETRY_SMOOTH_OFFSET)
        except Exception:
            return QgsGeometry()
        return self._valid_largest_ai_geometry(smoothed)

    def _valid_largest_ai_geometry(self, geometry):
        geometry = self._polygon_only_geometry(geometry, make_valid=True)
        if geometry is None or geometry.isEmpty():
            return QgsGeometry()
        return self._largest_single_polygon_geometry(geometry)

    def _accepted_ai_geometry(self, geometry, original):
        if not self._ai_geometry_is_safe(geometry, original):
            return None
        return geometry

    def _ai_geometry_is_safe(self, geometry, original):
        if geometry is None or geometry.isEmpty():
            return False
        try:
            if not geometry.isGeosValid():
                return False
        except Exception:
            return False
        if self._geometry_vertex_count(geometry) > AI_GEOMETRY_MAX_VERTICES:
            return False

        original_area = abs(original.area()) if original is not None else 0.0
        area = abs(geometry.area())
        if original_area > 0:
            ratio = area / original_area
            if ratio < 0.75 or ratio > 1.25:
                return False
        if self._geometry_covers_negative_prompt(geometry):
            return False
        return True

    def _largest_single_polygon_geometry(self, geometry):
        parts = self._polygon_parts_xy(geometry)
        if not parts:
            return QgsGeometry()
        largest = max(parts, key=self._polygon_part_area)
        return QgsGeometry.fromPolygonXY(largest)

    def _geometry_vertex_count(self, geometry):
        return sum(
            len(ring)
            for part in self._polygon_parts_xy(geometry)
            for ring in part)

    def _geometry_covers_negative_prompt(self, geometry):
        if geometry is None or geometry.isEmpty():
            return False
        negative_points = self._ai_prompt_layer_points.get("negative", [])
        if not negative_points:
            return False
        buffer_tolerance = self._ai_prompt_point_tolerance()
        for point in negative_points:
            point_geometry = QgsGeometry.fromPointXY(point)
            try:
                if geometry.contains(point_geometry):
                    return True
                if buffer_tolerance > 0:
                    point_buffer = point_geometry.buffer(buffer_tolerance, 8)
                    if (point_buffer is not None
                            and not point_buffer.isEmpty()
                            and geometry.intersects(point_buffer)):
                        return True
            except Exception:
                continue
        return False

    def _ai_prompt_point_tolerance(self):
        base = self._ai_geometry_simplify_tolerance()
        if AI_GEOMETRY_SIMPLIFY_PIXEL_TOLERANCE <= 0:
            return 0.0
        return max(0.0, base / AI_GEOMETRY_SIMPLIFY_PIXEL_TOLERANCE * 0.5)

    def _clear_ai_preview(self):
        if self._ai_tool is not None:
            self._ai_tool.clear_preview()
        self._ai_preview_geometry = None
        self._ai_controller.clear_preview()

    def _show_ai_preview_on_draft(self, geometry):
        if self._ai_tool is None:
            return
        preview_geometry = self._preview_geometry_for_canvas(geometry)
        if preview_geometry is None or preview_geometry.isEmpty():
            self._ai_tool.clear_preview()
            return
        if self._layer_is_usable(self._draft_layer):
            reference = self._draft_layer
        elif self._ai_image_crs is not None and self._ai_image_crs.isValid():
            # 尚未生成草稿时，预览几何位于输入影像 CRS，不能传 QgsRasterLayer。
            reference = self._ai_image_crs
        else:
            reference = None
        self._ai_tool.show_preview(preview_geometry, reference)

    def _mark_draft_layer_ai_preview(self):
        """AI 预览只使用画布临时 RubberBand，不覆盖用户自定义图层名称。"""
        if not self._layer_is_usable(self._draft_layer):
            return
        name = str(self._draft_layer.name() or "").strip().lower()
        if "ai" in name and "mask" in name:
            self._draft_layer.setName("地物分类草稿")

    def _restore_draft_layer_name(self):
        if (self._draft_layer_original_name is None
                or not self._layer_is_usable(self._draft_layer)):
            self._draft_layer_original_name = None
            return
        self._draft_layer.setName(self._draft_layer_original_name)
        self._draft_layer_original_name = None

    def _remove_legacy_ai_preview_layers(self):
        """清理旧版本留下的插件会话草稿，不触碰普通用户图层。"""
        self._remove_stale_session_draft_layers(defer=True)

    def _preview_geometry_for_canvas(self, geometry):
        if geometry is None or geometry.isEmpty():
            return QgsGeometry()
        parts = self._polygon_parts_xy(geometry)
        if not parts:
            return QgsGeometry()
        largest = max(parts, key=self._polygon_part_area)
        preview = QgsGeometry.fromPolygonXY(largest)
        if preview is None or preview.isEmpty():
            return QgsGeometry()
        vertex_count = sum(len(ring) for ring in largest)
        if vertex_count <= AI_PREVIEW_MAX_VERTICES:
            return preview

        tolerance = self._ai_preview_simplify_tolerance()
        for multiplier in (1, 2, 4, 8):
            simplified = preview.simplify(tolerance * multiplier)
            parts = self._polygon_parts_xy(simplified)
            if not parts:
                continue
            largest = max(parts, key=self._polygon_part_area)
            preview = QgsGeometry.fromPolygonXY(largest)
            vertex_count = sum(len(ring) for ring in largest)
            if vertex_count <= AI_PREVIEW_MAX_VERTICES:
                return preview

        # 极复杂或很不明确的 mask 只用于画布提示时退化为外接范围,
        # 完整几何仍保存在 _ai_preview_geometry,供追加按钮使用。
        rect = preview.boundingBox()
        if rect is not None and not rect.isEmpty():
            return QgsGeometry.fromRect(rect)
        return preview

    def _polygon_part_area(self, part):
        if not part or not part[0]:
            return 0.0
        ring = part[0]
        area = 0.0
        for idx, point in enumerate(ring):
            previous = ring[idx - 1]
            area += previous.x() * point.y() - point.x() * previous.y()
        return abs(area) * 0.5

    def _polygon_only_geometry(self, geometry, make_valid=True):
        if geometry is None or geometry.isEmpty():
            return QgsGeometry()
        candidate = QgsGeometry(geometry)
        if make_valid:
            try:
                if not candidate.isGeosValid():
                    candidate = candidate.makeValid()
            except Exception:
                return QgsGeometry()
        polygon_parts = self._polygon_parts_xy(candidate)
        if not polygon_parts:
            return QgsGeometry()
        if len(polygon_parts) == 1:
            return QgsGeometry.fromPolygonXY(polygon_parts[0])
        return QgsGeometry.fromMultiPolygonXY(polygon_parts)

    def _polygon_parts_xy(self, geometry):
        """以有界迭代方式提取 Polygon 部件，避免集合几何递归失控。"""
        if geometry is None:
            return []

        parts = []
        pending = [(geometry, set())]
        visited = 0
        max_nodes = 10000

        while pending and visited < max_nodes:
            current, ancestor_keys = pending.pop()
            visited += 1
            if current is None:
                continue
            try:
                if current.isEmpty():
                    continue
            except Exception:
                continue

            # 只沿当前路径检测重复，避免异常集合自引用，也保留合法的重复面。
            try:
                key = bytes(current.asWkb())
            except Exception:
                key = None
            if key is not None:
                if key in ancestor_keys:
                    continue
                current_ancestor_keys = ancestor_keys | {key}
            else:
                current_ancestor_keys = ancestor_keys

            try:
                if QgsWkbTypes.geometryType(current.wkbType()) == \
                        QgsWkbTypes.PolygonGeometry:
                    if QgsWkbTypes.isMultiType(current.wkbType()):
                        parts.extend(current.asMultiPolygon())
                    else:
                        polygon = current.asPolygon()
                        if polygon:
                            parts.append(polygon)
                    continue
            except Exception:
                continue

            try:
                children = current.asGeometryCollection()
            except Exception:
                children = []
            if children:
                pending.extend(
                    (child, current_ancestor_keys) for child in children)

        return parts

    def _coerce_ai_geometry_for_layer(self, geometry, layer, make_valid=True):
        geometry = self._polygon_only_geometry(geometry, make_valid=make_valid)
        if geometry is None or geometry.isEmpty():
            return QgsGeometry()
        if layer is not None and QgsWkbTypes.isMultiType(layer.wkbType()) \
                and QgsWkbTypes.isSingleType(geometry.wkbType()):
            geometry.convertToMultiType()
        elif layer is not None and QgsWkbTypes.isSingleType(layer.wkbType()) \
                and QgsWkbTypes.isMultiType(geometry.wkbType()):
            parts = geometry.asMultiPolygon()
            if len(parts) == 1:
                geometry = QgsGeometry.fromPolygonXY(parts[0])
            elif parts:
                # 旧草稿层可能是单 Polygon,取最大面保证预览仍能落到同一层。
                parts = sorted(
                    parts,
                    key=lambda part: abs(
                        QgsGeometry.fromPolygonXY(part).area()),
                    reverse=True)
                geometry = QgsGeometry.fromPolygonXY(parts[0])
        return geometry

    @refresh_workflow
    def _on_ai_points_changed(self, positive_points, negative_points):
        if not positive_points and not negative_points:
            if self._ai_predicting:
                self._ai_queued_points = ([], [])
                self.aiStatusLabel.setText("正在推理,已记录清空提示点...")
                self._clear_ai_preview()
                self.aiAppendDraftBtn.setEnabled(False)
                self._ai_prompt_layer_points = {"positive": [],
                                                "negative": []}
                return
            self._clear_ai_worker_context()
            self._clear_ai_preview()
            self.aiAppendDraftBtn.setEnabled(False)
            self._ai_prompt_layer_points = {"positive": [], "negative": []}
            return
        if not self._ai_worker_ready:
            self._warn("SAM 子进程尚未就绪。")
            return
        if not self._ai_image_loaded:
            self._warn("SAM 子进程尚未设置推理影像,请重新启动 AI 编辑。")
            return

        if self._ai_predicting:
            self._ai_queued_points = (
                list(positive_points), list(negative_points))
            self.aiStatusLabel.setText("正在推理,已记录最新提示点...")
            return

        self._predict_ai_points(positive_points, negative_points)

    def _predict_ai_points(self, positive_points, negative_points):
        if not positive_points and not negative_points:
            self._clear_ai_worker_context()
            return
        self._ai_predicting = True
        try:
            self._send_ai_predict_command(positive_points, negative_points)
        finally:
            self._ai_predicting = False
        queued = self._ai_queued_points
        self._ai_queued_points = None
        if queued is not None and (self._ai_worker_ready
                                   and self._ai_image_loaded):
            self._predict_ai_points(queued[0], queued[1])

    def _send_ai_predict_command(self, positive_points, negative_points):
        if not positive_points and not negative_points:
            return
        self._ai_prompt_layer_points = {
            "positive": [
                self._map_point_to_draft_layer(point)
                for point in positive_points
            ],
            "negative": [
                self._map_point_to_draft_layer(point)
                for point in negative_points
            ],
        }

        positive_image = []
        for point in positive_points:
            mapped = self._map_point_to_image(point)
            if mapped is not None:
                positive_image.append(mapped)
        negative_image = []
        for point in negative_points:
            mapped = self._map_point_to_image(point)
            if mapped is not None:
                negative_image.append(mapped)

        self.aiStatusLabel.setText(
            "正在推理...(正点 {},负点 {})".format(
                len(positive_image), len(negative_image)))

        self._send_ai_command({
            "op": "predict",
            "positive_points": positive_image,
            "negative_points": negative_image,
            "multimask_output": False,
            "scale_factor": self._ai_canvas_scale_factor(),
        })

    def _clear_ai_worker_context(self):
        """清空 SAM worker 的 crop 与 logits 上下文，保留当前影像。"""
        if not self._ai_worker_ready or not self._ai_image_loaded:
            return
        self._send_ai_command({"op": "clear_context"}, timeout_ms=10000)
