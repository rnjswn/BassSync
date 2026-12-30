from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Any


def parse_meter_changes(value: str) -> dict[int, float]:
    """CLI 박자표 인자('1:4,17:3,33:4')를 {마디: 박 수} 딕셔너리로 파싱합니다."""
    if not value.strip():
        raise argparse.ArgumentTypeError("박자표 설정은 비어 있을 수 없습니다.")
    result: dict[int, float] = {}
    try:
        for part in value.split(","):
            measure_text, beats_text = part.split(":", 1)
            measure = int(measure_text.strip())
            beats = float(beats_text.strip())
            if measure < 1 or beats <= 0:
                raise ValueError
            result[measure] = beats
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(
            "박자표 형식이 잘못되었습니다. 예: 1:4,17:3,33:4"
        ) from exc
    if 1 not in result:
        raise argparse.ArgumentTypeError("1마디의 기본 박자를 반드시 지정해야 합니다. 예: 1:4")
    return dict(sorted(result.items()))


def format_meter_changes(changes: dict[int, float]) -> str:
    return ",".join(f"{measure}:{beats:g}" for measure, beats in sorted(changes.items()))


def _detect_five_line_staff_centers(page: Any) -> list[float]:
    """PDF 페이지 벡터 도형에서 5선 보표(일반 오선지)의 중심 Y좌표를 위에서 아래로 추출합니다."""
    page_width = float(page.rect.width)
    min_line_width = page_width * 0.35
    y_values: list[float] = []

    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        if rect is not None:
            w = float(rect.x1) - float(rect.x0)
            h = float(rect.y1) - float(rect.y0)
            if w >= min_line_width and h <= 1.6:
                y_values.append((float(rect.y0) + float(rect.y1)) / 2.0)
                continue
        for item in drawing.get("items", []):
            if not item or item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            if (
                abs(float(p1.y) - float(p2.y)) <= 1.0
                and abs(float(p2.x) - float(p1.x)) >= min_line_width
            ):
                y_values.append((float(p1.y) + float(p2.y)) / 2.0)

    if not y_values:
        return []

    y_values.sort()
    deduped: list[float] = [y_values[0]]
    for y in y_values[1:]:
        if y - deduped[-1] > 0.8:
            deduped.append(y)
        else:
            deduped[-1] = (deduped[-1] + y) / 2.0

    groups: list[list[float]] = [[deduped[0]]]
    for y in deduped[1:]:
        if 2.0 <= y - groups[-1][-1] <= 9.0:
            groups[-1].append(y)
        else:
            groups.append([y])

    return [(g[0] + g[-1]) / 2.0 for g in groups if len(g) == 5]


