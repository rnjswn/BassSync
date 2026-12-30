from __future__ import annotations

import argparse
import hashlib
from bisect import bisect_right
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

# Windows 기본 미디어 백엔드를 사용해 FFmpeg MFT 비디오 인코더 탐색 로그 출력 방지
os.environ.setdefault("QT_MEDIA_BACKEND", "windows")

from PySide6.QtCore import QLineF, QRectF, QUrl, QTimer, Qt
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from sync.timing_data import TimingData


# ============================================================
# 1. 프로젝트 경로 및 설정
# ============================================================

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PDF_PATH = PROJECT_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
TIMING_JSON_PATH = PROJECT_ROOT / "tab_timing" / "tab_timing.json"
MAP_JSON_PATH = PROJECT_ROOT / "tab_measure_mapping" / "tab_measure_map.json"
PLAYBACK_MAP_PATH = PROJECT_ROOT / "tab_rendering" / "tab_playback_map.json"
FULL_SCORE_IMAGE_PATH = PROJECT_ROOT / "cache" / "temp" / "full_score_strip.png"

RENDER_SCALE = 2.0
VISIBLE_MEASURE_COUNT = 4
POLL_INTERVAL_MS = 100
DEFAULT_VOLUME_PERCENT = 100
VOLUME_STEP_PERCENT = 5

# 무지연 연속 스크롤 & 오디오 시계 지터 필터 설정
PLAYHEAD_ANCHOR_RATIO = 0.28           # 재생 중 막대가 머무는 화면 가로 위치 (왼쪽 28%)
CAMERA_SMOOTH_WINDOW_SEC = 2.4         # 대칭 이동 평균 창 길이(초) - 지연 0, 속도 변화 평탄화
AUDIO_CLOCK_DEADBAND_SEC = 0.015       # 15ms 이내 폴링 지터 무시
AUDIO_CLOCK_SNAP_THRESHOLD_SEC = 0.15  # 150ms 초과 오차(탐색/버퍼링) 시 즉시 동기화
AUDIO_CLOCK_CORRECTION_GAIN = 0.12     # 드리프트 미세 보정 비율

PLAYHEAD_COLOR = QColor(230, 35, 45, 225)
PLAYHEAD_WIDTH = 2.0
CANVAS_MARGIN_X = 12.0
CANVAS_MARGIN_Y = 8.0

_CAMERA_KERNEL_OFFSETS = (-1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0)
_CAMERA_KERNEL_WEIGHTS = (1.0, 2.0, 3.0, 4.0, 5.0, 4.0, 3.0, 2.0, 1.0)
_CAMERA_KERNEL_WEIGHT_SUM = sum(_CAMERA_KERNEL_WEIGHTS)


class BassSyncError(RuntimeError):
    """BassSync 실행에 필요한 악보/재생 데이터가 올바르지 않을 때 발생."""


def read_json(path: Path, label: str) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"{label} 파일을 찾을 수 없습니다:\n{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BassSyncError(f"{label} JSON을 읽지 못했습니다: {exc}") from exc
    if not isinstance(data, dict):
        raise BassSyncError(f"{label} JSON의 최상위 구조가 객체가 아닙니다.")
    return data


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def format_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    return f"{minutes:02d}:{secs:02d}"


def slider_percent_to_linear_volume(percent: int) -> float:
    """0~100 슬라이더 값을 청감에 자연스러운 0.0~1.0 선형 음량으로 변환한다."""
    clamped = max(0, min(100, int(percent)))
    if clamped == 0:
        return 0.0
    if clamped == 100:
        return 1.0
    return float((clamped / 100.0) ** 2)


def find_first_lyric_anchor(timeline_path: Path | None) -> dict[str, Any] | None:
    """common_timeline.json에서 첫 번째 활성 가사의 악보 시작 시간과 텍스트를 찾는다."""
    if timeline_path is None or not timeline_path.is_file():
        return None
    try:
        data = json.loads(timeline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    candidates: list[tuple[float, int | None, str]] = []

    def _extract_time(item: dict[str, Any]) -> float | None:
        for key in ("playback_onset_seconds", "onset_seconds", "start_seconds", "time_seconds"):
            val = item.get(key)
            if val is not None:
                try:
                    fval = float(val)
                    if math.isfinite(fval):
                        return fval
                except (TypeError, ValueError):
                    pass
        return None

    def _extract_text(item: dict[str, Any]) -> str:
        for key in ("text", "lyric", "char", "syllable"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    raw_lyrics = data.get("lyric_occurrences")
    if isinstance(raw_lyrics, list):
        for item in raw_lyrics:
            if not isinstance(item, dict):
                continue
            if item.get("is_active") is False or item.get("active") is False:
                continue
            t = _extract_time(item)
            txt = _extract_text(item)
            if t is not None and txt:
                m_no = item.get("measure_no")
                candidates.append((t, int(m_no) if m_no is not None else None, txt))

    if not candidates and isinstance(data.get("measure_visits"), list):
        for visit in data["measure_visits"]:
            if not isinstance(visit, dict):
                continue
            m_no = visit.get("measure_no")
            vocal = visit.get("vocal") or {}
            lyric_list = vocal.get("lyrics") or visit.get("lyrics") or []
            for item in lyric_list:
                if not isinstance(item, dict):
                    continue
                if item.get("is_active") is False or item.get("active") is False:
                    continue
                t = _extract_time(item)
                txt = _extract_text(item)
                if t is not None and txt:
                    candidates.append((t, int(m_no) if m_no is not None else None, txt))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0])
    first_time, first_measure, _ = candidates[0]
    preview = "".join(c[2] for c in candidates[:8])
    return {
        "time": first_time,
        "measure_no": first_measure,
        "preview": preview,
    }


def load_sync_anchors_from_manifest(manifest_path: Path | None) -> list[dict[str, Any]]:
    if manifest_path is None or not manifest_path.is_file():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw = manifest.get("sync_anchors")
    if not isinstance(raw, list):
        return []
    anchors: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            audio = float(item["audio"])
            score = float(item["score"])
            if math.isfinite(audio) and math.isfinite(score):
                anchors.append({
                    "audio": round(audio, 4),
                    "score": round(score, 4),
                    "label": str(item.get("label", "")),
                })
        except (KeyError, TypeError, ValueError):
            continue
    anchors.sort(key=lambda x: (x["score"], x["audio"]))
    return anchors


def load_volume_from_manifest(manifest_path: Path | None) -> int:
    if manifest_path is None or not manifest_path.is_file():
        return DEFAULT_VOLUME_PERCENT
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw = manifest.get("audio_volume")
        if raw is None:
            return DEFAULT_VOLUME_PERCENT
        return max(0, min(100, int(round(float(raw)))))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return DEFAULT_VOLUME_PERCENT


