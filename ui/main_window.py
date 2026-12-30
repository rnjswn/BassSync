from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap, QImage, QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QFrame,
    QLabel, QPushButton, QFileDialog, QLineEdit, QComboBox, QSplitter,
    QTableWidget, QTableWidgetItem, QMessageBox, QHeaderView, QAbstractItemView,
    QSizePolicy, QGroupBox
)

from .pdf_document import PdfDocument
from .crop_dialog import MeasureCropDialog
from .youtube_player import YouTubePlayerWidget
from .timing_data import TimingData, TimingDataError

APP_TITLE = "BassSync - PDF/TAB 실시간 싱크"
BASE_DIR = Path(__file__).resolve().parents[1]
BASS_ROOT = BASE_DIR.parent
DEFAULT_PDF = BASS_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
DEFAULT_MAP_JSON = BASS_ROOT / "tab_measure_mapping" / "tab_measure_map.json"
DEFAULT_TIMING_JSON = BASS_ROOT / "tab_timing" / "tab_timing.json"


def extract_video_id(text: str) -> str | None:
    value = text.strip()
    if not value:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    parsed = urlparse(value if "://" in value else "https://" + value)
    host = (parsed.netloc or "").lower().split(":")[0]
    if host.endswith("youtu.be"):
        candidate = parsed.path.strip("/").split("/")[0]
        return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else None
    if "youtube.com" in host:
        query_id = parse_qs(parsed.query).get("v", [None])[0]
        if query_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", query_id):
            return query_id
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in {"embed", "shorts", "live"}:
            candidate = parts[1]
            return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else None
    return None


def format_time(seconds: float | None) -> str:
    if seconds is None:
        return "미설정"
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}.{int((seconds % 1) * 10)}"


