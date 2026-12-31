from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

from sync.timing_data import TimingData

CAMERA_SMOOTH_WINDOW_SEC = 2.4
_CAMERA_KERNEL_OFFSETS = (-1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0)
_CAMERA_KERNEL_WEIGHTS = (1.0, 2.0, 3.0, 4.0, 5.0, 4.0, 3.0, 2.0, 1.0)
_CAMERA_KERNEL_WEIGHT_SUM = sum(_CAMERA_KERNEL_WEIGHTS)


@dataclass(frozen=True)
class VirtualSegment:
    sequence_index: int
    measure_no: int
    pass_no: int
    start_seconds: float
    end_seconds: float
    src_left: float
    src_right: float
    dst_left: float
    dst_right: float
    is_jump_boundary: bool

    @property
    def offset(self) -> float:
        return self.dst_left - self.src_left


class VirtualUnrolledStrip:
    """실제 연주 순서(measure_visits)대로 마디를 가상 일렬 배치하는 모델."""

    def __init__(
        self,
        timing_data: TimingData,
        measure_positions: dict[str, dict[str, float]],
    ) -> None:
        self.segments: list[VirtualSegment] = []
        self.by_sequence: dict[int, VirtualSegment] = {}
        self.total_width: float = 0.0
        self._cam_times: list[float] = []
        self._cam_xs: list[float] = []

        if not getattr(timing_data, "uses_common_timeline", False):
            return

        visits = getattr(timing_data, "measure_visits", [])
        cursor = 0.0
        prev_measure_no: int | None = None

        for visit in visits:
            try:
                seq = int(visit["sequence_index"])
                m_no = int(visit["measure_no"])
                pass_no = int(visit.get("pass_no") or 1)
                s_sec = float(visit["start_seconds"])
                e_sec = float(visit["end_seconds"])
                pos = measure_positions[str(m_no)]
                src_left = float(pos["left"])
                src_right = float(pos["right"])
            except (KeyError, TypeError, ValueError):
                continue

            width = src_right - src_left
            if e_sec <= s_sec or width <= 0.0:
                continue

            is_jump = prev_measure_no is not None and m_no != prev_measure_no + 1
            seg = VirtualSegment(
                sequence_index=seq,
                measure_no=m_no,
                pass_no=pass_no,
                start_seconds=s_sec,
                end_seconds=e_sec,
                src_left=src_left,
                src_right=src_right,
                dst_left=cursor,
                dst_right=cursor + width,
                is_jump_boundary=is_jump,
            )
            self.segments.append(seg)
            self.by_sequence[seq] = seg
            cursor += width
            prev_measure_no = m_no

        self.total_width = cursor
        self._build_camera_curve()

    @property
    def enabled(self) -> bool:
        return bool(self.segments) and self.total_width > 0.0

    def _build_camera_curve(self) -> None:
        if not self.segments:
            return
        times: list[float] = []
        xs: list[float] = []
        for idx, seg in enumerate(self.segments):
            if idx == 0:
                times.append(seg.start_seconds)
                xs.append(seg.dst_left)
            times.append(seg.end_seconds)
            xs.append(seg.dst_right)
        self._cam_times = times
        self._cam_xs = xs

    def _sample_raw(self, t: float) -> float:
        times = self._cam_times
        xs = self._cam_xs
        if t <= times[0]:
            return xs[0]
        if t >= times[-1]:
            return xs[-1]
        idx = bisect_right(times, t) - 1
        idx = max(0, min(len(times) - 2, idx))
        t0, t1 = times[idx], times[idx + 1]
        if t1 <= t0:
            return xs[idx]
        ratio = (t - t0) / (t1 - t0)
        return xs[idx] + (xs[idx + 1] - xs[idx]) * ratio

    def map_x(self, playback_state: dict[str, Any] | None, orig_x: float | None) -> float | None:
        if not self.enabled or playback_state is None or orig_x is None:
            return orig_x
        try:
            seq = int(playback_state["sequence_index"])
        except (KeyError, TypeError, ValueError):
            return orig_x
        seg = self.by_sequence.get(seq)
        if seg is None:
            return orig_x
        return orig_x + seg.offset

    def get_camera_x(self, score_seconds: float | None, fallback_x: float | None) -> float | None:
        if not self.enabled or score_seconds is None or not self._cam_times:
            return fallback_x
        half_window = CAMERA_SMOOTH_WINDOW_SEC * 0.5
        weighted_sum = 0.0
        for offset_norm, weight in zip(_CAMERA_KERNEL_OFFSETS, _CAMERA_KERNEL_WEIGHTS):
            weighted_sum += self._sample_raw(score_seconds + offset_norm * half_window) * weight
        return weighted_sum / _CAMERA_KERNEL_WEIGHT_SUM
