from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pymupdf


"""BassSync - 악보의 반복 기호와 엔딩을 분석해 실제 연주 순서를 생성합니다.

현재 구현 범위
--------------
- 단일 반복 구간 1개 (시스템 시작/끝뿐 아니라 시스템 중간 마디선 포함)
- 반복 시작/종료 기호 (Maestro 세로 점 쌍 + 인접 굵은 세로 반복선 벡터)
- 1번 엔딩 / 2번 엔딩 (볼타 괄호 벡터 + 독립 숫자 토큰)
- 반복을 반영한 마디 방문 순서
- 마디별 박자 및 누적 beat/second 계산

이 파일은 score_layout_detector.py가 만든 basssync.db를 읽기 전용으로 사용합니다.
TAB/보컬 추출 파일이나 기존 데이터베이스를 수정하지 않습니다.
"""


# ---------------------------------------------------------------------------
# 기본 경로 및 박자표 기본값
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PDF = PROJECT_ROOT / "scores" / "sample_score.pdf"
from paths import DB_PATH as DEFAULT_DB
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "score_structure"

DEFAULT_METER_CHANGES = {1: 4.0}
DEFAULT_METER_BEATS = 4.0

# PDF 좌표 단위(pt)
DOT_X_TOLERANCE = 0.9
DOT_PAIR_MIN_DY = 2.0
DOT_PAIR_MAX_DY = 8.0
THICK_BAR_MIN_WIDTH = 1.0
THICK_BAR_MAX_WIDTH = 6.0
THICK_BAR_MIN_HEIGHT = 10.0
THICK_BAR_MAX_DX_FROM_DOT = 16.0
REPEAT_START_X_MIN = 20.0
REPEAT_START_X_MAX = 85.0
REPEAT_END_X_MAX_GAP = 22.0

VOLTA_BAND_ABOVE_Y = 28.0
VOLTA_BAND_BELOW_Y = 1.0
VOLTA_HORIZ_MIN_WIDTH = 15.0
VOLTA_HORIZ_MAX_HEIGHT = 2.4
VOLTA_HOOK_MIN_HEIGHT = 4.0
VOLTA_HOOK_MAX_HEIGHT = 28.0
VOLTA_HOOK_MAX_WIDTH = 2.4
ENDING_LABEL_X_MIN = 20.0
ENDING_LABEL_X_MAX = 85.0
ENDING_LABEL_Y_ABOVE = 26.0
ENDING_LABEL_Y_BELOW = 4.0


