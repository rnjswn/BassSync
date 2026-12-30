"""BassSync - 보컬 오선의 음표·가사·쉼표 추출기.

입력:
  - 원본 PDF
  - score_layout_detector.py가 생성한 basssync.db

출력:
  - vocal_extraction.json
  - vocal_notes.csv
  - vocal_lyrics.csv
  - vocal_rests.csv

현재 버전의 범위:
  - PDF의 Maestro 음표 글리프(œ)를 보컬 음표 이벤트로 추출
  - 보컬 오선의 세로 위치를 이용해 트레블 클레프 기준 음이름을 계산
  - 조표 및 음표 바로 앞의 임시표를 반영
  - 글꼴 이름에 의존하지 않고 모든 PDF 텍스트에서 가사 문자를 추출
  - 보컬 오선 간격과 glyph origin 기준선으로 가사 행을 판별
  - 기존 레이아웃 DB의 페이지/시스템/마디 좌표에 연결

주의:
  - 음표의 onset/duration은 이 모듈에서 계산하지 않습니다.
  - 가사 음절과 음표의 1:1 대응도 추측하지 않습니다.
  - 반복기호와 1·2번 엔딩에 따른 실제 재생 순서는 별 모듈에서 처리합니다.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import pymupdf


# -----------------------------------------------------------------------------
# 기본 경로 및 악보 기호 설정
# -----------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PDF = PROJECT_ROOT / "scores" / "Hikoutei(비행정) - 악보바다.pdf"
from paths import DB_PATH as DEFAULT_DB
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "vocal_extraction"

MUSIC_FONT_NAME = "maestro"
NOTEHEAD_GLYPH = "œ"

# Maestro의 PDF 문자 매핑에서 확인한 보컬 쉼표 글리프
REST_GLYPHS = {
    "∑": {"rhythm_type": "full_measure_rest", "duration_beats": None},
    "Œ": {"rhythm_type": "quarter_rest", "duration_beats": 1.0},
    "‰": {"rhythm_type": "eighth_rest", "duration_beats": 0.5},
}

# 트레블 클레프 음자리표의 조표 순서
SHARP_ORDER = ["F", "C", "G", "D", "A", "E", "B"]
FLAT_ORDER = ["B", "E", "A", "D", "G", "C", "F"]

# diatonic index 0 = C0, 1 = D0 ... 6 = B0
LETTERS = ["C", "D", "E", "F", "G", "A", "B"]
NATURAL_SEMITONES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}

# PDF 점 단위 검출 허용오차
HORIZONTAL_LINE_Y_TOLERANCE = 0.8
STAFF_GAP_MIN = 3.5
STAFF_GAP_MAX = 4.8
STAFF_TOP_EXPECTED_OFFSET = 5.0
STAFF_TOP_MAX_ERROR = 2.5
PITCH_POSITION_TOLERANCE_RATIO = 0.30
LYRIC_BASELINE_OFFSET_SPACES = 4.0
LYRIC_BASELINE_TOLERANCE_SPACES = 1.35
LYRIC_ALTERNATIVE_ROW_TOLERANCE_SPACES = 2.8
LYRIC_BASELINE_TOLERANCE_MIN_PT = 2.8
LYRIC_ROW_CLUSTER_TOLERANCE = 1.8
LYRIC_ALLOWED_PUNCTUATION = set("-－–—‐‑'’‘ʼʻ.,!?")
LOCAL_ACCIDENTAL_MAX_X_GAP = 9.5
LOCAL_ACCIDENTAL_MAX_Y_GAP = 4.0


class VocalExtractionError(Exception):
    """보컬 악보 추출 중 발생한 오류."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def as_float(value: Any, field_name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"숫자가 아닌 값입니다: {field_name}={value!r}") from exc


