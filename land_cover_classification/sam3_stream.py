"""试验子进程内的窗口推理和磁盘实例合成。所有提示使用影像 CRS。"""
import math
import sqlite3

import numpy as np
from rasterio.features import shapes
from rasterio.windows import Window
from rasterio.enums import Resampling
from shapely import from_wkb, get_num_coordinates, make_valid, union_all
from shapely.affinity import affine_transform
from shapely.geometry import MultiPolygon, Point, Polygon, box, shape

from sam3_common import PromptMismatch, expanded_box
from sam_worker import _ensure_uint8_image

CORE = 752
HALO = 128
SIZE = CORE + 2 * HALO


def transform(geometry, affine):
    return affine_transform(geometry, [affine.a, affine.b, affine.d, affine.e, affine.c, affine.f])


def polygon(geometry):
    if not geometry.is_valid:
        geometry = make_valid(geometry)
    if geometry.is_empty:
        return MultiPolygon()
    if geometry.geom_type == 'Polygon':
        return MultiPolygon([geometry])
    if geometry.geom_type == 'MultiPolygon':
        return geometry
    parts = [part for part in getattr(geometry, 'geoms', ()) if part.area > 0]
    return polygon(union_all(parts)) if parts else MultiPolygon()


def region(ds, roi):
    extent = box(0, 0, ds.width, ds.height)
    if roi['mode'] == 'full':
        return extent
    if roi['mode'] == 'canvas_intersection':
        area = box(*roi['bounds'])
    elif roi['mode'] == 'drawn_polygon':
        area = shape(roi['geometry'])
    else:
        raise ValueError('未知识别范围。')
    area = transform(area, ~ds.transform).intersection(extent)
    if not area.is_valid or area.area <= 0:
        raise ValueError('识别范围与影像没有有效交集。')
    return area


def windows(ds, area):
    l, t, r, b = area.bounds
    x0, y0, x1, y1 = math.floor(l), math.floor(t), math.ceil(r), math.ceil(b)
    cols, rows = math.ceil((x1-x0)/CORE), math.ceil((y1-y0)/CORE)
    for row in range(rows):
        for col in range(cols):
            x, y = x0 + col*CORE, y0 + row*CORE
            right, bottom = min(x1, x+CORE), min(y1, y+CORE)
            core = box(x, y, right, bottom)
            bounds = (max(0, x-HALO), max(0, y-HALO),
                      min(ds.width, right+HALO), min(ds.height, bottom+HALO))
            yield row*cols + col + 1, rows*cols, core, bounds


def read_rgb(ds, bands, bounds):
    x, y, r, b = bounds
    w, h = r-x, b-y
    scale = min(1, SIZE / max(w, h))
    dims = (max(1, round(h*scale)), max(1, round(w*scale)))
    data = ds.read(indexes=bands, window=Window(x, y, w, h), out_shape=(3, *dims),
                   masked=True, resampling=Resampling.bilinear)
    if data.dtype == np.uint8:
        return np.moveaxis(data.filled(0), 0, 2), ~np.ma.getmaskarray(data).any(axis=0)
    rgb = np.moveaxis(data.astype('float32').filled(np.nan), 0, 2)
    valid = np.isfinite(rgb).all(axis=2)
    return _ensure_uint8_image(rgb), valid


def vectorize(mask, valid, bounds, core_slice=None):
    import cv2
    from affine import Affine
    x, y, r, b = bounds
    pixels = np.ascontiguousarray(mask & valid, dtype=bool)
    if core_slice is not None and not pixels[core_slice].any():
        return MultiPolygon()
    tr = Affine((r-x)/mask.shape[1], 0, x, 0, (b-y)/mask.shape[0], y)
    # 仅在原像素网格上裁切，缩放过的交互精修窗口沿用原仿射运算顺序。
    if tr.a == tr.e == 1:
        left, top, width, height = cv2.boundingRect(pixels.view('uint8'))
        if not width:
            return MultiPolygon()
        pixels = pixels[top:top+height, left:left+width]
        tr = tr * Affine.translation(left, top)
    parts = [shape(g) for g, _ in shapes(pixels.view('uint8'), mask=pixels, transform=tr)]
    return polygon(parts[0] if len(parts) == 1 else union_all(parts))


