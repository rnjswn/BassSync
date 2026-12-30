from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPen,
)


# ============================================================
# BassSync - PDF 벡터 분석 결과를 이용한 신규 TAB 렌더러
#
# 입력:
#   tab_measure_map.json : 마디별 프렛 이벤트와 PDF 좌표
#   tab_timing.json      : 이벤트별 리듬 슬롯 / 타이밍
#   score_viewer metadata: 기존 전체 악보 이미지의 마디별 X 좌표
#
# 출력:
#   tab_strip.png              흰 배경 TAB 이미지
#   tab_overlay.png            투명 배경 TAB 오버레이 (1회차)
#   tab_overlay_pass2.png      투명 배경 TAB 오버레이 (2회차 <2x>, 해당 시)
#   tab_preview_*.png          지정 구간 미리보기
#   tab_event_positions.json   이벤트 ID -> 이미지 픽셀 좌표
# ============================================================

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_PDF = (
    PROJECT_ROOT
    / "scores"
    / "sample_score.pdf"
)
DEFAULT_TIMING_JSON = PROJECT_ROOT / "tab_timing" / "tab_timing.json"
DEFAULT_MAP_JSON = (
    PROJECT_ROOT
    / "tab_measure_mapping"
    / "tab_measure_map.json"
)
DEFAULT_CACHE_DIR = PROJECT_ROOT / "cache"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "tab_rendering"

# TAB 현의 위->아래 순서. PDF의 string_name을 기준으로 배치한다.
STRING_ORDER = ("G", "D", "A", "E")
STRING_TO_ROW = {name: index for index, name in enumerate(STRING_ORDER)}

# 렌더링 세부 설정 (픽셀 단위, 기준 scale=2.0)
LINE_WIDTH_PX = 1.15
BARLINE_WIDTH_PX = 1.2
FRET_FONT_BASE_PX = 13.5
TECHNIQUE_FONT_BASE_PX = 9.5
FRET_BOX_HORIZONTAL_PADDING_PX = 3.0
FRET_BOX_VERTICAL_PADDING_PX = 0.5


