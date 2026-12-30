from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

import pymupdf

from paths import DB_PATH as DEFAULT_DB


# ============================================================
# BassSync - TAB 프렛 이벤트를 실제 마디 번호에 연결
#
# 입력:
#   1) tab_extractor.py가 만든 tab_extraction.json
#   2) score_layout_detector.py가 저장한 basssync.db
#   3) 원본 PDF (DB에 등록된 악보 해시 확인용)
#
# TAB 오선이 없는 시스템은 페이지별 Y 좌표를 기준으로 자동 판별한다.
# 같은 악보 줄 아래에 TAB이 여러 줄(<2x> 등) 있으면 Y좌표 순으로
# pass_no=1(기본), pass_no=2(2회차)... 로 자동 분류한다.
#
# DB는 읽기 전용으로 열며 변경하지 않는다.
# ============================================================

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PDF = PROJECT_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
DEFAULT_TAB_JSON = PROJECT_ROOT / "tab_extraction" / "tab_extraction.json"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "tab_measure_mapping"

X_BOUNDARY_EPSILON = 1e-5

# PDF TAB 마디선 검출 설정 (PDF point 단위)
TAB_BARLINE_MAX_DX = 0.8
TAB_BARLINE_Y_TOLERANCE = 0.9
TAB_BARLINE_MIN_STROKE_WIDTH = 0.45
BOUNDARY_MATCH_MAX_DISTANCE = 18.0
BOUNDARY_DEDUP_TOLERANCE = 0.15


# ------------------------------------------------------------
# 1. 기본 유틸리티
# ------------------------------------------------------------

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"TAB 추출 JSON을 찾을 수 없습니다: {path}")
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if not isinstance(data, dict) or not isinstance(data.get("pages"), list):
        raise ValueError("TAB 추출 JSON 형식이 올바르지 않습니다. 'pages' 배열이 없습니다.")
    return data


def parse_no_tab_starts(value: str) -> set[int]:
    if not value.strip():
        return set()
    try:
        return {int(part.strip()) for part in value.split(",") if part.strip()}
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "--no-tab-starts는 쉼표로 구분한 마디 번호여야 합니다. 예: 9,33,41"
        ) from exc


def as_float(value: Any, field_name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"숫자로 변환할 수 없는 값입니다: {field_name}={value!r}") from exc


# ------------------------------------------------------------
# 2. DB에서 기존 레이아웃과 마디 좌표 읽기
# ------------------------------------------------------------

def load_layout_from_database(pdf_path: Path, db_path: Path):
    if not pdf_path.exists():
        raise FileNotFoundError(f"원본 PDF를 찾을 수 없습니다: {pdf_path}")
    if not db_path.exists():
        raise FileNotFoundError(f"레이아웃 DB를 찾을 수 없습니다: {db_path}")

    pdf_hash = sha256_file(pdf_path)

    # DB에 어떤 내용도 쓰지 않도록 읽기 전용 모드로 연결
    db_uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(db_uri, uri=True)
    except sqlite3.Error as exc:
        raise RuntimeError(f"SQLite DB를 읽을 수 없습니다: {exc}") from exc

    try:
        layout_row = conn.execute(
            "SELECT id, page_count FROM score_layouts WHERE score_hash = ?",
            (pdf_hash,),
        ).fetchone()

        if layout_row is None:
            raise ValueError(
                "현재 PDF의 해시와 일치하는 레이아웃이 basssync.db에 없습니다.\n"
                "PDF가 score_layout_detector.py를 실행했던 원본과 같은지 확인하세요."
            )

        layout_id, page_count = int(layout_row[0]), int(layout_row[1])

        system_rows = conn.execute(
            """
            SELECT page_no, system_no, start_measure, measure_count,
                   x0, y0, x1, y1
            FROM score_systems
            WHERE layout_id = ?
            ORDER BY page_no, system_no
            """,
            (layout_id,),
        ).fetchall()

        measure_rows = conn.execute(
            """
            SELECT measure_no, page_no, system_no, x0, y0, x1, y1
            FROM score_measures
            WHERE layout_id = ?
            ORDER BY measure_no
            """,
            (layout_id,),
        ).fetchall()

    except sqlite3.Error as exc:
        raise RuntimeError(
            "DB에서 score_layouts / score_systems / score_measures를 읽지 못했습니다. "
            f"DB 스키마를 확인하세요. 상세 오류: {exc}"
        ) from exc
    finally:
        conn.close()

    if not system_rows or not measure_rows:
        raise ValueError("DB에 악보 시스템 또는 마디 데이터가 없습니다.")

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
        measure = {
            "measure_no": int(row[0]),
            "page_no": int(row[1]),
            "system_no": int(row[2]),
            "x0": as_float(row[3], "score_measures.x0"),
            "y0": as_float(row[4], "score_measures.y0"),
            "x1": as_float(row[5], "score_measures.x1"),
            "y1": as_float(row[6], "score_measures.y1"),
        }
        if measure["x1"] <= measure["x0"]:
            raise ValueError(
                f"{measure['measure_no']}마디의 X 좌표 범위가 잘못되었습니다: "
                f"{measure['x0']} ~ {measure['x1']}"
            )
        measures.append(measure)

    expected_measure_numbers = list(range(1, len(measures) + 1))
    actual_measure_numbers = [m["measure_no"] for m in measures]
    if actual_measure_numbers != expected_measure_numbers:
        raise ValueError("DB의 마디 번호가 1부터 연속적이지 않습니다.")

    measures_by_system: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for measure in measures:
        measures_by_system[(measure["page_no"], measure["system_no"])].append(measure)

    for system in systems:
        key = (system["page_no"], system["system_no"])
        system_measures = sorted(
            measures_by_system.get(key, []),
            key=lambda item: item["measure_no"],
        )
        if len(system_measures) != system["measure_count"]:
            raise ValueError(
                f"페이지 {system['page_no']} 시스템 {system['system_no']} "
                f"(시작 {system['start_measure']}마디): "
                f"DB의 measure_count={system['measure_count']}이지만 "
                f"실제 score_measures 행은 {len(system_measures)}개입니다."
            )
        if system_measures and system_measures[0]["measure_no"] != system["start_measure"]:
            raise ValueError(
                f"페이지 {system['page_no']} 시스템 {system['system_no']}의 "
                "start_measure와 첫 마디 번호가 일치하지 않습니다."
            )
        system["measures"] = system_measures

    return layout_id, page_count, systems, measures, measures_by_system, pdf_hash