def crop_bounds(ds, points, rect, active=None):
    """为示例和 PVS 提示选取有限输出尺寸的局部上下文。"""
    coords = [(*(~ds.transform * (x, y)), label) for x, y, label in points]
    xy = [(x, y) for x, y, _ in coords]
    if any(not (0 <= x < ds.width and 0 <= y < ds.height) for x, y in xy):
        raise ValueError('点提示超出影像。')
    if rect:
        clipped = transform(box(*rect), ~ds.transform).intersection(box(0, 0, ds.width, ds.height))
        if clipped.area <= 0:
            raise ValueError('矩形与影像无有效交集。')
        l, t, r, b = clipped.bounds
        xy.extend([(l, t), (r, b)])
    xs, ys = zip(*xy)
    size = max(SIZE, math.ceil(1.4 * max(max(xs)-min(xs), max(ys)-min(ys))))
    x = max(0, min(ds.width-size, int((max(xs)+min(xs)-size)/2)))
    y = max(0, min(ds.height-size, int((max(ys)+min(ys)-size)/2)))
    w, h = min(ds.width, size), min(ds.height, size)
    bounds = x, y, x+w, y+h
    # 同一笔精修中，新增点仍落在当前区域时保持原图像特征与坐标系。
    if active:
        left, top, right, bottom = active
        # 框外点靠近裁剪边缘时也要给模型留出判别周边纹理的空间。
        margin = min(32, (right-left)*.05, (bottom-top)*.05) if rect else 0
        if (all((left == 0 or left+margin <= px) and (right == ds.width or px < right-margin)
                and (top == 0 or top+margin <= py) and (bottom == ds.height or py < bottom-margin)
                for px, py, _ in coords)
                and (not rect or (left <= l and top <= t and right >= r and bottom >= b))):
            bounds = active
            x, y, w, h = left, top, right-left, bottom-top
    norm = [((px-x)/w, (py-y)/h, label) for px, py, label in coords]
    normalized = [(l-x)/w, (t-y)/h, (r-x)/w, (b-y)/h] if rect else None
    return bounds, norm, normalized


def _box_pixels(array, rect):
    left, top, right, bottom = rect
    h, w = array.shape
    return array[int(top*h):math.ceil(bottom*h), int(left*w):math.ceil(right*w)]


def check_box(valid, normalized):
    if normalized and not _box_pixels(valid, normalized).any():
        raise ValueError('示例框内没有有效像素。')


def _clean_object_mask(mask, valid, points, anchor=None):
    """保留正点指定的连通面和原框主体。负点和无效像素所在的孔不填。"""
    import cv2
    h, w = valid.shape
    pixels = [(min(int(y*h), h-1), min(int(x*w), w-1), label) for x, y, label in points]
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        (mask & valid).astype('uint8'), connectivity=4)
    if count == 1:
        raise ValueError('没有可预览的对象。')
    keep = np.zeros(count, dtype=bool)
    for y, x, label in pixels:
        if label:
            keep[labels[y, x]] = True
    keep[0] = False
    if anchor:
        # 仅在框外补正点时，清理碎块不能把原框主体一起删掉。
        overlap = np.bincount(_box_pixels(labels, anchor).ravel(), minlength=count)
        if overlap[1:].any():
            keep[1 + overlap[1:].argmax()] = True
    if not keep.any():
        keep[1 + stats[1:, cv2.CC_STAT_AREA].argmax()] = True
    main = keep[labels]

    # 背景采用八邻域，和外边界连通的缺口不当成孔洞。
    _, holes, stats, _ = cv2.connectedComponentsWithStats((~main).astype('uint8'), connectivity=8)
    area = np.count_nonzero(main)
    fill = stats[:, cv2.CC_STAT_AREA] <= max(32, area * .02)
    fill[0] = False
    fill[holes[[0, -1], :]] = False
    fill[holes[:, [0, -1]]] = False
    fill[holes[~valid]] = False
    for y, x, label in pixels:
        if not label:
            fill[holes[y, x]] = False
    # 大量孔洞可能是目标自身的纹理，限制累计填补面积。
    if stats[fill, cv2.CC_STAT_AREA].sum() > area * .15:
        order = np.argsort(stats[:, cv2.CC_STAT_AREA])
        cumulative = np.cumsum(stats[order, cv2.CC_STAT_AREA] * fill[order])
        fill[order[cumulative > area * .15]] = False
    return main | fill[holes]


def _smooth_ring(ring):
    """按 Chaikin 方法切角，每端最多移动两个掩膜像素，避免长直边被大幅削短。"""
    coords = np.asarray(ring.coords)
    delta = np.diff(coords, axis=0)
    fraction = np.minimum(.25, 2 / np.maximum(np.linalg.norm(delta, axis=1), 1))
    offset = fraction[:, None] * delta
    return np.stack((coords[:-1] + offset, coords[1:] - offset), axis=1).reshape(-1, 2)


