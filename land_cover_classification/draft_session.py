# -*- coding: utf-8 -*-
"""以磁盘 generation 管理当前工作草稿与融合。"""

from __future__ import annotations

from contextlib import contextmanager
import os
import shutil
import tempfile
import uuid

from qgis.core import QgsFeature, QgsFeatureRequest, QgsGeometry, QgsVectorLayer, QgsWkbTypes

FIELD_CLASS_ID = "class_id"
FIELD_CLASS_NAME = "class_name"
FIELD_SOURCE_ID = "source_id"
FIELD_FEATURE_UUID = "feature_uuid"
FIELD_ORIGIN = "origin"
FIELD_RUN_ID = "run_id"
ORIGIN_USER = "user"
ORIGIN_INFERENCE = "inference"
LANDSLIDE_CLASS_ID = 1
LANDSLIDE_CLASS_NAME = "landslide"
LAYER_NAME = "draft"


class DraftClasses:
    """从当前草稿恢复编号，保留 1 给原滑坡工作流，同名类别跨批次复用。"""

    def __init__(self):
        self.names = {LANDSLIDE_CLASS_ID: LANDSLIDE_CLASS_NAME}
        self.ids = {LANDSLIDE_CLASS_NAME: LANDSLIDE_CLASS_ID}
        self.next_id = 2

    def register(self, class_id, name):
        if (not isinstance(class_id, int) or class_id <= 0 or not isinstance(name, str)
                or not name.strip() or name != name.strip()
                or self.names.get(class_id, name) != name
                or self.ids.get(name.casefold(), class_id) != class_id):
            raise ValueError("草稿类别编号与名称冲突或无效。")
        self.names[class_id] = name
        self.ids[name.casefold()] = class_id
        self.next_id = max(self.next_id, class_id + 1)

    def resolve(self, name):
        name = name.strip()
        if name.casefold() in ("滑坡", "landslide", "landslides"):
            return LANDSLIDE_CLASS_ID, LANDSLIDE_CLASS_NAME
        key = name.casefold()
        if key not in self.ids:
            self.register(self.next_id, name)
        class_id = self.ids[key]
        return class_id, self.names[class_id]

    @classmethod
    def from_layer(cls, layer):
        classes = cls()
        request = QgsFeatureRequest().setFlags(QgsFeatureRequest.NoGeometry)
        request.setSubsetOfAttributes([FIELD_CLASS_ID, FIELD_CLASS_NAME], layer.fields())
        for feature in layer.getFeatures(request):
            classes.register(feature[FIELD_CLASS_ID], feature[FIELD_CLASS_NAME])
        return classes


def layer_uri(path):
    """返回统一的 GeoPackage 图层 URI。"""
    return "{}|layername={}".format(path, LAYER_NAME)


def validated_draft_layer(path, layer=None):
    """校验草稿文件和固定字段，允许复用刚提交的副本或继续逐要素检查。"""
    if not path:
        raise IOError("草稿 generation 路径为空。")
    if not os.path.isfile(path):
        raise IOError("草稿 generation 不存在: {}".format(path))
    if layer is None:
        layer = QgsVectorLayer(layer_uri(os.path.abspath(path)), "draft_check", "ogr")
    required = {FIELD_CLASS_ID, FIELD_CLASS_NAME, FIELD_SOURCE_ID,
                FIELD_FEATURE_UUID, FIELD_ORIGIN, FIELD_RUN_ID}
    if not layer.isValid() or not required.issubset({field.name() for field in layer.fields()}):
        raise IOError("草稿 generation 校验失败: {}".format(path))
    return layer