# ------------------------------------------------------------
# 3. PDF 벡터에서 TAB의 실제 세로 마디선 검출
# ------------------------------------------------------------

def detect_tab_vertical_boundaries(page, staff: dict[str, Any]) -> list[float]:
    """TAB 4개 수평선의 위아래 끝을 정확히 관통하는 세로 벡터선을 찾는다.

    음표 기둥도 세로선이지만 TAB staff 전체 높이를 관통하지 않으므로 제외된다.
    fill 사각형으로 그려진 왼쪽 장식선은 제외하고, stroke 벡터선만 사용한다.
    """
    top_y = as_float(staff["top_y"], "staff.top_y")
    bottom_y = as_float(staff["bottom_y"], "staff.bottom_y")

    candidates: list[float] = []
    for drawing in page.get_drawings():
        if drawing.get("type") != "s":
            continue
        width = drawing.get("width")
        if width is None or float(width) < TAB_BARLINE_MIN_STROKE_WIDTH:
            continue

        for item in drawing.get("items", []):
            if not item or item[0] != "l":
                continue

            p1, p2 = item[1], item[2]
            if abs(p1.x - p2.x) > TAB_BARLINE_MAX_DX:
                continue

            line_top = min(p1.y, p2.y)
            line_bottom = max(p1.y, p2.y)
            if abs(line_top - top_y) > TAB_BARLINE_Y_TOLERANCE:
                continue
            if abs(line_bottom - bottom_y) > TAB_BARLINE_Y_TOLERANCE:
                continue

            candidates.append((p1.x + p2.x) / 2.0)

    candidates.sort()
    deduplicated: list[float] = []
    for x in candidates:
        if not deduplicated or abs(x - deduplicated[-1]) > BOUNDARY_DEDUP_TOLERANCE:
            deduplicated.append(float(x))
        else:
            # 같은 X에 중복 저장된 선은 평균 좌표로 합친다.
            deduplicated[-1] = (deduplicated[-1] + float(x)) / 2.0

    return deduplicated


def build_database_boundary_targets(system_measures: list[dict[str, Any]]) -> list[float]:
    """DB 마디 사각형의 가장자리에서 실제 TAB 마디선의 목표 좌표를 만든다.

    내부 경계는 앞 마디의 x1과 다음 마디의 x0 평균을 사용해 DB의 미세한
    겹침/틈 영향을 줄인다. 이 값은 최종 경계가 아니라 벡터선 매칭의 기준점이다.
    """
    ordered = sorted(system_measures, key=lambda m: int(m["measure_no"]))
    if not ordered:
        return []

    targets = [float(ordered[0]["x0"])]
    for left_measure, right_measure in zip(ordered, ordered[1:]):
        targets.append((float(left_measure["x1"]) + float(right_measure["x0"])) / 2.0)
    targets.append(float(ordered[-1]["x1"]))

    if any(right <= left for left, right in zip(targets, targets[1:])):
        raise ValueError(
            "DB에서 계산한 마디 경계가 오름차순이 아닙니다: "
            + ", ".join(f"{value:.2f}" for value in targets)
        )
    return targets


