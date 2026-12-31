from __future__ import annotations

import math

from PySide6.QtCore import QLineF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

PLAYHEAD_COLOR = QColor(220, 38, 38, 225)
PLAYHEAD_WIDTH = 2.0
CANVAS_MARGIN_X = 8.0
CANVAS_MARGIN_Y = 4.0


class ScoreCanvas(QWidget):
    """창 크기에 비례해 Aspect-Fit으로 확대·축소되는 60fps 연속 스크롤 악보 캔버스."""

    zoom_requested = Signal(float)  # +1.0 확대(마디 수 감소), -1.0 축소(마디 수 증가)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source_pixmap = QPixmap()
        self._crop_left = 0.0
        self._crop_width = 1.0
        self._playhead_full_x: float | None = None
        self._last_frame_key: tuple[int, float, float, float | None] | None = None
        self._virtual_strip = None
        self._base_pixmap = QPixmap()
        self._alt_pixmaps: dict[int, QPixmap] = {}
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(480, 180)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def set_virtual_strip(self, virtual_strip, base_pixmap: QPixmap, alt_pixmaps: dict[int, QPixmap]) -> None:
        self._virtual_strip = virtual_strip
        self._base_pixmap = base_pixmap
        self._alt_pixmaps = alt_pixmaps
        self._last_frame_key = None
        self.update()

    def set_frame(
        self,
        source_pixmap: QPixmap,
        crop_left: float,
        crop_width: float,
        playhead_full_x: float | None,
    ) -> None:
        if playhead_full_x is not None and not math.isfinite(playhead_full_x):
            playhead_full_x = None

        frame_key = (
            int(source_pixmap.cacheKey()),
            round(float(crop_left), 3),
            round(max(1.0, float(crop_width)), 3),
            None if playhead_full_x is None else round(float(playhead_full_x), 3),
        )
        if frame_key == self._last_frame_key:
            return

        self._source_pixmap = source_pixmap
        self._crop_left = float(crop_left)
        self._crop_width = max(1.0, float(crop_width))
        self._playhead_full_x = None if playhead_full_x is None else float(playhead_full_x)
        self._last_frame_key = frame_key
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                self.zoom_requested.emit(1.0 if delta > 0 else -1.0)
                event.accept()
                return
        super().wheelEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(255, 255, 255))

            if self._source_pixmap.isNull() or self._crop_width <= 0:
                return

            src_w = self._crop_width
            src_h = float(self._source_pixmap.height())
            if src_h <= 0:
                return

            avail_w = max(1.0, float(self.width()) - 2.0 * CANVAS_MARGIN_X)
            avail_h = max(1.0, float(self.height()) - 2.0 * CANVAS_MARGIN_Y)

            scale = min(avail_w / src_w, avail_h / src_h)
            draw_w = src_w * scale
            draw_h = src_h * scale
            offset_x = (float(self.width()) - draw_w) * 0.5
            offset_y = (float(self.height()) - draw_h) * 0.5

            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            if self._virtual_strip is not None and self._virtual_strip.enabled:
                view_left = self._crop_left
                view_right = self._crop_left + src_w
                for seg in self._virtual_strip.segments:
                    if seg.dst_right <= view_left:
                        continue
                    if seg.dst_left >= view_right:
                        break
                    vis_l = max(view_left, seg.dst_left)
                    vis_r = min(view_right, seg.dst_right)
                    vis_w = vis_r - vis_l
                    if vis_w <= 0.0:
                        continue
                    src_l = seg.src_left + (vis_l - seg.dst_left)
                    dst_x0 = offset_x + (vis_l - view_left) * scale
                    dst_x1 = offset_x + (vis_r - view_left) * scale
                    seg_pix = self._alt_pixmaps.get(seg.pass_no, self._base_pixmap)
                    painter.drawPixmap(
                        QRectF(dst_x0, offset_y, dst_x1 - dst_x0, draw_h),
                        seg_pix,
                        QRectF(src_l, 0.0, vis_w, src_h),
                    )
                    if seg.is_jump_boundary and view_left <= seg.dst_left <= view_right:
                        bx = offset_x + (seg.dst_left - view_left) * scale
                        painter.save()
                        pen = painter.pen()
                        pen.setColor(QColor(55, 115, 220, 150))
                        pen.setWidthF(2.0)
                        pen.setStyle(Qt.PenStyle.DashLine)
                        painter.setPen(pen)
                        painter.drawLine(int(round(bx)), int(round(offset_y)), int(round(bx)), int(round(offset_y + draw_h)))
                        painter.restore()
            else:
                src_rect = QRectF(self._crop_left, 0.0, src_w, src_h)
                dst_rect = QRectF(offset_x, offset_y, draw_w, draw_h)
                painter.drawPixmap(dst_rect, self._source_pixmap, src_rect)

            if self._playhead_full_x is not None:
                rel_x = self._playhead_full_x - self._crop_left
                if -2.0 <= rel_x <= src_w + 2.0:
                    local_x = offset_x + min(src_w, max(0.0, rel_x)) * scale
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    pen = QPen(PLAYHEAD_COLOR)
                    pen.setWidthF(max(PLAYHEAD_WIDTH, min(3.5, PLAYHEAD_WIDTH * scale)))
                    pen.setCosmetic(True)
                    painter.setPen(pen)
                    painter.drawLine(QLineF(local_x, offset_y, local_x, offset_y + draw_h))
        finally:
            painter.end()