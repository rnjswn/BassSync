from __future__ import annotations

"""BassSync - 보컬 음표/가사 타이밍 추출기.

입력
  - 원본 PDF
  - vocal_extractor.py가 생성한 vocal_extraction.json

출력
  - vocal_timing.json
  - vocal_timing.csv
  - vocal_lyrics_timing.csv
  - vocal_rest_timing.csv
  - vocal_rhythm_diagnostics.csv

이 모듈은 PDF의 보컬 오선에서 stem/beam/flag/dot/rest 기호를 읽어
마디 안의 후보 onset/duration을 계산하고, PDF상 X 좌표가 가까운 가사
문자를 보컬 음표 이벤트에 연결합니다.

주의
  - 현재 계산 순서는 인쇄된 마디 1~77의 순서입니다. 반복/엔딩은 적용하지 않습니다.
  - 마디별 리듬 합계가 박자표와 다르면 시간을 임의로 늘이거나 줄이지 않고
    진단에 기록하며 해당 마디의 onset을 낮은 신뢰도로 표시합니다.
  - 슬러/타이의 완전한 해석, 꾸밈음, 복잡한 잇단음표의 의미 분석은 아직
    포함하지 않습니다. 결과는 보컬 타이밍의 첫 번째 추정치입니다.
"""

import argparse
import csv
import hashlib
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pymupdf


# ---------------------------------------------------------------------------
# 기본 경로 및 악보 설정
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PDF = PROJECT_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
DEFAULT_VOCAL_JSON = PROJECT_ROOT / "vocal_extraction" / "vocal_extraction.json"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "vocal_timing"
DEFAULT_BPM = 80.0

# quarter-note beats 기준. 기존 TAB timing extractor와 같은 변경 지점을 사용.
TIME_SIGNATURE_CHANGES = {1: 4.0, 57: 2.0, 58: 4.0}
DEFAULT_METER_BEATS = 4.0

# PDF vector detection tolerances (PDF points)
BEAM_MIN_WIDTH = 7.55
BEAM_MIN_HEIGHT = 1.2
BEAM_MAX_HEIGHT = 5.8
BEAM_X_TOLERANCE = 1.0
STEM_MAX_X_DELTA = 0.65
STEM_MIN_LENGTH = 5.0
STEM_MAX_LENGTH = 34.0
STEM_X_MATCH_TOLERANCE = 3.3

# Maestro glyphs found in the supplied score.
NOTE_GLYPH = "œ"
HALF_REST_GLYPH = "\uf0ee"
REST_BASE_DURATIONS = {
    "Œ": 1.0,   # quarter rest
    "‰": 0.5,   # eighth rest
}
FULL_MEASURE_REST_GLYPH = "∑"
FLAG_GLYPHS = {"r"}  # vocal staff에서 관찰된 flag glyph. TAB의 J/j와 구분.


class VocalTimingError(Exception):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"보컬 추출 JSON을 찾을 수 없습니다: {path}")
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict) or not isinstance(data.get("systems"), list):
        raise ValueError("vocal_extraction.json 형식이 올바르지 않습니다. 'systems' 배열이 없습니다.")
    return data


def current_meter(measure_no: int) -> float:
    meter = DEFAULT_METER_BEATS
    for start_measure in sorted(TIME_SIGNATURE_CHANGES):
        if measure_no >= start_measure:
            meter = float(TIME_SIGNATURE_CHANGES[start_measure])
        else:
            break
    return meter


def parse_meter_changes(value: str) -> dict[int, float]:
    """'1:4,17:3' 형식의 박자표 변경을 읽습니다. 값은 4분음표 박 수입니다."""
    if not value.strip():
        raise argparse.ArgumentTypeError("박자표 변경은 비어 있을 수 없습니다.")
    changes: dict[int, float] = {}
    try:
        for token in value.split(","):
            measure_text, beats_text = token.split(":", 1)
            measure_no = int(measure_text.strip())
            beats = float(beats_text.strip())
            if measure_no < 1 or not math.isfinite(beats) or beats <= 0:
                raise ValueError
            changes[measure_no] = beats
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(
            "박자표 형식이 올바르지 않습니다. 예: 1:4,17:3,33:4"
        ) from exc
    if 1 not in changes:
        raise argparse.ArgumentTypeError("박자표 설정에는 1마디의 기본 박자(예: 1:4)가 필요합니다.")
    return dict(sorted(changes.items()))


def get_maestro_characters(page: pymupdf.Page) -> list[dict[str, Any]]:
    """Maestro 폰트 문자를 글자 단위 좌표와 함께 추출한다."""
    characters: list[dict[str, Any]] = []
    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font = str(span.get("font", ""))
                if "maestro" not in font.lower():
                    continue
                for char_info in span.get("chars", []):
                    bbox = char_info.get("bbox")
                    if not bbox:
                        continue
                    x0, y0, x1, y1 = map(float, bbox)
                    characters.append({
                        "char": str(char_info.get("c", "")),
                        "font": font,
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "x_center": (x0 + x1) / 2.0,
                        "y_center": (y0 + y1) / 2.0,
                    })
    return characters


def is_black_fill(fill: Any) -> bool:
    return (
        isinstance(fill, (tuple, list))
        and len(fill) >= 3
        and max(float(value) for value in fill[:3]) < 0.12
    )