def align_database_boundaries_to_tab_vectors(
    page,
    staff: dict[str, Any],
    system_measures: list[dict[str, Any]],
    page_no: int,
    system_index: int,
) -> tuple[list[float], list[float], list[float]]:
    """DB 경계 순서를 유지하면서 가장 가까운 실제 TAB 세로 벡터선을 매칭한다.

    DB x 좌표를 그대로 프렛에 적용하지 않는다. DB는 경계의 대략적인 위치를
    알려주는 용도로만 사용하고, 최종 매핑에는 PDF에서 검출한 벡터선 X를 사용한다.
    """
    targets = build_database_boundary_targets(system_measures)
    if not targets:
        return [], [], []

    vector_candidates = detect_tab_vertical_boundaries(page, staff)

    # TAB 수평선의 시작/끝은 실제 세로선이 생략된 악보 시스템의 경계 후보로만
    # 추가한다. 실제 벡터선이 가까이 있으면 그 벡터선을 우선한다.
    edge_candidates = [
        as_float(staff.get("x0"), "staff.x0"),
        as_float(staff.get("x1"), "staff.x1"),
    ]
    candidates = list(vector_candidates)
    for edge in edge_candidates:
        if not any(abs(edge - x) <= 1.0 for x in candidates):
            candidates.append(edge)
    candidates = sorted(candidates)

    needed = len(targets)
    if len(candidates) < needed:
        raise ValueError(
            f"페이지 {page_no} TAB 시스템 {system_index}: "
            f"실제 세로 마디선 후보가 부족합니다. "
            f"필요={needed}, 검출={len(candidates)}, "
            f"후보={[round(x, 2) for x in candidates]}"
        )

    # 순서를 보존하는 동적 계획법으로 DB 경계와 PDF 벡터선을 일대일 매칭한다.
    @lru_cache(maxsize=None)
    def solve(target_index: int, candidate_start: int):
        if target_index == needed:
            return 0.0, ()

        remaining = needed - target_index
        best_cost = float("inf")
        best_indices: tuple[int, ...] | None = None
        last_possible = len(candidates) - remaining

        for candidate_index in range(candidate_start, last_possible + 1):
            delta = abs(targets[target_index] - candidates[candidate_index])
            if delta > BOUNDARY_MATCH_MAX_DISTANCE:
                continue

            rest = solve(target_index + 1, candidate_index + 1)
            if rest is None:
                continue

            total_cost = delta + rest[0]
            if total_cost < best_cost:
                best_cost = total_cost
                best_indices = (candidate_index,) + rest[1]

        if best_indices is None:
            return None
        return best_cost, best_indices

    solution = solve(0, 0)
    if solution is None:
        details = [
            {
                "db_target": round(target, 3),
                "nearest_tab_vector": round(min(candidates, key=lambda x: abs(x - target)), 3),
                "distance": round(min(abs(x - target) for x in candidates), 3),
            }
            for target in targets
        ]
        raise ValueError(
            f"페이지 {page_no} TAB 시스템 {system_index}: "
            "DB 마디 경계를 PDF의 TAB 세로 벡터선에 안전하게 연결하지 못했습니다. "
            f"허용 최대 오차={BOUNDARY_MATCH_MAX_DISTANCE:.1f}pt, 상세={details}"
        )

    selected = [candidates[index] for index in solution[1]]
    offsets = [round(actual - target, 3) for actual, target in zip(selected, targets)]

    if any(right <= left for left, right in zip(selected, selected[1:])):
        raise RuntimeError("PDF 벡터 마디 경계가 오름차순이 아닙니다.")

    return selected, targets, offsets


# ------------------------------------------------------------
# 4. TAB 시스템과 DB 악보 시스템 연결 (Y좌표 기반 + 다중 회차 지원)
# ------------------------------------------------------------

