"""BassSync - PDF bass TAB fret-number and technique extractor.

This version extracts individual fret events, preserves genuine multi-digit
frets such as 10, and recognizes visible H annotations as hammer-on links.
It does not infer note duration, rhythmic value, or full MusicXML semantics.

Outputs (under D:\\Bass\\tab_extraction by default):
    tab_extraction.json
    tab_extraction.csv
    tab_preview_page_*.png
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from statistics import mean
from typing import Any

import pymupdf


# ============================================================
# Configuration
# ============================================================
PROJECT_ROOT = Path(__file__).resolve().parent.parent

PDF_PATH = PROJECT_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
OUTPUT_DIR = PROJECT_ROOT / "tab_extraction"

# TAB fret digits in this PDF use a Verdana-family font.
TAB_FONT_KEYWORDS = ("verdana",)

# H (hammer-on) labels in the provided PDF are Times New Roman text.
TECHNIQUE_FONT_KEYWORDS = ("timesnewroman", "times new roman")
RECOGNIZED_TECHNIQUES = {"H": "hammer_on"}

# TAB staff geometry (PDF points).
EXPECTED_TAB_LINE_GAP = 6.24
TAB_LINE_GAP_TOLERANCE = 0.45
HORIZONTAL_LINE_MIN_LENGTH = 100.0
HORIZONTAL_LINE_Y_TOLERANCE = 0.25
TAB_LINE_MATCH_TOLERANCE = 2.0

# Important distinction:
# True multi-digit fret digits (e.g. "10") are virtually touching in this PDF.
# Separate H-linked notes (e.g. 2 -> 4) have a visible gap between glyphs.
# Keep this threshold tight so 2 and 4 are NOT collapsed into fret 24.
MULTI_DIGIT_MAX_GAP = 0.45
MULTI_DIGIT_MIN_GAP = -0.25
MULTI_DIGIT_MAX_LENGTH = 2
MULTI_DIGIT_Y_TOLERANCE = 1.25

# H annotation is placed above its two connected fret events.
HAMMER_ON_STAFF_TOP_MIN_OFFSET = 2.0
HAMMER_ON_STAFF_TOP_MAX_OFFSET = 38.0
HAMMER_ON_PAIR_MAX_X_DISTANCE = 16.0
HAMMER_ON_MIDPOINT_TOLERANCE = 3.5

# Bass TAB line order from top to bottom.
STRING_NAMES_TOP_TO_BOTTOM = ["G", "D", "A", "E"]

PREVIEW_SCALE = 2.0
DRAW_PREVIEW_BOXES = True
DRAW_TECHNIQUE_BOXES = True


# ============================================================
# Helpers
# ============================================================


def point_xy(point: Any) -> tuple[float, float]:
    if hasattr(point, "x") and hasattr(point, "y"):
        return float(point.x), float(point.y)
    return float(point[0]), float(point[1])


def rect_dict(rect: Any) -> dict[str, float]:
    rect_obj = pymupdf.Rect(rect)
    return {
        "x0": round(float(rect_obj.x0), 3),
        "y0": round(float(rect_obj.y0), 3),
        "x1": round(float(rect_obj.x1), 3),
        "y1": round(float(rect_obj.y1), 3),
        "width": round(float(rect_obj.width), 3),
        "height": round(float(rect_obj.height), 3),
    }


def is_target_font(font_name: str) -> bool:
    font = (font_name or "").lower()
    return any(keyword in font for keyword in TAB_FONT_KEYWORDS)


def is_technique_font(font_name: str) -> bool:
    font = (font_name or "").lower()
    return any(keyword in font for keyword in TECHNIQUE_FONT_KEYWORDS)


def is_digit_character(value: str) -> bool:
    return len(value) == 1 and value in "0123456789"


def glyph_from_char(char_value: str, font_name: str, font_size: float,
                    bbox_value: Any) -> dict[str, Any]:
    bbox = pymupdf.Rect(bbox_value)
    return {
        "char": char_value,
        "font": font_name,
        "font_size": round(float(font_size), 3),
        "bbox": rect_dict(bbox),
        "x0": float(bbox.x0),
        "y0": float(bbox.y0),
        "x1": float(bbox.x1),
        "y1": float(bbox.y1),
        "x_center": (float(bbox.x0) + float(bbox.x1)) / 2.0,
        "y_center": (float(bbox.y0) + float(bbox.y1)) / 2.0,
    }


# ============================================================
# 1. Detect four-line TAB staves from vector graphics
# ============================================================


def extract_horizontal_vector_lines(page: pymupdf.Page) -> list[dict[str, float]]:
    raw_lines: list[dict[str, float]] = []

    for drawing in page.get_drawings():
        for item in drawing.get("items", []):
            if not item or item[0] != "l":
                continue

            try:
                x1, y1 = point_xy(item[1])
                x2, y2 = point_xy(item[2])
            except (TypeError, ValueError, IndexError):
                continue

            if abs(y1 - y2) > HORIZONTAL_LINE_Y_TOLERANCE:
                continue

            x0 = min(x1, x2)
            x_end = max(x1, x2)
            length = x_end - x0
            if length < HORIZONTAL_LINE_MIN_LENGTH:
                continue

            raw_lines.append({
                "y": (y1 + y2) / 2.0,
                "x0": x0,
                "x1": x_end,
                "length": length,
            })

    raw_lines.sort(key=lambda line: line["y"])

    # Merge duplicate segments representing the same horizontal staff line.
    merged: list[dict[str, float]] = []
    for line in raw_lines:
        match = None
        for existing in reversed(merged[-5:]):
            if abs(existing["y"] - line["y"]) <= HORIZONTAL_LINE_Y_TOLERANCE:
                match = existing
                break

        if match is None:
            merged.append(dict(line))
        else:
            match["y"] = (match["y"] + line["y"]) / 2.0
            match["x0"] = min(match["x0"], line["x0"])
            match["x1"] = max(match["x1"], line["x1"])
            match["length"] = match["x1"] - match["x0"]

    return sorted(merged, key=lambda line: line["y"])


def detect_tab_staves(page: pymupdf.Page) -> list[dict[str, Any]]:
    lines = extract_horizontal_vector_lines(page)
    staves: list[dict[str, Any]] = []

    index = 0
    while index <= len(lines) - 4:
        group = lines[index:index + 4]
        gaps = [group[i + 1]["y"] - group[i]["y"] for i in range(3)]

        spacing_matches = all(
            abs(gap - EXPECTED_TAB_LINE_GAP) <= TAB_LINE_GAP_TOLERANCE
            for gap in gaps
        )

        x0_values = [line["x0"] for line in group]
        x1_values = [line["x1"] for line in group]
        x0_spread = max(x0_values) - min(x0_values)
        x1_spread = max(x1_values) - min(x1_values)
        overlap_width = min(x1_values) - max(x0_values)
        x_alignment_matches = x0_spread <= 12.0 and x1_spread <= 12.0

        if (
            spacing_matches
            and x_alignment_matches
            and overlap_width >= HORIZONTAL_LINE_MIN_LENGTH
        ):
            staves.append({
                "line_y_positions": [round(line["y"], 3) for line in group],
                "x0": round(min(x0_values), 3),
                "x1": round(max(x1_values), 3),
                "top_y": round(group[0]["y"], 3),
                "bottom_y": round(group[-1]["y"], 3),
                "average_line_gap": round(mean(gaps), 3),
            })
            index += 4
        else:
            index += 1

    for staff_index, staff in enumerate(staves, start=1):
        staff["system_index_on_page"] = staff_index

    return staves


# ============================================================
# 2. Extract character-level fret digits and H annotations
# ============================================================


def extract_tab_digit_glyphs(page: pymupdf.Page) -> list[dict[str, Any]]:
    raw = page.get_text("rawdict")
    glyphs: list[dict[str, Any]] = []

    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font_name = span.get("font", "")
                if not is_target_font(font_name):
                    continue
                font_size = float(span.get("size", 0.0))

                for char_info in span.get("chars", []):
                    char_value = char_info.get("c", "")
                    if is_digit_character(char_value):
                        glyphs.append(glyph_from_char(
                            char_value, font_name, font_size, char_info["bbox"]
                        ))

    return glyphs


def extract_technique_markers(page: pymupdf.Page) -> list[dict[str, Any]]:
    """Extract explicit H labels; other techniques are intentionally not guessed."""
    raw = page.get_text("rawdict")
    markers: list[dict[str, Any]] = []

    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font_name = span.get("font", "")
                if not is_technique_font(font_name):
                    continue

                font_size = float(span.get("size", 0.0))
                for char_info in span.get("chars", []):
                    char_value = char_info.get("c", "").strip()
                    if char_value not in RECOGNIZED_TECHNIQUES:
                        continue

                    marker = glyph_from_char(
                        char_value, font_name, font_size, char_info["bbox"]
                    )
                    marker["notation"] = char_value
                    marker["technique"] = RECOGNIZED_TECHNIQUES[char_value]
                    markers.append(marker)

    return markers


# ============================================================
# 3. Map digits to the four TAB strings
# ============================================================


def assign_glyphs_to_staff(
    glyphs: list[dict[str, Any]],
    staff: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    assigned: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    line_positions = staff["line_y_positions"]

    for glyph in glyphs:
        distances = [abs(glyph["y_center"] - y) for y in line_positions]
        closest_index = min(range(4), key=lambda i: distances[i])
        distance = distances[closest_index]

        if distance > TAB_LINE_MATCH_TOLERANCE:
            unmatched.append(glyph)
            continue

        assigned.append({
            **glyph,
            "string_index": closest_index + 1,
            "string_name": STRING_NAMES_TOP_TO_BOTTOM[closest_index],
            "distance_to_tab_line": round(distance, 3),
        })

    return assigned, unmatched


# ============================================================
# 4. Combine ONLY actual multi-digit fret values
# ============================================================


def combine_adjacent_digits(glyphs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Combine touching glyphs (e.g. 1+0 -> 10), not separate H-linked notes."""
    if not glyphs:
        return []

    ordered = sorted(glyphs, key=lambda glyph: (glyph["string_index"], glyph["x0"]))
    tokens: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []

    def emit(group: list[dict[str, Any]]) -> None:
        if not group:
            return

        x0 = min(glyph["x0"] for glyph in group)
        y0 = min(glyph["y0"] for glyph in group)
        x1 = max(glyph["x1"] for glyph in group)
        y1 = max(glyph["y1"] for glyph in group)
        characters = [glyph["char"] for glyph in group]
        first = group[0]

        tokens.append({
            "fret": "".join(characters),
            "string_index": first["string_index"],
            "string_name": first["string_name"],
            "x_center": round((x0 + x1) / 2.0, 3),
            "y_center": round((y0 + y1) / 2.0, 3),
            "bbox": rect_dict((x0, y0, x1, y1)),
            "char_count": len(group),
            "token_kind": "multi_digit_fret" if len(group) > 1 else "single_fret",
            "characters": [
                {
                    "char": glyph["char"],
                    "font": glyph["font"],
                    "font_size": glyph["font_size"],
                    "bbox": glyph["bbox"],
                }
                for glyph in group
            ],
        })

    for glyph in ordered:
        if not current:
            current = [glyph]
            continue

        previous = current[-1]
        same_string = glyph["string_index"] == previous["string_index"]
        gap = glyph["x0"] - previous["x1"]
        same_vertical_position = (
            abs(glyph["y_center"] - previous["y_center"])
            <= MULTI_DIGIT_Y_TOLERANCE
        )

        can_merge = (
            same_string
            and same_vertical_position
            and MULTI_DIGIT_MIN_GAP <= gap <= MULTI_DIGIT_MAX_GAP
            and len(current) < MULTI_DIGIT_MAX_LENGTH
        )

        if can_merge:
            current.append(glyph)
        else:
            emit(current)
            current = [glyph]

    emit(current)
    tokens.sort(key=lambda token: (token["x_center"], token["string_index"]))
    return tokens


