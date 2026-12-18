"""QGIS 和独立子进程共用的试验配置与批次校验，仅依赖标准库。"""
import json
from pathlib import Path
import re
import sqlite3
from contextlib import closing

LEXICON = {
    '滑坡': 'landslide', '崩塌': 'rockfall', '泥石流': 'debris flow',
    '建筑物': 'building', '建筑': 'building', '道路': 'road', '铁路': 'railway',
    '桥梁': 'bridge', '河流': 'river', '水体': 'water body', '裸地': 'bare ground',
    '裸露岩石': 'exposed rock', '植被': 'vegetation', '农田': 'farmland',
}
FIELDS = ('object_id', 'class_name', 'prompt_en', 'confidence', 'mask_score',
          'area_m2', 'batch_id', 'source', 'created_at')


class PromptMismatch(ValueError):
    """候选掩膜均未满足当前正负点。"""


def expanded_box(rect, points, extent):
    """只向框外有提示点的一侧扩展，并为外侧点留出少量上下文。"""
    left, low, right, high = rect
    dx, dy = (right-left)*.1, (high-low)*.1
    x0, y0, x1, y1 = rect
    for x, y, _ in points:
        if x < left:
            x0 = min(x0, x-dx)
        if x > right:
            x1 = max(x1, x+dx)
        if y < low:
            y0 = min(y0, y-dy)
        if y > high:
            y1 = max(y1, y+dy)
    return [max(extent[0], x0), max(extent[1], y0), min(extent[2], x1), min(extent[3], y1)]


def parse_targets(value):
    """保留首次输入的名称，不把不同名称但提示词相同的类别合并。"""
    seen = set()
    for part in re.split('[、，,;；\r\n]+', value):
        name = part.strip()
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            yield name, LEXICON.get(name, name if name.isascii() else '')


def validate_targets(targets):
    if not targets:
        raise ValueError('请至少启用一个目标。')
    for target in targets:
        text = target['text']
        if text and not text.isascii():
            raise ValueError(f"{target['name']} 请填写英文提示词。")
        if not text and not any(ex['positive'] for ex in target['examples']):
            raise ValueError(f"{target['name']} 需要英文提示词或至少一个正例。")


def identity(image):
    return {key: image[key] for key in ('project_id', 'id', 'fingerprint', 'grid')}


def read_batch(directory, expected, full=False):
    """检查目录身份和图层结构，发布前及使用时校验实际对象。"""
    directory = Path(directory)
    files = [directory / 'manifest.json', directory / 'results.gpkg']
    for item in [directory, *files]:
        if item.is_symlink() or getattr(item, 'is_junction', lambda: False)():
            raise ValueError('批次不能引用链接。')
    data = json.loads(files[0].read_text('utf8'))
    if (data['image'] != expected or data['batch_id'] != directory.name
            or not re.fullmatch('[0-9a-f]{32}', directory.name) or not data['layers']
            or not isinstance(data.get('created_at'), str) or not data.get('crs')
            or [row['name'] for row in data['targets']] != [row['name'] for row in data['layers']]):
        raise ValueError('批次与当前项目或影像不匹配。')
    with closing(sqlite3.connect(files[1].as_uri() + '?mode=ro', uri=True)) as db:
        if full and db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('成果数据库损坏。')
        for i, info in enumerate(data['layers']):
            table = f'objects_{i}'
            if (info['table'] != table or not info['name'] or info['count'] < 0
                    or not set(FIELDS).issubset(col[1] for col in db.execute(f'PRAGMA table_info({table})'))
                    or db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] != info['count']
                    or not db.execute("SELECT 1 FROM gpkg_geometry_columns WHERE table_name=? "
                                      "AND geometry_type_name='MULTIPOLYGON'", (table,)).fetchone()):
                raise ValueError('成果图层结构不正确。')
            if full:
                count, unique, valid = db.execute(
                    f'SELECT count(*), count(DISTINCT object_id), '
                    f'sum(batch_id=? AND class_name=? AND geom IS NOT NULL AND area_m2>0) FROM {table}',
                    (directory.name, info['name'])).fetchone()
                if count != info['count'] or count != unique or count != (valid or 0):
                    raise ValueError('成果数量或对象身份不匹配。')
    return data