class MeasureCard(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("measureCard")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.title = QLabel("마디")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setStyleSheet("font-weight: 700; font-size: 15px; padding: 4px;")
        self.image = QLabel("마디 영역을 지정하세요")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumSize(160, 120)
        self.image.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.image.setStyleSheet("background: #17191d; color: #b7bec8; border-radius: 4px;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.addWidget(self.title)
        layout.addWidget(self.image, 1)
        self._source: QImage | None = None
        self.set_active(False)

    def set_content(self, index: int, image: QImage | None, active: bool):
        self.title.setText(f"{index + 1}마디" if image is not None else "—")
        self._source = image
        if image is None:
            self.image.setPixmap(QPixmap())
            self.image.setText("이후 마디 없음")
        else:
            self.image.setText("")
            self._rescale()
        self.set_active(active)

    def _rescale(self):
        if self._source is None:
            return
        pix = QPixmap.fromImage(self._source)
        scaled = pix.scaled(
            self.image.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.image.setPixmap(scaled)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def set_active(self, active: bool):
        if active:
            self.setStyleSheet(
                "QFrame#measureCard { background:#202b3a; border:3px solid #4f9cf9; border-radius:8px; }"
            )
            self.title.setStyleSheet("font-weight:800; font-size:16px; color:#8fc1ff; padding:4px;")
        else:
            self.setStyleSheet(
                "QFrame#measureCard { background:#24272d; border:1px solid #4a4f58; border-radius:8px; }"
            )
            self.title.setStyleSheet("font-weight:600; font-size:15px; color:#e5e7eb; padding:4px;")


class ScoreDisplay(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(6, 6, 6, 6)
        self.grid.setSpacing(10)
        self.cards: list[MeasureCard] = []
        self.images: list[QImage] = []
        self.window_count = 4
        self.current_index = 0
        self._build_cards()

    def _build_cards(self):
        while self.grid.count():
            item = self.grid.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()
        self.cards = []
        for i in range(self.window_count):
            card = MeasureCard()
            self.cards.append(card)
            if self.window_count == 2:
                row, col = 0, i
            else:
                row, col = i // 2, i % 2
            self.grid.addWidget(card, row, col)
        self.grid.setRowStretch(0, 1)
        self.grid.setColumnStretch(0, 1)
        if self.window_count == 4:
            self.grid.setRowStretch(1, 1)
            self.grid.setColumnStretch(1, 1)
        else:
            self.grid.setColumnStretch(1, 1)

    def set_window_count(self, count: int):
        if count not in (2, 4) or count == self.window_count:
            return
        self.window_count = count
        self._build_cards()
        self.refresh()

    def set_images(self, images: list[QImage]):
        self.images = images
        self.current_index = 0
        self.refresh()

    def set_measure_image(self, index: int, image: QImage):
        if not 0 <= index < len(self.images):
            return
        self.images[index] = image
        if self.current_index <= index < self.current_index + self.window_count:
            self.refresh()

    def set_current_index(self, index: int):
        index = max(0, min(index, max(0, len(self.images) - 1)))
        if index != self.current_index:
            self.current_index = index
            self.refresh()

    def refresh(self):
        for offset, card in enumerate(self.cards):
            index = self.current_index + offset
            image = self.images[index] if index < len(self.images) else None
            card.set_content(index, image, offset == 0 and image is not None)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(1500, 940)
        self.setMinimumSize(1100, 720)

        self.pdf: PdfDocument | None = None
        self.pdf_path: str | None = None
        self.measure_regions: list[dict] = []
        self.measure_images: list[QImage] = []
        self.video_id: str | None = None
        self.current_time = -1.0
        self.current_measure_index = 0
        self._updating_table = False
        self.timing_data: TimingData | None = None
        self.timing_json_path: str | None = None
        self.map_json_path: str | None = None
        self.base_measure_images: list[QImage] = []
        self._highlight_measure_index: int | None = None
        self._active_event_ids: tuple[str, ...] = ()

        self.player = YouTubePlayerWidget(self)
        self._build_ui()
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(250)
        self.poll_timer.timeout.connect(self._poll_player_time)
        self.poll_timer.start()

    def _build_ui(self):
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(10, 10, 10, 10)
        root_layout.setSpacing(8)

        file_row = QHBoxLayout()
        self.load_pdf_btn = QPushButton("PDF 열기")
        self.load_pdf_btn.clicked.connect(self.open_pdf)
        self.crop_btn = QPushButton("마디 영역 지정")
        self.crop_btn.clicked.connect(self.open_crop_editor)
        self.save_btn = QPushButton("프로젝트 저장")
        self.save_btn.clicked.connect(self.save_project)
        self.open_project_btn = QPushButton("프로젝트 열기")
        self.open_project_btn.clicked.connect(self.open_project)
        self.load_timing_btn = QPushButton("타이밍 데이터 연결")
        self.load_timing_btn.clicked.connect(self.choose_timing_data)
        file_row.addWidget(self.load_pdf_btn)
        file_row.addWidget(self.crop_btn)
        file_row.addWidget(self.load_timing_btn)
        file_row.addWidget(self.save_btn)
        file_row.addWidget(self.open_project_btn)
        file_row.addStretch(1)
        file_row.addWidget(QLabel("표시 마디 수"))
        self.window_combo = QComboBox()
        self.window_combo.addItem("2마디", 2)
        self.window_combo.addItem("4마디", 4)
        self.window_combo.setCurrentIndex(1)
        self.window_combo.currentIndexChanged.connect(self._change_window)
        file_row.addWidget(self.window_combo)
        root_layout.addLayout(file_row)

        video_row = QHBoxLayout()
        video_row.addWidget(QLabel("YouTube 영상 주소"))
        self.video_input = QLineEdit()
        self.video_input.setPlaceholderText("https://www.youtube.com/watch?v=영상ID")
        self.video_input.returnPressed.connect(self.load_youtube)
        self.load_video_btn = QPushButton("영상 불러오기")
        self.load_video_btn.clicked.connect(self.load_youtube)
        video_row.addWidget(self.video_input, 1)
        video_row.addWidget(self.load_video_btn)
        root_layout.addLayout(video_row)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root_layout.addWidget(splitter, 1)

        score_panel = QWidget()
        score_layout = QVBoxLayout(score_panel)
        score_layout.setContentsMargins(0, 0, 0, 0)
        title_row = QHBoxLayout()
        self.score_title = QLabel("악보를 열고 마디 영역을 지정하세요")
        self.score_title.setStyleSheet("font-size:16px; font-weight:700;")
        self.progress_label = QLabel("재생 위치: --:--.-")
        self.progress_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        title_row.addWidget(self.score_title, 1)
        title_row.addWidget(self.progress_label)
        score_layout.addLayout(title_row)
        self.note_label = QLabel("현재 연주: 타이밍 데이터가 연결되지 않았습니다.")
        self.note_label.setStyleSheet(
            "font-size:14px; font-weight:700; color:#ffd166; padding:4px 8px; "
            "background:#29251c; border:1px solid #66552b; border-radius:5px;"
        )
        score_layout.addWidget(self.note_label)
        self.score_display = ScoreDisplay()
        score_layout.addWidget(self.score_display, 1)
        splitter.addWidget(score_panel)

        side_panel = QWidget()
        side_panel.setMinimumWidth(500)
        side_layout = QVBoxLayout(side_panel)
        side_layout.setContentsMargins(0, 0, 0, 0)

        player_group = QGroupBox("노래 재생")
        player_layout = QVBoxLayout(player_group)
        player_layout.addWidget(self.player)
        control_row = QHBoxLayout()
        self.back_btn = QPushButton("−5초")
        self.back_btn.clicked.connect(lambda: self._seek_relative(-5))
        self.play_btn = QPushButton("재생")
        self.play_btn.clicked.connect(self.player.play)
        self.pause_btn = QPushButton("일시정지")
        self.pause_btn.clicked.connect(self.player.pause)
        self.forward_btn = QPushButton("+5초")
        self.forward_btn.clicked.connect(lambda: self._seek_relative(5))
        control_row.addWidget(self.back_btn)
        control_row.addWidget(self.play_btn)
        control_row.addWidget(self.pause_btn)
        control_row.addWidget(self.forward_btn)
        player_layout.addLayout(control_row)
        side_layout.addWidget(player_group)

        sync_group = QGroupBox("마디별 싱크 설정")
        sync_layout = QVBoxLayout(sync_group)
        sync_help = QLabel(
            "타이밍 JSON을 연결하면 BPM과 악보 박자를 기준으로 77개 마디의 시작 시간이 자동 입력됩니다. "
            "음원 인트로나 싱크 차이가 있으면 실제 마디가 시작되는 순간 해당 행을 선택하고 "
            "‘현재 시간 지정’을 눌러 보정하세요. 재생 중 현재 프렛 숫자가 악보에서 강조됩니다."
        )
        sync_help.setWordWrap(True)
        sync_layout.addWidget(sync_help)
        self.sync_table = QTableWidget(0, 2)
        self.sync_table.setHorizontalHeaderLabels(["마디", "시작 시간(초)"])
        self.sync_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.sync_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.sync_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.sync_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.sync_table.itemChanged.connect(self._sync_cell_changed)
        sync_layout.addWidget(self.sync_table, 1)
        sync_buttons = QHBoxLayout()
        self.set_time_btn = QPushButton("선택 마디에 현재 시간 지정")
        self.set_time_btn.clicked.connect(self.set_selected_measure_time)
        self.clear_time_btn = QPushButton("시간 지우기")
        self.clear_time_btn.clicked.connect(self.clear_selected_measure_time)
        sync_buttons.addWidget(self.set_time_btn)
        sync_buttons.addWidget(self.clear_time_btn)
        sync_layout.addLayout(sync_buttons)
        side_layout.addWidget(sync_group, 1)
        splitter.addWidget(side_panel)
        splitter.setSizes([930, 540])

        bottom = QHBoxLayout()
        self.prev_measure_btn = QPushButton("이전 마디")
        self.prev_measure_btn.clicked.connect(lambda: self._move_measure(-1))
        self.next_measure_btn = QPushButton("다음 마디")
        self.next_measure_btn.clicked.connect(lambda: self._move_measure(1))
        self.status_label = QLabel("준비됨 · PDF를 열고 마디 영역을 지정하세요.")
        bottom.addWidget(self.prev_measure_btn)
        bottom.addWidget(self.next_measure_btn)
        bottom.addWidget(self.status_label, 1)
        root_layout.addLayout(bottom)

        self.setCentralWidget(root)
        self.setStyleSheet("""
            QMainWindow, QWidget { background:#1b1d22; color:#e8eaf0; }
            QLineEdit, QTableWidget, QComboBox { background:#282c34; color:#f1f3f5; border:1px solid #555d69; padding:5px; }
            QPushButton { background:#343b46; border:1px solid #596575; border-radius:5px; padding:7px 10px; }
            QPushButton:hover { background:#465365; }
            QGroupBox { border:1px solid #4a515c; border-radius:6px; margin-top:9px; padding-top:8px; font-weight:600; }
            QGroupBox::title { subcontrol-origin:margin; left:10px; padding:0 4px; }
            QHeaderView::section { background:#343b46; color:#eef; padding:5px; border:1px solid #515966; }
        """)

    def open_pdf(self):
        preferred_dir = Path(r"D:\Bass\scores")
        start_dir = str(preferred_dir) if preferred_dir.exists() else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, "PDF 악보 선택", start_dir, "PDF 파일 (*.pdf)")
        if not path:
            return
        try:
            self._load_pdf_path(path)
            self.measure_regions = []
            self.measure_images = []
            self.base_measure_images = []
            self.current_measure_index = 0
            self.timing_data = None
            self.timing_json_path = None
            self.map_json_path = None
            self._highlight_measure_index = None
            self._active_event_ids = ()
            self._refresh_sync_table()
            self.score_display.set_images([])
            self.score_title.setText(Path(path).name)
            if self._try_load_default_timing():
                self.status_label.setText(
                    f"타이밍 데이터 연결 완료 · {len(self.measure_regions)}개 마디를 자동 등록했습니다."
                )
            else:
                self.status_label.setText(
                    "PDF를 열었습니다. ‘타이밍 데이터 연결’을 누르거나 ‘마디 영역 지정’을 사용하세요."
                )
        except Exception as exc:
            QMessageBox.critical(self, "PDF 열기 실패", str(exc))

    def _load_pdf_path(self, path: str):
        if self.pdf is not None:
            self.pdf.close()
        self.pdf = PdfDocument(path)
        self.pdf_path = str(Path(path).resolve())

    def open_crop_editor(self):
        if self.pdf is None:
            QMessageBox.information(self, "PDF 필요", "먼저 PDF 악보를 열어 주세요.")
            return
        dialog = MeasureCropDialog(self.pdf, self.measure_regions, self)
        if dialog.exec():
            self.measure_regions = dialog.get_regions()
            if self.measure_regions and self.measure_regions[0].get("start_time") is None:
                self.measure_regions[0]["start_time"] = 0.0
            self.current_measure_index = 0
            self._highlight_measure_index = None
            self._active_event_ids = ()
            self._rebuild_measure_images()
            self._refresh_sync_table()
            self._highlight_sync_row(0)
            self.status_label.setText(f"총 {len(self.measure_regions)}개 마디 영역을 등록했습니다.")

    def _rebuild_measure_images(self):
        if self.pdf is None:
            return
        images: list[QImage] = []
        cleaned = []
        for region in self.measure_regions:
            try:
                image = self.pdf.crop_measure(int(region["page"]), region["rect"])
                images.append(image)
                cleaned.append(region)
            except Exception as exc:
                QMessageBox.warning(self, "마디 영역 오류", f"마디 {len(images) + 1}: {exc}")
        self.measure_regions = cleaned
        self.base_measure_images = [image.copy() for image in images]
        self.measure_images = [image.copy() for image in images]
        self.current_measure_index = 0
        self._highlight_measure_index = None
        self._active_event_ids = ()
        self.score_display.set_images(self.measure_images)
        self.score_title.setText(f"{Path(self.pdf_path).name}  ·  {len(images)}마디 등록")

    def _try_load_default_timing(self) -> bool:
        """Automatically connect the generated timing/map files for this PDF."""
        if not self.pdf_path:
            return False
        if not DEFAULT_TIMING_JSON.exists() or not DEFAULT_MAP_JSON.exists():
            return False
        try:
            self._load_timing_files(DEFAULT_TIMING_JSON, DEFAULT_MAP_JSON)
            return True
        except Exception as exc:
            self.timing_data = None
            self.timing_json_path = None
            self.map_json_path = None
            QMessageBox.warning(self, "타이밍 자동 연결 실패", str(exc))
            return False

    def choose_timing_data(self):
        if not self.pdf_path:
            QMessageBox.information(self, "PDF 필요", "먼저 Hikoutei PDF를 열어 주세요.")
            return

        start_dir = str(DEFAULT_TIMING_JSON.parent) if DEFAULT_TIMING_JSON.parent.exists() else str(Path(self.pdf_path).parent)
        timing_path, _ = QFileDialog.getOpenFileName(
            self, "TAB 타이밍 JSON 선택", start_dir, "JSON 파일 (*.json)"
        )
        if not timing_path:
            return

        candidate_map = DEFAULT_MAP_JSON
        if not candidate_map.exists():
            candidate_map = Path(timing_path).parent.parent / "tab_measure_mapping" / "tab_measure_map.json"
        if candidate_map.exists():
            map_path = str(candidate_map)
        else:
            map_path, _ = QFileDialog.getOpenFileName(
                self,
                "마디 매핑 JSON 선택",
                str(Path(timing_path).parent),
                "JSON 파일 (*.json)",
            )
            if not map_path:
                return

        try:
            self._load_timing_files(Path(timing_path), Path(map_path))
            self.status_label.setText(
                f"타이밍 연결 완료 · 프렛 {self.timing_data.timing.get('fret_event_count', 0)}개 · "
                f"{len(self.measure_regions)}마디"
            )
        except Exception as exc:
            QMessageBox.critical(self, "타이밍 연결 실패", str(exc))

    def _load_timing_files(self, timing_path: Path, map_path: Path):
        if self.pdf_path is None:
            raise RuntimeError("먼저 PDF를 열어 주세요.")
        data = TimingData(
            self.pdf_path,
            timing_path,
            map_path,
            render_scale=2.0,
        )
        if self.pdf is None:
            self._load_pdf_path(self.pdf_path)

        self.timing_data = data
        self.timing_json_path = str(Path(timing_path).resolve())
        self.map_json_path = str(Path(map_path).resolve())
        self.measure_regions = [dict(region) for region in data.regions]
        self.current_measure_index = 0
        self._rebuild_measure_images()
        self._refresh_sync_table()
        self._highlight_sync_row(0)
        self.note_label.setText(
            f"타이밍 연결됨 · BPM {data.timing.get('tempo_bpm', '?')} · "
            f"프렛 {data.timing.get('fret_event_count', 0)}개"
        )

    def _make_highlight_image(self, measure_index: int, event_ids: list[str]) -> QImage:
        if not (0 <= measure_index < len(self.base_measure_images)):
            return QImage()
        image = self.base_measure_images[measure_index].copy()
        if self.timing_data is None or not event_ids:
            return image

        region = self.measure_regions[measure_index]
        rect = region["rect"]
        crop_x = float(rect[0])
        crop_y = float(rect[1])
        scale = self.timing_data.render_scale
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor("#ffd166"))
        pen.setWidth(3)
        painter.setPen(pen)
        painter.setBrush(QColor(255, 209, 102, 65))

        for event_id in event_ids:
            event = self.timing_data.get_event(event_id)
            if not event:
                continue
            bbox = event.get("bbox") or {}
            if not all(key in bbox for key in ("x0", "y0", "x1", "y1")):
                continue
            left = float(bbox["x0"]) * scale - crop_x - 2.0
            top = float(bbox["y0"]) * scale - crop_y - 2.0
            right = float(bbox["x1"]) * scale - crop_x + 2.0
            bottom = float(bbox["y1"]) * scale - crop_y + 2.0
            if right <= 0 or bottom <= 0 or left >= image.width() or top >= image.height():
                continue
            from PySide6.QtCore import QRectF
            painter.drawRoundedRect(QRectF(left, top, right - left, bottom - top), 3.0, 3.0)

        painter.end()
        return image

    def _update_note_highlight(self, measure_index: int, seconds: float):
        if self.timing_data is None or not (0 <= measure_index < len(self.measure_regions)):
            self.note_label.setText("현재 연주: 타이밍 데이터가 연결되지 않았습니다.")
            return

        region = self.measure_regions[measure_index]
        measure_no = int(region.get("measure_no", measure_index + 1))
        measure_start = region.get("start_time")
        if measure_start is None:
            self.note_label.setText(f"현재 연주: {measure_no}마디 시작 시간이 지정되지 않았습니다.")
            return

        local_seconds = float(seconds) - float(measure_start)
        active_items = self.timing_data.get_active_items(measure_no, local_seconds)
        event_ids: list[str] = []
        active_rest = None
        for item in active_items:
            if item.get("kind") == "rest":
                active_rest = item.get("glyph") or "쉼표"
            for event_id in item.get("event_ids", []):
                if event_id not in event_ids:
                    event_ids.append(str(event_id))

        new_ids = tuple(event_ids)
        previous_index = self._highlight_measure_index
        previous_ids = self._active_event_ids

        if previous_index is not None and previous_index != measure_index:
            if previous_index < len(self.base_measure_images):
                self.score_display.set_measure_image(
                    previous_index, self.base_measure_images[previous_index].copy()
                )

        if previous_index != measure_index or previous_ids != new_ids:
            if new_ids:
                highlighted = self._make_highlight_image(measure_index, event_ids)
            else:
                highlighted = self.base_measure_images[measure_index].copy()
            self.score_display.set_measure_image(measure_index, highlighted)
            self.measure_images[measure_index] = highlighted

        self._highlight_measure_index = measure_index
        self._active_event_ids = new_ids

        descriptions = []
        for event_id in event_ids:
            event = self.timing_data.get_event(event_id)
            if event:
                descriptions.append(f"{event.get('string_name', '?')}현 {event.get('fret', '?')}프렛")
        if descriptions:
            unique_descriptions = list(dict.fromkeys(descriptions))
            note_text = " + ".join(unique_descriptions)
            self.note_label.setText(f"현재 연주: {measure_no}마디 · {note_text}")
        elif active_rest:
            self.note_label.setText(f"현재 연주: {measure_no}마디 · 쉼표 ({active_rest})")
        else:
            self.note_label.setText(f"현재 연주: {measure_no}마디 · 현재 슬롯 없음")

    def load_youtube(self):
        video_id = extract_video_id(self.video_input.text())
        if not video_id:
            QMessageBox.warning(self, "영상 주소 확인", "YouTube 영상 주소 또는 11자리 영상 ID를 입력하세요.")
            return
        self.video_id = video_id
        self.player.load_video(video_id)
        self.current_time = -1.0
        self.current_measure_index = 0
        self._highlight_measure_index = None
        self._active_event_ids = ()
        if self.base_measure_images:
            self.measure_images = [image.copy() for image in self.base_measure_images]
            self.score_display.set_images(self.measure_images)
        else:
            self.score_display.set_current_index(0)
        if self.timing_data is not None:
            self.note_label.setText("현재 연주: YouTube 플레이어 준비 대기 중")
        self.status_label.setText("YouTube 플레이어를 불러오는 중입니다.")

    def _poll_player_time(self):
        self.player.request_time(self._on_player_time)

    def _on_player_time(self, value):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return
        if seconds < 0:
            return
        self.current_time = seconds
        self.progress_label.setText(f"재생 위치: {format_time(seconds)}")
        active = self._find_current_measure(seconds)
        if active is not None and active != self.current_measure_index:
            self.current_measure_index = active
            self.score_display.set_current_index(active)
            self._highlight_sync_row(active)
        if active is not None:
            self._update_note_highlight(active, seconds)

    def _find_current_measure(self, seconds: float) -> int | None:
        if not self.measure_regions:
            return None
        current = 0
        for index, region in enumerate(self.measure_regions):
            start = region.get("start_time")
            if index == 0 and start is None:
                start = 0.0
            if start is not None and float(start) <= seconds:
                current = index
            elif start is not None and float(start) > seconds:
                break
        return current

    def _highlight_sync_row(self, active_index: int):
        for row in range(self.sync_table.rowCount()):
            item = self.sync_table.item(row, 0)
            if item is not None:
                item.setBackground(QColor("#1d4772") if row == active_index else QColor("#282c34"))

    def _move_measure(self, delta: int):
        if not self.measure_regions:
            return
        self.current_measure_index = max(0, min(self.current_measure_index + delta, len(self.measure_regions) - 1))
        self.score_display.set_current_index(self.current_measure_index)
        if self.current_time >= 0:
            self._update_note_highlight(self.current_measure_index, self.current_time)

    def _seek_relative(self, delta: float):
        if self.current_time >= 0:
            self.player.seek(self.current_time + delta)

    def _change_window(self, *_):
        self.score_display.set_window_count(int(self.window_combo.currentData()))

    def _refresh_sync_table(self):
        self._updating_table = True
        self.sync_table.setRowCount(len(self.measure_regions))
        for row, region in enumerate(self.measure_regions):
            number = QTableWidgetItem(f"{row + 1}마디")
            number.setFlags(number.flags() & ~Qt.ItemFlag.ItemIsEditable)
            value = region.get("start_time")
            time_item = QTableWidgetItem("" if value is None else f"{float(value):.3f}")
            self.sync_table.setItem(row, 0, number)
            self.sync_table.setItem(row, 1, time_item)
        self._updating_table = False
        if self.measure_regions:
            self.sync_table.selectRow(0)
            self._highlight_sync_row(self.current_measure_index)

    def _sync_cell_changed(self, item: QTableWidgetItem):
        if self._updating_table or item.column() != 1:
            return
        row = item.row()
        if not 0 <= row < len(self.measure_regions):
            return
        text = item.text().strip()
        try:
            self.measure_regions[row]["start_time"] = None if not text else max(0.0, float(text))
            self.status_label.setText(f"{row + 1}마디 시작 시간 수정됨")
        except ValueError:
            QMessageBox.warning(self, "시간 형식", "시작 시간은 초 단위 숫자로 입력하세요. 예: 12.450")
            self._refresh_sync_table()

    def set_selected_measure_time(self):
        row = self.sync_table.currentRow()
        if row < 0:
            QMessageBox.information(self, "마디 선택", "시간을 지정할 마디를 표에서 선택하세요.")
            return
        if self.current_time < 0:
            QMessageBox.information(self, "재생 시간 없음", "먼저 YouTube 영상을 불러와 재생한 뒤 지정하세요.")
            return
        self.measure_regions[row]["start_time"] = round(self.current_time, 3)
        self._refresh_sync_table()
        self.sync_table.selectRow(row)
        self.status_label.setText(f"{row + 1}마디 시작을 {self.current_time:.3f}초로 지정했습니다.")
        if self.current_time >= 0:
            active = self._find_current_measure(self.current_time)
            if active is not None:
                self._update_note_highlight(active, self.current_time)

    def clear_selected_measure_time(self):
        row = self.sync_table.currentRow()
        if row < 0:
            return
        self.measure_regions[row]["start_time"] = None
        self._refresh_sync_table()
        self.sync_table.selectRow(row)

    def save_project(self):
        if not self.pdf_path:
            QMessageBox.information(self, "저장할 프로젝트 없음", "먼저 PDF 악보를 열어 주세요.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "BassSync 프로젝트 저장", "basssync_project.json", "BassSync 프로젝트 (*.json)")
        if not path:
            return
        data = {
            "version": 1,
            "pdf_path": self.pdf_path,
            "video_id": self.video_id,
            "window_count": self.score_display.window_count,
            "measures": self.measure_regions,
            "timing_json_path": self.timing_json_path,
            "map_json_path": self.map_json_path,
        }
        try:
            Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            self.status_label.setText(f"프로젝트 저장 완료: {Path(path).name}")
        except OSError as exc:
            QMessageBox.critical(self, "저장 실패", str(exc))

    def open_project(self):
        path, _ = QFileDialog.getOpenFileName(self, "BassSync 프로젝트 열기", "", "BassSync 프로젝트 (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            pdf_path = data.get("pdf_path")
            if not pdf_path or not Path(pdf_path).exists():
                raise FileNotFoundError(f"프로젝트에 기록된 PDF를 찾을 수 없습니다.\n{pdf_path}")
            self._load_pdf_path(pdf_path)
            timing_path = data.get("timing_json_path")
            map_path = data.get("map_json_path")
            if timing_path and map_path and Path(timing_path).exists() and Path(map_path).exists():
                self._load_timing_files(Path(timing_path), Path(map_path))
                saved_regions = data.get("measures", [])
                if len(saved_regions) == len(self.measure_regions):
                    for index, saved in enumerate(saved_regions):
                        if saved.get("start_time") is not None:
                            self.measure_regions[index]["start_time"] = float(saved["start_time"])
            else:
                self.timing_data = None
                self.timing_json_path = None
                self.map_json_path = None
                self.measure_regions = data.get("measures", [])
            self.current_measure_index = 0
            self._rebuild_measure_images()
            window_count = int(data.get("window_count", 4))
            self.window_combo.setCurrentIndex(0 if window_count == 2 else 1)
            self.video_id = data.get("video_id")
            if self.video_id:
                self.video_input.setText(self.video_id)
                self.player.load_video(self.video_id)
            self._refresh_sync_table()
            self.status_label.setText(f"프로젝트 불러오기 완료: {Path(path).name}")
        except Exception as exc:
            QMessageBox.critical(self, "프로젝트 열기 실패", str(exc))

    def closeEvent(self, event):
        try:
            self.poll_timer.stop()
            self.player.close_server()
            if self.pdf:
                self.pdf.close()
        finally:
            super().closeEvent(event)