def pair_tab_systems(
    tab_data: dict[str, Any],
    db_systems: list[dict[str, Any]],
    no_tab_starts: set[int],
    pdf_document,
):
    """페이지별 Y 좌표를 기준으로 TAB 시스템을 DB 악보 시스템에 자동 연결한다.

    각 TAB 시스템은 자신이 속한 일반 악보 시스템(db_system)의 아래쪽(tab_top > db_y0)에
    위치하므로, tab_top보다 위에 있는 DB 시스템 중 가장 가까운 직전 시스템에 매칭한다.
    같은 DB 시스템 아래에 TAB이 2개 이상 매칭되면(<2x> 반복용 보조 TAB 등),
    Y좌표가 위에서 아래인 순서대로 pass_no = 1, 2, ... 를 부여한다.
    짝이 없는 DB 시스템은 자동으로 TAB 없는 시스템으로 분류한다.
    """
    tab_pages = sorted(tab_data["pages"], key=lambda item: int(item["page"]))
    db_by_page: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for system in db_systems:
        db_by_page[system["page_no"]].append(system)

    mappings: list[dict[str, Any]] = []
    no_tab_systems: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_db_pass_keys: set[tuple[int, int, int]] = set()

    for page_data in tab_pages:
        page_no = int(page_data["page"])
        tab_systems = sorted(
            page_data.get("systems", []),
            key=lambda item: float(item["staff"]["top_y"]),
        )
        page_db_systems = sorted(
            db_by_page.get(page_no, []),
            key=lambda item: (item["y0"], item["system_no"]),
        )

        if not page_db_systems:
            raise ValueError(f"PDF 페이지 {page_no}에 해당하는 DB 시스템이 없습니다.")

        # 1) 사용자가 수동으로 제외한 시스템 먼저 분리
        candidate_db_systems: list[dict[str, Any]] = []
        for db_system in page_db_systems:
            if db_system["start_measure"] in no_tab_starts:
                no_tab_systems.append({
                    "page_no": page_no,
                    "system_no": db_system["system_no"],
                    "start_measure": db_system["start_measure"],
                    "reason": "manual_no_tab_system",
                })
            else:
                candidate_db_systems.append(db_system)

        # 2) Y좌표 기반 자동 매칭: 각 TAB 시스템 바로 위의 DB 시스템으로 그룹화
        tabs_by_db_system_no: dict[int, list[dict[str, Any]]] = defaultdict(list)
        db_lookup_on_page = {s["system_no"]: s for s in candidate_db_systems}

        for tab_system in tab_systems:
            staff = tab_system["staff"]
            tab_top = as_float(staff["top_y"], "staff.top_y")
            tab_bottom = as_float(staff["bottom_y"], "staff.bottom_y")
            if tab_bottom <= tab_top:
                raise ValueError(
                    f"페이지 {page_no} TAB 시스템 {tab_system.get('system_index_on_page')}의 "
                    "위아래 좌표가 역전되어 있습니다."
                )

            above_systems = [s for s in candidate_db_systems if s["y0"] < tab_top]
            if not above_systems:
                raise ValueError(
                    f"페이지 {page_no} TAB 시스템 {tab_system.get('system_index_on_page')} "
                    f"(top_y={tab_top:.2f}) 위에 해당하는 DB 시스템이 없습니다."
                )

            best_db = max(above_systems, key=lambda s: s["y0"])
            tabs_by_db_system_no[best_db["system_no"]].append(tab_system)

        # 3) 매칭되지 않은 DB 시스템은 자동으로 'TAB 없음'으로 분류
        for db_system in candidate_db_systems:
            if db_system["system_no"] not in tabs_by_db_system_no:
                no_tab_systems.append({
                    "page_no": page_no,
                    "system_no": db_system["system_no"],
                    "start_measure": db_system["start_measure"],
                    "reason": "auto_detected_no_tab_system",
                })

        # 4) 각 DB 시스템에 묶인 TAB 줄들을 Y좌표 순으로 pass_no=1, 2... 배정
        for db_system_no in sorted(tabs_by_db_system_no):
            db_system = db_lookup_on_page[db_system_no]
            grouped_tabs = sorted(
                tabs_by_db_system_no[db_system_no],
                key=lambda item: float(item["staff"]["top_y"]),
            )
            pass_count = len(grouped_tabs)

            for pass_no, tab_system in enumerate(grouped_tabs, start=1):
                staff = tab_system["staff"]
                tab_top = as_float(staff["top_y"], "staff.top_y")
                tab_bottom = as_float(staff["bottom_y"], "staff.bottom_y")
                vertical_offset = tab_top - db_system["y0"]

                max_expected_offset = 180.0 + (pass_no - 1) * 75.0
                if vertical_offset > max_expected_offset:
                    warnings.append(
                        f"페이지 {page_no}, 시작 {db_system['start_measure']}마디 ({pass_no}회차 TAB): "
                        f"TAB과 일반 악보 사이 간격이 {vertical_offset:.2f}pt로 큽니다."
                    )

                key = (page_no, db_system["system_no"], pass_no)
                if key in seen_db_pass_keys:
                    raise ValueError(f"DB 시스템/회차가 중복 연결되었습니다: {key}")
                seen_db_pass_keys.add(key)

                if page_no < 1 or page_no > len(pdf_document):
                    raise ValueError(f"PDF 페이지 번호가 범위를 벗어났습니다: {page_no}")
                page = pdf_document[page_no - 1]
                boundary_source = "pdf_tab_vertical_vector"
                try:
                    tab_measure_boundaries, db_boundary_targets, boundary_offsets = (
                        align_database_boundaries_to_tab_vectors(
                            page,
                            staff,
                            db_system.get("measures", []),
                            page_no,
                            int(tab_system["system_index_on_page"]),
                        )
                    )
                except (ValueError, RuntimeError) as boundary_error:
                    db_measures_for_fallback = db_system.get("measures", [])
                    if len(db_measures_for_fallback) != int(db_system["measure_count"]):
                        raise RuntimeError(
                            f"페이지 {page_no} 시스템 {db_system['system_no']} ({pass_no}회차): "
                            "빈 TAB 시스템의 DB 마디 경계를 복구할 수 없습니다."
                        ) from boundary_error
                    db_boundary_targets = build_database_boundary_targets(
                        db_measures_for_fallback
                    )
                    tab_measure_boundaries = [
                        float(db_measures_for_fallback[0]["x0"]),
                        *[float(measure["x1"]) for measure in db_measures_for_fallback],
                    ]
                    boundary_offsets = [0.0] * len(tab_measure_boundaries)
                    boundary_source = "db_fallback_no_tab_barline_vectors"
                    event_count = len(tab_system.get("frets", []))
                    warnings.append(
                        f"페이지 {page_no}, 시스템 {db_system['system_no']} ({pass_no}회차 TAB): "
                        f"TAB 세로 마디선을 충분히 검출하지 못해 DB 마디 경계를 사용했습니다 "
                        f"(프렛 이벤트 {event_count}개). 이 시스템의 마디 배정 결과를 미리보기로 확인하세요."
                    )

                if len(tab_measure_boundaries) != db_system["measure_count"] + 1:
                    raise RuntimeError(
                        f"페이지 {page_no} 시스템 {db_system['system_no']} ({pass_no}회차): "
                        "TAB 벡터 경계 수가 DB 마디 수와 맞지 않습니다."
                    )

                actual_measure_intervals = []
                for measure_index, measure in enumerate(db_system.get("measures", [])):
                    actual_measure_intervals.append({
                        **measure,
                        "pass_no": pass_no,
                        "x0": tab_measure_boundaries[measure_index],
                        "x1": tab_measure_boundaries[measure_index + 1],
                        "boundary_source": boundary_source,
                    })

                mapping = {
                    "page_no": page_no,
                    "tab_system_index_on_page": int(tab_system["system_index_on_page"]),
                    "tab_global_system_index": int(tab_system.get("global_system_index", 0)),
                    "score_system_no": db_system["system_no"],
                    "pass_no": pass_no,
                    "pass_count_for_system": pass_count,
                    "start_measure": db_system["start_measure"],
                    "measure_count": db_system["measure_count"],
                    "tab_top_y": round(tab_top, 3),
                    "tab_bottom_y": round(tab_bottom, 3),
                    "score_system_y0": round(db_system["y0"], 3),
                    "score_system_y1": round(db_system["y1"], 3),
                    "tab_to_score_top_offset": round(vertical_offset, 3),
                    "fret_count": len(tab_system.get("frets", [])),
                    "tab_measure_boundaries": [round(x, 3) for x in tab_measure_boundaries],
                    "db_boundary_targets": [round(x, 3) for x in db_boundary_targets],
                    "boundary_match_offsets": boundary_offsets,
                    "boundary_source": boundary_source,
                    "_measure_intervals": actual_measure_intervals,
                    "_tab_system": tab_system,
                    "_db_system": db_system,
                }
                mappings.append(mapping)

    return mappings, no_tab_systems, warnings


