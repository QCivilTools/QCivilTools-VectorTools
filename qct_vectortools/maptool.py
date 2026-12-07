"""
maptool.py

Custom QgsMapTool subclasses for drawing crop / hide zones live on
the map canvas — a box (click-drag rectangle) or a polygon
(click-to-add-vertex, double-click or Enter to finish, Escape to
cancel) — plus a small manager that keeps the finished zones shown
as persistent overlays while the dialog is open. Crop zones are
drawn as solid red; hide zones as dashed red, so both read as "red
zone overlays" (matching the QCT Raster Tools crop/hide convention)
while staying visually distinguishable from each other.
"""
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor
from qgis.core import QgsGeometry, QgsPointXY, QgsWkbTypes
from qgis.gui import QgsMapTool, QgsRubberBand

ZONE_COLOR = QColor(220, 0, 0)


class ZoneDrawMapTool(QgsMapTool):
    """Draws one zone (box or polygon) on the canvas and emits its
    geometry, in the canvas's own (project) CRS, when finished."""

    zoneFinished = pyqtSignal(QgsGeometry)
    zoneCancelled = pyqtSignal()

    def __init__(self, canvas, shape="box"):
        super().__init__(canvas)
        if shape not in ("box", "polygon"):
            raise ValueError("shape must be 'box' or 'polygon'")
        self.shape = shape
        self.setCursor(Qt.CursorShape.CrossCursor)

        self._band = QgsRubberBand(canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        self._band.setColor(ZONE_COLOR)
        self._band.setFillColor(QColor(220, 0, 0, 50))
        self._band.setWidth(2)

        self._drag_origin = None
        self._polygon_points = []

    def canvasPressEvent(self, event):
        point = self.toMapCoordinates(event.pos())
        if self.shape == "box":
            self._drag_origin = point
            self._update_box(point, point)
        else:
            if event.button() == Qt.MouseButton.RightButton:
                self._finish_polygon()
                return
            self._polygon_points.append(QgsPointXY(point))
            self._update_polygon(preview_point=point)

    def canvasMoveEvent(self, event):
        point = self.toMapCoordinates(event.pos())
        if self.shape == "box" and self._drag_origin is not None:
            self._update_box(self._drag_origin, point)
        elif self.shape == "polygon" and self._polygon_points:
            self._update_polygon(preview_point=point)

    def canvasReleaseEvent(self, event):
        if self.shape == "box" and self._drag_origin is not None:
            point = self.toMapCoordinates(event.pos())
            origin = self._drag_origin
            self._drag_origin = None
            if origin.distance(point) < 1e-9:
                # A click with no drag isn't a usable box; keep waiting.
                self._band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
                return
            geometry = self._box_geometry(origin, point)
            self._reset()
            self.zoneFinished.emit(geometry)

    def canvasDoubleClickEvent(self, event):
        if self.shape == "polygon":
            self._finish_polygon()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._reset()
            self.zoneCancelled.emit()
        elif self.shape == "polygon" and event.key() in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
        ):
            self._finish_polygon()

    def deactivate(self):
        self._reset()
        super().deactivate()

    # -- internal helpers ---------------------------------------------

    def _box_geometry(self, corner_a, corner_b):
        points = [
            QgsPointXY(corner_a.x(), corner_a.y()),
            QgsPointXY(corner_b.x(), corner_a.y()),
            QgsPointXY(corner_b.x(), corner_b.y()),
            QgsPointXY(corner_a.x(), corner_b.y()),
            QgsPointXY(corner_a.x(), corner_a.y()),
        ]
        return QgsGeometry.fromPolygonXY([points])

    def _update_box(self, corner_a, corner_b):
        geometry = self._box_geometry(corner_a, corner_b)
        self._band.setToGeometry(geometry, None)

    def _update_polygon(self, preview_point=None):
        points = list(self._polygon_points)
        if preview_point is not None:
            points = points + [QgsPointXY(preview_point)]
        if len(points) < 2:
            return
        closed = points + [points[0]]
        geometry = QgsGeometry.fromPolygonXY([closed])
        self._band.setToGeometry(geometry, None)

    def _finish_polygon(self):
        if len(self._polygon_points) < 3:
            self._reset()
            self.zoneCancelled.emit()
            return
        closed = self._polygon_points + [self._polygon_points[0]]
        geometry = QgsGeometry.fromPolygonXY([closed])
        self._reset()
        self.zoneFinished.emit(geometry)

    def _reset(self):
        self._drag_origin = None
        self._polygon_points = []
        self._band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)


class ZoneOverlayManager:
    """Keeps one persistent red QgsRubberBand per finished zone on the
    canvas, so the full set of crop/hide zones stays visible while the
    dialog is open. Solid outline = crop zone, dashed outline = hide
    zone; both filled translucent red."""

    def __init__(self, canvas):
        self._canvas = canvas
        self._bands = {}  # zone_id -> QgsRubberBand

    def add_zone(self, zone_id, geometry, kind):
        band = QgsRubberBand(self._canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        band.setColor(ZONE_COLOR)
        band.setFillColor(QColor(220, 0, 0, 40))
        band.setWidth(2)
        if kind == "hide":
            band.setLineStyle(Qt.PenStyle.DashLine)
        band.setToGeometry(geometry, None)
        self._bands[zone_id] = band

    def remove_zone(self, zone_id):
        band = self._bands.pop(zone_id, None)
        if band is not None:
            self._canvas.scene().removeItem(band)

    def clear(self):
        for zone_id in list(self._bands):
            self.remove_zone(zone_id)
