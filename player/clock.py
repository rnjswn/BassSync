from __future__ import annotations

import time

AUDIO_CLOCK_DEADBAND_SEC = 0.015       # 15ms 이내 폴링 지터 무시
AUDIO_CLOCK_SNAP_THRESHOLD_SEC = 0.15  # 150ms 초과 오차(탐색/버퍼링) 시 즉시 동기화
AUDIO_CLOCK_CORRECTION_GAIN = 0.12     # 드리프트 미세 보정 비율


class AudioClock:
    """QMediaPlayer 폴링 지터를 제거하고 단조 증가하는 고정밀 오디오 시각을 제공합니다."""

    def __init__(self) -> None:
        self._audio_base = 0.0
        self._mono_base = time.monotonic()
        self._last_emitted = 0.0
        self.is_playing = False

    def reset(self, audio_sec: float) -> None:
        now = time.monotonic()
        clamped = max(0.0, float(audio_sec))
        self._audio_base = clamped
        self._mono_base = now
        self._last_emitted = clamped

    def current_time(self, now: float | None = None) -> float:
        if not self.is_playing:
            return self._audio_base
        if now is None:
            now = time.monotonic()
        estimated = self._audio_base + max(0.0, now - self._mono_base)
        if estimated < self._last_emitted:
            estimated = self._last_emitted
        self._last_emitted = estimated
        return estimated

    def sync_from_player(self, pos_ms: int, *, snap: bool = False) -> float:
        reported = max(0.0, pos_ms / 1000.0)
        now = time.monotonic()
        if snap or not self.is_playing:
            self.reset(reported)
            return reported

        estimated = self._audio_base + max(0.0, now - self._mono_base)
        error = reported - estimated

        if abs(error) > AUDIO_CLOCK_SNAP_THRESHOLD_SEC:
            self.reset(reported)
            return reported

        if abs(error) > AUDIO_CLOCK_DEADBAND_SEC:
            correction = max(-0.012, min(0.012, error * AUDIO_CLOCK_CORRECTION_GAIN))
            new_time = max(self._last_emitted, estimated + correction)
            self._audio_base = new_time
            self._mono_base = now
            self._last_emitted = new_time
            return new_time

        return self.current_time(now)