def load_layout_from_database(pdf_path: Path, db_path: Path):
    """PDF 해시가 일치하는 기존 레이아웃과 마디 좌표를 읽기 전용으로 불러온다."""
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF를 찾을 수 없습니다: {pdf_path}")
    if not db_path.exists():
        raise FileNotFoundError(
            f"레이아웃 DB를 찾을 수 없습니다: {db_path}\n"
            "먼저 score_layout_detector.py를 실행하세요."
        )

    pdf_hash = sha256_file(pdf_path)
    db_uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(db_uri, uri=True)
    except sqlite3.Error as exc:
        raise RuntimeError(f"SQLite DB를 열 수 없습니다: {exc}") from exc

    try:
        layout_row = connection.execute(
            "SELECT id, page_count FROM score_layouts WHERE score_hash = ?",
            (pdf_hash,),
        ).fetchone()
        if layout_row is None:
            raise ValueError(
                "PDF 해시와 일치하는 레이아웃이 basssync.db에 없습니다.\n"
                "현재 PDF로 score_layout_detector.py를 먼저 실행하세요."
            )

        layout_id, page_count = int(layout_row[0]), int(layout_row[1])
        system_rows = connection.execute(
            """
            SELECT page_no, system_no, start_measure, measure_count,
                   x0, y0, x1, y1, confidence
            FROM score_systems
            WHERE layout_id = ?
            ORDER BY page_no, system_no
            """,
            (layout_id,),
        ).fetchall()
        measure_rows = connection.execute(
            """
            SELECT measure_no, page_no, system_no, x0, y0, x1, y1
            FROM score_measures
            WHERE layout_id = ?
            ORDER BY measure_no
            """,
            (layout_id,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise RuntimeError(f"레이아웃 DB 조회 실패: {exc}") from exc
    finally:
        connection.close()

    if not system_rows or not measure_rows:
        raise ValueError("DB에 악보 시스템 또는 마디 좌표가 없습니다.")

    systems: list[dict[str, Any]] = []
    systems_by_key: dict[tuple[int, int], dict[str, Any]] = {}
    for row in system_rows:
        system = {
            "page_no": int(row[0]),
            "system_no": int(row[1]),
            "start_measure": int(row[2]),
            "measure_count": int(row[3]),
            "x0": as_float(row[4], "score_systems.x0"),
            "y0": as_float(row[5], "score_systems.y0"),
            "x1": as_float(row[6], "score_systems.x1"),
            "y1": as_float(row[7], "score_systems.y1"),
            "layout_confidence": as_float(row[8], "score_systems.confidence"),
            "measures": [],
        }
        systems.append(system)
        systems_by_key[(system["page_no"], system["system_no"])] = system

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
            raise ValueError(f"{measure['measure_no']}마디의 좌표 범위가 잘못되었습니다.")
        key = (measure["page_no"], measure["system_no"])
        if key not in systems_by_key:
            raise ValueError(f"마디가 존재하지 않는 시스템을 참조합니다: {key}")
        systems_by_key[key]["measures"].append(measure)
        measures.append(measure)

    for system in systems:
        system_measures = sorted(system["measures"], key=lambda item: item["measure_no"])
        if len(system_measures) != system["measure_count"]:
            raise ValueError(
                f"페이지 {system['page_no']} 시스템 {system['system_no']}: "
                f"DB의 마디 수({system['measure_count']})와 실제 행 수({len(system_measures)})가 다릅니다."
            )
        if system_measures and system_measures[0]["measure_no"] != system["start_measure"]:
            raise ValueError(
                f"페이지 {system['page_no']} 시스템 {system['system_no']}: "
                "start_measure와 첫 마디 번호가 다릅니다."
            )
        system["measures"] = system_measures

    expected = list(range(1, len(measures) + 1))
    actual = [item["measure_no"] for item in measures]
    if actual != expected:
        raise ValueError("DB 마디 번호가 1부터 연속적이지 않습니다.")

    return layout_id, page_count, systems, measures, pdf_hash


def get_character_records(page: pymupdf.Page) -> list[dict[str, Any]]:
    """PDF 문자와 각 문자의 실제 출력 기준점(origin), bbox를 보존한다."""
    records: list[dict[str, Any]] = []
    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font = str(span.get("font", ""))
                size = float(span.get("size", 0.0))
                for char_info in span.get("chars", []):
                    char = str(char_info.get("c", ""))
                    bbox = char_info.get("bbox")
                    if not bbox:
                        continue
                    x0, y0, x1, y1 = map(float, bbox)
                    origin = char_info.get("origin")
                    if origin:
                        origin_x, origin_y = map(float, origin)
                    else:
                        origin_x = (x0 + x1) / 2.0
                        origin_y = (y0 + y1) / 2.0
                    records.append({
                        "char": char,
                        "font": font,
                        "font_size": size,
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "x_center": (x0 + x1) / 2.0,
                        "y_center": (y0 + y1) / 2.0,
                        "origin_x": origin_x,
                        "origin_y": origin_y,
                    })
    return records


def extract_horizontal_line_groups(page: pymupdf.Page) -> list[dict[str, float]]:
    """긴 수평 벡터선을 Y 좌표별로 병합한다."""
    raw_lines: list[tuple[float, float, float]] = []
    for drawing in page.get_drawings():
        for item in drawing.get("items", []):
            if not item or item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            dx = abs(float(p2.x) - float(p1.x))
            dy = abs(float(p2.y) - float(p1.y))
            if dy <= 0.6 and dx >= 250.0:
                raw_lines.append((
                    (float(p1.y) + float(p2.y)) / 2.0,
                    min(float(p1.x), float(p2.x)),
                    max(float(p1.x), float(p2.x)),
                ))

    raw_lines.sort(key=lambda item: item[0])
    groups: list[list[tuple[float, float, float]]] = []
    for line in raw_lines:
        if not groups or abs(line[0] - groups[-1][-1][0]) > HORIZONTAL_LINE_Y_TOLERANCE:
            groups.append([line])
        else:
            groups[-1].append(line)

    output: list[dict[str, float]] = []
    for group in groups:
        output.append({
            "y": statistics.mean(item[0] for item in group),
            "x0": min(item[1] for item in group),
            "x1": max(item[2] for item in group),
        })
    return output


def detect_vocal_staff(
    horizontal_groups: list[dict[str, float]],
    system: dict[str, Any],
) -> dict[str, Any]:
    """DB 시스템의 상단과 일치하는 5선 보컬 오선을 찾는다."""
    expected_top = float(system["y0"]) + STAFF_TOP_EXPECTED_OFFSET
    candidates = [
        row for row in horizontal_groups
        if expected_top - STAFF_TOP_MAX_ERROR <= row["y"] <= expected_top + STAFF_TOP_MAX_ERROR + 18.0
        and row["x1"] > system["x0"]
        and row["x0"] < system["x1"]
    ]

    best: tuple[float, list[dict[str, float]]] | None = None
    for start in range(max(0, len(candidates) - 4)):
        group = candidates[start:start + 5]
        if len(group) != 5:
            continue
        ys = [row["y"] for row in group]
        gaps = [ys[index + 1] - ys[index] for index in range(4)]
        if not all(STAFF_GAP_MIN <= gap <= STAFF_GAP_MAX for gap in gaps):
            continue
        if max(row["x0"] for row in group) - min(row["x0"] for row in group) > 1.2:
            continue
        if max(row["x1"] for row in group) - min(row["x1"] for row in group) > 1.2:
            continue
        top_error = abs(ys[0] - expected_top)
        if top_error > STAFF_TOP_MAX_ERROR:
            continue
        if best is None or top_error < best[0]:
            best = (top_error, group)

    if best is None:
        raise VocalExtractionError(
            f"페이지 {system['page_no']} 시스템 {system['system_no']}의 "
            "보컬 5선 오선을 검출하지 못했습니다. 레이아웃 DB와 PDF를 확인하세요."
        )

    group = best[1]
    ys = [float(row["y"]) for row in group]
    gaps = [ys[index + 1] - ys[index] for index in range(4)]
    spacing = statistics.mean(gaps)
    return {
        "top_y": ys[0],
        "bottom_y": ys[-1],
        "line_ys": ys,
        "line_spacing": spacing,
        "diatonic_step_spacing": spacing / 2.0,
        "x0": statistics.mean(row["x0"] for row in group),
        "x1": statistics.mean(row["x1"] for row in group),
        "top_match_error": best[0],
    }


def find_measure_for_x(x: float, measures: list[dict[str, Any]]):
    """해당 X 좌표가 속한 마디를 찾는다. 마디 구간은 [x0, x1)이다."""
    ordered = sorted(measures, key=lambda item: item["x0"])
    for measure in ordered:
        if measure["x0"] - 1e-5 <= x < measure["x1"] - 1e-5:
            return measure
    if ordered and abs(x - ordered[-1]["x1"]) <= 1e-5:
        return ordered[-1]
    return None


def detect_key_signature(
    chars: list[dict[str, Any]],
    staff: dict[str, Any],
) -> dict[str, Any]:
    """시스템 시작부에 반복 인쇄된 조표의 샵/플랫 개수를 읽는다."""
    left = float(staff["x0"])
    top = float(staff["top_y"])
    bottom = float(staff["bottom_y"])
    symbols = [
        char for char in chars
        if char["font"].lower().startswith(MUSIC_FONT_NAME)
        and char["char"] in {"#", "b"}
        and left + 14.0 <= char["x_center"] <= left + 55.0
        and top - 12.0 <= char["origin_y"] <= bottom + 12.0
    ]
    symbols.sort(key=lambda item: item["x_center"])
    sharp_count = sum(1 for item in symbols if item["char"] == "#")
    flat_count = sum(1 for item in symbols if item["char"] == "b")

    if sharp_count and flat_count:
        return {
            "type": "ambiguous",
            "count": None,
            "alterations": {},
            "symbols": [
                {"symbol": item["char"], "x": round(item["x_center"], 3),
                 "y": round(item["origin_y"], 3)}
                for item in symbols
            ],
        }
    if sharp_count:
        if sharp_count > 7:
            key_type, count, alterations = "unknown", sharp_count, {}
        else:
            key_type = "sharps"
            count = sharp_count
            alterations = {letter: 1 for letter in SHARP_ORDER[:sharp_count]}
    elif flat_count:
        if flat_count > 7:
            key_type, count, alterations = "unknown", flat_count, {}
        else:
            key_type = "flats"
            count = flat_count
            alterations = {letter: -1 for letter in FLAT_ORDER[:flat_count]}
    else:
        key_type, count, alterations = "none", 0, {}

    return {
        "type": key_type,
        "count": count,
        "alterations": alterations,
        "symbols": [
            {"symbol": item["char"], "x": round(item["x_center"], 3),
             "y": round(item["origin_y"], 3)}
            for item in symbols
        ],
    }


def pitch_from_staff_position(note_y: float, staff: dict[str, Any]) -> dict[str, Any]:
    """트레블 클레프의 오선 위치에서 자연음 기준 음이름을 계산한다.

    트레블 클레프의 맨 위 선은 F5이고, 각 선/칸 간격은 온음계 한 단계다.
    PyMuPDF의 span bbox 중심은 Maestro 글리프에서 음표 중심이 아니므로,
    실제 글리프 배치 기준점인 rawdict char origin의 Y 좌표를 사용한다.
    """
    half_space = float(staff["diatonic_step_spacing"])
    raw_steps = (float(note_y) - float(staff["top_y"])) / half_space
    steps = int(round(raw_steps))
    residual = abs(raw_steps - steps) * half_space

    # C0=0 ... B0=6. Treble staff top line F5 = 38.
    diatonic_index = 38 - steps
    octave = diatonic_index // 7
    letter = LETTERS[diatonic_index % 7]
    natural_midi = 12 * (octave + 1) + NATURAL_SEMITONES[letter]
    return {
        "staff_step_from_top": steps,
        "staff_step_error_pt": round(residual, 3),
        "pitch_position_confidence": "high" if residual <= half_space * PITCH_POSITION_TOLERANCE_RATIO else "low",
        "note_letter": letter,
        "octave": octave,
        "natural_pitch": f"{letter}{octave}",
        "natural_midi": natural_midi,
    }


def accidental_value(symbol: str) -> int:
    return {"#": 1, "b": -1, "n": 0}[symbol]


def accidental_suffix(value: int) -> str:
    if value > 0:
        return "#" * value
    if value < 0:
        return "b" * abs(value)
    return ""


def detect_local_accidental(
    note: dict[str, Any],
    accidental_chars: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """음표 바로 앞에 인쇄된 임시표(#, b, n)를 X/Y 거리로 연결한다."""
    candidates = []
    for char in accidental_chars:
        dx = float(note["x_center"]) - float(char["x_center"])
        dy = abs(float(note["note_y"]) - float(char["origin_y"]))
        if 0.2 <= dx <= LOCAL_ACCIDENTAL_MAX_X_GAP and dy <= LOCAL_ACCIDENTAL_MAX_Y_GAP:
            candidates.append((dx, dy, char))
    if not candidates:
        return None
    dx, dy, selected = min(candidates, key=lambda item: (item[0], item[1]))
    return {
        "symbol": selected["char"],
        "x": round(float(selected["x_center"]), 3),
        "y": round(float(selected["origin_y"]), 3),
        "x_gap": round(dx, 3),
        "y_gap": round(dy, 3),
    }


def extract_notes(
    chars: list[dict[str, Any]],
    staff: dict[str, Any],
    key_signature: dict[str, Any],
    measures: list[dict[str, Any]],
    page_no: int,
    system_no: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Maestro notehead 글리프와 음표 앞의 임시표를 추출한다."""
    top = float(staff["top_y"])
    bottom = float(staff["bottom_y"])
    left = float(staff["x0"])
    right = float(staff["x1"])

    note_chars = [
        char for char in chars
        if char["font"].lower().startswith(MUSIC_FONT_NAME)
        and char["char"] == NOTEHEAD_GLYPH
        and left - 3.0 <= char["x_center"] <= right + 3.0
        and top - 25.0 <= char["origin_y"] <= bottom + 25.0
    ]
    accidental_chars = [
        char for char in chars
        if char["font"].lower().startswith(MUSIC_FONT_NAME)
        and char["char"] in {"#", "b", "n"}
        and left + 52.0 < char["x_center"] <= right + 2.0
        and top - 25.0 <= char["origin_y"] <= bottom + 25.0
    ]
    note_chars.sort(key=lambda item: (item["x_center"], item["origin_y"]))

    notes: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []
    accidental_state_by_measure: dict[int, dict[tuple[str, int], int]] = defaultdict(dict)
    note_index_by_measure: dict[int, int] = defaultdict(int)

    for char in note_chars:
        x_center = float(char["x_center"])
        note_y = float(char["origin_y"])
        measure = find_measure_for_x(x_center, measures)
        base = {
            "page_no": page_no,
            "score_system_no": system_no,
            "glyph": NOTEHEAD_GLYPH,
            "x_center": round(x_center, 3),
            "y_center": round(note_y, 3),
            "bbox": [round(char[k], 3) for k in ("x0", "y0", "x1", "y1")],
            "font": char["font"],
        }
        if measure is None:
            unassigned.append(base | {"reason": "x_outside_measure_bounds"})
            continue

        measure_no = int(measure["measure_no"])
        note_index_by_measure[measure_no] += 1
        pitch = pitch_from_staff_position(note_y, staff)
        letter = pitch["note_letter"]
        octave = int(pitch["octave"])
        key_alteration = int(key_signature.get("alterations", {}).get(letter, 0))

        local_accidental = detect_local_accidental(char | {"note_y": note_y}, accidental_chars)
        state_key = (letter, octave)
        if local_accidental is not None:
            effective_alteration = accidental_value(local_accidental["symbol"])
            accidental_state_by_measure[measure_no][state_key] = effective_alteration
            accidental_source = "local_accidental"
        elif state_key in accidental_state_by_measure[measure_no]:
            effective_alteration = accidental_state_by_measure[measure_no][state_key]
            accidental_source = "measure_accidental_state"
        else:
            effective_alteration = key_alteration
            accidental_source = "key_signature" if key_alteration else "natural_default"

        midi_pitch = int(pitch["natural_midi"]) + effective_alteration
        pitch_name = letter + accidental_suffix(effective_alteration) + str(octave)
        notes.append({
            "note_id": f"p{page_no}_s{system_no}_m{measure_no}_v{note_index_by_measure[measure_no]:03d}",
            "measure_no": measure_no,
            "measure_index_in_system": measure_no - int(measures[0]["measure_no"]) + 1,
            **base,
            **pitch,
            "key_signature_alteration": key_alteration,
            "printed_accidental": local_accidental["symbol"] if local_accidental else None,
            "accidental_source": accidental_source,
            "effective_alteration": effective_alteration,
            "pitch": pitch_name,
            "midi_pitch": midi_pitch,
            "duration_beats": None,
            "onset_beat_in_measure": None,
            "timing_status": "not_analyzed",
        })

    return notes, unassigned


def is_lyric_character(char: str) -> bool:
    """글꼴과 무관하게 가사에 사용할 수 있는 문자 유형인지 판별한다."""
    if not char or char.isspace():
        return False
    if char in LYRIC_ALLOWED_PUNCTUATION:
        return True
    # 라틴 문자, 한글, 가나, 한자 등 유니코드 문자 지원.
    return any(ch.isalpha() for ch in char)


def cluster_lyric_rows(lyric_chars: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """PDF glyph origin의 기준선 Y를 사용해 가사를 행 단위로 그룹화한다."""
    ordered = sorted(
        lyric_chars,
        key=lambda item: (float(item["origin_y"]), float(item["x_center"])),
    )
    rows: list[list[dict[str, Any]]] = []
    for char in ordered:
        if not rows:
            rows.append([char])
            continue
        current_y = statistics.median(float(item["origin_y"]) for item in rows[-1])
        if abs(float(char["origin_y"]) - current_y) <= LYRIC_ROW_CLUSTER_TOLERANCE:
            rows[-1].append(char)
        else:
            rows.append([char])
    for row in rows:
        row.sort(key=lambda item: float(item["x_center"]))
    return rows


def extract_lyrics(
    chars: list[dict[str, Any]],
    staff: dict[str, Any],
    measures: list[dict[str, Any]],
    page_no: int,
    system_no: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """모든 글꼴의 PDF 텍스트 중 보컬 오선 아래 가사 기준선에 있는 문자를 추출한다.

    글꼴 이름은 PDF 제작 도구/악보마다 달라지므로 필터로 사용하지 않는다.
    오선 간격으로 주 가사 기준선을 예측하고, 그 아래에 추가로 인쇄된 대안 가사
    행도 별도 후보로 수집한다. char origin·문자 유형·glyph 크기를 함께 검사해
    코드 기호, TAB 주법 표기, 음표 glyph가 가사로 섞이는 것을 제한한다.
    """
    bottom = float(staff["bottom_y"])
    left = float(staff["x0"])
    right = float(staff["x1"])
    line_spacing = float(staff["line_spacing"])
    if not math.isfinite(line_spacing) or line_spacing <= 0:
        raise VocalExtractionError(
            f"페이지 {page_no} 시스템 {system_no}: 보컬 오선 간격이 유효하지 않습니다."
        )

    # 현재 검증한 두 악보에서 가사 기준선은 오선 하단에서 약 4개 오선 간격 아래.
    expected_baseline = bottom + line_spacing * LYRIC_BASELINE_OFFSET_SPACES
    baseline_tolerance = max(
        LYRIC_BASELINE_TOLERANCE_MIN_PT,
        line_spacing * LYRIC_ALTERNATIVE_ROW_TOLERANCE_SPACES,
    )
    primary_baseline_tolerance = max(
        LYRIC_BASELINE_TOLERANCE_MIN_PT,
        line_spacing * LYRIC_BASELINE_TOLERANCE_SPACES,
    )

    lyric_chars: list[dict[str, Any]] = []
    for char in chars:
        if not is_lyric_character(str(char.get("char", ""))):
            continue
        x_center = float(char["x_center"])
        origin_y = float(char["origin_y"])
        if not (left - 5.0 <= x_center <= right + 5.0):
            continue
        if abs(origin_y - expected_baseline) > baseline_tolerance:
            continue

        # 비정상적으로 큰 glyph bbox는 악보 기호/음표 glyph일 가능성이 높다.
        # 특정 폰트 이름은 검사하지 않고 PDF가 제공한 glyph 기하만 사용한다.
        glyph_height = max(0.0, float(char["y1"]) - float(char["y0"]))
        font_size = max(0.1, float(char.get("font_size", 0.0)))
        if glyph_height > font_size * 1.9:
            continue
        lyric_chars.append(char)

    output: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []
    rows = cluster_lyric_rows(lyric_chars)
    accepted_rows: list[list[dict[str, Any]]] = []
    for row in rows:
        row_baseline = statistics.median(float(item["origin_y"]) for item in row)
        distance = abs(row_baseline - expected_baseline)
        # 첫 번째 가사 행은 "oh"처럼 짧아도 허용한다.
        # 다른 기준선의 대안 가사는 실제 가사 행인지 확인할 수 있도록
        # 최소 4글자를 요구해 H/j 같은 짧은 주법 표기를 제외한다.
        if distance <= primary_baseline_tolerance:
            if len(row) >= 2:
                accepted_rows.append(row)
        elif distance <= baseline_tolerance and len(row) >= 4:
            accepted_rows.append(row)

    for line_index, row in enumerate(accepted_rows, start=1):
        line_id = f"p{page_no}_s{system_no}_lyric{line_index}"
        char_index = 0
        for char in row:
            x_center = float(char["x_center"])
            measure = find_measure_for_x(x_center, measures)
            base = {
                "page_no": page_no,
                "score_system_no": system_no,
                "lyric_line_id": line_id,
                "lyric_line_index": line_index,
                "char": char["char"],
                "x_center": round(x_center, 3),
                "y_center": round(float(char["y_center"]), 3),
                "bbox": [round(char[k], 3) for k in ("x0", "y0", "x1", "y1")],
                "font": char["font"],
            }
            if measure is None:
                unassigned.append(base | {"reason": "x_outside_measure_bounds"})
                continue
            char_index += 1
            measure_no = int(measure["measure_no"])
            output.append({
                "lyric_event_id": f"{line_id}_c{char_index:03d}",
                "measure_no": measure_no,
                "measure_index_in_system": measure_no - int(measures[0]["measure_no"]) + 1,
                "char_index_in_line": char_index,
                **base,
                "syllable_timing_status": "not_analyzed",
            })
    return output, unassigned


def extract_rests(
    chars: list[dict[str, Any]],
    staff: dict[str, Any],
    measures: list[dict[str, Any]],
    page_no: int,
    system_no: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    top = float(staff["top_y"])
    bottom = float(staff["bottom_y"])
    left = float(staff["x0"])
    right = float(staff["x1"])
    candidates = [
        char for char in chars
        if char["font"].lower().startswith(MUSIC_FONT_NAME)
        and char["char"] in REST_GLYPHS
        and left - 3.0 <= char["x_center"] <= right + 3.0
        and top - 8.0 <= char["origin_y"] <= bottom + 8.0
    ]

    rests: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []
    for index, char in enumerate(sorted(candidates, key=lambda item: item["x_center"]), start=1):
        measure = find_measure_for_x(float(char["x_center"]), measures)
        glyph_data = REST_GLYPHS[char["char"]]
        event = {
            "rest_id": f"p{page_no}_s{system_no}_rest{index:03d}",
            "page_no": page_no,
            "score_system_no": system_no,
            "glyph": char["char"],
            "x_center": round(float(char["x_center"]), 3),
            "y_center": round(float(char["origin_y"]), 3),
            "rhythm_type": glyph_data["rhythm_type"],
            "duration_beats": glyph_data["duration_beats"],
        }
        if measure is None:
            unassigned.append(event | {"reason": "x_outside_measure_bounds"})
        else:
            rests.append(event | {"measure_no": int(measure["measure_no"])})
    return rests, unassigned


def build_extraction(
    pdf_path: Path,
    layout_id: int,
    page_count: int,
    systems: list[dict[str, Any]],
    measures: list[dict[str, Any]],
    pdf_hash: str,
) -> dict[str, Any]:
    measures_by_system: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for measure in measures:
        measures_by_system[(int(measure["page_no"]), int(measure["system_no"]))].append(measure)

    output_systems: list[dict[str, Any]] = []
    all_notes: list[dict[str, Any]] = []
    all_lyrics: list[dict[str, Any]] = []
    all_rests: list[dict[str, Any]] = []
    unassigned_notes: list[dict[str, Any]] = []
    unassigned_lyrics: list[dict[str, Any]] = []
    unassigned_rests: list[dict[str, Any]] = []

    with pymupdf.open(pdf_path) as pdf:
        if len(pdf) != page_count:
            raise ValueError(f"PDF 페이지 수 불일치: DB={page_count}, PDF={len(pdf)}")

        page_chars = {
            page_no: get_character_records(pdf[page_no - 1])
            for page_no in range(1, len(pdf) + 1)
        }
        horizontal_groups = {
            page_no: extract_horizontal_line_groups(pdf[page_no - 1])
            for page_no in range(1, len(pdf) + 1)
        }

        for system in systems:
            page_no = int(system["page_no"])
            system_no = int(system["system_no"])
            system_measures = sorted(
                measures_by_system[(page_no, system_no)],
                key=lambda item: int(item["measure_no"]),
            )
            chars = page_chars[page_no]
            staff = detect_vocal_staff(horizontal_groups[page_no], system)
            key_signature = detect_key_signature(chars, staff)

            notes, missing_notes = extract_notes(
                chars, staff, key_signature, system_measures, page_no, system_no
            )
            lyrics, missing_lyrics = extract_lyrics(
                chars, staff, system_measures, page_no, system_no
            )
            rests, missing_rests = extract_rests(
                chars, staff, system_measures, page_no, system_no
            )

            per_measure: list[dict[str, Any]] = []
            for measure in system_measures:
                number = int(measure["measure_no"])
                measure_notes = [item for item in notes if item["measure_no"] == number]
                measure_lyrics = [item for item in lyrics if item["measure_no"] == number]
                measure_rests = [item for item in rests if item["measure_no"] == number]
                per_measure.append({
                    "measure_no": number,
                    "page_no": page_no,
                    "score_system_no": system_no,
                    "x0": round(float(measure["x0"]), 3),
                    "x1": round(float(measure["x1"]), 3),
                    "notes": measure_notes,
                    "lyrics": measure_lyrics,
                    "rests": measure_rests,
                })

            system_output = {
                "page_no": page_no,
                "score_system_no": system_no,
                "start_measure": int(system["start_measure"]),
                "measure_count": int(system["measure_count"]),
                "layout_confidence": round(float(system["layout_confidence"]), 4),
                "vocal_staff": {
                    "top_y": round(staff["top_y"], 3),
                    "bottom_y": round(staff["bottom_y"], 3),
                    "line_ys": [round(y, 3) for y in staff["line_ys"]],
                    "line_spacing": round(staff["line_spacing"], 3),
                    "diatonic_step_spacing": round(staff["diatonic_step_spacing"], 3),
                    "x0": round(staff["x0"], 3),
                    "x1": round(staff["x1"], 3),
                },
                "key_signature": key_signature,
                "note_count": len(notes),
                "lyric_char_count": len(lyrics),
                "lyric_line_count": len({item["lyric_line_id"] for item in lyrics}),
                "rest_count": len(rests),
                "measures": per_measure,
            }
            output_systems.append(system_output)
            all_notes.extend(notes)
            all_lyrics.extend(lyrics)
            all_rests.extend(rests)
            unassigned_notes.extend(missing_notes)
            unassigned_lyrics.extend(missing_lyrics)
            unassigned_rests.extend(missing_rests)

    return {
        "schema_version": "1.0",
        "source_pdf": pdf_path.name,
        "source_pdf_sha256": pdf_hash,
        "layout_id": layout_id,
        "page_count": page_count,
        "system_count": len(output_systems),
        "printed_measure_count": len(measures),
        "clef_assumption": "treble",
        "note_pitch_method": "Maestro notehead glyph origin Y mapped to treble staff positions",
        "lyric_method": "PDF character extraction independent of font name; glyph origin aligned to vocal-staff-relative lyric baseline",
        "counts": {
            "note_events": len(all_notes),
            "lyric_characters": len(all_lyrics),
            "lyric_lines": len({item["lyric_line_id"] for item in all_lyrics}),
            "rest_events": len(all_rests),
            "unassigned_note_events": len(unassigned_notes),
            "unassigned_lyric_characters": len(unassigned_lyrics),
            "unassigned_rest_events": len(unassigned_rests),
        },
        "limitations": [
            "음표의 onset/duration은 아직 분석하지 않았습니다.",
            "가사 음절과 보컬 음표의 일대일 대응은 추정하지 않았습니다.",
            "가사는 글꼴 이름에 의존하지 않고 보컬 오선 간격과 PDF glyph origin 기준선으로 추출합니다.",
            "가사 후보의 문자 유형과 glyph bbox를 확인하며, 음표/주법 glyph는 가사 기준선 조건에서 제외합니다.",
            "가사 기준선은 보컬 오선 하단에서 4개 오선 간격 아래를 기본값으로 사용합니다.",
            "반복기호와 엔딩에 따른 실제 연주 순서는 아직 적용하지 않았습니다.",
            "음이름은 트레블 클레프를 가정하고 오선의 수직 위치로 계산했습니다.",
        ],
        "systems": output_systems,
        "note_events": all_notes,
        "lyric_events": all_lyrics,
        "rest_events": all_rests,
        "unassigned": {
            "notes": unassigned_notes,
            "lyrics": unassigned_lyrics,
            "rests": unassigned_rests,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="PDF 보컬 오선의 음표·가사·쉼표를 추출합니다."
    )
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF, help="원본 PDF 경로")
    parser.add_argument("--database", type=Path, default=DEFAULT_DB, help="basssync.db 경로")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="출력 폴더")
    args = parser.parse_args()

    pdf_path = args.pdf.expanduser().resolve()
    db_path = args.database.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()

    print("=" * 68)
    print("BassSync - 보컬 음표 및 가사 추출")
    print("=" * 68)
    print(f"PDF       : {pdf_path}")
    print(f"DB        : {db_path}")
    print(f"출력 폴더 : {output_dir}")

    layout_id, page_count, systems, measures, pdf_hash = load_layout_from_database(
        pdf_path, db_path
    )
    print(f"레이아웃 ID: {layout_id}")
    print(f"페이지 수  : {page_count}")
    print(f"시스템 수  : {len(systems)}")
    print(f"인쇄 마디  : {len(measures)}")

    result = build_extraction(
        pdf_path, layout_id, page_count, systems, measures, pdf_hash
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "vocal_extraction.json"
    notes_csv_path = output_dir / "vocal_notes.csv"
    lyrics_csv_path = output_dir / "vocal_lyrics.csv"
    rests_csv_path = output_dir / "vocal_rests.csv"

    temp_path = json_path.with_suffix(".json.tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
    temp_path.replace(json_path)

    note_fields = [
        "note_id", "measure_no", "page_no", "score_system_no", "x_center", "y_center",
        "note_letter", "octave", "natural_pitch", "printed_accidental",
        "accidental_source", "effective_alteration", "pitch", "midi_pitch",
        "staff_step_from_top", "staff_step_error_pt", "pitch_position_confidence",
        "duration_beats", "onset_beat_in_measure", "timing_status",
    ]
    lyric_fields = [
        "lyric_event_id", "measure_no", "page_no", "score_system_no",
        "lyric_line_id", "lyric_line_index", "char_index_in_line", "char",
        "x_center", "y_center", "syllable_timing_status",
    ]
    rest_fields = [
        "rest_id", "measure_no", "page_no", "score_system_no", "glyph",
        "x_center", "y_center", "rhythm_type", "duration_beats",
    ]
    write_csv(notes_csv_path, result["note_events"], note_fields)
    write_csv(lyrics_csv_path, result["lyric_events"], lyric_fields)
    write_csv(rests_csv_path, result["rest_events"], rest_fields)

    print("\n[추출 결과]")
    print(f"보컬 음표 글리프 : {result['counts']['note_events']}")
    print(f"가사 문자        : {result['counts']['lyric_characters']}")
    print(f"가사 행          : {result['counts']['lyric_lines']}")
    print(f"보컬 쉼표        : {result['counts']['rest_events']}")
    print(f"마디 미배정 음표 : {result['counts']['unassigned_note_events']}")
    print(f"마디 미배정 가사 : {result['counts']['unassigned_lyric_characters']}")
    print(f"마디 미배정 쉼표 : {result['counts']['unassigned_rest_events']}")

    print("\n[시스템별 결과]")
    for system in result["systems"]:
        key = system["key_signature"]
        if key["type"] == "sharps":
            key_label = f"샵 {key['count']}개"
        elif key["type"] == "flats":
            key_label = f"플랫 {key['count']}개"
        else:
            key_label = key["type"]
        print(
            f"페이지 {system['page_no']} / 시스템 {system['score_system_no']} / "
            f"{system['start_measure']}~"
            f"{system['start_measure'] + system['measure_count'] - 1}마디 | "
            f"음표 {system['note_count']} | 가사 {system['lyric_char_count']}자 "
            f"({system['lyric_line_count']}행) | 쉼표 {system['rest_count']} | {key_label}"
        )

    print("\n[저장 파일]")
    print(f"JSON : {json_path}")
    print(f"음표 : {notes_csv_path}")
    print(f"가사 : {lyrics_csv_path}")
    print(f"쉼표 : {rests_csv_path}")
    print("\n주의: 이번 버전은 추출 단계입니다. 음표 타이밍 및 반복 연주 순서는 아직 계산하지 않습니다.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"\n[오류] {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
