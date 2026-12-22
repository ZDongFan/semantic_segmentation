"""从已提交的草稿副本生成仅包含滑坡的 WGS84 上传包。"""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from qgis.PyQt.QtCore import QCoreApplication, QEvent, pyqtSignal
from qgis.core import (
    Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsDistanceArea,
    QgsFeature, QgsFields, QgsProcessingContext, QgsProcessingFeedback, QgsTask,
    QgsUnitTypes, QgsVectorLayer, QgsWkbTypes,
)

from . import upload_config as config
from .draft_session import LANDSLIDE_CLASS_ID, LANDSLIDE_CLASS_NAME, validated_draft_layer
from .export_service import ExportService
from .local_project import snapshot_gpkg
from .result_attributes import RESULT_FIELDS


UPLOAD_FIELD_NAMES = ('lx', 'hdfx', 'cd', 'pjkd', 'mj', 'wzcf', 'yfys', 'jytz', 'bz')
SHAPE_EXTENSIONS = ('.shp', '.shx', '.dbf', '.prj', '.cpg')


def cleanup_directory(directory):
    """临时文件被外部占用时记录日志，避免清理异常阻断窗口关闭。"""
    if directory is None:
        return
    try:
        directory.cleanup()
    except OSError as exc:
        from qgis.core import QgsMessageLog
        QgsMessageLog.logMessage('临时上传目录清理失败：{}'.format(exc), '成果上传', Qgis.Warning)


def _check(feedback):
    if feedback.isCanceled():
        raise InterruptedError('上传已取消。')


def _write_shape(source, shape_path, transform_context, feedback):
    """只在任务线程创建图层与处理上下文，避免读取主线程的可见图层。"""
    layer = validated_draft_layer(str(source))
    if not layer.crs().isValid():
        raise ValueError('草稿坐标系无效。')
    if not layer.setSubsetString("class_id = {} AND class_name = '{}'".format(
            LANDSLIDE_CLASS_ID, LANDSLIDE_CLASS_NAME)):
        raise ValueError('无法筛选滑坡要素。')
    if layer.featureCount() == 0:
        raise ValueError('没有可上传的滑坡成果。')
    context = QgsProcessingContext()
    context.setTransformContext(transform_context)

    def run(name, params):
        _check(feedback)
        algorithm = QgsApplication.processingRegistry().createAlgorithmById(name)
        if algorithm is None:
            raise RuntimeError('缺少 QGIS 算法 {}'.format(name))
        result, ok = algorithm.run(params, context, feedback)
        _check(feedback)
        if not ok:
            raise ValueError('滑坡几何处理失败，请检查草稿几何。')
        return result

    service = ExportService()
    parts = service.dissolve_parts(layer, str(shape_path.parent), run)
    pieces = QgsVectorLayer(parts, '滑坡斑块', 'ogr')
    if not pieces.isValid() or pieces.crs() != layer.crs():
        raise ValueError('无法读取滑坡斑块或坐标系不一致。')
    target = QgsCoordinateReferenceSystem('EPSG:4326')
    transform = QgsCoordinateTransform(pieces.crs(), target, transform_context)
    if not transform.isValid():
        raise ValueError('无法转换至 WGS84 坐标系。')
    distance = QgsDistanceArea()
    distance.setSourceCrs(target, transform_context)
    if not distance.setEllipsoid('WGS84'):
        raise ValueError('无法设置 WGS84 椭球。')
    definitions = {field.name: field for field in RESULT_FIELDS}
    fields = service.append_fields(QgsFields(), (definitions[key] for key in UPLOAD_FIELD_NAMES))
    writer = service._writer(str(shape_path), target, QgsWkbTypes.MultiPolygon,
                             'ESRI Shapefile', fields, context=transform_context)
    count = 0
    try:
        for item in pieces.getFeatures():
            _check(feedback)
            geometry = item.geometry()
            if geometry.isEmpty() or geometry.transform(transform) != 0:
                raise ValueError('滑坡几何为空或坐标转换失败。')
            if not geometry.isGeosValid() or not geometry.convertToMultiType():
                raise ValueError('滑坡几何无效，请检查草稿。')
            for point in geometry.vertices():
                if not (-180 <= point.x() <= 180 and -90 <= point.y() <= 90):
                    raise ValueError('坐标超出 WGS84 经纬度范围。')
            area = distance.convertAreaMeasurement(distance.measureArea(geometry),
                                                   QgsUnitTypes.AreaSquareMeters)
            feature = QgsFeature(fields)
            feature.setGeometry(geometry)
            feature['mj'] = service.checked_area(area)
            if not writer.addFeature(feature):
                raise IOError(writer.lastError() or '写入滑坡 SHP 失败。')
            count += 1
        if not count:
            raise ValueError('没有可上传的滑坡成果。')
        if not writer.flushBuffer():
            raise IOError(writer.lastError() or '保存滑坡 SHP 失败。')
    finally:
        del writer