# ------------------------------------------------------------
# 5. X 좌표를 기준으로 이벤트가 속한 마디 찾기
# ------------------------------------------------------------

def find_measure_for_x(x: float, measures: list[dict[str, Any]]):
    """마디 구간은 [x0, x1)로 취급한다. 마지막 마디의 x1만 포함한다."""

    ordered = sorted(measures, key=lambda item: (item["x0"], item["measure_no"]))
    if not ordered:
        return None, "system_has_no_measures"

    matches = [
        measure for measure in ordered
        if measure["x0"] - X_BOUNDARY_EPSILON <= x
        and x < measure["x1"] - X_BOUNDARY_EPSILON
    ]

    if len(matches) == 1:
        return matches[0], "x_interval"

    if len(matches) > 1:
        # DB 구간이 겹친다면 자동으로 임의 선택하지 않는다.
        return None, "overlapping_measure_intervals"

    # 마지막 마디의 오른쪽 끝에 정확히 놓인 경우만 마지막 마디에 포함
    last = ordered[-1]
    if abs(x - last["x1"]) <= X_BOUNDARY_EPSILON:
        return last, "last_measure_right_boundary"

    if x < ordered[0]["x0"]:
        return None, "left_of_first_measure"
    if x > ordered[-1]["x1"]:
        return None, "right_of_last_measure"

    # 구간 사이에 작은 틈이 있으면 추측하지 않고 미배정으로 남긴다.
    return None, "inside_system_but_outside_measure_intervals"


# ------------------------------------------------------------
# 6. 이벤트와 주법 연결 (회차별 분리 저장)
# ------------------------------------------------------------

def map_events(tab_system_mappings, measures_by_system):
    mapped_events: list[dict[str, Any]] = []
    unmapped_events: list[dict[str, Any]] = []
    mapped_techniques: list[dict[str, Any]] = []
    unmapped_techniques: list[dict[str, Any]] = []
    event_lookup: dict[str, dict[str, Any]] = {}
    per_measure_pass: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)

    for system_mapping in tab_system_mappings:
        tab_system = system_mapping["_tab_system"]
        db_system = system_mapping["_db_system"]
        pass_no = int(system_mapping.get("pass_no", 1))
        key = (system_mapping["page_no"], system_mapping["score_system_no"])
        # DB의 X 범위가 아니라 PDF에서 검출한 실제 TAB 세로 마디선을 사용한다.
        system_measures = system_mapping.get("_measure_intervals") or measures_by_system.get(key, [])

        for fallback_index, source_event in enumerate(tab_system.get("frets", []), start=1):
            event_id = str(
                source_event.get("event_id")
                or f"p{system_mapping['page_no']}_s{system_mapping['tab_system_index_on_page']}_n{fallback_index:03d}"
            )
            x_center = as_float(source_event.get("x_center"), "fret.x_center")
            y_center = as_float(source_event.get("y_center"), "fret.y_center")

            measure, mapping_method = find_measure_for_x(x_center, system_measures)

            if measure is not None:
                mapping_method = "tab_vector_boundary"

            event = {
                "event_id": event_id,
                "page_no": system_mapping["page_no"],
                "tab_system_index_on_page": system_mapping["tab_system_index_on_page"],
                "tab_global_system_index": system_mapping["tab_global_system_index"],
                "score_system_no": db_system["system_no"],
                "pass_no": pass_no,
                "system_start_measure": db_system["start_measure"],
                "measure_no": measure["measure_no"] if measure else None,
                "measure_index_in_system": (
                    measure["measure_no"] - db_system["start_measure"] + 1
                    if measure else None
                ),
                "string_index": source_event.get("string_index"),
                "string_name": source_event.get("string_name"),
                "fret": str(source_event.get("fret", "")),
                "token_kind": source_event.get("token_kind", "single_fret"),
                "char_count": source_event.get("char_count", 1),
                "x_center": round(x_center, 3),
                "y_center": round(y_center, 3),
                "bbox": source_event.get("bbox"),
                "technique_in": source_event.get("technique_in"),
                "technique_out": source_event.get("technique_out"),
                "mapping_status": "mapped" if measure else "unmapped",
                "mapping_method": mapping_method,
            }

            if measure:
                mapped_events.append(event)
                per_measure_pass[(measure["measure_no"], pass_no)].append(event)
                event_lookup[event_id] = event
            else:
                event["unmapped_reason"] = mapping_method
                unmapped_events.append(event)
                event_lookup[event_id] = event

        for link in tab_system.get("technique_links", []):
            from_id = str(link.get("from_event_id", ""))
            to_id = str(link.get("to_event_id", ""))
            from_event = event_lookup.get(from_id)
            to_event = event_lookup.get(to_id)

            technique = {
                **link,
                "page_no": system_mapping["page_no"],
                "score_system_no": db_system["system_no"],
                "tab_system_index_on_page": system_mapping["tab_system_index_on_page"],
                "pass_no": pass_no,
                "from_measure": from_event.get("measure_no") if from_event else None,
                "to_measure": to_event.get("measure_no") if to_event else None,
                "same_measure": (
                    from_event is not None
                    and to_event is not None
                    and from_event.get("measure_no") is not None
                    and from_event.get("measure_no") == to_event.get("measure_no")
                ),
            }

            if from_event and to_event and from_event.get("measure_no") and to_event.get("measure_no"):
                mapped_techniques.append(technique)
            else:
                technique["unmapped_reason"] = "from_or_to_event_not_mapped"
                unmapped_techniques.append(technique)

    # 마디·회차 내부 이벤트 순서: 가로 위치 → 현 번호 순서
    for (measure_no, pass_no), events in per_measure_pass.items():
        events.sort(
            key=lambda event: (
                event["x_center"],
                int(event["string_index"] or 0),
                event["event_id"],
            )
        )
        for position, event in enumerate(events, start=1):
            event["position_in_measure"] = position

    mapped_events.sort(
        key=lambda e: (e["measure_no"], e["pass_no"], e["x_center"], int(e["string_index"] or 0))
    )
    unmapped_events.sort(
        key=lambda e: (e["page_no"], e["score_system_no"], e["pass_no"], e["x_center"])
    )
    return mapped_events, unmapped_events, mapped_techniques, unmapped_techniques, per_measure_pass