def load_score_metadata(pdf_path: Path, scale: float) -> tuple[Path, dict[str, Any]]:
    score_hash = sha256_file(pdf_path)
    scale_key = str(scale).replace(".", "_")
    metadata_path = PROJECT_ROOT / "cache" / f"score_strip_{score_hash}_{scale_key}.json"
    metadata = read_json(metadata_path, "전체 악보 좌표 metadata")

    if metadata.get("score_hash") != score_hash:
        raise BassSyncError("악보 좌표 metadata와 현재 PDF의 SHA-256이 일치하지 않습니다.")
    if abs(float(metadata.get("scale", -1)) - scale) > 1e-9:
        raise BassSyncError("악보 좌표 metadata의 렌더링 배율이 다릅니다.")

    raw_positions = metadata.get("measure_positions")
    if not isinstance(raw_positions, dict) or not raw_positions:
        raise BassSyncError("악보 좌표 metadata에 measure_positions가 없습니다.")

    positions: dict[str, dict[str, float]] = {}
    for key, value in raw_positions.items():
        if not isinstance(value, dict):
            raise BassSyncError(f"{key}마디 좌표 metadata가 올바르지 않습니다.")
        try:
            left = float(value["left"])
            right = float(value["right"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BassSyncError(f"{key}마디의 좌우 좌표를 읽을 수 없습니다.") from exc
        if not math.isfinite(left) or not math.isfinite(right) or right <= left:
            raise BassSyncError(f"{key}마디의 좌우 좌표가 유효하지 않습니다.")
        positions[str(int(key))] = {"left": left, "right": right}

    expected = [str(number) for number in range(1, len(positions) + 1)]
    if sorted(positions, key=int) != expected:
        raise BassSyncError("악보 좌표 metadata의 마디 번호가 연속적이지 않습니다.")

    metadata["measure_positions"] = positions
    return metadata_path, metadata


def load_playback_map(
    path: Path,
    pdf_path: Path,
    image_width: int,
    image_height: int,
) -> dict[str, Any]:
    data = read_json(path, "TAB 재생 연결")

    if data.get("purpose") != "playback_time_to_tab_event_coordinates":
        raise BassSyncError("tab_playback_map.json의 목적/형식이 예상과 다릅니다.")
    if data.get("coordinate_space") != "score_strip_pixel":
        raise BassSyncError("TAB 재생 좌표가 score_strip_pixel 형식이 아닙니다.")

    source_pdf = str(data.get("source_pdf", "")).strip()
    if source_pdf and Path(source_pdf).name.lower() != pdf_path.name.lower():
        raise BassSyncError(
            "TAB 재생 연결 JSON의 원본 PDF 파일명이 현재 PDF와 다릅니다.\n"
            f"JSON: {Path(source_pdf).name}\n현재: {pdf_path.name}"
        )

    image_info = data.get("image", {})
    if (
        int(image_info.get("width", -1)) != image_width
        or int(image_info.get("height", -1)) != image_height
    ):
        raise BassSyncError(
            "TAB 재생 좌표와 전체 악보 이미지 크기가 다릅니다.\n"
            f"재생 좌표: {image_info.get('width')} x {image_info.get('height')}\n"
            f"악보 이미지: {image_width} x {image_height}"
        )

    events_by_id = data.get("events_by_id")
    measures_by_no = data.get("measures_by_no")
    if not isinstance(events_by_id, dict) or not isinstance(measures_by_no, dict):
        raise BassSyncError("재생 연결 JSON에 events_by_id 또는 measures_by_no가 없습니다.")

    return data


# ============================================================
# 2. 악보 캔버스 (창 크기 비례 반응형 스케일링 + 60fps 연속 스크롤)
# ============================================================

class ScoreCanvas(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source_pixmap = QPixmap()
        self._crop_left = 0.0
        self._crop_width = 1.0
        self._playhead_full_x: float | None = None
        self._last_frame_key: tuple[int, float, float, float | None] | None = None
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(480, 160)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def set_frame(
        self,
        source_pixmap: QPixmap,
        crop_left: float,
        crop_width: float,
        playhead_full_x: float | None,
    ) -> None:
        """뷰포트와 원본 기준 플레이헤드 X 좌표를 갱신한다. 실제 배율은 창 크기에 맞춰 paintEvent에서 계산한다."""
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

            # 창 크기에 비례해 비율을 유지하며 확대·축소 (Aspect-Fit)
            scale = min(avail_w / src_w, avail_h / src_h)
            draw_w = src_w * scale
            draw_h = src_h * scale
            offset_x = (float(self.width()) - draw_w) * 0.5
            offset_y = (float(self.height()) - draw_h) * 0.5

            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            src_rect = QRectF(self._crop_left, 0.0, src_w, src_h)
            dst_rect = QRectF(offset_x, offset_y, draw_w, draw_h)
            painter.drawPixmap(dst_rect, self._source_pixmap, src_rect)

            if self._playhead_full_x is not None:
                rel_x = self._playhead_full_x - self._crop_left
                if -2.0 <= rel_x <= src_w + 2.0:
                    local_x = offset_x + min(src_w, max(0.0, rel_x)) * scale
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    pen = QPen(PLAYHEAD_COLOR)
                    pen.setWidthF(max(PLAYHEAD_WIDTH, min(4.0, PLAYHEAD_WIDTH * scale)))
                    pen.setCosmetic(True)
                    painter.setPen(pen)
                    painter.drawLine(
                        QLineF(local_x, offset_y, local_x, offset_y + draw_h)
                    )
        finally:
            painter.end()


# ============================================================
# 3. 메인 창 (로컬 오디오 재생 + 음량 조절 + 다중 싱크 앵커 + 연속 스크롤)
# ============================================================

class BassSyncWindow(QMainWindow):
    def __init__(
        self,
        audio_path: Path,
        timing_data: TimingData,
        playback_map: dict[str, Any],
        score_pixmap: QPixmap,
        measure_positions: dict[str, dict[str, float]],
        *,
        alt_score_pixmaps: dict[int, QPixmap] | None = None,
        initial_offset: float = 0.0,
        initial_anchors: list[dict[str, Any]] | None = None,
        initial_volume: int = DEFAULT_VOLUME_PERCENT,
        manifest_path: Path | None = None,
        first_lyric_anchor: dict[str, Any] | None = None,
        timeline_path: Path | None = None,
    ) -> None:
        super().__init__()

        self.audio_path = audio_path
        self.timing_data = timing_data
        self.playback_map = playback_map
        self.base_score_pixmap = score_pixmap
        self.alt_score_pixmaps: dict[int, QPixmap] = dict(alt_score_pixmaps or {})
        self.measure_positions = measure_positions
        self.measure_count = len(measure_positions)
        self.events_by_id: dict[str, dict[str, Any]] = playback_map["events_by_id"]

        self.audio_offset = float(initial_offset)
        self.sync_anchors: list[dict[str, Any]] = list(initial_anchors or [])
        self.manifest_path = manifest_path
        self.first_lyric_anchor = first_lyric_anchor
        self.timeline_path = timeline_path

        self._volume_percent = max(0, min(100, int(initial_volume)))
        self._last_nonzero_volume = self._volume_percent if self._volume_percent > 0 else DEFAULT_VOLUME_PERCENT
        self._is_muted = self._volume_percent == 0

        # 곡 전체 마디 폭 중앙값 기준으로 한 화면에 보일 악보 구간 폭 고정 (창 크기에 따라 비례 확대·축소)
        widths = sorted(
            float(pos["right"]) - float(pos["left"])
            for pos in self.measure_positions.values()
        )
        median_w = widths[len(widths) // 2] if widths else 250.0
        target_crop = float(median_w * min(VISIBLE_MEASURE_COUNT, self.measure_count))
        self._fixed_crop_width = max(
            1.0, min(target_crop, float(self.base_score_pixmap.width()))
        )

        self._crop_left = 0.0
        self._current_pass_no = 1

        self._is_seeking = False
        self._duration_ms = 0

        self._timeline_vocal_items_by_seq: dict[int, list[dict[str, Any]]] = {}
        self._timeline_vocal_items_by_measure: dict[int, list[dict[str, Any]]] = {}
        self._timeline_lyrics_by_seq: dict[int, list[dict[str, Any]]] = {}
        self._timeline_lyrics_by_measure: dict[int, list[dict[str, Any]]] = {}
        self._load_timeline_vocal_points(timeline_path)

        # 연속 구간 단위 단일 플레이헤드 곡선 (마디 경계 순간이동 완전 제거)
        self._playhead_runs: list[tuple[list[tuple[float, float]], list[float]]] = []
        self._playhead_run_by_sequence: dict[int, int] = {}
        self._build_playhead_runs()

        # 연속 구간 단위 무지연 카메라 곡선
        self._camera_runs: list[tuple[list[float], list[float]]] = []
        self._camera_run_by_sequence: dict[int, int] = {}
        self._build_camera_runs()

        # 오디오 지터 필터링용 고정밀 내부 시계
        self._clock_audio_base = 0.0
        self._clock_mono_base = time.monotonic()
        self._last_emitted_audio_time = 0.0
        self._player_is_playing = False

        self.setWindowTitle(f"BassSync - {audio_path.parent.parent.name}")
        self.setMinimumSize(640, 320)
        self.resize(1220, 580)

        # 악보 표시 영역 (창 크기에 비례해 자동 확대·축소)
        self.score_canvas = ScoreCanvas()

        self.status_label = QLabel(
            "Space: 재생/일시정지 | ←/→: ±3초 | ↑/↓: 음량 | M: 음소거 | 1: 1마디 | L: 첫 가사 | A: 앵커"
        )
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setMinimumHeight(34)

        # 1행: 재생 및 음량 컨트롤
        self.play_button = QPushButton("재생")
        self.play_button.setFixedWidth(80)
        self.play_button.clicked.connect(self.toggle_playback)

        self.stop_button = QPushButton("정지")
        self.stop_button.setFixedWidth(65)
        self.stop_button.clicked.connect(self.stop_playback)

        self.back_button = QPushButton("-3초")
        self.back_button.setFixedWidth(55)
        self.back_button.clicked.connect(lambda: self.seek_relative(-3000))

        self.forward_button = QPushButton("+3초")
        self.forward_button.setFixedWidth(55)
        self.forward_button.clicked.connect(lambda: self.seek_relative(3000))

        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setFixedWidth(100)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.seek_slider = QSlider(Qt.Orientation.Horizontal)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.sliderPressed.connect(self.on_slider_pressed)
        self.seek_slider.sliderReleased.connect(self.on_slider_released)
        self.seek_slider.sliderMoved.connect(self.on_slider_moved)

        self.mute_button = QPushButton("음소거")
        self.mute_button.setFixedWidth(64)
        self.mute_button.clicked.connect(self.toggle_mute)

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(self._volume_percent)
        self.volume_slider.setFixedWidth(100)
        self.volume_slider.valueChanged.connect(self.on_volume_changed)
        self.volume_slider.sliderReleased.connect(self.on_volume_slider_released)

        self.volume_label = QLabel(f"{self._volume_percent}%")
        self.volume_label.setFixedWidth(38)
        self.volume_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        control_row = QHBoxLayout()
        control_row.addWidget(self.play_button)
        control_row.addWidget(self.stop_button)
        control_row.addWidget(self.back_button)
        control_row.addWidget(self.forward_button)
        control_row.addWidget(self.seek_slider, 1)
        control_row.addWidget(self.time_label)
        control_row.addWidget(self.mute_button)
        control_row.addWidget(self.volume_slider)
        control_row.addWidget(self.volume_label)

        # 2행: 다중 앵커 & 미세 오프셋 컨트롤
        sync_row = QHBoxLayout()

        self.m1_sync_button = QPushButton("1마디 맞춤 (1)")
        self.m1_sync_button.setFixedWidth(115)
        self.m1_sync_button.clicked.connect(self.sync_to_measure_one)

        self.lyric_sync_button = QPushButton("첫 가사 맞춤 (L)")
        self.lyric_sync_button.setFixedWidth(120)
        self.lyric_sync_button.clicked.connect(self.sync_to_first_lyric)
        if not self.first_lyric_anchor:
            self.lyric_sync_button.setEnabled(False)

        self.add_anchor_button = QPushButton("현재 위치 앵커 (A)")
        self.add_anchor_button.setFixedWidth(135)
        self.add_anchor_button.clicked.connect(self.add_anchor_at_current_position)

        self.anchor_status_label = QLabel()
        self.anchor_status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._refresh_anchor_status_label()

        btn_m100 = QPushButton("-0.10s")
        btn_m100.setFixedWidth(58)
        btn_m100.clicked.connect(lambda: self.adjust_nearest_offset(-0.10))

        btn_m20 = QPushButton("-0.02s")
        btn_m20.setFixedWidth(58)
        btn_m20.clicked.connect(lambda: self.adjust_nearest_offset(-0.02))

        btn_p20 = QPushButton("+0.02s")
        btn_p20.setFixedWidth(58)
        btn_p20.clicked.connect(lambda: self.adjust_nearest_offset(0.02))

        btn_p100 = QPushButton("+0.10s")
        btn_p100.setFixedWidth(58)
        btn_p100.clicked.connect(lambda: self.adjust_nearest_offset(0.10))

        btn_reset = QPushButton("초기화")
        btn_reset.setFixedWidth(58)
        btn_reset.clicked.connect(self.reset_all_anchors)

        sync_row.addWidget(self.m1_sync_button)
        sync_row.addWidget(self.lyric_sync_button)
        sync_row.addWidget(self.add_anchor_button)
        sync_row.addWidget(self.anchor_status_label, 1)
        sync_row.addWidget(btn_m100)
        sync_row.addWidget(btn_m20)
        sync_row.addWidget(btn_p20)
        sync_row.addWidget(btn_p100)
        sync_row.addWidget(btn_reset)

        main_layout = QVBoxLayout()
        main_layout.addWidget(self.score_canvas, 1)
        main_layout.addWidget(self.status_label, 0)
        main_layout.addLayout(control_row)
        main_layout.addLayout(sync_row)

        central = QWidget()
        central.setLayout(main_layout)
        self.setCentralWidget(central)

        # 단축키
        QShortcut(QKeySequence(Qt.Key.Key_Space), self).activated.connect(self.toggle_playback)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self).activated.connect(lambda: self.seek_relative(-3000))
        QShortcut(QKeySequence(Qt.Key.Key_Right), self).activated.connect(lambda: self.seek_relative(3000))
        QShortcut(QKeySequence(Qt.Key.Key_Up), self).activated.connect(
            lambda: self.adjust_volume(VOLUME_STEP_PERCENT)
        )
        QShortcut(QKeySequence(Qt.Key.Key_Down), self).activated.connect(
            lambda: self.adjust_volume(-VOLUME_STEP_PERCENT)
        )
        QShortcut(QKeySequence(Qt.Key.Key_M), self).activated.connect(self.toggle_mute)
        QShortcut(QKeySequence(Qt.Key.Key_1), self).activated.connect(self.sync_to_measure_one)
        QShortcut(QKeySequence(Qt.Key.Key_L), self).activated.connect(self.sync_to_first_lyric)
        QShortcut(QKeySequence(Qt.Key.Key_A), self).activated.connect(self.add_anchor_at_current_position)

        # QMediaPlayer 초기화
        self.audio_output = QAudioOutput(self)
        self._apply_audio_volume()

        self.media_player = QMediaPlayer(self)
        self.media_player.setAudioOutput(self.audio_output)
        self.media_player.durationChanged.connect(self.on_duration_changed)
        self.media_player.playbackStateChanged.connect(self.on_playback_state_changed)
        self.media_player.errorOccurred.connect(self.on_media_error)
        self.media_player.setSource(QUrl.fromLocalFile(str(self.audio_path)))

        self._render_viewport(None, None, 1)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll_audio_position)
        self.timer.start(POLL_INTERVAL_MS)

        self.playhead_timer = QTimer(self)
        self.playhead_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.playhead_timer.timeout.connect(self.animate_playhead)
        self.playhead_timer.start(16)

    # --------------------------------------------------------
    # 3-1. 고정밀 오디오 시계 (지터 제거 + 드리프트 보정)
    # --------------------------------------------------------

    def _reset_audio_clock(self, audio_sec: float) -> None:
        now = time.monotonic()
        clamped = max(0.0, float(audio_sec))
        self._clock_audio_base = clamped
        self._clock_mono_base = now
        self._last_emitted_audio_time = clamped

    def _get_smooth_audio_time(self, now: float | None = None) -> float:
        if not self._player_is_playing:
            return self._clock_audio_base
        if now is None:
            now = time.monotonic()
        t = self._clock_audio_base + max(0.0, now - self._clock_mono_base)
        if t < self._last_emitted_audio_time:
            t = self._last_emitted_audio_time
        self._last_emitted_audio_time = t
        return t

    def _sync_audio_clock_from_player(self, pos_ms: int, *, snap: bool = False) -> float:
        reported = max(0.0, pos_ms / 1000.0)
        now = time.monotonic()
        if snap or not self._player_is_playing:
            self._reset_audio_clock(reported)
            return reported

        estimated = self._clock_audio_base + max(0.0, now - self._clock_mono_base)
        error = reported - estimated

        if abs(error) > AUDIO_CLOCK_SNAP_THRESHOLD_SEC:
            self._reset_audio_clock(reported)
            return reported

        if abs(error) > AUDIO_CLOCK_DEADBAND_SEC:
            correction = max(-0.012, min(0.012, error * AUDIO_CLOCK_CORRECTION_GAIN))
            new_time = max(self._last_emitted_audio_time, estimated + correction)
            self._clock_audio_base = new_time
            self._clock_mono_base = now
            self._last_emitted_audio_time = new_time
            return new_time

        return self._get_smooth_audio_time(now)

    # --------------------------------------------------------
    # 3-2. 다중 앵커 계산 및 저장
    # --------------------------------------------------------

    def audio_to_score_time(self, audio_time: float) -> float:
        """오디오 시간(초)을 다중 앵커 보간을 통해 악보 시간(초)으로 변환한다."""
        anchors = self.sync_anchors
        if not anchors:
            return audio_time - self.audio_offset
        if len(anchors) == 1:
            return anchors[0]["score"] + (audio_time - anchors[0]["audio"])

        if audio_time <= anchors[0]["audio"]:
            return anchors[0]["score"] + (audio_time - anchors[0]["audio"])
        if audio_time >= anchors[-1]["audio"]:
            return anchors[-1]["score"] + (audio_time - anchors[-1]["audio"])

        for i in range(len(anchors) - 1):
            a0, s0 = anchors[i]["audio"], anchors[i]["score"]
            a1, s1 = anchors[i + 1]["audio"], anchors[i + 1]["score"]
            if a0 <= audio_time <= a1:
                if a1 - a0 <= 1e-6:
                    return s1
                ratio = (audio_time - a0) / (a1 - a0)
                return s0 + ratio * (s1 - s0)

        return audio_time - self.audio_offset

    def _refresh_anchor_status_label(self) -> None:
        if not self.sync_anchors:
            self.anchor_status_label.setText(f"단일 오프셋: {self.audio_offset:+.2f}s (앵커 0개)")
            return
        parts = []
        for a in self.sync_anchors:
            name = a["label"] if a["label"] else f"{a['score']:.1f}s"
            offset = a["audio"] - a["score"]
            parts.append(f"{name}({offset:+.2f}s)")
        self.anchor_status_label.setText(f"앵커 {len(self.sync_anchors)}개: " + " → ".join(parts))

    def save_sync_to_manifest(self) -> None:
        if self.manifest_path is None or not self.manifest_path.is_file():
            return
        try:
            manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            manifest["audio_offset"] = round(self.audio_offset, 4)
            manifest["sync_anchors"] = self.sync_anchors
            manifest["audio_volume"] = 0 if self._is_muted else int(self._volume_percent)
            temp = self.manifest_path.with_suffix(".json.tmp")
            temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.manifest_path)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"설정 저장 실패: {exc}", file=sys.stderr)

    def upsert_anchor(self, audio_sec: float, score_sec: float, label: str) -> None:
        """비슷한 악보 위치(±1.0초)의 기존 앵커를 갱신하거나 새로 추가한다."""
        audio_sec = round(float(audio_sec), 4)
        score_sec = round(float(score_sec), 4)
        updated = False
        for anchor in self.sync_anchors:
            if abs(anchor["score"] - score_sec) <= 1.0:
                anchor["audio"] = audio_sec
                anchor["score"] = score_sec
                if label:
                    anchor["label"] = label
                updated = True
                break
        if not updated:
            self.sync_anchors.append({"audio": audio_sec, "score": score_sec, "label": label})

        self.sync_anchors.sort(key=lambda x: x["score"])
        self._refresh_anchor_status_label()
        self.save_sync_to_manifest()
        print(
            f"앵커 저장: [{label}] 오디오 {audio_sec:.3f}s ↔ 악보 {score_sec:.3f}s "
            f"(오프셋 {audio_sec - score_sec:+.3f}s)"
        )
        self.sync_to_position_ms(
            self.media_player.position(),
            state_code=1 if self._player_is_playing else 2,
            snap=True,
        )

    def sync_to_measure_one(self) -> None:
        current_audio = self._get_smooth_audio_time()
        self.upsert_anchor(current_audio, 0.0, "1마디")

    def sync_to_first_lyric(self) -> None:
        if not self.first_lyric_anchor:
            return
        current_audio = self._get_smooth_audio_time()
        target_score = float(self.first_lyric_anchor["time"])
        m_no = self.first_lyric_anchor.get("measure_no")
        label = f"{m_no}마디(첫가사)" if m_no else "첫가사"
        self.upsert_anchor(current_audio, target_score, label)

    def add_anchor_at_current_position(self) -> None:
        current_audio = self._get_smooth_audio_time()
        current_score = max(0.0, self.audio_to_score_time(current_audio))
        label = f"{current_score:.1f}s"
        try:
            state = self.timing_data.get_playback_state(current_score)
            if state is not None:
                label = f"{int(state['measure_no'])}마디"
        except (ValueError, RuntimeError):
            pass
        self.upsert_anchor(current_audio, current_score, label)

    def adjust_nearest_offset(self, delta: float) -> None:
        """앵커가 있으면 현재 재생 위치와 가장 가까운 앵커만 미세 조정한다."""
        if not self.sync_anchors:
            self.audio_offset = round(self.audio_offset + delta, 4)
            self._refresh_anchor_status_label()
            self.save_sync_to_manifest()
            print(f"단일 오프셋 변경: {self.audio_offset:+.3f}s")
        else:
            current_audio = self._get_smooth_audio_time()
            nearest = min(self.sync_anchors, key=lambda a: abs(a["audio"] - current_audio))
            nearest["audio"] = round(nearest["audio"] + delta, 4)
            self._refresh_anchor_status_label()
            self.save_sync_to_manifest()
            print(
                f"앵커 미세 조정 [{nearest['label']}]: "
                f"오디오 {nearest['audio']:.3f}s (오프셋 {nearest['audio'] - nearest['score']:+.3f}s)"
            )

        self.sync_to_position_ms(
            self.media_player.position(),
            state_code=1 if self._player_is_playing else 2,
            snap=True,
        )

    def reset_all_anchors(self) -> None:
        self.sync_anchors.clear()
        self.audio_offset = 0.0
        self._refresh_anchor_status_label()
        self.save_sync_to_manifest()
        print("모든 싱크 앵커 및 오프셋 초기화 완료")
        self.sync_to_position_ms(
            self.media_player.position(),
            state_code=1 if self._player_is_playing else 2,
            snap=True,
        )

    # --------------------------------------------------------
    # 3-3. 로컬 오디오 및 음량 제어
    # --------------------------------------------------------

    def _apply_audio_volume(self) -> None:
        effective_muted = self._is_muted or self._volume_percent <= 0
        if hasattr(self, "audio_output"):
            self.audio_output.setMuted(effective_muted)
            self.audio_output.setVolume(slider_percent_to_linear_volume(self._volume_percent))
        self.mute_button.setText("음소거됨" if effective_muted else "음소거")
        self.volume_label.setText("0%" if effective_muted else f"{self._volume_percent}%")

    def on_volume_changed(self, value: int) -> None:
        clamped = max(0, min(100, int(value)))
        self._volume_percent = clamped
        if clamped > 0:
            self._last_nonzero_volume = clamped
            self._is_muted = False
        else:
            self._is_muted = True
        self._apply_audio_volume()

    def on_volume_slider_released(self) -> None:
        self.save_sync_to_manifest()

    def toggle_mute(self) -> None:
        if self._is_muted or self._volume_percent <= 0:
            self._is_muted = False
            if self._volume_percent <= 0:
                self._volume_percent = max(5, self._last_nonzero_volume)
                self.volume_slider.blockSignals(True)
                self.volume_slider.setValue(self._volume_percent)
                self.volume_slider.blockSignals(False)
        else:
            self._is_muted = True
        self._apply_audio_volume()
        self.save_sync_to_manifest()

    def adjust_volume(self, delta: int) -> None:
        base = 0 if self._is_muted else self._volume_percent
        new_value = max(0, min(100, base + int(delta)))
        self._is_muted = new_value == 0
        self._volume_percent = new_value
        if new_value > 0:
            self._last_nonzero_volume = new_value
        self.volume_slider.blockSignals(True)
        self.volume_slider.setValue(new_value)
        self.volume_slider.blockSignals(False)
        self._apply_audio_volume()
        self.save_sync_to_manifest()

    def toggle_playback(self) -> None:
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        else:
            self.media_player.play()

    def stop_playback(self) -> None:
        self.media_player.stop()
        self._player_is_playing = False
        self._reset_audio_clock(0.0)
        self.seek_slider.setValue(0)
        self.time_label.setText(f"00:00 / {format_mmss(self._duration_ms / 1000.0)}")
        self.update_from_playback_time(0.0, 2)

    def seek_relative(self, delta_ms: int) -> None:
        target = max(0, min(self._duration_ms, self.media_player.position() + delta_ms))
        self.media_player.setPosition(target)
        self.sync_to_position_ms(target, state_code=1 if self._player_is_playing else 2, snap=True)

    def on_duration_changed(self, duration_ms: int) -> None:
        self._duration_ms = max(0, int(duration_ms))
        self.seek_slider.setRange(0, self._duration_ms)
        self.time_label.setText(
            f"{format_mmss(self.media_player.position() / 1000.0)} / "
            f"{format_mmss(self._duration_ms / 1000.0)}"
        )

    def on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.play_button.setText("일시정지")
            self._player_is_playing = True
            self._reset_audio_clock(self.media_player.position() / 1000.0)
        else:
            self.play_button.setText("재생")
            self._player_is_playing = False
            self._reset_audio_clock(self.media_player.position() / 1000.0)

    def on_media_error(self, error: QMediaPlayer.Error, error_string: str) -> None:
        message = f"오디오 재생 오류 ({error}): {error_string}"
        self.status_label.setText(message)
        print(message, file=sys.stderr)

    def on_slider_pressed(self) -> None:
        self._is_seeking = True

    def on_slider_moved(self, value_ms: int) -> None:
        self.time_label.setText(
            f"{format_mmss(value_ms / 1000.0)} / {format_mmss(self._duration_ms / 1000.0)}"
        )

    def on_slider_released(self) -> None:
        self._is_seeking = False
        target_ms = self.seek_slider.value()
        self.media_player.setPosition(target_ms)
        self.sync_to_position_ms(target_ms, state_code=1 if self._player_is_playing else 2, snap=True)

    def poll_audio_position(self) -> None:
        state = self.media_player.playbackState()
        pos_ms = self.media_player.position()
        if not self._is_seeking:
            self.seek_slider.setValue(pos_ms)
            self.time_label.setText(
                f"{format_mmss(pos_ms / 1000.0)} / {format_mmss(self._duration_ms / 1000.0)}"
            )

        if state == QMediaPlayer.PlaybackState.PlayingState:
            smooth_t = self._sync_audio_clock_from_player(pos_ms, snap=False)
            self.update_status_only(smooth_t, 1)
        elif state == QMediaPlayer.PlaybackState.PausedState:
            smooth_t = self._sync_audio_clock_from_player(pos_ms, snap=False)
            self.update_from_playback_time(smooth_t, 2)

    def sync_to_position_ms(self, pos_ms: int, state_code: int = 1, *, snap: bool = False) -> None:
        self._player_is_playing = state_code == 1
        smooth_t = self._sync_audio_clock_from_player(pos_ms, snap=snap)
        self.update_from_playback_time(smooth_t, state_code)

    # --------------------------------------------------------
    # 3-4. 무지연 연속 카메라 곡선 및 연속 플레이헤드 앵커
    # --------------------------------------------------------

    def _load_timeline_vocal_points(self, timeline_path: Path | None) -> None:
        """common_timeline.json의 보컬 음표/쉼표/가사 좌표를 시퀀스·마디별로 인덱싱한다."""
        if timeline_path is None or not timeline_path.is_file():
            return
        try:
            data = json.loads(timeline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return

        for key in ("vocal_note_occurrences", "vocal_rest_occurrences"):
            rows = data.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if row.get("is_active") is False or row.get("active") is False:
                    continue
                seq = row.get("sequence_index")
                m_no = row.get("measure_no")
                if seq is not None:
                    try:
                        self._timeline_vocal_items_by_seq.setdefault(int(seq), []).append(row)
                    except (TypeError, ValueError):
                        pass
                if m_no is not None:
                    try:
                        self._timeline_vocal_items_by_measure.setdefault(int(m_no), []).append(row)
                    except (TypeError, ValueError):
                        pass

        lyric_rows = data.get("lyric_occurrences")
        if isinstance(lyric_rows, list):
            for row in lyric_rows:
                if not isinstance(row, dict):
                    continue
                if row.get("is_active") is False or row.get("active") is False:
                    continue
                seq = row.get("sequence_index")
                m_no = row.get("measure_no")
                if seq is not None:
                    try:
                        self._timeline_lyrics_by_seq.setdefault(int(seq), []).append(row)
                    except (TypeError, ValueError):
                        pass
                if m_no is not None:
                    try:
                        self._timeline_lyrics_by_measure.setdefault(int(m_no), []).append(row)
                    except (TypeError, ValueError):
                        pass

    def _build_camera_runs(self) -> None:
        """연속된 마디 구간별로 끊김 없는 카메라 기준선(시간 -> 악보 X)을 구축한다."""
        if not getattr(self.timing_data, "uses_common_timeline", False):
            return

        visits = getattr(self.timing_data, "measure_visits", [])
        raw_runs: list[list[dict[str, float | int]]] = []

        for visit in visits:
            try:
                seq = int(visit["sequence_index"])
                m_no = int(visit["measure_no"])
                s_sec = float(visit["start_seconds"])
                e_sec = float(visit["end_seconds"])
                pos = self.measure_positions[str(m_no)]
                left = float(pos["left"])
                right = float(pos["right"])
            except (KeyError, TypeError, ValueError):
                continue
            if e_sec <= s_sec or right <= left:
                continue

            entry: dict[str, float | int] = {
                "seq": seq,
                "measure_no": m_no,
                "start_seconds": s_sec,
                "end_seconds": e_sec,
                "left": left,
                "right": right,
            }
            if (
                raw_runs
                and int(raw_runs[-1][-1]["measure_no"]) + 1 == m_no
                and abs(s_sec - float(raw_runs[-1][-1]["end_seconds"])) <= 0.05
            ):
                raw_runs[-1].append(entry)
            else:
                raw_runs.append([entry])

        for run_idx, run in enumerate(raw_runs):
            times: list[float] = [float(run[0]["start_seconds"])]
            xs: list[float] = [float(run[0]["left"])]
            self._camera_run_by_sequence[int(run[0]["seq"])] = run_idx

            for prev_v, curr_v in zip(run, run[1:]):
                self._camera_run_by_sequence[int(curr_v["seq"])] = run_idx
                times.append(float(curr_v["start_seconds"]))
                xs.append((float(prev_v["right"]) + float(curr_v["left"])) * 0.5)

            times.append(float(run[-1]["end_seconds"]))
            xs.append(float(run[-1]["right"]))
            self._camera_runs.append((times, xs))

    @staticmethod
    def _sample_camera_run_raw(
        times: list[float],
        xs: list[float],
        score_seconds: float,
    ) -> float:
        if len(times) < 2:
            return xs[0] if xs else 0.0

        if score_seconds <= times[0]:
            dt = max(1e-6, times[1] - times[0])
            slope = (xs[1] - xs[0]) / dt
            return xs[0] + slope * (score_seconds - times[0])
        if score_seconds >= times[-1]:
            dt = max(1e-6, times[-1] - times[-2])
            slope = (xs[-1] - xs[-2]) / dt
            return xs[-1] + slope * (score_seconds - times[-1])

        idx = max(0, min(bisect_right(times, score_seconds) - 1, len(times) - 2))
        dt = max(1e-9, times[idx + 1] - times[idx])
        ratio = (score_seconds - times[idx]) / dt
        return xs[idx] + (xs[idx + 1] - xs[idx]) * ratio

    def _get_smooth_camera_x(
        self,
        playback_state: dict[str, Any] | None,
        score_seconds: float | None,
        fallback_x: float | None,
    ) -> float | None:
        if playback_state is None or score_seconds is None:
            return fallback_x
        if not playback_state.get("uses_common_timeline"):
            return fallback_x

        try:
            seq = int(playback_state["sequence_index"])
        except (KeyError, TypeError, ValueError):
            return fallback_x

        run_idx = self._camera_run_by_sequence.get(seq)
        if run_idx is None:
            return fallback_x

        times, xs = self._camera_runs[run_idx]
        half_window = CAMERA_SMOOTH_WINDOW_SEC * 0.5
        weighted_sum = 0.0
        for offset_norm, weight in zip(_CAMERA_KERNEL_OFFSETS, _CAMERA_KERNEL_WEIGHTS):
            sample_t = score_seconds + offset_norm * half_window
            weighted_sum += self._sample_camera_run_raw(times, xs, sample_t) * weight
        return weighted_sum / _CAMERA_KERNEL_WEIGHT_SUM

    def _render_viewport(
        self,
        camera_x: float | None,
        playhead_full_x: float | None,
        pass_no: int = 1,
    ) -> None:
        """무지연 카메라 좌표와 원본 기준 플레이헤드 좌표를 캔버스에 전달한다."""
        effective_pass = pass_no if pass_no in self.alt_score_pixmaps else 1
        source_pixmap = self.alt_score_pixmaps.get(effective_pass, self.base_score_pixmap)
        max_crop_left = max(0.0, float(source_pixmap.width()) - self._fixed_crop_width)

        if camera_x is None or not math.isfinite(camera_x):
            crop_left = 0.0
        else:
            crop_left = camera_x - self._fixed_crop_width * PLAYHEAD_ANCHOR_RATIO
            crop_left = max(0.0, min(max_crop_left, crop_left))

        self._crop_left = crop_left
        self._current_pass_no = effective_pass

        self.score_canvas.set_frame(
            source_pixmap,
            crop_left,
            self._fixed_crop_width,
            playhead_full_x,
        )

    def map_pdf_x_to_strip(self, measure_no: int, x_pdf: float) -> float:
        map_measure = self.timing_data.map_measures.get(int(measure_no))
        if map_measure is None:
            raise BassSyncError(f"{measure_no}마디의 PDF 매핑 데이터가 없습니다.")
        pdf_x0 = float(map_measure["x0"])
        pdf_x1 = float(map_measure["x1"])
        if pdf_x1 <= pdf_x0:
            raise BassSyncError(f"{measure_no}마디의 PDF 가로 좌표가 유효하지 않습니다.")
        ratio = min(1.0, max(0.0, (float(x_pdf) - pdf_x0) / (pdf_x1 - pdf_x0)))
        position = self.measure_positions[str(int(measure_no))]
        return float(position["left"]) + ratio * (float(position["right"]) - float(position["left"]))

    @staticmethod
    def _is_full_measure_rest(
        item: dict[str, Any],
        expected_beats: float | None = None,
    ) -> bool:
        glyph = str(item.get("glyph", "")).strip()
        rhythm_type = str(item.get("rhythm_type", "")).strip().lower()
        kind = str(item.get("kind", "")).strip().lower()
        if glyph == "∑":
            return True
        if any(tok in rhythm_type for tok in ("full_measure", "whole_rest", "measure_rest")):
            return True
        if any(tok in kind for tok in ("full_measure", "whole_rest", "measure_rest")):
            return True
        if kind == "rest" and expected_beats is not None:
            dur = item.get("duration_beats")
            if dur is not None:
                try:
                    if float(dur) >= float(expected_beats) - 0.05:
                        return True
                except (TypeError, ValueError):
                    pass
        return False

    def _extract_item_strip_x(self, measure_no: int, item: dict[str, Any]) -> float | None:
        """TAB 또는 보컬 아이템의 좌표를 전체 악보 스트립 픽셀 X로 변환한다."""
        for key in ("x_center", "pdf_x", "x_pdf", "note_x_center"):
            val = item.get(key)
            if val is not None:
                try:
                    return self.map_pdf_x_to_strip(measure_no, float(val))
                except (KeyError, TypeError, ValueError, BassSyncError):
                    pass

        if item.get("x0") is not None and item.get("x1") is not None:
            try:
                mid = (float(item["x0"]) + float(item["x1"])) / 2.0
                return self.map_pdf_x_to_strip(measure_no, mid)
            except (KeyError, TypeError, ValueError, BassSyncError):
                pass

        xs = [
            float(self.events_by_id[str(eid)]["x"])
            for eid in item.get("event_ids", [])
            if str(eid) in self.events_by_id
        ]
        if xs:
            return sum(xs) / len(xs)

        raw_x = item.get("x")
        if raw_x is not None:
            try:
                fx = float(raw_x)
                pos = self.measure_positions[str(int(measure_no))]
                if float(pos["left"]) - 2.0 <= fx <= float(pos["right"]) + 2.0:
                    return fx
                return self.map_pdf_x_to_strip(measure_no, fx)
            except (KeyError, TypeError, ValueError, BassSyncError):
                pass

        return None

    @staticmethod
    def _extract_item_onset(item: dict[str, Any]) -> float | None:
        for key in ("playback_onset_seconds", "onset_seconds", "start_seconds"):
            val = item.get(key)
            if val is not None:
                try:
                    fval = float(val)
                    if math.isfinite(fval):
                        return fval
                except (TypeError, ValueError):
                    pass
        return None

    def _get_measure_content_left(
        self,
        measure_no: int,
        sequence: int,
        start_seconds: float,
        left: float,
        right: float,
        tab_items: list[dict[str, Any]],
        vocal_items: list[dict[str, Any]],
        vocal_extra_lists: list[list[dict[str, Any]]],
        expected_beats: float | None = None,
    ) -> float:
        """조표·음자리표·박자표 여백을 건너뛴 마디 첫 실제 음표/쉼표/가사 X좌표를 반환한다."""
        onset_zero_xs: list[float] = []
        any_xs: list[float] = []

        extra_lyrics = (
            self._timeline_lyrics_by_seq.get(sequence)
            or self._timeline_lyrics_by_measure.get(measure_no)
            or []
        )

        for source in (tab_items, vocal_items, *vocal_extra_lists, extra_lyrics):
            for item in source:
                if not isinstance(item, dict) or self._is_full_measure_rest(item, expected_beats):
                    continue
                x_full = self._extract_item_strip_x(measure_no, item)
                if x_full is None or not (left <= x_full <= right):
                    continue
                any_xs.append(x_full)
                onset = self._extract_item_onset(item)
                if onset is not None and abs(onset - start_seconds) <= 0.08:
                    onset_zero_xs.append(x_full)

        if onset_zero_xs:
            first_x = min(onset_zero_xs)
        elif len(any_xs) >= 2:
            first_x = min(any_xs)
        else:
            return left

        measure_width = right - left
        if first_x > left + 1.0 and first_x <= left + measure_width * 0.48:
            return first_x
        return left

    @staticmethod
    def _collapse_playhead_anchors(
        candidates: list[tuple[float, float, int]],
    ) -> list[tuple[float, float]]:
        valid = [
            (float(s), float(x), int(p))
            for s, x, p in candidates
            if math.isfinite(float(s)) and math.isfinite(float(x))
        ]
        valid.sort(key=lambda item: (item[0], item[2]))
        grouped: list[list[tuple[float, float, int]]] = []
        for point in valid:
            if grouped and abs(point[0] - grouped[-1][0][0]) <= 1e-8:
                grouped[-1].append(point)
            else:
                grouped.append([point])
        anchors: list[tuple[float, float]] = []
        for group in grouped:
            slot_points = [pt for pt in group if pt[2] == 1]
            selected = slot_points if slot_points else group
            sec = sum(pt[0] for pt in selected) / len(selected)
            x = sum(pt[1] for pt in selected) / len(selected)
            if anchors and sec <= anchors[-1][0]:
                continue
            if anchors and x < anchors[-1][1]:
                x = anchors[-1][1]
            anchors.append((sec, x))
        return anchors

    def _build_playhead_runs(self) -> None:
        """연속된 마디 구간 전체를 하나의 끊김 없는 플레이헤드 앵커 곡선으로 구축한다."""
        fallback_measures: list[int] = []
        vocal_anchor_measures: list[int] = []
        margin_skipped_measures: list[int] = []

        if not getattr(self.timing_data, "uses_common_timeline", False):
            return

        visits = getattr(self.timing_data, "measure_visits", [])
        runs: list[list[dict[str, Any]]] = []

        for visit in visits:
            try:
                sequence = int(visit["sequence_index"])
                measure_no = int(visit["measure_no"])
                start_seconds = float(visit["start_seconds"])
                end_seconds = float(visit["end_seconds"])
                measure_position = self.measure_positions[str(measure_no)]
                left = float(measure_position["left"])
                right = float(measure_position["right"])
            except (KeyError, TypeError, ValueError):
                continue
            if end_seconds <= start_seconds or right <= left:
                continue

            entry = {
                "visit": visit,
                "sequence": sequence,
                "measure_no": measure_no,
                "start_seconds": start_seconds,
                "end_seconds": end_seconds,
                "left": left,
                "right": right,
            }
            if (
                runs
                and int(runs[-1][-1]["measure_no"]) + 1 == measure_no
                and abs(start_seconds - float(runs[-1][-1]["end_seconds"])) <= 0.05
            ):
                runs[-1].append(entry)
            else:
                runs.append([entry])

        for run_idx, run in enumerate(runs):
            run_candidates: list[tuple[float, float, int]] = []

            for pos_in_run, info in enumerate(run):
                visit = info["visit"]
                sequence = info["sequence"]
                measure_no = info["measure_no"]
                start_seconds = info["start_seconds"]
                end_seconds = info["end_seconds"]
                left = info["left"]
                right = info["right"]

                self._playhead_run_by_sequence[sequence] = run_idx

                tab_info = visit.get("tab") or {}
                tab_items = [
                    it for it in (tab_info.get("items") or [])
                    if isinstance(it, dict)
                ]
                tab_status = str(tab_info.get("timing_status", "")).strip()

                vocal_info = visit.get("vocal") or {}
                vocal_items = [
                    it for it in (vocal_info.get("items") or [])
                    if isinstance(it, dict)
                ]
                if not vocal_items:
                    vocal_items = [
                        it for it in (
                            self._timeline_vocal_items_by_seq.get(sequence)
                            or self._timeline_vocal_items_by_measure.get(measure_no)
                            or []
                        )
                        if isinstance(it, dict)
                    ]

                vocal_extra_lists = [
                    vocal_info.get(k) for k in ("notes", "rests", "lyrics")
                    if isinstance(vocal_info.get(k), list)
                ]
                vocal_status = str(vocal_info.get("timing_status", "")).strip().lower()

                expected_beats = (
                    visit.get("duration_beats")
                    or tab_info.get("measure_duration_beats")
                    or tab_info.get("time_signature_beats")
                    or vocal_info.get("measure_duration_beats")
                    or vocal_info.get("time_signature_beats")
                )

                non_full_rest_tab = [
                    it for it in tab_items
                    if not self._is_full_measure_rest(it, expected_beats)
                ]
                use_tab_anchors = bool(non_full_rest_tab)
                if tab_status and tab_status != "ok":
                    use_tab_anchors = False

                if use_tab_anchors:
                    raw_sum = tab_info.get("raw_rhythm_sum_beats")
                    if raw_sum is None and tab_items:
                        durs = [
                            float(it["duration_beats"])
                            for it in tab_items
                            if it.get("duration_beats") is not None
                        ]
                        if len(durs) == len(tab_items):
                            raw_sum = sum(durs)
                    if expected_beats is not None and raw_sum is not None:
                        if abs(float(raw_sum) - float(expected_beats)) > 0.05:
                            use_tab_anchors = False

                if non_full_rest_tab and not use_tab_anchors:
                    if measure_no not in fallback_measures:
                        fallback_measures.append(measure_no)

                non_full_rest_vocal = [
                    it for it in vocal_items
                    if not self._is_full_measure_rest(it, expected_beats)
                ]
                use_vocal_anchors = (not non_full_rest_tab) and bool(non_full_rest_vocal)
                if vocal_status and vocal_status not in {"ok", "exact", "matched"}:
                    use_vocal_anchors = False

                if use_vocal_anchors:
                    v_sum = vocal_info.get("raw_rhythm_sum_beats")
                    if v_sum is None and vocal_items:
                        durs = [
                            float(it["duration_beats"])
                            for it in vocal_items
                            if it.get("duration_beats") is not None
                        ]
                        if len(durs) == len(vocal_items):
                            v_sum = sum(durs)
                    if expected_beats is not None and v_sum is not None:
                        if abs(float(v_sum) - float(expected_beats)) > 0.05:
                            use_vocal_anchors = False

                content_left = self._get_measure_content_left(
                    measure_no,
                    sequence,
                    start_seconds,
                    left,
                    right,
                    non_full_rest_tab,
                    non_full_rest_vocal,
                    vocal_extra_lists,
                    expected_beats,
                )
                if content_left > left + 1.0 and measure_no not in margin_skipped_measures:
                    margin_skipped_measures.append(measure_no)

                measure_note_points: list[tuple[float, float, int]] = []
                if use_tab_anchors:
                    for item in non_full_rest_tab:
                        onset_seconds = self._extract_item_onset(item)
                        if onset_seconds is None:
                            continue
                        x_full = self._extract_item_strip_x(measure_no, item)
                        if x_full is not None and start_seconds - 1e-7 <= onset_seconds < end_seconds - 1e-7:
                            measure_note_points.append((onset_seconds, x_full, 1))
                elif use_vocal_anchors:
                    added_vocal = 0
                    for item in non_full_rest_vocal:
                        onset_seconds = self._extract_item_onset(item)
                        if onset_seconds is None:
                            continue
                        x_full = self._extract_item_strip_x(measure_no, item)
                        if x_full is not None and start_seconds - 1e-7 <= onset_seconds < end_seconds - 1e-7:
                            measure_note_points.append((onset_seconds, x_full, 1))
                            added_vocal += 1
                    if added_vocal > 0 and measure_no not in vocal_anchor_measures:
                        vocal_anchor_measures.append(measure_no)

                if measure_note_points:
                    run_candidates.extend(measure_note_points)
                    if pos_in_run == 0 and min(p[0] for p in measure_note_points) > start_seconds + 0.02:
                        run_candidates.append((start_seconds, content_left, 0))
                else:
                    run_candidates.append((start_seconds, content_left, 0))

            last_info = run[-1]
            run_candidates.append((last_info["end_seconds"], last_info["right"], 2))

            anchors = self._collapse_playhead_anchors(run_candidates)
            self._playhead_runs.append((anchors, [pt[0] for pt in anchors]))

        if fallback_measures:
            fallback_measures.sort()
            print(f"리듬 불일치 마디 등속 보정 적용 ({len(fallback_measures)}개): {fallback_measures}")
        if vocal_anchor_measures:
            vocal_anchor_measures.sort()
            print(f"보컬 음표 앵커 적용 ({len(vocal_anchor_measures)}개): {vocal_anchor_measures}")
        if margin_skipped_measures:
            margin_skipped_measures.sort()
            print(f"첫 음표/가사 시작점 보정 ({len(margin_skipped_measures)}개): {margin_skipped_measures}")

    @staticmethod
    def _interpolate_anchor_x(
        anchors: list[tuple[float, float]],
        anchor_times: list[float],
        score_seconds: float,
    ) -> float | None:
        if not anchors:
            return None
        if len(anchors) == 1 or score_seconds <= anchor_times[0]:
            return anchors[0][1]
        if score_seconds >= anchor_times[-1]:
            return anchors[-1][1]
        index = max(0, min(bisect_right(anchor_times, score_seconds) - 1, len(anchors) - 2))
        s_t, s_x = anchors[index]
        e_t, e_x = anchors[index + 1]
        dur = e_t - s_t
        if dur <= 1e-9:
            return e_x
        ratio = min(1.0, max(0.0, (score_seconds - s_t) / dur))
        return s_x + (e_x - s_x) * ratio

    def get_interpolated_playhead_x(
        self,
        playback_state: dict[str, Any],
        score_seconds: float,
    ) -> float | None:
        if playback_state.get("uses_common_timeline"):
            try:
                sequence = int(playback_state["sequence_index"])
            except (KeyError, TypeError, ValueError):
                sequence = -1
            run_idx = self._playhead_run_by_sequence.get(sequence)
            if run_idx is not None:
                anchors, times = self._playhead_runs[run_idx]
                if anchors:
                    return self._interpolate_anchor_x(anchors, times, score_seconds)
        return None

    def animate_playhead(self) -> None:
        if not self._player_is_playing:
            return

        audio_time = self._get_smooth_audio_time()
        score_time = self.audio_to_score_time(audio_time)
        if score_time < 0:
            self._render_viewport(None, None, 1)
            return

        try:
            state = self.timing_data.get_playback_state(score_time)
        except (ValueError, RuntimeError):
            return
        if state is None:
            self._render_viewport(
                self._crop_left + self._fixed_crop_width * PLAYHEAD_ANCHOR_RATIO,
                None,
                self._current_pass_no,
            )
            return

        pass_no = int(state.get("pass_no") or 1)
        playhead_x = self.get_interpolated_playhead_x(state, score_time)
        camera_x = self._get_smooth_camera_x(state, score_time, playhead_x)
        self._render_viewport(camera_x, playhead_x, pass_no)

    def _format_status_text(
        self,
        audio_time: float,
        score_time: float,
        state: dict[str, Any],
        player_state: int,
    ) -> str:
        measure_no = int(state["measure_no"])
        pass_no = int(state.get("pass_no") or 1)
        elapsed = float(state["seconds_from_measure_start"])
        has_tab_staff = state.get("has_tab_staff")
        active_items = state.get("active_items", [])
        active_records = state.get("active_events", [])

        active_event_ids = list(dict.fromkeys(
            str(event.get("event_id", ""))
            for event in active_records
            if event.get("event_id")
        ))
        active_positions = [
            self.events_by_id[eid] for eid in active_event_ids if eid in self.events_by_id
        ]

        if has_tab_staff is False:
            note_text = "TAB 데이터 없음"
        elif active_positions:
            note_text = ", ".join(
                f"{ev.get('string_name')}현 {ev.get('fret')}프렛" for ev in active_positions
            )
        elif any(item.get("kind") == "rest" for item in active_items):
            note_text = "쉼표"
        else:
            note_text = "-"

        pass_tag = f" ({pass_no}회차)" if pass_no > 1 else ""
        state_suffix = " | 일시정지" if player_state == 2 else ""
        return (
            f"오디오 {audio_time:6.2f}초 (악보 {score_time:6.2f}초)  |  "
            f"{measure_no:02d}마디{pass_tag}  |  "
            f"경과 {elapsed:.2f}초  |  "
            f"{note_text}{state_suffix}"
        )

    def update_status_only(self, audio_time: float, player_state: int) -> None:
        score_time = self.audio_to_score_time(audio_time)
        if score_time < 0:
            self.status_label.setText(
                f"오디오 {audio_time:6.2f}초  |  인트로 대기 중 (악보 시작까지 {-score_time:.2f}초)"
            )
            return

        try:
            state = self.timing_data.get_playback_state(score_time)
        except (ValueError, RuntimeError) as exc:
            self.status_label.setText(f"동기화 오류: {exc}")
            return

        if state is None:
            self.status_label.setText(f"오디오 {audio_time:.2f}초 | 악보 재생 범위 밖")
            return

        self.status_label.setText(
            self._format_status_text(audio_time, score_time, state, player_state)
        )

    def update_from_playback_time(self, audio_time: float, player_state: int) -> None:
        score_time = self.audio_to_score_time(audio_time)
        if score_time < 0:
            self._render_viewport(None, None, 1)
            self.status_label.setText(
                f"오디오 {audio_time:6.2f}초  |  인트로 대기 중 (악보 시작까지 {-score_time:.2f}초)"
            )
            return

        try:
            state = self.timing_data.get_playback_state(score_time)
        except (ValueError, RuntimeError) as exc:
            self.status_label.setText(f"동기화 오류: {exc}")
            return

        if state is None:
            self.status_label.setText(f"오디오 {audio_time:.2f}초 | 악보 재생 범위 밖")
            self._render_viewport(
                self._crop_left + self._fixed_crop_width * PLAYHEAD_ANCHOR_RATIO,
                None,
                self._current_pass_no,
            )
            return

        pass_no = int(state.get("pass_no") or 1)
        playhead_x = self.get_interpolated_playhead_x(state, score_time)
        camera_x = self._get_smooth_camera_x(state, score_time, playhead_x)
        self._render_viewport(camera_x, playhead_x, pass_no)
        self.status_label.setText(
            self._format_status_text(audio_time, score_time, state, player_state)
        )


# ============================================================
# 4. 실행 진입점
# ============================================================

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BassSync: 로컬 음원 재생과 PDF 악보의 TAB 커서를 실시간 동기화합니다."
    )
    parser.add_argument("video_id", nargs="?", default="", help="(호환용) YouTube 영상 ID")
    parser.add_argument("--audio", type=Path, required=True, help="재생할 로컬 오디오 파일 경로 (mp3/wav)")
    parser.add_argument("--pdf", type=Path, default=PDF_PATH, help="원본 PDF 악보")
    parser.add_argument("--timing", type=Path, default=TIMING_JSON_PATH, help="TAB 타이밍 JSON")
    parser.add_argument("--map", dest="map_json", type=Path, default=MAP_JSON_PATH, help="TAB 마디 매핑 JSON")
    parser.add_argument("--playback-map", type=Path, default=PLAYBACK_MAP_PATH, help="TAB 재생 좌표 JSON")
    parser.add_argument("--score-image", type=Path, default=FULL_SCORE_IMAGE_PATH, help="최종 합성 악보 이미지")
    parser.add_argument("--timeline", type=Path, default=None, help="공통 재생 타임라인 JSON")
    parser.add_argument("--scale", type=float, default=RENDER_SCALE, help="악보 렌더링 배율")
    parser.add_argument("--offset", type=float, default=0.0, help="오디오 시작 오프셋(초)")
    parser.add_argument("--manifest", type=Path, default=None, help="싱크 정보를 자동 저장할 basssync_project.json 경로")
    args = parser.parse_args(argv)

    audio_path = args.audio.expanduser().resolve()
    pdf_path = args.pdf.expanduser().resolve()
    timing_json_path = args.timing.expanduser().resolve()
    map_json_path = args.map_json.expanduser().resolve()
    playback_map_path = args.playback_map.expanduser().resolve()
    full_score_image_path = args.score_image.expanduser().resolve()
    timeline_path = args.timeline.expanduser().resolve() if args.timeline else None
    manifest_path = args.manifest.expanduser().resolve() if args.manifest else None
    render_scale = float(args.scale)

    if not audio_path.is_file():
        print(f"오디오 파일을 찾을 수 없습니다: {audio_path}", file=sys.stderr)
        return 1

    app = QApplication([sys.argv[0]])
    app.setApplicationName("BassSync")

    try:
        timing_data = TimingData(
            pdf_path=pdf_path,
            timing_json_path=timing_json_path,
            map_json_path=map_json_path,
            render_scale=render_scale,
            common_timeline_json_path=timeline_path,
        )
        metadata_path, score_metadata = load_score_metadata(pdf_path, render_scale)
        score_pixmap = QPixmap(str(full_score_image_path))
        if score_pixmap.isNull():
            raise BassSyncError(f"전체 악보 이미지를 읽지 못했습니다: {full_score_image_path}")

        alt_score_pixmaps: dict[int, QPixmap] = {}
        for alt_path in sorted(
            full_score_image_path.parent.glob(
                f"{full_score_image_path.stem}_pass*{full_score_image_path.suffix}"
            )
        ):
            pass_str = alt_path.stem.rsplit("_pass", 1)[-1]
            if pass_str.isdigit():
                pm = QPixmap(str(alt_path))
                if not pm.isNull() and pm.size() == score_pixmap.size():
                    alt_score_pixmaps[int(pass_str)] = pm

        playback_map = load_playback_map(
            playback_map_path, pdf_path, score_pixmap.width(), score_pixmap.height()
        )
        first_lyric_anchor = find_first_lyric_anchor(timeline_path)
        initial_anchors = load_sync_anchors_from_manifest(manifest_path)
        initial_volume = load_volume_from_manifest(manifest_path)

        print("=" * 68)
        print("BassSync - 로컬 음원 실시간 TAB 동기화 (반응형 확대 + 연속 스크롤 + 음량 제어)")
        print("=" * 68)
        print(f"PDF     : {pdf_path.name}")
        print(f"오디오  : {audio_path}")
        print(f"음량    : {initial_volume}%")
        print(f"앵커 수 : {len(initial_anchors)}개 (단일 오프셋 {args.offset:+.3f}초)")
        if alt_score_pixmaps:
            print(f"다중 회차 악보 이미지: {sorted(alt_score_pixmaps.keys())}회차 로드 완료")
        if first_lyric_anchor:
            print(
                f"첫 가사 : \"{first_lyric_anchor['preview']}\" "
                f"({first_lyric_anchor['measure_no']}마디, {first_lyric_anchor['time']:.2f}초)"
            )
    except Exception as exc:
        print(f"BassSync 데이터 로드 실패: {exc}", file=sys.stderr)
        return 1

    window = BassSyncWindow(
        audio_path=audio_path,
        timing_data=timing_data,
        playback_map=playback_map,
        score_pixmap=score_pixmap,
        measure_positions=score_metadata["measure_positions"],
        alt_score_pixmaps=alt_score_pixmaps,
        initial_offset=float(args.offset),
        initial_anchors=initial_anchors,
        initial_volume=initial_volume,
        manifest_path=manifest_path,
        first_lyric_anchor=first_lyric_anchor,
        timeline_path=timeline_path,
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())