# ============================================================
# 5. Attach H annotations to two adjacent fret events
# ============================================================


def markers_for_staff(
    markers: list[dict[str, Any]], staff: dict[str, Any]
) -> list[dict[str, Any]]:
    """H labels sit above the TAB staff; use their vertical offset to select a system."""
    selected = []
    for marker in markers:
        offset = staff["top_y"] - marker["y_center"]
        if (
            HAMMER_ON_STAFF_TOP_MIN_OFFSET
            <= offset
            <= HAMMER_ON_STAFF_TOP_MAX_OFFSET
            and staff["x0"] - 5.0 <= marker["x_center"] <= staff["x1"] + 5.0
        ):
            selected.append({**marker, "staff_top_offset": round(offset, 3)})
    return selected


def link_hammer_on_markers(
    tokens: list[dict[str, Any]],
    markers: list[dict[str, Any]],
    page_number: int,
    system_index: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Link an H marker to the adjacent same-string notes it sits between."""
    ordered_tokens = sorted(tokens, key=lambda token: (token["x_center"], token["string_index"]))

    for index, token in enumerate(ordered_tokens, start=1):
        token["event_id"] = f"p{page_number}_s{system_index}_n{index:03d}"
        token["technique_in"] = None
        token["technique_out"] = None

    by_string: dict[int, list[dict[str, Any]]] = {}
    for token in ordered_tokens:
        by_string.setdefault(token["string_index"], []).append(token)
    for string_tokens in by_string.values():
        string_tokens.sort(key=lambda token: token["x_center"])

    links: list[dict[str, Any]] = []
    unmatched_markers: list[dict[str, Any]] = []
    used_pairs: set[tuple[str, str]] = set()

    for marker_index, marker in enumerate(markers, start=1):
        candidates: list[tuple[float, dict[str, Any], dict[str, Any]]] = []

        for string_tokens in by_string.values():
            for left, right in zip(string_tokens, string_tokens[1:]):
                distance = right["x_center"] - left["x_center"]
                if distance <= 0 or distance > HAMMER_ON_PAIR_MAX_X_DISTANCE:
                    continue

                midpoint = (left["x_center"] + right["x_center"]) / 2.0
                midpoint_error = abs(marker["x_center"] - midpoint)

                # H is printed over the connection between two fret positions.
                if midpoint_error <= HAMMER_ON_MIDPOINT_TOLERANCE:
                    pair_key = (left["event_id"], right["event_id"])
                    if pair_key not in used_pairs:
                        candidates.append((midpoint_error, left, right))

        if not candidates:
            unmatched_markers.append({
                "notation": marker["notation"],
                "technique": marker["technique"],
                "bbox": marker["bbox"],
                "x_center": round(marker["x_center"], 3),
                "y_center": round(marker["y_center"], 3),
                "reason": "no_adjacent_same_string_pair_found_near_marker",
            })
            continue

        candidates.sort(key=lambda item: item[0])
        midpoint_error, left, right = candidates[0]
        pair_key = (left["event_id"], right["event_id"])
        used_pairs.add(pair_key)

        left["technique_out"] = marker["technique"]
        right["technique_in"] = marker["technique"]

        links.append({
            "link_id": f"p{page_number}_s{system_index}_h{marker_index:02d}",
            "notation": marker["notation"],
            "technique": marker["technique"],
            "string_index": left["string_index"],
            "string_name": left["string_name"],
            "from_event_id": left["event_id"],
            "to_event_id": right["event_id"],
            "from_fret": left["fret"],
            "to_fret": right["fret"],
            "from_x": left["x_center"],
            "to_x": right["x_center"],
            "marker_x": round(marker["x_center"], 3),
            "marker_y": round(marker["y_center"], 3),
            "marker_bbox": marker["bbox"],
            "midpoint_error": round(midpoint_error, 3),
        })

    return links, unmatched_markers


# ============================================================
# 6. Analyze one PDF page
# ============================================================


def analyze_page(
    page: pymupdf.Page,
    page_number: int,
    global_system_start: int,
) -> tuple[dict[str, Any], int]:
    staves = detect_tab_staves(page)
    digit_glyphs = extract_tab_digit_glyphs(page)
    technique_markers = extract_technique_markers(page)

    page_systems: list[dict[str, Any]] = []

    for staff in staves:
        assigned, _ = assign_glyphs_to_staff(digit_glyphs, staff)
        tokens = combine_adjacent_digits(assigned)

        system_index = staff["system_index_on_page"]
        global_system_index = global_system_start + system_index - 1

        for token in tokens:
            token["page"] = page_number
            token["system_index_on_page"] = system_index
            token["global_system_index"] = global_system_index

        system_markers = markers_for_staff(technique_markers, staff)
        technique_links, unmatched_markers = link_hammer_on_markers(
            tokens, system_markers, page_number, system_index
        )

        page_systems.append({
            "page": page_number,
            "system_index_on_page": system_index,
            "global_system_index": global_system_index,
            "staff": staff,
            "fret_count": len(tokens),
            "frets": tokens,
            "technique_marker_count": len(system_markers),
            "technique_links": technique_links,
            "unmatched_technique_markers": unmatched_markers,
        })

    # Keep target-font digits that were not assigned to a detected TAB staff as diagnostics.
    unmatched_glyphs = []
    for glyph in digit_glyphs:
        matched = False
        for staff in staves:
            _, unmatched = assign_glyphs_to_staff([glyph], staff)
            if not unmatched:
                matched = True
                break
        if not matched:
            unmatched_glyphs.append({
                "char": glyph["char"],
                "font": glyph["font"],
                "bbox": glyph["bbox"],
            })

    all_frets = [token for system in page_systems for token in system["frets"]]
    all_links = [link for system in page_systems for link in system["technique_links"]]
    all_unmatched_markers = [
        marker for system in page_systems
        for marker in system["unmatched_technique_markers"]
    ]

    result = {
        "page": page_number,
        "page_size": {
            "width": round(float(page.rect.width), 3),
            "height": round(float(page.rect.height), 3),
        },
        "detected_tab_system_count": len(page_systems),
        "digit_glyph_count_in_target_font": len(digit_glyphs),
        "extracted_fret_token_count": len(all_frets),
        "recognized_technique_marker_count": len(technique_markers),
        "linked_technique_count": len(all_links),
        "unmatched_technique_marker_count": len(all_unmatched_markers),
        "unmatched_target_font_digits": unmatched_glyphs,
        "systems": page_systems,
    }

    return result, len(page_systems)


# ============================================================
# 7. Export JSON and CSV
# ============================================================


def export_csv(report: dict[str, Any], output_path: Path) -> None:
    columns = [
        "event_id",
        "page",
        "system_index_on_page",
        "global_system_index",
        "string_index",
        "string_name",
        "fret",
        "token_kind",
        "x_center",
        "y_center",
        "bbox_x0",
        "bbox_y0",
        "bbox_x1",
        "bbox_y1",
        "char_count",
        "technique_in",
        "technique_out",
    ]

    with output_path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()

        for page in report["pages"]:
            for system in page["systems"]:
                for fret in system["frets"]:
                    bbox = fret["bbox"]
                    writer.writerow({
                        "event_id": fret["event_id"],
                        "page": page["page"],
                        "system_index_on_page": system["system_index_on_page"],
                        "global_system_index": system["global_system_index"],
                        "string_index": fret["string_index"],
                        "string_name": fret["string_name"],
                        "fret": fret["fret"],
                        "token_kind": fret["token_kind"],
                        "x_center": fret["x_center"],
                        "y_center": fret["y_center"],
                        "bbox_x0": bbox["x0"],
                        "bbox_y0": bbox["y0"],
                        "bbox_x1": bbox["x1"],
                        "bbox_y1": bbox["y1"],
                        "char_count": fret["char_count"],
                        "technique_in": fret["technique_in"] or "",
                        "technique_out": fret["technique_out"] or "",
                    })


def save_page_preview(
    page: pymupdf.Page,
    page_result: dict[str, Any],
    output_path: Path,
) -> None:
    """Render digit boxes in red and recognized H annotations in green."""
    if DRAW_PREVIEW_BOXES:
        for system in page_result["systems"]:
            for fret in system["frets"]:
                box = fret["bbox"]
                rect = pymupdf.Rect(
                    box["x0"], box["y0"], box["x1"], box["y1"]
                )
                page.draw_rect(rect, color=(1, 0, 0), width=0.8, overlay=True)

            if DRAW_TECHNIQUE_BOXES:
                for link in system["technique_links"]:
                    box = link["marker_bbox"]
                    rect = pymupdf.Rect(
                        box["x0"], box["y0"], box["x1"], box["y1"]
                    )
                    page.draw_rect(rect, color=(0, 0.65, 0), width=1.0, overlay=True)

    pixmap = page.get_pixmap(
        matrix=pymupdf.Matrix(PREVIEW_SCALE, PREVIEW_SCALE),
        alpha=False,
        annots=True,
    )
    pixmap.save(str(output_path))


# ============================================================
# 8. Main
# ============================================================


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PDF 악보에서 TAB 프렛 숫자와 주법 표시를 추출합니다."
    )
    parser.add_argument("--pdf", type=Path, default=PDF_PATH, help="분석할 PDF 경로")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR, help="결과 저장 폴더")
    args = parser.parse_args()

    pdf_path = args.pdf.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    if not pdf_path.is_file():
        print(f"PDF 파일을 찾을 수 없습니다: {pdf_path}")
        return 1

    output_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 68)
    print("BassSync - TAB 숫자 및 주법 추출 시작")
    print("=" * 68)
    print(f"PDF: {pdf_path}")
    print(f"출력 폴더: {output_dir}")

    try:
        document = pymupdf.open(str(pdf_path))
    except Exception as error:
        print("PDF를 열지 못했습니다.")
        print(f"{type(error).__name__}: {error}")
        return 1

    report: dict[str, Any] = {
        "source_pdf": pdf_path.name,
        "page_count": len(document),
        "extraction_method": {
            "vector_staff_detection": "4 horizontal vector lines, approximately 6.24 pt apart",
            "text_extraction": "PyMuPDF page.get_text('rawdict') character glyphs",
            "target_fret_font_keywords": list(TAB_FONT_KEYWORDS),
            "target_technique_font_keywords": list(TECHNIQUE_FONT_KEYWORDS),
            "string_order_top_to_bottom": STRING_NAMES_TOP_TO_BOTTOM,
            "multi_digit_rule": (
                f"Merge adjacent digit glyphs only when their horizontal gap is "
                f"between {MULTI_DIGIT_MIN_GAP} and {MULTI_DIGIT_MAX_GAP} pt. "
                "This keeps separate H-linked fret events distinct."
            ),
            "recognized_techniques": RECOGNIZED_TECHNIQUES,
            "technique_link_rule": (
                "An H label is linked to the nearest adjacent pair of fret events "
                "on the same string when the label is close to the pair midpoint."
            ),
        },
        "pages": [],
    }

    global_system_start = 1

    try:
        for page_index in range(len(document)):
            page = document[page_index]
            page_number = page_index + 1

            page_result, system_count = analyze_page(
                page, page_number, global_system_start
            )
            report["pages"].append(page_result)

            print("\n" + "-" * 68)
            print(f"페이지 {page_number}")
            print(f"검출된 TAB 시스템: {page_result['detected_tab_system_count']}개")
            print(f"추출된 프렛 이벤트: {page_result['extracted_fret_token_count']}개")
            print(f"인식한 H 표시: {page_result['recognized_technique_marker_count']}개")
            print(f"연결한 해머온: {page_result['linked_technique_count']}개")
            print(
                "연결하지 못한 H 표시: "
                f"{page_result['unmatched_technique_marker_count']}개"
            )

            for system in page_result["systems"]:
                staff = system["staff"]
                frets = system["frets"]
                preview = " ".join(
                    f"{f['fret']}({f['string_name']})" for f in frets[:18]
                )
                if len(frets) > 18:
                    preview += " ..."

                print(
                    f"  시스템 {system['system_index_on_page']:02d} "
                    f"(전체 {system['global_system_index']:02d}) | "
                    f"TAB Y={staff['top_y']:.2f}~{staff['bottom_y']:.2f} | "
                    f"프렛 {len(frets)}개 | H 연결 {len(system['technique_links'])}개"
                )
                if preview:
                    print(f"    {preview}")

                for link in system["technique_links"]:
                    print(
                        "    HAMMER-ON: "
                        f"{link['from_fret']} -> {link['to_fret']} "
                        f"({link['string_name']} string, "
                        f"x={link['from_x']:.2f}->{link['to_x']:.2f})"
                    )

                for marker in system["unmatched_technique_markers"]:
                    print(
                        "    H 미연결: "
                        f"x={marker['x_center']:.2f}, y={marker['y_center']:.2f}"
                    )

            preview_path = output_dir / f"tab_preview_page_{page_number}.png"
            save_page_preview(page, page_result, preview_path)
            print(f"미리보기 저장: {preview_path}")

            global_system_start += system_count

        json_path = output_dir / "tab_extraction.json"
        csv_path = output_dir / "tab_extraction.csv"

        with json_path.open("w", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)

        export_csv(report, csv_path)

        total_systems = sum(
            page["detected_tab_system_count"] for page in report["pages"]
        )
        total_frets = sum(
            page["extracted_fret_token_count"] for page in report["pages"]
        )
        total_h_markers = sum(
            page["recognized_technique_marker_count"] for page in report["pages"]
        )
        total_links = sum(
            page["linked_technique_count"] for page in report["pages"]
        )
        total_unmatched_h = sum(
            page["unmatched_technique_marker_count"] for page in report["pages"]
        )

        print("\n" + "=" * 68)
        print("TAB 숫자 및 주법 추출 완료")
        print("=" * 68)
        print(f"전체 페이지: {len(document)}")
        print(f"검출된 TAB 시스템: {total_systems}")
        print(f"추출된 프렛 이벤트: {total_frets}")
        print(f"인식한 H 표시: {total_h_markers}")
        print(f"해머온 연결: {total_links}")
        print(f"미연결 H 표시: {total_unmatched_h}")
        print(f"JSON: {json_path}")
        print(f"CSV: {csv_path}")
        print("각 페이지의 tab_preview_page_*.png도 확인해 주세요.")

    except Exception as error:
        print("\n분석 중 오류가 발생했습니다.")
        print(f"오류 종류: {type(error).__name__}")
        print(f"오류 내용: {error}")
        return 1
    finally:
        document.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
