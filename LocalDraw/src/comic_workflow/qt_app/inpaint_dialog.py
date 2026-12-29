"""Independent Mask Editor & Masked Inpainting Studio Dialog + Before/After Slider Compare."""

from __future__ import annotations

import copy
import io
import math
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageChops
from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QImage,
    QRadialGradient,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsEllipseItem,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import inpaint as inp_mod
from .icons import studio_icon
from .theme import current_theme, tokens
from .widgets import DecimalSpinBox, lora_display_name, run_async

if TYPE_CHECKING:
    from ..app_core import StudioApp


_MASK_RED = QColor(224, 52, 48, 255)


class _MaskCanvasView(QGraphicsView):
    """Exact original-resolution mask painter with zoom, pan, double-click fit, hardness & undo/redo."""

    mask_changed = Signal()
    zoom_changed = Signal(float)
    smart_box_drawn = Signal(float, float, float, float, bool)
    smart_stroke_drawn = Signal(object, bool)

    MAX_UNDO = 40

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._base_item = QGraphicsPixmapItem()
        self._base_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._overlay_item = QGraphicsPixmapItem()
        self._overlay_item.setTransformationMode(Qt.TransformationMode.FastTransformation)
        self._overlay_item.setZValue(1)
        self._cursor_item = QGraphicsEllipseItem()
        self._cursor_item.setZValue(2)
        pen = QPen(QColor(255, 255, 255, 230), 1.5)
        pen.setCosmetic(True)
        self._cursor_item.setPen(pen)
        self._cursor_item.setBrush(QBrush(Qt.BrushStyle.NoBrush))
        self._cursor_item.setVisible(False)

        self._box_item = QGraphicsRectItem()
        self._box_item.setZValue(3)
        box_pen = QPen(QColor(110, 235, 255, 240), 2.0, Qt.PenStyle.DashLine)
        box_pen.setCosmetic(True)
        self._box_item.setPen(box_pen)
        self._box_item.setBrush(QBrush(QColor(110, 235, 255, 42)))
        self._box_item.setVisible(False)

        self._stroke_item = QGraphicsPathItem()
        self._stroke_item.setZValue(3)
        stroke_pen = QPen(QColor(110, 235, 255, 235), 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        stroke_pen.setCosmetic(True)
        self._stroke_item.setPen(stroke_pen)
        self._stroke_item.setVisible(False)

        self._scene.addItem(self._base_item)
        self._scene.addItem(self._overlay_item)
        self._scene.addItem(self._cursor_item)
        self._scene.addItem(self._box_item)
        self._scene.addItem(self._stroke_item)

        self._img_w = 0
        self._img_h = 0
        self._mask_rgba = QImage()
        self._undo_stack: list[QImage] = []
        self._redo_stack: list[QImage] = []

        self._tool = "brush"  # "brush" | "smart_brush" | "box" | "eraser" | "pan"
        self._smart_box_enabled = True
        self._brush_size = 48
        self._brush_hardness = 80  # 0..100
        self._mask_visible = True
        self._mask_opacity = 0.52
        self._overlay_item.setOpacity(self._mask_opacity)

        self._painting = False
        self._boxing = False
        self._smart_stroking = False
        self._box_start: QPointF | None = None
        self._box_subtract = False
        self._smart_points: list[tuple[float, float]] = []
        self._smart_path = QPainterPath()
        self._smart_subtract = False
        self._panning = False
        self._space_held = False
        self._last_scene_pos: QPointF | None = None
        self._pan_start_pos: QPointF | None = None
        self._stroke_snapshot: QImage | None = None
        self._last_stroke_from_press = False
        self._zoom = 1.0
        self._fit_mode = True

        self._zoom_badge = QLabel(self.viewport())
        self._zoom_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._zoom_badge.setStyleSheet("color:white; background:rgba(20,24,26,195); border-radius:6px; padding:3px 8px;")
        self._zoom_badge.move(12, 12)
        self._zoom_badge.hide()
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setSingleShot(True)
        self._zoom_timer.timeout.connect(self._zoom_badge.hide)

        self.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.SmartViewportUpdate)
        self.setMouseTracking(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("background-color: #1c1d1b;")

    def load_image(self, path: Path, *, reset_mask: bool = True) -> tuple[int, int]:
        img = QImage(str(path))
        if img.isNull():
            raise ValueError("无法加载图片：" + str(path))
        pm = QPixmap.fromImage(img)
        self._img_w, self._img_h = pm.width(), pm.height()
        self._base_item.setPixmap(pm)
        self._scene.setSceneRect(QRectF(0, 0, self._img_w, self._img_h))
        if reset_mask or self._mask_rgba.size() != pm.size():
            self._mask_rgba = QImage(self._img_w, self._img_h, QImage.Format.Format_ARGB32_Premultiplied)
            self._mask_rgba.fill(QColor(0, 0, 0, 0))
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._sync_overlay()
        self._fit_mode = True
        self.fit_view()
        self.mask_changed.emit()
        return (self._img_w, self._img_h)

    def image_size(self) -> tuple[int, int]:
        return (self._img_w, self._img_h)

    def set_tool(self, tool: str) -> None:
        self._tool = tool if tool in ("brush", "smart_brush", "box", "eraser", "pan") else "brush"
        if self._tool == "pan":
            self._cursor_item.setVisible(False)
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            if self._tool not in ("brush", "eraser"):
                self._cursor_item.setVisible(False)
            self.setCursor(Qt.CursorShape.CrossCursor)

    def set_smart_box_enabled(self, enabled: bool) -> None:
        self._smart_box_enabled = bool(enabled)

    def fill_rect(self, x0: float, y0: float, x1: float, y1: float, *, subtract: bool = False) -> None:
        """Directly fill or erase an axis-aligned rectangle in exact original image coordinates."""
        if self._mask_rgba.isNull() or self._img_w <= 0:
            return
        rx0 = max(0.0, min(float(self._img_w), min(x0, x1)))
        ry0 = max(0.0, min(float(self._img_h), min(y0, y1)))
        rx1 = max(0.0, min(float(self._img_w), max(x0, x1)))
        ry1 = max(0.0, min(float(self._img_h), max(y0, y1)))
        if rx1 - rx0 < 2.0 or ry1 - ry0 < 2.0:
            return
        self._push_undo(self._mask_rgba.copy())
        painter = QPainter(self._mask_rgba)
        painter.setPen(Qt.PenStyle.NoPen)
        if subtract:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
            painter.setBrush(QBrush(QColor(0, 0, 0, 255)))
        else:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            painter.setBrush(QBrush(_MASK_RED))
        painter.drawRect(QRectF(rx0, ry0, rx1 - rx0, ry1 - ry0))
        painter.end()
        self._sync_overlay()
        self.mask_changed.emit()

    def apply_external_mask_bytes(self, mask_png_bytes: bytes, *, mode: str = "add") -> bool:
        """Merge an external grayscale PNG mask (e.g. from SAM 2.1 / YOLO) onto the canvas with Undo."""
        if not mask_png_bytes or self._mask_rgba.isNull() or self._img_w <= 0:
            return False
        with Image.open(io.BytesIO(mask_png_bytes)) as incoming:
            new_l = incoming.convert("L")
            if new_l.size != (self._img_w, self._img_h):
                new_l = new_l.resize((self._img_w, self._img_h), Image.Resampling.NEAREST)
        if new_l.getbbox() is None:
            return False
        before = self._mask_rgba.copy()
        cur_l = self._extract_mask_pil()
        if mode == "replace":
            merged = new_l
        elif mode == "subtract":
            merged = ImageChops.darker(cur_l, ImageChops.invert(new_l))
        else:
            merged = ImageChops.lighter(cur_l, new_l)
        self._push_undo(before)
        self._load_mask_pil(merged)
        self._sync_overlay()
        self.mask_changed.emit()
        return True

    def set_brush_size(self, px: int) -> None:
        self._brush_size = max(4, min(300, int(px)))
        if self._cursor_item.isVisible():
            c = self._cursor_item.rect().center()
            r = self._brush_size / 2.0
            self._cursor_item.setRect(c.x() - r, c.y() - r, self._brush_size, self._brush_size)

    def set_brush_hardness(self, pct: int) -> None:
        self._brush_hardness = max(0, min(100, int(pct)))

    def set_mask_visible(self, visible: bool) -> None:
        self._mask_visible = bool(visible)
        self._overlay_item.setVisible(self._mask_visible)

    def set_mask_opacity(self, opacity: float) -> None:
        self._mask_opacity = max(0.05, min(0.95, float(opacity)))
        self._overlay_item.setOpacity(self._mask_opacity)

    def _sync_overlay(self) -> None:
        self._overlay_item.setPixmap(QPixmap.fromImage(self._mask_rgba))
        self._overlay_item.setVisible(self._mask_visible)

    def _push_undo(self, snapshot: QImage) -> None:
        self._undo_stack.append(snapshot)
        if len(self._undo_stack) > self.MAX_UNDO:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    def undo(self) -> None:
        if not self._undo_stack:
            return
        self._redo_stack.append(self._mask_rgba.copy())
        self._mask_rgba = self._undo_stack.pop()
        self._sync_overlay()
        self.mask_changed.emit()

    def redo(self) -> None:
        if not self._redo_stack:
            return
        self._undo_stack.append(self._mask_rgba.copy())
        self._mask_rgba = self._redo_stack.pop()
        self._sync_overlay()
        self.mask_changed.emit()

    def clear_mask(self) -> None:
        if self._mask_rgba.isNull():
            return
        self._push_undo(self._mask_rgba.copy())
        self._mask_rgba.fill(QColor(0, 0, 0, 0))
        self._sync_overlay()
        self.mask_changed.emit()

    def invert_mask(self) -> None:
        if self._mask_rgba.isNull() or self._img_w <= 0:
            return
        self._push_undo(self._mask_rgba.copy())
        alpha_l = self._extract_mask_pil()
        inv_l = Image.eval(alpha_l, lambda v: 255 - v)
        self._load_mask_pil(inv_l)
        self._sync_overlay()
        self.mask_changed.emit()

    def _extract_mask_pil(self) -> Image.Image:
        if self._mask_rgba.isNull() or self._img_w <= 0:
            return Image.new("L", (max(1, self._img_w), max(1, self._img_h)), 0)
        rgba_img = self._mask_rgba.convertToFormat(QImage.Format.Format_RGBA8888)
        raw = bytes(rgba_img.constBits())
        pil_rgba = Image.frombytes("RGBA", (self._img_w, self._img_h), raw, "raw", "RGBA", rgba_img.bytesPerLine(), 1)
        return pil_rgba.getchannel("A")

    def _load_mask_pil(self, mask_l: Image.Image) -> None:
        m = mask_l.convert("L")
        if m.size != (self._img_w, self._img_h):
            m = m.resize((self._img_w, self._img_h), Image.Resampling.NEAREST)
        r = Image.new("L", m.size, _MASK_RED.red())
        g = Image.new("L", m.size, _MASK_RED.green())
        b = Image.new("L", m.size, _MASK_RED.blue())
        rgba_bytes = Image.merge("RGBA", (r, g, b, m)).tobytes("raw", "RGBA")
        qimg = QImage(rgba_bytes, self._img_w, self._img_h, self._img_w * 4, QImage.Format.Format_RGBA8888)
        self._mask_rgba = qimg.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)

    def has_mask(self) -> bool:
        if self._mask_rgba.isNull() or self._img_w <= 0:
            return False
        return self._extract_mask_pil().getbbox() is not None

    def export_mask_png_bytes(self) -> bytes:
        mask_l = self._extract_mask_pil()
        buf = io.BytesIO()
        mask_l.save(buf, format="PNG")
        return buf.getvalue()

    def paint_dab_at_scene(self, scene_pt: QPointF, *, tool: str | None = None) -> None:
        """Paint a single brush/eraser dab at exact original image pixel coordinates."""
        if self._mask_rgba.isNull():
            return
        active = tool or self._tool
        if active not in ("brush", "eraser"):
            return
        r = self._brush_size / 2.0
        cx, cy = scene_pt.x(), scene_pt.y()
        painter = QPainter(self._mask_rgba)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        if active == "eraser":
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
            inner = QColor(0, 0, 0, 255)
            outer = QColor(0, 0, 0, 0)
        else:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            inner = QColor(_MASK_RED.red(), _MASK_RED.green(), _MASK_RED.blue(), 255)
            outer = QColor(_MASK_RED.red(), _MASK_RED.green(), _MASK_RED.blue(), 0)

        if self._brush_hardness >= 99:
            painter.setBrush(QBrush(inner))
        else:
            grad = QRadialGradient(cx, cy, max(1.0, r))
            hard_stop = max(0.0, min(0.96, (self._brush_hardness / 100.0) * 0.94))
            grad.setColorAt(0.0, inner)
            if hard_stop > 0.0:
                grad.setColorAt(hard_stop, inner)
            grad.setColorAt(1.0, outer)
            painter.setBrush(QBrush(grad))
        painter.drawEllipse(QPointF(cx, cy), r, r)
        painter.end()

    def _paint_segment(self, p0: QPointF, p1: QPointF) -> None:
        dx = p1.x() - p0.x()
        dy = p1.y() - p0.y()
        dist = math.hypot(dx, dy)
        step = max(1.0, self._brush_size * 0.16)
        n = max(1, int(math.ceil(dist / step)))
        for k in range(1, n + 1):
            t = k / n
            self.paint_dab_at_scene(QPointF(p0.x() + dx * t, p0.y() + dy * t))
        self._sync_overlay()

    def fit_view(self) -> None:
        if self._img_w <= 0:
            return
        self.resetTransform()
        self.fitInView(self._base_item, Qt.AspectRatioMode.KeepAspectRatio)
        self._zoom = self.transform().m11()
        self._fit_mode = True
        self.zoom_changed.emit(self._zoom)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._fit_mode and self._img_w > 0:
            self.fit_view()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.pixelDelta().y() or event.angleDelta().y()
        if self._img_w <= 0 or not delta:
            event.ignore()
            return
        event.accept()
        factor = 1.15 ** max(-10, min(10, delta / 120.0))
        new_zoom = max(0.15, min(16.0, self._zoom * factor))
        applied = new_zoom / max(1e-6, self._zoom)
        self.scale(applied, applied)
        self._zoom = new_zoom
        self._fit_mode = False
        self._zoom_badge.setText(f"×{self._zoom:.2f}")
        self._zoom_badge.adjustSize()
        self._zoom_badge.show()
        self._zoom_timer.start(700)
        self.zoom_changed.emit(self._zoom)

    def _update_cursor_circle(self, scene_pt: QPointF) -> None:
        if self._tool in ("brush", "eraser") and not self._space_held and not self._panning and self._img_w > 0:
            r = self._brush_size / 2.0
            self._cursor_item.setRect(scene_pt.x() - r, scene_pt.y() - r, self._brush_size, self._brush_size)
            self._cursor_item.setVisible(True)
        else:
            self._cursor_item.setVisible(False)

    def leaveEvent(self, event) -> None:
        self._cursor_item.setVisible(False)
        super().leaveEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_held = True
            self._cursor_item.setVisible(False)
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self._space_held = False
            if not self._panning:
                self.set_tool(self._tool)
            event.accept()
            return
        super().keyReleaseEvent(event)

    def mousePressEvent(self, event) -> None:
        if self._img_w <= 0:
            super().mousePressEvent(event)
            return
        if (
            event.button() == Qt.MouseButton.MiddleButton
            or (event.button() == Qt.MouseButton.LeftButton and (self._tool == "pan" or self._space_held))
        ):
            self._panning = True
            self._pan_start_pos = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._cursor_item.setVisible(False)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._tool == "box":
            scene_pt = self.mapToScene(event.position().toPoint())
            sx = max(0.0, min(float(self._img_w), scene_pt.x()))
            sy = max(0.0, min(float(self._img_h), scene_pt.y()))
            self._boxing = True
            self._box_start = QPointF(sx, sy)
            self._box_subtract = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
            col = QColor(255, 160, 110, 240) if self._box_subtract else QColor(110, 235, 255, 240)
            pen = QPen(col, 2.0, Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            self._box_item.setPen(pen)
            self._box_item.setBrush(QBrush(QColor(col.red(), col.green(), col.blue(), 42)))
            self._box_item.setRect(QRectF(sx, sy, 0.0, 0.0))
            self._box_item.setVisible(True)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._tool == "smart_brush":
            scene_pt = self.mapToScene(event.position().toPoint())
            sx = max(0.0, min(float(self._img_w - 1), scene_pt.x()))
            sy = max(0.0, min(float(self._img_h - 1), scene_pt.y()))
            self._smart_stroking = True
            self._smart_subtract = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
            self._smart_points = [(sx, sy)]
            self._smart_path = QPainterPath(QPointF(sx, sy))
            col = QColor(255, 160, 110, 235) if self._smart_subtract else QColor(110, 235, 255, 235)
            spen = QPen(col, 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            spen.setCosmetic(True)
            self._stroke_item.setPen(spen)
            self._stroke_item.setPath(self._smart_path)
            self._stroke_item.setVisible(True)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton and self._tool in ("brush", "eraser"):
            scene_pt = self.mapToScene(event.position().toPoint())
            self._stroke_snapshot = self._mask_rgba.copy()
            self._painting = True
            self._last_stroke_from_press = True
            self._last_scene_pos = scene_pt
            self.paint_dab_at_scene(scene_pt)
            self._sync_overlay()
            self._update_cursor_circle(scene_pt)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._panning and self._pan_start_pos is not None:
            delta = event.position() - self._pan_start_pos
            self._pan_start_pos = event.position()
            hbar = self.horizontalScrollBar()
            vbar = self.verticalScrollBar()
            hbar.setValue(int(round(hbar.value() - delta.x())))
            vbar.setValue(int(round(vbar.value() - delta.y())))
            self._fit_mode = False
            event.accept()
            return
        scene_pt = self.mapToScene(event.position().toPoint())
        if self._boxing and self._box_start is not None:
            sx = max(0.0, min(float(self._img_w), scene_pt.x()))
            sy = max(0.0, min(float(self._img_h), scene_pt.y()))
            self._box_item.setRect(QRectF(self._box_start, QPointF(sx, sy)).normalized())
            event.accept()
            return
        if self._smart_stroking:
            sx = max(0.0, min(float(self._img_w - 1), scene_pt.x()))
            sy = max(0.0, min(float(self._img_h - 1), scene_pt.y()))
            if not self._smart_points or math.hypot(sx - self._smart_points[-1][0], sy - self._smart_points[-1][1]) >= 8.0:
                self._smart_points.append((sx, sy))
                self._smart_path.lineTo(QPointF(sx, sy))
                self._stroke_item.setPath(self._smart_path)
            event.accept()
            return
        self._update_cursor_circle(scene_pt)
        if self._painting and self._last_scene_pos is not None:
            self._last_stroke_from_press = False
            self._paint_segment(self._last_scene_pos, scene_pt)
            self._last_scene_pos = scene_pt
            self._sync_overlay()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._panning and event.button() in (Qt.MouseButton.MiddleButton, Qt.MouseButton.LeftButton):
            self._panning = False
            self._pan_start_pos = None
            self.set_tool(self._tool)
            event.accept()
            return
        if self._boxing and event.button() == Qt.MouseButton.LeftButton:
            self._boxing = False
            rect = self._box_item.rect().normalized()
            self._box_item.setVisible(False)
            self._box_start = None
            if rect.width() >= 6.0 and rect.height() >= 6.0:
                if self._smart_box_enabled:
                    self.smart_box_drawn.emit(rect.left(), rect.top(), rect.right(), rect.bottom(), self._box_subtract)
                else:
                    self.fill_rect(rect.left(), rect.top(), rect.right(), rect.bottom(), subtract=self._box_subtract)
            event.accept()
            return
        if self._smart_stroking and event.button() == Qt.MouseButton.LeftButton:
            self._smart_stroking = False
            self._stroke_item.setVisible(False)
            pts = list(self._smart_points)
            self._smart_points.clear()
            if pts:
                self.smart_stroke_drawn.emit(pts, self._smart_subtract)
            event.accept()
            return
        if self._painting and event.button() == Qt.MouseButton.LeftButton:
            self._painting = False
            self._last_scene_pos = None
            if self._stroke_snapshot is not None:
                self._push_undo(self._stroke_snapshot)
                self._stroke_snapshot = None
                self.mask_changed.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._img_w > 0:
            # Revert any stray single-click dot registered right before the double-click.
            if self._last_stroke_from_press and self._undo_stack:
                self._mask_rgba = self._undo_stack.pop()
                self._sync_overlay()
                self.mask_changed.emit()
            self._last_stroke_from_press = False
            self._painting = False
            self._boxing = False
            self._smart_stroking = False
            self._box_item.setVisible(False)
            self._stroke_item.setVisible(False)
            self._stroke_snapshot = None
            self.fit_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _BeforeAfterCompareView(QWidget):
    """Interactive draggable vertical split comparison view with wheel zoom, pan & double-click fit."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._before = QPixmap()
        self._after = QPixmap()
        self._split = 0.5
        self._zoom = 1.0
        self._fit_mode = True
        self._pan = QPointF(0.0, 0.0)
        self._dragging_split = False
        self._panning = False
        self._pan_origin = QPointF()
        self._before_label = "原图"
        self._after_label = "重绘结果"
        self.setMouseTracking(True)
        self.setMinimumSize(320, 240)

    def set_images(self, before_path: Path | None, after_path: Path | None, *, before_label: str = "原图", after_label: str = "重绘结果") -> None:
        self._before = QPixmap(str(before_path)) if (before_path and before_path.is_file()) else QPixmap()
        self._after = QPixmap(str(after_path)) if (after_path and after_path.is_file()) else QPixmap()
        self._before_label = before_label
        self._after_label = after_label
        self.fit_view()

    def set_split(self, ratio: float) -> None:
        self._split = max(0.0, min(1.0, float(ratio)))
        self.update()

    def fit_view(self) -> None:
        self._fit_mode = True
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.update()

    def _target_rect(self) -> QRectF:
        ref = self._after if not self._after.isNull() else self._before
        if ref.isNull() or self.width() <= 0 or self.height() <= 0:
            return QRectF()
        iw, ih = ref.width(), ref.height()
        fit_scale = min((self.width() - 16) / max(1, iw), (self.height() - 16) / max(1, ih))
        scale = fit_scale if self._fit_mode else fit_scale * self._zoom
        dw, dh = iw * scale, ih * scale
        cx = self.width() / 2.0 + self._pan.x()
        cy = self.height() / 2.0 + self._pan.y()
        return QRectF(cx - dw / 2.0, cy - dh / 2.0, dw, dh)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor("#1c1d1b"))
        rect = self._target_rect()
        if rect.isEmpty():
            p.setPen(QColor("#b8b2a8"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "生成重绘结果后可在此滑动对比")
            p.end()
            return

        split_x = rect.left() + rect.width() * self._split
        # Right side: After (inpainted result)
        if not self._after.isNull():
            p.drawPixmap(rect, self._after, QRectF(self._after.rect()))
        # Left side clipped: Before (original image)
        if not self._before.isNull():
            p.save()
            p.setClipRect(QRectF(0, 0, split_x, self.height()))
            p.drawPixmap(rect, self._before, QRectF(self._before.rect()))
            p.restore()

        # Crisp vertical divider + handle
        p.setPen(QPen(QColor(255, 255, 255, 235), 2.0))
        p.drawLine(QPointF(split_x, rect.top()), QPointF(split_x, rect.bottom()))
        hy = rect.center().y()
        p.setBrush(QColor(28, 29, 27, 225))
        p.drawEllipse(QPointF(split_x, hy), 13.0, 13.0)
        p.setPen(QPen(QColor(255, 255, 255, 240), 1.6))
        p.drawLine(QPointF(split_x - 5.0, hy), QPointF(split_x - 2.0, hy - 3.5))
        p.drawLine(QPointF(split_x - 5.0, hy), QPointF(split_x - 2.0, hy + 3.5))
        p.drawLine(QPointF(split_x + 5.0, hy), QPointF(split_x + 2.0, hy - 3.5))
        p.drawLine(QPointF(split_x + 5.0, hy), QPointF(split_x + 2.0, hy + 3.5))

        # Corner badges
        for txt, x_pos in ((self._before_label, 14), (self._after_label, self.width() - 90)):
            box = QRectF(x_pos, 12, 76, 24)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(20, 22, 21, 195))
            p.drawRoundedRect(box, 6, 6)
            p.setPen(QColor("#f5f1ea"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, txt)
        p.end()

    def _update_split_from_x(self, x: float) -> None:
        rect = self._target_rect()
        if rect.width() > 0:
            self.set_split((x - rect.left()) / rect.width())

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._panning = True
            self._pan_origin = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging_split = True
            self._update_split_from_x(event.position().x())
            self.setCursor(Qt.CursorShape.SplitHCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._panning:
            delta = event.position() - self._pan_origin
            self._pan_origin = event.position()
            self._pan += delta
            self._fit_mode = False
            self.update()
            event.accept()
            return
        if self._dragging_split:
            self._update_split_from_x(event.position().x())
            event.accept()
            return
        self.setCursor(Qt.CursorShape.SplitHCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._panning = False
            self.unsetCursor()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging_split = False
            self.unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.fit_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.pixelDelta().y() or event.angleDelta().y()
        if not delta:
            return
        event.accept()
        factor = 1.15 ** max(-10, min(10, delta / 120.0))
        self._zoom = max(0.25, min(12.0, self._zoom * factor))
        self._fit_mode = False
        self.update()


class BeforeAfterCompareDialog(QDialog):
    """Standalone slider comparison dialog opened from gallery for any inpaint result."""

    def __init__(self, before_path: Path, after_path: Path, parent: QWidget | None = None, *, title: str = "重绘前后对比"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(1220, 820)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QFrame()
        bar.setObjectName("TopHeader")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 8, 14, 8)
        bl.addWidget(QLabel("左右拖动滑块对比原图与重绘结果 · 滚轮缩放 · 中键平移 · 双击适应"))
        bl.addStretch(1)
        fit_btn = QPushButton("适应窗口")
        fit_btn.setProperty("compact", True)
        close_btn = QPushButton("关闭")
        close_btn.setProperty("compact", True)
        bl.addWidget(fit_btn)
        bl.addWidget(close_btn)
        root.addWidget(bar)

        self._compare = _BeforeAfterCompareView(self)
        self._compare.set_images(before_path, after_path)
        root.addWidget(self._compare, 1)

        fit_btn.clicked.connect(self._compare.fit_view)
        close_btn.clicked.connect(self.accept)


class _EditPresetsDialog(QDialog):
    """Editor for the 3 built-in inpainting presets (手部修复 / 面部修复 / 服装修改)."""

    def __init__(self, presets: dict[str, dict], parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("编辑局部重绘预设")
        self.resize(520, 460)
        self._data = copy.deepcopy(presets)
        self._keys = list(inp_mod.DEFAULT_PRESETS.keys())
        self._current_key = self._keys[0]

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        top = QHBoxLayout()
        self._key_combo = QComboBox()
        for k in self._keys:
            self._key_combo.addItem(self._data[k]["label"], k)
        self._key_combo.currentIndexChanged.connect(self._on_switch)
        reset_btn = QPushButton("恢复默认")
        reset_btn.setProperty("ghost", True)
        reset_btn.setProperty("compact", True)
        reset_btn.clicked.connect(self._reset_current)
        top.addWidget(QLabel("选择预设"))
        top.addWidget(self._key_combo, 1)
        top.addWidget(reset_btn)
        lay.addLayout(top)

        grid = QGridLayout()
        grid.setSpacing(8)
        self._label_edit = QLineEdit()
        self._prompt_mode = QComboBox()
        self._prompt_mode.addItem("追加到原提示词", "append")
        self._prompt_mode.addItem("完全替换原提示词", "replace")
        self._mode = QComboBox()
        self._mode.addItem("裁切放大重绘", "crop")
        self._mode.addItem("全图蒙版重绘", "full")
        self._denoise = DecimalSpinBox()
        self._denoise.setRange(0.05, 1.0)
        self._denoise.setSingleStep(0.05)
        self._feather = QSpinBox()
        self._feather.setRange(0, 128)
        self._feather.setSuffix(" px")
        self._expand = QSpinBox()
        self._expand.setRange(0, 128)
        self._expand.setSuffix(" px")
        self._context = QSpinBox()
        self._context.setRange(0, 512)
        self._context.setSuffix(" px")
        self._crop_res = QComboBox()
        for v, l in [("auto", "自动"), ("512", "512"), ("768", "768"), ("1024", "1024")]:
            self._crop_res.addItem(l, v)

        grid.addWidget(QLabel("名称"), 0, 0)
        grid.addWidget(self._label_edit, 0, 1)
        grid.addWidget(QLabel("提示词方式"), 0, 2)
        grid.addWidget(self._prompt_mode, 0, 3)
        grid.addWidget(QLabel("重绘模式"), 1, 0)
        grid.addWidget(self._mode, 1, 1)
        grid.addWidget(QLabel("重绘幅度"), 1, 2)
        grid.addWidget(self._denoise, 1, 3)
        grid.addWidget(QLabel("蒙版羽化"), 2, 0)
        grid.addWidget(self._feather, 2, 1)
        grid.addWidget(QLabel("蒙版扩张"), 2, 2)
        grid.addWidget(self._expand, 2, 3)
        grid.addWidget(QLabel("上下文扩展"), 3, 0)
        grid.addWidget(self._context, 3, 1)
        grid.addWidget(QLabel("裁切分辨率"), 3, 2)
        grid.addWidget(self._crop_res, 3, 3)
        lay.addLayout(grid)

        lay.addWidget(QLabel("预设提示词"))
        self._prompt_edit = QPlainTextEdit()
        self._prompt_edit.setMinimumHeight(110)
        lay.addWidget(self._prompt_edit, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("取消")
        save_btn = QPushButton("保存预设")
        save_btn.setProperty("primary", True)
        cancel_btn.clicked.connect(self.reject)
        save_btn.clicked.connect(self._on_save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        lay.addLayout(btns)

        self._load_current()

    def _capture_current(self) -> None:
        row = self._data[self._current_key]
        row["label"] = self._label_edit.text().strip() or inp_mod.DEFAULT_PRESETS[self._current_key]["label"]
        row["prompt_mode"] = self._prompt_mode.currentData() or "append"
        row["mode"] = self._mode.currentData() or "crop"
        row["denoise"] = round(float(self._denoise.value()), 2)
        row["mask_feather"] = int(self._feather.value())
        row["mask_expand"] = int(self._expand.value())
        row["context_padding"] = int(self._context.value())
        row["crop_resolution"] = str(self._crop_res.currentData() or "auto")
        row["prompt"] = self._prompt_edit.toPlainText().strip()
        idx = self._key_combo.findData(self._current_key)
        if idx >= 0:
            self._key_combo.setItemText(idx, row["label"])

    def _load_current(self) -> None:
        row = self._data[self._current_key]
        self._label_edit.setText(row["label"])
        self._prompt_mode.setCurrentIndex(max(0, self._prompt_mode.findData(row["prompt_mode"])))
        self._mode.setCurrentIndex(max(0, self._mode.findData(row["mode"])))
        self._denoise.setValue(float(row["denoise"]))
        self._feather.setValue(int(row["mask_feather"]))
        self._expand.setValue(int(row["mask_expand"]))
        self._context.setValue(int(row["context_padding"]))
        self._crop_res.setCurrentIndex(max(0, self._crop_res.findData(row["crop_resolution"])))
        self._prompt_edit.setPlainText(row["prompt"])

    def _on_switch(self) -> None:
        self._capture_current()
        self._current_key = str(self._key_combo.currentData() or self._keys[0])
        self._load_current()

    def _reset_current(self) -> None:
        self._data[self._current_key] = copy.deepcopy(inp_mod.DEFAULT_PRESETS[self._current_key])
        self._load_current()

    def _on_save(self) -> None:
        self._capture_current()
        self.accept()

    def presets(self) -> dict[str, dict]:
        return copy.deepcopy(self._data)


class InpaintDialog(QDialog):
    """Complete Masked Inpainting Studio with original-res mask editor, Krea 2 workflow & slider compare."""

    results_updated = Signal()
    job_submitted = Signal(str)

    def __init__(self, app: StudioApp, pid: str, source_image_id: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.app = app
        self.pid = pid
        self._source_image_id = source_image_id
        self._inherited = self.app.action({"action": "inpaint_params", "project": pid, "image_id": source_image_id})
        self._drawing_opts = self.app.drawing_options()
        self._presets = inp_mod.load_presets(self.app.ui_state)
        try:
            self._seg_caps = self.app.action({"action": "inpaint_segment_capabilities"}) or {}
        except Exception:
            self._seg_caps = {}
        self._seg_busy = False
        self._finished = False
        self._active_job_id: str | None = None
        self._result_items: list[dict] = []  # [{"id": ..., "path": Path, "seed": int}]
        self._selected_result_idx = 0
        self._steps_manual = False
        self._lora_rows: list[tuple[dict, QCheckBox, DecimalSpinBox]] = []

        self.setWindowTitle("局部蒙版重绘")
        self.resize(1380, 880)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter, 1)

        splitter.addWidget(self._build_canvas_pane())
        splitter.addWidget(self._build_controls_pane())
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([890, 470])

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(250)
        self._poll_timer.timeout.connect(self._poll_job)

        # Keyboard shortcuts
        QShortcut(QKeySequence("Ctrl+Z"), self, self._canvas.undo)
        QShortcut(QKeySequence("Ctrl+Y"), self, self._canvas.redo)
        QShortcut(QKeySequence("Ctrl+Shift+Z"), self, self._canvas.redo)
        QShortcut(QKeySequence("["), self, lambda: self._size_slider.setValue(max(4, self._size_slider.value() - 8)))
        QShortcut(QKeySequence("]"), self, lambda: self._size_slider.setValue(min(300, self._size_slider.value() + 8)))

        self._load_source_into_editor(self._inherited, reset_mask=True)

    # ==================== BUILD UI ====================

    def _build_canvas_pane(self) -> QWidget:
        pane = QFrame()
        pane.setObjectName("Pane")
        lay = QVBoxLayout(pane)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(8)

        t = tokens(current_theme())

        # Row 1: View mode switch + Tools + Mask actions
        bar1 = QHBoxLayout()
        bar1.setSpacing(6)

        view_track = QFrame()
        view_track.setObjectName("SegmentTrack")
        vl = QHBoxLayout(view_track)
        vl.setContentsMargins(3, 3, 3, 3)
        vl.setSpacing(2)
        self._edit_view_btn = QPushButton("编辑蒙版")
        self._edit_view_btn.setProperty("segment", True)
        self._edit_view_btn.setProperty("active", True)
        self._compare_view_btn = QPushButton("滑动对比")
        self._compare_view_btn.setProperty("segment", True)
        self._compare_view_btn.setProperty("active", False)
        self._compare_view_btn.setEnabled(False)
        self._edit_view_btn.clicked.connect(lambda: self._set_canvas_mode(0))
        self._compare_view_btn.clicked.connect(lambda: self._set_canvas_mode(1))
        vl.addWidget(self._edit_view_btn)
        vl.addWidget(self._compare_view_btn)
        bar1.addWidget(view_track)

        self._tool_btns: dict[str, QPushButton] = {}
        tool_defs = [
            ("brush", "画笔", "brush", "自由涂抹蒙版（[ / ] 调笔刷大小）"),
            ("smart_brush", "智能笔", "wand", "点击或划一笔自动识别整个目标（SAM 2.1，按住 Alt 扣减）"),
            ("box", "框选", "rect-select", "拖拽矩形框选区域（默认智能扣图，按住 Alt 扣减）"),
            ("eraser", "橡皮擦", "eraser", "擦除蒙版区域"),
            ("pan", "拖动", "hand", "拖动画布（任意工具下按住空格或鼠标中键也可拖动）"),
        ]
        for key, lbl, ic, tip in tool_defs:
            b = QPushButton(lbl)
            b.setProperty("pill", True)
            b.setProperty("active", key == "brush")
            b.setToolTip(tip)
            if key == "smart_brush" and not self._seg_caps.get("sam"):
                b.setEnabled(False)
                b.setToolTip("未检测到本地 SAM 2.1 模型（models/person_detection/sam2.1_b.pt）")
            b.setIcon(studio_icon(ic, t["accent_ink"] if key == "brush" else t["muted"], 13))
            b.clicked.connect(lambda _=False, k=key: self._select_tool(k))
            self._tool_btns[key] = b
            bar1.addWidget(b)

        bar1.addStretch(1)

        self._undo_btn = QPushButton("撤销")
        self._undo_btn.setProperty("ghost", True)
        self._undo_btn.setProperty("compact", True)
        self._undo_btn.setIcon(studio_icon("undo", t["muted"], 13))
        self._undo_btn.clicked.connect(lambda: self._canvas.undo())

        self._redo_btn = QPushButton("重做")
        self._redo_btn.setProperty("ghost", True)
        self._redo_btn.setProperty("compact", True)
        self._redo_btn.setIcon(studio_icon("redo", t["muted"], 13))
        self._redo_btn.clicked.connect(lambda: self._canvas.redo())

        self._invert_btn = QPushButton("反选")
        self._invert_btn.setProperty("ghost", True)
        self._invert_btn.setProperty("compact", True)
        self._invert_btn.setIcon(studio_icon("invert", t["muted"], 13))
        self._invert_btn.clicked.connect(lambda: self._canvas.invert_mask())

        self._clear_btn = QPushButton("清除")
        self._clear_btn.setProperty("danger", True)
        self._clear_btn.setProperty("compact", True)
        self._clear_btn.setIcon(studio_icon("trash", t["muted"], 13))
        self._clear_btn.clicked.connect(lambda: self._canvas.clear_mask())

        for b in (self._undo_btn, self._redo_btn, self._invert_btn, self._clear_btn):
            bar1.addWidget(b)
        lay.addLayout(bar1)

        # Row 2: Contextual tool options + One-click AI detect + Overlay visibility/opacity
        bar2 = QHBoxLayout()
        bar2.setSpacing(6)

        # Brush / eraser sliders container
        self._brush_opts = QWidget()
        bl = QHBoxLayout(self._brush_opts)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(6)
        bl.addWidget(QLabel("大小"))
        self._size_slider = QSlider(Qt.Orientation.Horizontal)
        self._size_slider.setRange(4, 300)
        self._size_slider.setValue(48)
        self._size_slider.setFixedWidth(96)
        self._size_val = QLabel("48 px")
        self._size_val.setObjectName("Muted")
        self._size_val.setFixedWidth(42)
        self._size_slider.valueChanged.connect(self._on_brush_size_changed)
        bl.addWidget(self._size_slider)
        bl.addWidget(self._size_val)

        bl.addWidget(QLabel("硬度"))
        self._hard_slider = QSlider(Qt.Orientation.Horizontal)
        self._hard_slider.setRange(0, 100)
        self._hard_slider.setValue(80)
        self._hard_slider.setFixedWidth(72)
        self._hard_val = QLabel("80%")
        self._hard_val.setObjectName("Muted")
        self._hard_val.setFixedWidth(34)
        self._hard_slider.valueChanged.connect(self._on_brush_hard_changed)
        bl.addWidget(self._hard_slider)
        bl.addWidget(self._hard_val)
        bar2.addWidget(self._brush_opts)

        # Box-select options container
        self._box_opts = QWidget()
        bxl = QHBoxLayout(self._box_opts)
        bxl.setContentsMargins(0, 0, 0, 0)
        bxl.setSpacing(8)
        self._smart_box_chk = QCheckBox("框选智能扣图")
        has_sam = bool(self._seg_caps.get("sam"))
        self._smart_box_chk.setChecked(has_sam)
        self._smart_box_chk.setEnabled(has_sam)
        self._smart_box_chk.setToolTip("勾选后拖框自动用 SAM 2.1 贴合目标轮廓；取消则直接填充矩形区域")
        self._smart_box_chk.toggled.connect(lambda c: self._canvas.set_smart_box_enabled(c))
        bxl.addWidget(self._smart_box_chk)
        box_tip = QLabel("拖框选区 · Alt 扣减")
        box_tip.setObjectName("Muted")
        bxl.addWidget(box_tip)
        self._box_opts.setVisible(False)
        bar2.addWidget(self._box_opts)

        # Smart-brush / pan hint label
        self._tool_hint_lbl = QLabel("")
        self._tool_hint_lbl.setObjectName("Muted")
        self._tool_hint_lbl.setVisible(False)
        bar2.addWidget(self._tool_hint_lbl)

        bar2.addStretch(1)

        # One-click AI auto-detect buttons
        self._auto_btns: dict[str, QPushButton] = {}
        for key, lbl, tip in [
            ("face", "识别面部", "自动检测并精准抠出面部区域"),
            ("hand", "识别手部", "自动检测并精准抠出所有手部区域"),
            ("person", "识别人物", "自动抠出完整人物主体（搭配「反选」可只改背景）"),
        ]:
            ab = QPushButton(lbl)
            ab.setProperty("ghost", True)
            ab.setProperty("compact", True)
            ab.setToolTip(tip)
            avail = bool(self._seg_caps.get(key))
            ab.setEnabled(avail)
            if not avail:
                ab.setToolTip("未找到对应本地识别模型")
            ab.clicked.connect(lambda _=False, k=key: self._run_auto_detect(k))
            self._auto_btns[key] = ab
            bar2.addWidget(ab)

        self._vis_btn = QPushButton("隐藏")
        self._vis_btn.setProperty("ghost", True)
        self._vis_btn.setProperty("compact", True)
        self._vis_btn.setCheckable(True)
        self._vis_btn.setToolTip("显示/隐藏红色蒙版覆盖")
        self._vis_btn.setIcon(studio_icon("eye", t["muted"], 13))
        self._vis_btn.toggled.connect(self._on_toggle_mask_vis)
        bar2.addWidget(self._vis_btn)

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setRange(10, 95)
        self._opacity_slider.setValue(52)
        self._opacity_slider.setFixedWidth(64)
        self._opacity_slider.setToolTip("蒙版透明度")
        self._opacity_slider.valueChanged.connect(lambda v: self._canvas.set_mask_opacity(v / 100.0))
        bar2.addWidget(self._opacity_slider)

        fit_btn = QPushButton("适应")
        fit_btn.setProperty("ghost", True)
        fit_btn.setProperty("compact", True)
        fit_btn.setToolTip("恢复适应窗口（双击画布也可恢复）")
        fit_btn.clicked.connect(self._on_fit_clicked)
        bar2.addWidget(fit_btn)
        lay.addLayout(bar2)

        # Inline smart-segmentation feedback bar
        self._seg_status_lbl = QLabel("")
        self._seg_status_lbl.setObjectName("BadgeAccent")
        self._seg_status_lbl.setVisible(False)
        lay.addWidget(self._seg_status_lbl)

        # Canvas stack: 0 = Mask painter, 1 = Before/After Slider Compare
        self._canvas_stack = QStackedWidget()
        self._canvas = _MaskCanvasView(self)
        self._canvas.set_smart_box_enabled(has_sam)
        self._canvas.mask_changed.connect(self._sync_mask_buttons)
        self._canvas.smart_box_drawn.connect(self._on_smart_box_drawn)
        self._canvas.smart_stroke_drawn.connect(self._on_smart_stroke_drawn)
        self._compare = _BeforeAfterCompareView(self)
        self._canvas_stack.addWidget(self._canvas)
        self._canvas_stack.addWidget(self._compare)
        lay.addWidget(self._canvas_stack, 1)

        # Result strip (visible after at least 1 inpaint result completes)
        self._result_bar = QFrame()
        self._result_bar.setObjectName("SubCard")
        self._result_bar.setVisible(False)
        rl = QHBoxLayout(self._result_bar)
        rl.setContentsMargins(10, 6, 10, 6)
        rl.setSpacing(6)
        self._cand_box = QHBoxLayout()
        self._cand_box.setSpacing(4)
        rl.addLayout(self._cand_box)
        self._result_info_lbl = QLabel("")
        self._result_info_lbl.setObjectName("Muted")
        rl.addWidget(self._result_info_lbl, 1)
        self._continue_btn = QPushButton("继续重绘此图")
        self._continue_btn.setProperty("primary", True)
        self._continue_btn.setProperty("compact", True)
        self._continue_btn.clicked.connect(self._continue_from_result)
        self._save_res_btn = QPushButton("另存结果")
        self._save_res_btn.setProperty("compact", True)
        self._save_res_btn.clicked.connect(self._save_selected_result)
        rl.addWidget(self._save_res_btn)
        rl.addWidget(self._continue_btn)
        lay.addWidget(self._result_bar)

        return pane

    def _build_controls_pane(self) -> QWidget:
        pane = QFrame()
        pane.setObjectName("Pane")
        pane.setMinimumWidth(460)
        pane.setMaximumWidth(560)
        outer = QVBoxLayout(pane)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setMinimumWidth(0)
        form = QVBoxLayout(inner)
        form.setContentsMargins(0, 0, 8, 0)
        form.setSpacing(9)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        # Source info card
        info_card = QFrame()
        info_card.setObjectName("InfoBox")
        info_card.setMinimumWidth(0)
        il = QVBoxLayout(info_card)
        il.setContentsMargins(10, 7, 10, 7)
        il.setSpacing(2)
        self._src_title_lbl = QLabel("")
        self._src_title_lbl.setStyleSheet("font-weight: 600;")
        self._src_title_lbl.setWordWrap(True)
        self._src_title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._src_meta_lbl = QLabel("")
        self._src_meta_lbl.setObjectName("Muted")
        self._src_meta_lbl.setWordWrap(True)
        self._src_meta_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        il.addWidget(self._src_title_lbl)
        il.addWidget(self._src_meta_lbl)
        form.addWidget(info_card)

        # Editable presets bar
        ph = QHBoxLayout()
        pl = QLabel("快捷预设")
        pl.setObjectName("SectionTitle")
        edit_preset_btn = QPushButton("编辑预设")
        edit_preset_btn.setProperty("ghost", True)
        edit_preset_btn.setProperty("compact", True)
        edit_preset_btn.clicked.connect(self._open_edit_presets)
        ph.addWidget(pl)
        ph.addStretch(1)
        ph.addWidget(edit_preset_btn)
        form.addLayout(ph)

        prow = QHBoxLayout()
        prow.setSpacing(6)
        self._preset_btns: dict[str, QPushButton] = {}
        for key in ("hand", "face", "clothing"):
            b = QPushButton(self._presets[key]["label"])
            b.setProperty("compact", True)
            b.setMinimumWidth(0)
            b.clicked.connect(lambda _=False, k=key: self._apply_preset(k))
            self._preset_btns[key] = b
            prow.addWidget(b, 1)
        form.addLayout(prow)

        # Prompt section
        pm_row = QHBoxLayout()
        pm_lbl = QLabel("局部重绘提示词")
        pm_lbl.setObjectName("SectionTitle")
        self._prompt_mode_combo = QComboBox()
        self._prompt_mode_combo.setMinimumWidth(136)
        self._prompt_mode_combo.addItem("追加原提示词", "append")
        self._prompt_mode_combo.addItem("替换原提示词", "replace")
        pm_row.addWidget(pm_lbl)
        pm_row.addStretch(1)
        pm_row.addWidget(self._prompt_mode_combo)
        form.addLayout(pm_row)

        self._inpaint_prompt = QPlainTextEdit()
        self._inpaint_prompt.setMinimumWidth(0)
        self._inpaint_prompt.setPlaceholderText("描述蒙版区域内要重绘的细节（可留空沿用原提示词）")
        self._inpaint_prompt.setFixedHeight(78)
        form.addWidget(self._inpaint_prompt)

        self._orig_prompt_toggle = QPushButton("查看 / 修改原图正负面提示词")
        self._orig_prompt_toggle.setProperty("ghost", True)
        self._orig_prompt_toggle.setProperty("compact", True)
        self._orig_prompt_toggle.setCheckable(True)
        self._orig_prompt_toggle.setIcon(studio_icon("chevron-right", tokens()["muted"], 12))
        self._orig_prompt_toggle.toggled.connect(self._toggle_orig_prompts)
        form.addWidget(self._orig_prompt_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        self._orig_prompt_box = QWidget()
        self._orig_prompt_box.setVisible(False)
        opl = QVBoxLayout(self._orig_prompt_box)
        opl.setContentsMargins(0, 2, 0, 2)
        opl.setSpacing(5)
        opl.addWidget(QLabel("原正向提示词"))
        self._base_positive = QPlainTextEdit()
        self._base_positive.setMinimumWidth(0)
        self._base_positive.setFixedHeight(72)
        opl.addWidget(self._base_positive)
        opl.addWidget(QLabel("原负面提示词"))
        self._negative = QPlainTextEdit()
        self._negative.setMinimumWidth(0)
        self._negative.setFixedHeight(48)
        opl.addWidget(self._negative)
        form.addWidget(self._orig_prompt_box)

        # Core inpaint params
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(7)

        self._mode_combo = QComboBox()
        self._mode_combo.setMinimumWidth(0)
        self._mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._mode_combo.addItem("裁切放大", "crop")
        self._mode_combo.addItem("全图蒙版", "full")
        self._mode_combo.currentIndexChanged.connect(self._sync_crop_visibility)

        self._denoise_spin = DecimalSpinBox()
        self._denoise_spin.setMinimumWidth(0)
        self._denoise_spin.setRange(0.05, 1.0)
        self._denoise_spin.setSingleStep(0.05)
        self._denoise_spin.setValue(inp_mod.DEFAULT_DENOISE)
        self._denoise_spin.valueChanged.connect(self._on_denoise_changed)

        self._feather_spin = QSpinBox()
        self._feather_spin.setMinimumWidth(0)
        self._feather_spin.setRange(0, 128)
        self._feather_spin.setValue(inp_mod.DEFAULT_MASK_FEATHER)
        self._feather_spin.setSuffix(" px")

        self._expand_spin = QSpinBox()
        self._expand_spin.setMinimumWidth(0)
        self._expand_spin.setRange(0, 128)
        self._expand_spin.setValue(inp_mod.DEFAULT_MASK_EXPAND)
        self._expand_spin.setSuffix(" px")

        self._context_lbl = QLabel("上下文")
        self._context_spin = QSpinBox()
        self._context_spin.setMinimumWidth(0)
        self._context_spin.setRange(0, 512)
        self._context_spin.setSingleStep(16)
        self._context_spin.setValue(inp_mod.DEFAULT_CONTEXT_PADDING)
        self._context_spin.setSuffix(" px")

        self._crop_res_lbl = QLabel("尺寸")
        self._crop_res_combo = QComboBox()
        self._crop_res_combo.setMinimumWidth(0)
        self._crop_res_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for val, lbl in [("auto", "自动"), ("512", "512"), ("768", "768"), ("1024", "1024")]:
            self._crop_res_combo.addItem(lbl, val)

        self._count_spin = QSpinBox()
        self._count_spin.setMinimumWidth(0)
        self._count_spin.setRange(1, 8)
        self._count_spin.setValue(1)
        self._count_spin.setSuffix(" 张")

        self._seed_mode_combo = QComboBox()
        self._seed_mode_combo.setMinimumWidth(0)
        self._seed_mode_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._seed_mode_combo.addItem("随机种子", "random")
        self._seed_mode_combo.addItem("固定种子", "fixed")
        self._seed_mode_combo.currentIndexChanged.connect(self._sync_seed_mode)

        self._seed_edit = QLineEdit()
        self._seed_edit.setMinimumWidth(0)
        self._seed_edit.setPlaceholderText("随机（整数）")

        grid.addWidget(QLabel("模式"), 0, 0)
        grid.addWidget(self._mode_combo, 0, 1)
        grid.addWidget(QLabel("幅度"), 0, 2)
        grid.addWidget(self._denoise_spin, 0, 3)

        grid.addWidget(QLabel("羽化"), 1, 0)
        grid.addWidget(self._feather_spin, 1, 1)
        grid.addWidget(QLabel("扩张"), 1, 2)
        grid.addWidget(self._expand_spin, 1, 3)

        grid.addWidget(self._context_lbl, 2, 0)
        grid.addWidget(self._context_spin, 2, 1)
        grid.addWidget(self._crop_res_lbl, 2, 2)
        grid.addWidget(self._crop_res_combo, 2, 3)

        grid.addWidget(QLabel("张数"), 3, 0)
        grid.addWidget(self._count_spin, 3, 1)
        grid.addWidget(QLabel("种子"), 3, 2)
        grid.addWidget(self._seed_mode_combo, 3, 3)

        grid.addWidget(QLabel("种子值"), 4, 0)
        grid.addWidget(self._seed_edit, 4, 1, 1, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        form.addLayout(grid)

        # Collapsible inherited model / sampler / LoRA section
        self._adv_toggle = QPushButton("继承模型、采样器与 LoRA 设置")
        self._adv_toggle.setProperty("ghost", True)
        self._adv_toggle.setProperty("compact", True)
        self._adv_toggle.setCheckable(True)
        self._adv_toggle.setIcon(studio_icon("chevron-right", tokens()["muted"], 12))
        self._adv_toggle.toggled.connect(self._toggle_advanced)
        form.addWidget(self._adv_toggle, 0, Qt.AlignmentFlag.AlignLeft)

        self._adv_box = QWidget()
        self._adv_box.setVisible(False)
        al = QVBoxLayout(self._adv_box)
        al.setContentsMargins(0, 2, 0, 2)
        al.setSpacing(6)

        agrid = QGridLayout()
        agrid.setSpacing(6)
        self._model_combo = QComboBox()
        self._model_combo.setMinimumWidth(0)
        self._model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        diff = self._drawing_opts.get("diffusion_models") or {}
        for cp in (self._drawing_opts.get("comfy") or {}).get("checkpoints") or []:
            if (diff.get(cp) or {}).get("family") == "qwen_edit":
                continue
            self._model_combo.addItem((diff.get(cp) or {}).get("label") or cp, cp)
        self._model_combo.currentIndexChanged.connect(self._on_model_changed)

        self._sampler_combo = QComboBox()
        self._sampler_combo.setMinimumWidth(0)
        self._sampler_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for s in inp_mod.ALLOWED_SAMPLERS:
            self._sampler_combo.addItem(s, s)
        self._scheduler_combo = QComboBox()
        self._scheduler_combo.setMinimumWidth(0)
        self._scheduler_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for s in inp_mod.ALLOWED_SCHEDULERS:
            self._scheduler_combo.addItem(s, s)
        self._steps_spin = QSpinBox()
        self._steps_spin.setMinimumWidth(0)
        self._steps_spin.setRange(1, 100)
        self._steps_spin.valueChanged.connect(self._on_steps_manual)
        self._cfg_spin = DecimalSpinBox()
        self._cfg_spin.setMinimumWidth(0)
        self._cfg_spin.setRange(1.0, 20.0)
        self._cfg_spin.setSingleStep(0.1)

        agrid.addWidget(QLabel("底模"), 0, 0)
        agrid.addWidget(self._model_combo, 0, 1, 1, 3)
        agrid.addWidget(QLabel("采样器"), 1, 0)
        agrid.addWidget(self._sampler_combo, 1, 1)
        agrid.addWidget(QLabel("调度器"), 1, 2)
        agrid.addWidget(self._scheduler_combo, 1, 3)
        agrid.addWidget(QLabel("步数"), 2, 0)
        agrid.addWidget(self._steps_spin, 2, 1)
        agrid.addWidget(QLabel("CFG"), 2, 2)
        agrid.addWidget(self._cfg_spin, 2, 3)
        agrid.setColumnStretch(1, 1)
        agrid.setColumnStretch(3, 1)
        al.addLayout(agrid)

        self._krea_regional_chk = QCheckBox("Krea 2 区域防串 LoRA")
        al.addWidget(self._krea_regional_chk)
        self._style_text_chk = QCheckBox("沿用原图画风词")
        self._style_text_chk.setToolTip("只沿用当前勾选且权重大于零的 LoRA 记录的画风词。关闭后仍保留触发词。")
        al.addWidget(self._style_text_chk)

        self._lora_title = QLabel("继承的 LoRA")
        self._lora_title.setObjectName("Muted")
        al.addWidget(self._lora_title)
        self._lora_host = QVBoxLayout()
        self._lora_host.setSpacing(4)
        al.addLayout(self._lora_host)
        form.addWidget(self._adv_box)
        form.addStretch(1)

        # Progress bar + status
        self._progress_box = QFrame()
        self._progress_box.setObjectName("SubCard")
        self._progress_box.setVisible(False)
        pbl = QVBoxLayout(self._progress_box)
        pbl.setContentsMargins(8, 6, 8, 6)
        pbl.setSpacing(4)
        pr = QHBoxLayout()
        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        self._cancel_job_btn = QPushButton("取消")
        self._cancel_job_btn.setProperty("danger", True)
        self._cancel_job_btn.setProperty("compact", True)
        self._cancel_job_btn.clicked.connect(self._cancel_active_job)
        pr.addWidget(self._status_lbl, 1)
        pr.addWidget(self._cancel_job_btn)
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setFixedHeight(6)
        self._progress_bar.setTextVisible(False)
        pbl.addLayout(pr)
        pbl.addWidget(self._progress_bar)
        outer.addWidget(self._progress_box)

        # Footer action buttons
        foot = QFrame()
        foot.setObjectName("PaneFooter")
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(0, 8, 0, 0)
        fl.setSpacing(6)
        self._run_btn = QPushButton("开始局部重绘")
        self._run_btn.setProperty("primary", True)
        self._run_btn.setMinimumHeight(36)
        self._run_btn.clicked.connect(lambda: self._submit(queued=False))
        self._queue_btn = QPushButton("加入队列")
        self._queue_btn.setMinimumHeight(36)
        self._queue_btn.clicked.connect(lambda: self._submit(queued=True))
        close_btn = QPushButton("关闭")
        close_btn.setProperty("ghost", True)
        close_btn.setMinimumHeight(36)
        close_btn.clicked.connect(self.close)
        fl.addWidget(self._run_btn, 2)
        fl.addWidget(self._queue_btn, 1)
        fl.addWidget(close_btn)
        outer.addWidget(foot)

        return pane

    # ==================== STATE LOADING & SYNC ====================

    def _load_source_into_editor(self, params: dict, *, reset_mask: bool = True) -> None:
        self._inherited = params
        self._source_image_id = params["image_id"]
        src_path = self.app.image_file_path(self.pid, params["file"])
        w, h = self._canvas.load_image(src_path, reset_mask=reset_mask)
        rnd = int(params.get("inpaint_round") or 0) + 1
        self._src_title_lbl.setText(f"原图 {w}×{h} · 第 {rnd} 轮局部重绘")
        cp_lbl = (self._drawing_opts.get("diffusion_models") or {}).get(params["checkpoint"], {}).get("label") or params["checkpoint"]
        seed_txt = str(params["seed"]) if params.get("seed") is not None else "随机"
        self._src_meta_lbl.setText(
            f"{cp_lbl} · {params['sampler_name']} / {params['scheduler']} · CFG {params['cfg']} · "
            f"{len(params.get('loras') or [])} 个 LoRA · 原 seed {seed_txt}"
        )

        self._base_positive.setPlainText(params.get("positive") or "")
        self._negative.setPlainText(params.get("negative") or "")

        with QSignalBlocker(self._model_combo):
            idx = self._model_combo.findData(params["checkpoint"])
            if idx >= 0:
                self._model_combo.setCurrentIndex(idx)
        with QSignalBlocker(self._sampler_combo):
            idx = self._sampler_combo.findData(params["sampler_name"])
            if idx >= 0:
                self._sampler_combo.setCurrentIndex(idx)
        with QSignalBlocker(self._scheduler_combo):
            idx = self._scheduler_combo.findData(params["scheduler"])
            if idx >= 0:
                self._scheduler_combo.setCurrentIndex(idx)
        with QSignalBlocker(self._cfg_spin):
            self._cfg_spin.setValue(float(params["cfg"]))

        self._steps_manual = False
        rec_steps = inp_mod.recommended_steps(params["checkpoint"], self._denoise_spin.value(), params["steps"])
        with QSignalBlocker(self._steps_spin):
            self._steps_spin.setValue(rec_steps)

        self._krea_regional_chk.setChecked(bool(params.get("krea2_regional_lora")))
        self._style_text_chk.setChecked(True)
        fam = (self._drawing_opts.get("diffusion_models") or {}).get(params["checkpoint"], {}).get("family", "")
        self._sync_lora_options(fam)

        if params.get("seed") is not None:
            self._seed_edit.setText(str(params["seed"]))
        else:
            self._seed_edit.clear()
        self._sync_seed_mode()
        self._rebuild_lora_rows(params.get("loras") or [])
        self._sync_crop_visibility()
        self._sync_mask_buttons()

    def _sync_lora_options(self, family: str) -> None:
        rows = self._inherited.get("loras") or []
        self._krea_regional_chk.setVisible(
            family == "krea2" and any(row.get("region") not in (None, "", "global") for row in rows)
        )
        self._style_text_chk.setVisible(family == "krea2" and any(row.get("style_prompts") for row in rows))

    def _rebuild_lora_rows(self, loras: list[dict]) -> None:
        while self._lora_host.count():
            it = self._lora_host.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self._lora_rows.clear()
        if not loras:
            self._lora_title.setText("继承的 LoRA（无）")
            return
        self._lora_title.setText(f"继承的 LoRA（{len(loras)} 个）")
        for item in loras:
            row_w = QWidget()
            rl = QHBoxLayout(row_w)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(6)
            chk = QCheckBox(lora_display_name(item["file"]))
            chk.setChecked(True)
            chk.setToolTip(item["file"])
            sp = DecimalSpinBox()
            sp.setRange(0.0, 2.0)
            sp.setSingleStep(0.05)
            sp.setValue(float(item.get("weight", 0.7)))
            sp.setFixedWidth(78)
            rl.addWidget(chk, 1)
            rl.addWidget(sp)
            self._lora_host.addWidget(row_w)
            self._lora_rows.append((dict(item), chk, sp))

    def _select_tool(self, tool: str) -> None:
        self._canvas.set_tool(tool)
        t = tokens(current_theme())
        icons = {"brush": "brush", "smart_brush": "wand", "box": "rect-select", "eraser": "eraser", "pan": "hand"}
        for k, b in self._tool_btns.items():
            active = k == tool
            b.setProperty("active", active)
            b.setIcon(studio_icon(icons[k], t["accent_ink"] if active else t["muted"], 13))
            b.style().unpolish(b)
            b.style().polish(b)
        self._brush_opts.setVisible(tool in ("brush", "eraser"))
        self._box_opts.setVisible(tool == "box")
        if tool == "smart_brush":
            self._tool_hint_lbl.setText("轻点或划一笔自动识别目标 · Alt 扣减")
            self._tool_hint_lbl.setVisible(True)
        elif tool == "pan":
            self._tool_hint_lbl.setText("拖动画布 · 滚轮缩放 · 双击适应窗口")
            self._tool_hint_lbl.setVisible(True)
        else:
            self._tool_hint_lbl.setVisible(False)

    def _set_seg_busy(self, busy: bool, message: str = "") -> None:
        self._seg_busy = busy
        self._run_btn.setEnabled(not busy and not self._active_job_id)
        self._queue_btn.setEnabled(not busy and not self._active_job_id)
        for key, btn in self._auto_btns.items():
            btn.setEnabled((not busy) and bool(self._seg_caps.get(key)))
        if message:
            self._seg_status_lbl.setText(message)
            self._seg_status_lbl.setVisible(True)
        elif not busy:
            self._seg_status_lbl.setVisible(False)

    def _segment_async(self, work, on_ok, on_error) -> None:
        source_id = self._source_image_id

        def deliver(callback, value):
            if self._finished:
                self.app.action({"action": "inpaint_segment_release"})
            elif self._source_image_id != source_id:
                self._set_seg_busy(False)
            else:
                callback(value)

        self._seg_task = run_async(
            work, lambda result: deliver(on_ok, result), lambda error: deliver(on_error, error)
        )

    def _on_smart_box_drawn(self, x0: float, y0: float, x1: float, y1: float, subtract: bool) -> None:
        if self._seg_busy:
            return
        if not self._seg_caps.get("sam"):
            self._canvas.fill_rect(x0, y0, x1, y1, subtract=subtract)
            return
        self._set_seg_busy(True, "正在用 SAM 2.1 智能扣选框内目标…")
        box = [x0, y0, x1, y1]
        pid, src_id = self.pid, self._source_image_id

        def _work():
            return self.app.action({"action": "inpaint_segment_box", "project": pid, "image_id": src_id, "box": box})

        def _ok(res: dict):
            mode = "subtract" if subtract else "add"
            applied = self._canvas.apply_external_mask_bytes(res.get("mask_png_bytes") or b"", mode=mode)
            ms = res.get("ms", 0)
            if applied:
                verb = "扣减" if subtract else "选中"
                self._set_seg_busy(False, f"已智能{verb}框内目标（{ms:.0f} ms，可 Ctrl+Z 撤销或画笔微调）")
            else:
                self._canvas.fill_rect(x0, y0, x1, y1, subtract=subtract)
                self._set_seg_busy(False, "框内未识别到明确边缘，已改为直接填充选框")

        def _err(exc: str):
            self._canvas.fill_rect(x0, y0, x1, y1, subtract=subtract)
            self._set_seg_busy(False, f"智能扣图不可用，已填充矩形框：{exc}")

        self._segment_async(_work, _ok, _err)

    def _on_smart_stroke_drawn(self, points: list, subtract: bool) -> None:
        if self._seg_busy or not points:
            return
        self._set_seg_busy(True, "正在根据画笔位置自动识别目标…")
        pts = [[float(x), float(y)] for x, y in points]
        pid, src_id = self.pid, self._source_image_id

        def _work():
            return self.app.action({"action": "inpaint_segment_stroke", "project": pid, "image_id": src_id, "points": pts})

        def _ok(res: dict):
            mode = "subtract" if subtract else "add"
            applied = self._canvas.apply_external_mask_bytes(res.get("mask_png_bytes") or b"", mode=mode)
            ms = res.get("ms", 0)
            if applied:
                verb = "扣减" if subtract else "识别并选中"
                self._set_seg_busy(False, f"已{verb}目标区域（{ms:.0f} ms，可继续点划叠加或 Ctrl+Z 撤销）")
            else:
                self._set_seg_busy(False, "当前位置未识别到目标区域，可换位置再划一笔或改用框选")

        def _err(exc: str):
            self._set_seg_busy(False, f"智能识别失败：{exc}")

        self._segment_async(_work, _ok, _err)

    def _run_auto_detect(self, target: str) -> None:
        if self._seg_busy:
            return
        names = {"face": "面部", "hand": "手部", "person": "人物主体"}
        label = names.get(target, target)
        self._set_seg_busy(True, f"正在自动识别{label}（首次加载模型约需数秒）…")
        pid, src_id = self.pid, self._source_image_id

        def _work():
            return self.app.action({"action": "inpaint_segment_auto", "project": pid, "image_id": src_id, "target": target})

        def _ok(res: dict):
            cnt = int(res.get("count") or 0)
            ms = res.get("ms", 0)
            applied = self._canvas.apply_external_mask_bytes(res.get("mask_png_bytes") or b"", mode="add")
            if applied and cnt > 0:
                self._set_seg_busy(False, f"已自动识别 {cnt} 处{label}（{ms / 1000:.2f}s，可用画笔/橡皮擦微调）")
            else:
                self._set_seg_busy(False, f"画面中未检测到明显的{label}，建议改用「框选」或「智能笔」选中")

        def _err(exc: str):
            self._set_seg_busy(False, f"自动识别{label}失败：{exc}")

        self._segment_async(_work, _ok, _err)

    def _set_canvas_mode(self, idx: int) -> None:
        self._canvas_stack.setCurrentIndex(idx)
        for i, b in enumerate((self._edit_view_btn, self._compare_view_btn)):
            b.setProperty("active", i == idx)
            b.style().unpolish(b)
            b.style().polish(b)

    def _on_brush_size_changed(self, value: int) -> None:
        self._size_val.setText(f"{value} px")
        self._canvas.set_brush_size(value)

    def _on_brush_hard_changed(self, value: int) -> None:
        self._hard_val.setText(f"{value}%")
        self._canvas.set_brush_hardness(value)

    def _on_toggle_mask_vis(self, hidden: bool) -> None:
        self._canvas.set_mask_visible(not hidden)
        self._vis_btn.setText("显示" if hidden else "隐藏")
        self._vis_btn.setIcon(studio_icon("eye-off" if hidden else "eye", tokens()["muted"], 13))

    def _on_fit_clicked(self) -> None:
        if self._canvas_stack.currentIndex() == 0:
            self._canvas.fit_view()
        else:
            self._compare.fit_view()

    def _sync_mask_buttons(self) -> None:
        self._undo_btn.setEnabled(self._canvas.can_undo())
        self._redo_btn.setEnabled(self._canvas.can_redo())

    def _sync_crop_visibility(self) -> None:
        is_crop = (self._mode_combo.currentData() or "crop") == "crop"
        for w in (self._context_lbl, self._context_spin, self._crop_res_lbl, self._crop_res_combo):
            w.setVisible(is_crop)

    def _sync_seed_mode(self) -> None:
        is_fixed = (self._seed_mode_combo.currentData() or "random") == "fixed"
        self._seed_edit.setEnabled(is_fixed)

    def _toggle_orig_prompts(self, shown: bool) -> None:
        self._orig_prompt_box.setVisible(shown)
        self._orig_prompt_toggle.setIcon(studio_icon("chevron-down" if shown else "chevron-right", tokens()["muted"], 12))

    def _toggle_advanced(self, shown: bool) -> None:
        self._adv_box.setVisible(shown)
        self._adv_toggle.setIcon(studio_icon("chevron-down" if shown else "chevron-right", tokens()["muted"], 12))

    def _on_steps_manual(self) -> None:
        self._steps_manual = True

    def _on_denoise_changed(self, value: float) -> None:
        if self._steps_manual:
            return
        cp = str(self._model_combo.currentData() or self._inherited["checkpoint"])
        rec = inp_mod.recommended_steps(cp, value, self._inherited["steps"])
        with QSignalBlocker(self._steps_spin):
            self._steps_spin.setValue(rec)

    def _on_model_changed(self) -> None:
        cp = str(self._model_combo.currentData() or "")
        diff = self._drawing_opts.get("diffusion_models") or {}
        fam = (diff.get(cp) or {}).get("family", "")
        self._sync_lora_options(fam)
        if not self._steps_manual and cp:
            rec = inp_mod.recommended_steps(cp, self._denoise_spin.value())
            with QSignalBlocker(self._steps_spin):
                self._steps_spin.setValue(rec)

    def _apply_preset(self, key: str, *, auto_mask: bool = True) -> None:
        row = self._presets.get(key)
        if not row:
            return
        self._prompt_mode_combo.setCurrentIndex(max(0, self._prompt_mode_combo.findData(row["prompt_mode"])))
        self._inpaint_prompt.setPlainText(row["prompt"])
        self._mode_combo.setCurrentIndex(max(0, self._mode_combo.findData(row["mode"])))
        self._denoise_spin.setValue(float(row["denoise"]))
        self._feather_spin.setValue(int(row["mask_feather"]))
        self._expand_spin.setValue(int(row["mask_expand"]))
        self._context_spin.setValue(int(row["context_padding"]))
        self._crop_res_combo.setCurrentIndex(max(0, self._crop_res_combo.findData(row["crop_resolution"])))
        if auto_mask and not self._canvas.has_mask():
            if key == "face" and self._seg_caps.get("face"):
                self._run_auto_detect("face")
            elif key == "hand" and self._seg_caps.get("hand"):
                self._run_auto_detect("hand")
            elif key == "clothing" and self._seg_caps.get("sam"):
                self._select_tool("smart_brush")
                self._seg_status_lbl.setText("已切换智能笔：在服装上划一笔，或切换「框选」直接圈出服装")
                self._seg_status_lbl.setVisible(True)

    def _open_edit_presets(self) -> None:
        dlg = _EditPresetsDialog(self._presets, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            res = self.app.action({"action": "save_inpaint_presets", "presets": dlg.presets()})
            self._presets = res["presets"]
            for key, btn in self._preset_btns.items():
                btn.setText(self._presets[key]["label"])

    # ==================== SUBMISSION & RESULT MANAGEMENT ====================

    def _collect_request(self, *, queued: bool) -> dict[str, Any] | None:
        if not self._canvas.has_mask():
            QMessageBox.warning(self, "未绘制蒙版", "请先使用画笔在画布上涂抹需要局部重绘的区域。")
            return None
        seed_val = None
        if (self._seed_mode_combo.currentData() or "random") == "fixed":
            raw_seed = self._seed_edit.text().strip()
            if not raw_seed:
                QMessageBox.warning(self, "种子为空", "固定种子模式下请填写整数种子，或切换为随机种子。")
                return None
            try:
                seed_val = int(raw_seed)
                if not (0 <= seed_val < 2**53):
                    raise ValueError
            except ValueError:
                QMessageBox.warning(self, "种子无效", "种子须为 0 至 9007199254740991 的整数。")
                return None

        cp = str(self._model_combo.currentData() or self._inherited["checkpoint"])
        from ..lora_folders import matches as lora_matches

        loras = []
        for meta, chk, sp in self._lora_rows:
            if chk.isChecked() and lora_matches(meta["file"], cp):
                loras.append({
                    **meta,
                    "weight": round(float(sp.value()), 3),
                })

        req: dict[str, Any] = {
            "action": "queue_inpaint" if queued else "inpaint",
            "project": self.pid,
            "source_image_id": self._source_image_id,
            "mask_png_bytes": self._canvas.export_mask_png_bytes(),
            "checkpoint": cp,
            "mode": str(self._mode_combo.currentData() or "crop"),
            "prompt_mode": str(self._prompt_mode_combo.currentData() or "append"),
            "base_positive": self._base_positive.toPlainText(),
            "inpaint_prompt": self._inpaint_prompt.toPlainText(),
            "negative": self._negative.toPlainText(),
            "denoise": round(float(self._denoise_spin.value()), 3),
            "mask_feather": int(self._feather_spin.value()),
            "mask_expand": int(self._expand_spin.value()),
            "context_padding": int(self._context_spin.value()),
            "crop_resolution": str(self._crop_res_combo.currentData() or "auto"),
            "count": int(self._count_spin.value()),
            "sampler_name": str(self._sampler_combo.currentData() or self._inherited["sampler_name"]),
            "scheduler": str(self._scheduler_combo.currentData() or self._inherited["scheduler"]),
            "steps": int(self._steps_spin.value()),
            "cfg": round(float(self._cfg_spin.value()), 2),
            "loras": loras,
            "use_style_prompts": self._style_text_chk.isChecked(),
            "krea2_regional_lora": self._krea_regional_chk.isChecked(),
            "krea2_abliterated_encoder": bool(self._inherited.get("krea2_abliterated_encoder")),
            "delta_matte_skin": bool(self._inherited.get("delta_matte_skin", True)),
        }
        if seed_val is not None:
            req["seed"] = seed_val
        return req

    def _submit(self, *, queued: bool) -> None:
        if self._active_job_id:
            return
        req = self._collect_request(queued=queued)
        if req is None:
            return
        try:
            res = self.app.action(req)
        except Exception as exc:
            QMessageBox.warning(self, "提交失败", str(exc))
            return

        if queued:
            QMessageBox.information(self, "已加入队列", "局部重绘任务已加入夜间任务队列。")
            return

        jid = res["job"] if isinstance(res.get("job"), str) else (res.get("job") or {}).get("id", "")
        if jid:
            self._active_job_id = jid
            self._run_btn.setEnabled(False)
            self._queue_btn.setEnabled(False)
            self._progress_box.setVisible(True)
            self._progress_bar.setRange(0, 0)
            self._status_lbl.setText("正在启动局部重绘…")
            self._poll_timer.start()
            self.job_submitted.emit(jid)

    def _cancel_active_job(self) -> None:
        if not self._active_job_id:
            return
        try:
            self.app.action({"action": "cancel_job", "job": self._active_job_id, "confirm": True})
            self._status_lbl.setText("正在取消任务…")
        except Exception as exc:
            self._status_lbl.setText(f"取消失败：{exc}")

    def _poll_job(self) -> None:
        if not self._active_job_id:
            self._poll_timer.stop()
            return
        try:
            job = self.app.jobs.get(self._active_job_id)
        except Exception:
            return
        msg = job.get("message") or ""
        if msg:
            self._status_lbl.setText(msg)
        prog = job.get("progress")
        if isinstance(prog, dict) and prog.get("total"):
            self._progress_bar.setRange(0, int(prog["total"]))
            self._progress_bar.setValue(int(prog.get("completed") or 0))
        st = job.get("status")
        if st in ("done", "failed", "cancelled", "interrupted"):
            self._poll_timer.stop()
            self._active_job_id = None
            self._run_btn.setEnabled(True)
            self._queue_btn.setEnabled(True)
            if st == "done":
                self._progress_bar.setRange(0, 100)
                self._progress_bar.setValue(100)
                self._status_lbl.setText("局部重绘完成，已自动切换至滑动对比")
                self._load_job_results(job.get("result") or {})
                self.results_updated.emit()
            elif st == "cancelled":
                self._progress_box.setVisible(False)
                self._status_lbl.setText("任务已取消")
            else:
                self._progress_bar.setRange(0, 100)
                self._progress_bar.setValue(0)
                err = job.get("error") or msg or "局部重绘失败"
                self._status_lbl.setText(f"失败：{err}")
                QMessageBox.warning(self, "局部重绘失败", str(err))

    def _load_job_results(self, result: dict) -> None:
        batch_id = result.get("batch")
        if not batch_id:
            return
        state = self.app.images_state(self.pid).get("images") or {}
        batch = next((b for b in state.get("batches") or [] if b.get("id") == batch_id), None)
        if not batch or not batch.get("images"):
            return
        self._result_items = [
            {
                "id": im["id"],
                "path": self.app.image_file_path(self.pid, im["file"]),
                "seed": im.get("seed"),
            }
            for im in batch["images"]
        ]
        self._selected_result_idx = 0
        self._rebuild_candidate_buttons()
        self._result_bar.setVisible(True)
        self._compare_view_btn.setEnabled(True)
        self._select_result(0)
        self._set_canvas_mode(1)

    def _rebuild_candidate_buttons(self) -> None:
        while self._cand_box.count():
            it = self._cand_box.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self._cand_btns: list[QPushButton] = []
        for idx, _item in enumerate(self._result_items):
            b = QPushButton(f"候选 {idx + 1}")
            b.setProperty("pill", True)
            b.setProperty("active", idx == self._selected_result_idx)
            b.clicked.connect(lambda _=False, i=idx: self._select_result(i))
            self._cand_box.addWidget(b)
            self._cand_btns.append(b)

    def _select_result(self, idx: int) -> None:
        if not (0 <= idx < len(self._result_items)):
            return
        self._selected_result_idx = idx
        for i, b in enumerate(getattr(self, "_cand_btns", [])):
            b.setProperty("active", i == idx)
            b.style().unpolish(b)
            b.style().polish(b)
        item = self._result_items[idx]
        before_path = self.app.image_file_path(self.pid, self._inherited["file"])
        self._compare.set_images(before_path, item["path"])
        seed_txt = f"seed {item['seed']}" if item.get("seed") is not None else ""
        self._result_info_lbl.setText(f"第 {idx + 1}/{len(self._result_items)} 张 · {seed_txt}")

    def _continue_from_result(self) -> None:
        if not (0 <= self._selected_result_idx < len(self._result_items)):
            return
        chosen = self._result_items[self._selected_result_idx]
        try:
            next_params = self.app.action({"action": "inpaint_params", "project": self.pid, "image_id": chosen["id"]})
        except Exception as exc:
            QMessageBox.warning(self, "无法继续重绘", str(exc))
            return
        self._result_items = []
        self._result_bar.setVisible(False)
        self._compare_view_btn.setEnabled(False)
        self._set_canvas_mode(0)
        self._load_source_into_editor(next_params, reset_mask=True)

    def _save_selected_result(self) -> None:
        if not (0 <= self._selected_result_idx < len(self._result_items)):
            return
        src = self._result_items[self._selected_result_idx]["path"]
        if not src.is_file():
            return
        default_name = f"LocalDraw-Inpaint-{src.parent.name[:10]}-{src.stem}.png"
        dest, _ = QFileDialog.getSaveFileName(self, "另存局部重绘结果", default_name, "PNG 图片 (*.png)")
        if dest:
            shutil.copy2(src, dest)

    def done(self, result: int) -> None:
        if self._active_job_id:
            ans = QMessageBox.question(
                self,
                "局部重绘运行中",
                "当前局部重绘仍在进行中，关闭窗口将保持任务在后台运行（完成后会出现在画廊）。确认关闭？",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._finished = True
        self._poll_timer.stop()
        if not self._seg_busy:
            self.app.action({"action": "inpaint_segment_release"})
        super().done(result)