def _refined_object(mask, valid, points, bounds, anchor=None):
    """在局部掩膜坐标内简化、平滑并校验，最后映射回原影像像素。"""
    import cv2
    from affine import Affine
    h, w = valid.shape
    local = (0, 0, w, h)
    cleaned = _clean_object_mask(mask, valid, points, anchor)
    # 按目标大小抑制高频毛刺。窄长目标若损失过大或提示被改变，退回清理后的原掩膜。
    area = np.count_nonzero(cleaned)
    sigma = min(3., math.sqrt(area) / 100)
    if sigma >= .7:
        blurred = (cv2.GaussianBlur(cleaned.astype('float32'), (0, 0), sigma) >= .5) & valid
        if blurred.any() and all(blurred[int(y*h), int(x*w)] == bool(label) for x, y, label in points):
            smoothed_mask = _clean_object_mask(blurred, valid, points, anchor)
            if np.count_nonzero(smoothed_mask ^ cleaned) <= area * .08:
                cleaned = smoothed_mask
    original = vectorize(cleaned, valid, local)
    simplified = polygon(original.simplify(1.25, preserve_topology=True))
    smoothed = polygon(MultiPolygon([
        Polygon(_smooth_ring(part.exterior), [_smooth_ring(r) for r in part.interiors])
        for part in simplified.geoms]))
    prompts = [(Point(x*w, y*h), label) for x, y, label in points]
    footprint = None if valid.all() else vectorize(valid, valid, local)
    for candidate in (smoothed, simplified, original):
        if candidate is not original:
            if footprint is not None:
                candidate = polygon(candidate.intersection(footprint))
            if (get_num_coordinates(candidate) > 2000 or len(candidate.geoms) != len(original.geoms)
                    or not .85 * original.area <= candidate.area <= 1.15 * original.area):
                continue
        if candidate.is_empty or not candidate.is_valid:
            continue
        if any(candidate.covers(point) != bool(label) for point, label in prompts):
            continue
        x, y, right, bottom = bounds
        return transform(candidate, Affine((right-x)/w, 0, x, 0, (bottom-y)/h, y))
    raise ValueError('没有满足正负点的有效边界，请调整提示。')


def _predict_with_box(model, embeddings, valid, points, rect):
    """框外正点可扩展目标；负点参与预测和裁剪，但不扩大目标提示框。"""
    left, top, right, bottom = rect
    outside = [p for p in points if not (left <= p[0] <= right and top <= p[1] <= bottom)]
    if not outside:
        return model.refine(embeddings, valid.shape, points, rect)
    extra = [p for p in outside if p[2]]
    guide = expanded_box(rect, extra, (0, 0, 1, 1))
    try:
        mask, score = model.refine(embeddings, valid.shape, points, guide)
        if not extra or _box_pixels(mask & valid, rect).any():
            return mask, score
    except PromptMismatch:
        if not extra:
            if not any(p[2] for p in points):
                raise
            return model.refine(embeddings, valid.shape, points, None)

    # 一次预测无法同时覆盖原目标和分离的正点时，用同一份影像特征分两次预测。
    # 两次都传入全部负点，最终轮廓还要通过所有提示的几何校验。
    base = [p for p in points if p not in extra]
    negative = [p for p in points if not p[2]]
    main, score = model.refine(embeddings, valid.shape, base, rect)
    dx, dy = (right-left)*.1, (bottom-top)*.1
    local = [max(0, min(p[0] for p in extra)-dx), max(0, min(p[1] for p in extra)-dy),
             min(1, max(p[0] for p in extra)+dx), min(1, max(p[1] for p in extra)+dy)]
    addition, extra_score = model.refine(embeddings, valid.shape, extra + negative, local)
    return main | addition, min(score, extra_score)


def refine(ds, bands, model, points, rect, cache):
    if not rect and not any(p[2] for p in points):
        raise ValueError('请先框选或添加正点。')
    if cache.get('box') != rect or cache.get('anchor') != points[:1] and not rect:
        cache.clear()
    bounds, norm, normalized = crop_bounds(ds, points, rect, cache.get('bounds'))
    if bounds != cache.get('bounds'):
        cache.clear()
        rgb, valid = read_rgb(ds, bands, bounds)
        cache.update(bounds=bounds, box=rect, anchor=points[:1], valid=valid,
                     embeddings=model.encode_refine(rgb))
    valid = cache['valid']
    check_box(valid, normalized)
    if not valid.any() or any(not valid[int(py*valid.shape[0]), int(px*valid.shape[1])]
                              for px, py, label in norm if label):
        raise ValueError('提示落在无效影像区域。')
    if normalized:
        mask, score = _predict_with_box(model, cache['embeddings'], valid, norm, normalized)
    else:
        mask, score = model.refine(cache['embeddings'], valid.shape, norm, None)
    anchor = None
    if normalized and any(p[2] for p in norm):
        l, t, r, b = normalized
        if not any(label and l <= x <= r and t <= y <= b for x, y, label in norm):
            anchor = normalized
    geom = _refined_object(mask, valid, norm, bounds, anchor)
    return transform(geom, ds.transform), score