def build_package(generation, directory, transform_context, feedback, status, *, image_path):
    """使用独立工作目录，分块压缩和校验，返回可上传的 ZIP 路径。"""
    root = Path(directory)
    # 项目路径在 Windows 下可能已转成小写，取原始影像文件名并仅去掉最后一个扩展名。
    stem = Path(image_path).resolve().stem
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', stem)
    path = root / (stem + '_landslide.zip')
    files = tuple(path.with_suffix(ext).name for ext in SHAPE_EXTENSIONS)
    source = root / 'source.gpkg'
    _check(feedback)
    snapshot_gpkg(generation, source)
    _check(feedback)
    _write_shape(source, root / files[0], transform_context, feedback)
    status('正在生成 ZIP 压缩包…')
    with ZipFile(path, 'x', compression=ZIP_DEFLATED) as archive:
        for name in files:
            _check(feedback)
            if not (root / name).stat().st_size:
                raise IOError('上传文件为空：{}'.format(name))
            with (root / name).open('rb') as src, archive.open(name, 'w') as dst:
                while chunk := src.read(1024 * 1024):
                    _check(feedback)
                    dst.write(chunk)
                    if archive.fp.tell() > config.MAX_UPLOAD_BYTES:
                        raise ValueError('上传文件超过 512 MiB 限制。')
    if path.stat().st_size > config.MAX_UPLOAD_BYTES:
        raise ValueError('上传文件超过 512 MiB 限制。')
    with ZipFile(path) as archive:
        if tuple(archive.namelist()) != files:
            raise IOError('上传文件清单不完整。')
        for name in files:
            with archive.open(name) as entry:
                while entry.read(1024 * 1024):
                    _check(feedback)
    return path


class UploadExportTask(QgsTask):
    """临时目录在任务完成时移交弹窗，取消时由任务自行清理。"""

    status = pyqtSignal(str)
    prepared = pyqtSignal(object, object, str)

    def __init__(self, generation, transform_context, image_path):
        super().__init__('生成滑坡上传包', QgsTask.CanCancel)
        self.generation = generation
        self.image_path = image_path
        self.zip_path = None
        self.context = transform_context
        self.feedback = None
        self.directory = None
        self.error = ''

    def cancel(self):
        super().cancel()
        if self.feedback is not None:
            self.feedback.cancel()

    def run(self):
        try:
            self.feedback = QgsProcessingFeedback(False)
            if self.isCanceled():
                return False
            self.directory = TemporaryDirectory(prefix='lcc_upload_')
            self.zip_path = build_package(self.generation, self.directory.name, self.context,
                                          self.feedback, self.status.emit, image_path=self.image_path)
            return True
        except Exception as exc:
            self.error = str(exc)
            return False
        finally:
            self.feedback = None
            # 仅释放当前工作线程延迟销毁的 OGR 数据源，防止 Windows 锁住临时文件。
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def finished(self, success):
        if not success or self.isCanceled():
            cleanup_directory(self.directory)
            self.directory = None
        self.prepared.emit(self.directory, self.zip_path, self.error or '上传已取消。')
        self.directory = None
