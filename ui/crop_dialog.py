from __future__ import annotations

from PySide6.QtCore import Qt, QRectF, Signal
from PySide6.QtGui import QPixmap, QPen, QColor
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QListWidget, QGraphicsView, QGraphicsScene, QGraphicsRectItem,
    QSplitter, QMessageBox, QWidget
)

from .pdf_document import PdfDocument, RENDER_SCALE


class SelectablePdfView(QGraphicsView):
    selection_made = Signal(QRectF)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setRenderHints(self.renderHints())
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self._start = None
        self._rubber: QGraphicsRectItem | None = None
        self._pixmap_item = None

    def set_page_image(self, image):
        scene = self.scene()
        scene.clear()
        self._rubber = None
        self._pixmap_item = scene.addPixmap(QPixmap.fromImage(image))
        scene.setSceneRect(self._pixmap_item.boundingRect())
        self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._pixmap_item is not None:
            self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._pixmap_item is not None:
            self._start = self.mapToScene(event.position().toPoint())
            if self._rubber is not None:
                self.scene().removeItem(self._rubber)
            self._rubber = self.scene().addRect(
                QRectF(self._start, self._start),
                QPen(QColor("#e34b4b"), 3 / max(self.transform().m11(), 0.01)),
            )
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._start is not None and self._rubber is not None:
            current = self.mapToScene(event.position().toPoint())
            rect = QRectF(self._start, current).normalized()
            self._rubber.setRect(rect)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._start is not None:
            end = self.mapToScene(event.position().toPoint())
            rect = QRectF(self._start, end).normalized()
            self._start = None
            if rect.width() > 12 and rect.height() > 12:
                self.selection_made.emit(rect)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class MeasureCropDialog(QDialog):
    """Lets the user drag one rectangle around each measure, in score order."""

    def __init__(self, pdf: PdfDocument, existing: list[dict] | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("마디 영역 지정")
        self.resize(1180, 800)
        self.pdf = pdf
        self.regions: list[dict] = [dict(item) for item in (existing or [])]
        self._last_selection: QRectF | None = None

        root = QVBoxLayout(self)
        help_label = QLabel(
            "악보에서 마디 하나를 드래그해 선택한 뒤 ‘마디 추가’를 누르세요. "
            "곡의 진행 순서대로 지정하면 됩니다. 한 마디에 TAB/오선이 모두 들어가도록 선택하세요."
        )
        help_label.setWordWrap(True)
        root.addWidget(help_label)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        page_row = QHBoxLayout()
        page_row.addWidget(QLabel("PDF 페이지"))
        self.page_combo = QComboBox()
        for i in range(pdf.page_count):
            self.page_combo.addItem(f"{i + 1}페이지", i)
        self.page_combo.currentIndexChanged.connect(self._load_page)
        page_row.addWidget(self.page_combo)
        page_row.addStretch(1)
        left_layout.addLayout(page_row)
        self.view = SelectablePdfView()
        self.view.selection_made.connect(self._selection_changed)
        left_layout.addWidget(self.view, 1)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(QLabel("추가된 마디 (위에서부터 재생 순서)"))
        self.list_widget = QListWidget()
        right_layout.addWidget(self.list_widget, 1)
        btn_row = QHBoxLayout()
        self.add_btn = QPushButton("마디 추가")
        self.add_btn.clicked.connect(self._add_measure)
        self.undo_btn = QPushButton("마지막 삭제")
        self.undo_btn.clicked.connect(self._remove_last)
        btn_row.addWidget(self.add_btn)
        btn_row.addWidget(self.undo_btn)
        right_layout.addLayout(btn_row)
        splitter.addWidget(right)
        splitter.setSizes([850, 300])

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        cancel = QPushButton("취소")
        cancel.clicked.connect(self.reject)
        done = QPushButton("지정 완료")
        done.clicked.connect(self.accept)
        bottom.addWidget(cancel)
        bottom.addWidget(done)
        root.addLayout(bottom)

        self._load_page()
        self._refresh_list()

    def _load_page(self, *_):
        page_index = self.page_combo.currentData()
        if page_index is None:
            page_index = 0
        image = self.pdf.render_page(int(page_index), RENDER_SCALE)
        self.view.set_page_image(image)
        self._last_selection = None

    def _selection_changed(self, rect: QRectF):
        self._last_selection = rect

    def _add_measure(self):
        if self._last_selection is None:
            QMessageBox.information(self, "영역 선택", "먼저 악보에서 마디 영역을 드래그해 선택하세요.")
            return
        rect = self._last_selection.normalized()
        page_index = int(self.page_combo.currentData())
        self.regions.append({
            "page": page_index,
            "rect": [round(rect.x()), round(rect.y()), round(rect.width()), round(rect.height())],
            "start_time": None,
        })
        self._last_selection = None
        self._refresh_list()

    def _remove_last(self):
        if self.regions:
            self.regions.pop()
            self._refresh_list()

    def _refresh_list(self):
        self.list_widget.clear()
        for i, region in enumerate(self.regions, 1):
            self.list_widget.addItem(f"{i:02d} 마디  ·  {region['page'] + 1}페이지")

    def get_regions(self) -> list[dict]:
        return [dict(item) for item in self.regions]
