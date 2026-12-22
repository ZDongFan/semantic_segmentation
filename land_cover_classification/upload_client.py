"""仅在上传弹窗内使用的异步认证、查树和成果推送客户端。"""

import json
import re
from pathlib import Path

from qgis.PyQt.QtCore import QByteArray, QFile, QIODevice, QObject, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtNetwork import (
    QHttpMultiPart, QHttpPart, QNetworkAccessManager, QNetworkReply, QNetworkRequest,
)

from . import upload_config as config


def valid_stage_id(value):
    """阶段编号按原始十进制文本发送，禁止经过浮点转换。"""
    return (isinstance(value, str) and re.fullmatch(r'[0-9]{1,19}', value) is not None
            and 0 < int(value) <= 2**63 - 1)


class UploadClient(QObject):
    """一个窗口只保留一个请求，关闭时销毁凭证和文件句柄。"""

    status = pyqtSignal(str)
    tree_ready = pyqtSignal(list)
    uploaded = pyqtSignal()
    failed = pyqtSignal(str)
    progress = pyqtSignal('qint64', 'qint64')

    def __init__(self, parent):
        super().__init__(parent)
        self.manager = QNetworkAccessManager(self)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)
        self.reply = self.file = None
        self.token = ''
        self.refreshed = False
        self.auth_message = ''

    def _request(self, path):
        request = QNetworkRequest(QUrl(config.BASE_URL + path))
        request.setAttribute(QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy)
        if path != config.LOGIN_PATH:
            request.setRawHeader(b'Authorization', b'Bearer ' + self.token.encode('utf-8'))
        return request

    def _watch(self, reply, path, timeout):
        self.reply = reply
        self.path = path
        reply.finished.connect(self._finished)
        self.timer.start(timeout)

    def login(self):
        if self.reply is not None:
            return
        self.token = ''
        if not config.LOGIN_SIGN:
            self.failed.emit('未配置上传签名。')
            return
        self.status.emit(self.auth_message or '正在获取访问凭证…')
        request = self._request(config.LOGIN_PATH)
        request.setHeader(QNetworkRequest.ContentTypeHeader, 'application/json')
        body = json.dumps({'sign': config.LOGIN_SIGN}).encode('utf-8')
        self._watch(self.manager.post(request, body), config.LOGIN_PATH, config.LOGIN_TIMEOUT_MS)

    def fetch_project_tree(self):
        if self.reply is not None:
            return
        if not self.token:
            self.login()
            return
        self.status.emit(self.auth_message or '正在获取项目阶段列表…')
        self._watch(self.manager.get(self._request(config.TREE_PATH)), config.TREE_PATH,
                    config.TREE_TIMEOUT_MS)

    def upload_landslide(self, stage_id, zip_path):
        if self.reply is not None:
            return
        if not self.token or not valid_stage_id(stage_id):
            self.failed.emit('请重新获取项目列表并选择有效阶段。')
            return
        multipart = QHttpMultiPart(QHttpMultiPart.FormDataType, self)
        source = QFile(str(zip_path), multipart)
        if not source.open(QIODevice.ReadOnly):
            multipart.deleteLater()
            self.failed.emit('无法打开上传压缩包。')
            return
        stage = QHttpPart()
        stage_header = b'form-data; name="stageId"'
        stage.setRawHeader(b'Content-Disposition', stage_header)
        stage.setBody(QByteArray(stage_id.encode('ascii')))
        multipart.append(stage)
        part = QHttpPart()
        filename = Path(zip_path).name
        file_header = 'form-data; name="file"; filename="{}"'.format(filename).encode('utf-8')
        part.setRawHeader(b'Content-Disposition', file_header)
        part.setRawHeader(b'Content-Type', b'application/zip')
        part.setBodyDevice(source)
        multipart.append(part)
        # 两个表单项各有一条起始分隔线，最后再加一条结束分隔线。
        separator = b'--' + bytes(multipart.boundary())
        overhead = (3 * len(separator) + len(b'\r\n\r\n--\r\n')
                    + 2 * len(b'Content-Disposition: \r\n\r\n\r\n')
                    + len(stage_header) + len(file_header) + len(stage_id)
                    + len(b'Content-Type: application/zip\r\n'))
        if source.size() + overhead > config.MAX_UPLOAD_BYTES:
            source.close()
            multipart.deleteLater()
            self.failed.emit('上传请求超过 512 MiB 限制。')
            return
        self.file = source
        reply = self.manager.post(self._request(config.UPLOAD_PATH), multipart)
        multipart.setParent(reply)
        reply.uploadProgress.connect(self.progress)
        self._watch(reply, config.UPLOAD_PATH, config.UPLOAD_TIMEOUT_MS)

    def _release(self):
        self.timer.stop()
        reply, self.reply = self.reply, None
        if reply is not None:
            if reply.isRunning():
                reply.abort()
            reply.deleteLater()
        if self.file is not None:
            self.file.close()
            self.file = None

    def cancel(self):
        self._release()
        self.token = ''

    def _timeout(self):
        sending = self.path == config.UPLOAD_PATH
        self._release()
        self.failed.emit('上传超时，接收状态未知，请先核对服务端记录。' if sending else '请求超时。')

    def _message(self, message):
        if not isinstance(message, str):
            return ''
        for secret in (config.LOGIN_SIGN, self.token):
            if secret:
                message = message.replace(secret, '***')
        return message.strip()

    def _finished(self):
        reply = self.sender()
        if reply is not self.reply:
            return
        path = self.path
        http = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute) or 0
        network_error = reply.error() != QNetworkReply.NoError
        raw = bytes(reply.readAll())
        self._release()
        self._handle_response(path, http, network_error, raw)

    def _handle_response(self, path, http, network_error, raw):
        """按接口解析原始响应，供本地回放联调结果，不记录请求或凭证。"""
        try:
            result = json.loads(raw)
        except (ValueError, RecursionError):
            result = None
        if not isinstance(result, dict):
            result = {}
        message = self._message(result.get('message'))
        code = result.get('code')
        if http == 401 or code == 401:
            self.token = ''
            if path != config.LOGIN_PATH and not self.refreshed:
                # 上传未获授权时重新查树，让用户重新确认，绝不自动重发文件。
                self.refreshed = True
                if path == config.UPLOAD_PATH:
                    self.auth_message = message or '凭证已失效，请重新选择阶段。'
                    self.failed.emit(self.auth_message)
                self.login()
                return
        if network_error or not 200 <= http < 300 or code != 200:
            fallback = '接口请求失败（HTTP {}）。'.format(http) if http else '网络连接失败。'
            if path == config.UPLOAD_PATH and (not http or not result):
                fallback = '未取得上传回执，请先核对服务端记录。'
            self.failed.emit(message or fallback)
            return
        data = result.get('data')
        if path == config.LOGIN_PATH and isinstance(data, dict):
            token = data.get('token')
            if isinstance(token, str) and token and token.isascii() and token.isprintable() and not token.isspace():
                self.token = token.strip()
                self.fetch_project_tree()
                return
        elif path == config.TREE_PATH and isinstance(data, list):
            self.refreshed = False
            self.tree_ready.emit(data)
            return
        elif path == config.UPLOAD_PATH:
            # 文档为单个对象，测试网关返回数组。所有记录均被受理才提示成功。
            records = data if isinstance(data, list) else [data]
            if not records or not all(isinstance(item, dict) and item.get('status') == 'RECEIVED'
                                      for item in records):
                self.failed.emit(message or '未确认上传受理状态，请先核对服务端记录。')
                return
            self.token = ''
            self.uploaded.emit()
            return
        self.failed.emit(message or '接口未返回有效数据。')