def in_staff_vertical(character: dict[str, Any], staff: dict[str, Any], margin: float = 25.0) -> bool:
    return (
        float(staff["top_y"]) - margin
        <= float(character["y_center"])
        <= float(staff["bottom_y"]) + margin
    )


def find_measure_for_x(x: float, measures: list[dict[str, Any]]) -> dict[str, Any] | None:
    ordered = sorted(measures, key=lambda item: float(item["x0"]))
    for index, measure in enumerate(ordered):
        x0 = float(measure["x0"])
        x1 = float(measure["x1"])
        is_last = index == len(ordered) - 1
        if x0 - 1e-4 <= x < x1 - 1e-4 or (is_last and abs(x - x1) <= 1e-4):
            return measure
    return None


def extract_staff_vectors(
    page: pymupdf.Page,
    system: dict[str, Any],
) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
    """보컬 오선에 속하는 stem과 beam polygon을 추출한다."""
    staff = system["vocal_staff"]
    top = float(staff["top_y"])
    bottom = float(staff["bottom_y"])
    x0 = float(staff["x0"])
    x1 = float(staff["x1"])
    staff_height = bottom - top

    stems: list[dict[str, float]] = []
    beams: list[dict[str, float]] = []

    for drawing_index, drawing in enumerate(page.get_drawings()):
        rect = drawing.get("rect")
        if rect is None:
            continue
        rx0, ry0, rx1, ry1 = map(float, (rect.x0, rect.y0, rect.x1, rect.y1))
        width = rx1 - rx0
        height = ry1 - ry0

        fill = drawing.get("fill")
        if (
            drawing.get("type") == "f"
            and is_black_fill(fill)
            and width >= BEAM_MIN_WIDTH
            and BEAM_MIN_HEIGHT <= height <= BEAM_MAX_HEIGHT
            and ry0 >= top - 22.0
            and ry1 <= bottom + 28.0
            and rx1 >= x0 - 3.0
            and rx0 <= x1 + 3.0
        ):
            beams.append({
                "x0": rx0,
                "x1": rx1,
                "y0": ry0,
                "y1": ry1,
                "drawing_index": float(drawing_index),
            })

        for item in drawing.get("items", []):
            if not item or item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            px1, py1 = float(p1.x), float(p1.y)
            px2, py2 = float(p2.x), float(p2.y)
            dx = abs(px2 - px1)
            dy = abs(py2 - py1)
            line_top = min(py1, py2)
            line_bottom = max(py1, py2)
            stem_x = (px1 + px2) / 2.0

            if not (
                dx <= STEM_MAX_X_DELTA
                and STEM_MIN_LENGTH <= dy <= STEM_MAX_LENGTH
                and line_top >= top - 28.0
                and line_bottom <= bottom + 40.0
                and x0 - 3.0 <= stem_x <= x1 + 3.0
            ):
                continue

            # 오선의 정확한 최상단~최하단 좌표를 관통하는 선만 barline으로 제외한다.
            # 고음역 note stem도 오선 높이만큼 길 수 있으므로 길이만으로 제외하지 않는다.
            is_full_staff_barline = (
                abs(line_top - top) <= 0.25
                and abs(line_bottom - bottom) <= 0.25
            )
            if is_full_staff_barline:
                continue

            stems.append({
                "x": stem_x,
                "y0": line_top,
                "y1": line_bottom,
                "length": dy,
                "drawing_index": float(drawing_index),
            })

    return stems, beams


def match_note_dots(
    notes: list[dict[str, Any]],
    dots: list[dict[str, Any]],
) -> dict[str, int]:
    """음표 오른쪽 위에 인쇄된 augmentation dot을 음표에 연결한다.

    현재 PDF에서 확인된 notehead 기준 상대 위치는 대략 dx=+5.3pt,
    dy=-3.6~-5.7pt이다. 각 dot은 가장 가까운 음표 하나에만 연결한다.
    """
    result: dict[str, int] = defaultdict(int)
    used_notes: set[str] = set()
    for dot in dots:
        candidates = []
        for note in notes:
            note_id = str(note["note_id"])
            if note_id in used_notes:
                continue
            dx = float(dot["x_center"]) - float(note["x_center"])
            dy = float(dot["y_center"]) - float(note["y_center"])
            if 3.5 <= dx <= 7.0 and -8.0 <= dy <= -2.5:
                candidates.append((math.hypot(dx - 5.35, dy + 4.7), note_id))
        if candidates:
            _, note_id = min(candidates, key=lambda item: item[0])
            result[note_id] += 1
            used_notes.add(note_id)
    return result


def match_note_flags(
    notes: list[dict[str, Any]],
    flags: list[dict[str, Any]],
) -> dict[str, str]:
    """보컬 음표에 연결된 단일 flag glyph를 찾는다."""
    result: dict[str, str] = {}
    used_notes: set[str] = set()
    for flag in flags:
        candidates = []
        for note in notes:
            note_id = str(note["note_id"])
            if note_id in used_notes:
                continue
            # 이 PDF의 r flag는 notehead 오른쪽 위에 위치한다.
            dx = float(note["x_center"]) - float(flag["x_center"])
            dy = float(note["y_center"]) - float(flag["y_center"])
            if abs(dx) <= 6.0 and 8.0 <= dy <= 18.0:
                candidates.append((abs(dx) + abs(dy - 12.0) * 0.1, note_id))
        if candidates:
            _, note_id = min(candidates, key=lambda item: item[0])
            result[note_id] = str(flag["char"])
            used_notes.add(note_id)
    return result


