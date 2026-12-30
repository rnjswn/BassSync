from __future__ import annotations

from bisect import bisect_right
import json
import math
from pathlib import Path
from typing import Any

from player.loaders import BassSyncError
from sync.timing_data import TimingData

CAMERA_SMOOTH_WINDOW_SEC = 2.4  # 대칭 이동 평균 창 길이(초) - 지연 0, 속도 변화 평탄화
_CAMERA_KERNEL_OFFSETS = (-1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0)
_CAMERA_KERNEL_WEIGHTS = (1.0, 2.0, 3.0, 4.0, 5.0, 4.0, 3.0, 2.0, 1.0)
_CAMERA_KERNEL_WEIGHT_SUM = sum(_CAMERA_KERNEL_WEIGHTS)


class ScoreMotionModel:
    """연속 구간 단위의 플레이헤드 앵커 곡선과 무지연 카메라 스크롤 곡선을 계산합니다."""

    def __init__(
        self,
        timing_data: TimingData,
        measure_positions: dict[str, dict[str, float]],
        events_by_id: dict[str, dict[str, Any]],
        timeline_path: Path | None = None,
    ) -> None:
        self.timing_data = timing_data
        self.measure_positions = measure_positions
        self.events_by_id = events_by_id

        self._timeline_vocal_items_by_seq: dict[int, list[dict[str, Any]]] = {}
        self._timeline_vocal_items_by_measure: dict[int, list[dict[str, Any]]] = {}
        self._timeline_lyrics_by_seq: dict[int, list[dict[str, Any]]] = {}
        self._timeline_lyrics_by_measure: dict[int, list[dict[str, Any]]] = {}
        self._load_timeline_vocal_points(timeline_path)

        self._playhead_runs: list[tuple[list[tuple[float, float]], list[float]]] = []
        self._playhead_run_by_sequence: dict[int, int] = {}
        self._build_playhead_runs()

        self._camera_runs: list[tuple[list[float], list[float]]] = []
        self._camera_run_by_sequence: dict[int, int] = {}
        self._build_camera_runs()

    def _load_timeline_vocal_points(self, timeline_path: Path | None) -> None:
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

    def get_camera_x(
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

    def _map_pdf_x_to_strip(self, measure_no: int, x_pdf: float) -> float:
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
        for key in ("x_center", "pdf_x", "x_pdf", "note_x_center"):
            val = item.get(key)
            if val is not None:
                try:
                    return self._map_pdf_x_to_strip(measure_no, float(val))
                except (KeyError, TypeError, ValueError, BassSyncError):
                    pass

        if item.get("x0") is not None and item.get("x1") is not None:
            try:
                mid = (float(item["x0"]) + float(item["x1"])) / 2.0
                return self._map_pdf_x_to_strip(measure_no, mid)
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
                return self._map_pdf_x_to_strip(measure_no, fx)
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

    def get_playhead_x(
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