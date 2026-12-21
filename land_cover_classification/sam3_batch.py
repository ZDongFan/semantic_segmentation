"""子进程内流式写入、派生和校验独立识别批次。"""
from contextlib import closing, contextmanager
from datetime import datetime
from itertools import islice
import json
import os
import sqlite3
import uuid

import numpy as np
from pyogrio import raw
from pyproj import CRS, Transformer
from shapely import from_wkb, orient_polygons, transform

if __package__:
    from .sam3_common import FIELDS, read_batch
else:
    from sam3_common import FIELDS, read_batch


@contextmanager
def staged_geopackage(path):
    """仅对串行计算子进程新建的临时包合并刷盘，完成校验后才能发布。"""
    from pyogrio import get_gdal_config_option, set_gdal_config_options

    if path.exists():
        raise FileExistsError('成果暂存文件已存在。')
    option = 'OGR_SQLITE_SYNCHRONOUS'
    previous = get_gdal_config_option(option)
    try:
        # 每个图层、每个批次各自打开驱动。只在未发布的临时包上延迟同步。
        if previous is None:
            set_gdal_config_options({option: 'OFF'})
        yield
    finally:
        if previous is None:
            set_gdal_config_options({option: None})
    with path.open('r+b') as output:
        os.fsync(output.fileno())


def _area(crs):
    source = CRS.from_user_input(crs)
    geod = source.get_geod()
    project = Transformer.from_crs(source, source.geodetic_crs, always_xy=True)
    return lambda geom: abs(geod.geometry_area_perimeter(
        orient_polygons(transform(geom, project.transform, interleaved=False)))[0])


def _write(path, layer, crs, rows, check):
    count = 0
    while True:
        check()
        chunk = list(islice(rows, 256))
        if count and not chunk:
            break
        geometry = np.array([g.wkb for g, _ in chunk], dtype=object)
        columns = [np.array([values[i] for _, values in chunk],
                            dtype=float if field in ('confidence', 'mask_score', 'area_m2') else object)
                   for i, field in enumerate(FIELDS)]
        raw.write(path, geometry, columns, list(FIELDS), layer=layer, driver='GPKG',
                  geometry_type='MultiPolygon', crs=crs, append=bool(count))
        count += len(chunk)
        if len(chunk) < 256:
            break
    return count


def _copy(path, info, batch_id, replace, preview, created, area, check):
    for offset in range(0, info['count'], 256):
        check()
        meta, _, geometries, fields = raw.read(path, layer=info['table'], skip_features=offset,
                                                max_features=256)
        if tuple(meta['fields']) != FIELDS:
            raise ValueError('父批次字段异常。')
        for wkb, values in zip(geometries, zip(*fields)):
            if values[0] == replace:
                geom, score = preview
                yield geom, (*values[:4], score, area(geom), batch_id, 'pvs', created)
            else:
                yield from_wkb(wkb), (*values[:6], batch_id, *values[7:])


def build(directory, image, crs, config, stats, check, candidates=None, ds=None, preview=None):
    """目录由主进程创建在同一文件系统中，主进程确认身份后发布。"""
    batch_id = directory.name
    created = datetime.now().astimezone().isoformat(timespec='seconds')
    target_file = directory / 'results.gpkg'
    area = _area(crs)
    parent = config.get('parent')
    replace = config.get('replace')
    previous = []
    if replace and not parent:
        raise ValueError('精修已有对象需要选择父批次。')
    targets = list(config.get('targets', []))
    if parent:
        if uuid.UUID(parent).hex != parent:
            raise ValueError('父批次编号无效。')
        origin = directory.parent.parent / parent
        base = read_batch(origin, image, full=True)
        if CRS.from_user_input(base['crs']) != CRS.from_user_input(crs):
            raise ValueError('父批次坐标系与当前影像不一致。')
        config = dict(config, threshold=base.get('threshold'), parent_roi=base.get('roi'))
        previous = base['layers']
        targets = list(base['targets'])
    if preview and not any(t['name'] == config['name'] for t in targets):
        if replace:
            raise ValueError('精修对象的原类别不存在。')
        targets.append(dict(name=config['name'], text='', examples=[]))
    layers = []
    if replace:
        with closing(sqlite3.connect((origin / 'results.gpkg').as_uri() + '?mode=ro', uri=True)) as db:
            found = sum(db.execute(f"SELECT count(*) FROM {info['table']} WHERE object_id=? AND class_name=?",
                                   (replace, config['name'])).fetchone()[0] for info in previous)
            if found != 1:
                raise ValueError('父批次中找不到唯一的精修对象。')

    def rows(index, target):
        name, text = target['name'], target['text']
        if index < len(previous):
            yield from _copy(origin / 'results.gpkg', previous[index], batch_id, replace,
                             preview, created, area, check)
        if preview:
            if not replace and name == config['name']:
                geom, score = preview
                yield geom, (uuid.uuid4().hex, name, '', None, score, area(geom),
                             batch_id, 'pvs', created)
        else:
            source = ('combined' if text else 'visual') if target['examples'] else 'text'
            for geom, score in candidates.results(index, ds):
                yield geom, (uuid.uuid4().hex, name, text, score, None, area(geom),
                             batch_id, source, created)

    with staged_geopackage(target_file):
        for i, target in enumerate(targets):
            table = f'objects_{i}'
            count = _write(target_file, table, crs, rows(i, target), check)
            if preview:
                before = previous[i]['count'] if i < len(previous) else 0
                if count != before + int(not replace and target['name'] == config['name']):
                    raise ValueError('父批次对象不匹配，已停止精修。')
            layers.append(dict(name=target['name'], table=table, count=count))
    manifest = dict(config, batch_id=batch_id, image=image, crs=crs, created_at=created,
                    model='sam3.pt / transformers 5.5.0', layers=layers, targets=targets,
                    parent=parent, stats=stats)
    (directory / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), 'utf8')
    read_batch(directory, image, full=True)
    return sum(info['count'] for info in layers)