class DraftSession:
    """管理工作 generation，明确区分项目持久目录与临时会话。"""

    def __init__(self):
        self.directory = None
        self.edit_directory = None
        self.persistent = False
        self.revision = None
        self.input_path = None
        self.generation_path = None
        self.generation_index = 0
        self.layer = None
        self.exported_generation = None
        self.fusion_snapshot_path = None
        self.edit_snapshot_path = None
        self.is_replacing = False
        self.last_postprocess_path = None

    @property
    def is_active(self):
        return bool(self.generation_path and os.path.isfile(self.generation_path))

    @property
    def is_dirty(self):
        return self.is_active and self.generation_path != self.exported_generation

    def begin(self, input_path, create_empty, directory=None):
        """为工作影像创建新的空草稿会话。"""
        self.close()
        self.persistent = directory is not None
        self.directory = directory or tempfile.mkdtemp(prefix="lcc_draft_session_")
        os.makedirs(self.directory, exist_ok=True)
        self.input_path = os.path.abspath(input_path)
        self.generation_index = 0
        path = self._generation_path(self.generation_index)
        create_empty(path, self.input_path)
        self.generation_path = path
        self.exported_generation = path

        return path

    def next_generation_path(self, prefix="generation"):
        """分配尚未写入的下一代草稿文件名。"""
        self.generation_index += 1
        return self._generation_path(self.generation_index, prefix)

    def next_edit_path(self, prefix):
        """交互编辑在会话专属临时目录中完成，项目盘的写入由恢复任务负责。"""
        if not self.persistent:
            return self.next_generation_path(prefix)
        if self.edit_directory is None:
            self.edit_directory = tempfile.mkdtemp(prefix="lcc_draft_session_")
        return os.path.join(self.edit_directory, os.path.basename(self.next_generation_path(prefix)))

    @property
    def is_local_edit(self):
        return bool(self.edit_directory and self.generation_path
                    and os.path.dirname(self.generation_path) == self.edit_directory)

    @property
    def active_directory(self):
        """当前可见草稿实际所在目录，保存失败时也用于定位工作文件。"""
        return self.edit_directory if self.is_local_edit else self.directory

    def activate_generation(self, path, layer=None):
        """在校验完成后原子地把可见图层切换到新 generation。"""
        if not os.path.isfile(path):
            raise IOError("草稿 generation 不存在: {}".format(path))
        previous_path = self.generation_path
        previous_layer = self.layer
        target_layer = layer if layer is not None else self.layer
        if target_layer is None:
            self.generation_path = path
            self.layer = layer
            self.revision = None
            return

        previous_source = None
        previous_name = None
        previous_provider = "ogr"
        try:
            previous_source = target_layer.source()
            previous_name = target_layer.name()
            previous_provider = target_layer.providerType() or "ogr"
        except Exception:
            pass

        self.is_replacing = True
        try:
            result = target_layer.setDataSource(
                layer_uri(path), target_layer.name(), "ogr")
            if result is False or not target_layer.isValid():
                raise IOError("无法切换草稿 generation: {}".format(path))
            target_layer.reload()
            target_layer.triggerRepaint()
        except Exception:
            # setDataSource 可能已经修改了 QgsVectorLayer，失败时尽量恢复旧数据源。
            if previous_source:
                try:
                    target_layer.setDataSource(
                        previous_source,
                        previous_name or target_layer.name(),
                        previous_provider,
                    )
                    if target_layer.isValid():
                        target_layer.reload()
                        target_layer.triggerRepaint()
                except Exception:
                    pass
            self.generation_path = previous_path
            self.layer = previous_layer
            raise
        finally:
            self.is_replacing = False

        self.generation_path = path
        self.layer = target_layer
        self.revision = None

    def mark_exported(self):
        """记录成功导出的 generation。"""
        self.exported_generation = self.generation_path

    def begin_edit_snapshot(self):
        """编辑前保存可回退的 generation 快照。"""
        if not self.is_active:
            return None
        path = os.path.join(self.directory, "edit_snapshot_{}.gpkg".format(
            uuid.uuid4().hex))
        shutil.copy2(self.generation_path, path)
        self.edit_snapshot_path = path
        return path

    def clear_edit_snapshot(self):
        """删除已使用的编辑快照。"""
        path = self.edit_snapshot_path
        self.edit_snapshot_path = None
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def close(self):
        """释放会话；只有明确拥有的临时目录才允许递归清理。"""
        self.layer = None
        self.generation_path = None
        self.input_path = None
        self.exported_generation = None
        self.edit_snapshot_path = None
        self.fusion_snapshot_path = None
        self.revision = None

        edit_directory = self.edit_directory
        self.edit_directory = None
        if edit_directory:
            shutil.rmtree(edit_directory, ignore_errors=True)
        directory = self.directory
        persistent = self.persistent
        self.persistent = False
        if not persistent and directory and os.path.isdir(directory):
            shutil.rmtree(directory, ignore_errors=True)
        self.directory = None
        residue = edit_directory if persistent else directory
        return residue if residue and os.path.isdir(residue) else None

    def _generation_path(self, index, prefix="generation"):
        return os.path.join(self.directory, "{}_{:04d}_{}.gpkg".format(prefix, index, uuid.uuid4().hex))

