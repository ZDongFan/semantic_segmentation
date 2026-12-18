"""SAM3 点选、拖框、范围绘制与预览，图形项均不写入图层。"""
from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import (QgsCoordinateTransform, QgsGeometry, QgsPointXY, QgsProject,
                       QgsRectangle, QgsWkbTypes)
from qgis.gui import QgsMapTool, QgsRubberBand

from .ai_segment_tool import style_prompt_band
from .inference_roi_tool import InferenceRoiMapTool


def bounds(geometry):
    rect = geometry if isinstance(geometry, QgsRectangle) else geometry.boundingBox()
    return [rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()]


def remove_band(band):
    if band is not None and not sip.isdeleted(band) and band.scene():
        band.scene().removeItem(band)


class PromptTool(QgsMapTool):
    def __init__(self, canvas, mode, capture, stop):
        super().__init__(canvas)
        self.mode, self.capture, self.stop = mode, capture, stop
        self.anchor = self.band = None
        self.setCursor(Qt.CrossCursor)

    def canvasPressEvent(self, event):
        if self.mode not in ('point', 'pick') and event.button() == Qt.LeftButton:
            self.anchor = self.toMapCoordinates(event.pos())

    def canvasMoveEvent(self, event):
        if self.anchor is None:
            return
        if self.band is None:
            self.band = QgsRubberBand(self.canvas(), QgsWkbTypes.PolygonGeometry)
            self.band.setColor(QColor(220, 45, 45, 150) if self.mode == 'negative'
                               else QColor(0, 190, 110, 150))
        self.band.setToGeometry(QgsGeometry.fromRect(QgsRectangle(
            self.anchor, self.toMapCoordinates(event.pos()))), self.canvas().mapSettings().destinationCrs())

    def canvasReleaseEvent(self, event):
        point = self.toMapCoordinates(event.pos())
        if self.mode == 'pick' and event.button() == Qt.LeftButton:
            self.capture('pick', QgsGeometry.fromPointXY(point), True)
        elif self.mode == 'point' and event.button() in (Qt.LeftButton, Qt.RightButton):
            self.capture('point', QgsGeometry.fromPointXY(point), event.button() == Qt.LeftButton)
        elif self.anchor is not None:
            geometry = QgsGeometry.fromRect(QgsRectangle(self.anchor, point))
            self.deactivate_drag()
            if geometry.area() > 0:
                self.capture(self.mode, geometry, self.mode != 'negative')

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.stop()
        elif event.key() == Qt.Key_Delete and self.mode in ('pick', 'point', 'box'):
            event.accept()
            if not event.isAutoRepeat():
                self.capture('delete', None, False)

    def deactivate_drag(self):
        remove_band(self.band)
        self.band = self.anchor = None

    def deactivate(self):
        self.deactivate_drag()
        super().deactivate()

    def dispose(self):
        self.deactivate_drag()
        if self.canvas().mapTool() is self:
            self.canvas().unsetMapTool(self)


class Overlays:
    def __init__(self, canvas):
        self.canvas = canvas
        self.tool = self.previous = None
        self.bands = []

    def start(self, mode, capture):
        self.stop()
        self.previous = self.canvas.mapTool()
        if mode == 'roi':
            self.tool = InferenceRoiMapTool(self.canvas, lambda g: capture(mode, g, True), self.stop)
        else:
            self.tool = PromptTool(self.canvas, mode, capture, self.stop)
        self.canvas.setMapTool(self.tool)

    def stop(self):
        tool, previous = self.tool, self.previous
        self.tool = self.previous = None
        if tool and not sip.isdeleted(tool):
            active = self.canvas.mapTool() is tool
            tool.dispose()
            if active and previous and not sip.isdeleted(previous):
                self.canvas.setMapTool(previous)

    def clear(self):
        for band in self.bands:
            remove_band(band)
        self.bands.clear()

    def image_geometry(self, geometry, crs):
        dst = self.canvas.mapSettings().destinationCrs()
        result = QgsGeometry(geometry)
        if dst != crs:
            result.transform(QgsCoordinateTransform(dst, crs, QgsProject.instance()))
        return result

    def show_points(self, points, crs):
        for positive in (True, False):
            group = [QgsPointXY(x, y) for x, y, label in points if bool(label) == positive]
            if group:
                band = QgsRubberBand(self.canvas, QgsWkbTypes.PointGeometry)
                self.bands.append(band)
                style_prompt_band(band, positive)
                band.setToGeometry(QgsGeometry.fromMultiPointXY(group), crs)

    def show(self, value, crs, color, alpha=40):
        if isinstance(value, list):
            value = QgsGeometry.fromRect(QgsRectangle(*value))
        band = QgsRubberBand(self.canvas, value.type())
        self.bands.append(band)
        band.setColor(QColor(color))
        band.setWidth(2)
        if alpha == 0:
            band.setLineStyle(Qt.DashLine)
        fill = QColor(color)
        fill.setAlpha(alpha)
        band.setFillColor(fill)
        band.setToGeometry(value, crs)