# ------------------------------------------------------------
# 7. 결과 파일
# ------------------------------------------------------------

def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]):
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def build_measure_records(all_measures, per_measure_pass, db_system_lookup, mapped_systems):
    primary_interval_lookup: dict[int, dict[str, Any]] = {}
    primary_mapping_lookup: dict[int, dict[str, Any]] = {}
    alt_mappings_by_measure: dict[int, list[tuple[int, dict[str, Any], dict[str, Any]]]] = defaultdict(list)

    for mapping in mapped_systems:
        pass_no = int(mapping.get("pass_no", 1))
        for interval in mapping.get("_measure_intervals", []):
            measure_no = int(interval["measure_no"])
            if pass_no == 1:
                primary_interval_lookup[measure_no] = interval
                primary_mapping_lookup[measure_no] = mapping
            else:
                alt_mappings_by_measure[measure_no].append((pass_no, interval, mapping))

    records = []
    for measure in all_measures:
        measure_no = int(measure["measure_no"])
        primary_events = per_measure_pass.get((measure_no, 1), [])
        system = db_system_lookup[(measure["page_no"], measure["system_no"])]
        actual_interval = primary_interval_lookup.get(measure_no, measure)
        primary_mapping = primary_mapping_lookup.get(measure_no)

        alt_passes: dict[str, dict[str, Any]] = {}
        for pass_no, alt_interval, alt_mapping in sorted(
            alt_mappings_by_measure.get(measure_no, []),
            key=lambda item: item[0],
        ):
            alt_events = per_measure_pass.get((measure_no, pass_no), [])
            alt_passes[str(pass_no)] = {
                "pass_no": pass_no,
                "tab_system_index_on_page": alt_mapping["tab_system_index_on_page"],
                "tab_global_system_index": alt_mapping["tab_global_system_index"],
                "tab_top_y": alt_mapping["tab_top_y"],
                "tab_bottom_y": alt_mapping["tab_bottom_y"],
                "x0": round(alt_interval["x0"], 3),
                "x1": round(alt_interval["x1"], 3),
                "boundary_source": alt_interval.get("boundary_source", "db_fallback"),
                "event_count": len(alt_events),
                "has_events": len(alt_events) > 0,
                "events": alt_events,
            }

        record = {
            "measure_no": measure_no,
            "page_no": measure["page_no"],
            "score_system_no": measure["system_no"],
            "system_start_measure": system["start_measure"],
            "measure_index_in_system": measure_no - system["start_measure"] + 1,
            "x0": round(actual_interval["x0"], 3),
            "x1": round(actual_interval["x1"], 3),
            "db_x0": round(measure["x0"], 3),
            "db_x1": round(measure["x1"], 3),
            "boundary_source": actual_interval.get("boundary_source", "db_fallback"),
            "tab_top_y": primary_mapping["tab_top_y"] if primary_mapping else None,
            "tab_bottom_y": primary_mapping["tab_bottom_y"] if primary_mapping else None,
            "event_count": len(primary_events),
            "events": primary_events,
        }
        if alt_passes:
            record["alt_passes"] = alt_passes
        records.append(record)
    return records