class DraftComposer:
    """使用磁盘型 QGIS Processing 管线合成用户与推理草稿。"""

    def create_empty(self, path, reference_path=None):
        """创建固定字段和 MultiPolygon 类型的空 GeoPackage。"""
        from osgeo import ogr, osr

        driver = ogr.GetDriverByName("GPKG")
        if os.path.exists(path):
            driver.DeleteDataSource(path)
        spatial_ref = self._reference_spatial_ref(reference_path, osr)
        dataset = driver.CreateDataSource(path)
        if dataset is None:
            raise IOError("无法创建草稿 GeoPackage: {}".format(path))
        layer = dataset.CreateLayer(LAYER_NAME, srs=spatial_ref,
                                    geom_type=ogr.wkbMultiPolygon)
        if layer is None:
            dataset = None
            raise IOError("无法创建草稿图层: {}".format(path))
        self._create_fields(layer, ogr)
        dataset = None

    @staticmethod
    @contextmanager
    def _write_transaction(layer):
        """在新建的 GeoPackage 内批量写入，失败时不发布半成品。"""
        if layer.StartTransaction() != 0:
            raise IOError("无法启动草稿写入事务。")
        try:
            yield
            if layer.CommitTransaction() != 0:
                raise IOError("提交草稿写入事务失败。")
        except BaseException:
            layer.RollbackTransaction()
            raise

    def create_inference_candidate(self, label_path, output_path,
                                   label_class_id, run_id, pixel_window=None):
        """直接调用 GDAL 四邻域矢量化，在局部推理中只扫描实际像素窗口。"""
        from osgeo import gdal, ogr

        source = gdal.Open(label_path)
        if source is None:
            raise IOError("无法打开推理类别栅格。")
        if pixel_window is not None:
            x, y, w, h = [int(pixel_window[key]) for key in
                          ("col_off", "row_off", "width", "height")]
            if (min(x, y) < 0 or min(w, h) < 1 or x + w > source.RasterXSize
                    or y + h > source.RasterYSize):
                raise ValueError("局部推理像素窗口超出类别栅格。")
            source = gdal.Translate("", source, format="VRT", srcWin=[x, y, w, h])
            if source is None:
                raise IOError("无法打开局部推理像素窗口。")
        band = source.GetRasterBand(1)
        if os.path.exists(output_path):
            raise IOError("推理候选文件已存在。")
        dataset = ogr.GetDriverByName("GPKG").CreateDataSource(output_path)
        if dataset is None:
            raise IOError("无法创建推理候选 GeoPackage。")
        try:
            layer = dataset.CreateLayer("candidate", srs=source.GetSpatialRef(),
                                        geom_type=ogr.wkbPolygon)
            if layer is None or layer.CreateField(ogr.FieldDefn("label_value", ogr.OFTInteger)) != 0:
                raise IOError("无法创建推理候选字段。")
            self._create_fields(layer, ogr)
            # 与 gdal:polygonize 一样使用波段有效掩膜，排除 NoData。
            with self._write_transaction(layer):
                if gdal.Polygonize(band, band.GetMaskBand(), layer, 0, []) != 0:
                    raise IOError("推理候选矢量化失败。")
                layer.ResetReading()
                source_id = 1
                for feature in layer:
                    if feature.GetField("label_value") != int(label_class_id):
                        if layer.DeleteFeature(feature.GetFID()) != 0:
                            raise IOError("无法过滤非目标类别。")
                        continue
                    feature.SetField(FIELD_CLASS_ID, LANDSLIDE_CLASS_ID)
                    feature.SetField(FIELD_CLASS_NAME, LANDSLIDE_CLASS_NAME)
                    feature.SetField(FIELD_SOURCE_ID, source_id)
                    feature.SetField(FIELD_FEATURE_UUID, uuid.uuid4().hex)
                    feature.SetField(FIELD_ORIGIN, ORIGIN_INFERENCE)
                    feature.SetField(FIELD_RUN_ID, str(run_id))
                    if layer.SetFeature(feature) != 0:
                        raise IOError("无法保存推理候选字段。")
                    source_id += 1
        finally:
            dataset = None

    def append_user_geometry(self, session, geometry):
        """将 AI mask 作为用户区域追加，并裁掉重叠的推理区域。"""
        return self.append_classified(session, [(LANDSLIDE_CLASS_NAME, geometry)])

    def append_user_geometries(self, session, geometries):
        """一次写入全部已确认对象，只合成一代草稿。"""
        return self.append_classified(session, ((LANDSLIDE_CLASS_NAME, geom) for geom in geometries))

    def append_classified(self, session, objects):
        """按名称分配或复用编号，不以 SAM3 的表格行号作为类别编号。"""
        # 点选确认只影响局部。批量导入仍逐条消费生成器，无效面沿用完整修复流程。
        if isinstance(objects, (list, tuple)) and len(objects) == 1:
            name, geometry = objects[0]
            polygon = self._as_multipolygon(geometry)
            if polygon.isGeosValid():
                return self._append_single(session, name, polygon)

        current = QgsVectorLayer(layer_uri(session.generation_path), "current", "ogr")
        if not current.isValid():
            raise IOError("无法读取当前草稿分类。")
        classes = DraftClasses.from_layer(current)
        candidate = session.next_generation_path("ai_candidate")
        self.create_empty(candidate, session.input_path)
        layer = QgsVectorLayer(layer_uri(candidate), "ai_candidate", "ogr")
        if not layer.isValid() or not layer.startEditing():
            raise IOError("无法创建 AI 草稿候选图层。")
        count = 0
        try:
            for count, (name, geometry) in enumerate(objects, 1):
                class_id, class_name = classes.resolve(name)
                self._add_user_feature(layer, geometry, class_id, class_name, count)
            if not count or not layer.commitChanges():
                raise IOError("无法写入 AI 草稿候选。")
        except Exception:
            layer.rollBack()
            raise
        return self.compose(session, candidate, replace_inference=False)

    def _add_user_feature(self, layer, geometry, class_id, class_name, source_id):
        feature = QgsFeature(layer.fields())
        feature.setGeometry(self._as_multipolygon(geometry))
        feature.setAttribute(FIELD_CLASS_ID, class_id)
        feature.setAttribute(FIELD_CLASS_NAME, class_name)
        feature.setAttribute(FIELD_SOURCE_ID, source_id)
        feature.setAttribute(FIELD_FEATURE_UUID, uuid.uuid4().hex)
        feature.setAttribute(FIELD_ORIGIN, ORIGIN_USER)
        feature.setAttribute(FIELD_RUN_ID, None)
        if not layer.addFeature(feature):
            raise IOError("无法写入 AI 草稿对象。")

    def _append_single(self, session, name, polygon):
        """在已规范化草稿的副本中只融合同类邻面，并从推理面扣除新增区域。"""
        with self._edit_copy(session, "generation") as (path, layer):
            class_id, class_name = DraftClasses.from_layer(layer).resolve(name)
            source_id = layer.maximumValue(layer.fields().indexOf(FIELD_SOURCE_ID)) or 0
            polygons = [polygon]
            request = QgsFeatureRequest().setFilterRect(polygon.boundingBox())
            for other in layer.getFeatures(request):
                if not other.geometry().intersects(polygon):
                    continue
                if other[FIELD_ORIGIN] == ORIGIN_INFERENCE:
                    self._trim_inference(layer, other, polygon)
                elif other[FIELD_CLASS_ID] == class_id:
                    polygons.append(other.geometry())
                    if not layer.deleteFeature(other.id()):
                        raise IOError("无法合并相邻的草稿对象。")

            result = QgsGeometry.unaryUnion(polygons) if len(polygons) > 1 else polygon
            if result.isEmpty() or result.lastError() or not result.isGeosValid():
                raise ValueError("合并后的草稿几何无效。")
            parts = result.asGeometryCollection() if result.isMultipart() else [result]
            for part in parts:
                source_id += 1
                self._add_user_feature(layer, part, class_id, class_name, source_id)
        return path

    def _trim_inference(self, layer, other, polygon):
        remainder = other.geometry().difference(polygon)
        if remainder.isNull() or remainder.lastError():
            raise ValueError("推理区域裁剪失败。")
        if remainder.isEmpty():
            ok = layer.deleteFeature(other.id())
        else:
            ok = layer.changeGeometry(other.id(), self._as_multipolygon(remainder))
        if not ok:
            raise IOError("无法更新重叠的推理对象。")

    @contextmanager
    def _edit_copy(self, session, prefix):
        """在独立副本中编辑，成功提交并校验后才可发布。"""
        from .local_project import snapshot_gpkg

        path = session.next_edit_path(prefix)
        snapshot_gpkg(session.generation_path, path)
        layer = QgsVectorLayer(layer_uri(path), prefix, "ogr")
        if not layer.isValid() or not layer.startEditing():
            raise IOError("无法打开草稿副本。")
        try:
            yield path, layer
            if not layer.commitChanges():
                raise IOError("无法保存草稿对象变更。")
        except Exception:
            layer.rollBack()
            raise
        validated_draft_layer(path, layer)

    @contextmanager
    def _edit_object_copy(self, session, feature_uuid, prefix):
        """按 UUID 定位单个待修改对象。"""
        from qgis.core import QgsExpression

        with self._edit_copy(session, prefix) as (path, layer):
            expression = QgsExpression.createFieldEqualityExpression(FIELD_FEATURE_UUID, feature_uuid)
            matches = list(layer.getFeatures(QgsFeatureRequest().setFilterExpression(expression).setLimit(2)))
            if len(matches) != 1:
                raise ValueError("目标对象已变化，请重新选择。")
            yield path, layer, matches[0]

    def delete_object(self, session, feature_uuid):
        """只删除选中的对象，允许草稿变空。"""
        with self._edit_object_copy(session, feature_uuid, "deleted") as (path, layer, target):
            if not layer.deleteFeature(target.id()):
                raise IOError("无法删除选中对象。")
        return path

    def replace_user_geometry(self, session, feature_uuid, geometry):
        """在草稿副本中替换一个对象，保留 UUID、其他用户对象及未覆盖的推理区域。"""
        result = self._as_multipolygon(geometry)
        with self._edit_object_copy(session, feature_uuid, "refined") as (path, layer, target):
            request = QgsFeatureRequest().setFilterRect(result.boundingBox())
            for other in layer.getFeatures(request):
                if (other.id() == target.id() or other[FIELD_CLASS_ID] != target[FIELD_CLASS_ID]
                        or not other.geometry().intersects(result)):
                    continue
                if other[FIELD_ORIGIN] == ORIGIN_USER:
                    result = result.difference(other.geometry())
                    if result.isNull() or result.isEmpty() or result.lastError():
                        raise ValueError("精修区域与其他用户对象重叠或裁剪失败。")
                else:
                    self._trim_inference(layer, other, result)
            target.setGeometry(self._as_multipolygon(result))
            target[FIELD_ORIGIN] = ORIGIN_USER
            target[FIELD_RUN_ID] = None
            if not layer.updateFeature(target):
                raise IOError("无法保存精修对象。")
        return path

    def build_inference_candidate(self, session, label_path, label_class_id,
                                  run_id, pixel_window=None):
        """矢量化最新推理栅格，供融合失败后原样重试。"""
        candidate = session.next_generation_path("inference_candidate")
        self.create_inference_candidate(label_path, candidate, label_class_id,
                                        run_id, pixel_window=pixel_window)
        return candidate

    def merge_inference_candidate(self, session, candidate_path, run_id):
        """把已保存的推理候选合成到当前草稿。"""
        if not candidate_path or not os.path.isfile(candidate_path):
            raise IOError("推理候选不存在: {}".format(candidate_path))
        return self.compose(session, candidate_path, replace_inference=True,
                            run_id=run_id)

    def merge_inference_candidate_in_extent(
            self, session, candidate_path, roi_geometry, run_id):
        """只替换 ROI 内推理区域，并始终保留用户与 AI 区域。"""
        if not session.is_active:
            raise RuntimeError("当前没有可合成的草稿会话。")
        if not candidate_path or not os.path.isfile(candidate_path):
            raise IOError("推理候选不存在: {}".format(candidate_path))
        if roi_geometry is None or roi_geometry.isEmpty():
            raise ValueError("局部推理 ROI 不能为空。")

        workspace = session.directory
        roi_path = os.path.join(
            workspace, "inference_roi_{}.gpkg".format(uuid.uuid4().hex))
        self._create_geometry_source(
            roi_geometry, roi_path, session.input_path)
        user_current = self._extract_origin(
            session.generation_path, ORIGIN_USER, workspace, "users_current")
        inference_current = self._extract_origin(
            session.generation_path, ORIGIN_INFERENCE, workspace,
            "inference_current")

        users = None
        if user_current:
            users = self._run("native:fixgeometries", {
                "INPUT": user_current,
            }, workspace, "users_fixed")
        old_outside = None
        if inference_current:
            old_outside = self._run("native:difference", {
                "INPUT": inference_current,
                "OVERLAY": roi_path,
            }, workspace, "inference_outside_roi")
        new_inside = self._run("native:intersection", {
            "INPUT": candidate_path,
            "OVERLAY": roi_path,
            "INPUT_FIELDS": [],
            "OVERLAY_FIELDS": [],
            "OVERLAY_FIELDS_PREFIX": "roi_",
        }, workspace, "inference_inside_roi")
        new_inside = self._prepare_source(
            new_inside, workspace, "new_inference", ORIGIN_INFERENCE, run_id)

        inference = self._merge_sources(
            [path for path in (old_outside, new_inside) if path],
            workspace, "local_inference")
        if users and inference:
            inference = self._run("native:difference", {
                "INPUT": inference,
                "OVERLAY": users,
            }, workspace, "local_inference_without_users")
        result = self._merge_sources(
            [path for path in (users, inference) if path], workspace,
            "local_composed")
        destination = session.next_generation_path()
        if result:
            self._normalise_to_generation(result, destination, None)
        else:
            self.create_empty(destination, session.input_path)
        validated_draft_layer(destination)
        return destination

    def merge_inference(self, session, label_path, label_class_id, run_id):
        """用最新推理替换旧 inference，同时保留 user 区域。"""
        candidate = self.build_inference_candidate(
            session, label_path, label_class_id, run_id)
        return self.merge_inference_candidate(session, candidate, run_id)

    def compose_current(self, session):
        """将 QGIS 原生编辑后的当前文件重新规范化为新 generation。"""
        return self.compose(session, None, replace_inference=False)

    def compose(self, session, candidate_path, replace_inference, run_id=None):
        """按“用户区域 ∪ (推理区域 - 用户区域)”生成并验证新 generation。"""
        if not session.is_active:
            raise RuntimeError("当前没有可合成的草稿会话。")
        workspace = session.directory
        user_current = self._extract_origin(session.generation_path, ORIGIN_USER,
                                            workspace, "users_current")
        if candidate_path and replace_inference:
            inference_source = candidate_path
        else:
            inference_source = self._extract_origin(
                session.generation_path, ORIGIN_INFERENCE, workspace,
                "inference_current")
        if candidate_path and not replace_inference:
            user_source = self._merge_sources(
                [path for path in (user_current, candidate_path) if path],
                workspace, "users_merged")
        else:
            user_source = user_current

        users = self._prepare_source(user_source, workspace, "users",
                                     ORIGIN_USER, None)
        inference = self._prepare_source(inference_source, workspace,
                                         "inference", ORIGIN_INFERENCE,
                                         run_id)
        if users and inference:
            inference = self._run("native:difference", {
                "INPUT": inference,
                "OVERLAY": users,
            }, workspace, "inference_without_users")
            inference = self._apply_metadata(
                inference, ORIGIN_INFERENCE, run_id)
        result = self._merge_sources(
            [path for path in (users, inference) if path], workspace,
            "composed")
        destination = session.next_generation_path()
        if result:
            self._normalise_to_generation(result, destination, run_id)
        else:
            self.create_empty(destination, session.input_path)
        validated_draft_layer(destination)
        return destination

    def mark_manual_changes(self, layer, snapshot_path):
        """提交前把新增或改动的要素标记为 user。"""
        if not snapshot_path or not os.path.isfile(snapshot_path):
            return
        snapshot = QgsVectorLayer(layer_uri(snapshot_path), "snapshot", "ogr")
        originals = {}
        if snapshot.isValid():
            for feature in snapshot.getFeatures():
                feature_uuid = str(feature[FIELD_FEATURE_UUID] or "")
                if feature_uuid:
                    originals[feature_uuid] = (bytes(feature.geometry().asWkb()),
                                               feature[FIELD_CLASS_ID], feature[FIELD_CLASS_NAME])
        field_map = {field.name(): index for index, field in
                     enumerate(layer.fields())}
        for feature in layer.getFeatures():
            feature_uuid = str(feature[FIELD_FEATURE_UUID] or "")
            original = originals.get(feature_uuid)
            changed = not original or original[0] != bytes(feature.geometry().asWkb())
            if not feature_uuid:
                layer.changeAttributeValue(feature.id(),
                                           field_map[FIELD_FEATURE_UUID],
                                           uuid.uuid4().hex)
            if changed:
                layer.changeAttributeValue(feature.id(), field_map[FIELD_ORIGIN],
                                           ORIGIN_USER)
                layer.changeAttributeValue(feature.id(), field_map[FIELD_RUN_ID],
                                           None)
            layer.changeAttributeValue(feature.id(), field_map[FIELD_CLASS_ID],
                                       original[1] if original else LANDSLIDE_CLASS_ID)
            layer.changeAttributeValue(feature.id(), field_map[FIELD_CLASS_NAME],
                                       original[2] if original else LANDSLIDE_CLASS_NAME)

    def _prepare_source(self, path, workspace, name, origin, run_id):
        if not path:
            return None
        count = self._feature_count(path)
        if count == 0:
            return None
        if (count == 1 and origin == ORIGIN_INFERENCE and run_id
                and self._single_inference_ready(path, run_id)):
            return path
        fixed = self._run("native:fixgeometries", {"INPUT": path}, workspace,
                          "{}_fixed".format(name))
        dissolved = self._run("native:dissolve", {
            "INPUT": fixed,
            "FIELD": [FIELD_CLASS_ID, FIELD_CLASS_NAME],
            "SEPARATE_DISJOINT": False,
        }, workspace, "{}_dissolved".format(name))
        parts = self._run("native:multiparttosingleparts", {"INPUT": dissolved},
                          workspace, "{}_parts".format(name))
        return self._apply_metadata(parts, origin, run_id)

    @staticmethod
    def _single_inference_ready(path, run_id):
        """单个有效面且已具有本次来源字段时，无需修复、融合和再拆分。"""
        from osgeo import ogr

        source = ogr.Open(path)
        layer = source.GetLayer(0)
        feature = layer.GetNextFeature()
        if not feature or feature.GetField(FIELD_ORIGIN) != ORIGIN_INFERENCE:
            return False
        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            return False
        kind = geometry.GetGeometryName()
        return (feature.GetField(FIELD_RUN_ID) == str(run_id)
                and (kind == "POLYGON" or (kind == "MULTIPOLYGON" and geometry.GetGeometryCount() == 1))
                and geometry.IsValid())

    def _apply_metadata(self, path, origin, run_id):
        """在每个 Processing 阶段后恢复草稿来源元数据。"""
        layer = QgsVectorLayer(path, "metadata", "ogr")
        if not layer.isValid() or not layer.startEditing():
            raise IOError("无法更新草稿合成元数据。")
        fields = {field.name(): index for index, field in enumerate(layer.fields())}
        for required in (FIELD_CLASS_ID, FIELD_CLASS_NAME, FIELD_SOURCE_ID,
                         FIELD_FEATURE_UUID, FIELD_ORIGIN, FIELD_RUN_ID):
            if required not in fields:
                raise IOError("草稿合成结果缺少字段: {}".format(required))
        for feature in layer.getFeatures():
            layer.changeAttributeValue(feature.id(), fields[FIELD_ORIGIN], origin)
            if origin == ORIGIN_USER:
                layer.changeAttributeValue(feature.id(), fields[FIELD_RUN_ID], None)
            elif run_id is not None:
                layer.changeAttributeValue(feature.id(), fields[FIELD_RUN_ID],
                                           str(run_id))
        if not layer.commitChanges():
            errors = "; ".join(layer.commitErrors())
            layer.rollBack()
            raise IOError("更新草稿合成元数据失败: {}".format(errors))
        return path
    def _extract_origin(self, path, origin, workspace, name):
        """按来源在磁盘草稿上过滤，只在混合草稿中复制命中的记录。"""
        from osgeo import ogr

        if not path or not os.path.isfile(path):
            return None
        if origin not in (ORIGIN_USER, ORIGIN_INFERENCE):
            raise ValueError("无效的草稿来源。")
        source = ogr.Open(path)
        layer = source.GetLayerByName(LAYER_NAME) if source is not None else None
        if layer is None:
            raise IOError("无法读取当前草稿图层。")
        total = layer.GetFeatureCount()
        if layer.SetAttributeFilter(f"{FIELD_ORIGIN} = '{origin}'") != 0:
            raise IOError("无法按来源筛选草稿。")
        selected = layer.GetFeatureCount()
        if selected == 0:
            return None
        if selected == total and selected > 0 and source.GetLayerCount() == 1:
            return path
        result = os.path.join(workspace, "{}_{}.gpkg".format(name, uuid.uuid4().hex))
        dataset = ogr.GetDriverByName("GPKG").CreateDataSource(result)
        try:
            copied = dataset.CopyLayer(layer, name) if dataset is not None else None
            if copied is None or copied.GetFeatureCount() != selected:
                raise IOError("草稿来源筛选结果数量不一致。")
        finally:
            dataset = None
        return result

    def _merge_sources(self, sources, workspace, name):
        sources = [source for source in sources
                   if source and self._feature_count(source)]
        if not sources:
            return None
        if len(sources) == 1:
            return sources[0]
        return self._run("native:mergevectorlayers", {
            "LAYERS": sources,
            "CRS": None,
        }, workspace, name)

    def _run(self, algorithm, parameters, workspace, name):
        import processing

        output = os.path.join(workspace, "{}_{}.gpkg".format(
            name, uuid.uuid4().hex))
        parameters = dict(parameters)
        parameters["OUTPUT"] = output
        result = processing.run(algorithm, parameters)
        return result["OUTPUT"]

    def _create_geometry_source(self, geometry, path, reference_path):
        """把范围几何写为带输入影像 CRS 的磁盘 GeoPackage。"""
        from osgeo import ogr, osr

        driver = ogr.GetDriverByName("GPKG")
        if os.path.exists(path):
            driver.DeleteDataSource(path)
        dataset = driver.CreateDataSource(path)
        spatial_ref = self._reference_spatial_ref(reference_path, osr)
        layer = dataset.CreateLayer(
            "roi", srs=spatial_ref, geom_type=ogr.wkbPolygon)
        feature = ogr.Feature(layer.GetLayerDefn())
        ogr_geometry = ogr.CreateGeometryFromWkb(bytes(geometry.asWkb()))
        if ogr_geometry is None or ogr_geometry.IsEmpty():
            dataset = None
            raise ValueError("无法创建局部推理 ROI 几何。")
        feature.SetGeometry(ogr_geometry)
        if layer.CreateFeature(feature) != 0:
            dataset = None
            raise IOError("无法写入局部推理 ROI。")
        dataset = None

    def _normalise_to_generation(self, source_path, destination, default_run_id):
        from osgeo import ogr

        source_ds = ogr.Open(source_path)
        if source_ds is None:
            raise IOError("无法读取草稿合成结果: {}".format(source_path))
        source_layer = source_ds.GetLayer(0)
        driver = ogr.GetDriverByName("GPKG")
        if os.path.exists(destination):
            driver.DeleteDataSource(destination)
        destination_ds = driver.CreateDataSource(destination)
        destination_layer = destination_ds.CreateLayer(
            LAYER_NAME, srs=source_layer.GetSpatialRef(),
            geom_type=ogr.wkbMultiPolygon)
        self._create_fields(destination_layer, ogr)
        try:
            with self._write_transaction(destination_layer):
                self._copy_generation_features(source_layer, destination_layer, default_run_id)
        finally:
            destination_ds = source_ds = None

    @staticmethod
    def _copy_generation_features(source_layer, destination_layer, default_run_id):
        from osgeo import ogr

        source_id = 1
        seen_feature_uuids = set()
        source_layer.ResetReading()
        for source_feature in source_layer:
            geometry = source_feature.GetGeometryRef()
            if geometry is None or geometry.IsEmpty():
                continue
            feature = ogr.Feature(destination_layer.GetLayerDefn())
            feature.SetGeometry(ogr.ForceToMultiPolygon(geometry.Clone()))
            origin = source_feature.GetField(FIELD_ORIGIN) or ORIGIN_USER
            origin = origin if origin in (ORIGIN_USER, ORIGIN_INFERENCE) else ORIGIN_USER
            feature.SetField(FIELD_CLASS_ID, source_feature.GetField(FIELD_CLASS_ID))
            feature.SetField(FIELD_CLASS_NAME, source_feature.GetField(FIELD_CLASS_NAME))
            feature.SetField(FIELD_SOURCE_ID, source_id)
            feature_uuid = str(
                source_feature.GetField(FIELD_FEATURE_UUID) or "").strip()
            if not feature_uuid or feature_uuid in seen_feature_uuids:
                feature_uuid = uuid.uuid4().hex
            seen_feature_uuids.add(feature_uuid)
            feature.SetField(FIELD_FEATURE_UUID, feature_uuid)
            feature.SetField(FIELD_ORIGIN, origin)
            source_run_id = source_feature.GetField(FIELD_RUN_ID)
            feature.SetField(
                FIELD_RUN_ID,
                (source_run_id or default_run_id)
                if origin == ORIGIN_INFERENCE else None)
            if destination_layer.CreateFeature(feature) != 0:
                raise IOError("无法写入规范化草稿要素。")
            source_id += 1

    def _feature_count(self, path):
        from osgeo import ogr

        source = ogr.Open(path)
        if source is None or source.GetLayerCount() == 0:
            raise IOError("无法读取草稿合成图层: {}".format(path))
        return source.GetLayer(0).GetFeatureCount()

    def _reference_spatial_ref(self, reference_path, osr):
        if not reference_path:
            return None
        from osgeo import gdal

        dataset = gdal.Open(reference_path)
        if dataset is None or not dataset.GetProjection():
            return None
        spatial_ref = osr.SpatialReference()
        spatial_ref.ImportFromWkt(dataset.GetProjection())
        dataset = None
        return spatial_ref

    def _create_fields(self, layer, ogr):
        fields = [
            (FIELD_CLASS_ID, ogr.OFTInteger),
            (FIELD_CLASS_NAME, ogr.OFTString),
            (FIELD_SOURCE_ID, ogr.OFTInteger),
            (FIELD_FEATURE_UUID, ogr.OFTString),
            (FIELD_ORIGIN, ogr.OFTString),
            (FIELD_RUN_ID, ogr.OFTString),
        ]
        for name, field_type in fields:
            if layer.GetLayerDefn().GetFieldIndex(name) < 0:
                layer.CreateField(ogr.FieldDefn(name, field_type))

    def _as_multipolygon(self, geometry):
        if geometry is None or geometry.isEmpty():
            raise ValueError("AI 预览没有可写入的多边形。")
        converted = QgsGeometry(geometry)
        if QgsWkbTypes.geometryType(converted.wkbType()) != QgsWkbTypes.PolygonGeometry:
            raise ValueError("AI 预览必须是多边形。")
        return converted.convertToType(QgsWkbTypes.PolygonGeometry, True)
