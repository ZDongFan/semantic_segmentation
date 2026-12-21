"""SAM3 独立子进程。主线程读命令，单一工作线程串行访问模型。"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from queue import Queue
from threading import Event, Thread
import time
import traceback

from sam3_common import validate_targets
from sam3_deps_check import ASSETS, check_assets, require_model


def emit(**data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


class Worker:
    def __init__(self):
        self.cancel = Event()
        self.model = self.image = self.preview = None
        self.refine_cache = {}
        self.targets = []

    def check(self):
        if self.cancel.is_set():
            raise InterruptedError('已取消本次 SAM3 操作。')

    def run(self, request):
        self.start = time.monotonic()
        op = request['op']
        try:
            result = self.execute(op, request)
            self.check()
            emit(op=op, ok=True, elapsed=time.monotonic()-self.start, **result)
        except Exception as exc:
            message = str(exc)
            if isinstance(exc, ImportError):
                message = f'SAM3 依赖加载失败，请检查插件安装日志。{exc}'
            elif 'out of memory' in message.lower():
                message = 'SAM3 显存或内存不足，请释放资源后重试。'
            emit(op=op, ok=False, cancelled=self.cancel.is_set(), error=message,
                 recoverable=op == 'refine' and isinstance(exc, ValueError),
                 details=traceback.format_exc(), elapsed=time.monotonic()-self.start)

    def stats(self):
        import torch
        return dict(device=self.model.device, elapsed=time.monotonic()-self.start,
                    peak_bytes=torch.cuda.max_memory_allocated() if self.model.device == 'cuda' else 0)

    def progress(self, **values):
        emit(op='progress', elapsed=time.monotonic()-self.start, **values)

    def execute(self, op, req):
        if op in ('init', 'set_image', 'clear_context', 'segment'):
            self.refine_cache.clear()
        if op == 'clear_context':
            self.image = self.preview = self.path = self.bands = None
            self.targets = []
            return {}
        if op == 'init':
            self.progress(stage='加载 SAM3 权重')
            weights = require_model()
            check_assets()
            import transformers
            if transformers.__version__ != '5.5.0':
                raise ImportError('当前 SAM3 接口要求 transformers 5.5.0。')
            from sam3_model import Model
            self.model = Model(weights, ASSETS, req.get('device'))
            return dict(stats=self.stats())
        if op == 'set_prompts':
            validate_targets(req['targets'])
            self.targets = req['targets']
            return {}
        import rasterio
        from sam_worker import _resolve_rgb_bands
        import sam3_stream as stream
        import sam3_batch
        if op == 'set_image':
            with rasterio.open(req['path']) as ds:
                grid = req['image']['grid']
                if (not ds.crs or ds.crs != rasterio.crs.CRS.from_user_input(grid['crs'])
                        or (ds.width, ds.height) != (grid['width'], grid['height'])
                        or not ds.transform.almost_equals(rasterio.Affine.from_gdal(*grid['transform']))):
                    raise ValueError('影像网格或 CRS 与项目登记信息不一致。')
                self.bands = _resolve_rgb_bands(ds, req.get('bands'))
                self.path, self.image = req['path'], req['image']
                self.preview, self.targets = None, []
            return {}
        if not self.image:
            raise ValueError('尚未登记影像。')
        with rasterio.open(self.path) as ds:
            if self.model.device == 'cuda' and op in ('refine', 'segment'):
                import torch
                torch.cuda.reset_peak_memory_stats()
            if op == 'refine':
                self.preview = None
                self.progress(stage='预测单对象')
                self.preview = stream.refine(ds, self.bands, self.model, req['points'],
                                             req.get('box'), self.refine_cache)
                Path(req['preview']).write_bytes(self.preview[0].wkb)
                return dict(score=self.preview[1], stats=self.stats())
            directory = Path(req['directory'])
            config = dict(req['config'], bands=self.bands)
            if op == 'confirm' and self.preview:
                count = sam3_batch.build(directory, self.image, ds.crs.to_wkt(), config,
                                         self.stats(), self.check, preview=self.preview)
                return dict(count=count, stats=self.stats())
            if op != 'segment':
                raise ValueError('命令无效或预览已失效。')
            validate_targets(self.targets)
            if not 0.05 <= config['threshold'] <= 0.95:
                raise ValueError('阈值超出范围。')
            self.preview = None
            with closing(sqlite3.connect(directory.parent / 'work.sqlite')) as db:
                candidates = stream.Candidates(db)
                total = stream.segment(ds, self.bands, self.model, self.targets, config['roi'],
                                       config['threshold'], candidates, self.check, self.progress)
                self.progress(stage='保存并验证批次')
                stats = dict(self.stats(), windows=total)
                count = sam3_batch.build(directory, self.image, ds.crs.to_wkt(),
                                         dict(config, targets=self.targets), stats, self.check,
                                         candidates=candidates, ds=ds)
                return dict(count=count, stats=dict(self.stats(), windows=total))


def _lines():
    """Windows 阻塞管道读会妨碍原生模块初始化，仅读取已到达的字节。"""
    if os.name != 'nt':
        yield from sys.stdin.buffer
        return
    import ctypes
    import msvcrt
    fd = sys.stdin.fileno()
    msvcrt.setmode(fd, os.O_BINARY)
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    count = ctypes.c_uint32()
    buf = b''
    while ctypes.windll.kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(count), None):
        if not count.value:
            time.sleep(0.03)
            continue
        buf += os.read(fd, min(count.value, 65536))
        while b'\n' in buf:
            line, buf = buf.split(b'\n', 1)
            yield line


def main():
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['HF_HUB_DISABLE_TELEMETRY'] = '1'
    sys.stdout.reconfigure(encoding='utf8', errors='backslashreplace')
    worker = Worker()
    commands = Queue()

    def receive():
        try:
            for line in _lines():
                try:
                    req = json.loads(line)
                    if req['op'] == 'quit':
                        break
                    if req['op'] == 'cancel':
                        worker.cancel.set()
                    else:
                        commands.put(req)
                except Exception as exc:
                    emit(ok=False, op='protocol', error=str(exc))
        finally:
            worker.cancel.set()
            commands.put(None)

    Thread(target=receive, daemon=True).start()
    while (req := commands.get()) is not None:
        worker.run(req)
        worker.cancel.clear()


if __name__ == '__main__':
    main()