def _extract_maestro_time_signature_tokens(
    page: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """페이지에서 Maestro 폰트의 박자표 토큰(숫자 분수, C/¢)과 음자리표 좌표를 추출합니다."""
    digit_chars: list[dict[str, Any]] = []
    symbol_chars: list[dict[str, Any]] = []
    clef_chars: list[dict[str, Any]] = []

    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font = str(span.get("font", ""))
                if "maestro" not in font.lower():
                    continue
                size = float(span.get("size", 0.0))
                if size < 10.5:
                    continue
                for ch in span.get("chars", []):
                    c = str(ch.get("c", ""))
                    bbox = ch.get("bbox")
                    if not bbox:
                        continue
                    x0, y0, x1, y1 = map(float, bbox)
                    rec = {
                        "char": c,
                        "size": size,
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "x_center": (x0 + x1) / 2.0,
                        "y_center": (y0 + y1) / 2.0,
                        "width": x1 - x0,
                    }
                    if c in "0123456789":
                        digit_chars.append(rec)
                    elif c in {"c", "C"}:
                        symbol_chars.append(rec)
                    elif c in {"&", "?"}:
                        clef_chars.append(rec)

    # 같은 행에 붙어 있는 두 자리 숫자(예: 12/8의 '1','2')를 하나의 수로 병합
    digit_chars.sort(key=lambda d: (round(d["y_center"], 1), d["x0"]))
    number_tokens: list[dict[str, Any]] = []
    used_digits: set[int] = set()
    for i, d in enumerate(digit_chars):
        if i in used_digits:
            continue
        group = [d]
        used_digits.add(i)
        for j in range(i + 1, len(digit_chars)):
            if j in used_digits:
                continue
            cand = digit_chars[j]
            if (
                abs(cand["y_center"] - group[-1]["y_center"]) <= 2.5
                and -1.0 <= cand["x0"] - group[-1]["x1"] <= 3.5
                and abs(cand["size"] - group[-1]["size"]) <= 1.5
            ):
                group.append(cand)
                used_digits.add(j)
        text = "".join(item["char"] for item in group)
        x0 = min(item["x0"] for item in group)
        x1 = max(item["x1"] for item in group)
        number_tokens.append({
            "text": text,
            "value": int(text),
            "x0": x0,
            "x1": x1,
            "x_center": (x0 + x1) / 2.0,
            "y_center": sum(item["y_center"] for item in group) / len(group),
            "width": x1 - x0,
            "size": sum(item["size"] for item in group) / len(group),
        })

    # 위/아래로 쌓인 숫자 쌍(분자/분모)을 박자표로 매칭
    valid_denominators = {2, 4, 8, 16}
    pair_candidates: list[tuple[float, int, int]] = []
    for i, top in enumerate(number_tokens):
        if not (1 <= top["value"] <= 24):
            continue
        for j, bot in enumerate(number_tokens):
            if i == j or bot["value"] not in valid_denominators:
                continue
            dy = bot["y_center"] - top["y_center"]
            if not (3.0 <= dy <= max(20.0, top["size"] * 1.3)):
                continue
            dx = abs(bot["x_center"] - top["x_center"])
            max_dx = max(8.0, (top["width"] + bot["width"]) * 0.6)
            if dx > max_dx:
                continue
            score = dx + abs(dy - top["size"] * 0.5)
            pair_candidates.append((score, i, j))

    pair_candidates.sort(key=lambda item: item[0])
    paired_indices: set[int] = set()
    ts_tokens: list[dict[str, Any]] = []
    for _, i, j in pair_candidates:
        if i in paired_indices or j in paired_indices:
            continue
        paired_indices.add(i)
        paired_indices.add(j)
        top, bot = number_tokens[i], number_tokens[j]
        num, den = top["value"], bot["value"]
        beats = round(num * (4.0 / den), 6)
        ts_tokens.append({
            "x_center": (top["x_center"] + bot["x_center"]) / 2.0,
            "y_center": (top["y_center"] + bot["y_center"]) / 2.0,
            "beats": beats,
            "label": f"{num}/{den}",
        })

    for sym in symbol_chars:
        label = "4/4(C)" if sym["char"] == "c" else "2/2(¢)"
        ts_tokens.append({
            "x_center": sym["x_center"],
            "y_center": sym["y_center"],
            "beats": 4.0,
            "label": label,
        })

    return ts_tokens, clef_chars


def detect_meter_changes(pdf_path: Path, map_json_path: Path) -> tuple[dict[int, float], list[str]]:
    """PDF의 Maestro 박자표와 마디 경계(tab_measure_map.json)로 마디별 박자표를 자동 인식합니다."""
    if not map_json_path.is_file():
        return {1: 4.0}, []

    try:
        import pymupdf

        map_data = json.loads(map_json_path.read_text(encoding="utf-8"))
        measures = map_data.get("measures") or []
        if not measures:
            return {1: 4.0}, []

        measures_by_page_sys: dict[int, dict[int, list[dict[str, Any]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for m in measures:
            measures_by_page_sys[int(m["page_no"])][int(m["score_system_no"])].append(m)

        detected_by_measure: dict[int, tuple[float, str]] = {}

        with pymupdf.open(pdf_path) as doc:
            for page_no in sorted(measures_by_page_sys):
                if not (1 <= page_no <= len(doc)):
                    continue
                page = doc[page_no - 1]
                sys_map = measures_by_page_sys[page_no]
                sys_nos = sorted(sys_map)

                ts_tokens, clef_chars = _extract_maestro_time_signature_tokens(page)
                if not ts_tokens:
                    continue

                staff_centers = _detect_five_line_staff_centers(page)
                sys_y_lookup: dict[int, float] = {}
                if len(staff_centers) == len(sys_nos):
                    for sys_no, yc in zip(sys_nos, staff_centers):
                        sys_y_lookup[sys_no] = yc
                else:
                    min_x0 = min(
                        float(m["x0"])
                        for sys_list in sys_map.values()
                        for m in sys_list
                    )
                    left_clefs = sorted(
                        (c for c in clef_chars if c["x0"] <= min_x0 + 40.0),
                        key=lambda c: c["y_center"],
                    )
                    clef_clusters: list[float] = []
                    for c in left_clefs:
                        if not clef_clusters or c["y_center"] - clef_clusters[-1] > 18.0:
                            clef_clusters.append(c["y_center"])
                    if len(clef_clusters) == len(sys_nos):
                        for sys_no, yc in zip(sys_nos, clef_clusters):
                            sys_y_lookup[sys_no] = yc

                if not sys_y_lookup:
                    continue

                for token in ts_tokens:
                    ty = float(token["y_center"])
                    tx = float(token["x_center"])
                    best_sys, best_y = min(
                        sys_y_lookup.items(),
                        key=lambda kv: abs(kv[1] - ty),
                    )
                    if abs(best_y - ty) > 28.0:
                        continue

                    sys_measures = sorted(sys_map[best_sys], key=lambda m: float(m["x0"]))
                    sys_right = max(float(m["x1"]) for m in sys_measures)
                    if tx >= sys_right - 2.0:
                        continue

                    target_measure = None
                    for m in sys_measures:
                        if float(m["x0"]) - 2.0 <= tx <= float(m["x1"]) + 2.0:
                            target_measure = m
                            break
                    if target_measure is None:
                        continue

                    mx0 = float(target_measure["x0"])
                    mx1 = float(target_measure["x1"])
                    if mx1 <= mx0:
                        continue
                    ratio = (tx - mx0) / (mx1 - mx0)
                    if ratio > 0.55:
                        continue

                    m_no = int(target_measure["measure_no"])
                    detected_by_measure[m_no] = (float(token["beats"]), str(token["label"]))

        if not detected_by_measure:
            return {1: 4.0}, []

        changes: dict[int, float] = {}
        details: list[str] = []
        if 1 in detected_by_measure:
            first_beats, first_label = detected_by_measure[1]
            changes[1] = first_beats
            details.append(f"1마디 {first_label}")
        else:
            changes[1] = 4.0
            details.append("1마디 4/4(기본값)")

        prev_beats = changes[1]
        for m_no in sorted(detected_by_measure):
            if m_no == 1:
                continue
            beats, label = detected_by_measure[m_no]
            if abs(beats - prev_beats) > 1e-6:
                changes[m_no] = beats
                details.append(f"{m_no}마디 {label}")
                prev_beats = beats

        return changes, details
    except Exception as exc:
        print(f"박자표 자동 인식 중 예외가 발생해 기본값(1:4)을 사용합니다: {exc}")
        return {1: 4.0}, []