class StructureAnalysisError(RuntimeError):
    """악보 반복/엔딩 구조를 안전하게 분석할 수 없을 때 발생합니다."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def as_float(value: Any, field_name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"숫자로 변환할 수 없는 값입니다: {field_name}={value!r}") from exc


def parse_meter_changes(value: str) -> dict[int, float]:
    """'1:4,55:5,56:4' 형식의 마디별 박자표 변경을 읽습니다."""
    if not value.strip():
        raise argparse.ArgumentTypeError("박자표 변경 문자열이 비어 있습니다.")

    changes: dict[int, float] = {}
    try:
        for token in value.split(","):
            measure_text, beats_text = token.split(":", 1)
            measure_no = int(measure_text.strip())
            beats = float(beats_text.strip())
            if measure_no < 1 or beats <= 0:
                raise ValueError
            changes[measure_no] = beats
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(
            "박자표 변경 형식이 올바르지 않습니다. 예: 1:4,55:5,56:4"
        ) from exc

    return dict(sorted(changes.items()))


def meter_for_measure(measure_no: int, changes: dict[int, float]) -> float:
    meter = DEFAULT_METER_BEATS
    for start_measure, beats in sorted(changes.items()):
        if measure_no >= start_measure:
            meter = float(beats)
        else:
            break
    return meter


# ---------------------------------------------------------------------------
# 기존 DB에서 인쇄 마디와 시스템 좌표 읽기
# ---------------------------------------------------------------------------
def load_layout(pdf_path: Path, db_path: Path):
    if not pdf_path.is_file():
        raise FileNotFoundError(f"원본 PDF를 찾을 수 없습니다: {pdf_path}")
    if not db_path.is_file():
        raise FileNotFoundError(f"레이아웃 DB를 찾을 수 없습니다: {db_path}")

    pdf_hash = sha256_file(pdf_path)
    db_uri = db_path.resolve().as_uri() + "?mode=ro"

    try:
        connection = sqlite3.connect(db_uri, uri=True)
    except sqlite3.Error as exc:
        raise StructureAnalysisError(f"SQLite DB를 열 수 없습니다: {exc}") from exc

    try:
        layout_row = connection.execute(
            "SELECT id, page_count FROM score_layouts WHERE score_hash = ?",
            (pdf_hash,),
        ).fetchone()
        if layout_row is None:
            raise StructureAnalysisError(
                "현재 PDF의 SHA256과 일치하는 레이아웃이 basssync.db에 없습니다.\n"
                "같은 PDF로 score_layout_detector.py를 먼저 실행했는지 확인하세요."
            )

        layout_id, page_count = int(layout_row[0]), int(layout_row[1])
        system_rows = connection.execute(
            """SELECT page_no, system_no, start_measure, measure_count,
                      x0, y0, x1, y1
               FROM score_systems
               WHERE layout_id = ?
               ORDER BY page_no, system_no""",
            (layout_id,),
        ).fetchall()
        measure_rows = connection.execute(
            """SELECT measure_no, page_no, system_no, x0, y0, x1, y1
               FROM score_measures
               WHERE layout_id = ?
               ORDER BY measure_no""",
            (layout_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise StructureAnalysisError(f"레이아웃 DB 조회 실패: {exc}") from exc
    finally:
        connection.close()

    if not system_rows or not measure_rows:
        raise StructureAnalysisError("DB에 악보 시스템 또는 마디 정보가 없습니다.")

    systems: list[dict[str, Any]] = []
    for row in system_rows:
        systems.append({
            "page_no": int(row[0]),
            "system_no": int(row[1]),
            "start_measure": int(row[2]),
            "measure_count": int(row[3]),
            "x0": as_float(row[4], "score_systems.x0"),
            "y0": as_float(row[5], "score_systems.y0"),
            "x1": as_float(row[6], "score_systems.x1"),
            "y1": as_float(row[7], "score_systems.y1"),
        })

    measures: list[dict[str, Any]] = []
    for row in measure_rows:
        measures.append({
            "measure_no": int(row[0]),
            "page_no": int(row[1]),
            "system_no": int(row[2]),
            "x0": as_float(row[3], "score_measures.x0"),
            "y0": as_float(row[4], "score_measures.y0"),
            "x1": as_float(row[5], "score_measures.x1"),
            "y1": as_float(row[6], "score_measures.y1"),
        })

    expected = list(range(1, len(measures) + 1))
    actual = [item["measure_no"] for item in measures]
    if actual != expected:
        raise StructureAnalysisError("DB의 인쇄 마디 번호가 1부터 연속적이지 않습니다.")

    measure_lookup = {item["measure_no"]: item for item in measures}
    system_lookup = {(item["page_no"], item["system_no"]): item for item in systems}

    for measure in measures:
        key = (measure["page_no"], measure["system_no"])
        if key not in system_lookup:
            raise StructureAnalysisError(
                f"{measure['measure_no']}마디의 시스템 정보를 찾을 수 없습니다: {key}"
            )

    return layout_id, page_count, systems, measures, measure_lookup, system_lookup, pdf_hash


# ---------------------------------------------------------------------------
# PDF 문자 및 벡터(굵은 반복선, 볼타 괄호) 추출
# ---------------------------------------------------------------------------
def is_dark_color(color: Any) -> bool:
    if color is None:
        return True
    if isinstance(color, (tuple, list)) and color:
        return max(float(v) for v in color[:3]) < 0.35
    return True


def extract_pdf_characters(document: pymupdf.Document) -> dict[int, list[dict[str, Any]]]:
    """PDF 텍스트를 문자 단위로 읽어 문자, 폰트, bbox를 보존합니다."""
    result: dict[int, list[dict[str, Any]]] = {}

    for page_no, page in enumerate(document, start=1):
        page_chars: list[dict[str, Any]] = []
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
                        page_chars.append({
                            "char": char,
                            "font": font,
                            "x0": x0,
                            "y0": y0,
                            "x1": x1,
                            "y1": y1,
                            "x_center": (x0 + x1) / 2.0,
                            "y_center": (y0 + y1) / 2.0,
                        })
        result[page_no] = page_chars

    return result


def extract_page_vectors(document: pymupdf.Document) -> dict[int, dict[str, list[dict[str, float]]]]:
    """각 페이지의 굵은 세로 반복선과 볼타 괄호용 가로/세로 선분을 추출합니다."""
    result: dict[int, dict[str, list[dict[str, float]]]] = {}

    for page_no, page in enumerate(document, start=1):
        thick_bars: list[dict[str, float]] = []
        horiz_lines: list[dict[str, float]] = []
        vert_hooks: list[dict[str, float]] = []

        for drawing in page.get_drawings():
            d_type = drawing.get("type") or ""
            fill = drawing.get("fill")
            color = drawing.get("color")
            stroke_width = float(drawing.get("width") or 0.0)
            rect = drawing.get("rect")
            items = drawing.get("items") or []

            # 1) 채워진 사각형(굵은 반복선 또는 얇은 직선)
            if "f" in d_type and is_dark_color(fill) and rect is not None:
                rx0, ry0, rx1, ry1 = map(float, (rect.x0, rect.y0, rect.x1, rect.y1))
                rw = rx1 - rx0
                rh = ry1 - ry0
                if THICK_BAR_MIN_WIDTH <= rw <= THICK_BAR_MAX_WIDTH and rh >= THICK_BAR_MIN_HEIGHT:
                    thick_bars.append({
                        "x": (rx0 + rx1) / 2.0,
                        "y0": ry0,
                        "y1": ry1,
                        "width": rw,
                    })
                if rw >= VOLTA_HORIZ_MIN_WIDTH and rh <= VOLTA_HORIZ_MAX_HEIGHT:
                    horiz_lines.append({
                        "x0": rx0,
                        "x1": rx1,
                        "y": (ry0 + ry1) / 2.0,
                    })
                if rw <= VOLTA_HOOK_MAX_WIDTH and VOLTA_HOOK_MIN_HEIGHT <= rh <= VOLTA_HOOK_MAX_HEIGHT:
                    vert_hooks.append({
                        "x": (rx0 + rx1) / 2.0,
                        "y0": ry0,
                        "y1": ry1,
                    })

            # 2) 선분/사각형 stroke (반복선, 볼타 괄호 가로선 및 왼쪽 갈고리)
            if "s" in d_type and is_dark_color(color):
                for item in items:
                    if not item:
                        continue
                    kind = item[0]
                    if kind == "l":
                        p1, p2 = item[1], item[2]
                        x1, y1 = float(p1.x), float(p1.y)
                        x2, y2 = float(p2.x), float(p2.y)
                        dx = abs(x2 - x1)
                        dy = abs(y2 - y1)
                        if dx <= 0.9:
                            vx = (x1 + x2) / 2.0
                            vy0, vy1 = min(y1, y2), max(y1, y2)
                            if stroke_width >= THICK_BAR_MIN_WIDTH and dy >= THICK_BAR_MIN_HEIGHT:
                                thick_bars.append({
                                    "x": vx,
                                    "y0": vy0,
                                    "y1": vy1,
                                    "width": stroke_width,
                                })
                            if VOLTA_HOOK_MIN_HEIGHT <= dy <= VOLTA_HOOK_MAX_HEIGHT:
                                vert_hooks.append({
                                    "x": vx,
                                    "y0": vy0,
                                    "y1": vy1,
                                })
                        elif dy <= 0.9 and dx >= VOLTA_HORIZ_MIN_WIDTH:
                            horiz_lines.append({
                                "x0": min(x1, x2),
                                "x1": max(x1, x2),
                                "y": (y1 + y2) / 2.0,
                            })
                    elif kind == "re":
                        r = item[1]
                        rx0, ry0, rx1, ry1 = map(float, (r.x0, r.y0, r.x1, r.y1))
                        rw, rh = rx1 - rx0, ry1 - ry0
                        if THICK_BAR_MIN_WIDTH <= rw <= THICK_BAR_MAX_WIDTH and rh >= THICK_BAR_MIN_HEIGHT:
                            thick_bars.append({
                                "x": (rx0 + rx1) / 2.0,
                                "y0": ry0,
                                "y1": ry1,
                                "width": rw,
                            })

        result[page_no] = {
            "thick_bars": thick_bars,
            "horiz_lines": horiz_lines,
            "vert_hooks": vert_hooks,
        }

    return result


def cluster_repeat_dots(chars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """동일 X 좌표에 배치된 Maestro 점 글리프를 묶습니다."""
    dots = [
        char for char in chars
        if char["char"] == "." and "maestro" in char["font"].lower()
    ]
    dots.sort(key=lambda item: (item["x_center"], item["y_center"]))

    groups: list[list[dict[str, Any]]] = []
    for dot in dots:
        if not groups or abs(dot["x_center"] - statistics.mean(
            item["x_center"] for item in groups[-1]
        )) > DOT_X_TOLERANCE:
            groups.append([dot])
        else:
            groups[-1].append(dot)

    output: list[dict[str, Any]] = []
    for group in groups:
        ys = sorted(item["y_center"] for item in group)
        pair_deltas = [
            right - left for left, right in zip(ys, ys[1:])
            if DOT_PAIR_MIN_DY <= right - left <= DOT_PAIR_MAX_DY
        ]
        if not pair_deltas:
            continue
        output.append({
            "x": statistics.mean(item["x_center"] for item in group),
            "y_centers": ys,
            "dot_count": len(group),
            "paired_vertical_dots": len(pair_deltas),
            "minimum_pair_delta": min(pair_deltas),
        })

    return output


def measure_for_x(x: float, system_measures: list[dict[str, Any]]) -> int | None:
    """마디 구간 [x0, x1)에 X 좌표를 매핑합니다."""
    ordered = sorted(system_measures, key=lambda item: item["x0"])
    for measure in ordered:
        if measure["x0"] - 0.5 <= x < measure["x1"] - 0.5:
            return int(measure["measure_no"])
    if ordered and abs(x - ordered[-1]["x1"]) <= 0.5:
        return int(ordered[-1]["measure_no"])
    return None


def _dedup_sorted_floats(values: list[float], tolerance: float = 0.5) -> list[float]:
    if not values:
        return []
    ordered = sorted(values)
    deduped = [ordered[0]]
    for v in ordered[1:]:
        if v - deduped[-1] > tolerance:
            deduped.append(v)
    return deduped


def detect_repeat_markers(
    chars_by_page: dict[int, list[dict[str, Any]]],
    vectors_by_page: dict[int, dict[str, list[dict[str, float]]]],
    systems: list[dict[str, Any]],
    measures: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """반복 시작(|:)과 반복 종료(:||)를 세로 점 쌍 + 인접 굵은 반복선으로 검출합니다."""
    measures_by_system: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for measure in measures:
        measures_by_system[(measure["page_no"], measure["system_no"])].append(measure)

    detected: list[dict[str, Any]] = []

    for system in systems:
        page_no = system["page_no"]
        system_chars = chars_by_page.get(page_no, [])
        groups = cluster_repeat_dots(system_chars)
        sys_measures = sorted(
            measures_by_system[(page_no, system["system_no"])],
            key=lambda item: item["x0"],
        )
        if not sys_measures:
            continue

        page_thick_bars = vectors_by_page.get(page_no, {}).get("thick_bars", [])
        sys_thick_bars = [
            bar for bar in page_thick_bars
            if bar["y0"] <= system["y0"] + 8.0
            and bar["y1"] >= system["y0"] + 10.0
            and system["x0"] - 4.0 <= bar["x"] <= system["x1"] + 4.0
        ]

        for group in groups:
            x = float(group["x"])
            upper_staff_dots = _dedup_sorted_floats([
                y for y in group["y_centers"]
                if system["y0"] - 10.0 <= y <= system["y0"] + 28.0
            ])
            if len(upper_staff_dots) < 2:
                continue

            upper_pair_deltas = [
                right - left for left, right in zip(upper_staff_dots, upper_staff_dots[1:])
                if DOT_PAIR_MIN_DY <= right - left <= DOT_PAIR_MAX_DY
            ]
            if not upper_pair_deltas:
                continue

            left_bars = [
                bar for bar in sys_thick_bars
                if 1.0 <= x - bar["x"] <= THICK_BAR_MAX_DX_FROM_DOT
            ]
            right_bars = [
                bar for bar in sys_thick_bars
                if 1.0 <= bar["x"] - x <= THICK_BAR_MAX_DX_FROM_DOT
            ]

            direction = None
            detection_method = ""
            bar_distance = None

            if left_bars or right_bars:
                nearest_left = min(left_bars, key=lambda b: x - b["x"]) if left_bars else None
                nearest_right = min(right_bars, key=lambda b: b["x"] - x) if right_bars else None
                left_dist = (x - nearest_left["x"]) if nearest_left else float("inf")
                right_dist = (nearest_right["x"] - x) if nearest_right else float("inf")

                if left_dist <= right_dist:
                    direction = "start"
                    bar_distance = left_dist
                    detection_method = "Maestro vertical dot pair right of thick repeat barline"
                else:
                    direction = "end"
                    bar_distance = right_dist
                    detection_method = "Maestro vertical dot pair left of thick repeat barline"
            else:
                from_left = x - system["x0"]
                from_right = system["x1"] - x
                if REPEAT_START_X_MIN <= from_left <= REPEAT_START_X_MAX:
                    direction = "start"
                    bar_distance = from_left
                    detection_method = "Maestro vertical dot pair near system start (fallback)"
                elif 0.0 <= from_right <= REPEAT_END_X_MAX_GAP:
                    direction = "end"
                    bar_distance = from_right
                    detection_method = "Maestro vertical dot pair near system end (fallback)"

            if direction is None:
                continue

            mapped_measure = measure_for_x(x, sys_measures)
            if mapped_measure is None:
                continue

            detected.append({
                "direction": direction,
                "page_no": page_no,
                "system_no": system["system_no"],
                "measure_no": mapped_measure,
                "x": round(x, 3),
                "y_centers": [round(y, 3) for y in upper_staff_dots],
                "dot_count_in_upper_staff": len(upper_staff_dots),
                "paired_dot_delta": round(min(upper_pair_deltas), 3),
                "barline_distance": round(float(bar_distance), 3),
                "detection_method": detection_method,
            })

    dedup_starts: dict[int, dict[str, Any]] = {}
    dedup_ends: dict[int, dict[str, Any]] = {}
    for item in detected:
        m_no = int(item["measure_no"])
        if item["direction"] == "start":
            dedup_starts.setdefault(m_no, item)
        else:
            dedup_ends.setdefault(m_no, item)

    starts = sorted(dedup_starts.values(), key=lambda item: item["measure_no"])
    ends = sorted(dedup_ends.values(), key=lambda item: item["measure_no"])
    return starts, ends


def _is_standalone_ending_digit(char: dict[str, Any], page_chars: list[dict[str, Any]]) -> bool:
    """'145', '1/Bass', '22' 등 다른 문자와 붙어 있는 숫자를 제외하고 독립 '1'/'2'(또는 '1.'/'2.')만 통과시킵니다."""
    cx0, cx1, cy = char["x0"], char["x1"], char["y_center"]
    for other in page_chars:
        if other is char:
            continue
        oc = other["char"]
        if not oc.strip():
            continue
        if abs(other["y_center"] - cy) > 4.5:
            continue
        # 왼쪽에 바로 붙어 있는 문자 (예: 21, 12, =145)
        if -0.8 <= cx0 - other["x1"] <= 2.5:
            return False
        # 오른쪽에 바로 붙어 있는 문자 (마침표 '.' 하나만 허용, 코드명 'B7' 등은 거리 3.5pt 이상이므로 제외)
        if -0.8 <= other["x0"] - cx1 <= 2.5:
            if oc == ".":
                continue
            return False
        if oc in "0123456789/-" and -0.8 <= other["x0"] - cx1 <= 4.5:
            return False
    return True


def detect_ending_labels(
    chars_by_page: dict[int, list[dict[str, Any]]],
    vectors_by_page: dict[int, dict[str, list[dict[str, float]]]],
    systems: list[dict[str, Any]],
    measures: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """보컬 오선 위 볼타 괄호(┌─)와 결합된 독립 숫자 1/2를 엔딩 시작 마디로 검출합니다."""
    measures_by_system: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for measure in measures:
        measures_by_system[(measure["page_no"], measure["system_no"])].append(measure)

    bracket_matched: dict[str, list[dict[str, Any]]] = {"1": [], "2": []}
    fallback_matched: dict[str, list[dict[str, Any]]] = {"1": [], "2": []}

    for system in systems:
        page_no = system["page_no"]
        page_chars = chars_by_page.get(page_no, [])
        sys_measures = sorted(
            measures_by_system[(page_no, system["system_no"])],
            key=lambda item: item["x0"],
        )
        if not sys_measures:
            continue

        vectors = vectors_by_page.get(page_no, {})
        band_top = system["y0"] - VOLTA_BAND_ABOVE_Y
        band_bottom = system["y0"] - VOLTA_BAND_BELOW_Y

        sys_horiz = [
            h for h in vectors.get("horiz_lines", [])
            if band_top <= h["y"] <= band_bottom
            and h["x1"] >= system["x0"] - 5.0
            and h["x0"] <= system["x1"] + 5.0
        ]
        sys_hooks = [
            v for v in vectors.get("vert_hooks", [])
            if band_top - 3.0 <= v["y0"] <= band_bottom + 4.0
            and system["x0"] - 6.0 <= v["x"] <= system["x1"] + 6.0
        ]

        volta_corners: list[dict[str, float]] = []
        for h in sys_horiz:
            has_left_hook = any(
                abs(v["x"] - h["x0"]) <= 3.0
                and abs(v["y0"] - h["y"]) <= 3.0
                and v["y1"] >= h["y"] + 4.0
                for v in sys_hooks
            )
            if has_left_hook:
                volta_corners.append(h)

        for char in page_chars:
            if char["char"] not in {"1", "2"}:
                continue
            font = char["font"].lower()
            if "maestro" in font:
                continue

            cx = char["x_center"]
            cy = char["y_center"]
            if not (system["x0"] - 2.0 <= cx <= system["x1"] + 2.0):
                continue
            if not (system["y0"] - ENDING_LABEL_Y_ABOVE <= cy <= system["y0"] + ENDING_LABEL_Y_BELOW):
                continue
            if not _is_standalone_ending_digit(char, page_chars):
                continue

            mapped_measure = measure_for_x(cx, sys_measures)
            if mapped_measure is None:
                continue

            matched_corner = next(
                (
                    h for h in volta_corners
                    if h["x0"] - 2.0 <= cx <= h["x0"] + 30.0
                    and h["y"] - 4.0 <= cy <= h["y"] + 22.0
                ),
                None,
            )
            if matched_corner is not None:
                bracket_matched[char["char"]].append({
                    "label": char["char"],
                    "page_no": page_no,
                    "system_no": system["system_no"],
                    "measure_no": mapped_measure,
                    "start_measure": mapped_measure,
                    "x": round(cx, 3),
                    "y": round(cy, 3),
                    "bracket_x0": round(matched_corner["x0"], 3),
                    "bracket_y": round(matched_corner["y"], 3),
                    "font": char["font"],
                    "detection_method": "standalone digit inside volta bracket corner",
                })
                continue

            matched_horiz = next(
                (
                    h for h in sys_horiz
                    if h["x0"] - 2.0 <= cx <= h["x0"] + 30.0
                    and h["y"] - 4.0 <= cy <= h["y"] + 22.0
                ),
                None,
            )
            is_times = "timesnewroman" in font or "times new roman" in font
            x_offset = cx - system["x0"]
            if matched_horiz is not None or (
                is_times
                and ENDING_LABEL_X_MIN <= x_offset <= ENDING_LABEL_X_MAX
                and mapped_measure == system["start_measure"]
                and mapped_measure > 1
            ):
                fallback_matched[char["char"]].append({
                    "label": char["char"],
                    "page_no": page_no,
                    "system_no": system["system_no"],
                    "measure_no": mapped_measure,
                    "start_measure": mapped_measure,
                    "x": round(cx, 3),
                    "y": round(cy, 3),
                    "font": char["font"],
                    "detection_method": (
                        "standalone digit under horizontal volta line (fallback)"
                        if matched_horiz is not None
                        else "standalone Times New Roman digit above system start (fallback)"
                    ),
                })

    labels: dict[str, list[dict[str, Any]]] = {"1": [], "2": []}
    for label in ("1", "2"):
        chosen = bracket_matched[label] if bracket_matched[label] else fallback_matched[label]
        unique: dict[int, dict[str, Any]] = {}
        for item in chosen:
            unique[int(item["measure_no"])] = item
        labels[label] = sorted(unique.values(), key=lambda item: item["measure_no"])

    return labels


# ---------------------------------------------------------------------------
# 구조 결정 및 검증
# ---------------------------------------------------------------------------
def select_single_marker(
    markers: list[dict[str, Any]],
    name: str,
    override: int | None = None,
) -> tuple[int, dict[str, Any]]:
    if override is not None:
        return int(override), {
            "measure_no": int(override),
            "source": "manual_cli_override",
        }
    if len(markers) != 1:
        details = [
            f"p{item.get('page_no')}/s{item.get('system_no')}/m{item.get('measure_no')}"
            for item in markers
        ]
        raise StructureAnalysisError(
            f"{name}를 하나로 확정하지 못했습니다. 검출 개수={len(markers)}, "
            f"검출 위치={details or '없음'}. 수동 지정 옵션을 사용할 수 있습니다."
        )
    item = markers[0]
    return int(item.get("measure_no", item.get("start_measure"))), item


def resolve_structure(
    starts: list[dict[str, Any]],
    ends: list[dict[str, Any]],
    ending_labels: dict[str, list[dict[str, Any]]],
    measure_count: int,
    repeat_start_override: int | None = None,
    repeat_end_override: int | None = None,
    first_ending_override: int | None = None,
    second_ending_override: int | None = None,
) -> dict[str, Any]:
    repeat_start, start_evidence = select_single_marker(starts, "반복 시작 기호", repeat_start_override)
    repeat_end, end_evidence = select_single_marker(ends, "반복 종료 기호", repeat_end_override)
    first_ending_start, first_evidence = select_single_marker(
        ending_labels["1"], "1번 엔딩 표기", first_ending_override
    )
    if second_ending_override is None and not ending_labels["2"] and repeat_end + 1 <= measure_count:
        second_ending_start = repeat_end + 1
        second_evidence = {
            "measure_no": second_ending_start,
            "detection_method": "inferred from repeat_end + 1 (fallback)",
        }
        print(f"[자동 보정] 2번 엔딩 표기가 미검출되어 반복 종료 다음 마디({second_ending_start}마디)로 자동 추론합니다.")
    else:
        second_ending_start, second_evidence = select_single_marker(
            ending_labels["2"], "2번 엔딩 표기", second_ending_override
        )

    if not (1 <= repeat_start < first_ending_start <= repeat_end < second_ending_start <= measure_count):
        raise StructureAnalysisError(
            "반복/엔딩의 마디 순서가 올바르지 않습니다. "
            f"repeat_start={repeat_start}, first_ending_start={first_ending_start}, "
            f"repeat_end={repeat_end}, second_ending_start={second_ending_start}, "
            f"printed_measure_count={measure_count}"
        )
    if second_ending_start != repeat_end + 1:
        raise StructureAnalysisError(
            "이 버전은 2번 엔딩이 반복 종료 바로 다음 마디에서 시작하는 구조를 지원합니다. "
            f"반복 종료={repeat_end}, 2번 엔딩 시작={second_ending_start}"
        )

    return {
        "repeat_start_measure": repeat_start,
        "repeat_end_measure": repeat_end,
        "first_ending_start_measure": first_ending_start,
        "first_ending_end_measure": repeat_end,
        "second_ending_start_measure": second_ending_start,
        "second_ending_end_measure": measure_count,
        "repeat_count": 2,
        "evidence": {
            "repeat_start": start_evidence,
            "repeat_end": end_evidence,
            "first_ending": first_evidence,
            "second_ending": second_evidence,
        },
    }


def build_playback_sequence(
    measure_lookup: dict[int, dict[str, Any]],
    structure: dict[str, Any],
    meter_changes: dict[int, float],
    bpm: float,
) -> tuple[list[dict[str, Any]], float, float]:
    if bpm <= 0:
        raise ValueError("BPM은 0보다 커야 합니다.")

    printed_count = len(measure_lookup)
    visits: list[tuple[int, int, str]] = []

    if (
        structure.get("repeat_start_measure") is None
        and structure.get("repeat_end_measure") is None
    ):
        for measure_no in range(1, printed_count + 1):
            visits.append((measure_no, 1, "linear"))
    elif (
        structure.get("first_ending_start_measure") is None
        and structure.get("second_ending_start_measure") is None
    ):
        repeat_start = int(structure["repeat_start_measure"])
        repeat_end = int(structure["repeat_end_measure"])
        if not (1 <= repeat_start < repeat_end <= printed_count):
            raise StructureAnalysisError(
                f"단순 반복 범위가 잘못되었습니다: {repeat_start}~{repeat_end}"
            )
        visits = (
            [(m, 1, "before_repeat" if m < repeat_start else "repeat_body_first_pass")
             for m in range(1, repeat_end + 1)]
            + [(m, 2, "repeat_body_second_pass") for m in range(repeat_start, repeat_end + 1)]
            + [(m, 2, "after_repeat") for m in range(repeat_end + 1, printed_count + 1)]
        )
    else:
        repeat_start = int(structure["repeat_start_measure"])
        repeat_end = int(structure["repeat_end_measure"])
        first_end_start = int(structure["first_ending_start_measure"])
        second_end_start = int(structure["second_ending_start_measure"])

        for measure_no in range(1, repeat_end + 1):
            section = "first_ending" if first_end_start <= measure_no <= repeat_end else (
                "repeat_body_first_pass" if repeat_start <= measure_no < first_end_start else "before_repeat"
            )
            visits.append((measure_no, 1, section))

        for measure_no in range(repeat_start, first_end_start):
            visits.append((measure_no, 2, "repeat_body_second_pass"))

        for measure_no in range(second_end_start, printed_count + 1):
            section = "second_ending" if measure_no == second_end_start else "after_second_ending"
            visits.append((measure_no, 2, section))

    sec_per_beat = 60.0 / bpm
    next_beat = 0.0
    output: list[dict[str, Any]] = []

    for sequence_index, (measure_no, pass_no, section) in enumerate(visits, start=1):
        if measure_no not in measure_lookup:
            raise StructureAnalysisError(f"재생 순서에서 존재하지 않는 마디가 참조되었습니다: {measure_no}")
        measure = measure_lookup[measure_no]
        meter_beats = meter_for_measure(measure_no, meter_changes)
        start_beat = next_beat
        duration_seconds = meter_beats * sec_per_beat

        output.append({
            "sequence_index": sequence_index,
            "measure_no": measure_no,
            "page_no": int(measure["page_no"]),
            "system_no": int(measure["system_no"]),
            "pass_no": pass_no,
            "section": section,
            "x0": round(float(measure["x0"]), 3),
            "x1": round(float(measure["x1"]), 3),
            "meter_beats": meter_beats,
            "start_beat": round(start_beat, 6),
            "start_seconds": round(start_beat * sec_per_beat, 6),
            "duration_beats": meter_beats,
            "duration_seconds": round(duration_seconds, 6),
            "end_beat": round(start_beat + meter_beats, 6),
            "end_seconds": round((start_beat + meter_beats) * sec_per_beat, 6),
        })
        next_beat += meter_beats

    expected_measure_occurrences = defaultdict(int)
    for item in output:
        expected_measure_occurrences[item["measure_no"]] += 1

    missing = [m for m in range(1, printed_count + 1) if expected_measure_occurrences[m] == 0]
    if missing:
        raise StructureAnalysisError(f"재생 순서에서 빠진 인쇄 마디가 있습니다: {missing}")

    return output, next_beat, next_beat * sec_per_beat


# ---------------------------------------------------------------------------
# 저장 및 실행
# ---------------------------------------------------------------------------
def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = [
        "sequence_index", "measure_no", "page_no", "system_no", "pass_no", "section",
        "meter_beats", "start_beat", "start_seconds", "duration_beats", "duration_seconds",
        "end_beat", "end_seconds", "x0", "x1",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PDF 악보의 반복/엔딩을 분석하고 실제 연주 순서를 생성합니다."
    )
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF, help="원본 PDF 경로")
    parser.add_argument("--database", type=Path, default=DEFAULT_DB, help="basssync.db 경로")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="결과 저장 폴더")
    parser.add_argument("--bpm", type=float, default=80.0, help="누적 초 계산에 사용할 BPM (기본 80)")
    parser.add_argument(
        "--meter-changes", type=parse_meter_changes,
        default=parse_meter_changes("1:4"),
        help="마디별 4분음표 박 수 변경. 예: 1:4,55:5,56:4",
    )
    parser.add_argument("--repeat-start", type=int, default=None, help="반복 시작 마디 수동 지정")
    parser.add_argument("--repeat-end", type=int, default=None, help="반복 종료 마디 수동 지정")
    parser.add_argument("--first-ending-start", type=int, default=None, help="1번 엔딩 시작 마디 수동 지정")
    parser.add_argument("--second-ending-start", type=int, default=None, help="2번 엔딩 시작 마디 수동 지정")
    args = parser.parse_args()

    pdf_path = args.pdf.expanduser().resolve()
    db_path = args.database.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    print("=" * 68)
    print("BassSync - 반복/엔딩 분석 및 실제 연주 순서 생성")
    print("=" * 68)
    print(f"PDF       : {pdf_path}")
    print(f"DB        : {db_path}")
    print(f"BPM       : {args.bpm:g}")
    print(f"출력 폴더 : {output_dir}")

    layout_id, page_count, systems, measures, measure_lookup, _, pdf_hash = load_layout(
        pdf_path, db_path
    )
    print(f"레이아웃 ID: {layout_id}")
    print(f"페이지 수  : {page_count}")
    print(f"시스템 수  : {len(systems)}")
    print(f"인쇄 마디  : {len(measures)}")

    with pymupdf.open(pdf_path) as document:
        if len(document) != page_count:
            raise StructureAnalysisError(
                f"PDF 페이지 수 불일치: PDF={len(document)}, DB={page_count}"
            )
        chars_by_page = extract_pdf_characters(document)
        vectors_by_page = extract_page_vectors(document)

    repeat_starts, repeat_ends = detect_repeat_markers(
        chars_by_page, vectors_by_page, systems, measures
    )
    ending_labels = detect_ending_labels(
        chars_by_page, vectors_by_page, systems, measures
    )

    print("\n[자동 검출]")
    print("반복 시작:", [item["measure_no"] for item in repeat_starts])
    print("반복 종료:", [item["measure_no"] for item in repeat_ends])
    print("1번 엔딩 :", [item["measure_no"] for item in ending_labels["1"]])
    print("2번 엔딩 :", [item["measure_no"] for item in ending_labels["2"]])

    if (
        not repeat_starts and not repeat_ends
        and not ending_labels["1"] and not ending_labels["2"]
        and args.repeat_start is None and args.repeat_end is None
        and args.first_ending_start is None and args.second_ending_start is None
    ):
        structure = {
            "repeat_start_measure": None,
            "repeat_end_measure": None,
            "first_ending_start_measure": None,
            "first_ending_end_measure": None,
            "second_ending_start_measure": None,
            "second_ending_end_measure": None,
            "repeat_count": 1,
            "evidence": {"type": "no_repeat_markers"},
        }
        structure_type = "linear_no_repeat"
    elif (
        len(repeat_starts) == 1 and len(repeat_ends) == 1
        and not ending_labels["1"] and not ending_labels["2"]
        and args.first_ending_start is None and args.second_ending_start is None
    ):
        repeat_start = args.repeat_start or int(repeat_starts[0]["measure_no"])
        repeat_end = args.repeat_end or int(repeat_ends[0]["measure_no"])
        if not (1 <= repeat_start < repeat_end <= len(measures)):
            raise StructureAnalysisError(
                f"단순 반복 기호의 범위가 올바르지 않습니다: {repeat_start}~{repeat_end}"
            )
        structure = {
            "repeat_start_measure": repeat_start,
            "repeat_end_measure": repeat_end,
            "first_ending_start_measure": None,
            "first_ending_end_measure": None,
            "second_ending_start_measure": None,
            "second_ending_end_measure": None,
            "repeat_count": 2,
            "evidence": {"repeat_start": repeat_starts[0], "repeat_end": repeat_ends[0]},
        }
        structure_type = "simple_repeat"
    else:
        structure = resolve_structure(
            repeat_starts,
            repeat_ends,
            ending_labels,
            len(measures),
            repeat_start_override=args.repeat_start,
            repeat_end_override=args.repeat_end,
            first_ending_override=args.first_ending_start,
            second_ending_override=args.second_ending_start,
        )
        structure_type = "single_repeat_with_first_and_second_ending"

    sequence, total_beats, total_seconds = build_playback_sequence(
        measure_lookup, structure, args.meter_changes, args.bpm
    )

    output = {
        "schema_version": "1.0",
        "source_pdf": pdf_path.name,
        "source_pdf_sha256": pdf_hash,
        "layout_id": layout_id,
        "page_count": page_count,
        "printed_measure_count": len(measures),
        "bpm_for_seconds": float(args.bpm),
        "meter_changes": {
            str(measure_no): {
                "numerator": int(beats) if float(beats).is_integer() else float(beats),
                "denominator": 4,
            }
            for measure_no, beats in sorted(args.meter_changes.items())
        },
        "structure_type": structure_type,
        "structure": structure,
        "detection": {
            "repeat_start_candidates": repeat_starts,
            "repeat_end_candidates": repeat_ends,
            "first_ending_candidates": ending_labels["1"],
            "second_ending_candidates": ending_labels["2"],
            "notes": [
                "Repeat signs are detected from paired Maestro dot glyphs next to thick repeat barlines anywhere in a system.",
                "Volta labels are detected from standalone digits inside volta bracket corners above the upper staff.",
                "Detected structure is linear, a simple repeat, or one repeat with first/second endings.",
                "Nested or multiple independent repeat groups are not supported in this version.",
            ],
        },
        "playback_measure_visit_count": len(sequence),
        "total_estimated_beats": round(total_beats, 6),
        "total_estimated_seconds": round(total_seconds, 6),
        "playback_sequence": sequence,
        "validation": {
            "all_printed_measures_visited": all(
                any(item["measure_no"] == measure_no for item in sequence)
                for measure_no in range(1, len(measures) + 1)
            ),
            "repeat_start_before_first_ending": (
                True if structure["repeat_start_measure"] is None
                or structure["first_ending_start_measure"] is None
                else structure["repeat_start_measure"] < structure["first_ending_start_measure"]
            ),
            "second_ending_follows_repeat_end": (
                True if structure["second_ending_start_measure"] is None
                or structure["repeat_end_measure"] is None
                else structure["second_ending_start_measure"] == structure["repeat_end_measure"] + 1
            ),
            "source_database_read_only": True,
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "score_structure.json"
    csv_path = output_dir / "playback_sequence.csv"

    temp_json = json_path.with_suffix(".json.tmp")
    with temp_json.open("w", encoding="utf-8") as file:
        json.dump(output, file, ensure_ascii=False, indent=2)
    temp_json.replace(json_path)
    write_csv(csv_path, sequence)

    print("\n[확정된 구조]")
    print(f"구조 유형       : {structure_type}")
    if structure_type == "linear_no_repeat":
        print("반복 기호 없음: 인쇄 마디 순서대로 1회 재생")
    elif structure_type == "simple_repeat":
        print(f"반복 구간       : {structure['repeat_start_measure']}~{structure['repeat_end_measure']}마디")
    else:
        print(f"반복 시작       : {structure['repeat_start_measure']}마디")
        print(f"반복 종료       : {structure['repeat_end_measure']}마디")
        print(
            f"1번 엔딩        : {structure['first_ending_start_measure']}~"
            f"{structure['first_ending_end_measure']}마디"
        )
        print(
            f"2번 엔딩        : {structure['second_ending_start_measure']}~"
            f"{structure['second_ending_end_measure']}마디"
        )
    print("\n[재생 순서 검증]")
    print(f"인쇄 마디 수    : {len(measures)}")
    print(f"실제 마디 방문  : {len(sequence)}회")
    print(f"전체 박자       : {total_beats:.3f}박")
    print(f"BPM {args.bpm:g} 추정 길이: {total_seconds:.3f}초")
    print("모든 인쇄 마디 방문:", output["validation"]["all_printed_measures_visited"])
    print("DB 변경 여부    : 변경 없음 (읽기 전용)")
    print("\n[저장 파일]")
    print(f"JSON : {json_path}")
    print(f"CSV  : {csv_path}")
    print("\n주의: 이 결과는 반복/엔딩을 적용한 마디 방문 순서입니다. 음표별 onset/duration 오류는 별도로 해결해야 합니다.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, ValueError, StructureAnalysisError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"\n[오류] {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)