class Candidates:
    """像素空间的磁盘 RTree，仅比较同类、相邻读窗中实际重叠的面。"""

    def __init__(self, db):
        self.db = db
        db.executescript('''
            CREATE TABLE candidates(id INTEGER PRIMARY KEY, category, score, geom, x,y,r,b);
            CREATE VIRTUAL TABLE bounds USING rtree(id,x0,x1,y0,y1);
        ''')

    def insert(self, category, score, geom, window):
        l, t, r, b = geom.bounds
        matches = self.db.execute('''
            SELECT c.* FROM bounds s JOIN candidates c ON c.id=s.id
            WHERE s.x0<? AND s.x1>? AND s.y0<? AND s.y1>? AND c.category=?
            AND c.x<? AND c.r>? AND c.y<? AND c.b>?''',
            (r, l, b, t, category, window[2], window[0], window[3], window[1]))
        remove = []
        for key, _, old_score, wkb, *previous in matches:
            other = from_wkb(wkb)
            overlap = geom.intersection(other).area
            if overlap <= 0:
                continue
            merge = False
            if previous != list(window):
                common = box(*previous).intersection(box(*window))
                local_union = geom.intersection(common).area + other.intersection(common).area - overlap
                merge = (overlap >= 0.65*local_union
                         and not common.covers(geom) and not common.covers(other))
            # 双方均延伸出公共条带，且在条带内形状一致，才拼接跨界片段。
            if merge:
                geom = polygon(geom.union(other))
                score = max(score, old_score)
            elif overlap >= 0.5*(geom.area + other.area - overlap):
                if old_score >= score:
                    return
            else:
                continue
            remove.append((key,))
        for table in ('bounds', 'candidates'):
            self.db.executemany(f'DELETE FROM {table} WHERE id=?', remove)
        key = self.db.execute('INSERT INTO candidates VALUES(NULL,?,?,?,?,?,?,?)',
                              (category, score, geom.wkb, *window)).lastrowid
        l, t, r, b = geom.bounds
        self.db.execute('INSERT INTO bounds VALUES(?,?,?,?,?)', (key, l, r, t, b))

    def results(self, category, ds):
        for wkb, score in self.db.execute('SELECT geom,score FROM candidates WHERE category=?', (category,)):
            yield transform(from_wkb(wkb), ds.transform), score


def segment(ds, bands, model, targets, roi, threshold, candidates, check, progress):
    area = region(ds, roi)

    def examples(target):
        groups = {}
        for item in target['examples']:
            bounds, _, rect = crop_bounds(ds, [], item['box'])
            groups.setdefault(bounds, []).append((rect, item['positive']))
        # 同一源窗口的正反例联合编码，保留几何编码器的框间注意力。
        for bounds, items in groups.items():
            check()
            rgb, valid = read_rgb(ds, bands, bounds)
            boxes, labels = zip(*items)
            for rect in boxes:
                check_box(valid, rect)
            yield rgb, boxes, labels

    prompts = []
    for target in targets:
        check()
        progress(stage='编码提示', category=target['name'])
        prompts.append(model.prompts(target['text'], examples(target)))
    count = 0
    for n, total, core, bounds in windows(ds, area):
        check()
        progress(stage='识别', window=n, total=total, count=count)
        if not core.intersects(area):
            continue
        rgb, valid = read_rgb(ds, bands, bounds)
        # 识别读窗不超过 SIZE，与影像逐像元对齐。只检查核心区是否命中，
        # 构面仍包含 halo 中的完整轮廓，供相邻窗口拼接。
        x, y, right, bottom = map(int, core.bounds)
        core_slice = (slice(y-bounds[1], bottom-bounds[1]), slice(x-bounds[0], right-bounds[0]))
        if not valid[core_slice].any():
            continue
        features = model.encode(rgb)
        for index, prompt in enumerate(prompts):
            check()
            progress(stage='识别', window=n, total=total, category=targets[index]['name'], count=count)
            for mask, score in model.detect(features, prompt, valid.shape, threshold):
                check()
                geom = vectorize(mask, valid, bounds, core_slice)
                if geom.is_empty:
                    continue
                clipped = geom if roi['mode'] == 'full' else polygon(geom.intersection(area))
                if not clipped.is_empty:
                    candidates.insert(index, score, clipped, bounds)
                    count += 1
        del features
        candidates.db.commit()
    return total
