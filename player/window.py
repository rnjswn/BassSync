from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from typing import Any

# Windows 기본 미디어 백엔드를 사용해 FFmpeg MFT 비디오 인코더 탐색 로그 출력 방지
os.environ.setdefault("QT_MEDIA_BACKEND", "windows")

from PySide6.QtCore import QTimer, QUrl, Qt
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from player.canvas import ScoreCanvas
from player.clock import AudioClock
from player.curves import ScoreMotionModel
from player.unrolled_strip import VirtualUnrolledStrip
from player.sync_anchors import (
    DEFAULT_VOLUME_PERCENT,
    SyncAnchorManager,
    format_mmss,
    slider_percent_to_linear_volume,
)
from sync.timing_data import TimingData

DEFAULT_VISIBLE_MEASURES = 2.6
MIN_VISIBLE_MEASURES = 1.4
MAX_VISIBLE_MEASURES = 5.0
ZOOM_STEP_MEASURES = 0.3
POLL_INTERVAL_MS = 100
VOLUME_STEP_PERCENT = 5
PLAYHEAD_ANCHOR_RATIO = 0.28  # 재생 중 막대가 머무는 화면 가로 위치 (왼쪽 28%)


class BassSyncWindow(QMainWindow):
    """로컬 오디오 재생, 반응형 악보 스크롤, 확대/축소, 다중 싱크 앵커 및 음량 제어를 담당하는 메인 창."""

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
        self.base_score_pixmap = score_pixmap
        self.alt_score_pixmaps: dict[int, QPixmap] = dict(alt_score_pixmaps or {})
        self.measure_positions = measure_positions
        self.measure_count = len(measure_positions)
        self.events_by_id: dict[str, dict[str, Any]] = playback_map["events_by_id"]
        self.first_lyric_anchor = first_lyric_anchor

        self.clock = AudioClock()
        self.sync_manager = SyncAnchorManager(
            initial_offset=initial_offset,
            initial_anchors=initial_anchors,
            manifest_path=manifest_path,
        )
        self.motion_model = ScoreMotionModel(
            timing_data=timing_data,
            measure_positions=measure_positions,
            events_by_id=self.events_by_id,
            timeline_path=timeline_path,
        )
        strip = VirtualUnrolledStrip(timing_data=timing_data, measure_positions=measure_positions)
        self.virtual_strip = strip if strip.enabled else None

        self._volume_percent = max(0, min(100, int(initial_volume)))
        self._last_nonzero_volume = (
            self._volume_percent if self._volume_percent > 0 else DEFAULT_VOLUME_PERCENT
        )
        self._is_muted = self._volume_percent == 0

        # 곡 전체 마디 폭 중앙값 기준으로 화면에 표시할 악보 폭 계산
        widths = sorted(
            float(pos["right"]) - float(pos["left"])
            for pos in self.measure_positions.values()
        )
        self._median_measure_width = widths[len(widths) // 2] if widths else 250.0
        self._visible_measures = min(DEFAULT_VISIBLE_MEASURES, float(max(1, self.measure_count)))
        self._fixed_crop_width = self._compute_crop_width()

        self._crop_left = 0.0
        self._current_pass_no = 1
        self._is_seeking = False
        self._duration_ms = 0

        self.setWindowTitle(f"BassSync - {audio_path.parent.parent.name}")
        self.setMinimumSize(640, 320)
        self.resize(1220, 580)

        self._build_ui()
        self._bind_shortcuts()
        self._init_media_player()

        self._render_viewport(None, None, 1)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.poll_audio_position)
        self.timer.start(POLL_INTERVAL_MS)

        self.playhead_timer = QTimer(self)
        self.playhead_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.playhead_timer.timeout.connect(self.animate_playhead)
        self.playhead_timer.start(16)

    # --------------------------------------------------------
    # UI 구성 및 초기화
    # --------------------------------------------------------

    def _build_ui(self) -> None:
        self.score_canvas = ScoreCanvas()
        if self.virtual_strip is not None:
            self.score_canvas.set_virtual_strip(
                self.virtual_strip, self.base_score_pixmap, self.alt_score_pixmaps
            )
        self.score_canvas.zoom_requested.connect(self.step_zoom)

        self.status_label = QLabel(
            "Space: 재생/일시정지 | ←/→: ±3초 | ↑/↓: 음량 | +/- 또는 Ctrl+휠: 확대/축소 | 1: 1마디 | L: 첫 가사 | A: 앵커"
        )
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setMinimumHeight(34)

        # 1행: 재생, 음량 및 확대/축소 컨트롤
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
        self.volume_slider.setFixedWidth(96)
        self.volume_slider.valueChanged.connect(self.on_volume_changed)
        self.volume_slider.sliderReleased.connect(self.on_volume_slider_released)

        self.volume_label = QLabel(f"{self._volume_percent}%")
        self.volume_label.setFixedWidth(36)
        self.volume_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.zoom_out_button = QPushButton("−")
        self.zoom_out_button.setFixedWidth(30)
        self.zoom_out_button.setToolTip("악보 축소 (더 많은 마디 표시)")
        self.zoom_out_button.clicked.connect(lambda: self.step_zoom(-1.0))

        self.zoom_label = QLabel(f"{self._visible_measures:.1f}마디")
        self.zoom_label.setFixedWidth(54)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.zoom_in_button = QPushButton("+")
        self.zoom_in_button.setFixedWidth(30)
        self.zoom_in_button.setToolTip("악보 확대 (더 크게 표시)")
        self.zoom_in_button.clicked.connect(lambda: self.step_zoom(1.0))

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
        control_row.addWidget(self.zoom_out_button)
        control_row.addWidget(self.zoom_label)
        control_row.addWidget(self.zoom_in_button)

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

    def _bind_shortcuts(self) -> None:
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
        QShortcut(QKeySequence(Qt.Key.Key_Plus), self).activated.connect(lambda: self.step_zoom(1.0))
        QShortcut(QKeySequence(Qt.Key.Key_Equal), self).activated.connect(lambda: self.step_zoom(1.0))
        QShortcut(QKeySequence(Qt.Key.Key_Minus), self).activated.connect(lambda: self.step_zoom(-1.0))

    def _init_media_player(self) -> None:
        self.audio_output = QAudioOutput(self)
        self._apply_audio_volume()

        self.media_player = QMediaPlayer(self)
        self.media_player.setAudioOutput(self.audio_output)
        self.media_player.durationChanged.connect(self.on_duration_changed)
        self.media_player.playbackStateChanged.connect(self.on_playback_state_changed)
        self.media_player.errorOccurred.connect(self.on_media_error)
        self.media_player.setSource(QUrl.fromLocalFile(str(self.audio_path)))

    # --------------------------------------------------------
    # 다중 싱크 앵커 제어
    # --------------------------------------------------------

    def _refresh_anchor_status_label(self) -> None:
        self.anchor_status_label.setText(self.sync_manager.format_status())

    def _save_preferences(self) -> None:
        self.sync_manager.save_to_manifest(
            volume_percent=self._volume_percent,
            is_muted=self._is_muted,
        )

    def _apply_sync_change(self) -> None:
        self._refresh_anchor_status_label()
        self._save_preferences()
        self.sync_to_position_ms(
            self.media_player.position(),
            state_code=1 if self.clock.is_playing else 2,
            snap=True,
        )

    def sync_to_measure_one(self) -> None:
        self.sync_manager.upsert(self.clock.current_time(), 0.0, "1마디")
        self._apply_sync_change()

    def sync_to_first_lyric(self) -> None:
        if not self.first_lyric_anchor:
            return
        target_score = float(self.first_lyric_anchor["time"])
        m_no = self.first_lyric_anchor.get("measure_no")
        label = f"{m_no}마디(첫가사)" if m_no else "첫가사"
        self.sync_manager.upsert(self.clock.current_time(), target_score, label)
        self._apply_sync_change()

    def add_anchor_at_current_position(self) -> None:
        current_audio = self.clock.current_time()
        current_score = max(0.0, self.sync_manager.audio_to_score_time(current_audio))
        label = f"{current_score:.1f}s"
        try:
            state = self.timing_data.get_playback_state(current_score)
            if state is not None:
                label = f"{int(state['measure_no'])}마디"
        except (ValueError, RuntimeError):
            pass
        self.sync_manager.upsert(current_audio, current_score, label)
        self._apply_sync_change()

    def adjust_nearest_offset(self, delta: float) -> None:
        self.sync_manager.adjust_nearest(self.clock.current_time(), delta)
        self._apply_sync_change()

    def reset_all_anchors(self) -> None:
        self.sync_manager.reset_all()
        self._apply_sync_change()

    # --------------------------------------------------------
    # 오디오 및 음량 제어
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
        self._save_preferences()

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
        self._save_preferences()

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
        self._save_preferences()

    def toggle_playback(self) -> None:
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        else:
            self.media_player.play()

    def stop_playback(self) -> None:
        self.media_player.stop()
        self.clock.is_playing = False
        self.clock.reset(0.0)
        self.seek_slider.setValue(0)
        self.time_label.setText(f"00:00 / {format_mmss(self._duration_ms / 1000.0)}")
        self.update_from_playback_time(0.0, 2)

    def seek_relative(self, delta_ms: int) -> None:
        target = max(0, min(self._duration_ms, self.media_player.position() + delta_ms))
        self.media_player.setPosition(target)
        self.sync_to_position_ms(target, state_code=1 if self.clock.is_playing else 2, snap=True)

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
            self.clock.is_playing = True
        else:
            self.play_button.setText("재생")
            self.clock.is_playing = False
        self.clock.reset(self.media_player.position() / 1000.0)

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
        self.sync_to_position_ms(target_ms, state_code=1 if self.clock.is_playing else 2, snap=True)

    def poll_audio_position(self) -> None:
        state = self.media_player.playbackState()
        pos_ms = self.media_player.position()
        if not self._is_seeking:
            self.seek_slider.setValue(pos_ms)
            self.time_label.setText(
                f"{format_mmss(pos_ms / 1000.0)} / {format_mmss(self._duration_ms / 1000.0)}"
            )

        if state == QMediaPlayer.PlaybackState.PlayingState:
            smooth_t = self.clock.sync_from_player(pos_ms, snap=False)
            self.update_status_only(smooth_t, 1)
        elif state == QMediaPlayer.PlaybackState.PausedState:
            smooth_t = self.clock.sync_from_player(pos_ms, snap=False)
            self.update_from_playback_time(smooth_t, 2)

    def sync_to_position_ms(self, pos_ms: int, state_code: int = 1, *, snap: bool = False) -> None:
        self.clock.is_playing = state_code == 1
        smooth_t = self.clock.sync_from_player(pos_ms, snap=snap)
        self.update_from_playback_time(smooth_t, state_code)

    # --------------------------------------------------------
    # 확대/축소, 렌더링 및 상태 표시
    # --------------------------------------------------------

    def _compute_crop_width(self) -> float:
        target = self._median_measure_width * min(self._visible_measures, float(self.measure_count))
        return max(1.0, min(target, float(self.base_score_pixmap.width())))

    def step_zoom(self, direction: float) -> None:
        """direction > 0: 확대(마디 수 감소), direction < 0: 축소(마디 수 증가)."""
        delta = -ZOOM_STEP_MEASURES if direction > 0 else ZOOM_STEP_MEASURES
        max_visible = min(MAX_VISIBLE_MEASURES, float(max(1, self.measure_count)))
        new_val = round(
            max(MIN_VISIBLE_MEASURES, min(max_visible, self._visible_measures + delta)),
            1,
        )
        if abs(new_val - self._visible_measures) < 1e-6:
            return
        self._visible_measures = new_val
        self._fixed_crop_width = self._compute_crop_width()
        self.zoom_label.setText(f"{self._visible_measures:.1f}마디")
        self.update_from_playback_time(
            self.clock.current_time(),
            1 if self.clock.is_playing else 2,
        )

    def _render_viewport(
        self,
        camera_x: float | None,
        playhead_full_x: float | None,
        pass_no: int = 1,
    ) -> None:
        effective_pass = pass_no if pass_no in self.alt_score_pixmaps else 1
        source_pixmap = self.alt_score_pixmaps.get(effective_pass, self.base_score_pixmap)
        strip_width = self.virtual_strip.total_width if self.virtual_strip is not None else float(source_pixmap.width())
        max_crop_left = max(0.0, strip_width - self._fixed_crop_width)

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

    def animate_playhead(self) -> None:
        if not self.clock.is_playing:
            return

        audio_time = self.clock.current_time()
        score_time = self.sync_manager.audio_to_score_time(audio_time)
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
        playhead_x = self.motion_model.get_playhead_x(state, score_time)
        if self.virtual_strip is not None:
            playhead_x = self.virtual_strip.map_x(state, playhead_x)
            camera_x = self.virtual_strip.get_camera_x(score_time, playhead_x)
        else:
            camera_x = self.motion_model.get_camera_x(state, score_time, playhead_x)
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
        score_time = self.sync_manager.audio_to_score_time(audio_time)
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
        score_time = self.sync_manager.audio_to_score_time(audio_time)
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
        playhead_x = self.motion_model.get_playhead_x(state, score_time)
        if self.virtual_strip is not None:
            playhead_x = self.virtual_strip.map_x(state, playhead_x)
            camera_x = self.virtual_strip.get_camera_x(score_time, playhead_x)
        else:
            camera_x = self.motion_model.get_camera_x(state, score_time, playhead_x)
        self._render_viewport(camera_x, playhead_x, pass_no)
        self.status_label.setText(
            self._format_status_text(audio_time, score_time, state, player_state)
        )

    def closeEvent(self, event) -> None:  # noqa: N802
        self.timer.stop()
        self.playhead_timer.stop()
        self.media_player.stop()
        self._save_preferences()
        super().closeEvent(event)