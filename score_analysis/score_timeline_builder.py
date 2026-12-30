from __future__ import annotations

"""
BassSync - 공통 재생 타임라인 생성기

입력:
  - tab_timing.json
  - vocal_timing.json
  - score_structure.json

기능:
  - 인쇄 마디 번호를 실제 연주 순서(playback_sequence)에 연결
  - 반복된 마디의 TAB / 보컬 음표 / 쉼표 / 가사에 별도 재생 시점 부여
  - 가사 두 줄이 있는 반복 구간(17~24마디)은 1회차/2회차 대안으로 구분
  - 음표 onset/duration의 기존 신뢰도와 마디 리듬 진단을 그대로 보존
  - 리듬 오류를 임의로 보정하거나 마디 길이를 변경하지 않음

주의:
  - TAB 음표의 string/fret 상세 정보는 tab_timing.json에 포함되어 있지 않습니다.
    이 파일은 event_id와 timing slot을 유지합니다. 화면 좌표/프렛 정보는
    기존 tab_playback_map.json 또는 tab_measure_map.json과 event_id로 연결해야 합니다.
  - 8분음표 해머온 공유 슬롯의 목표 이벤트는 정확한 슬롯 내부 onset을 모릅니다.
    임의의 onset을 생성하지 않고 None으로 유지합니다.
  - vocal_timing.json의 리듬 불일치 마디 onset은 잠정값으로 표시합니다.
"""

import argparse
import csv
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_TAB_JSON = PROJECT_ROOT / "tab_timing" / "tab_timing.json"
DEFAULT_VOCAL_JSON = PROJECT_ROOT / "vocal_timing" / "vocal_timing.json"
DEFAULT_STRUCTURE_JSON = PROJECT_ROOT / "score_structure" / "score_structure.json"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "score_timeline"

EPSILON = 1e-6


class TimelineBuildError(RuntimeError):
    """타임라인 입력 또는 매핑 검증 오류."""


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"입력 JSON을 찾을 수 없습니다: {path}")
    try:
        with path.open("r", encoding="utf-8-sig") as file:
            value = json.load(file)
    except json.JSONDecodeError as exc:
        raise TimelineBuildError(
            f"JSON 문법 오류: {path} ({exc.lineno}행 {exc.colno}열)"
        ) from exc
    if not isinstance(value, dict):
        raise TimelineBuildError(f"JSON 최상위 구조가 객체가 아닙니다: {path}")
    return value