def classify_vocal_notes(
    page: pymupdf.Page,
    system: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """시스템의 모든 보컬 음표에 기본 음가를 부여한다."""
    staff = system["vocal_staff"]
    stems, beams = extract_staff_vectors(page, system)
    maestro = get_maestro_characters(page)
    staff_chars = [c for c in maestro if in_staff_vertical(c, staff)]

    notes = [note for measure in system.get("measures", []) for note in measure.get("notes", [])]
    dots = [c for c in staff_chars if c["char"] == "."]
    flags = [c for c in staff_chars if c["char"] in FLAG_GLYPHS]
    note_dot_counts = match_note_dots(notes, dots)
    note_flags = match_note_flags(notes, flags)

    classified: dict[str, dict[str, Any]] = {}
    for note in notes:
        note_id = str(note["note_id"])
        note_x = float(note["x_center"])
        stem_candidates = sorted(stems, key=lambda stem: abs(float(stem["x"]) - note_x))
        stem = None
        if stem_candidates and abs(float(stem_candidates[0]["x"]) - note_x) <= STEM_X_MATCH_TOLERANCE:
            stem = stem_candidates[0]

        if stem is not None:
            stem_x = float(stem["x"])
            note_beams = [
                beam for beam in beams
                if float(beam["x0"]) - BEAM_X_TOLERANCE
                <= stem_x
                <= float(beam["x1"]) + BEAM_X_TOLERANCE
            ]
        else:
            note_beams = []

        beam_count = len(note_beams)
        flag_glyph = note_flags.get(note_id)
        if beam_count > 0:
            duration = 1.0 / (2 ** beam_count)
            rhythm_type = {
                1: "eighth",
                2: "sixteenth",
                3: "thirty_second",
            }.get(beam_count, f"{beam_count}_beam_note")
            duration_source = "pdf_vector_beam_count"
            confidence = "medium" if beam_count <= 3 else "low"
        elif flag_glyph:
            duration = 0.5
            rhythm_type = "flagged_eighth"
            duration_source = f"maestro_flag_{flag_glyph}"
            confidence = "medium"
        elif stem is not None:
            duration = 1.0
            rhythm_type = "quarter"
            duration_source = "pdf_vector_stem_without_beam"
            confidence = "medium"
        else:
            duration = None
            rhythm_type = "unknown_note_value"
            duration_source = "no_matching_stem_beam_or_flag"
            confidence = "low"

        dot_count = int(note_dot_counts.get(note_id, 0))
        if duration is not None and dot_count:
            # 1 dot = 1.5x, 2 dots = 1.75x, 3 dots = 1.875x
            multiplier = 1.0 + sum(0.5 ** index for index in range(1, dot_count + 1))
            duration *= multiplier
            rhythm_type = f"dotted_{rhythm_type}" if dot_count == 1 else f"{dot_count}_dot_{rhythm_type}"
            duration_source += "+augmentation_dot"

        classified[note_id] = {
            **note,
            "duration_beats": round(float(duration), 6) if duration is not None else None,
            "base_duration_beats": round(
                float(duration) / (1.0 + sum(0.5 ** index for index in range(1, dot_count + 1))), 6
            ) if duration is not None else None,
            "rhythm_type": rhythm_type,
            "beam_count": beam_count,
            "has_stem": stem is not None,
            "stem_x": round(float(stem["x"]), 3) if stem is not None else None,
            "has_flag": bool(flag_glyph),
            "flag_glyph": flag_glyph,
            "augmentation_dot_count": dot_count,
            "duration_source": duration_source,
            "duration_confidence": confidence,
            "timing_status": "duration_classified" if duration is not None else "duration_unresolved",
        }

    vector_debug = {
        "stem_vector_count": len(stems),
        "beam_polygon_count": len(beams),
        "flag_glyph_count": len(flags),
        "augmentation_dot_glyph_count": len(dots),
        "matched_note_count": sum(1 for value in classified.values() if value["duration_beats"] is not None),
        "dotted_note_count": sum(1 for value in classified.values() if value["augmentation_dot_count"] > 0),
    }
    return classified, vector_debug


def make_rest_events(
    page: pymupdf.Page,
    system: dict[str, Any],
    measure: dict[str, Any],
    meter_beats: float,
    existing_rest_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """추출 JSON의 쉼표와 JSON에 포함되지 않은 half-rest glyph를 결합한다."""
    staff = system["vocal_staff"]
    maestro = get_maestro_characters(page)
    staff_chars = [c for c in maestro if in_staff_vertical(c, staff)]
    dots = [c for c in staff_chars if c["char"] == "."]
    x0, x1 = float(measure["x0"]), float(measure["x1"])
    measure_no = int(measure["measure_no"])
    page_no = int(measure["page_no"])
    system_no = int(measure["score_system_no"])
    output: list[dict[str, Any]] = []

    def find_matching_glyph(glyph: str, x: float) -> dict[str, Any] | None:
        candidates = [
            char for char in staff_chars
            if char["char"] == glyph and abs(float(char["x_center"]) - x) <= 1.5
        ]
        return min(candidates, key=lambda c: abs(float(c["x_center"]) - x)) if candidates else None

    for rest in existing_rest_events:
        glyph = str(rest.get("glyph", ""))
        rest_x = float(rest["x_center"])
        if glyph == FULL_MEASURE_REST_GLYPH or rest.get("rhythm_type") == "full_measure_rest":
            duration = meter_beats
            rhythm_type = "full_measure_rest"
            dotted = False
            duration_source = "vocal_extractor_full_measure_rest"
        elif glyph in REST_BASE_DURATIONS:
            base_duration = float(REST_BASE_DURATIONS[glyph])
            glyph_record = find_matching_glyph(glyph, rest_x)
            dotted = False
            if glyph_record is not None:
                dotted = any(
                    3.5 <= float(dot["x_center"]) - float(glyph_record["x_center"]) <= 7.0
                    and -3.0 <= float(dot["y_center"]) - float(glyph_record["y_center"]) <= 1.0
                    for dot in dots
                )
            duration = base_duration * (1.5 if dotted else 1.0)
            rhythm_type = "dotted_eighth_rest" if dotted and glyph == "‰" else (
                "dotted_quarter_rest" if dotted else str(rest.get("rhythm_type", "rest"))
            )
            duration_source = "maestro_rest_glyph" + ("+augmentation_dot" if dotted else "")
        else:
            continue

        output.append({
            "rest_id": str(rest.get("rest_id", f"p{page_no}_s{system_no}_m{measure_no}_rest{len(output)+1:03d}")),
            "measure_no": measure_no,
            "page_no": page_no,
            "score_system_no": system_no,
            "glyph": glyph,
            "x_center": round(rest_x, 3),
            "y_center": round(float(rest.get("y_center", staff["top_y"])), 3),
            "rhythm_type": rhythm_type,
            "duration_beats": round(duration, 6),
            "duration_source": duration_source,
            "duration_confidence": "medium",
            "augmentation_dot": dotted,
        })

    # 이 PDF에서 사용된 별도 Maestro private-use glyph. vocal_extractor의
    # REST_GLYPHS 목록에는 없으므로 여기서 추가로 찾는다.
    half_rest_chars = [
        char for char in staff_chars
        if char["char"] == HALF_REST_GLYPH
        and x0 - 1.0 <= float(char["x_center"]) < x1 - 1e-4
    ]
    for index, half_rest in enumerate(half_rest_chars, start=1):
        dotted = any(
            3.5 <= float(dot["x_center"]) - float(half_rest["x_center"]) <= 7.0
            and -3.0 <= float(dot["y_center"]) - float(half_rest["y_center"]) <= 1.0
            for dot in dots
        )
        duration = 3.0 if dotted else 2.0
        output.append({
            "rest_id": f"p{page_no}_s{system_no}_m{measure_no}_halfrest{index:02d}",
            "measure_no": measure_no,
            "page_no": page_no,
            "score_system_no": system_no,
            "glyph": HALF_REST_GLYPH,
            "x_center": round(float(half_rest["x_center"]), 3),
            "y_center": round(float(half_rest["y_center"]), 3),
            "rhythm_type": "dotted_half_rest" if dotted else "half_rest",
            "duration_beats": duration,
            "duration_source": "maestro_private_use_half_rest_glyph" + ("+augmentation_dot" if dotted else ""),
            "duration_confidence": "medium",
            "augmentation_dot": dotted,
        })

    output.sort(key=lambda item: item["x_center"])
    return output


def map_lyrics_to_notes(
    lyric_events: list[dict[str, Any]],
    notes_by_measure: dict[int, list[dict[str, Any]]],
    maximum_x_distance: float = 8.0,
) -> list[dict[str, Any]]:
    """가사 문자를 같은 마디의 가장 가까운 보컬 음표에 연결한다.

    같은 위치에 대체 가사 행이 두 줄 존재하면 두 가사 이벤트가 동일 note_id를
    가리킬 수 있다. 행을 합치거나 한 줄을 제거하지 않는다.
    """
    mapped: list[dict[str, Any]] = []
    for lyric in lyric_events:
        measure_no = int(lyric["measure_no"])
        candidates = notes_by_measure.get(measure_no, [])
        lyric_x = float(lyric["x_center"])
        if not candidates:
            mapped.append({
                **lyric,
                "matched_note_id": None,
                "note_x_error_pt": None,
                "lyric_mapping_status": "measure_has_no_vocal_notes",
            })
            continue

        nearest = min(candidates, key=lambda note: abs(float(note["x_center"]) - lyric_x))
        distance = abs(float(nearest["x_center"]) - lyric_x)
        if distance <= maximum_x_distance:
            mapped.append({
                **lyric,
                "matched_note_id": str(nearest["note_id"]),
                "note_x_error_pt": round(distance, 4),
                "lyric_mapping_status": "matched_by_horizontal_position",
            })
        else:
            mapped.append({
                **lyric,
                "matched_note_id": None,
                "note_x_error_pt": round(distance, 4),
                "lyric_mapping_status": "no_note_within_x_tolerance",
            })
    return mapped


def build_timing(
    vocal_data: dict[str, Any],
    pdf: pymupdf.Document,
    bpm: float,
) -> dict[str, Any]:
    if bpm <= 0:
        raise ValueError("BPM은 0보다 커야 합니다.")

    all_systems = sorted(
        vocal_data["systems"],
        key=lambda system: (int(system["page_no"]), int(system["score_system_no"])),
    )
    all_measures = sorted(
        [measure for system in all_systems for measure in system.get("measures", [])],
        key=lambda measure: int(measure["measure_no"]),
    )
    if not all_measures:
        raise ValueError("보컬 JSON에 마디 데이터가 없습니다.")

    classified_by_id: dict[str, dict[str, Any]] = {}
    systems_debug: list[dict[str, Any]] = []
    systems_lookup: dict[tuple[int, int], dict[str, Any]] = {}

    for system in all_systems:
        page_no = int(system["page_no"])
        if not 1 <= page_no <= len(pdf):
            raise ValueError(f"시스템의 페이지 번호가 PDF 범위를 벗어났습니다: {page_no}")
        classified, debug = classify_vocal_notes(pdf[page_no - 1], system)
        classified_by_id.update(classified)
        system_key = (page_no, int(system["score_system_no"]))
        systems_lookup[system_key] = system
        systems_debug.append({
            "page_no": page_no,
            "score_system_no": int(system["score_system_no"]),
            "start_measure": int(system["start_measure"]),
            "measure_count": int(system["measure_count"]),
            **debug,
        })

    notes_by_measure: dict[int, list[dict[str, Any]]] = defaultdict(list)
    rests_by_measure: dict[int, list[dict[str, Any]]] = defaultdict(list)
    measure_records: list[dict[str, Any]] = []
    note_rows: list[dict[str, Any]] = []
    rest_rows: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []

    sec_per_beat = 60.0 / bpm
    printed_measure_start_beat = 0.0

    for measure in all_measures:
        number = int(measure["measure_no"])
        page_no = int(measure["page_no"])
        system_no = int(measure["score_system_no"])
        system = systems_lookup[(page_no, system_no)]
        page = pdf[page_no - 1]
        meter_beats = current_meter(number)

        measure_notes = [
            classified_by_id[str(note["note_id"])]
            for note in measure.get("notes", [])
        ]
        measure_notes.sort(key=lambda note: float(note["x_center"]))
        notes_by_measure[number] = measure_notes

        measure_rests = make_rest_events(
            page=page,
            system=system,
            measure=measure,
            meter_beats=meter_beats,
            existing_rest_events=measure.get("rests", []),
        )
        rests_by_measure[number] = measure_rests

        items: list[dict[str, Any]] = []
        for note in measure_notes:
            items.append({
                "kind": "note",
                "x_center": float(note["x_center"]),
                "duration_beats": note.get("duration_beats"),
                "note": note,
            })
        for rest in measure_rests:
            items.append({
                "kind": "rest",
                "x_center": float(rest["x_center"]),
                "duration_beats": float(rest["duration_beats"]),
                "rest": rest,
            })
        items.sort(key=lambda item: (item["x_center"], 0 if item["kind"] == "note" else 1))

        known_durations = [
            float(item["duration_beats"])
            for item in items
            if item.get("duration_beats") is not None
        ]
        unknown_duration_count = sum(1 for item in items if item.get("duration_beats") is None)
        rhythm_sum = sum(known_durations)
        difference = rhythm_sum - meter_beats if not unknown_duration_count else None

        local_cursor = 0.0
        item_records: list[dict[str, Any]] = []
        local_onset_reliable = True
        for order, item in enumerate(items, start=1):
            duration = item.get("duration_beats")
            onset = local_cursor if local_onset_reliable else None
            current_item = {
                "kind": item["kind"],
                "order": order,
                "x_center": round(float(item["x_center"]), 3),
                "onset_beat_in_measure": round(onset, 6) if onset is not None else None,
                "duration_beats": round(float(duration), 6) if duration is not None else None,
            }

            if item["kind"] == "note":
                note = item["note"]
                if onset is not None:
                    absolute_beat = printed_measure_start_beat + onset
                    onset_seconds = absolute_beat * sec_per_beat
                else:
                    absolute_beat = None
                    onset_seconds = None
                note_row = {
                    **note,
                    "onset_beat_in_measure": current_item["onset_beat_in_measure"],
                    "measure_start_beat": round(printed_measure_start_beat, 6),
                    "absolute_onset_beat": round(absolute_beat, 6) if absolute_beat is not None else None,
                    "onset_seconds": round(onset_seconds, 6) if onset_seconds is not None else None,
                    "duration_seconds": round(float(duration) * sec_per_beat, 6) if duration is not None else None,
                    "tempo_bpm": bpm,
                    "measure_meter_beats": meter_beats,
                    "measure_rhythm_sum_beats": round(rhythm_sum, 6),
                    "measure_rhythm_difference_beats": round(difference, 6) if difference is not None else None,
                    "onset_is_candidate": onset is not None,
                }
                note_rows.append(note_row)
                current_item["note_id"] = str(note["note_id"])
                current_item["pitch"] = note.get("pitch")
            else:
                rest = item["rest"]
                if onset is not None:
                    absolute_beat = printed_measure_start_beat + onset
                    onset_seconds = absolute_beat * sec_per_beat
                else:
                    absolute_beat = None
                    onset_seconds = None
                rest_row = {
                    **rest,
                    "onset_beat_in_measure": current_item["onset_beat_in_measure"],
                    "measure_start_beat": round(printed_measure_start_beat, 6),
                    "absolute_onset_beat": round(absolute_beat, 6) if absolute_beat is not None else None,
                    "onset_seconds": round(onset_seconds, 6) if onset_seconds is not None else None,
                    "duration_seconds": round(float(duration) * sec_per_beat, 6),
                    "tempo_bpm": bpm,
                }
                rest_rows.append(rest_row)
                current_item["rest_id"] = str(rest["rest_id"])
                current_item["rhythm_type"] = rest.get("rhythm_type")

            item_records.append(current_item)

            if duration is None:
                local_onset_reliable = False
            elif local_onset_reliable:
                local_cursor += float(duration)

        if unknown_duration_count:
            status = "duration_unresolved"
        elif not items:
            status = "no_vocal_events"
        elif difference is not None and abs(difference) <= 0.01:
            status = "ok"
        elif difference is not None and difference < 0:
            status = "rhythm_underflow"
        else:
            status = "rhythm_overflow"

        # onset 수치는 마디별 리듬 합계가 맞더라도 반복/엔딩을 반영하지 않은
        # 인쇄 순서 기준이다. 마디 합계가 다르면 해당 마디의 onset은 후보값이다.
        if status not in {"ok", "no_vocal_events"}:
            for row in note_rows:
                if int(row["measure_no"]) == number:
                    row["onset_is_candidate"] = True
                    row["onset_confidence"] = "low"
            for row in rest_rows:
                if int(row["measure_no"]) == number:
                    row["onset_confidence"] = "low"
        else:
            for row in note_rows:
                if int(row["measure_no"]) == number:
                    row["onset_confidence"] = row.get("duration_confidence", "medium")
            for row in rest_rows:
                if int(row["measure_no"]) == number:
                    row["onset_confidence"] = "medium"

        note_count = len(measure_notes)
        rest_count = len(measure_rests)
        diagnostics.append({
            "measure_no": number,
            "page_no": page_no,
            "score_system_no": system_no,
            "time_signature_beats": meter_beats,
            "note_count": note_count,
            "rest_count": rest_count,
            "rhythmic_item_count": len(items),
            "classified_note_count": sum(1 for note in measure_notes if note.get("duration_beats") is not None),
            "unresolved_note_count": sum(1 for note in measure_notes if note.get("duration_beats") is None),
            "rhythm_sum_beats": round(rhythm_sum, 6),
            "difference_from_time_signature": round(difference, 6) if difference is not None else None,
            "timing_status": status,
        })

        measure_records.append({
            "measure_no": number,
            "page_no": page_no,
            "score_system_no": system_no,
            "x0": float(measure["x0"]),
            "x1": float(measure["x1"]),
            "measure_start_beat": round(printed_measure_start_beat, 6),
            "start_seconds": round(printed_measure_start_beat * sec_per_beat, 6),
            "time_signature_beats": meter_beats,
            "measure_duration_beats": meter_beats,
            "rhythm_sum_beats": round(rhythm_sum, 6),
            "rhythm_difference_beats": round(difference, 6) if difference is not None else None,
            "timing_status": status,
            "note_count": note_count,
            "rest_count": rest_count,
            "items": item_records,
        })
        printed_measure_start_beat += meter_beats

    # Lyrics are associated with notes by horizontal alignment within the same measure.
    all_lyrics = [
        lyric
        for system in all_systems
        for measure in system.get("measures", [])
        for lyric in measure.get("lyrics", [])
    ]
    mapped_lyrics = map_lyrics_to_notes(all_lyrics, notes_by_measure)
    note_rows_by_id = {str(row["note_id"]): row for row in note_rows}
    lyric_rows: list[dict[str, Any]] = []
    for lyric in mapped_lyrics:
        note_row = note_rows_by_id.get(str(lyric.get("matched_note_id"))) if lyric.get("matched_note_id") else None
        lyric_rows.append({
            **lyric,
            "matched_note_pitch": note_row.get("pitch") if note_row else None,
            "matched_note_duration_beats": note_row.get("duration_beats") if note_row else None,
            "onset_beat_in_measure": note_row.get("onset_beat_in_measure") if note_row else None,
            "measure_start_beat": note_row.get("measure_start_beat") if note_row else None,
            "absolute_onset_beat": note_row.get("absolute_onset_beat") if note_row else None,
            "onset_seconds": note_row.get("onset_seconds") if note_row else None,
            "onset_confidence": note_row.get("onset_confidence") if note_row else None,
        })

    lyric_match_count = sum(1 for lyric in lyric_rows if lyric["matched_note_id"] is not None)
    x_errors = [float(lyric["note_x_error_pt"]) for lyric in lyric_rows if lyric["note_x_error_pt"] is not None]
    mismatch_measures = [d for d in diagnostics if d["timing_status"] in {"rhythm_underflow", "rhythm_overflow", "duration_unresolved"}]

    return {
        "schema_version": "1.0",
        "source_pdf": vocal_data.get("source_pdf"),
        "source_pdf_sha256": vocal_data.get("source_pdf_sha256"),
        "source_vocal_json": DEFAULT_VOCAL_JSON.name,
        "layout_id": vocal_data.get("layout_id"),
        "tempo_bpm": bpm,
        "seconds_per_quarter_beat": round(sec_per_beat, 8),
        "time_signature_changes": {
            str(key): {"numerator": int(value), "denominator": 4}
            for key, value in TIME_SIGNATURE_CHANGES.items()
        },
        "printed_measure_count": len(measure_records),
        "total_printed_order_beats": round(printed_measure_start_beat, 6),
        "total_printed_order_seconds": round(printed_measure_start_beat * sec_per_beat, 6),
        "counts": {
            "vocal_note_events": len(note_rows),
            "vocal_rest_events": len(rest_rows),
            "lyric_character_events": len(lyric_rows),
            "lyrics_matched_to_notes": lyric_match_count,
            "lyrics_unmatched": len(lyric_rows) - lyric_match_count,
            "dotted_note_events": sum(1 for row in note_rows if row.get("augmentation_dot_count", 0) > 0),
            "measures_with_rhythm_mismatch": len(mismatch_measures),
            "measures_ok": sum(1 for d in diagnostics if d["timing_status"] == "ok"),
        },
        "lyric_alignment": {
            "method": "nearest vocal note by x coordinate within the same printed measure",
            "maximum_match_distance_pt": 8.0,
            "mean_x_error_pt": round(statistics.mean(x_errors), 4) if x_errors else None,
            "max_x_error_pt": round(max(x_errors), 4) if x_errors else None,
            "note": "Alternative lyric lines remain separate and may reference the same vocal note event.",
        },
        "timing_basis": [
            "vocal notehead glyph positions from vocal_extraction.json",
            "PDF vector stems and beam polygons",
            "Maestro flag glyphs found on the vocal staff",
            "augmentation dots paired by glyph position",
            "quarter/eighth/full-measure rests from vocal_extraction.json",
            "additional half-rest glyphs detected directly from PDF text",
            "measure order and meter changes, not performance order",
        ],
        "limitations": [
            "Absolute beat/time values follow printed measure order only; repeat and alternate endings are not expanded.",
            "Rhythm-sum mismatches are reported, not normalized or silently corrected.",
            "When a measure has an unresolved or mismatched rhythm sum, its onset values are provisional.",
            "Lyric-to-note matching uses horizontal score alignment; it does not infer phonetic syllabification or melisma semantics.",
            "Vocal ties/slurs, tuplets, and ornaments are not fully interpreted in this first version.",
        ],
        "system_detection": systems_debug,
        "measures": measure_records,
        "notes": note_rows,
        "lyrics": lyric_rows,
        "rests": rest_rows,
        "diagnostics": diagnostics,
    }


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    global TIME_SIGNATURE_CHANGES
    parser = argparse.ArgumentParser(
        description="PDF 보컬 음표 리듬을 추출하고 가사를 음표 위치에 연결합니다."
    )
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF, help="원본 PDF 경로")
    parser.add_argument("--vocal-json", type=Path, default=DEFAULT_VOCAL_JSON, help="vocal_extraction.json 경로")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="출력 폴더")
    parser.add_argument("--bpm", type=float, default=DEFAULT_BPM, help="초 환산용 BPM")
    parser.add_argument(
        "--meter-changes", type=parse_meter_changes,
        default=dict(TIME_SIGNATURE_CHANGES),
        help="마디별 4분음표 박 수 변경. 예: 1:4,17:3,33:4",
    )
    parser.add_argument(
        "--allow-pdf-hash-mismatch",
        action="store_true",
        help="vocal JSON과 PDF 해시가 달라도 분석 진행 (권장하지 않음)",
    )
    args = parser.parse_args()

    TIME_SIGNATURE_CHANGES = args.meter_changes

    pdf_path = args.pdf.expanduser().resolve()
    vocal_json_path = args.vocal_json.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    print("=" * 68)
    print("BassSync - 보컬 음표 타이밍 및 가사 연결")
    print("=" * 68)
    print(f"PDF        : {pdf_path}")
    print(f"Vocal JSON : {vocal_json_path}")
    print(f"BPM        : {args.bpm:g}")
    print(f"출력 폴더  : {output_dir}")

    if not pdf_path.exists():
        raise FileNotFoundError(f"원본 PDF를 찾을 수 없습니다: {pdf_path}")
    if not vocal_json_path.exists():
        raise FileNotFoundError(f"보컬 추출 JSON을 찾을 수 없습니다: {vocal_json_path}")

    vocal_data = read_json(vocal_json_path)
    actual_hash = sha256_file(pdf_path)
    expected_hash = vocal_data.get("source_pdf_sha256")
    if expected_hash and actual_hash.lower() != str(expected_hash).lower():
        message = (
            "PDF 해시가 vocal_extraction.json과 일치하지 않습니다.\n"
            f"  JSON: {expected_hash}\n"
            f"  PDF : {actual_hash}\n"
            "같은 원본 PDF를 사용하거나 vocal_extractor.py를 다시 실행하세요."
        )
        if not args.allow_pdf_hash_mismatch:
            raise ValueError(message)
        print("[경고] " + message.replace("\n", " | "))

    with pymupdf.open(pdf_path) as pdf:
        if len(pdf) != int(vocal_data.get("page_count", len(pdf))):
            raise ValueError(
                f"PDF 페이지 수 불일치: PDF={len(pdf)}, JSON={vocal_data.get('page_count')}"
            )
        result = build_timing(vocal_data, pdf, float(args.bpm))

    result["source_pdf"] = pdf_path.name
    result["source_pdf_sha256"] = actual_hash
    result["source_vocal_json"] = vocal_json_path.name

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "vocal_timing.json"
    notes_csv = output_dir / "vocal_timing.csv"
    lyrics_csv = output_dir / "vocal_lyrics_timing.csv"
    rests_csv = output_dir / "vocal_rest_timing.csv"
    diagnostics_csv = output_dir / "vocal_rhythm_diagnostics.csv"

    temp_path = json_path.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
    temp_path.replace(json_path)

    note_fields = [
        "note_id", "measure_no", "page_no", "score_system_no", "pitch", "midi_pitch",
        "x_center", "y_center", "duration_beats", "base_duration_beats", "rhythm_type",
        "beam_count", "has_stem", "stem_x", "has_flag", "flag_glyph", "augmentation_dot_count",
        "duration_source", "duration_confidence", "onset_beat_in_measure", "measure_start_beat",
        "absolute_onset_beat", "onset_seconds", "duration_seconds", "tempo_bpm",
        "measure_meter_beats", "measure_rhythm_sum_beats", "measure_rhythm_difference_beats",
        "onset_is_candidate", "onset_confidence",
    ]
    write_csv(notes_csv, result["notes"], note_fields)

    lyric_fields = [
        "lyric_event_id", "measure_no", "page_no", "score_system_no", "lyric_line_id",
        "lyric_line_index", "char_index_in_line", "char", "x_center", "y_center",
        "matched_note_id", "note_x_error_pt", "lyric_mapping_status", "matched_note_pitch",
        "matched_note_duration_beats", "onset_beat_in_measure", "measure_start_beat",
        "absolute_onset_beat", "onset_seconds", "onset_confidence",
    ]
    write_csv(lyrics_csv, result["lyrics"], lyric_fields)

    rest_fields = [
        "rest_id", "measure_no", "page_no", "score_system_no", "glyph", "rhythm_type",
        "x_center", "y_center", "duration_beats", "duration_source", "duration_confidence",
        "onset_beat_in_measure", "measure_start_beat", "absolute_onset_beat", "onset_seconds",
        "duration_seconds", "tempo_bpm",
    ]
    write_csv(rests_csv, result["rests"], rest_fields)

    diagnostic_fields = [
        "measure_no", "page_no", "score_system_no", "time_signature_beats", "note_count",
        "rest_count", "rhythmic_item_count", "classified_note_count", "unresolved_note_count",
        "rhythm_sum_beats", "difference_from_time_signature", "timing_status",
    ]
    write_csv(diagnostics_csv, result["diagnostics"], diagnostic_fields)

    counts = result["counts"]
    print("\n[추출 결과]")
    print(f"보컬 음표         : {counts['vocal_note_events']}")
    print(f"보컬 쉼표         : {counts['vocal_rest_events']}")
    print(f"가사 문자         : {counts['lyric_character_events']}")
    print(f"가사-음표 연결    : {counts['lyrics_matched_to_notes']} / {counts['lyric_character_events']}")
    print(f"점음표            : {counts['dotted_note_events']}")
    print(f"리듬 합계 정상 마디: {counts['measures_ok']} / {result['printed_measure_count']}")
    print(f"리듬 합계 확인 마디: {counts['measures_with_rhythm_mismatch']}")
    print(f"인쇄 순서 총 박자 : {result['total_printed_order_beats']:.3f}")
    print(f"인쇄 순서 추정 길이: {result['total_printed_order_seconds']:.3f}초")

    print("\n[리듬 진단이 필요한 마디]")
    for item in result["diagnostics"]:
        if item["timing_status"] not in {"ok", "no_vocal_events"}:
            diff = item["difference_from_time_signature"]
            diff_text = "미확정" if diff is None else f"{diff:+.3f}박"
            print(
                f"  {item['measure_no']:>2}마디 | {item['timing_status']} | "
                f"합계 {item['rhythm_sum_beats']} / 표기 {item['time_signature_beats']} | 차이 {diff_text}"
            )

    print("\n[저장 파일]")
    print(f"JSON       : {json_path}")
    print(f"음표 CSV   : {notes_csv}")
    print(f"가사 CSV   : {lyrics_csv}")
    print(f"쉼표 CSV   : {rests_csv}")
    print(f"진단 CSV   : {diagnostics_csv}")
    print("\n주의: 반복/엔딩은 적용하지 않았으며, 리듬 합계가 다른 마디의 onset은 잠정값입니다.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"\n오류: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
