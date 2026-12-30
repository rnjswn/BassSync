from __future__ import annotations

from pathlib import Path
from typing import Optional

import pymupdf
from PySide6.QtGui import QImage
from PySide6.QtCore import QRect


RENDER_SCALE = 2.0


class PdfDocument:
    """Small PyMuPDF wrapper; coordinates are stored in rendered-image pixels."""

    def __init__(self, path: str | Path):
        self.path = str(Path(path).resolve())
        self._doc = pymupdf.open(self.path)
        if len(self._doc) == 0:
            raise ValueError("PDF에 페이지가 없습니다.")
        self._cache: dict[tuple[int, float], QImage] = {}

    @property
    def page_count(self) -> int:
        return len(self._doc)

    def render_page(self, page_index: int, scale: float = RENDER_SCALE) -> QImage:
        if not 0 <= page_index < self.page_count:
            raise IndexError("PDF 페이지 번호가 범위를 벗어났습니다.")
        key = (page_index, scale)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        page = self._doc.load_page(page_index)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        image = QImage(
            pix.samples,
            pix.width,
            pix.height,
            pix.stride,
            QImage.Format.Format_RGB888,
        ).copy()
        self._cache[key] = image
        return image

    def crop_measure(self, page_index: int, rect: list[float] | tuple[float, ...]) -> QImage:
        page_image = self.render_page(page_index, RENDER_SCALE)
        x, y, width, height = [int(round(float(v))) for v in rect]
        bounds = QRect(0, 0, page_image.width(), page_image.height())
        crop_rect = QRect(x, y, width, height).intersected(bounds)
        if crop_rect.isEmpty():
            raise ValueError("마디 영역이 비어 있습니다. PDF에서 다시 선택해 주세요.")
        return page_image.copy(crop_rect)

    def close(self) -> None:
        try:
            self._doc.close()
        except Exception:
            pass