def as_int(value: Any, field: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise TimelineBuildError(f"{field} 값을 정수로 변환할 수 없습니다: {value!r}") from exc


def as_float(value: Any, field: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise TimelineBuildError(f"{field} 값을 숫자로 변환할 수 없습니다: {value!r}") from exc
    if not math.isfinite(result):
        raise TimelineBuildError(f"{field} 값이 유한수가 아닙니다: {value!r}")
    return result


def measure_index(records: list[dict[str, Any]], source_name: str) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    for row in records:
        number = as_int(row.get("measure_no"), f"{source_name}.measure_no")
        if number in result:
            raise TimelineBuildError(f"{source_name}에 {number}마디가 중복되어 있습니다.")
        result[number] = row
    return result


def compare_meter_maps(*maps: dict[str, Any]) -> None:
    normalized = []
    for index, meter_map in enumerate(maps, start=1):
        current = {}
        for key, value in meter_map.items():
            measure = int(key)
            if isinstance(value, dict):
                numerator = int(value["numerator"])
                denominator = int(value["denominator"])
            else:
                raise TimelineBuildError(f"박자표 형식이 올바르지 않습니다: {key}={value!r}")
            current[measure] = (numerator, denominator)
        normalized.append(current)
    if any(item != normalized[0] for item in normalized[1:]):
        raise TimelineBuildError(
            "TAB / 보컬 / 연주 구조 JSON의 박자표 변경 정보가 서로 다릅니다. "
            "각 JSON을 같은 PDF 설정으로 다시 생성했는지 확인하세요."
        )


def validate_inputs(
    tab: dict[str, Any],
    vocal: dict[str, Any],
    structure: dict[str, Any],
) -> tuple[float, float, int, dict[int, dict[str, Any]], dict[int, dict[str, Any]], list[dict[str, Any]], list[str]]:
    warnings: list[str] = []

    pdf_names = {
        str(tab.get("source_pdf", "")),
        str(vocal.get("source_pdf", "")),
        str(structure.get("source_pdf", "")),
    }
    if len(pdf_names) != 1 or not next(iter(pdf_names)):
        raise TimelineBuildError(
            "세 JSON의 source_pdf가 일치하지 않습니다: " + ", ".join(sorted(pdf_names))
        )

    vocal_hash = vocal.get("source_pdf_sha256")
    structure_hash = structure.get("source_pdf_sha256")
    if vocal_hash and structure_hash and vocal_hash != structure_hash:
        raise TimelineBuildError("보컬 JSON과 연주 구조 JSON의 PDF SHA-256이 다릅니다.")
    if not tab.get("source_pdf_sha256"):
        warnings.append(
            "tab_timing.json에는 source_pdf_sha256가 없어 TAB 타이밍의 PDF 원본 해시는 "
            "암호학적으로 검증하지 못했습니다. source_pdf 파일명은 일치합니다."
        )

    bpm_values = [
        as_float(tab.get("tempo_bpm"), "tab.tempo_bpm"),
        as_float(vocal.get("tempo_bpm"), "vocal.tempo_bpm"),
        as_float(structure.get("bpm_for_seconds"), "structure.bpm_for_seconds"),
    ]
    if max(bpm_values) - min(bpm_values) > 1e-4:
        raise TimelineBuildError(f"세 JSON의 BPM이 일치하지 않습니다: {bpm_values}")
    bpm = bpm_values[0]
    if bpm <= 0:
        raise TimelineBuildError(f"BPM은 0보다 커야 합니다: {bpm}")

    sec_per_beat_values = [
        as_float(tab.get("seconds_per_quarter_beat"), "tab.seconds_per_quarter_beat"),
        as_float(vocal.get("seconds_per_quarter_beat"), "vocal.seconds_per_quarter_beat"),
    ]
    expected_sec_per_beat = 60.0 / bpm
    if any(abs(value - expected_sec_per_beat) > 1e-4 for value in sec_per_beat_values):
        raise TimelineBuildError(
            "초/박자 값이 BPM과 일치하지 않습니다. "
            f"기대값={expected_sec_per_beat}, 입력값={sec_per_beat_values}"
        )
    sec_per_beat = expected_sec_per_beat

    compare_meter_maps(
        tab.get("time_signature_changes", {}),
        vocal.get("time_signature_changes", {}),
        structure.get("meter_changes", {}),
    )

    tab_measures = measure_index(tab.get("measures", []), "TAB")
    vocal_measures = measure_index(vocal.get("measures", []), "vocal")
    printed_count = as_int(structure.get("printed_measure_count"), "printed_measure_count")

    expected = set(range(1, printed_count + 1))
    if set(tab_measures) != expected:
        raise TimelineBuildError("TAB 타이밍의 마디 목록이 1~인쇄 마디 수와 일치하지 않습니다.")
    if set(vocal_measures) != expected:
        raise TimelineBuildError("보컬 타이밍의 마디 목록이 1~인쇄 마디 수와 일치하지 않습니다.")

    sequence = structure.get("playback_sequence")
    if not isinstance(sequence, list) or not sequence:
        raise TimelineBuildError("score_structure.json에 playback_sequence가 없습니다.")

    sequence_indices = [as_int(row.get("sequence_index"), "sequence_index") for row in sequence]
    expected_indices = list(range(1, len(sequence) + 1))
    if sequence_indices != expected_indices:
        raise TimelineBuildError("playback_sequence의 sequence_index가 1부터 연속적이지 않습니다.")

    visited = Counter(as_int(row.get("measure_no"), "playback_sequence.measure_no") for row in sequence)
    missing = sorted(expected - set(visited))
    invalid = sorted(set(visited) - expected)
    if missing or invalid:
        raise TimelineBuildError(
            f"재생 순서의 인쇄 마디 참조가 잘못되었습니다. 누락={missing}, 범위 밖={invalid}"
        )

    if structure.get("validation", {}).get("all_printed_measures_visited") is False:
        raise TimelineBuildError("score_structure.json에서 모든 인쇄 마디 방문 검증이 실패했습니다.")

    for visit in sequence:
        number = as_int(visit.get("measure_no"), "sequence.measure_no")
        tab_measure = tab_measures[number]
        vocal_measure = vocal_measures[number]
        expected_page = as_int(visit.get("page_no"), "sequence.page_no")
        expected_system = as_int(visit.get("system_no"), "sequence.system_no")
        for label, measure in (("TAB", tab_measure), ("vocal", vocal_measure)):
            if as_int(measure.get("page_no"), f"{label}.page_no") != expected_page:
                raise TimelineBuildError(
                    f"{number}마디 페이지가 playback_sequence와 {label} JSON에서 다릅니다."
                )
            if as_int(measure.get("score_system_no"), f"{label}.score_system_no") != expected_system:
                raise TimelineBuildError(
                    f"{number}마디 시스템이 playback_sequence와 {label} JSON에서 다릅니다."
                )
        duration = as_float(visit.get("duration_beats"), "sequence.duration_beats")
        for label, measure in (("TAB", tab_measure), ("vocal", vocal_measure)):
            measure_duration = as_float(
                measure.get("measure_duration_beats"), f"{label}.measure_duration_beats"
            )
            if abs(duration - measure_duration) > EPSILON:
                raise TimelineBuildError(
                    f"{number}마디 길이가 playback_sequence와 {label} JSON에서 다릅니다: "
                    f"{duration} vs {measure_duration}"
                )

    sequence_total_beats = as_float(sequence[-1].get("end_beat"), "sequence.end_beat")
    sequence_total_seconds = as_float(sequence[-1].get("end_seconds"), "sequence.end_seconds")
    if abs(sequence_total_seconds - sequence_total_beats * sec_per_beat) > 0.01:
        raise TimelineBuildError("연주 구조 JSON의 마지막 초 값이 BPM/박자와 일치하지 않습니다.")

    return (
        bpm,
        sec_per_beat,
        printed_count,
        tab_measures,
        vocal_measures,
        sequence,
        warnings,
    )


def local_to_absolute(
    visit: dict[str, Any],
    local_beat: Any,
    sec_per_beat: float,
    field: str,
) -> tuple[float | None, float | None]:
    if local_beat is None:
        return None, None
    local = as_float(local_beat, field)
    absolute_beat = as_float(visit["start_beat"], "visit.start_beat") + local
    return absolute_beat, absolute_beat * sec_per_beat


def build_timeline(
    tab: dict[str, Any],
    vocal: dict[str, Any],
    structure: dict[str, Any],
    inputs: tuple,
) -> dict[str, Any]:
    bpm, sec_per_beat, printed_count, tab_measures, vocal_measures, sequence, warnings = inputs

    vocal_note_lookup = {str(row["note_id"]): row for row in vocal.get("notes", [])}
    vocal_rest_lookup = {str(row["rest_id"]): row for row in vocal.get("rests", [])}
    lyrics_by_measure: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for lyric in vocal.get("lyrics", []):
        lyrics_by_measure[as_int(lyric.get("measure_no"), "lyric.measure_no")].append(lyric)
    for rows in lyrics_by_measure.values():
        rows.sort(
            key=lambda row: (
                as_int(row.get("lyric_line_index", 1), "lyric_line_index"),
                as_int(row.get("char_index_in_line", 0), "char_index_in_line"),
                as_float(row.get("x_center", 0), "lyric.x_center"),
            )
        )

    tab_tie_chain_lookup = {
        str(row["tie_chain_id"]): row for row in tab.get("tie_chains", [])
    }

    # 시스템별 가사 행 개수: 반복 구간의 1/2행을 대안 가사로 구분하는 데 사용.
    lyric_lines_by_system: dict[tuple[int, int], set[str]] = defaultdict(set)
    line_indexes_by_system: dict[tuple[int, int], set[int]] = defaultdict(set)
    for lyric in vocal.get("lyrics", []):
        key = (
            as_int(lyric.get("page_no"), "lyric.page_no"),
            as_int(lyric.get("score_system_no"), "lyric.score_system_no"),
        )
        lyric_lines_by_system[key].add(str(lyric.get("lyric_line_id", "")))
        line_indexes_by_system[key].add(as_int(lyric.get("lyric_line_index", 1), "lyric_line_index"))

    repeat_start = structure.get("structure", {}).get("repeat_start_measure")
    repeat_end = structure.get("structure", {}).get("repeat_end_measure")
    repeat_start = int(repeat_start) if repeat_start is not None else None
    repeat_end = int(repeat_end) if repeat_end is not None else None

    measure_visits: list[dict[str, Any]] = []
    tab_event_occurrences: list[dict[str, Any]] = []
    tab_rest_occurrences: list[dict[str, Any]] = []
    vocal_note_occurrences: list[dict[str, Any]] = []
    vocal_rest_occurrences: list[dict[str, Any]] = []
    lyric_occurrences: list[dict[str, Any]] = []
    timeline_events: list[dict[str, Any]] = []

    # 반복을 고려해 TAB 타이 시작 이벤트의 실제 시작 시점을 미리 계산.
    tie_start_by_visit: dict[tuple[int, str], dict[str, Any]] = {}
    active_tie_starts: dict[tuple[int, str], dict[str, Any]] = {}
    for visit in sequence:
        seq = as_int(visit["sequence_index"], "sequence_index")
        measure_no = as_int(visit["measure_no"], "measure_no")
        tab_measure = tab_measures[measure_no]
        for item in tab_measure.get("items", []):
            chain_id = item.get("tie_chain_id")
            if chain_id and item.get("kind") == "note_slot":
                info = {
                    "sequence_index": seq,
                    "measure_no": measure_no,
                    "start_beat": as_float(visit["start_beat"], "start_beat")
                    + as_float(item.get("onset_beat", 0.0), "tab_item.onset_beat"),
                    "start_seconds": (
                        as_float(visit["start_beat"], "start_beat")
                        + as_float(item.get("onset_beat", 0.0), "tab_item.onset_beat")
                    ) * sec_per_beat,
                    "start_event_id": (item.get("event_ids") or [None])[0],
                }
                tie_start_by_visit[(seq, str(chain_id))] = info
                active_tie_starts[(as_int(visit.get("pass_no", 1), "pass_no"), str(chain_id))] = info

    lyric_active_count = 0
    lyric_inactive_count = 0
    tab_item_count = 0

    for visit in sequence:
        sequence_index = as_int(visit["sequence_index"], "sequence_index")
        measure_no = as_int(visit["measure_no"], "measure_no")
        page_no = as_int(visit["page_no"], "page_no")
        system_no = as_int(visit["system_no"], "system_no")
        pass_no = as_int(visit.get("pass_no", 1), "pass_no")

        playback_start_beat = as_float(visit["start_beat"], "visit.start_beat")
        playback_start_seconds = as_float(visit["start_seconds"], "visit.start_seconds")
        measure_beats = as_float(visit["duration_beats"], "visit.duration_beats")
        playback_end_beat = playback_start_beat + measure_beats
        playback_end_seconds = playback_end_beat * sec_per_beat

        tab_measure = tab_measures[measure_no]
        vocal_measure = vocal_measures[measure_no]

        # ---------- TAB ----------
        tab_items_for_visit: list[dict[str, Any]] = []
        tab_status = str(tab_measure.get("timing_status", "unknown"))
        for item_index, item in enumerate(tab_measure.get("items", []), start=1):
            tab_item_count += 1
            kind = str(item.get("kind", "unknown"))
            local_onset = item.get("onset_beat")
            local_duration = item.get("duration_beats")
            absolute_onset, onset_seconds = local_to_absolute(
                visit, local_onset, sec_per_beat, "tab_item.onset_beat"
            )
            item_id = f"tabitem:{sequence_index}:{measure_no}:{item_index}"
            event_ids = [str(value) for value in item.get("event_ids", [])]

            record = {
                "occurrence_id": item_id,
                "sequence_index": sequence_index,
                "measure_no": measure_no,
                "pass_no": pass_no,
                "section": visit.get("section"),
                "kind": kind,
                "slot_type": item.get("slot_type"),
                "event_ids": event_ids,
                "x_center": item.get("x_center"),
                "onset_beat_in_measure": local_onset,
                "playback_onset_beat": absolute_onset,
                "playback_onset_seconds": onset_seconds,
                "duration_beats": local_duration,
                "duration_seconds": (
                    as_float(local_duration, "tab_item.duration_beats") * sec_per_beat
                    if local_duration is not None else None
                ),
                "timing_status": tab_status,
                "has_tab_staff": bool(tab_measure.get("has_tab_staff", False)),
                "hammer_on_link_id": item.get("hammer_on_link_id"),
                "tie_chain_id": item.get("tie_chain_id"),
                "sustain_duration_beats": item.get("sustain_duration_beats"),
                "source_item_index": item_index,
            }

            if kind == "tie_continuation":
                chain_id = str(item.get("tie_chain_id", ""))
                tie_info = active_tie_starts.get((pass_no, chain_id))
                if tie_info is None:
                    # fallback: the chain start should be unique for this score;
                    # report unresolved rather than inventing an attack time.
                    record["tie_start_resolved"] = False
                    record["sustain_start_beat"] = None
                    record["sustain_start_seconds"] = None
                else:
                    record["tie_start_resolved"] = True
                    record["sustain_start_beat"] = tie_info["start_beat"]
                    record["sustain_start_seconds"] = tie_info["start_seconds"]
                record["is_attack"] = False
                for event_id in event_ids:
                    tab_event_occurrences.append({
                        "occurrence_id": f"tabevent:{sequence_index}:{event_id}",
                        "event_id": event_id,
                        "slot_occurrence_id": item_id,
                        "sequence_index": sequence_index,
                        "measure_no": measure_no,
                        "pass_no": pass_no,
                        "section": visit.get("section"),
                        "event_role": "tie_continuation",
                        "event_index_in_slot": event_ids.index(event_id) + 1,
                        "x_center": item.get("x_center"),
                        "is_attack": False,
                        "onset_is_known": False,
                        "onset_beat_in_measure": None,
                        "playback_onset_beat": None,
                        "playback_onset_seconds": None,
                        "slot_onset_beat": local_onset,
                        "slot_playback_onset_seconds": onset_seconds,
                        "duration_beats": 0.0,
                        "sustain_start_beat": record.get("sustain_start_beat"),
                        "sustain_start_seconds": record.get("sustain_start_seconds"),
                        "timing_status": tab_status,
                        "tie_chain_id": chain_id,
                    })
            elif kind == "note_slot":
                record["is_attack"] = True
                if item.get("tie_chain_id"):
                    record["effective_sustain_duration_beats"] = item.get("sustain_duration_beats")
                else:
                    record["effective_sustain_duration_beats"] = local_duration

                for event_index, event_id in enumerate(event_ids):
                    is_shared_h_target = (
                        item.get("slot_type") == "hammer_on_eighth_slot" and event_index > 0
                    )
                    role = (
                        "hammer_on_target_within_shared_slot"
                        if is_shared_h_target
                        else ("tie_start" if item.get("tie_chain_id") else "note_attack")
                    )
                    event_onset_beat = None if is_shared_h_target else absolute_onset
                    event_onset_seconds = None if is_shared_h_target else onset_seconds
                    event_duration = None if is_shared_h_target else local_duration
                    sustain_duration = item.get("sustain_duration_beats")
                    if event_onset_beat is not None and sustain_duration is not None:
                        event_end_beat = event_onset_beat + as_float(
                            sustain_duration, "tab.sustain_duration_beats"
                        )
                    elif event_onset_beat is not None and event_duration is not None:
                        event_end_beat = event_onset_beat + as_float(
                            event_duration, "tab.duration_beats"
                        )
                    else:
                        event_end_beat = None

                    tab_event_occurrences.append({
                        "occurrence_id": f"tabevent:{sequence_index}:{event_id}",
                        "event_id": event_id,
                        "slot_occurrence_id": item_id,
                        "sequence_index": sequence_index,
                        "measure_no": measure_no,
                        "pass_no": pass_no,
                        "section": visit.get("section"),
                        "event_role": role,
                        "event_index_in_slot": event_index + 1,
                        "x_center": item.get("x_center"),
                        "is_attack": not is_shared_h_target,
                        "onset_is_known": not is_shared_h_target,
                        "onset_beat_in_measure": None if is_shared_h_target else local_onset,
                        "playback_onset_beat": event_onset_beat,
                        "playback_onset_seconds": event_onset_seconds,
                        "slot_onset_beat": local_onset,
                        "slot_playback_onset_seconds": onset_seconds,
                        "duration_beats": event_duration,
                        "duration_seconds": (
                            as_float(event_duration, "tab_event.duration_beats") * sec_per_beat
                            if event_duration is not None else None
                        ),
                        "playback_end_beat": event_end_beat,
                        "playback_end_seconds": (
                            event_end_beat * sec_per_beat if event_end_beat is not None else None
                        ),
                        "timing_status": tab_status,
                        "slot_type": item.get("slot_type"),
                        "hammer_on_link_id": item.get("hammer_on_link_id"),
                        "tie_chain_id": item.get("tie_chain_id"),
                        "sustain_duration_beats": sustain_duration,
                    })
            elif kind == "rest":
                rest_record = {
                    **record,
                    "glyph": item.get("glyph"),
                    "is_attack": False,
                }
                tab_rest_occurrences.append(rest_record)

            tab_items_for_visit.append(record)

        # ---------- VOCAL NOTES / RESTS ----------
        vocal_items_for_visit: list[dict[str, Any]] = []
        vocal_note_occurrence_ids: dict[str, str] = {}
        vocal_status = str(vocal_measure.get("timing_status", "unknown"))
        vocal_measure_bad = vocal_status != "ok"

        for item_index, item in enumerate(vocal_measure.get("items", []), start=1):
            kind = str(item.get("kind", "unknown"))
            local_onset = item.get("onset_beat_in_measure")
            local_duration = item.get("duration_beats")
            absolute_onset, onset_seconds = local_to_absolute(
                visit, local_onset, sec_per_beat, "vocal_item.onset_beat_in_measure"
            )
            item_id = f"vocalitem:{sequence_index}:{measure_no}:{item_index}"

            if kind == "note":
                note_id = str(item.get("note_id", ""))
                note = vocal_note_lookup.get(note_id)
                if note is None:
                    raise TimelineBuildError(
                        f"보컬 마디 {measure_no}의 note_id를 notes 배열에서 찾지 못했습니다: {note_id}"
                    )
                duration_value = local_duration
                if duration_value is None:
                    duration_value = note.get("duration_beats")
                occurrence_id = f"vocalnote:{sequence_index}:{note_id}"
                local_end = (
                    as_float(local_onset, "vocal onset")
                    + as_float(duration_value, "vocal duration")
                    if local_onset is not None and duration_value is not None else None
                )
                confidence = str(note.get("onset_confidence", "unknown"))
                if vocal_measure_bad:
                    timing_quality = "provisional_measure_rhythm_mismatch"
                elif confidence == "low":
                    timing_quality = "low_confidence_onset"
                elif confidence == "medium":
                    timing_quality = "estimated_onset"
                else:
                    timing_quality = "source_confidence_" + confidence

                note_occurrence = {
                    "occurrence_id": occurrence_id,
                    "note_id": note_id,
                    "sequence_index": sequence_index,
                    "measure_no": measure_no,
                    "pass_no": pass_no,
                    "section": visit.get("section"),
                    "page_no": page_no,
                    "system_no": system_no,
                    "pitch": note.get("pitch", item.get("pitch")),
                    "midi_pitch": note.get("midi_pitch"),
                    "note_letter": note.get("note_letter"),
                    "octave": note.get("octave"),
                    "x_center": note.get("x_center", item.get("x_center")),
                    "y_center": note.get("y_center"),
                    "onset_beat_in_measure": local_onset,
                    "playback_onset_beat": absolute_onset,
                    "playback_onset_seconds": onset_seconds,
                    "duration_beats": duration_value,
                    "duration_seconds": (
                        as_float(duration_value, "vocal.duration_beats") * sec_per_beat
                        if duration_value is not None else None
                    ),
                    "playback_end_beat": (
                        absolute_onset + as_float(duration_value, "vocal.duration_beats")
                        if absolute_onset is not None and duration_value is not None else None
                    ),
                    "playback_end_seconds": (
                        (absolute_onset + as_float(duration_value, "vocal.duration_beats")) * sec_per_beat
                        if absolute_onset is not None and duration_value is not None else None
                    ),
                    "rhythm_type": note.get("rhythm_type", item.get("rhythm_type")),
                    "duration_source": note.get("duration_source"),
                    "duration_confidence": note.get("duration_confidence"),
                    "onset_confidence": confidence,
                    "timing_quality": timing_quality,
                    "measure_timing_status": vocal_status,
                    "measure_rhythm_sum_beats": vocal_measure.get("rhythm_sum_beats"),
                    "measure_duration_beats": measure_beats,
                    "exceeds_measure_bounds": local_end is not None and local_end > measure_beats + EPSILON,
                    "source_note": note,
                }
                vocal_note_occurrences.append(note_occurrence)
                vocal_note_occurrence_ids[note_id] = occurrence_id

                vocal_items_for_visit.append({
                    "occurrence_id": item_id,
                    "kind": kind,
                    "source_note_id": note_id,
                    "note_occurrence_id": occurrence_id,
                    "onset_beat_in_measure": local_onset,
                    "playback_onset_beat": absolute_onset,
                    "playback_onset_seconds": onset_seconds,
                    "duration_beats": duration_value,
                    "timing_quality": timing_quality,
                })

            elif kind == "rest":
                rest_id = str(item.get("rest_id", ""))
                rest = vocal_rest_lookup.get(rest_id, {})
                rest_occurrence = {
                    "occurrence_id": f"vocalrest:{sequence_index}:{rest_id}",
                    "rest_id": rest_id,
                    "sequence_index": sequence_index,
                    "measure_no": measure_no,
                    "pass_no": pass_no,
                    "section": visit.get("section"),
                    "page_no": page_no,
                    "system_no": system_no,
                    "glyph": rest.get("glyph", item.get("glyph")),
                    "rhythm_type": rest.get("rhythm_type", item.get("rhythm_type")),
                    "onset_beat_in_measure": local_onset,
                    "playback_onset_beat": absolute_onset,
                    "playback_onset_seconds": onset_seconds,
                    "duration_beats": local_duration,
                    "duration_seconds": (
                        as_float(local_duration, "vocal_rest.duration_beats") * sec_per_beat
                        if local_duration is not None else None
                    ),
                    "measure_timing_status": vocal_status,
                    "timing_quality": "provisional_measure_rhythm_mismatch" if vocal_measure_bad else "measure_rhythm_ok",
                }
                vocal_rest_occurrences.append(rest_occurrence)
                vocal_items_for_visit.append({
                    "occurrence_id": item_id,
                    "kind": kind,
                    "source_rest_id": rest_id,
                    "onset_beat_in_measure": local_onset,
                    "playback_onset_beat": absolute_onset,
                    "playback_onset_seconds": onset_seconds,
                    "duration_beats": local_duration,
                })

        # ---------- LYRICS ----------
        system_key = (page_no, system_no)
        system_line_count = len(lyric_lines_by_system.get(system_key, set()))
        is_repeated_body = (
            repeat_start is not None
            and repeat_end is not None
            and repeat_start <= measure_no <= repeat_end
            and system_line_count > 1
        )
        active_variant_index = pass_no if is_repeated_body else None

        lyrics_for_visit: list[dict[str, Any]] = []
        for lyric in lyrics_by_measure.get(measure_no, []):
            lyric_event_id = str(lyric["lyric_event_id"])
            line_index = as_int(lyric.get("lyric_line_index", 1), "lyric_line_index")
            local_onset = lyric.get("onset_beat_in_measure")
            absolute_onset, onset_seconds = local_to_absolute(
                visit, local_onset, sec_per_beat, "lyric.onset_beat_in_measure"
            )
            source_note_id = lyric.get("matched_note_id")
            matched_occurrence_id = (
                vocal_note_occurrence_ids.get(str(source_note_id))
                if source_note_id is not None else None
            )
            if is_repeated_body:
                active_for_pass = line_index == active_variant_index
                selection_rule = "lyric_line_index_matches_repeat_pass"
            else:
                active_for_pass = True
                selection_rule = "single_lyric_line_or_non_repeat_section"

            lyric_record = {
                "occurrence_id": f"lyric:{sequence_index}:{lyric_event_id}",
                "lyric_event_id": lyric_event_id,
                "sequence_index": sequence_index,
                "measure_no": measure_no,
                "pass_no": pass_no,
                "section": visit.get("section"),
                "page_no": page_no,
                "system_no": system_no,
                "lyric_line_id": lyric.get("lyric_line_id"),
                "lyric_line_index": line_index,
                "char_index_in_line": lyric.get("char_index_in_line"),
                "char": lyric.get("char"),
                "x_center": lyric.get("x_center"),
                "y_center": lyric.get("y_center"),
                "matched_note_id": source_note_id,
                "matched_note_occurrence_id": matched_occurrence_id,
                "note_x_error_pt": lyric.get("note_x_error_pt"),
                "lyric_mapping_status": lyric.get("lyric_mapping_status"),
                "onset_beat_in_measure": local_onset,
                "playback_onset_beat": absolute_onset,
                "playback_onset_seconds": onset_seconds,
                "timing_quality": (
                    "provisional_matched_note_timing"
                    if vocal_measure_bad else "inherited_from_matched_vocal_note"
                ),
                "is_alternative_lyric": is_repeated_body,
                "active_for_this_pass": active_for_pass,
                "selection_rule": selection_rule,
            }
            lyric_occurrences.append(lyric_record)
            lyrics_for_visit.append(lyric_record["occurrence_id"])
            if active_for_pass:
                lyric_active_count += 1
            else:
                lyric_inactive_count += 1

        measure_visits.append({
            "sequence_index": sequence_index,
            "measure_no": measure_no,
            "page_no": page_no,
            "system_no": system_no,
            "pass_no": pass_no,
            "section": visit.get("section"),
            "x0": visit.get("x0"),
            "x1": visit.get("x1"),
            "start_beat": playback_start_beat,
            "start_seconds": playback_start_seconds,
            "duration_beats": measure_beats,
            "duration_seconds": measure_beats * sec_per_beat,
            "end_beat": playback_end_beat,
            "end_seconds": playback_end_seconds,
            "meter_beats": visit.get("meter_beats"),
            "tab": {
                "has_staff": bool(tab_measure.get("has_tab_staff", False)),
                "timing_status": tab_status,
                "event_count": tab_measure.get("event_count", 0),
                "items": tab_items_for_visit,
            },
            "vocal": {
                "timing_status": vocal_status,
                "rhythm_sum_beats": vocal_measure.get("rhythm_sum_beats"),
                "rhythm_difference_beats": vocal_measure.get("rhythm_difference_beats"),
                "note_count": vocal_measure.get("note_count", 0),
                "rest_count": vocal_measure.get("rest_count", 0),
                "items": vocal_items_for_visit,
            },
            "lyrics": {
                "occurrence_ids": lyrics_for_visit,
                "line_count_in_source_system": system_line_count,
                "alternative_line_selection": is_repeated_body,
                "active_line_index": active_variant_index,
            },
        })

    # timeline_events는 재생 위치 기준으로 정렬 가능한 note/rest/lyric 참조 테이블.
    for event in tab_event_occurrences:
        timeline_events.append({
            "part": "tab",
            "kind": "note_event",
            "occurrence_id": event["occurrence_id"],
            "source_event_id": event["event_id"],
            "sequence_index": event["sequence_index"],
            "measure_no": event["measure_no"],
            "pass_no": event["pass_no"],
            "onset_seconds": event["playback_onset_seconds"],
            "slot_onset_seconds": event["slot_playback_onset_seconds"],
            "timing_known": event["onset_is_known"],
            "event_role": event["event_role"],
        })
    for event in vocal_note_occurrences:
        timeline_events.append({
            "part": "vocal",
            "kind": "note",
            "occurrence_id": event["occurrence_id"],
            "source_event_id": event["note_id"],
            "sequence_index": event["sequence_index"],
            "measure_no": event["measure_no"],
            "pass_no": event["pass_no"],
            "onset_seconds": event["playback_onset_seconds"],
            "slot_onset_seconds": event["playback_onset_seconds"],
            "timing_known": event["playback_onset_seconds"] is not None,
            "event_role": "vocal_note",
            "timing_quality": event["timing_quality"],
        })
    for event in tab_rest_occurrences + vocal_rest_occurrences:
        timeline_events.append({
            "part": "tab" if event in tab_rest_occurrences else "vocal",
            "kind": "rest",
            "occurrence_id": event["occurrence_id"],
            "source_event_id": event.get("rest_id"),
            "sequence_index": event["sequence_index"],
            "measure_no": event["measure_no"],
            "pass_no": event["pass_no"],
            "onset_seconds": event.get("playback_onset_seconds"),
            "slot_onset_seconds": event.get("playback_onset_seconds"),
            "timing_known": event.get("playback_onset_seconds") is not None,
        })
    for event in lyric_occurrences:
        timeline_events.append({
            "part": "vocal_lyrics",
            "kind": "lyric_character",
            "occurrence_id": event["occurrence_id"],
            "source_event_id": event["lyric_event_id"],
            "sequence_index": event["sequence_index"],
            "measure_no": event["measure_no"],
            "pass_no": event["pass_no"],
            "onset_seconds": event["playback_onset_seconds"],
            "slot_onset_seconds": event["playback_onset_seconds"],
            "timing_known": event["playback_onset_seconds"] is not None,
            "char": event.get("char"),
            "active_for_this_pass": event.get("active_for_this_pass"),
        })

    timeline_events.sort(
        key=lambda row: (
            float("inf") if row.get("onset_seconds") is None else float(row["onset_seconds"]),
            row.get("sequence_index", 0),
            {"tab": 0, "vocal": 1, "vocal_lyrics": 2}.get(row.get("part"), 9),
            row.get("occurrence_id", ""),
        )
    )

    vocal_mismatch_measures = [
        row for row in vocal.get("diagnostics", [])
        if row.get("timing_status") != "ok"
    ]
    tab_issue_measures = [
        row for row in tab.get("diagnostics", [])
        if row.get("timing_status") not in {"ok", "no_tab_staff"}
    ]
    all_printed_measures_visited = {
        as_int(row["measure_no"], "sequence.measure_no") for row in sequence
    } == set(range(1, printed_count + 1))

    expected_tab_event_occurrences = sum(
        len(item.get("event_ids", []))
        for visit in sequence
        for item in tab_measures[as_int(visit["measure_no"], "sequence.measure_no")].get("items", [])
    )
    expected_vocal_note_occurrences = sum(
        1
        for visit in sequence
        for item in vocal_measures[as_int(visit["measure_no"], "sequence.measure_no")].get("items", [])
        if item.get("kind") == "note"
    )
    expected_vocal_rest_occurrences = sum(
        1
        for visit in sequence
        for item in vocal_measures[as_int(visit["measure_no"], "sequence.measure_no")].get("items", [])
        if item.get("kind") == "rest"
    )
    expected_lyric_occurrences = sum(
        len(lyrics_by_measure.get(as_int(visit["measure_no"], "sequence.measure_no"), []))
        for visit in sequence
    )
    occurrence_checks = {
        "tab_event_occurrences_match_source_refs":
            expected_tab_event_occurrences == len(tab_event_occurrences),
        "vocal_note_occurrences_match_measure_items":
            expected_vocal_note_occurrences == len(vocal_note_occurrences),
        "vocal_rest_occurrences_match_measure_items":
            expected_vocal_rest_occurrences == len(vocal_rest_occurrences),
        "lyric_occurrences_match_source_rows":
            expected_lyric_occurrences == len(lyric_occurrences),
    }
    failed_occurrence_checks = [name for name, passed in occurrence_checks.items() if not passed]
    if failed_occurrence_checks:
        raise TimelineBuildError(
            "재생 순서별 이벤트 복제 검증에 실패했습니다: " + ", ".join(failed_occurrence_checks)
        )

    total_beats = as_float(structure.get("total_estimated_beats"), "structure.total_estimated_beats")
    total_seconds = as_float(structure.get("total_estimated_seconds"), "structure.total_estimated_seconds")

    # Verify that occurrence identifiers remain unique even though source IDs repeat in playback.
    for label, rows in (
        ("TAB event", tab_event_occurrences),
        ("vocal note", vocal_note_occurrences),
        ("lyric", lyric_occurrences),
    ):
        ids = [row["occurrence_id"] for row in rows]
        if len(ids) != len(set(ids)):
            raise TimelineBuildError(f"{label} occurrence_id가 중복 생성되었습니다.")

    if len(tab_event_occurrences) != sum(len(i.get("event_ids", []))
                                         for m in tab_measures.values()
                                         for i in m.get("items", [])):
        # Repeated visits intentionally increase occurrence count; this check only
        # guards against accidental omission in the no-repeat baseline if there is no repeat.
        if len(sequence) == printed_count:
            raise TimelineBuildError("TAB event occurrence 수가 원본 이벤트 참조 수와 일치하지 않습니다.")

    return {
        "schema_version": "1.0",
        "source_pdf": structure.get("source_pdf"),
        "source_pdf_sha256": structure.get("source_pdf_sha256") or vocal.get("source_pdf_sha256"),
        "inputs": {
            "tab_timing_json": "tab_timing.json",
            "vocal_timing_json": "vocal_timing.json",
            "score_structure_json": "score_structure.json",
        },
        "tempo_bpm": bpm,
        "seconds_per_quarter_beat": sec_per_beat,
        "printed_measure_count": printed_count,
        "playback_measure_visit_count": len(sequence),
        "total_playback_beats": total_beats,
        "total_playback_seconds": total_seconds,
        "repeat_structure": structure.get("structure"),
        "timing_policy": {
            "measure_start_times": "score_structure.json playback_sequence",
            "event_time": "playback measure start + source measure-local onset",
            "rhythm_mismatch": "preserve source onset and mark provisional; do not normalize",
            "repeat_events": "source event IDs are reused with unique occurrence IDs per playback visit",
            "alternative_lyrics": (
                "For multi-line lyric systems inside the repeat body, line 1 is marked active "
                "on pass 1 and line 2 on pass 2. Both alternatives remain in the output."
            ),
            "hammer_on_shared_slot": (
                "The target event in a shared eighth-note H slot has no exact intra-slot onset; "
                "its exact event onset remains null."
            ),
            "tie_continuations": "continuation rows are not marked as new attacks",
        },
        "counts": {
            "measure_visits": len(measure_visits),
            "tab_item_occurrences": tab_item_count,
            "tab_event_occurrences": len(tab_event_occurrences),
            "tab_rest_occurrences": len(tab_rest_occurrences),
            "vocal_note_occurrences": len(vocal_note_occurrences),
            "vocal_rest_occurrences": len(vocal_rest_occurrences),
            "lyric_occurrences": len(lyric_occurrences),
            "active_lyric_occurrences": lyric_active_count,
            "inactive_alternative_lyric_occurrences": lyric_inactive_count,
            "vocal_rhythm_mismatch_printed_measures": len(vocal_mismatch_measures),
            "tab_timing_issue_printed_measures": len(tab_issue_measures),
            "tab_no_staff_printed_measures": sum(
                1 for row in tab_measures.values() if not row.get("has_tab_staff", False)
            ),
        },
        "validation": {
            "all_printed_measures_visited": all_printed_measures_visited,
            "source_pdf_name_matches": True,
            "vocal_structure_pdf_hash_matches": (
                not vocal.get("source_pdf_sha256")
                or not structure.get("source_pdf_sha256")
                or vocal.get("source_pdf_sha256") == structure.get("source_pdf_sha256")
            ),
            "bpm_matches": True,
            "meter_changes_match": True,
            "sequence_indices_contiguous": True,
            **occurrence_checks,
            "tab_measure_count": len(tab_measures),
            "vocal_measure_count": len(vocal_measures),
        },
        "warnings": warnings + list(filter(None, [
            (
                f"보컬 타이밍에서 {len(vocal_mismatch_measures)}개 인쇄 마디가 박자표와 불일치합니다. "
                "해당 마디의 보컬 onset은 잠정값이며 자동 보정하지 않았습니다."
            ) if vocal_mismatch_measures else None,
            (
                f"TAB 타이밍 진단에서 {len(tab_issue_measures)}개 인쇄 마디에 추가 문제가 있습니다."
            ) if tab_issue_measures else None,
            (
                "반복 구간의 여러 가사 행을 연주 회차별 대안으로 연결했습니다. "
                "이는 악보 배치에 근거한 선택 규칙이며 최종 UI 적용 전 가사 행의 의미를 확인하세요."
            ) if any(row.get("is_alternative_lyric") for row in lyric_occurrences) else None,
        ])),
        "measure_visits": measure_visits,
        "tab_event_occurrences": tab_event_occurrences,
        "tab_rest_occurrences": tab_rest_occurrences,
        "vocal_note_occurrences": vocal_note_occurrences,
        "vocal_rest_occurrences": vocal_rest_occurrences,
        "lyric_occurrences": lyric_occurrences,
        "timeline_events": timeline_events,
    }


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            safe = {}
            for key in fields:
                value = row.get(key)
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False)
                safe[key] = value
            writer.writerow(safe)


def write_outputs(output: dict[str, Any], output_dir: Path) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)

    json_path = output_dir / "common_timeline.json"
    temp_path = json_path.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(output, file, ensure_ascii=False, indent=2)
    temp_path.replace(json_path)

    measure_fields = [
        "sequence_index", "measure_no", "page_no", "system_no", "pass_no", "section",
        "x0", "x1", "start_beat", "start_seconds", "duration_beats", "duration_seconds",
        "end_beat", "end_seconds", "meter_beats",
    ]
    write_csv(output_dir / "measure_visits.csv", output["measure_visits"], measure_fields)

    tab_fields = [
        "occurrence_id", "event_id", "slot_occurrence_id", "sequence_index", "measure_no",
        "pass_no", "section", "event_role", "event_index_in_slot", "x_center",
        "is_attack", "onset_is_known",
        "onset_beat_in_measure", "playback_onset_beat", "playback_onset_seconds",
        "slot_onset_beat", "slot_playback_onset_seconds", "duration_beats", "duration_seconds",
        "playback_end_beat", "playback_end_seconds", "timing_status", "slot_type",
        "hammer_on_link_id", "tie_chain_id", "sustain_duration_beats",
        "sustain_start_beat", "sustain_start_seconds",
    ]
    write_csv(output_dir / "tab_event_occurrences.csv", output["tab_event_occurrences"], tab_fields)

    vocal_fields = [
        "occurrence_id", "note_id", "sequence_index", "measure_no", "pass_no", "section",
        "page_no", "system_no", "pitch", "midi_pitch", "note_letter", "octave",
        "x_center", "y_center", "onset_beat_in_measure", "playback_onset_beat",
        "playback_onset_seconds", "duration_beats", "duration_seconds",
        "playback_end_beat", "playback_end_seconds", "rhythm_type", "duration_source",
        "duration_confidence", "onset_confidence", "timing_quality", "measure_timing_status",
        "measure_rhythm_sum_beats", "measure_duration_beats", "exceeds_measure_bounds",
    ]
    write_csv(output_dir / "vocal_note_occurrences.csv", output["vocal_note_occurrences"], vocal_fields)

    vocal_rest_fields = [
        "occurrence_id", "rest_id", "sequence_index", "measure_no", "pass_no", "section",
        "page_no", "system_no", "glyph", "rhythm_type", "onset_beat_in_measure",
        "playback_onset_beat", "playback_onset_seconds", "duration_beats",
        "duration_seconds", "measure_timing_status", "timing_quality",
    ]
    write_csv(output_dir / "vocal_rest_occurrences.csv", output["vocal_rest_occurrences"], vocal_rest_fields)

    lyric_fields = [
        "occurrence_id", "lyric_event_id", "sequence_index", "measure_no", "pass_no",
        "section", "page_no", "system_no", "lyric_line_id", "lyric_line_index",
        "char_index_in_line", "char", "x_center", "y_center", "matched_note_id",
        "matched_note_occurrence_id", "note_x_error_pt", "lyric_mapping_status",
        "onset_beat_in_measure", "playback_onset_beat", "playback_onset_seconds",
        "timing_quality", "is_alternative_lyric", "active_for_this_pass", "selection_rule",
    ]
    write_csv(output_dir / "lyric_occurrences.csv", output["lyric_occurrences"], lyric_fields)

    timeline_fields = [
        "part", "kind", "occurrence_id", "source_event_id", "sequence_index",
        "measure_no", "pass_no", "onset_seconds", "slot_onset_seconds",
        "timing_known", "event_role", "timing_quality", "char", "active_for_this_pass",
    ]
    write_csv(output_dir / "timeline_events.csv", output["timeline_events"], timeline_fields)

    return {
        "json": json_path,
        "measure_visits": output_dir / "measure_visits.csv",
        "tab_events": output_dir / "tab_event_occurrences.csv",
        "vocal_notes": output_dir / "vocal_note_occurrences.csv",
        "vocal_rests": output_dir / "vocal_rest_occurrences.csv",
        "lyrics": output_dir / "lyric_occurrences.csv",
        "timeline_events": output_dir / "timeline_events.csv",
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="TAB, 보컬, 가사 타이밍을 실제 반복 연주 순서에 맞춰 하나의 타임라인으로 결합합니다."
    )
    parser.add_argument("--tab-json", type=Path, default=DEFAULT_TAB_JSON)
    parser.add_argument("--vocal-json", type=Path, default=DEFAULT_VOCAL_JSON)
    parser.add_argument("--structure-json", type=Path, default=DEFAULT_STRUCTURE_JSON)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args()

    tab_path = args.tab_json.expanduser().resolve()
    vocal_path = args.vocal_json.expanduser().resolve()
    structure_path = args.structure_json.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    print("=" * 68)
    print("BassSync - 공통 재생 타임라인 생성")
    print("=" * 68)
    print(f"TAB JSON      : {tab_path}")
    print(f"Vocal JSON    : {vocal_path}")
    print(f"Structure JSON: {structure_path}")
    print(f"출력 폴더      : {output_dir}")

    tab = read_json(tab_path)
    vocal = read_json(vocal_path)
    structure = read_json(structure_path)

    inputs = validate_inputs(tab, vocal, structure)
    print("\n[입력 검증]")
    print(f"PDF             : {structure.get('source_pdf')}")
    print(f"PDF SHA-256 일치: {inputs[0] > 0 and vocal.get('source_pdf_sha256') == structure.get('source_pdf_sha256')}")
    print(f"BPM             : {inputs[0]:g}")
    print(f"초/박자         : {inputs[1]:.6f}")
    print(f"인쇄 마디       : {inputs[2]}")
    print(f"재생 마디 방문  : {len(inputs[5])}")

    output = build_timeline(tab, vocal, structure, inputs)
    paths = write_outputs(output, output_dir)

    counts = output["counts"]
    print("\n[타임라인 생성 결과]")
    print(f"마디 방문            : {counts['measure_visits']}")
    print(f"TAB 슬롯             : {counts['tab_item_occurrences']}")
    print(f"TAB 이벤트 발생      : {counts['tab_event_occurrences']}")
    print(f"TAB 쉼표 발생        : {counts['tab_rest_occurrences']}")
    print(f"보컬 음표 발생       : {counts['vocal_note_occurrences']}")
    print(f"보컬 쉼표 발생       : {counts['vocal_rest_occurrences']}")
    print(f"가사 문자 발생       : {counts['lyric_occurrences']}")
    print(f"활성 가사 문자       : {counts['active_lyric_occurrences']}")
    print(f"비활성 대안 가사     : {counts['inactive_alternative_lyric_occurrences']}")
    print(f"보컬 리듬 불일치 마디: {counts['vocal_rhythm_mismatch_printed_measures']}")
    print(f"TAB 타이밍 문제 마디 : {counts['tab_timing_issue_printed_measures']}")
    print(f"전체 재생 길이       : {output['total_playback_seconds']:.3f}초")

    print("\n[검증]")
    for key, value in output["validation"].items():
        print(f"{key}: {value}")

    if output["warnings"]:
        print("\n[주의]")
        for warning in output["warnings"]:
            if warning:
                print(f"- {warning}")

    print("\n[저장 파일]")
    for label, path in paths.items():
        print(f"{label:16}: {path}")

    print("\n공통 타임라인 생성 완료.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, TimelineBuildError, KeyError, TypeError, ValueError) as exc:
        print(f"\n[오류] {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