class TabRenderError(RuntimeError):
    """TAB 렌더링 입력 또는 좌표를 검증할 수 없을 때 발생."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path, label: str) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"{label} 파일을 찾을 수 없습니다: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TabRenderError(f"{label} JSON을 읽을 수 없습니다: {exc}") from exc
    if not isinstance(data, dict):
        raise TabRenderError(f"{label} JSON의 최상위 구조가 객체가 아닙니다.")
    return data


def finite_number(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TabRenderError(f"{label} 값이 숫자가 아닙니다: {value!r}") from exc
    if not math.isfinite(number):
        raise TabRenderError(f"{label} 값이 유효하지 않습니다: {value!r}")
    return number


def resolve_score_metadata(
    pdf_path: Path,
    scale: float,
    explicit_path: Path | None,
) -> Path:
    """score_viewer.py가 생성한 동일 스케일의 metadata JSON을 찾는다."""
    if explicit_path is not None:
        path = explicit_path.resolve()
        if not path.exists():
            raise FileNotFoundError(f"악보 좌표 metadata를 찾을 수 없습니다: {path}")
        return path

    score_hash = sha256_file(pdf_path)
    scale_key = str(scale).replace(".", "_")
    expected = DEFAULT_CACHE_DIR / f"score_strip_{score_hash}_{scale_key}.json"
    if expected.exists():
        return expected

    matches = sorted(
        DEFAULT_CACHE_DIR.glob(f"score_strip_{score_hash}_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ) if DEFAULT_CACHE_DIR.exists() else []

    if matches:
        raise TabRenderError(
            "PDF 해시는 일치하는 score_viewer metadata를 찾았지만 렌더링 배율이 다릅니다.\n"
            f"요청 배율: {scale}\n"
            f"발견 파일: {matches[0]}\n"
            "score_viewer.py와 tab_renderer.py에 같은 --scale 값을 사용하세요."
        )

    raise FileNotFoundError(
        "score_viewer.py의 좌표 metadata를 찾을 수 없습니다.\n"
        f"기대 경로: {expected}\n"
        "먼저 score_viewer.py를 실행해 전체 악보를 생성하세요."
    )


def normalize_measure_positions(raw: Any) -> dict[int, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise TabRenderError("score metadata에 measure_positions 객체가 없습니다.")

    positions: dict[int, dict[str, Any]] = {}
    for key, value in raw.items():
        try:
            measure_no = int(key)
        except (TypeError, ValueError) as exc:
            raise TabRenderError(f"마디 좌표의 마디 번호가 잘못되었습니다: {key!r}") from exc
        if not isinstance(value, dict):
            raise TabRenderError(f"{measure_no}마디 좌표가 객체가 아닙니다.")

        left = finite_number(value.get("left"), f"{measure_no}마디 left")
        right = finite_number(value.get("right"), f"{measure_no}마디 right")
        if right <= left:
            raise TabRenderError(f"{measure_no}마디의 좌우 좌표가 잘못되었습니다.")

        positions[measure_no] = {
            **value,
            "left": left,
            "right": right,
            "width": right - left,
            "page_no": int(value.get("page_no", 0)),
            "system_no": int(value.get("system_no", 0)),
        }

    if not positions:
        raise TabRenderError("악보 metadata에 마디 좌표가 없습니다.")

    expected = list(range(1, len(positions) + 1))
    if sorted(positions) != expected:
        raise TabRenderError("악보 metadata의 마디 번호가 1부터 연속적이지 않습니다.")

    return positions


def get_seconds_per_beat(timing_data: dict[str, Any]) -> float:
    """타이밍 JSON의 1박 길이를 초 단위로 반환한다."""
    value = timing_data.get("seconds_per_quarter_beat")
    if value is not None:
        seconds = finite_number(value, "seconds_per_quarter_beat")
        if seconds > 0:
            return seconds

    bpm = finite_number(timing_data.get("tempo_bpm", 0), "tempo_bpm")
    if bpm <= 0:
        raise TabRenderError("타이밍 JSON에 유효한 BPM 또는 1박 길이가 없습니다.")
    return 60.0 / bpm


def build_measure_timing_index(
    timing_data: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    """마디별 시작/종료 시각과 TAB 존재 여부를 조회할 수 있도록 정리한다."""
    seconds_per_beat = get_seconds_per_beat(timing_data)
    result: dict[int, dict[str, Any]] = {}

    for measure in timing_data.get("measures", []):
        measure_no = int(measure["measure_no"])
        if measure_no in result:
            raise TabRenderError(f"타이밍 JSON에 {measure_no}마디가 중복되어 있습니다.")

        start_seconds = finite_number(
            measure.get("start_seconds"),
            f"{measure_no}마디 start_seconds",
        )
        duration_beats = finite_number(
            measure.get("measure_duration_beats", measure.get("time_signature_beats")),
            f"{measure_no}마디 measure_duration_beats",
        )
        if duration_beats <= 0:
            raise TabRenderError(f"{measure_no}마디의 박자 길이가 0 이하입니다.")

        duration_seconds = duration_beats * seconds_per_beat
        result[measure_no] = {
            "measure_no": measure_no,
            "page_no": measure.get("page_no"),
            "score_system_no": measure.get("score_system_no"),
            "start_beat": measure.get("start_beat"),
            "start_seconds": start_seconds,
            "duration_beats": duration_beats,
            "duration_seconds": duration_seconds,
            "end_seconds": start_seconds + duration_seconds,
            "time_signature_beats": measure.get("time_signature_beats"),
            "has_tab_staff": measure.get("has_tab_staff"),
            "timing_status": measure.get("timing_status", "unknown"),
            "event_count": int(measure.get("event_count", 0) or 0),
            "rest_count": int(measure.get("rest_count", 0) or 0),
        }

    if not result:
        raise TabRenderError("타이밍 JSON에 마디 데이터가 없습니다.")

    expected = list(range(1, len(result) + 1))
    if sorted(result) != expected:
        raise TabRenderError("타이밍 JSON의 마디 번호가 1부터 연속적이지 않습니다.")

    ordered = [result[number] for number in expected]
    for previous, current in zip(ordered, ordered[1:]):
        if current["start_seconds"] <= previous["start_seconds"]:
            raise TabRenderError("타이밍 JSON의 마디 시작 시간이 오름차순이 아닙니다.")
        if abs(current["start_seconds"] - previous["end_seconds"]) > 0.03:
            raise TabRenderError(
                f"{previous['measure_no']}마디 종료 시간과 "
                f"{current['measure_no']}마디 시작 시간이 이어지지 않습니다. "
                f"이전 종료={previous['end_seconds']:.3f}초, "
                f"다음 시작={current['start_seconds']:.3f}초"
            )

    return result


def build_timing_index(timing_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """event_id를 절대 재생 시간과 연결하는 이벤트별 타이밍 역색인을 만든다 (1회차 + <2x> 대안 포함)."""
    seconds_per_beat = get_seconds_per_beat(timing_data)
    measure_index = build_measure_timing_index(timing_data)
    result: dict[str, dict[str, Any]] = {}

    def _index_items(
        measure_no: int,
        measure_timing: dict[str, Any],
        items: list[dict[str, Any]],
        pass_no: int,
        has_tab_staff: Any,
        timing_status: str,
    ) -> None:
        measure_start = measure_timing["start_seconds"]
        for item_index, item in enumerate(items, start=1):
            onset_beat = finite_number(
                item.get("onset_beat", 0.0),
                f"{measure_no}마디({pass_no}회차) item {item_index} onset_beat",
            )
            duration_beats = finite_number(
                item.get("duration_beats", 0.0),
                f"{measure_no}마디({pass_no}회차) item {item_index} duration_beats",
            )
            if onset_beat < 0 or duration_beats <= 0:
                raise TabRenderError(
                    f"{measure_no}마디({pass_no}회차) item {item_index}의 리듬 범위가 잘못되었습니다."
                )

            slot_start_seconds = measure_start + onset_beat * seconds_per_beat
            duration_seconds = duration_beats * seconds_per_beat
            slot_end_seconds = slot_start_seconds + duration_seconds
            event_ids = [str(value) for value in item.get("event_ids", [])]
            slot_type = item.get("slot_type")
            kind = item.get("kind")
            is_shared_hammer_on_eighth = (
                slot_type == "hammer_on_eighth_slot" and len(event_ids) > 1
            )

            common = {
                "measure_no": measure_no,
                "pass_no": pass_no,
                "measure_start_seconds": measure_start,
                "measure_end_seconds": measure_timing["end_seconds"],
                "kind": kind,
                "slot_type": slot_type,
                "onset_beat": onset_beat,
                "duration_beats": duration_beats,
                "onset_seconds": slot_start_seconds,
                "slot_start_seconds": slot_start_seconds,
                "slot_end_seconds": slot_end_seconds,
                "duration_seconds": duration_seconds,
                "attack_seconds": None if kind == "tie_continuation" else slot_start_seconds,
                "is_attack": kind != "tie_continuation",
                "hammer_on_link_id": item.get("hammer_on_link_id"),
                "tie_chain_id": item.get("tie_chain_id"),
                "tie_chain_start_event_id": item.get("tie_chain_start_event_id"),
                "sustain_duration_beats": item.get("sustain_duration_beats"),
                "slot_event_ids": event_ids,
                "slot_event_count": len(event_ids),
                "is_shared_slot": len(event_ids) > 1,
                "is_shared_hammer_on_eighth_slot": is_shared_hammer_on_eighth,
                "exact_intra_slot_transition_known": not is_shared_hammer_on_eighth,
                "has_tab_staff": has_tab_staff,
                "timing_status": timing_status,
            }

            for event_id in event_ids:
                if not event_id:
                    raise TabRenderError(f"{measure_no}마디에 빈 event_id가 있습니다.")
                if event_id in result:
                    raise TabRenderError(f"타이밍 JSON에서 event_id가 중복됩니다: {event_id}")
                result[event_id] = common.copy()

    for measure in timing_data.get("measures", []):
        measure_no = int(measure["measure_no"])
        measure_timing = measure_index[measure_no]
        _index_items(
            measure_no,
            measure_timing,
            measure.get("items", []),
            1,
            measure.get("has_tab_staff"),
            measure.get("timing_status", "unknown"),
        )
        for alt_key, alt_measure in sorted(
            (measure.get("alt_passes") or {}).items(), key=lambda kv: int(kv[0])
        ):
            if not isinstance(alt_measure, dict):
                continue
            _index_items(
                measure_no,
                measure_timing,
                alt_measure.get("items", []),
                int(alt_key),
                alt_measure.get("has_tab_staff", measure.get("has_tab_staff")),
                alt_measure.get("timing_status", "unknown"),
            )

    for chain in timing_data.get("tie_chains", []):
        start_event_id = str(chain.get("start_event_id", ""))
        start_entry = result.get(start_event_id)
        if not start_event_id or start_entry is None:
            raise TabRenderError(f"타이 체인의 시작 이벤트를 찾을 수 없습니다: {start_event_id!r}")

        chain_duration_beats = finite_number(
            chain.get("duration_beats"),
            f"타이 체인 {chain.get('tie_chain_id')} duration_beats",
        )
        chain_start_seconds = float(start_entry["onset_seconds"])
        chain_end_seconds = chain_start_seconds + chain_duration_beats * seconds_per_beat
        chain_id = str(chain.get("tie_chain_id", ""))

        for event_id_value in chain.get("event_ids", []):
            event_id = str(event_id_value)
            entry = result.get(event_id)
            if entry is None:
                raise TabRenderError(f"타이 체인 {chain_id}에 타이밍 이벤트가 없습니다: {event_id}")
            entry["tie_chain_id"] = chain_id or entry.get("tie_chain_id")
            entry["tie_chain_start_event_id"] = start_event_id
            entry["tie_chain_start_seconds"] = chain_start_seconds
            entry["tie_chain_end_seconds"] = chain_end_seconds
            entry["tie_chain_duration_beats"] = chain_duration_beats
            entry["tie_role"] = "start" if event_id == start_event_id else "continuation"
            entry["sustain_end_seconds"] = chain_end_seconds
            if event_id != start_event_id:
                entry["is_attack"] = False
                entry["attack_seconds"] = None

    for entry in result.values():
        if entry.get("sustain_end_seconds") is None:
            entry["sustain_end_seconds"] = entry["slot_end_seconds"]
        entry["active_end_seconds"] = entry["slot_end_seconds"]

    return result


def get_event_x_center(event: dict[str, Any]) -> float:
    if event.get("x_center") is not None:
        return finite_number(event["x_center"], "이벤트 x_center")

    bbox = event.get("bbox")
    if isinstance(bbox, dict) and bbox.get("x0") is not None and bbox.get("x1") is not None:
        x0 = finite_number(bbox["x0"], "이벤트 bbox.x0")
        x1 = finite_number(bbox["x1"], "이벤트 bbox.x1")
        return (x0 + x1) / 2.0

    raise TabRenderError(
        f"이벤트 {event.get('event_id', '<unknown>')}에 x_center 또는 bbox 좌표가 없습니다."
    )


def get_string_name(event: dict[str, Any]) -> str:
    value = event.get("string_name")
    if value is None:
        raise TabRenderError(
            f"이벤트 {event.get('event_id', '<unknown>')}에 string_name이 없습니다. "
            "현 순서를 임의로 추측하지 않도록 렌더링을 중단했습니다."
        )
    name = str(value).strip().upper().replace("현", "")
    if name not in STRING_TO_ROW:
        raise TabRenderError(
            f"지원하지 않는 현 이름입니다: {value!r}. 지원 현: {', '.join(STRING_ORDER)}"
        )
    return name


def map_event_x_to_score_strip(
    x_center_pdf: float,
    measure_map: dict[str, Any],
    measure_position: dict[str, Any],
    measure_no: int,
) -> float:
    """PDF point X 좌표를 score_viewer 전체 이미지의 X 픽셀로 변환한다."""
    pdf_x0 = finite_number(measure_map.get("x0"), f"{measure_no}마디 PDF x0")
    pdf_x1 = finite_number(measure_map.get("x1"), f"{measure_no}마디 PDF x1")
    if pdf_x1 <= pdf_x0:
        raise TabRenderError(f"{measure_no}마디의 PDF X 범위가 잘못되었습니다.")

    ratio = (x_center_pdf - pdf_x0) / (pdf_x1 - pdf_x0)

    # 이벤트 중심이 경계 밖으로 크게 벗어나면 잘못된 좌표로 간주한다.
    # 소수점 및 글리프 바운딩 박스 오차만 허용한다.
    if ratio < -0.03 or ratio > 1.03:
        raise TabRenderError(
            f"{measure_no}마디 이벤트 X 좌표가 마디 경계를 벗어났습니다. "
            f"ratio={ratio:.3f}, PDF x={x_center_pdf:.3f}, "
            f"measure=[{pdf_x0:.3f}, {pdf_x1:.3f}]"
        )

    ratio = min(1.0, max(0.0, ratio))
    return measure_position["left"] + ratio * measure_position["width"]


def _build_event_record(
    source_event: dict[str, Any],
    measure_bounds: dict[str, Any],
    position: dict[str, Any],
    measure_no: int,
    page_no: int,
    system_no: int,
    pass_no: int,
    tab_y_positions_pt: list[float],
    scale: float,
    timing_index: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    event_id = str(source_event.get("event_id", "")).strip()
    if not event_id:
        raise TabRenderError(f"{measure_no}마디에 event_id가 없는 이벤트가 있습니다.")

    string_name = get_string_name(source_event)
    fret = str(source_event.get("fret", "")).strip()
    if not fret:
        raise TabRenderError(f"이벤트 {event_id}에 fret 값이 없습니다.")

    x_pdf = get_event_x_center(source_event)
    x_px = map_event_x_to_score_strip(x_pdf, measure_bounds, position, measure_no)
    y_row = STRING_TO_ROW[string_name]
    y_px = float(tab_y_positions_pt[y_row]) * scale

    timing = timing_index.get(event_id)
    timing_linked = timing is not None
    timing = timing or {}

    return {
        "event_id": event_id,
        "measure_no": measure_no,
        "pass_no": pass_no,
        "page_no": page_no,
        "score_system_no": system_no,
        "string_name": string_name,
        "string_row": y_row,
        "fret": fret,
        "x_pdf": x_pdf,
        "x": x_px,
        "y": y_px,
        "position": {"x": x_px, "y": y_px},
        "coordinate_space": "score_strip_pixel",
        "technique_in": source_event.get("technique_in"),
        "technique_out": source_event.get("technique_out"),
        "mapping_status": source_event.get("mapping_status"),
        "timing_linked": timing_linked,
        "kind": timing.get("kind"),
        "slot_type": timing.get("slot_type"),
        "onset_beat": timing.get("onset_beat"),
        "duration_beats": timing.get("duration_beats"),
        "measure_start_seconds": timing.get("measure_start_seconds"),
        "measure_end_seconds": timing.get("measure_end_seconds"),
        "onset_seconds": timing.get("onset_seconds"),
        "slot_start_seconds": timing.get("slot_start_seconds"),
        "slot_end_seconds": timing.get("slot_end_seconds"),
        "duration_seconds": timing.get("duration_seconds"),
        "attack_seconds": timing.get("attack_seconds"),
        "is_attack": timing.get("is_attack"),
        "active_end_seconds": timing.get("active_end_seconds"),
        "sustain_end_seconds": timing.get("sustain_end_seconds"),
        "slot_event_ids": timing.get("slot_event_ids", []),
        "slot_event_count": timing.get("slot_event_count", 0),
        "is_shared_hammer_on_eighth_slot": timing.get("is_shared_hammer_on_eighth_slot", False),
        "exact_intra_slot_transition_known": timing.get("exact_intra_slot_transition_known"),
        "hammer_on_link_id": timing.get("hammer_on_link_id"),
        "tie_chain_id": timing.get("tie_chain_id"),
        "tie_chain_start_event_id": timing.get("tie_chain_start_event_id"),
        "tie_chain_start_seconds": timing.get("tie_chain_start_seconds"),
        "tie_chain_end_seconds": timing.get("tie_chain_end_seconds"),
        "tie_chain_duration_beats": timing.get("tie_chain_duration_beats"),
        "tie_role": timing.get("tie_role"),
        "has_tab_staff": timing.get("has_tab_staff"),
        "timing_status": timing.get("timing_status"),
    }


def collect_events(
    map_data: dict[str, Any],
    timing_index: dict[str, dict[str, Any]],
    measure_positions: dict[int, dict[str, Any]],
    tab_y_positions_pt: list[float],
    scale: float,
) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]], list[dict[str, Any]]]:
    """PDF 프렛 이벤트, 화면 좌표, 절대 재생 시간을 event_id로 연결한다 (1회차 + <2x> 대안)."""
    if len(tab_y_positions_pt) != 4:
        raise TabRenderError("TAB Y 기준 좌표는 4개여야 합니다.")

    primary_by_measure: dict[int, list[dict[str, Any]]] = defaultdict(list)
    alt_by_pass_measure: dict[int, dict[int, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    all_events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for map_measure in map_data.get("measures", []):
        measure_no = int(map_measure["measure_no"])
        if measure_no not in measure_positions:
            raise TabRenderError(f"{measure_no}마디의 score strip 좌표가 없습니다.")

        position = measure_positions[measure_no]
        page_no = int(map_measure.get("page_no", 0))
        system_no = int(map_measure.get("score_system_no", 0))

        for source_event in map_measure.get("events", []):
            rec = _build_event_record(
                source_event, map_measure, position, measure_no, page_no, system_no,
                1, tab_y_positions_pt, scale, timing_index,
            )
            if rec["event_id"] in seen_ids:
                raise TabRenderError(f"중복 event_id가 발견되었습니다: {rec['event_id']}")
            seen_ids.add(rec["event_id"])
            primary_by_measure[measure_no].append(rec)
            all_events.append(rec)

        for alt_key, alt_data in sorted(
            (map_measure.get("alt_passes") or {}).items(), key=lambda kv: int(kv[0])
        ):
            if not isinstance(alt_data, dict):
                continue
            pass_no = int(alt_key)
            if pass_no <= 1 or not alt_data.get("events"):
                continue
            for source_event in alt_data["events"]:
                rec = _build_event_record(
                    source_event, alt_data, position, measure_no, page_no, system_no,
                    pass_no, tab_y_positions_pt, scale, timing_index,
                )
                if rec["event_id"] in seen_ids:
                    raise TabRenderError(f"중복 event_id가 발견되었습니다: {rec['event_id']}")
                seen_ids.add(rec["event_id"])
                alt_by_pass_measure[pass_no][measure_no].append(rec)
                all_events.append(rec)

    primary_events = sorted(
        (ev for evs in primary_by_measure.values() for ev in evs),
        key=lambda item: (item["measure_no"], item["x"], item["string_row"]),
    )
    all_events.sort(
        key=lambda item: (item["measure_no"], item["pass_no"], item["x"], item["string_row"])
    )

    # 각 대안 회차(예: pass 2)에 대해 대안 마디는 <2x> 프렛으로, 나머지 마디는 1회차 프렛으로 구성
    events_by_pass: dict[int, list[dict[str, Any]]] = {}
    for pass_no, override_map in sorted(alt_by_pass_measure.items()):
        combined: list[dict[str, Any]] = []
        for measure_no in sorted(measure_positions):
            if measure_no in override_map:
                combined.extend(override_map[measure_no])
            else:
                combined.extend(primary_by_measure.get(measure_no, []))
        combined.sort(key=lambda item: (item["measure_no"], item["x"], item["string_row"]))
        events_by_pass[pass_no] = combined

    return primary_events, events_by_pass, all_events


def make_image(width: int, height: int, transparent: bool) -> QImage:
    image = QImage(
        int(width),
        int(height),
        QImage.Format.Format_ARGB32 if transparent else QImage.Format.Format_RGB32,
    )
    if image.isNull():
        raise MemoryError(f"TAB 이미지 생성에 실패했습니다: {width}x{height}")
    image.fill(QColor(0, 0, 0, 0) if transparent else QColor(255, 255, 255))
    return image


def draw_tab(
    image: QImage,
    events: list[dict[str, Any]],
    measure_positions: dict[int, dict[str, Any]],
    tab_y_positions: list[float],
    scale: float,
    draw_string_labels: bool = False,
) -> None:
    if len(tab_y_positions) != 4:
        raise TabRenderError("score metadata의 tab_positions_pt는 4개여야 합니다.")

    painter = QPainter(image)
    if not painter.isActive():
        raise RuntimeError("TAB 이미지 렌더링을 시작하지 못했습니다.")

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

    y_pixels = [float(y) * scale for y in tab_y_positions]
    if any(not math.isfinite(y) for y in y_pixels):
        painter.end()
        raise TabRenderError("TAB 수평선 Y 좌표가 유효하지 않습니다.")
    if any(b <= a for a, b in zip(y_pixels, y_pixels[1:])):
        painter.end()
        raise TabRenderError("TAB 수평선의 Y 좌표가 오름차순이 아닙니다.")

    # A. TAB 4개 수평선은 전체 캔버스에 공통 Y 좌표로 한 번만 그린다.
    line_pen = QPen(QColor(152, 158, 168, 255))
    line_pen.setWidthF(max(1.0, LINE_WIDTH_PX * scale / 2.0))
    line_pen.setCosmetic(False)
    painter.setPen(line_pen)
    for y in y_pixels:
        painter.drawLine(0, round(y), image.width() - 1, round(y))

    # B. 마디 경계선을 전체 악보의 연속된 마디 순서로 한 번씩만 생성한다.
    ordered_measure_numbers = sorted(measure_positions)
    if not ordered_measure_numbers:
        painter.end()
        raise TabRenderError("마디 좌표가 없어 TAB 세로선을 생성할 수 없습니다.")

    boundary_xs: list[float] = [
        float(measure_positions[ordered_measure_numbers[0]]["left"])
    ]

    for previous_no, current_no in zip(
        ordered_measure_numbers,
        ordered_measure_numbers[1:],
    ):
        previous = measure_positions[previous_no]
        current = measure_positions[current_no]

        previous_right = float(previous["right"])
        current_left = float(current["left"])

        if current_left < previous_right - 2.0:
            painter.end()
            raise TabRenderError(
                f"{previous_no}마디와 {current_no}마디의 좌표가 겹칩니다. "
                f"이전 right={previous_right:.2f}, 다음 left={current_left:.2f}"
            )

        boundary_xs.append((previous_right + current_left) / 2.0)

    boundary_xs.append(
        float(measure_positions[ordered_measure_numbers[-1]]["right"])
    )

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    bar_pen = QPen(QColor(75, 80, 90, 255))
    bar_pen.setWidthF(max(1.0, BARLINE_WIDTH_PX * scale / 2.0))
    bar_pen.setCosmetic(False)
    painter.setPen(bar_pen)

    line_top = round(y_pixels[0] - 1.5 * scale)
    line_bottom = round(y_pixels[-1] + 1.5 * scale)

    unique_boundary_pixels = sorted({int(round(x)) for x in boundary_xs})
    for x in unique_boundary_pixels:
        painter.drawLine(x, line_top, x, line_bottom)

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # C. 프렛 숫자. 숫자 아래의 TAB 선을 흰색으로 가려 읽기 쉽게 한다.
    tab_line_gap = min(
        (y_pixels[i + 1] - y_pixels[i] for i in range(len(y_pixels) - 1)),
        default=16.0 * scale / 2.0,
    )
    fret_font = QFont("Segoe UI")
    fret_font.setBold(True)
    target_fret_px = round(FRET_FONT_BASE_PX * scale / 2.0)
    max_fret_px = max(10, round(tab_line_gap * 0.90))
    fret_font.setPixelSize(max(10, min(target_fret_px, max_fret_px)))
    painter.setFont(fret_font)
    metrics = QFontMetricsF(fret_font)

    for event in events:
        x = float(event["x"])
        y = y_pixels[event["string_row"]]
        fret = str(event["fret"])

        text_width = metrics.horizontalAdvance(fret)
        text_height = metrics.height()
        box = QRectF(
            x - text_width / 2.0 - FRET_BOX_HORIZONTAL_PADDING_PX,
            y - text_height / 2.0 - FRET_BOX_VERTICAL_PADDING_PX,
            text_width + 2.0 * FRET_BOX_HORIZONTAL_PADDING_PX,
            text_height + 2.0 * FRET_BOX_VERTICAL_PADDING_PX,
        )

        painter.fillRect(box, QColor(255, 255, 255, 255))
        painter.setPen(QPen(QColor(15, 15, 15, 255)))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, fret)

    # D. 해머온 표시: 시작/도착 이벤트가 같은 현에 있고 H 연결이 확인될 때만 표시.
    by_measure_string: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        by_measure_string[(event["measure_no"], event["string_name"])].append(event)

    technique_font = QFont("Segoe UI")
    technique_font.setBold(True)
    technique_font.setPixelSize(max(7, round(TECHNIQUE_FONT_BASE_PX * scale / 2.0)))
    painter.setFont(technique_font)

    for group in by_measure_string.values():
        group.sort(key=lambda event: event["x"])
        for index, event in enumerate(group[:-1]):
            outgoing = str(event.get("technique_out") or "").lower()
            if "hammer_on" not in outgoing and outgoing not in {"h", "hammer-on"}:
                continue

            next_event = group[index + 1]
            incoming = str(next_event.get("technique_in") or "").lower()
            if "hammer_on" not in incoming and incoming not in {"h", "hammer-on"}:
                continue

            x_mid = (float(event["x"]) + float(next_event["x"])) / 2.0
            y = y_pixels[event["string_row"]] - max(7.0 * scale / 2.0, tab_line_gap * 0.52)
            label = "H"
            label_width = QFontMetricsF(technique_font).horizontalAdvance(label)
            label_rect = QRectF(x_mid - label_width / 2.0 - 1,
                                y - 5.0, label_width + 2, 10.0)
            painter.fillRect(label_rect, QColor(255, 255, 255, 255))
            painter.setPen(QPen(QColor(45, 45, 45, 255)))
            painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, label)

    # E. 선택적으로 현 이름을 왼쪽에 표시한다.
    if draw_string_labels:
        label_font = QFont("Segoe UI")
        label_font.setBold(True)
        label_font.setPixelSize(max(8, round(8 * scale / 2.0)))
        painter.setFont(label_font)
        painter.setPen(QPen(QColor(0, 0, 0, 255)))
        for row, name in enumerate(STRING_ORDER):
            painter.drawText(
                QRectF(2, y_pixels[row] - 7, 14, 14),
                Qt.AlignmentFlag.AlignCenter,
                name,
            )

    painter.end()


def save_event_positions(
    output_path: Path,
    events: list[dict[str, Any]],
    width: int,
    height: int,
    scale: float,
    tab_y_positions_pt: list[float],
) -> None:
    """이벤트 ID에서 TAB의 x/y 픽셀 좌표와 타이밍 정보로 접근하는 파일을 저장한다."""
    events_by_id = {event["event_id"]: event for event in events}
    events_by_measure: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        events_by_measure[str(event["measure_no"])].append(event)

    payload = {
        "format_version": 2,
        "coordinate_space": "score_strip_pixel",
        "scale": scale,
        "image_width": width,
        "image_height": height,
        "string_order_top_to_bottom": list(STRING_ORDER),
        "tab_positions_pt": tab_y_positions_pt,
        "tab_positions_px": [float(y) * scale for y in tab_y_positions_pt],
        "event_count": len(events),
        "timing_linked_event_count": sum(1 for event in events if event["timing_linked"]),
        "events": events,
        "events_by_id": events_by_id,
        "events_by_measure": dict(events_by_measure),
    }
    temp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_path.replace(output_path)


def build_playback_map_payload(
    events: list[dict[str, Any]],
    timing_data: dict[str, Any],
    width: int,
    height: int,
    scale: float,
    tab_y_positions_pt: list[float],
) -> dict[str, Any]:
    """재생 시간 -> 마디/리듬 슬롯 -> event_id -> TAB 픽셀 좌표 맵을 만든다."""
    seconds_per_beat = get_seconds_per_beat(timing_data)
    measure_timing_index = build_measure_timing_index(timing_data)
    events_by_id = {event["event_id"]: event for event in events}

    measures_by_no: dict[str, dict[str, Any]] = {}
    timeline: list[dict[str, Any]] = []

    for measure in timing_data.get("measures", []):
        measure_no = int(measure["measure_no"])
        measure_timing = measure_timing_index[measure_no]
        slots: list[dict[str, Any]] = []

        for item_index, item in enumerate(measure.get("items", []), start=1):
            onset_beat = finite_number(
                item.get("onset_beat", 0.0),
                f"{measure_no}마디 슬롯 {item_index} onset_beat",
            )
            duration_beats = finite_number(
                item.get("duration_beats", 0.0),
                f"{measure_no}마디 슬롯 {item_index} duration_beats",
            )
            start_seconds = measure_timing["start_seconds"] + onset_beat * seconds_per_beat
            duration_seconds = duration_beats * seconds_per_beat
            event_ids = [str(value) for value in item.get("event_ids", [])]
            slot_positions = []
            for event_id in event_ids:
                event = events_by_id.get(event_id)
                if event is not None:
                    slot_positions.append({
                        "event_id": event_id,
                        "x": event["x"],
                        "y": event["y"],
                        "string_name": event["string_name"],
                        "fret": event["fret"],
                    })

            slot = {
                "slot_id": f"m{measure_no:02d}_s{item_index:03d}",
                "measure_no": measure_no,
                "kind": item.get("kind"),
                "slot_type": item.get("slot_type"),
                "onset_beat": onset_beat,
                "duration_beats": duration_beats,
                "start_seconds": start_seconds,
                "end_seconds": start_seconds + duration_seconds,
                "duration_seconds": duration_seconds,
                "x_center_pdf": item.get("x_center"),
                "event_ids": event_ids,
                "event_positions": slot_positions,
                "hammer_on_link_id": item.get("hammer_on_link_id"),
                "tie_chain_id": item.get("tie_chain_id"),
                "tie_chain_start_event_id": item.get("tie_chain_start_event_id"),
                "sustain_duration_beats": item.get("sustain_duration_beats"),
                "is_attack": item.get("kind") != "tie_continuation",
                "is_shared_hammer_on_eighth_slot": (
                    item.get("slot_type") == "hammer_on_eighth_slot" and len(event_ids) > 1
                ),
                "exact_intra_slot_transition_known": not (
                    item.get("slot_type") == "hammer_on_eighth_slot" and len(event_ids) > 1
                ),
            }
            slots.append(slot)
            timeline.append(slot)

        measures_by_no[str(measure_no)] = {
            **measure_timing,
            "slots": slots,
        }

    timeline.sort(key=lambda item: (item["start_seconds"], item["measure_no"], item["slot_id"]))

    return {
        "format_version": 1,
        "purpose": "playback_time_to_tab_event_coordinates",
        "coordinate_space": "score_strip_pixel",
        "time_unit": "seconds_from_audio_start",
        "source_pdf": timing_data.get("source_pdf"),
        "source_map_json": timing_data.get("source_map_json"),
        "tempo_bpm": timing_data.get("tempo_bpm"),
        "seconds_per_quarter_beat": seconds_per_beat,
        "total_estimated_beats": timing_data.get("total_estimated_beats"),
        "total_estimated_seconds": timing_data.get("total_estimated_seconds"),
        "measure_count": len(measures_by_no),
        "image": {
            "width": width,
            "height": height,
            "scale": scale,
            "tab_positions_pt": tab_y_positions_pt,
            "tab_positions_px": [float(y) * scale for y in tab_y_positions_pt],
            "string_order_top_to_bottom": list(STRING_ORDER),
        },
        "event_count": len(events),
        "timing_linked_event_count": sum(1 for event in events if event["timing_linked"]),
        "events_by_id": events_by_id,
        "measures_by_no": measures_by_no,
        "timeline": timeline,
        "tie_chains": timing_data.get("tie_chains", []),
        "caveats": timing_data.get("caveats", []),
    }


def save_playback_map(output_path: Path, payload: dict[str, Any]) -> None:
    temp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_path.replace(output_path)


def save_preview(
    image: QImage,
    measure_positions: dict[int, dict[str, Any]],
    start_measure: int,
    count: int,
    output_path: Path,
) -> None:
    end_measure = start_measure + count - 1
    if start_measure not in measure_positions or end_measure not in measure_positions:
        raise TabRenderError(
            f"미리보기 마디 범위 {start_measure}~{end_measure}가 악보 범위를 벗어났습니다."
        )

    left = max(0, int(math.floor(measure_positions[start_measure]["left"])))
    right = min(image.width(), int(math.ceil(measure_positions[end_measure]["right"])))
    if right <= left:
        raise TabRenderError("미리보기 이미지의 X 범위가 잘못되었습니다.")

    preview = image.copy(left, 0, right - left, image.height())
    if preview.isNull():
        raise RuntimeError("TAB 미리보기 이미지 생성에 실패했습니다.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not preview.save(str(output_path), "PNG"):
        raise RuntimeError(f"TAB 미리보기 저장에 실패했습니다: {output_path}")


def render_tab(
    pdf_path: Path,
    timing_path: Path,
    map_path: Path,
    output_dir: Path,
    scale: float,
    score_metadata_path: Path | None,
    preview_start: int,
    preview_count: int,
    draw_string_labels: bool,
) -> None:
    for path, label in (
        (pdf_path, "PDF"),
        (timing_path, "타이밍 JSON"),
        (map_path, "마디 매핑 JSON"),
    ):
        if not path.exists():
            raise FileNotFoundError(f"{label} 파일을 찾을 수 없습니다: {path}")

    if not math.isfinite(scale) or scale <= 0:
        raise TabRenderError("렌더링 배율은 0보다 커야 합니다.")

    timing_data = read_json(timing_path, "타이밍")
    map_data = read_json(map_path, "마디 매핑")

    # PDF가 매핑 JSON의 원본과 같은 파일인지 확인한다.
    for label, data in (("타이밍", timing_data), ("마디 매핑", map_data)):
        source_pdf = str(data.get("source_pdf", "")).strip()
        if source_pdf and Path(source_pdf).name.lower() != pdf_path.name.lower():
            raise TabRenderError(
                f"{label} JSON의 원본 PDF 파일명이 다릅니다: "
                f"JSON={Path(source_pdf).name}, 현재={pdf_path.name}"
            )

    expected_hash = str(map_data.get("pdf_sha256", "")).strip().lower()
    if expected_hash:
        actual_hash = sha256_file(pdf_path).lower()
        if actual_hash != expected_hash:
            raise TabRenderError(
                "PDF와 tab_measure_map.json의 SHA-256이 일치하지 않습니다. "
                "다른 PDF의 음표 좌표를 사용하는 것을 방지하기 위해 중단했습니다."
            )

    metadata_path = resolve_score_metadata(pdf_path, scale, score_metadata_path)
    score_metadata = read_json(metadata_path, "score_viewer 좌표")

    if score_metadata.get("score_hash") and score_metadata["score_hash"] != sha256_file(pdf_path):
        raise TabRenderError("score_viewer metadata의 PDF 해시가 현재 PDF와 다릅니다.")
    if abs(float(score_metadata.get("scale", scale)) - scale) > 1e-9:
        raise TabRenderError("score_viewer metadata와 TAB 렌더링 배율이 다릅니다.")

    width = int(score_metadata.get("image_width", 0))
    height = int(score_metadata.get("image_height", 0))
    if width <= 0 or height <= 0:
        raise TabRenderError("score_viewer metadata의 이미지 크기가 올바르지 않습니다.")

    tab_positions_pt = [
        finite_number(value, "tab_positions_pt")
        for value in score_metadata.get("tab_positions_pt", [])
    ]
    if len(tab_positions_pt) != 4:
        raise TabRenderError(
            "score_viewer metadata에 tab_positions_pt 4개가 필요합니다. "
            "score_viewer.py를 최신 코드로 다시 실행해 metadata를 생성하세요."
        )

    measure_positions = normalize_measure_positions(
        score_metadata.get("measure_positions")
    )
    timing_index = build_timing_index(timing_data)
    primary_events, events_by_pass, all_events = collect_events(
        map_data,
        timing_index,
        measure_positions,
        tab_positions_pt,
        scale,
    )
    events = all_events  # JSON(events_by_id)에는 1회차 + 2회차 이벤트 모두 저장

    declared_measure_count = int(timing_data.get("measure_count", len(measure_positions)))
    if declared_measure_count != len(measure_positions):
        raise TabRenderError(
            f"타이밍 JSON 마디 수({declared_measure_count})와 score metadata "
            f"마디 수({len(measure_positions)})가 다릅니다."
        )

    # 1회차 기본 캔버스와 투명 오버레이는 primary_events만 그린다.
    tab_strip = make_image(width, height, transparent=False)
    tab_overlay = make_image(width, height, transparent=True)

    draw_tab(
        tab_strip,
        primary_events,
        measure_positions,
        tab_positions_pt,
        scale,
        draw_string_labels=draw_string_labels,
    )
    draw_tab(
        tab_overlay,
        primary_events,
        measure_positions,
        tab_positions_pt,
        scale,
        draw_string_labels=draw_string_labels,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    strip_path = output_dir / "tab_strip.png"
    overlay_path = output_dir / "tab_overlay.png"
    positions_path = output_dir / "tab_event_positions.json"
    playback_map_path = output_dir / "tab_playback_map.json"
    preview_path = output_dir / f"tab_preview_{preview_start}_to_{preview_start + preview_count - 1}.png"

    if not tab_strip.save(str(strip_path), "PNG"):
        raise RuntimeError(f"TAB 이미지 저장에 실패했습니다: {strip_path}")
    if not tab_overlay.save(str(overlay_path), "PNG"):
        raise RuntimeError(f"투명 TAB 오버레이 저장에 실패했습니다: {overlay_path}")

    for pass_no, pass_events in sorted(events_by_pass.items()):
        alt_overlay = make_image(width, height, transparent=True)
        draw_tab(
            alt_overlay,
            pass_events,
            measure_positions,
            tab_positions_pt,
            scale,
            draw_string_labels=draw_string_labels,
        )
        alt_overlay_path = output_dir / f"tab_overlay_pass{pass_no}.png"
        if not alt_overlay.save(str(alt_overlay_path), "PNG"):
            raise RuntimeError(f"{pass_no}회차 투명 TAB 오버레이 저장 실패: {alt_overlay_path}")
        print(f"{pass_no}회차 투명 TAB 오버레이 저장: {alt_overlay_path}")

    save_event_positions(
        positions_path,
        events,
        width,
        height,
        scale,
        tab_positions_pt,
    )
    playback_map_payload = build_playback_map_payload(
        events,
        timing_data,
        width,
        height,
        scale,
        tab_positions_pt,
    )
    save_playback_map(playback_map_path, playback_map_payload)
    save_preview(
        tab_strip,
        measure_positions,
        preview_start,
        preview_count,
        preview_path,
    )

    missing_timing = [event["event_id"] for event in events if not event.get("timing_linked")]
    timing_index_ids = set(timing_index)
    map_event_ids = {event["event_id"] for event in events}
    timing_only_ids = sorted(timing_index_ids - map_event_ids)
    no_events_measures = [
        int(measure["measure_no"])
        for measure in map_data.get("measures", [])
        if not measure.get("events")
    ]

    print("=" * 68)
    print("BassSync - 벡터 데이터 기반 신규 TAB 렌더링 완료")
    print("=" * 68)
    print(f"PDF                 : {pdf_path}")
    print(f"TAB 매핑            : {map_path}")
    print(f"타이밍 JSON         : {timing_path}")
    print(f"Score metadata      : {metadata_path}")
    print(f"렌더링 크기         : {width} x {height}")
    print(f"전체 마디           : {len(measure_positions)}")
    print(f"프렛 이벤트         : {len(events)}")
    print(f"타이밍 연결 이벤트  : {len(events) - len(missing_timing)}")
    print(f"타이밍 미연결       : {len(missing_timing)}")
    print(f"좌표+시간 연결      : {sum(1 for event in events if event.get('timing_linked') and event.get('x') is not None and event.get('y') is not None)}")
    print(f"타이밍에만 있는 ID  : {len(timing_only_ids)}")
    print(f"이벤트 없는 마디    : {no_events_measures}")
    print("\n[저장 파일]")
    print(f"TAB 이미지          : {strip_path}")
    print(f"투명 오버레이       : {overlay_path}")
    print(f"이벤트 좌표 JSON    : {positions_path}")
    print(f"재생 연결 JSON      : {playback_map_path}")
    print(f"미리보기            : {preview_path}")

    if missing_timing:
        print("\n[주의] 타이밍 슬롯에 연결되지 않은 이벤트 ID 일부:")
        for event_id in missing_timing[:20]:
            print(f"  - {event_id}")
        if len(missing_timing) > 20:
            print(f"  ... 외 {len(missing_timing) - 20}개")

    if timing_only_ids:
        print("\n[참고] TAB 매핑에는 없고 타이밍 JSON에만 있는 이벤트 ID:")
        for event_id in timing_only_ids[:20]:
            print(f"  - {event_id}")
        if len(timing_only_ids) > 20:
            print(f"  ... 외 {len(timing_only_ids) - 20}개")

    print("\n이 렌더러는 PDF 원본 이미지의 TAB을 변형하지 않고,")
    print("tab_measure_map.json의 프렛 좌표와 score_viewer의 마디 좌표를 이용해")
    print("새 TAB 선과 프렛 번호를 공통 이미지 좌표에 직접 그립니다.")
    print("tab_timing.json의 절대 재생 시간과 event_id별 TAB 픽셀 좌표를")
    print("tab_playback_map.json에 연결해 저장합니다.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="BassSync: 프렛 이벤트, 재생 타이밍, TAB 픽셀 좌표를 연결해 렌더링합니다."
    )
    parser.add_argument("--pdf", type=Path, default=DEFAULT_PDF)
    parser.add_argument("--timing", type=Path, default=DEFAULT_TIMING_JSON)
    parser.add_argument("--map", dest="map_json", type=Path, default=DEFAULT_MAP_JSON)
    parser.add_argument("--scale", type=float, default=2.0)
    parser.add_argument("--score-metadata", type=Path, default=None,
                        help="score_viewer.py가 생성한 좌표 metadata JSON 경로")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--preview-start", type=int, default=1)
    parser.add_argument("--preview-count", type=int, default=4)
    parser.add_argument("--string-labels", action="store_true",
                        help="TAB 왼쪽에 G/D/A/E 현 이름 표시")
    args = parser.parse_args()

    if args.preview_start < 1 or args.preview_count < 1:
        parser.error("미리보기 시작 마디와 개수는 1 이상이어야 합니다.")

    app = QGuiApplication.instance()
    if app is None:
        app = QGuiApplication([sys.argv[0]])

    try:
        render_tab(
            pdf_path=args.pdf.resolve(),
            timing_path=args.timing.resolve(),
            map_path=args.map_json.resolve(),
            output_dir=args.output_dir.resolve(),
            scale=args.scale,
            score_metadata_path=args.score_metadata,
            preview_start=args.preview_start,
            preview_count=args.preview_count,
            draw_string_labels=args.string_labels,
        )
    except Exception as exc:
        print(f"\nTAB 렌더링 실패: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())