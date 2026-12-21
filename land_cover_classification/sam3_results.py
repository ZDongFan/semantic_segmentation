"""QGIS 内的批次发现、历史导入和当前草稿写入。"""

from qgis.PyQt import QtWidgets
from qgis.PyQt.QtCore import Qt
from qgis.core import (QgsCategorizedSymbolRenderer, QgsCoordinateReferenceSystem, QgsFeatureRequest, QgsRasterLayer,
                       QgsProject, QgsRectangle, QgsVectorLayer)

from .local_project import input_fingerprint
from .project_panel import reference_grid
from .raster_input_adapter import same_source_path
from .sam3_common import identity, read_batch


class Results:
    def __init__(self, dialog, combo, listing):
        self.d = dialog
        self.panel = dialog._project_panel
        self.combo, self.listing = combo, listing
        combo.currentIndexChanged.connect(self.summary)

    def bind(self, image):
        self.expected = identity(image)
        self.crs = QgsCoordinateReferenceSystem(image['grid']['crs'])
        self.root = self.panel.store.internal_path(f"images/{image['id']}/sam3")
        self.extent = QgsRasterLayer(image['image_path'], 'sam3').extent()
        self.scan()

    def validate(self):
        p = self.panel
        if (not p.active or not same_source_path(self.d._input_path, p.image['image_path'])
                or p.project['id'] != self.expected['project_id']
                or identity(p.store.image(p.image['id'], writable=True)) != self.expected
                or p.store.internal_path(f"images/{p.image['id']}/sam3") != self.root
                or input_fingerprint(self.d._input_path) != self.expected['fingerprint']
                or reference_grid(self.d._input_path) != self.expected['grid']):
            raise ValueError('项目、影像指纹或空间参考已变化，请重新打开影像。')

    def scan(self, select=None):
        batches = []
        if self.root.is_dir():
            for path in self.root.iterdir():
                if len(path.name) != 32 or not path.is_dir():
                    continue
                try:
                    data = read_batch(path, self.expected)
                    batches.append((data['created_at'], path.name))
                except Exception:
                    continue
        self.combo.clear()
        for created, key in sorted(batches, reverse=True):
            self.combo.addItem(f"{created[:19].replace('T', ' ')} · {key[:6]}", key)
        if select:
            self.combo.setCurrentIndex(self.combo.findData(select))

    def current(self, full=True):
        key = self.combo.currentData()
        if not key:
            raise ValueError('尚无可用的识别批次。')
        data = read_batch(self.root / key, self.expected, full=full)
        if QgsCoordinateReferenceSystem(data['crs']) != self.crs:
            raise ValueError('成果清单与影像空间参考不匹配。')
        return data

    def summary(self):
        self.listing.clear()
        try:
            data = self.current(False)
        except Exception:
            return
        for info in data['layers']:
            item = QtWidgets.QListWidgetItem(f"{info['name']}    {info['count']} 个")
            item.setData(Qt.UserRole, info['table'])
            item.setCheckState(Qt.Checked)
            self.listing.addItem(item)

    def _open(self, data, info):
        path = self.root / data['batch_id'] / 'results.gpkg'
        layer = QgsVectorLayer(f"{path}|layername={info['table']}", info['name'], 'ogr')
        if not layer.isValid() or layer.crs() != self.crs or layer.featureCount() != info['count']:
            raise ValueError('成果图层无效、数量或 CRS 不匹配。')
        layer.setReadOnly(True)
        return layer

    def draft(self, required=True):
        """选中对象始终来自当前工作草稿，不依赖识别批次或活动图层。"""
        d = self.d
        session = d._draft_session
        layer = d._draft_layer
        if not d._layer_is_usable(layer):
            if required:
                raise ValueError('当前没有草稿，请先识别或新增对象。')
            return None
        if (not session.is_active or layer is not session.layer or layer.crs() != self.crs
                or not same_source_path(session.input_path, d._input_path)
                or not same_source_path(d._draft_layer_source_path(layer), session.generation_path)):
            raise ValueError('草稿与当前影像或版本不匹配。')
        if layer.isEditable():
            raise ValueError('请先保存并结束草稿原生编辑。')
        return layer

    def pick(self, point):
        layer = self.draft()
        # 重叠时可在图例中只勾选目标类别，跳过隐藏的面。
        renderer = layer.renderer()
        hidden = set()
        if isinstance(renderer, QgsCategorizedSymbolRenderer) and renderer.classAttribute() == 'class_id':
            hidden = {c.value() for c in renderer.categories() if not c.renderState()}
        rect = point.boundingBox()
        rect.grow(max(self.extent.width(), self.extent.height()) * 1e-9)
        request = QgsFeatureRequest().setFilterRect(rect)
        for feature in layer.getFeatures(request):
            if feature['class_id'] not in hidden and feature.geometry().intersects(point):
                layer.selectByIds([feature.id()])
                return feature
        raise ValueError('没有点中草稿对象，请点击面内部。')

    def selected(self):
        layer = self.draft()
        if not layer.selectedFeatureCount():
            raise ValueError('请先选择当前草稿中的对象。')
        return layer.getSelectedFeatures()

    def deletion_target(self):
        layer = self.draft()
        if layer.selectedFeatureCount() != 1:
            raise ValueError('请先在草稿中选中一个要删除的对象。')
        feature = next(layer.getSelectedFeatures())
        reference = (self.d._draft_session.generation_path, feature['feature_uuid'])
        label = '滑坡' if feature['class_id'] == 1 else feature['class_name']
        return reference, label

    def delete_selected(self, reference):
        self.validate()
        if self.deletion_target()[0] != reference:
            raise ValueError('草稿或选择已变化，请重新选择要删除的对象。')
        generation = self.d._draft_composer.delete_object(self.d._draft_session, reference[1])
        self._publish_generation(generation, allow_empty=True)

    def zoom(self):
        canvas = self.d.iface.mapCanvas()
        extent = QgsRectangle()
        for feature in self.selected():
            extent.combineExtentWith(feature.geometry().boundingBox())
        from qgis.core import QgsCoordinateTransform
        extent = QgsCoordinateTransform(self.crs, canvas.mapSettings().destinationCrs(),
                                        QgsProject.instance()).transformBoundingBox(extent)
        extent.scale(1.2)
        canvas.setExtent(extent)
        canvas.refresh()

    def publish(self, objects, replace=None):
        """整批写入同一个草稿，草稿校验通过后才切换可见数据源。"""
        self.validate()
        d = self.d
        self.draft(required=bool(replace))
        session = d._draft_session
        if replace:
            path, feature_uuid = replace
            if path != session.generation_path:
                raise ValueError('草稿已变化，请重新点选要精修的对象。')
            generation = d._draft_composer.replace_user_geometry(session, feature_uuid, objects[0][1])
        else:
            if not d._ensure_draft_session():
                raise ValueError('未能准备当前影像的草稿。')
            generation = d._draft_composer.append_classified(session, objects)
        self._publish_generation(generation, background_recovery=isinstance(objects, (list, tuple)) and len(objects) == 1)

    def _publish_generation(self, generation, allow_empty=False, background_recovery=False):
        from .recovery import validate_source
        if not validate_source(self.panel, generation) and not allow_empty:
            raise ValueError('写入结果为空，已保留原草稿。')
        layer = self.d._publish_draft_generation(generation, background_recovery=background_recovery)
        layer.removeSelection()
        self.d._invalidate_fusion_undo()

    def import_batch(self, automatic=False):
        """识别完成后按原类别写入草稿，手动导入历史时只取勾选类别。"""
        self.validate()
        data = self.current()
        if automatic:
            infos = data['layers']
        else:
            checked = {self.listing.item(i).data(Qt.UserRole) for i in range(self.listing.count())
                       if self.listing.item(i).checkState() == Qt.Checked}
            infos = [info for info in data['layers'] if info['table'] in checked]
        count = sum(info['count'] for info in infos)
        if not count:
            if automatic:
                return 0
            raise ValueError('请勾选有对象的历史类别。')
        if not automatic:
            classes = '\n'.join(f"{i['name']}    {i['count']} 个" for i in infos)
            box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, '确认导入草稿',
                                        f'{classes}\n\n将以上 {count} 个对象按原类别合入当前草稿？',
                                        QtWidgets.QMessageBox.Cancel, self.d)
            box.setTextFormat(Qt.PlainText)
            confirm = box.addButton('确认写入', QtWidgets.QMessageBox.AcceptRole)
            box.setDefaultButton(QtWidgets.QMessageBox.Cancel)
            box.exec_()
            if box.clickedButton() is not confirm:
                return 0

        def geometries():
            for info in infos:
                source = self._open(data, info)
                seen = 0
                for feature in source.getFeatures():
                    geom = feature.geometry()
                    if (feature['batch_id'] != data['batch_id'] or feature['class_name'] != info['name']
                            or geom.isEmpty() or not geom.isGeosValid()):
                        raise ValueError('识别对象不完整或几何无效。')
                    yield info['name'], geom
                    seen += 1
                if seen != info['count']:
                    raise ValueError('读取的对象数与识别记录不一致。')

        self.publish(geometries())
        return count