def main():
    parser = argparse.ArgumentParser(
        description="BassSync TAB 이벤트를 PDF의 실제 TAB 세로 마디선으로 마디에 연결합니다."
    )
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF, help="원본 PDF 경로")
    parser.add_argument("--database", type=Path, default=DEFAULT_DB, help="basssync.db 경로")
    parser.add_argument("--tab-json", type=Path, default=DEFAULT_TAB_JSON, help="TAB 추출 JSON 경로")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="결과 저장 폴더")
    parser.add_argument(
        "--no-tab-starts",
        default="",
        help="(선택) 수동으로 제외할 TAB 없는 시스템 시작 마디 번호. 비워두면 자동 판별합니다.",
    )
    args = parser.parse_args()

    no_tab_starts = parse_no_tab_starts(args.no_tab_starts)
    pdf_path = args.pdf.expanduser().resolve()
    db_path = args.database.expanduser().resolve()
    tab_json_path = args.tab_json.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    print("=" * 66)
    print("BassSync - TAB 마디 매핑 시작")
    print("=" * 66)
    print(f"PDF       : {pdf_path}")
    print(f"DB        : {db_path}")
    print(f"TAB JSON  : {tab_json_path}")
    print(f"출력 폴더 : {output_dir}")
    print(f"수동 제외 TAB 없는 마디: {sorted(no_tab_starts) if no_tab_starts else '없음 (자동 판별)'}")

    tab_data = load_json(tab_json_path)
    layout_id, page_count, db_systems, all_measures, measures_by_system, pdf_hash = (
        load_layout_from_database(pdf_path, db_path)
    )

    if int(tab_data.get("page_count", -1)) != page_count:
        raise ValueError(
            f"페이지 수 불일치: TAB JSON={tab_data.get('page_count')}, DB={page_count}"
        )

    print(f"\nDB 레이아웃 ID: {layout_id}")
    print(f"PDF 페이지: {page_count}")
    print(f"DB 시스템: {len(db_systems)}개")
    print(f"DB 마디: {len(all_measures)}개")

    # 실제 TAB 수직 마디선을 읽기 위해 PDF를 열어 둔다.
    with pymupdf.open(pdf_path) as pdf_document:
        if len(pdf_document) != page_count:
            raise ValueError(
                f"PDF 페이지 수가 DB와 다릅니다: PDF={len(pdf_document)}, DB={page_count}"
            )
        system_mappings, no_tab_systems, warnings = pair_tab_systems(
            tab_data,
            db_systems,
            no_tab_starts,
            pdf_document,
        )

    db_system_lookup = {
        (system["page_no"], system["system_no"]): system
        for system in db_systems
    }

    mapped_events, unmapped_events, mapped_techniques, unmapped_techniques, per_measure_pass = map_events(
        system_mappings,
        measures_by_system,
    )

    measure_records = build_measure_records(
        all_measures,
        per_measure_pass,
        db_system_lookup,
        system_mappings,
    )

    source_event_count = sum(
        len(system.get("frets", []))
        for page in tab_data["pages"]
        for system in page.get("systems", [])
    )
    mapped_count = len(mapped_events)
    unmapped_count = len(unmapped_events)

    if mapped_count + unmapped_count != source_event_count:
        raise RuntimeError(
            "이벤트 수 검증 실패: 입력 이벤트 수와 매핑 결과 수가 다릅니다."
        )

    # 매핑된 시스템 / 회차별 집계
    system_summary = []
    for mapping in system_mappings:
        assigned = [
            event for event in mapped_events
            if event["page_no"] == mapping["page_no"]
            and event["score_system_no"] == mapping["score_system_no"]
            and event["tab_system_index_on_page"] == mapping["tab_system_index_on_page"]
            and event["pass_no"] == mapping["pass_no"]
        ]
        public_mapping = {
            key: value
            for key, value in mapping.items()
            if not key.startswith("_")
        }
        system_summary.append(public_mapping | {
            "mapped_event_count": len(assigned),
        })

    alt_pass_systems = [m for m in system_summary if int(m.get("pass_no", 1)) > 1]
    measures_with_alt_passes = [
        m["measure_no"]
        for m in measure_records
        if any(
            alt.get("event_count", 0) > 0
            for alt in (m.get("alt_passes") or {}).values()
        )
    ]

    output = {
        "source_pdf": tab_data.get("source_pdf"),
        "source_tab_json": str(tab_json_path),
        "database": str(db_path),
        "pdf_sha256": pdf_hash,
        "layout_id": layout_id,
        "page_count": page_count,
        "measure_count": len(all_measures),
        "tab_system_count": len(system_mappings),
        "alt_pass_tab_system_count": len(alt_pass_systems),
        "db_system_count": len(db_systems),
        "known_no_tab_systems": no_tab_systems,
        "system_mappings": system_summary,
        "measure_boundary_method": {
            "source": "PDF TAB staff-spanning vertical vector lines",
            "db_coordinates_role": "approximate targets only; not used directly for final event assignment",
            "max_db_to_vector_offset_pt": BOUNDARY_MATCH_MAX_DISTANCE,
        },
        "measures": measure_records,
        "technique_links": mapped_techniques,
        "unmapped_events": unmapped_events,
        "unmapped_technique_links": unmapped_techniques,
        "validation": {
            "source_event_count": source_event_count,
            "mapped_event_count": mapped_count,
            "unmapped_event_count": unmapped_count,
            "mapped_technique_count": len(mapped_techniques),
            "unmapped_technique_count": len(unmapped_techniques),
            "measures_with_events": sum(1 for m in measure_records if m["event_count"] > 0),
            "measures_without_events": [m["measure_no"] for m in measure_records if m["event_count"] == 0],
            "measures_with_alt_passes": measures_with_alt_passes,
            "max_boundary_match_offset_pt": max(
                (abs(offset) for mapping in system_mappings for offset in mapping.get("boundary_match_offsets", [])),
                default=0.0,
            ),
            "warnings": warnings,
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "tab_measure_map.json"
    csv_path = output_dir / "tab_measure_events.csv"
    unmapped_path = output_dir / "tab_unmapped_events.csv"
    systems_path = output_dir / "tab_system_mapping.csv"

    temp_json = json_path.with_suffix(".json.tmp")
    with temp_json.open("w", encoding="utf-8") as file:
        json.dump(output, file, ensure_ascii=False, indent=2)
    temp_json.replace(json_path)

    event_fields = [
        "event_id", "measure_no", "pass_no", "measure_index_in_system", "page_no",
        "score_system_no", "tab_system_index_on_page", "tab_global_system_index",
        "position_in_measure", "string_name", "string_index", "fret", "token_kind",
        "technique_in", "technique_out", "x_center", "y_center", "mapping_status",
        "mapping_method",
    ]
    write_csv(csv_path, mapped_events, event_fields)
    write_csv(unmapped_path, unmapped_events, event_fields + ["unmapped_reason"])
    system_csv_rows = []
    for row in system_summary:
        csv_row = dict(row)
        for list_key in ("tab_measure_boundaries", "db_boundary_targets", "boundary_match_offsets"):
            csv_row[list_key] = json.dumps(csv_row.get(list_key, []), ensure_ascii=False)
        system_csv_rows.append(csv_row)

    write_csv(
        systems_path,
        system_csv_rows,
        [
            "page_no", "tab_system_index_on_page", "tab_global_system_index",
            "score_system_no", "pass_no", "pass_count_for_system",
            "start_measure", "measure_count", "tab_top_y",
            "tab_bottom_y", "score_system_y0", "score_system_y1",
            "tab_to_score_top_offset", "fret_count", "mapped_event_count",
            "boundary_source", "tab_measure_boundaries", "db_boundary_targets",
            "boundary_match_offsets",
        ],
    )

    print("\n" + "=" * 66)
    print("마디 매핑 결과")
    print("=" * 66)
    print(f"TAB 원본 이벤트 : {source_event_count}")
    print(f"마디 배정 성공  : {mapped_count}")
    print(f"마디 배정 실패  : {unmapped_count}")
    print(f"주법 연결 성공  : {len(mapped_techniques)}")
    print(f"주법 연결 실패  : {len(unmapped_techniques)}")
    print(f"이벤트가 있는 마디: {output['validation']['measures_with_events']} / {len(all_measures)}")
    if alt_pass_systems:
        print(
            f"다중 회차(<2x> 등) TAB 시스템: {len(alt_pass_systems)}개 "
            f"(실제 대안 프렛 마디: {len(measures_with_alt_passes)}개 → {measures_with_alt_passes})"
        )
    print(
        "PDF TAB 경계선 매칭 최대 오차: "
        f"{output['validation']['max_boundary_match_offset_pt']:.3f}pt"
    )

    print("\n[시스템 연결 결과]")
    for item in system_summary:
        pass_tag = f"[{item['pass_no']}회차]" if item.get("pass_count_for_system", 1) > 1 else ""
        print(
            f"페이지 {item['page_no']} | TAB 시스템 {item['tab_system_index_on_page']} "
            f"→ DB 시스템 {item['score_system_no']}{pass_tag} | "
            f"시작 {item['start_measure']}마디 | "
            f"이벤트 {item['mapped_event_count']}개 | "
            f"TAB 경계 {item['tab_measure_boundaries']} | "
            f"DB 대비 오차 {item['boundary_match_offsets']}pt"
        )

    if no_tab_systems:
        print("\n[TAB 오선이 없는 것으로 제외한 DB 시스템]")
        for item in no_tab_systems:
            print(
                f"페이지 {item['page_no']} | DB 시스템 {item['system_no']} | "
                f"시작 {item['start_measure']}마디 ({item['reason']})"
            )

    if warnings:
        print("\n[주의]")
        for warning in warnings:
            print(f"- {warning}")

    print("\n[저장 파일]")
    print(f"JSON : {json_path}")
    print(f"CSV  : {csv_path}")
    print(f"미배정 이벤트 : {unmapped_path}")
    print(f"시스템 연결표 : {systems_path}")

    if unmapped_count:
        print("\n일부 이벤트가 마디에 배정되지 않았습니다. tab_unmapped_events.csv를 확인하세요.")
        return 2

    if unmapped_techniques:
        print("\n일부 주법 연결이 누락되었습니다. tab_measure_map.json을 확인하세요.")
        return 3

    print("\n모든 프렛 이벤트를 마디에 배정했습니다.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, ValueError, RuntimeError, sqlite3.Error, json.JSONDecodeError) as error:
        print(f"\n[오류] {error}", file=sys.stderr)
        raise SystemExit(1)