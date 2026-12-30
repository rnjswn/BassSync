"""BassSync - TAB 음표의 onset/duration 추정기.

입력:
  - 원본 PDF (벡터 오선/TAB 기호)
  - tab_measure_map.json (프렛 이벤트와 실제 마디 경계, 다중 회차 <2x> 포함)

출력:
  - tab_timing.json
  - tab_timing.csv
  - tab_rest_timing.csv
  - rhythm_diagnostics.csv

중요:
  이 프로그램은 PDF의 TAB 기둥/빔/쉼표/점음표를 읽어 리듬을 추정합니다.
  악보에 명시되지 않은 타이·슬러/장식음의 의미를 완전히 해석하는 OMR/MusicXML
  엔진은 아닙니다. 리듬 합계가 박자표와 다르면 자동 보정하지 않고 진단에 기록합니다.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

import pymupdf


# ---------------------------------------------------------------------
# 기본 경로 및 악보 설정
# ---------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PDF = PROJECT_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
DEFAULT_MAP_JSON = PROJECT_ROOT / "tab_measure_mapping" / "tab_measure_map.json"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "tab_timing"
DEFAULT_BPM = 80.0

TIME_SIGNATURE_CHANGES = {1: 4.0}
DEFAULT_METER_BEATS = 4.0

# Vector detection tolerance (PDF points)
BEAM_MIN_WIDTH = 7.55
BEAM_MIN_HEIGHT = 1.2
BEAM_MAX_HEIGHT = 5.8
BEAM_X_TOLERANCE = 0.9
BEAM_TOP_ALLOWANCE = 15.0
BEAM_BOTTOM_ALLOWANCE = 22.0
STEM_MAX_X_DELTA = 0.65
STEM_MIN_LENGTH = 5.0
STEM_MAX_LENGTH = 34.0
STEM_TOP_ALLOWANCE = 20.0
STEM_BOTTOM_ALLOWANCE = 32.0
FLAG_X_LEFT_TOLERANCE = 1.2
FLAG_X_RIGHT_TOLERANCE = 2.8
CHORD_X_TOLERANCE = 1.1

# Dot & Half-note detection tolerance (PDF points)
DOT_X_MIN_OFFSET = 1.0
DOT_X_MAX_OFFSET = 10.0
DOT_Y_TOLERANCE = 10.0
HALF_NOTE_STEM_RATIO = 0.75

REST_DURATIONS = {
    "≈": 0.25,  # sixteenth rest
    "‰": 0.5,   # eighth rest
    "Œ": 1.0,   # quarter rest
}
REST_RHYTHM_TYPES = {
    "≈": "sixteenth_rest",
    "‰": "eighth_rest",
    "Œ": "quarter_rest",
}
FULL_MEASURE_REST_GLYPH = "∑"

# Tie curves in this PDF are filled Bezier shapes immediately below the TAB staff.
TIE_MIN_WIDTH = 35.0
TIE_MIN_HEIGHT = 3.0
TIE_MAX_HEIGHT = 18.0
TIE_BELOW_STAFF_MIN = 1.0
TIE_BELOW_STAFF_MAX = 20.0
TIE_ENDPOINT_TOLERANCE = 5.0


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------
def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"파일을 찾을 수 없습니다: {path}")
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"JSON 최상위 구조가 올바르지 않습니다: {path}")
    return data


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def is_black_fill(fill: Any) -> bool:
    return (
        isinstance(fill, (tuple, list))
        and len(fill) >= 3
        and max(float(v) for v in fill[:3]) < 0.12
    )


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


def get_character_records(page: pymupdf.Page) -> list[dict[str, Any]]:
    """PDF text를 문자 단위로 읽어 glyph와 위치를 보존합니다."""
    output: list[dict[str, Any]] = []
    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font = str(span.get("font", ""))
                for char_info in span.get("chars", []):
                    char = str(char_info.get("c", ""))
                    bbox = char_info.get("bbox")
                    if not bbox:
                        continue
                    x0, y0, x1, y1 = map(float, bbox)
                    output.append({
                        "char": char,
                        "font": font,
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "x_center": (x0 + x1) / 2.0,
                        "y_center": (y0 + y1) / 2.0,
                    })
    return output


def inspect_system_vectors(
    page: pymupdf.Page,
    system: dict[str, Any],
    chars: list[dict[str, Any]],
    *,
    prev_tab_bottom: float | None = None,
    next_tab_top: float | None = None,
) -> dict[str, Any]:
    """현재 TAB 시스템 안의 stem, beam, flag, rest, dot, tie 곡선을 추출합니다."""
    top = float(system["tab_top_y"])
    bottom = float(system["tab_bottom_y"])
    boundaries = [float(v) for v in system["tab_measure_boundaries"]]
    left_edge, right_edge = boundaries[0], boundaries[-1]

    # <2x> 등 세로로 가깝게 쌓인 인접 TAB 간 기둥/빔/기호 간섭을 막기 위해 탐색 경계 클램핑
    upper_clamp = -1e9
    lower_clamp = 1e9
    if prev_tab_bottom is not None and top > prev_tab_bottom:
        upper_clamp = prev_tab_bottom + (top - prev_tab_bottom) * 0.70
    if next_tab_top is not None and next_tab_top > bottom:
        lower_clamp = bottom + (next_tab_top - bottom) * 0.70

    beam_y_min = max(top - BEAM_TOP_ALLOWANCE, upper_clamp)
    beam_y_max = min(bottom + BEAM_BOTTOM_ALLOWANCE, lower_clamp)
    stem_y_min = max(top - STEM_TOP_ALLOWANCE, upper_clamp)
    stem_y_max = min(bottom + STEM_BOTTOM_ALLOWANCE, lower_clamp)
    tie_y_max = min(bottom + TIE_BELOW_STAFF_MAX, lower_clamp)
    char_y_min = max(top - 18.0, upper_clamp)
    char_y_max = min(bottom + 22.0, lower_clamp)

    stems: list[dict[str, float]] = []
    beams: list[dict[str, float]] = []
    ties: list[dict[str, Any]] = []

    drawings = page.get_drawings()
    for drawing_index, drawing in enumerate(drawings):
        rect = drawing.get("rect")
        if rect is None:
            continue
        x0, y0, x1, y1 = map(float, (rect.x0, rect.y0, rect.x1, rect.y1))
        draw_width = x1 - x0
        draw_height = y1 - y0

        if (
            drawing.get("type") == "f"
            and is_black_fill(drawing.get("fill"))
            and draw_width >= BEAM_MIN_WIDTH
            and BEAM_MIN_HEIGHT <= draw_height <= BEAM_MAX_HEIGHT
            and y0 >= beam_y_min
            and y1 <= beam_y_max
            and x1 >= left_edge - 3.0
            and x0 <= right_edge + 3.0
        ):
            beams.append({"x0": x0, "x1": x1, "y0": y0, "y1": y1})

        items = drawing.get("items", [])
        cubic_items = [item for item in items if item and item[0] == "c"]
        if (
            drawing.get("type") == "f"
            and is_black_fill(drawing.get("fill"))
            and draw_width >= TIE_MIN_WIDTH
            and TIE_MIN_HEIGHT <= draw_height <= TIE_MAX_HEIGHT
            and bottom + TIE_BELOW_STAFF_MIN <= y0
            and y1 <= tie_y_max
            and x0 >= left_edge - 4.0
            and x1 <= right_edge + 4.0
            and len(cubic_items) >= 2
        ):
            first_curve = cubic_items[0]
            start_point = first_curve[1]
            end_point = first_curve[4]
            tie_x0 = min(float(start_point.x), float(end_point.x))
            tie_x1 = max(float(start_point.x), float(end_point.x))
            if tie_x1 - tie_x0 >= TIE_MIN_WIDTH:
                ties.append({
                    "drawing_index": drawing_index,
                    "x0": tie_x0,
                    "x1": tie_x1,
                    "y0": y0,
                    "y1": y1,
                    "height": draw_height,
                })

        for item in items:
            if not item or item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            px1, py1 = float(p1.x), float(p1.y)
            px2, py2 = float(p2.x), float(p2.y)
            dx = abs(px2 - px1)
            dy = abs(py2 - py1)
            lo_y, hi_y = min(py1, py2), max(py1, py2)
            stem_x = (px1 + px2) / 2.0
            if (
                dx <= STEM_MAX_X_DELTA
                and STEM_MIN_LENGTH <= dy <= STEM_MAX_LENGTH
                and lo_y >= stem_y_min
                and hi_y <= stem_y_max
                and left_edge - 3.0 <= stem_x <= right_edge + 3.0
            ):
                stems.append({"x": stem_x, "y0": lo_y, "y1": hi_y, "length": dy})

    typical_stem_length = 16.0
    if stems:
        sorted_lengths = sorted(s["length"] for s in stems)
        typical_stem_length = sorted_lengths[int(len(sorted_lengths) * 0.75)]

    system_chars = [
        c for c in chars
        if left_edge - 5.0 <= c["x_center"] <= right_edge + 5.0
        and char_y_min <= c["y_center"] <= char_y_max
    ]
    flags = [
        c for c in system_chars
        if "maestro" in c["font"].lower() and c["char"] in {"J", "j"}
    ]
    rests = [
        c for c in system_chars
        if "maestro" in c["font"].lower()
        and c["char"] in set(REST_DURATIONS) | {FULL_MEASURE_REST_GLYPH}
    ]
    dots = [
        c for c in system_chars
        if "maestro" in c["font"].lower() and c["char"] == "."
    ]

    return {
        "stems": stems,
        "beams": beams,
        "flags": flags,
        "rests": rests,
        "dots": dots,
        "ties": ties,
        "typical_stem_length": typical_stem_length,
    }


def classify_note_duration(event: dict[str, Any], vectors: dict[str, Any]) -> dict[str, Any]:
    x = float(event["x_center"])
    y = float(event["y_center"])

    beams = [
        b for b in vectors["beams"]
        if b["x0"] - BEAM_X_TOLERANCE <= x <= b["x1"] + BEAM_X_TOLERANCE
    ]
    stems = [
        s for s in vectors["stems"]
        if abs(s["x"] - x) <= 1.35
    ]
    flags = [
        f for f in vectors["flags"]
        if f["x0"] - FLAG_X_LEFT_TOLERANCE <= x <= f["x1"] + FLAG_X_RIGHT_TOLERANCE
    ]

    # 점음표: 프렛 숫자 우측 또는 연결된 기둥 끝 우측의 Maestro '.' 탐색
    dots = []
    for d in vectors.get("dots", []):
        dx = float(d["x_center"]) - x
        if not (DOT_X_MIN_OFFSET <= dx <= DOT_X_MAX_OFFSET):
            continue
        dy_event = abs(float(d["y_center"]) - y)
        dy_stem = min(
            (min(abs(float(d["y_center"]) - s["y0"]), abs(float(d["y_center"]) - s["y1"])) for s in stems),
            default=999.0,
        )
        if dy_event <= DOT_Y_TOLERANCE or dy_stem <= DOT_Y_TOLERANCE:
            dots.append(d)

    beam_count = len(beams)
    has_stem = bool(stems)
    has_flag = bool(flags)
    has_dot = bool(dots)

    if beam_count >= 1:
        duration = 1.0 / (2 ** beam_count)
        rhythm_type = {1: "eighth", 2: "sixteenth", 3: "thirty_second"}.get(
            beam_count, f"{beam_count}_beam_note"
        )
        confidence = "medium" if beam_count <= 3 else "low"
        source = "pdf_vector_beam_count"
    elif has_flag:
        duration = 0.5
        rhythm_type = "flagged_eighth"
        confidence = "medium"
        source = "maestro_flag_glyph"
    elif has_stem:
        max_stem_len = max(s["length"] for s in stems)
        typical_len = float(vectors.get("typical_stem_length", 16.0))
        if typical_len > 0 and max_stem_len <= typical_len * HALF_NOTE_STEM_RATIO:
            duration = 2.0
            rhythm_type = "half"
            confidence = "medium"
            source = "pdf_vector_short_stem_half_note"
        else:
            duration = 1.0
            rhythm_type = "quarter"
            confidence = "medium"
            source = "pdf_vector_stem_without_beam"
    else:
        duration = None
        rhythm_type = "stemless_tied_or_whole_note"
        confidence = "low"
        source = "no_stem_no_beam"

    if has_dot and duration is not None:
        duration = duration * 1.5
        rhythm_type = f"dotted_{rhythm_type}"
        source = f"{source}_with_maestro_dot"

    return {
        "duration_beats": duration,
        "rhythm_type": rhythm_type,
        "beam_count": beam_count,
        "has_stem": has_stem,
        "has_flag": has_flag,
        "has_dot": has_dot,
        "duration_source": source,
        "duration_confidence": confidence,
    }


def group_simultaneous_events(
    events: list[dict[str, Any]],
    technique_links: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    ordered = sorted(events, key=lambda e: (float(e["x_center"]), int(e.get("string_index", 0))))
    groups: list[list[dict[str, Any]]] = []
    for event in ordered:
        x = float(event["x_center"])
        if not groups:
            groups.append([event])
            continue
        current_center = sum(float(e["x_center"]) for e in groups[-1]) / len(groups[-1])
        if abs(x - current_center) <= CHORD_X_TOLERANCE:
            groups[-1].append(event)
        else:
            groups.append([event])

    slots: list[dict[str, Any]] = []
    event_to_slot: dict[str, int] = {}
    for index, group in enumerate(groups, start=1):
        durations = [float(e["duration_beats"]) for e in group if e.get("duration_beats") is not None]
        duration = sorted(durations)[len(durations) // 2] if durations else None
        mismatch = len({round(v, 5) for v in durations}) > 1
        slot = {
            "slot_index": index,
            "x_center": sum(float(e["x_center"]) for e in group) / len(group),
            "duration_beats": duration,
            "event_ids": [str(e["event_id"]) for e in group],
            "events": group,
            "chord_duration_mismatch": mismatch,
            "slot_type": "ordinary_note_slot",
            "hammer_on_link_id": None,
            "hammer_on_source_event_id": None,
            "hammer_on_target_event_id": None,
        }
        slots.append(slot)
        for event in group:
            event_to_slot[str(event["event_id"])] = index - 1

    removed: set[int] = set()
    replacements: list[dict[str, Any]] = []
    for link in technique_links or []:
        if link.get("technique") != "hammer_on":
            continue
        source_id = str(link.get("from_event_id"))
        target_id = str(link.get("to_event_id"))
        if source_id not in event_to_slot or target_id not in event_to_slot:
            continue
        source_index = event_to_slot[source_id]
        target_index = event_to_slot[target_id]
        if source_index == target_index or source_index in removed or target_index in removed:
            continue
        source_slot = slots[source_index]
        target_slot = slots[target_index]
        if len(source_slot["events"]) != 1 or len(target_slot["events"]) != 1:
            continue
        source_event = source_slot["events"][0]
        target_event = target_slot["events"][0]
        source_duration = source_event.get("duration_beats")
        target_duration = target_event.get("duration_beats")

        is_eighth_h_pair = (
            source_event.get("string_name") == target_event.get("string_name")
            and source_duration is not None
            and target_duration is not None
            and abs(float(source_duration) - 0.5) < 1e-6
            and abs(float(target_duration) - 0.5) < 1e-6
            and int(source_event.get("beam_count") or 0) == 1
            and int(target_event.get("beam_count") or 0) == 1
            and abs(float(source_event["x_center"]) - float(target_event["x_center"])) <= 12.0
        )
        if not is_eighth_h_pair:
            continue

        merged_events = [source_event, target_event]
        merged = {
            "slot_index": min(source_slot["slot_index"], target_slot["slot_index"]),
            "x_center": float(source_event["x_center"]),
            "duration_beats": 0.5,
            "event_ids": [source_id, target_id],
            "events": merged_events,
            "chord_duration_mismatch": False,
            "slot_type": "hammer_on_eighth_slot",
            "hammer_on_link_id": link.get("link_id"),
            "hammer_on_source_event_id": source_id,
            "hammer_on_target_event_id": target_id,
        }
        removed.update({source_index, target_index})
        replacements.append(merged)

    output = [slot for idx, slot in enumerate(slots) if idx not in removed]
    output.extend(replacements)
    output.sort(key=lambda slot: float(slot["x_center"]))
    for index, slot in enumerate(output, start=1):
        slot["slot_index"] = index
    return output


def assign_rests_to_measures(
    system: dict[str, Any],
    vectors: dict[str, Any],
    measure_bounds: list[dict[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    by_measure: dict[int, list[dict[str, Any]]] = defaultdict(list)
    dots = vectors.get("dots", [])

    for rest in vectors["rests"]:
        x = float(rest["x_center"])
        y = float(rest["y_center"])
        target = None
        for measure in measure_bounds:
            if float(measure["x0"]) - 0.5 <= x < float(measure["x1"]) - 0.1:
                target = measure
                break
        if target is None:
            continue
        glyph = rest["char"]
        if glyph == FULL_MEASURE_REST_GLYPH:
            duration = None
            rhythm_type = "full_measure_rest"
        else:
            duration = REST_DURATIONS[glyph]
            rhythm_type = REST_RHYTHM_TYPES.get(glyph, "rest")
            has_dot = any(
                DOT_X_MIN_OFFSET <= (float(d["x_center"]) - x) <= DOT_X_MAX_OFFSET
                and abs(float(d["y_center"]) - y) <= DOT_Y_TOLERANCE
                for d in dots
            )
            if has_dot:
                duration *= 1.5
                rhythm_type = f"dotted_{rhythm_type}"

        by_measure[int(target["measure_no"])].append({
            "x_center": x,
            "glyph": glyph,
            "duration_beats": duration,
            "rhythm_type": rhythm_type,
            "duration_source": "maestro_rest_glyph",
            "duration_confidence": "medium",
        })
    return by_measure


def match_tie_curves_to_events(
    tie_shapes: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    pass_no: int = 1,
) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    used_sources: set[str] = set()
    used_targets: set[str] = set()

    for index, tie in enumerate(sorted(tie_shapes, key=lambda item: item["x0"]), start=1):
        left_candidates = [
            event for event in events
            if abs(float(event["x_center"]) - float(tie["x0"])) <= TIE_ENDPOINT_TOLERANCE
        ]
        right_candidates = [
            event for event in events
            if abs(float(event["x_center"]) - float(tie["x1"])) <= TIE_ENDPOINT_TOLERANCE
        ]

        pairs = []
        for source in left_candidates:
            for target in right_candidates:
                if str(source["event_id"]) == str(target["event_id"]):
                    continue
                if source.get("string_name") != target.get("string_name"):
                    continue
                if str(source.get("fret")) != str(target.get("fret")):
                    continue
                if int(target["measure_no"]) != int(source["measure_no"]) + 1:
                    continue
                error = (
                    abs(float(source["x_center"]) - float(tie["x0"]))
                    + abs(float(target["x_center"]) - float(tie["x1"]))
                )
                pairs.append((error, source, target))

        if not pairs:
            continue
        _, source, target = min(pairs, key=lambda item: item[0])
        source_id = str(source["event_id"])
        target_id = str(target["event_id"])
        if source_id in used_sources or target_id in used_targets:
            continue

        used_sources.add(source_id)
        used_targets.add(target_id)
        tie_id = f"tie_{index:03d}" if pass_no == 1 else f"p{pass_no}_tie_{index:03d}"
        links.append({
            "tie_id": tie_id,
            "pass_no": pass_no,
            "from_event_id": source_id,
            "to_event_id": target_id,
            "from_measure": int(source["measure_no"]),
            "to_measure": int(target["measure_no"]),
            "string_name": source.get("string_name"),
            "fret": str(source.get("fret")),
            "curve_x0": round(float(tie["x0"]), 3),
            "curve_x1": round(float(tie["x1"]), 3),
            "start_endpoint_error": round(abs(float(source["x_center"]) - float(tie["x0"])), 3),
            "end_endpoint_error": round(abs(float(target["x_center"]) - float(tie["x1"])), 3),
            "detection_source": "pdf_filled_bezier_tie_below_tab_staff",
        })

    return links


def extract_system_timing(
    pdf: pymupdf.Document,
    system: dict[str, Any],
    map_data: dict[str, Any],
    chars_by_page: dict[int, list[dict[str, Any]]],
    *,
    prev_tab_bottom: float | None = None,
    next_tab_top: float | None = None,
) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]], dict[int, list[dict[str, Any]]], dict[str, Any], list[dict[str, Any]]]:
    page = pdf[int(system["page_no"]) - 1]
    page_chars = chars_by_page[int(system["page_no"])]
    pass_no = int(system.get("pass_no", 1))
    vectors = inspect_system_vectors(
        page,
        system,
        page_chars,
        prev_tab_bottom=prev_tab_bottom,
        next_tab_top=next_tab_top,
    )

    measure_rows = [
        m for m in map_data["measures"]
        if int(m["page_no"]) == int(system["page_no"])
        and int(m["score_system_no"]) == int(system["score_system_no"])
    ]

    all_events: list[dict[str, Any]] = []
    measure_bounds: list[dict[str, Any]] = []
    for m in measure_rows:
        if pass_no == 1:
            all_events.extend(m.get("events", []))
            measure_bounds.append(m)
        else:
            alt = (m.get("alt_passes") or {}).get(str(pass_no))
            if isinstance(alt, dict):
                all_events.extend(alt.get("events", []))
                measure_bounds.append({
                    "measure_no": m["measure_no"],
                    "page_no": m["page_no"],
                    "score_system_no": m["score_system_no"],
                    "x0": alt["x0"],
                    "x1": alt["x1"],
                })

    classified_events: list[dict[str, Any]] = []
    for event in all_events:
        rhythm = classify_note_duration(event, vectors)
        classified_events.append({**event, "pass_no": pass_no, **rhythm})

    tie_links = match_tie_curves_to_events(vectors.get("ties", []), all_events, pass_no=pass_no)
    rests_by_measure = assign_rests_to_measures(system, vectors, measure_bounds)
    events_by_measure: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for event in classified_events:
        events_by_measure[int(event["measure_no"])].append(event)

    return classified_events, rests_by_measure, events_by_measure, vectors, tie_links


def _build_tie_chains_for_pass(
    pass_no: int,
    tie_links: list[dict[str, Any]],
    event_lookup: dict[str, dict[str, Any]],
    measure_meter_lookup: dict[int, float],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    tie_out: dict[str, str] = {}
    tie_in: dict[str, str] = {}
    for link in tie_links:
        source_id = str(link["from_event_id"])
        target_id = str(link["to_event_id"])
        if source_id in tie_out or target_id in tie_in:
            raise ValueError(
                f"{pass_no}회차 한 이벤트에 복수 타이 연결이 검출되었습니다. 원본 벡터를 확인하세요."
            )
        tie_out[source_id] = target_id
        tie_in[target_id] = source_id

    tie_chains: dict[str, dict[str, Any]] = {}
    tie_continuations: dict[str, dict[str, Any]] = {}
    for start_id in tie_out:
        if start_id in tie_in:
            continue
        chain_ids = [start_id]
        seen = {start_id}
        current_id = start_id
        while current_id in tie_out:
            next_id = tie_out[current_id]
            if next_id in seen:
                raise ValueError("타이 연결에서 순환 참조가 발견되었습니다.")
            if next_id not in event_lookup:
                raise ValueError(f"타이 도착 이벤트를 찾을 수 없습니다: {next_id}")
            seen.add(next_id)
            chain_ids.append(next_id)
            current_id = next_id
        chain_events = [event_lookup[eid] for eid in chain_ids]
        measures_in_chain = [int(e["measure_no"]) for e in chain_events]
        if measures_in_chain != list(range(measures_in_chain[0], measures_in_chain[-1] + 1)):
            raise ValueError(f"타이 체인이 연속된 마디를 연결하지 않습니다: {chain_ids}")
        first = chain_events[0]
        if any(
            e.get("string_name") != first.get("string_name")
            or str(e.get("fret")) != str(first.get("fret"))
            for e in chain_events[1:]
        ):
            raise ValueError(f"타이 체인의 현 또는 프렛이 일치하지 않습니다: {chain_ids}")
        total_sustain_beats = sum(measure_meter_lookup[m] for m in measures_in_chain)
        chain = {
            "tie_chain_id": f"{start_id}_tie_chain",
            "pass_no": pass_no,
            "start_event_id": start_id,
            "event_ids": chain_ids,
            "start_measure": measures_in_chain[0],
            "end_measure": measures_in_chain[-1],
            "duration_beats": total_sustain_beats,
            "string_name": first.get("string_name"),
            "fret": str(first.get("fret")),
        }
        tie_chains[start_id] = chain
        for target_id in chain_ids[1:]:
            tie_continuations[target_id] = chain
    return tie_chains, tie_continuations


def _compute_measure_pass_timing(
    *,
    number: int,
    page_no: int,
    system_no: int,
    pass_no: int,
    meter_beats: float,
    next_measure_start_beat: float,
    sec_per_beat: float,
    bpm: float,
    has_tab_staff: bool,
    measure_events: list[dict[str, Any]],
    measure_rests: list[dict[str, Any]],
    pass_technique_links: list[dict[str, Any]],
    technique_by_event: dict[str, list[dict[str, Any]]],
    h_link_by_source: dict[str, dict[str, Any]],
    h_link_by_target: dict[str, dict[str, Any]],
    tie_chains: dict[str, dict[str, Any]],
    tie_continuations: dict[str, dict[str, Any]],
    measure_meter_lookup: dict[int, float],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    continuation_events = [
        e for e in measure_events if str(e["event_id"]) in tie_continuations
    ]
    attack_events = [
        e for e in measure_events if str(e["event_id"]) not in tie_continuations
    ]
    slots = group_simultaneous_events(attack_events, pass_technique_links)

    for rest in measure_rests:
        if rest["rhythm_type"] == "full_measure_rest":
            rest["duration_beats"] = meter_beats

    timeline_items: list[dict[str, Any]] = []
    for slot in slots:
        duration = slot["duration_beats"]
        if duration is None:
            if slot["events"] and str(slot["events"][0]["event_id"]) in tie_chains:
                duration = meter_beats
                slot["duration_source"] = "pdf_tie_chain"
            else:
                duration = meter_beats
                slot["duration_source"] = "stemless_whole_measure_note_assumption"
            slot["duration_beats"] = float(duration)
        else:
            slot["duration_source"] = "pdf_vector_rhythm"

        tie_start_event = next(
            (e for e in slot["events"] if str(e["event_id"]) in tie_chains), None
        )
        tie_chain = tie_chains.get(str(tie_start_event["event_id"])) if tie_start_event else None
        timeline_items.append({
            "kind": "note_slot",
            "x_center": float(slot["x_center"]),
            "duration_beats": float(duration),
            "slot": slot,
            "tie_chain": tie_chain,
        })

    for event in continuation_events:
        chain = tie_continuations[str(event["event_id"])]
        timeline_items.append({
            "kind": "tie_continuation",
            "x_center": float(event["x_center"]),
            "duration_beats": meter_beats,
            "event": event,
            "tie_chain": chain,
        })

    for rest in measure_rests:
        timeline_items.append({
            "kind": "rest",
            "x_center": float(rest["x_center"]),
            "duration_beats": float(rest["duration_beats"]),
            "rest": rest,
        })
    timeline_items.sort(key=lambda item: (item["x_center"], 0 if item["kind"] != "rest" else 1))

    raw_sum = sum(float(item["duration_beats"]) for item in timeline_items)
    if not has_tab_staff:
        duration_source = "no_tab_staff"
    elif timeline_items:
        duration_source = "printed_time_signature"
    else:
        duration_source = "tab_staff_without_timing_events"

    if (
        len(timeline_items) == 1
        and timeline_items[0]["kind"] == "rest"
        and timeline_items[0]["rest"]["rhythm_type"] == "full_measure_rest"
    ):
        duration_source = "time_signature_full_measure_rest"
    if (
        len(timeline_items) == 1
        and timeline_items[0]["kind"] in {"note_slot", "tie_continuation"}
        and timeline_items[0].get("tie_chain")
    ):
        duration_source = "pdf_tie_chain"

    local_cursor = 0.0
    item_records: list[dict[str, Any]] = []
    note_rows: list[dict[str, Any]] = []
    rest_rows: list[dict[str, Any]] = []
    slot_prefix = f"m{number}" if pass_no == 1 else f"m{number}_p{pass_no}"

    for order, item in enumerate(timeline_items, start=1):
        item["onset_beat"] = local_cursor
        item["duration_beats"] = float(item["duration_beats"])
        item["order"] = order
        item_records.append(item)
        slot_onset_abs_beat = next_measure_start_beat + local_cursor
        slot_onset_seconds = slot_onset_abs_beat * sec_per_beat

        if item["kind"] == "note_slot":
            slot = item["slot"]
            slot_duration = float(item["duration_beats"])
            tie_chain = item.get("tie_chain")
            for event in slot["events"]:
                eid = str(event["event_id"])
                links = technique_by_event.get(eid, [])
                techniques = [
                    {
                        "technique": l.get("technique"),
                        "link_id": l.get("link_id"),
                        "side": l.get("side"),
                        "from_event_id": l.get("from_event_id"),
                        "to_event_id": l.get("to_event_id"),
                    }
                    for l in links
                ]

                is_h_source = eid in h_link_by_source
                is_h_target = eid in h_link_by_target
                merged_h_target = (
                    slot.get("slot_type") == "hammer_on_eighth_slot"
                    and eid == slot.get("hammer_on_target_event_id")
                )

                if tie_chain and eid == tie_chain["start_event_id"]:
                    event_duration = float(tie_chain["duration_beats"])
                    event_duration_source = "pdf_tie_chain"
                    event_role = "tie_start"
                    event_onset_seconds = slot_onset_seconds
                    event_onset_beat = local_cursor
                    event_duration_is_exact = True
                elif merged_h_target:
                    event_duration = None
                    event_duration_source = "shared_hammer_on_rhythmic_slot"
                    event_role = "hammer_on_target_within_slot"
                    event_onset_seconds = None
                    event_onset_beat = None
                    event_duration_is_exact = False
                else:
                    event_duration = slot_duration
                    event_duration_source = event.get("duration_source", "pdf_vector_rhythm")
                    event_role = "hammer_on_source" if is_h_source else ("hammer_on_target" if is_h_target else "note")
                    event_onset_seconds = slot_onset_seconds
                    event_onset_beat = local_cursor
                    event_duration_is_exact = event.get("duration_confidence") != "low"

                sustain_end_seconds = None
                if tie_chain:
                    sustain_end_seconds = (
                        next_measure_start_beat + float(tie_chain["duration_beats"])
                    ) * sec_per_beat
                note_rows.append({
                    "measure_no": number,
                    "pass_no": pass_no,
                    "page_no": page_no,
                    "score_system_no": system_no,
                    "tab_global_system_index": event.get("tab_global_system_index"),
                    "event_id": eid,
                    "slot_index_in_measure": slot["slot_index"],
                    "rhythmic_slot_id": f"{slot_prefix}_slot{slot['slot_index']}",
                    "slot_type": slot.get("slot_type"),
                    "position_in_measure": event.get("position_in_measure"),
                    "string_name": event.get("string_name"),
                    "fret": event.get("fret"),
                    "x_center": round(float(event["x_center"]), 3),
                    "y_center": round(float(event["y_center"]), 3),
                    "rhythm_type": event.get("rhythm_type"),
                    "beam_count": event.get("beam_count"),
                    "has_stem": event.get("has_stem"),
                    "has_flag": event.get("has_flag"),
                    "has_dot": event.get("has_dot"),
                    "onset_beat_in_measure": round(event_onset_beat, 6) if event_onset_beat is not None else None,
                    "slot_onset_beat_in_measure": round(local_cursor, 6),
                    "absolute_onset_beat": round(next_measure_start_beat + event_onset_beat, 6) if event_onset_beat is not None else None,
                    "slot_absolute_onset_beat": round(slot_onset_abs_beat, 6),
                    "measure_start_beat": round(next_measure_start_beat, 6),
                    "event_onset_seconds": round(event_onset_seconds, 6) if event_onset_seconds is not None else None,
                    "slot_onset_seconds": round(slot_onset_seconds, 6),
                    "onset_seconds": round(event_onset_seconds, 6) if event_onset_seconds is not None else None,
                    "duration_beats": round(event_duration, 6) if event_duration is not None else None,
                    "slot_duration_beats": round(slot_duration, 6),
                    "duration_seconds": round(event_duration * sec_per_beat, 6) if event_duration is not None else None,
                    "slot_duration_seconds": round(slot_duration * sec_per_beat, 6),
                    "measure_duration_beats": round(meter_beats, 6),
                    "within_measure_bounds": bool(local_cursor < meter_beats and local_cursor + slot_duration <= meter_beats + 1e-6),
                    "event_role": event_role,
                    "attack_onset_is_exact": event_onset_seconds is not None,
                    "duration_is_exact": event_duration_is_exact,
                    "tie_chain_id": tie_chain.get("tie_chain_id") if tie_chain else None,
                    "tie_chain_event_ids": json.dumps(tie_chain.get("event_ids", []), ensure_ascii=False) if tie_chain else "[]",
                    "sustain_end_seconds": round(sustain_end_seconds, 6) if sustain_end_seconds is not None else None,
                    "tempo_bpm": bpm,
                    "technique_in": event.get("technique_in"),
                    "technique_out": event.get("technique_out"),
                    "technique_links": techniques,
                    "duration_source": event_duration_source,
                    "duration_confidence": event.get("duration_confidence"),
                    "mapping_method": event.get("mapping_method"),
                })
        elif item["kind"] == "tie_continuation":
            event = item["event"]
            chain = item["tie_chain"]
            sustain_start_measure = int(chain["start_measure"])
            start_beat = sum(measure_meter_lookup[n] for n in range(1, sustain_start_measure))
            start_seconds = start_beat * sec_per_beat
            end_seconds = (start_beat + float(chain["duration_beats"])) * sec_per_beat
            note_rows.append({
                "measure_no": number,
                "pass_no": pass_no,
                "page_no": page_no,
                "score_system_no": system_no,
                "tab_global_system_index": event.get("tab_global_system_index"),
                "event_id": str(event["event_id"]),
                "slot_index_in_measure": 1,
                "rhythmic_slot_id": f"tie_{chain['tie_chain_id']}",
                "slot_type": "tie_continuation_slot",
                "position_in_measure": event.get("position_in_measure"),
                "string_name": event.get("string_name"),
                "fret": event.get("fret"),
                "x_center": round(float(event["x_center"]), 3),
                "y_center": round(float(event["y_center"]), 3),
                "rhythm_type": "tied_sustain_continuation",
                "beam_count": event.get("beam_count"),
                "has_stem": event.get("has_stem"),
                "has_flag": event.get("has_flag"),
                "has_dot": event.get("has_dot"),
                "onset_beat_in_measure": None,
                "slot_onset_beat_in_measure": 0.0,
                "absolute_onset_beat": None,
                "slot_absolute_onset_beat": round(start_beat, 6),
                "measure_start_beat": round(next_measure_start_beat, 6),
                "event_onset_seconds": None,
                "slot_onset_seconds": round(next_measure_start_beat * sec_per_beat, 6),
                "onset_seconds": None,
                "duration_beats": 0.0,
                "slot_duration_beats": round(meter_beats, 6),
                "duration_seconds": 0.0,
                "slot_duration_seconds": round(meter_beats * sec_per_beat, 6),
                "measure_duration_beats": round(meter_beats, 6),
                "within_measure_bounds": True,
                "event_role": "tie_continuation",
                "attack_onset_is_exact": False,
                "duration_is_exact": False,
                "tie_chain_id": chain["tie_chain_id"],
                "tie_chain_event_ids": json.dumps(chain["event_ids"], ensure_ascii=False),
                "tie_chain_start_event_id": chain["start_event_id"],
                "sustain_start_seconds": round(start_seconds, 6),
                "sustain_end_seconds": round(end_seconds, 6),
                "tempo_bpm": bpm,
                "technique_in": event.get("technique_in"),
                "technique_out": event.get("technique_out"),
                "technique_links": [],
                "duration_source": "pdf_tie_curve_continuation",
                "duration_confidence": "high",
                "mapping_method": event.get("mapping_method"),
            })
        else:
            rest = item["rest"]
            rest_rows.append({
                "measure_no": number,
                "pass_no": pass_no,
                "page_no": page_no,
                "score_system_no": system_no,
                "glyph": rest["glyph"],
                "rhythm_type": rest["rhythm_type"],
                "x_center": round(float(rest["x_center"]), 3),
                "onset_beat_in_measure": round(local_cursor, 6),
                "absolute_onset_beat": round(slot_onset_abs_beat, 6),
                "duration_beats": round(item["duration_beats"], 6),
                "onset_seconds": round(slot_onset_seconds, 6),
                "duration_seconds": round(item["duration_beats"] * sec_per_beat, 6),
            })
        local_cursor += item["duration_beats"]

    discrepancy = round(raw_sum - meter_beats, 6) if timeline_items else 0.0
    out_of_bounds_note_count = sum(
        1 for item in item_records
        if item["kind"] in {"note_slot", "tie_continuation"}
        and item["onset_beat"] + item["duration_beats"] > meter_beats + 1e-6
    )
    if not has_tab_staff:
        status = "no_tab_staff"
    elif not timeline_items:
        status = "tab_staff_without_timing_events"
    else:
        status = "ok"

    if has_tab_staff and timeline_items and abs(discrepancy) > 0.01:
        status = "rhythm_sum_differs_from_time_signature"
    if out_of_bounds_note_count:
        status = "note_events_outside_measure_meter"
    if any(
        item.get("slot", {}).get("chord_duration_mismatch")
        for item in timeline_items if item["kind"] == "note_slot"
    ):
        status = "chord_duration_conflict"

    merged_h_slot_count = sum(
        1 for item in item_records
        if item["kind"] == "note_slot" and item["slot"].get("slot_type") == "hammer_on_eighth_slot"
    )
    tied_continuation_count = len(continuation_events)
    diag = {
        "measure_no": number,
        "pass_no": pass_no,
        "page_no": page_no,
        "score_system_no": system_no,
        "has_tab_staff": has_tab_staff,
        "time_signature_beats": meter_beats,
        "raw_rhythm_sum_beats": round(raw_sum, 6),
        "effective_measure_duration_beats": round(meter_beats, 6),
        "duration_source": duration_source,
        "difference_from_time_signature": discrepancy,
        "rhythm_overflow_beats": round(max(0.0, raw_sum - meter_beats), 6),
        "rhythm_underflow_beats": round(max(0.0, meter_beats - raw_sum), 6) if timeline_items else round(meter_beats, 6),
        "out_of_bounds_note_count": out_of_bounds_note_count,
        "timing_status": status,
        "event_count": len(measure_events),
        "attack_event_count": len(attack_events),
        "tie_continuation_event_count": tied_continuation_count,
        "hammer_on_shared_slot_count": merged_h_slot_count,
        "rest_count": len(measure_rests),
        "rhythmic_slot_count": len(timeline_items),
    }

    output_items = []
    for item in item_records:
        if item["kind"] == "note_slot":
            slot = item["slot"]
            output_items.append({
                "kind": "note_slot",
                "slot_type": slot.get("slot_type"),
                "x_center": round(item["x_center"], 3),
                "onset_beat": round(item["onset_beat"], 6),
                "duration_beats": round(item["duration_beats"], 6),
                "event_ids": slot["event_ids"],
                "hammer_on_link_id": slot.get("hammer_on_link_id"),
                "tie_chain_id": item.get("tie_chain", {}).get("tie_chain_id") if item.get("tie_chain") else None,
                "sustain_duration_beats": item.get("tie_chain", {}).get("duration_beats") if item.get("tie_chain") else None,
            })
        elif item["kind"] == "tie_continuation":
            output_items.append({
                "kind": "tie_continuation",
                "x_center": round(item["x_center"], 3),
                "onset_beat": round(item["onset_beat"], 6),
                "duration_beats": round(item["duration_beats"], 6),
                "event_ids": [str(item["event"]["event_id"])],
                "tie_chain_id": item["tie_chain"]["tie_chain_id"],
                "tie_chain_start_event_id": item["tie_chain"]["start_event_id"],
            })
        else:
            output_items.append({
                "kind": "rest",
                "x_center": round(item["x_center"], 3),
                "onset_beat": round(item["onset_beat"], 6),
                "duration_beats": round(item["duration_beats"], 6),
                "event_ids": [],
                "glyph": item["rest"]["glyph"],
            })

    measure_payload = {
        "measure_no": number,
        "pass_no": pass_no,
        "page_no": page_no,
        "score_system_no": system_no,
        "has_tab_staff": has_tab_staff,
        "start_beat": round(next_measure_start_beat, 6),
        "start_seconds": round(next_measure_start_beat * sec_per_beat, 6),
        "time_signature_beats": meter_beats,
        "measure_duration_beats": round(meter_beats, 6),
        "raw_rhythm_sum_beats": round(raw_sum, 6),
        "rhythm_overflow_beats": round(max(0.0, raw_sum - meter_beats), 6),
        "rhythm_underflow_beats": round(max(0.0, meter_beats - raw_sum), 6) if timeline_items else round(meter_beats, 6),
        "duration_source": duration_source,
        "timing_status": status,
        "event_count": len(measure_events),
        "rest_count": len(measure_rests),
        "items": output_items,
    }
    return measure_payload, note_rows, rest_rows, diag


def build_timing(
    map_data: dict[str, Any],
    systems: list[dict[str, Any]],
    classified_events: list[dict[str, Any]],
    rests_by_measure_pass: dict[tuple[int, int], list[dict[str, Any]]],
    events_by_measure_pass: dict[tuple[int, int], list[dict[str, Any]]],
    technique_links: list[dict[str, Any]],
    tie_links: list[dict[str, Any]],
    bpm: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    if bpm <= 0:
        raise ValueError("BPM은 0보다 커야 합니다.")

    all_measures = sorted(map_data["measures"], key=lambda m: int(m["measure_no"]))
    tab_system_keys = {
        (int(system["page_no"]), int(system["score_system_no"]), int(system.get("pass_no", 1)))
        for system in systems
    }
    all_pass_nos = sorted({int(system.get("pass_no", 1)) for system in systems} | {1})

    technique_links_by_pass: dict[int, list[dict[str, Any]]] = defaultdict(list)
    technique_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for link in technique_links:
        p_no = int(link.get("pass_no", 1))
        technique_links_by_pass[p_no].append(link)
        technique_by_event[str(link.get("from_event_id"))].append({"side": "from", **link})
        technique_by_event[str(link.get("to_event_id"))].append({"side": "to", **link})

    event_lookup_by_pass: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)
    for event in classified_events:
        p_no = int(event.get("pass_no", 1))
        event_lookup_by_pass[p_no][str(event["event_id"])] = event

    tie_links_by_pass: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for link in tie_links:
        tie_links_by_pass[int(link.get("pass_no", 1))].append(link)

    measure_meter_lookup = {
        int(m["measure_no"]): current_meter(int(m["measure_no"]))
        for m in all_measures
    }

    tie_chains_by_pass: dict[int, dict[str, dict[str, Any]]] = {}
    tie_continuations_by_pass: dict[int, dict[str, dict[str, Any]]] = {}
    all_tie_chains_list: list[dict[str, Any]] = []
    for p_no in all_pass_nos:
        chains, conts = _build_tie_chains_for_pass(
            p_no,
            tie_links_by_pass.get(p_no, []),
            event_lookup_by_pass.get(p_no, {}),
            measure_meter_lookup,
        )
        tie_chains_by_pass[p_no] = chains
        tie_continuations_by_pass[p_no] = conts
        all_tie_chains_list.extend(chains.values())

    h_link_by_source = {
        str(link.get("from_event_id")): link
        for link in technique_links if link.get("technique") == "hammer_on"
    }
    h_link_by_target = {
        str(link.get("to_event_id")): link
        for link in technique_links if link.get("technique") == "hammer_on"
    }

    sec_per_beat = 60.0 / bpm
    next_measure_start_beat = 0.0
    output_measures: list[dict[str, Any]] = []
    note_rows: list[dict[str, Any]] = []
    rest_rows: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    alt_pass_diagnostics: list[dict[str, Any]] = []
    alt_pass_measure_numbers: list[int] = []

    for measure in all_measures:
        number = int(measure["measure_no"])
        page_no = int(measure["page_no"])
        system_no = int(measure["score_system_no"])
        meter_beats = current_meter(number)
        has_primary_tab = (page_no, system_no, 1) in tab_system_keys

        # 1) 기본 1회차(pass_no=1) 타이밍 계산
        primary_payload, p1_notes, p1_rests, p1_diag = _compute_measure_pass_timing(
            number=number,
            page_no=page_no,
            system_no=system_no,
            pass_no=1,
            meter_beats=meter_beats,
            next_measure_start_beat=next_measure_start_beat,
            sec_per_beat=sec_per_beat,
            bpm=bpm,
            has_tab_staff=has_primary_tab,
            measure_events=events_by_measure_pass.get((number, 1), []),
            measure_rests=rests_by_measure_pass.get((number, 1), []),
            pass_technique_links=technique_links_by_pass.get(1, []),
            technique_by_event=technique_by_event,
            h_link_by_source=h_link_by_source,
            h_link_by_target=h_link_by_target,
            tie_chains=tie_chains_by_pass.get(1, {}),
            tie_continuations=tie_continuations_by_pass.get(1, {}),
            measure_meter_lookup=measure_meter_lookup,
        )
        note_rows.extend(p1_notes)
        rest_rows.extend(p1_rests)
        diagnostics.append(p1_diag)

        # 2) 다중 회차(pass_no >= 2, 예: <2x>) 타이밍 계산
        alt_passes_output: dict[str, dict[str, Any]] = {}
        raw_alt_passes = measure.get("alt_passes") or {}
        for alt_key in sorted(raw_alt_passes, key=lambda k: int(k)):
            alt_pass_no = int(alt_key)
            if alt_pass_no <= 1:
                continue
            alt_events = events_by_measure_pass.get((number, alt_pass_no), [])
            alt_rests = rests_by_measure_pass.get((number, alt_pass_no), [])
            # 프렛도 쉼표도 없는 빈 <2x> 마디는 1회차 TAB을 그대로 상속하도록 생략
            if not alt_events and not alt_rests:
                continue

            alt_payload, alt_notes, alt_rest_rows, alt_diag = _compute_measure_pass_timing(
                number=number,
                page_no=page_no,
                system_no=system_no,
                pass_no=alt_pass_no,
                meter_beats=meter_beats,
                next_measure_start_beat=next_measure_start_beat,
                sec_per_beat=sec_per_beat,
                bpm=bpm,
                has_tab_staff=(page_no, system_no, alt_pass_no) in tab_system_keys,
                measure_events=alt_events,
                measure_rests=alt_rests,
                pass_technique_links=technique_links_by_pass.get(alt_pass_no, []),
                technique_by_event=technique_by_event,
                h_link_by_source=h_link_by_source,
                h_link_by_target=h_link_by_target,
                tie_chains=tie_chains_by_pass.get(alt_pass_no, {}),
                tie_continuations=tie_continuations_by_pass.get(alt_pass_no, {}),
                measure_meter_lookup=measure_meter_lookup,
            )
            alt_passes_output[str(alt_pass_no)] = alt_payload
            note_rows.extend(alt_notes)
            rest_rows.extend(alt_rest_rows)
            alt_pass_diagnostics.append(alt_diag)

        if alt_passes_output:
            primary_payload["alt_passes"] = alt_passes_output
            alt_pass_measure_numbers.append(number)

        output_measures.append(primary_payload)
        next_measure_start_beat += meter_beats

    primary_note_count = sum(1 for row in note_rows if int(row.get("pass_no", 1)) == 1)
    alt_note_count = len(note_rows) - primary_note_count

    timing_json = {
        "source_pdf": str(DEFAULT_PDF.name),
        "source_map_json": str(DEFAULT_MAP_JSON.name),
        "tempo_bpm": bpm,
        "seconds_per_quarter_beat": sec_per_beat,
        "time_signature_changes": {
            str(k): {
                "numerator": int(v) if float(v).is_integer() else float(v),
                "denominator": 4,
            }
            for k, v in TIME_SIGNATURE_CHANGES.items()
        },
        "measure_count": len(all_measures),
        "fret_event_count": len(note_rows),
        "primary_fret_event_count": primary_note_count,
        "alt_pass_fret_event_count": alt_note_count,
        "alt_pass_measure_count": len(alt_pass_measure_numbers),
        "alt_pass_measures": alt_pass_measure_numbers,
        "rest_event_count": len(rest_rows),
        "technique_link_count": len(technique_links),
        "tie_link_count": len(tie_links),
        "tie_chains": all_tie_chains_list,
        "total_estimated_beats": round(next_measure_start_beat, 6),
        "total_estimated_seconds": round(next_measure_start_beat * sec_per_beat, 6),
        "timing_basis": [
            "TAB stem vectors (with short-stem half-note detection)",
            "TAB beam vector polygons",
            "Maestro flag, dot, and rest glyphs (quarter, eighth, sixteenth)",
            "H technique links: paired eighth-note H glyphs share one rhythmic slot",
            "PDF filled Bezier tie curves below TAB staff",
            "existing TAB event X coordinates and measure mapping (with multi-pass <2x> separation)",
        ],
        "caveats": [
            "Onset/duration are inferred from printed TAB rhythm, not a MIDI source.",
            "An eighth-note H pair shares one written rhythmic slot; the exact intra-slot target-fret transition is not specified by this PDF, so the target event is marked without an invented onset.",
            "Sixteenth-note H pairs remain two consecutive sixteenth slots.",
            "Tie destination events do not create a new attack; their sustain is linked to the original tie-start event.",
            "Unknown stemless values without a detected tie use a low-confidence whole-measure assumption.",
            "Alternate pass (<2x>) measures with no printed frets or rests inherit pass 1 timing.",
        ],
        "measures": output_measures,
        "diagnostics": diagnostics,
        "alt_pass_diagnostics": alt_pass_diagnostics,
    }
    return timing_json, note_rows, rest_rows, diagnostics, alt_pass_diagnostics


def main() -> int:
    global TIME_SIGNATURE_CHANGES
    parser = argparse.ArgumentParser(
        description="PDF TAB의 기둥/빔/쉼표/점음표에서 음표 onset과 duration을 추정합니다."
    )
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF)
    parser.add_argument("--map-json", type=Path, default=DEFAULT_MAP_JSON)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--bpm", type=float, default=DEFAULT_BPM)
    parser.add_argument(
        "--meter-changes", type=parse_meter_changes,
        default=dict(TIME_SIGNATURE_CHANGES),
        help="마디별 4분음표 박 수 변경. 예: 1:4,17:3,33:4",
    )
    args = parser.parse_args()

    TIME_SIGNATURE_CHANGES = args.meter_changes

    pdf_path = args.pdf.expanduser().resolve()
    map_path = args.map_json.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    print("=" * 68)
    print("BassSync - TAB 음표 타이밍 추출 시작")
    print("=" * 68)
    print(f"PDF       : {pdf_path}")
    print(f"TAB 매핑  : {map_path}")
    print(f"BPM       : {args.bpm:g}")
    print(f"출력 폴더 : {output_dir}")

    map_data = read_json(map_path)
    if not isinstance(map_data.get("measures"), list) or not isinstance(map_data.get("system_mappings"), list):
        raise ValueError("tab_measure_map.json에 measures/system_mappings 배열이 없습니다.")

    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF 파일을 찾을 수 없습니다: {pdf_path}")

    system_mappings = map_data["system_mappings"]
    systems_by_page: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for system in system_mappings:
        systems_by_page[int(system["page_no"])].append(system)
    for page_systems in systems_by_page.values():
        page_systems.sort(key=lambda s: float(s["tab_top_y"]))

    classified_events: list[dict[str, Any]] = []
    rests_by_measure_pass: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    events_by_measure_pass: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    system_debug: list[dict[str, Any]] = []
    all_tie_links: list[dict[str, Any]] = []

    with pymupdf.open(pdf_path) as pdf:
        if len(pdf) != int(map_data.get("page_count", len(pdf))):
            raise ValueError("PDF 페이지 수와 TAB 매핑 JSON의 페이지 수가 다릅니다.")
        chars_by_page = {
            page_no: get_character_records(pdf[page_no - 1])
            for page_no in range(1, len(pdf) + 1)
        }

        for page_no in sorted(systems_by_page):
            page_systems = systems_by_page[page_no]
            for idx, system in enumerate(page_systems):
                prev_bottom = float(page_systems[idx - 1]["tab_bottom_y"]) if idx > 0 else None
                next_top = float(page_systems[idx + 1]["tab_top_y"]) if idx + 1 < len(page_systems) else None
                pass_no = int(system.get("pass_no", 1))

                cls, rest_map, event_map, vectors, tie_links = extract_system_timing(
                    pdf,
                    system,
                    map_data,
                    chars_by_page,
                    prev_tab_bottom=prev_bottom,
                    next_tab_top=next_top,
                )
                classified_events.extend(cls)
                all_tie_links.extend(tie_links)
                for measure_no, events in event_map.items():
                    events_by_measure_pass[(measure_no, pass_no)].extend(events)
                for measure_no, rests in rest_map.items():
                    rests_by_measure_pass[(measure_no, pass_no)].extend(rests)
                system_debug.append({
                    "page_no": system["page_no"],
                    "tab_global_system_index": system["tab_global_system_index"],
                    "score_system_no": system["score_system_no"],
                    "pass_no": pass_no,
                    "start_measure": system["start_measure"],
                    "measure_count": system["measure_count"],
                    "stem_vector_count": len(vectors["stems"]),
                    "typical_stem_length": round(float(vectors.get("typical_stem_length", 0.0)), 2),
                    "beam_polygon_count": len(vectors["beams"]),
                    "flag_glyph_count": len(vectors["flags"]),
                    "dot_glyph_count": len(vectors.get("dots", [])),
                    "rest_glyph_count": len(vectors["rests"]),
                    "tie_curve_count": len(vectors.get("ties", [])),
                    "tie_link_count": len(tie_links),
                })

    timing_json, note_rows, rest_rows, diagnostics, alt_pass_diagnostics = build_timing(
        map_data,
        system_mappings,
        classified_events,
        rests_by_measure_pass,
        events_by_measure_pass,
        map_data.get("technique_links", []),
        all_tie_links,
        float(args.bpm),
    )
    timing_json["source_pdf"] = pdf_path.name
    timing_json["source_pdf_sha256"] = str(map_data.get("pdf_sha256", "")).lower() or None
    timing_json["source_map_json"] = map_path.name
    timing_json["system_detection"] = system_debug
    timing_json["tie_links"] = all_tie_links

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "tab_timing.json"
    note_csv_path = output_dir / "tab_timing.csv"
    rest_csv_path = output_dir / "tab_rest_timing.csv"
    diag_path = output_dir / "rhythm_diagnostics.csv"

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(timing_json, f, ensure_ascii=False, indent=2)

    note_fields = [
        "measure_no", "pass_no", "page_no", "score_system_no", "tab_global_system_index",
        "event_id", "slot_index_in_measure", "rhythmic_slot_id", "slot_type", "position_in_measure", "string_name", "fret",
        "x_center", "y_center", "rhythm_type", "beam_count", "has_stem", "has_flag", "has_dot",
        "onset_beat_in_measure", "slot_onset_beat_in_measure", "absolute_onset_beat", "slot_absolute_onset_beat", "measure_start_beat",
        "event_onset_seconds", "slot_onset_seconds", "onset_seconds", "duration_beats", "slot_duration_beats", "duration_seconds", "slot_duration_seconds",
        "measure_duration_beats", "within_measure_bounds", "event_role", "attack_onset_is_exact", "duration_is_exact",
        "tie_chain_id", "tie_chain_event_ids", "tie_chain_start_event_id", "sustain_start_seconds", "sustain_end_seconds", "tempo_bpm",
        "technique_in", "technique_out", "technique_links", "duration_source", "duration_confidence", "mapping_method",
    ]
    for row in note_rows:
        if not isinstance(row.get("technique_links"), str):
            row["technique_links"] = json.dumps(row["technique_links"], ensure_ascii=False)
    write_csv(note_csv_path, note_rows, note_fields)

    rest_fields = [
        "measure_no", "pass_no", "page_no", "score_system_no", "glyph", "rhythm_type",
        "x_center", "onset_beat_in_measure", "absolute_onset_beat", "duration_beats",
        "onset_seconds", "duration_seconds",
    ]
    write_csv(rest_csv_path, rest_rows, rest_fields)

    diag_fields = [
        "measure_no", "pass_no", "page_no", "score_system_no", "has_tab_staff", "time_signature_beats",
        "raw_rhythm_sum_beats", "effective_measure_duration_beats", "duration_source",
        "difference_from_time_signature", "rhythm_overflow_beats", "rhythm_underflow_beats",
        "out_of_bounds_note_count", "timing_status", "event_count", "attack_event_count",
        "tie_continuation_event_count", "hammer_on_shared_slot_count", "rest_count", "rhythmic_slot_count",
    ]
    all_diag_rows = sorted(
        diagnostics + alt_pass_diagnostics,
        key=lambda d: (int(d["measure_no"]), int(d.get("pass_no", 1))),
    )
    write_csv(diag_path, all_diag_rows, diag_fields)

    mismatch = [
        d for d in all_diag_rows
        if d["has_tab_staff"]
        and abs(float(d["difference_from_time_signature"])) > 0.01
    ]
    no_tab_count = sum(1 for d in diagnostics if not d["has_tab_staff"])
    no_timing_count = sum(
        1 for d in diagnostics
        if d["has_tab_staff"] and d["timing_status"] == "tab_staff_without_timing_events"
    )
    other_issues = [
        d for d in all_diag_rows
        if d["timing_status"] not in {
            "ok", "no_tab_staff", "rhythm_sum_differs_from_time_signature"
        }
    ]

    print("\n" + "=" * 68)
    print("타이밍 추출 결과")
    print("=" * 68)
    if timing_json["alt_pass_fret_event_count"] > 0:
        print(
            f"프렛 이벤트 : {len(note_rows)} "
            f"(기본 {timing_json['primary_fret_event_count']} / "
            f"다중 회차 {timing_json['alt_pass_fret_event_count']})"
        )
        print(
            f"다중 회차(<2x> 등) 대안 마디: {timing_json['alt_pass_measure_count']}개 "
            f"→ {timing_json['alt_pass_measures']}"
        )
    else:
        print(f"프렛 이벤트 : {len(note_rows)}")
    print(f"쉼표 이벤트 : {len(rest_rows)}")
    print(f"해머온 연결 : {timing_json['technique_link_count']}")
    print(f"전체 마디   : {timing_json['measure_count']}")
    print(f"전체 추정 박: {timing_json['total_estimated_beats']:.3f} beats")
    print(f"전체 추정 길이: {timing_json['total_estimated_seconds']:.3f} seconds")
    out_of_bounds_total = sum(int(d["out_of_bounds_note_count"]) for d in all_diag_rows)
    print(f"TAB 오선이 없는 마디: {no_tab_count}")
    print(f"TAB은 있지만 타이밍 이벤트가 없는 마디: {no_timing_count}")
    print(f"박자표와 리듬 합계가 다른 마디: {len(mismatch)}")
    print(f"추가 확인이 필요한 마디: {len(other_issues)}")
    print(f"마디 박자 범위를 벗어난 음표 이벤트: {out_of_bounds_total}")

    for d in mismatch:
        pass_tag = f" ({d['pass_no']}회차)" if int(d.get("pass_no", 1)) > 1 else ""
        print(
            f"  {d['measure_no']:>2}마디{pass_tag} | 표기 박자 {d['time_signature_beats']:g} | "
            f"리듬 합계 {d['raw_rhythm_sum_beats']:g} | "
            f"차이 {d['difference_from_time_signature']:+g}"
        )

    for d in other_issues:
        pass_tag = f" ({d['pass_no']}회차)" if int(d.get("pass_no", 1)) > 1 else ""
        print(
            f"  {d['measure_no']:>2}마디{pass_tag} | 추가 확인: {d['timing_status']} | "
            f"TAB 이벤트 {d['event_count']}개 | 쉼표 {d['rest_count']}개"
        )

    print("\n[저장 파일]")
    print(f"JSON : {json_path}")
    print(f"음표 CSV : {note_csv_path}")
    print(f"쉼표 CSV : {rest_csv_path}")
    print(f"진단 CSV : {diag_path}")
    print(f"타이 연결 검출 : {timing_json.get('tie_link_count', 0)}개")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"\n오류: {type(exc).__name__}: {exc}")
        raise