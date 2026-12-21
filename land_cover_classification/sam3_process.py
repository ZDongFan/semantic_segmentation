"""串行发送 SAM3 操作，按完整 UTF-8 行收集结果。"""
import json
import os
from pathlib import Path

from qgis.PyQt.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, pyqtSignal
from qgis.core import QgsMessageLog, Qgis

from . import sam_deps_check, sam3_deps_check


def _model_stamp():
    """跨影像复用前核对本地模型及统一运行环境是否仍为同一版本。"""
    paths = (sam3_deps_check.default_model_path(), sam3_deps_check.ASSETS / 'clip.gz',
             sam3_deps_check.ROOT / 'sam3_keys.json', Path(sam_deps_check.default_python_executable()))
    stamp = []
    try:
        for path in paths:
            info = path.stat()
            stamp.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
    except OSError:
        return None
    return tuple(stamp)


class Sam3Process(QObject):
    progress = pyqtSignal(dict)
    completed = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.process = None
        self.queue = []
        self.cancelled = False
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(self._kill)
        self.idle_project = self.stamp = None
        self.idle_timer = QTimer(self)
        self.idle_timer.setSingleShot(True)
        self.idle_timer.timeout.connect(self.close)

    def unbind(self, previous, following):
        """同一项目换景时立刻丢弃影像和提示，仅短暂保留模型。"""
        if not following or os.environ.get('LCC_KEEP_RUNNER', '1') == '0':
            self.close()
        elif self.idle_project == following:
            # 旧影像解绑、下一景绑定可能各触发一次工作区刷新。
            return
        elif (previous == following and self.process and not self.queue and not self.cancelled
              and self.stamp and self.process.state() == QProcess.Running):
            self.start([dict(op='clear_context')])
            self.idle_project = following
            self.idle_timer.start(300000)
        else:
            self.close()

    def start(self, commands):
        if self.idle_project is not None:
            self.idle_timer.stop()
            self.idle_project = None
            if not commands or commands[0]['op'] != 'set_image':
                self.close()
                raise ValueError('切换影像后需要重新登记 SAM3 影像。')
            if self.stamp != _model_stamp():
                self.close()
            elif self.queue == [dict(op='clear_context')]:
                # 快速连续切换时，新影像必须排在清理确认之后。
                self.queue.extend(commands)
                return
        if self.queue:
            raise RuntimeError('正在执行 SAM3 任务。')
        self.cancelled = False
        self.queue = list(commands)
        if self.process is None:
            self.stamp = _model_stamp()
            self.queue.insert(0, dict(op='init'))
            self.buffer = b''
            self.diagnostics = b''
            proc = self.process = QProcess(self)
            exe = sam_deps_check.default_python_executable()
            env = QProcessEnvironment()
            for key, value in sam_deps_check.runtime_environment(exe).items():
                env.insert(key, value)
            env.insert('PYTHONUTF8', '1')
            env.insert('PYTHONIOENCODING', 'utf-8:backslashreplace')
            env.insert('GDAL_FILENAME_IS_UTF8', 'YES')
            env.insert('CPL_DEBUG', 'OFF')
            proc.setProcessEnvironment(env)
            proc.readyReadStandardOutput.connect(self._read)
            proc.readyReadStandardError.connect(self._stderr)
            proc.finished.connect(self._finished)
            proc.errorOccurred.connect(self._error)
            proc.start(exe, ['-u', str(Path(__file__).with_name('sam3_worker.py'))])
        self._send(self.queue[0])

    def _send(self, command):
        self.process.write((json.dumps(command, ensure_ascii=False) + '\n').encode('utf8'))

    def _read(self, final=False):
        self.buffer += bytes(self.process.readAllStandardOutput())
        lines = self.buffer.split(b'\n')
        self.buffer = b'' if final else lines.pop()
        for line in lines:
            if not line.strip() or not self.queue:
                continue
            try:
                data = json.loads(line.decode('utf8'))
                if data['op'] == 'progress':
                    if not self.cancelled:
                        self.progress.emit(data)
                    continue
                if data['op'] != self.queue[0]['op']:
                    raise ValueError('SAM3 响应与当前命令不一致。')
                if (not data['ok'] and data['op'] == 'refine' and data.get('recoverable')
                        and not self.cancelled and not final):
                    # 无效提示可以撤销或补点，保留已加载的模型与影像。
                    self.queue.clear()
                    QgsMessageLog.logMessage(data['error'], 'SAM3', Qgis.Warning)
                    self.failed.emit(data['error'])
                    continue
                if self.cancelled or not data['ok']:
                    raise ValueError('已取消 SAM3 操作。' if self.cancelled else data['error'])
                self.queue.pop(0)
                if self.queue:
                    self._send(self.queue[0])
                elif data['op'] != 'clear_context':
                    self.completed.emit(data)
            except Exception as exc:
                QgsMessageLog.logMessage(line.decode('utf8', 'replace')[:65536], 'SAM3', Qgis.Warning)
                self.close()
                self.failed.emit(str(exc))

    def _stderr(self):
        self.diagnostics = (self.diagnostics + bytes(self.process.readAllStandardError()))[-65536:]

    def _finished(self, code, status):
        self._stderr()
        self._read(final=True)
        if not self.process:
            return
        pending = bool(self.queue)
        self.close()
        if pending:
            details = self.diagnostics.decode('utf8', 'replace')
            QgsMessageLog.logMessage(details, 'SAM3', Qgis.Warning)
            self.failed.emit('已取消 SAM3 操作。' if self.cancelled else
                             f'SAM3 进程退出（{code}）。{details[-300:]}')

    def _error(self, code):
        if code == QProcess.FailedToStart:
            self.close()
            self.failed.emit('无法启动 SAM3，请检查统一运行环境。')

    def cancel(self):
        if self.queue and not self.cancelled:
            self.cancelled = True
            self._send(dict(op='cancel'))
            self.timeout.start(5000)

    def _kill(self):
        if self.process and self.cancelled:
            self.process.kill()

    def close(self):
        self.timeout.stop()
        self.idle_timer.stop()
        self.idle_project = self.stamp = None
        self.queue = []
        proc, self.process = self.process, None
        if not proc:
            return
        proc.disconnect()
        if proc.state() != QProcess.NotRunning:
            proc.write(b'{"op":"quit"}\n')
            if not proc.waitForFinished(1500):
                proc.kill()
                proc.waitForFinished(2000)
        proc.deleteLater()
