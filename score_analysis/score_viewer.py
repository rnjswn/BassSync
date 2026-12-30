import argparse
import hashlib
import json
import sqlite3
import statistics
from pathlib import Path

import pymupdf
from PySide6.QtCore import Qt, QPointF, QRectF
from PySide6.QtGui import QImage, QPainter, QPen, QColor, QGuiApplication


# ============================================================
# BassSync: 원본 PDF의 일반 악보 + 새로 생성한 TAB 오버레이
# ============================================================

# 프로젝트 최상위 폴더
PROJECT_ROOT = Path(__file__).resolve().parent.parent

DB_PATH = PROJECT_ROOT / "basssync.db"
CACHE_DIR = PROJECT_ROOT / "cache"
TEMP_DIR = CACHE_DIR / "temp"

TIMING_JSON_PATH = PROJECT_ROOT / "tab_timing" / "tab_timing.json"
TAB_MAP_JSON_PATH = PROJECT_ROOT / "tab_measure_mapping" / "tab_measure_map.json"
TAB_OUTPUT_DIR = PROJECT_ROOT / "tab_rendering"

DEFAULT_SCALE = 3.0
STAFF_COUNT = 5
TAB_COUNT = 4

# 공통 레이아웃 (PDF point 단위)
# 오선 위쪽 여백은 각 악보의 코드명/볼타 괄호 높이에 맞춰 아래 범위 내에서 자동 산출한다.
MIN_TOP_MARGIN_PT = 24.0
MAX_TOP_MARGIN_PT = 40.0
TOP_CONTENT_PADDING_PT = 4.0
PREV_SYSTEM_CLEARANCE_PT = 6.0

TAB_TOP_PADDING_PT = 9.0
TAB_BOTTOM_PADDING_PT = 9.0
SYSTEM_GAP_PT = 4.0
CONNECTOR_WIDTH_PT = 12.0

# 반복 높은음자리표 및 시작 세로선 제거
CLEF_X_TOLERANCE_PT = 35.0
BARLINE_X_TOLERANCE_PT = 7.0
BARLINE_MASK_WIDTH_PT = 2.0

# 워터마크 및 불투명 배경 제거 임계값 (0=검정, 255=흰색)
# 195 이상(흰 배경 + 연보라/연회색 워터마크)은 완전 투명, 45 이하(검은 악보 잉크)는 100% 불투명
INK_BLACK_CUTOFF = 100
WATERMARK_LUMA_CUTOFF = 195

# 이미지 워핑 구간의 경계에서 래스터 틈을 방지하기 위한
# 원본 이미지 기준 겹침 픽셀 수
WARP_OVERLAP_PX = 1.5

RENDER_VERSION = "8.4-high-contrast-monochrome"

# tab_renderer가 글꼴 측정을 할 수 있도록 Qt GUI 애플리케이션 참조를 유지한다.
_QT_APPLICATION = None


def _build_ink_alpha_lut(
    black_cutoff=INK_BLACK_CUTOFF,
    white_cutoff=WATERMARK_LUMA_CUTOFF,
):
    span = max(1, white_cutoff - black_cutoff)
    table = bytearray(256)
    for value in range(256):
        if value <= black_cutoff:
            table[value] = 255
        elif value >= white_cutoff:
            table[value] = 0
        else:
            table[value] = round(255 * (white_cutoff - value) / span)
    return bytes(table)


_INK_ALPHA_LUT = _build_ink_alpha_lut()


# ------------------------------------------------------------
# 1. 해시 및 캐시
# ------------------------------------------------------------

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_cache_paths(score_hash, scale):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    scale_key = str(scale).replace(".", "_")
    return (
        CACHE_DIR / f"score_base_strip_{score_hash}_{scale_key}.png",
        # tab_renderer.py가 이 이름 규칙으로 metadata를 찾으므로 JSON 이름은 유지한다.
        CACHE_DIR / f"score_strip_{score_hash}_{scale_key}.json",
    )


# ------------------------------------------------------------
# 2. DB에서 악보 시스템/마디 정보 조회
# ------------------------------------------------------------

def get_score_layout(pdf_path, db_path=DB_PATH):
    pdf_path = Path(pdf_path)
    db_path = Path(db_path)

    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF 파일을 찾을 수 없습니다: {pdf_path}")
    if not db_path.exists():
        raise FileNotFoundError(f"DB 파일을 찾을 수 없습니다: {db_path}")

    score_hash = sha256_file(pdf_path)

    with sqlite3.connect(db_path) as conn:
        layout = conn.execute(
            "SELECT id, page_count FROM score_layouts WHERE score_hash = ?",
            (score_hash,),
        ).fetchone()
        if layout is None:
            raise ValueError(
                "DB에 등록된 악보 레이아웃이 없습니다. "
                "먼저 score_layout_detector.py를 실행하세요."
            )

        layout_id, page_count = layout
        system_rows = conn.execute("""
            SELECT page_no, system_no, start_measure, measure_count,
                   x0, y0, x1, y1
            FROM score_systems
            WHERE layout_id = ?
            ORDER BY page_no, system_no
        """, (layout_id,)).fetchall()
        measure_rows = conn.execute("""
            SELECT measure_no, page_no, system_no, x0, y0, x1, y1
            FROM score_measures
            WHERE layout_id = ?
            ORDER BY measure_no
        """, (layout_id,)).fetchall()

    if not system_rows or not measure_rows:
        raise ValueError("DB에 악보 시스템 또는 마디 정보가 없습니다.")

    expected = list(range(1, len(measure_rows) + 1))
    actual = [int(row[0]) for row in measure_rows]
    if actual != expected:
        raise ValueError("DB의 마디 번호가 1부터 연속적이지 않습니다.")

    systems = []
    for row in system_rows:
        page_no, system_no, start_measure, measure_count = map(int, row[:4])
        measures = [
            measure for measure in measure_rows
            if int(measure[1]) == page_no and int(measure[2]) == system_no
        ]
        if len(measures) != measure_count:
            raise ValueError(
                f"{start_measure}마디 악보 줄의 마디 수가 DB와 일치하지 않습니다."
            )
        systems.append({
            "page_no": page_no,
            "system_no": system_no,
            "start_measure": start_measure,
            "measure_count": measure_count,
            "x0": float(row[4]),
            "y0": float(row[5]),
            "x1": float(row[6]),
            "y1": float(row[7]),
            "measures": measures,
        })

    # 같은 페이지 안에서 다음 시스템의 위쪽 좌표를 구한다.
    with pymupdf.open(pdf_path) as document:
        if len(document) != int(page_count):
            raise ValueError(
                f"PDF 페이지 수가 DB와 다릅니다: PDF={len(document)}, DB={page_count}"
            )
        for index, system in enumerate(systems):
            page = document[system["page_no"] - 1]
            next_top = float(page.rect.height)
            for candidate in systems[index + 1:]:
                if candidate["page_no"] == system["page_no"]:
                    next_top = candidate["y0"]
                    break
                if candidate["page_no"] > system["page_no"]:
                    break
            system["next_system_top"] = next_top

    print(f"PDF 페이지: {page_count}")
    print(f"악보 줄: {len(systems)}")
    print(f"전체 마디: {len(measure_rows)}")
    return systems, score_hash


# ------------------------------------------------------------
# 3. PDF 벡터에서 수평선/오선/TAB 검출
# ------------------------------------------------------------

def get_horizontal_positions(page, x0, x1, y0, y1):
    positions = []
    width = x1 - x0
    if width <= 0:
        raise ValueError("악보 시스템의 X 좌표 범위가 잘못되었습니다.")

    min_width = max(200.0, width * 0.65)
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            dx = abs(p2.x - p1.x)
            dy = abs(p2.y - p1.y)
            if dy > 0.6 or dx < min_width:
                continue
            y = (p1.y + p2.y) / 2
            if not y0 <= y <= y1:
                continue
            left, right = min(p1.x, p2.x), max(p1.x, p2.x)
            if min(right, x1) - max(left, x0) >= width * 0.65:
                positions.append(float(y))

    positions.sort()
    groups = []
    for y in positions:
        if not groups or y - statistics.mean(groups[-1]) > 1.0:
            groups.append([y])
        else:
            groups[-1].append(y)
    return [statistics.mean(group) for group in groups]


def detect_staff_lines(positions, system_y0):
    best_group = None
    best_cost = float("inf")
    for index in range(len(positions) - STAFF_COUNT + 1):
        group = positions[index:index + STAFF_COUNT]
        if not (system_y0 + 1.5 <= group[0] <= system_y0 + 10.0):
            continue
        gaps = [group[i + 1] - group[i] for i in range(STAFF_COUNT - 1)]
        if not all(3.0 <= gap <= 5.5 for gap in gaps):
            continue
        mean_gap = statistics.mean(gaps)
        cost = sum(abs(gap - mean_gap) for gap in gaps)
        cost += abs(group[0] - (system_y0 + 5.0)) * 0.25
        if cost < best_cost:
            best_cost, best_group = cost, group
    if best_group is None:
        raise ValueError(f"일반 오선 5개를 찾지 못했습니다. Y={system_y0}")
    return [float(y) for y in best_group]


def detect_tab_lines(positions, staff_lines, system_y1):
    """일반 오선 아래에 위치한 첫 번째(1회차) TAB 4선을 선택한다."""
    candidates = [
        y for y in positions
        if staff_lines[-1] + 9.0 < y < system_y1 + 2.0
    ]
    for index in range(len(candidates) - TAB_COUNT + 1):
        group = candidates[index:index + TAB_COUNT]
        gaps = [group[i + 1] - group[i] for i in range(TAB_COUNT - 1)]
        if all(4.5 <= gap <= 8.0 for gap in gaps):
            return [float(y) for y in group]
    return None


def _is_light_pdf_color(color):
    if color is None:
        return False
    if isinstance(color, (tuple, list)) and color:
        if len(color) == 1:
            return float(color[0]) > 0.72
        return min(float(v) for v in color[:3]) > 0.72
    return False


def measure_needed_top_margin(page, staff_top, common_x0, common_x1, prev_bottom):
    """오선 위쪽(코드명·섹션·볼타 괄호·높은 음표 등)이 잘리지 않도록 필요한 상단 여백(pt)을 계산한다."""
    safe_ceiling = max(0.0, float(prev_bottom), float(staff_top) - MAX_TOP_MARGIN_PT)
    min_y = float(staff_top)

    # 1. 텍스트(영어 코드명, 섹션 표기, 볼타 숫자 등) 검사 (연한 워터마크 텍스트 제외)
    for block in page.get_text("dict").get("blocks", []):
        if "lines" not in block:
            continue
        for line in block["lines"]:
            for span in line["spans"]:
                text = span.get("text", "").strip()
                if not text:
                    continue
                if float(span.get("size") or 0.0) > 16.5:
                    continue
                span_color = span.get("color")
                if isinstance(span_color, int):
                    sr = (span_color >> 16) & 0xFF
                    sg = (span_color >> 8) & 0xFF
                    sb = span_color & 0xFF
                    if min(sr, sg, sb) > 185:
                        continue
                bx0, by0, bx1, by1 = (float(v) for v in span["bbox"])
                if bx1 < common_x0 - 2.0 or bx0 > common_x1 + 2.0:
                    continue
                if by0 < safe_ceiling or by0 >= staff_top:
                    continue
                if by1 > staff_top + 12.0:
                    continue
                if by0 < min_y:
                    min_y = by0

    # 2. 벡터 그래픽(볼타 괄호, 높은 덧줄/기둥, 슬러 등) 검사 (연한 워터마크 도형 제외)
    for drawing in page.get_drawings():
        stroke_color = drawing.get("color")
        fill_color = drawing.get("fill")
        has_dark_stroke = stroke_color is not None and not _is_light_pdf_color(stroke_color)
        has_dark_fill = fill_color is not None and not _is_light_pdf_color(fill_color)
        if not has_dark_stroke and not has_dark_fill:
            continue
        rect = drawing.get("rect")
        if rect is None:
            continue
        rx0, ry0, rx1, ry1 = float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)
        if rx1 < common_x0 - 2.0 or rx0 > common_x1 + 2.0:
            continue
        if ry0 < safe_ceiling or ry0 >= staff_top:
            continue
        if ry1 > staff_top + 30.0:
            continue
        if ry0 < min_y:
            min_y = ry0

    return max(0.0, (float(staff_top) - min_y) + TOP_CONTENT_PADDING_PT)


# ------------------------------------------------------------
# 4. 높은음자리표, 시작 세로선, 워터마크 제거
# ------------------------------------------------------------

def find_treble_clef_bbox(page, system_x0, staff_top):
    candidates = []
    for block in page.get_text("dict")["blocks"]:
        if "lines" not in block:
            continue
        for line in block["lines"]:
            for span in line["spans"]:
                if span["text"].strip() != "&":
                    continue
                if "maestro" not in span["font"].lower():
                    continue
                bbox = tuple(float(v) for v in span["bbox"])
                bx0, by0, bx1, by1 = bbox
                if not (system_x0 - 5.0 <= bx0 <= system_x0 + CLEF_X_TOLERANCE_PT):
                    continue
                if by1 < staff_top - 25.0 or by0 > staff_top + 35.0:
                    continue
                candidates.append(bbox)
    if not candidates:
        return None
    return min(candidates, key=lambda box: abs(box[0] - system_x0))


def find_system_start_barline_x(page, system):
    staff_lines = system.get("staff_lines")
    if not staff_lines or len(staff_lines) != STAFF_COUNT:
        return None

    target_x = system["x0"]
    top, bottom = staff_lines[0], staff_lines[-1]
    candidates = []
    for drawing in page.get_drawings():
        for item in drawing["items"]:
            if item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            if abs(p2.x - p1.x) > 0.8:
                continue
            x = (p1.x + p2.x) / 2
            if abs(x - target_x) > BARLINE_X_TOLERANCE_PT:
                continue
            y0, y1 = min(p1.y, p2.y), max(p1.y, p2.y)
            if y0 <= top + 1.5 and y1 >= bottom - 1.5:
                candidates.append(float(x))
    return min(candidates, key=lambda x: abs(x - target_x)) if candidates else None


def extract_dark_ink_layer(image):
    """흰 배경과 연한 워터마크를 완전 투명하게 제거하고 검은 악보 잉크만 남긴다.

    불투명 워터마크 사각형이 전역 오선지를 가려 선이 끊기는 현상과
    워터마크 잔상을 동시에 해결한다.
    """
    gray = image.convertToFormat(QImage.Format.Format_Grayscale8)
    if gray.isNull():
        raise RuntimeError("악보 영역의 그레이스케일 변환에 실패했습니다.")

    width = gray.width()
    height = gray.height()
    bytes_per_line = gray.bytesPerLine()
    expected_size = bytes_per_line * height

    raw_gray = bytes(gray.constBits())[:expected_size]
    alpha_bytes = raw_gray.translate(_INK_ALPHA_LUT)
    alpha_mask = QImage(
        alpha_bytes,
        width,
        height,
        bytes_per_line,
        QImage.Format.Format_Alpha8,
    )
    if alpha_mask.isNull():
        raise RuntimeError("워터마크 제거용 알파 마스크 생성에 실패했습니다.")

    ink_layer = QImage(width, height, QImage.Format.Format_ARGB32)
    if ink_layer.isNull():
        raise MemoryError("잉크 레이어 이미지 생성 실패")
    ink_layer.fill(QColor(0, 0, 0, 255))

    painter = QPainter(ink_layer)
    if not painter.isActive():
        raise RuntimeError("잉크 레이어 마스크 적용을 시작하지 못했습니다.")
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    painter.drawImage(0, 0, alpha_mask)
    painter.end()

    return ink_layer


def render_clip(page, rect, scale):
    """PDF 영역을 흰 배경에 렌더링한 뒤 워터마크와 배경을 제거한 투명 잉크 레이어로 반환한다."""
    rect = pymupdf.Rect(rect) & page.rect
    if rect.is_empty:
        raise ValueError("PDF 렌더링 영역이 비어 있습니다.")
    pixmap = page.get_pixmap(
        matrix=pymupdf.Matrix(scale, scale),
        clip=rect,
        alpha=False,
    )
    image = QImage.fromData(pixmap.tobytes("png"), "PNG")
    if image.isNull():
        raise RuntimeError("PDF 영역을 이미지로 변환하지 못했습니다.")
    return extract_dark_ink_layer(image), rect


def remove_clef_from_upper_image(image, bbox, crop_rect, staff_lines, scale_x, scale_y):
    """반복 높은음자리표 글리프만 투명하게 제거한다.

    오선은 시스템 이미지에서 제거하고 최종 캔버스에서 한 번만 그리므로,
    여기서는 지운 영역에 오선을 다시 그리지 않는다.
    """
    if bbox is None:
        return image

    bx0, by0, bx1, by1 = bbox
    px0 = (bx0 - crop_rect.x0) * scale_x
    py0 = (by0 - crop_rect.y0) * scale_y
    px1 = (bx1 - crop_rect.x0) * scale_x
    py1 = (by1 - crop_rect.y0) * scale_y

    painter = QPainter(image)
    painter.setCompositionMode(
        QPainter.CompositionMode.CompositionMode_Clear
    )
    painter.fillRect(
        QRectF(
            px0 - 1.5,
            py0 - 1.5,
            max(1.0, px1 - px0 + 3.0),
            max(1.0, py1 - py0 + 3.0),
        ),
        QColor(0, 0, 0, 0),
    )
    painter.end()
    return image


def remove_system_start_barline(panel, barline_x, common_x0, staff_top_pt, scale):
    """시스템 시작 세로선만 지운다.

    첫 번째 오선 위쪽(코드명/섹션/볼타 괄호)은 보존하고,
    오선 시작 위치 아래의 세로 경계선만 투명하게 제거한다.
    """
    if barline_x is None:
        return panel

    pixel_x = round((barline_x - common_x0) * scale)
    mask_width = max(3, round(BARLINE_MASK_WIDTH_PT * scale))
    mask_x = pixel_x - mask_width // 2
    mask_top = max(0.0, float(staff_top_pt) * scale - 1.5)

    painter = QPainter(panel)
    painter.setCompositionMode(
        QPainter.CompositionMode.CompositionMode_Clear
    )
    painter.fillRect(
        QRectF(mask_x, mask_top, mask_width, max(1.0, panel.height() - mask_top)),
        QColor(0, 0, 0, 0),
    )
    painter.end()
    return panel


# ------------------------------------------------------------
# 5. 기준선 앵커를 이용한 픽셀 단위 세로 변환
# ------------------------------------------------------------

def _validate_anchors(source_anchors, target_anchors, source_height, target_height):
    if len(source_anchors) != len(target_anchors) or len(source_anchors) < 3:
        raise ValueError("세로 정렬 앵커 개수가 올바르지 않습니다.")
    if abs(source_anchors[0]) > 1.0 or abs(target_anchors[0]) > 1.0:
        raise ValueError("세로 정렬 앵커의 첫 좌표는 0이어야 합니다.")
    if abs(source_anchors[-1] - source_height) > 1.5:
        raise ValueError("원본 세로 앵커의 마지막 좌표가 이미지 높이와 다릅니다.")
    if abs(target_anchors[-1] - target_height) > 1.5:
        raise ValueError("대상 세로 앵커의 마지막 좌표가 이미지 높이와 다릅니다.")
    if any(b <= a for a, b in zip(source_anchors, source_anchors[1:])):
        raise ValueError("원본 세로 앵커가 오름차순이 아닙니다.")
    if any(b <= a for a, b in zip(target_anchors, target_anchors[1:])):
        raise ValueError("대상 세로 앵커가 오름차순이 아닙니다.")


def warp_image_by_y_anchors(source_image, source_anchors,
                            target_anchors, target_height):
    """각 기준선 사이를 독립적인 선형 변환으로 매핑한다."""
    source_anchors = [float(v) for v in source_anchors]
    target_anchors = [float(v) for v in target_anchors]
    target_height = int(target_height)

    source_height = float(source_image.height())
    source_width = float(source_image.width())

    _validate_anchors(
        source_anchors,
        target_anchors,
        source_height,
        float(target_height)
    )

    output = QImage(
        source_image.width(),
        target_height,
        QImage.Format.Format_ARGB32
    )
    if output.isNull():
        raise MemoryError("세로 정렬 이미지 생성 실패")
    output.fill(QColor(0, 0, 0, 0))

    painter = QPainter(output)
    if not painter.isActive():
        raise RuntimeError("세로 정렬 렌더링을 시작하지 못했습니다.")
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    for index in range(len(source_anchors) - 1):
        src_top = source_anchors[index]
        src_bottom = source_anchors[index + 1]
        dst_top = target_anchors[index]
        dst_bottom = target_anchors[index + 1]

        src_h = src_bottom - src_top
        dst_h = dst_bottom - dst_top
        if src_h <= 0 or dst_h <= 0:
            painter.end()
            raise ValueError("세로 정렬 구간의 높이가 0 이하입니다.")

        scale_y = dst_h / src_h

        overlap = WARP_OVERLAP_PX
        src_y = max(0.0, src_top - overlap)
        src_bottom_draw = min(
            source_height,
            src_bottom + overlap
        )

        dst_y = dst_top + (src_y - src_top) * scale_y
        dst_bottom_draw = (
            dst_top
            + (src_bottom_draw - src_top) * scale_y
        )

        painter.drawImage(
            QRectF(
                0.0,
                dst_y,
                source_width,
                max(0.1, dst_bottom_draw - dst_y)
            ),
            source_image,
            QRectF(
                0.0,
                src_y,
                source_width,
                max(0.1, src_bottom_draw - src_y)
            )
        )

    painter.end()
    return output


# ------------------------------------------------------------
# 6. 모든 시스템의 전역 기준 좌표 계산
# ------------------------------------------------------------

def prepare_global_layout(document, systems, common_x0, common_x1):
    """전체 악보 시스템의 모든 선과 동적 상/하 여백을 계산한다."""
    prepared = []
    staff_offsets = []
    tab_offsets = []
    staff_to_tab_gaps = []
    upper_tail_samples = []
    top_margin_samples = []
    prev_bottom_by_page = {}

    for system in systems:
        page_no = int(system["page_no"])
        page = document[page_no - 1]
        horizontal = get_horizontal_positions(
            page,
            system["x0"], system["x1"],
            system["y0"] - 2.0,
            system["next_system_top"] - 5.0
        )
        staff_lines = detect_staff_lines(horizontal, system["y0"])
        tab_lines = detect_tab_lines(horizontal, staff_lines, system["y1"])

        system["staff_lines"] = staff_lines
        system["tab_lines"] = tab_lines

        prev_bottom = prev_bottom_by_page.get(page_no, 0.0)
        needed_top = measure_needed_top_margin(
            page,
            staff_lines[0],
            common_x0,
            common_x1,
            prev_bottom,
        )
        top_margin_samples.append(needed_top)

        # 다음 줄의 상단 크롭이 현재 줄의 TAB(<2x> 포함)을 침범하지 않도록 하단 경계를 기록한다.
        lowest_line = max([float(system["y1"]), *(float(y) for y in horizontal)])
        prev_bottom_by_page[page_no] = lowest_line + PREV_SYSTEM_CLEARANCE_PT

        staff_offsets.append([
            line - staff_lines[0] for line in staff_lines
        ])

        item = {
            "system": system,
            "page": page,
            "staff_lines": staff_lines,
            "tab_lines": tab_lines,
            "prev_bottom": prev_bottom,
            "crop_top": None,
            "upper_end": None,
        }

        if tab_lines is not None:
            tab_offsets.append([
                line - tab_lines[0] for line in tab_lines
            ])
            staff_to_tab_gaps.append(
                tab_lines[0] - staff_lines[-1]
            )

        prepared.append(item)

        print(
            f"페이지 {system['page_no']} | {system['start_measure']}마디 | "
            f"오선 5개 | TAB {'4개' if tab_lines is not None else '없음'}"
        )

    if len(prepared) != len(systems):
        raise RuntimeError("악보 시스템 분석 개수가 일치하지 않습니다.")
    if not tab_offsets:
        raise ValueError("TAB 4선의 기준을 계산할 수 없습니다.")

    # A. 오선 위쪽 공통 여백을 악보 내 코드/볼타 높이에 맞춰 자동 결정
    common_top_margin = max(
        MIN_TOP_MARGIN_PT,
        min(
            MAX_TOP_MARGIN_PT,
            max(top_margin_samples) if top_margin_samples else MIN_TOP_MARGIN_PT,
        ),
    )

    for item in prepared:
        staff_top = item["staff_lines"][0]
        available_top = max(12.0, staff_top - item["prev_bottom"])
        actual_top_margin = min(common_top_margin, available_top)
        item["crop_top"] = max(0.0, staff_top - actual_top_margin)

    # B. 각 오선의 상대 위치를 개별적으로 중앙값 계산
    canonical_staff_offsets = [
        statistics.median(row[i] for row in staff_offsets)
        for i in range(STAFF_COUNT)
    ]
    canonical_staff = [
        common_top_margin + offset
        for offset in canonical_staff_offsets
    ]

    # C. TAB의 각 선도 개별 상대 위치를 중앙값으로 계산
    raw_tab_offsets = [
        statistics.median(row[i] for row in tab_offsets)
        for i in range(TAB_COUNT)
    ]
    base_tab_gap = (raw_tab_offsets[-1] - raw_tab_offsets[0]) / max(1, TAB_COUNT - 1)
    expanded_tab_gap = max(8.5, base_tab_gap * 1.35)
    canonical_tab_offsets = [expanded_tab_gap * i for i in range(TAB_COUNT)]
    canonical_staff_to_tab_gap = statistics.median(staff_to_tab_gaps)

    for item in prepared:
        lines = item["tab_lines"]
        if lines is not None:
            upper_end = lines[0] - TAB_TOP_PADDING_PT - SYSTEM_GAP_PT
            upper_end = min(
                upper_end,
                item["system"]["next_system_top"] - 5.0
            )
            item["upper_end"] = upper_end
            upper_tail_samples.append(upper_end - item["staff_lines"][-1])

    if not upper_tail_samples:
        raise ValueError("일반 악보 영역의 아래쪽 여백을 계산할 수 없습니다.")

    common_upper_tail = max(upper_tail_samples)
    target_upper_end = canonical_staff[-1] + common_upper_tail

    target_tab_first = (
        target_upper_end + SYSTEM_GAP_PT + TAB_TOP_PADDING_PT
    )
    canonical_tab = [
        target_tab_first + offset
        for offset in canonical_tab_offsets
    ]

    target_upper_end = target_tab_first - TAB_TOP_PADDING_PT - SYSTEM_GAP_PT

    for item in prepared:
        if item["tab_lines"] is None:
            item["upper_end"] = min(
                item["staff_lines"][-1] + common_upper_tail,
                item["system"]["next_system_top"] - 5.0
            )
        if item["upper_end"] <= item["crop_top"]:
            raise ValueError(
                f"{item['system']['start_measure']}마디의 상단 렌더링 영역이 잘못되었습니다."
            )

    panel_height_pt = canonical_tab[-1] + TAB_BOTTOM_PADDING_PT + 3.0

    print(f"\n공통 상단 여백(오선 위): {common_top_margin:.3f}pt")
    print("공통 일반 오선 좌표(pt):")
    print([round(v, 3) for v in canonical_staff])
    print("공통 TAB 좌표(pt):")
    print([round(v, 3) for v in canonical_tab])
    print(f"공통 오선-TAB 기준 간격: {canonical_staff_to_tab_gap:.3f}pt")
    print(f"공통 상단 패널 끝: {target_upper_end:.3f}pt")

    return {
        "systems": prepared,
        "common_top_margin": common_top_margin,
        "staff_positions": canonical_staff,
        "tab_positions": canonical_tab,
        "canonical_staff_offsets": canonical_staff_offsets,
        "canonical_tab_offsets": canonical_tab_offsets,
        "staff_to_tab_gap": canonical_staff_to_tab_gap,
        "target_upper_end": target_upper_end,
        "panel_height_pt": panel_height_pt,
    }


# ------------------------------------------------------------
# 7. PDF 벡터 오선/TAB 선을 개별 제거
# ------------------------------------------------------------

def _single_horizontal_line_path(drawing):
    """개별 수평선 하나로만 구성된 PDF drawing 경로를 판별한다."""
    items = drawing.get("items", [])
    if not items:
        return None

    segment_ys = []
    segment_lefts = []
    segment_rights = []

    for item in items:
        if item[0] != "l":
            return None

        p1, p2 = item[1], item[2]
        dx = abs(p2.x - p1.x)
        dy = abs(p2.y - p1.y)

        if dy > 0.6 or dx < 1.0:
            return None

        segment_ys.append((p1.y + p2.y) / 2.0)
        segment_lefts.append(min(p1.x, p2.x))
        segment_rights.append(max(p1.x, p2.x))

    if max(segment_ys) - min(segment_ys) > 0.8:
        return None

    rect = pymupdf.Rect(drawing["rect"])

    if rect.height > 2.0:
        return None

    return {
        "y": statistics.mean(segment_ys),
        "x0": min(segment_lefts),
        "x1": max(segment_rights),
        "rect": rect,
    }


def remove_staff_line_vector_paths(document, prepared_systems):
    """각 시스템의 오선/TAB 벡터 선만 PDF 페이지에서 제거한다."""
    systems_by_page = {}
    for item in prepared_systems:
        page_no = int(item["system"]["page_no"])
        systems_by_page.setdefault(page_no, []).append(item)

    total_removed = 0

    for page_no, page_items in systems_by_page.items():
        page = document[page_no - 1]
        drawings = page.get_drawings()
        redaction_count = 0
        missing_lines = []

        expected_by_system = {}
        for item in page_items:
            system = item["system"]
            expected = [
                ("staff", index, float(y))
                for index, y in enumerate(item["staff_lines"])
            ]
            if item["tab_lines"] is not None:
                expected.extend(
                    ("tab", index, float(y))
                    for index, y in enumerate(item["tab_lines"])
                )

            key = (int(system["system_no"]), int(system["start_measure"]))
            expected_by_system[key] = {
                "item": item,
                "lines": expected,
                "matched": set(),
            }

        for drawing in drawings:
            line_path = _single_horizontal_line_path(drawing)
            if line_path is None:
                continue

            path_width = line_path["x1"] - line_path["x0"]
            if path_width <= 0:
                continue

            for key, record in expected_by_system.items():
                item = record["item"]
                system = item["system"]
                system_width = float(system["x1"]) - float(system["x0"])
                min_width = max(200.0, system_width * 0.65)

                overlap_width = (
                    min(line_path["x1"], float(system["x1"]))
                    - max(line_path["x0"], float(system["x0"]))
                )
                if overlap_width < min_width or path_width < min_width:
                    continue

                candidates = []
                for line_kind, line_index, expected_y in record["lines"]:
                    line_key = (line_kind, line_index)
                    difference = abs(line_path["y"] - expected_y)
                    if difference <= 1.0:
                        candidates.append((difference, line_key))

                if not candidates:
                    continue

                candidates.sort(key=lambda value: value[0])
                _, line_key = candidates[0]

                drawing_rect = line_path["rect"]
                stroke_width = float(drawing.get("width") or 0.5)
                pad_x = max(0.25, stroke_width * 0.75)
                pad_y = max(0.75, stroke_width * 0.75)
                redaction_rect = pymupdf.Rect(
                    drawing_rect.x0 - pad_x,
                    drawing_rect.y0 - pad_y,
                    drawing_rect.x1 + pad_x,
                    drawing_rect.y1 + pad_y,
                )

                page.add_redact_annot(
                    redaction_rect,
                    fill=False,
                    cross_out=False,
                )
                record["matched"].add(line_key)
                redaction_count += 1
                break

        for key, record in expected_by_system.items():
            expected_keys = {
                (line_kind, line_index)
                for line_kind, line_index, _ in record["lines"]
            }
            missing = expected_keys - record["matched"]
            if missing:
                item = record["item"]
                system = item["system"]
                labels = [
                    f"{kind}{index + 1}"
                    for kind, index in sorted(missing)
                ]
                missing_lines.append(
                    f"{system['start_measure']}마디 시스템({system['system_no']}): "
                    + ", ".join(labels)
                )

        if missing_lines:
            raise RuntimeError(
                f"페이지 {page_no}에서 오선/TAB 선을 개별 벡터 경로로 분리하지 못했습니다.\n"
                + "\n".join(missing_lines)
                + "\n잘못된 결과를 저장하지 않도록 렌더링을 중단했습니다."
            )

        if redaction_count:
            changed = page.apply_redactions(
                images=0,
                graphics=1,
                text=1,
            )
            if not changed:
                raise RuntimeError(
                    f"페이지 {page_no}의 오선/TAB 벡터 선 제거가 적용되지 않았습니다."
                )

        remaining_lines = []
        for drawing in page.get_drawings():
            line_path = _single_horizontal_line_path(drawing)
            if line_path is None:
                continue

            for key, record in expected_by_system.items():
                item = record["item"]
                system = item["system"]
                system_width = float(system["x1"]) - float(system["x0"])
                min_width = max(200.0, system_width * 0.65)
                overlap_width = (
                    min(line_path["x1"], float(system["x1"]))
                    - max(line_path["x0"], float(system["x0"]))
                )
                if overlap_width < min_width:
                    continue

                for line_kind, line_index, expected_y in record["lines"]:
                    if (
                        abs(line_path["y"] - expected_y) <= 1.0
                        and (line_path["x1"] - line_path["x0"]) >= min_width
                    ):
                        remaining_lines.append(
                            f"{system['start_measure']}마디 {line_kind}{line_index + 1}"
                        )
                        break

        if remaining_lines:
            raise RuntimeError(
                f"페이지 {page_no}에 제거되지 않은 오선/TAB 수평 경로가 남아 있습니다: "
                + ", ".join(remaining_lines)
                + "\n중복 선이 포함된 이미지를 저장하지 않도록 렌더링을 중단했습니다."
            )

        total_removed += redaction_count
        print(
            f"페이지 {page_no}: 오선/TAB 벡터 선 {redaction_count}개 제거"
        )

        for item in page_items:
            item["page"] = document[page_no - 1]

    print(f"전체 제거된 오선/TAB 벡터 경로: {total_removed}개")
    return total_removed


# ------------------------------------------------------------
# 7. 원본 이미지의 PDF 선 좌표를 픽셀 앵커로 변환
# ------------------------------------------------------------

def pdf_y_to_image_pixel(y, crop_rect, image):
    """PyMuPDF clip의 실제 래스터 높이를 기준으로 PDF Y를 픽셀로 변환."""
    return (float(y) - float(crop_rect.y0)) * image.height() / crop_rect.height


def build_upper_anchor_pairs(image, crop_rect, staff_lines,
                             canonical_staff_offsets, target_upper_end,
                             common_top_margin, scale):
    source = [0.0]
    source.extend(
        pdf_y_to_image_pixel(y, crop_rect, image)
        for y in staff_lines
    )
    source.append(float(image.height()))

    # 1번째 오선 위쪽(코드명/섹션/볼타 괄호)은 늘리지 않고 원본 1:1 비율을 유지한다.
    src_staff0_px = source[1]
    dst_staff0_px = float(common_top_margin) * scale
    paste_y = dst_staff0_px - src_staff0_px

    target = [0.0]
    target.extend(src_staff0_px + float(offset) * scale for offset in canonical_staff_offsets)

    # 5번째 오선 아래(가사 영역)도 늘리지 않고 원본 1:1 비율을 유지한다.
    natural_tail_px = source[-1] - source[-2]
    max_local_bottom_px = float(target_upper_end) * scale - paste_y
    target_bottom_px = min(max_local_bottom_px, target[-1] + natural_tail_px)
    target.append(max(target[-1] + 1.0, target_bottom_px))

    if any(b <= a for a, b in zip(source, source[1:])):
        raise ValueError("일반 오선의 원본 픽셀 앵커가 겹치거나 역전되었습니다.")
    if any(b <= a for a, b in zip(target, target[1:])):
        raise ValueError("일반 오선의 목표 픽셀 앵커가 겹치거나 역전되었습니다.")
    return source, target, paste_y


def build_tab_anchor_pairs(image, crop_rect, tab_lines,
                           target_tab_positions, scale):
    source = [0.0]
    source.extend(
        pdf_y_to_image_pixel(y, crop_rect, image)
        for y in tab_lines
    )
    source.append(float(image.height()))

    target_top_pt = target_tab_positions[0] - TAB_TOP_PADDING_PT
    target_bottom_pt = target_tab_positions[-1] + TAB_BOTTOM_PADDING_PT
    target = [0.0]
    target.extend(
        (float(y) - target_top_pt) * scale
        for y in target_tab_positions
    )
    target.append((target_bottom_pt - target_top_pt) * scale)

    if any(b <= a for a, b in zip(source, source[1:])):
        raise ValueError("TAB 원본 픽셀 앵커가 겹치거나 역전되었습니다.")
    if any(b <= a for a, b in zip(target, target[1:])):
        raise ValueError("TAB 목표 픽셀 앵커가 겹치거나 역전되었습니다.")
    return source, target, target_top_pt, target_bottom_pt


# ------------------------------------------------------------
# 8. 악보 시스템 하나를 공통 픽셀 좌표로 정렬
# ------------------------------------------------------------

def render_system_panel(item, common_x0, common_x1, layout_info, scale):
    """한 시스템의 일반 악보 음표/코드/가사만 투명 패널에 렌더링한다."""
    page = item["page"]
    system = item["system"]
    crop_top = item["crop_top"]
    upper_end = item["upper_end"]

    panel_width = round((common_x1 - common_x0) * scale)
    panel_height = round(layout_info["panel_height_pt"] * scale)
    if panel_width <= 0 or panel_height <= 0:
        raise ValueError("악보 패널 크기가 잘못되었습니다.")

    panel = QImage(
        panel_width,
        panel_height,
        QImage.Format.Format_ARGB32,
    )
    if panel.isNull():
        raise MemoryError("악보 패널 생성 실패")
    panel.fill(QColor(0, 0, 0, 0))

    upper_rect = pymupdf.Rect(
        common_x0,
        crop_top,
        common_x1,
        upper_end,
    )
    upper_image, actual_upper_rect = render_clip(page, upper_rect, scale)

    clef_bbox = find_treble_clef_bbox(
        page,
        system["x0"],
        item["staff_lines"][0],
    )
    if clef_bbox is not None:
        scale_x = upper_image.width() / actual_upper_rect.width
        scale_y = upper_image.height() / actual_upper_rect.height
        upper_image = remove_clef_from_upper_image(
            upper_image,
            clef_bbox,
            actual_upper_rect,
            item["staff_lines"],
            scale_x,
            scale_y,
        )

    source_staff_anchors, target_staff_anchors, paste_y = build_upper_anchor_pairs(
        upper_image,
        actual_upper_rect,
        item["staff_lines"],
        layout_info["canonical_staff_offsets"],
        layout_info["target_upper_end"],
        layout_info["common_top_margin"],
        scale,
    )
    target_upper_height = max(1, round(target_staff_anchors[-1]))
    normalized_upper = warp_image_by_y_anchors(
        upper_image,
        source_staff_anchors,
        target_staff_anchors,
        target_upper_height,
    )

    painter = QPainter(panel)
    if not painter.isActive():
        raise RuntimeError("악보 패널 렌더링을 시작하지 못했습니다.")
    painter.drawImage(QPointF(0.0, paste_y), normalized_upper)
    painter.end()

    if system["start_measure"] > 1:
        barline_x = find_system_start_barline_x(page, system)
        if barline_x is not None:
            panel = remove_system_start_barline(
                panel,
                barline_x,
                common_x0,
                layout_info["staff_positions"][0],
                scale,
            )
            print(f"{system['start_measure']}마디: 시작 세로선 제거")

    return panel


# ------------------------------------------------------------
# 9. 시스템 사이 연결부
# ------------------------------------------------------------

def create_system_connector(width, height, layout_info, scale):
    """시스템 사이의 투명 영역. 일반 오선은 전역 선, TAB은 별도 오버레이가 담당한다."""
    connector = QImage(
        width,
        height,
        QImage.Format.Format_ARGB32,
    )
    if connector.isNull():
        raise MemoryError("시스템 연결 영역 생성 실패")
    connector.fill(QColor(0, 0, 0, 0))
    return connector


# ------------------------------------------------------------
# 10. 전체 시스템 연결 및 마디 X 좌표 계산
# ------------------------------------------------------------

def combine_systems(panels, prepared_systems, common_x0, common_x1,
                    layout_info, scale):
    if not panels:
        raise ValueError("렌더링된 악보 시스템이 없습니다.")

    panel_width = panels[0].width()
    panel_height = panels[0].height()
    if any(
        panel.width() != panel_width or panel.height() != panel_height
        for panel in panels
    ):
        raise ValueError("악보 시스템 패널 크기가 동일하지 않습니다.")

    connector_width = max(1, round(CONNECTOR_WIDTH_PT * scale))
    total_width = (
        panel_width * len(panels)
        + connector_width * (len(panels) - 1)
    )

    canvas = QImage(
        total_width,
        panel_height,
        QImage.Format.Format_RGB32,
    )
    if canvas.isNull():
        raise MemoryError("전체 악보 이미지 생성 실패")
    canvas.fill(Qt.GlobalColor.white)

    painter = QPainter(canvas)
    if not painter.isActive():
        raise RuntimeError("전체 악보 합성 실패")

    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    painter.setPen(QPen(QColor(30, 30, 30), max(1.0, 0.55 * scale)))

    global_staff_y = [
        round(float(y) * scale)
        for y in layout_info["staff_positions"]
    ]

    for y in global_staff_y:
        painter.drawLine(0, y, total_width - 1, y)

    positions = {}
    current_x = 0

    for index, (panel, item) in enumerate(
        zip(panels, prepared_systems)
    ):
        system = item["system"]
        painter.drawImage(current_x, 0, panel)

        for measure in system["measures"]:
            measure_no = int(measure[0])
            local_left = round(
                (float(measure[3]) - common_x0) * scale
            )
            local_right = round(
                (float(measure[5]) - common_x0) * scale
            )

            local_left = max(0, min(panel_width, local_left))
            local_right = max(0, min(panel_width, local_right))

            if local_right <= local_left:
                raise ValueError(
                    f"{measure_no}마디의 X 좌표가 잘못되었습니다."
                )

            left = current_x + local_left
            right = current_x + local_right

            positions[measure_no] = {
                "left": left,
                "right": right,
                "center": (left + right) / 2,
                "width": right - left,
                "page_no": system["page_no"],
                "system_no": system["system_no"],
            }

        current_x += panel_width

        if index < len(panels) - 1:
            connector = create_system_connector(
                connector_width,
                panel_height,
                layout_info,
                scale,
            )
            painter.drawImage(current_x, 0, connector)
            current_x += connector_width

    painter.end()

    if sorted(positions) != list(range(1, len(positions) + 1)):
        raise ValueError("최종 이미지의 마디 좌표가 연속적이지 않습니다.")

    return canvas, positions


# ------------------------------------------------------------
# 11. 캐시 저장/불러오기
# ------------------------------------------------------------

def save_cache(image, positions, image_path, metadata_path, score_hash, scale,
               layout_info):
    if not image.save(str(image_path), "PNG"):
        raise RuntimeError("전체 악보 캐시 이미지 저장 실패")

    metadata = {
        "score_hash": score_hash,
        "render_version": RENDER_VERSION,
        "scale": scale,
        "image_width": image.width(),
        "image_height": image.height(),
        "measure_count": len(positions),
        "measure_positions": positions,
        "staff_positions_pt": layout_info["staff_positions"],
        "tab_positions_pt": layout_info["tab_positions"],
    }
    temp_path = metadata_path.with_suffix(".json.tmp")
    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(metadata, file, ensure_ascii=False, indent=2)
    temp_path.replace(metadata_path)
    print("일반 악보 베이스 캐시 저장 완료")


def load_cache(image_path, metadata_path, score_hash, scale):
    if not image_path.exists() or not metadata_path.exists():
        return None
    try:
        with open(metadata_path, "r", encoding="utf-8") as file:
            metadata = json.load(file)
        if metadata.get("score_hash") != score_hash:
            return None
        if metadata.get("render_version") != RENDER_VERSION:
            return None
        if metadata.get("scale") != scale:
            return None

        image = QImage(str(image_path))
        if image.isNull():
            return None
        if image.width() != metadata.get("image_width"):
            return None
        if image.height() != metadata.get("image_height"):
            return None

        raw = metadata.get("measure_positions", {})
        positions = {int(key): value for key, value in raw.items()}
        if len(positions) != metadata.get("measure_count"):
            return None
        if sorted(positions) != list(range(1, len(positions) + 1)):
            return None
        print("기존 일반 악보 베이스 캐시를 불러왔습니다.")
        return image, positions
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------
# 12. 전체 악보 렌더링
# ------------------------------------------------------------

def ensure_qgui_application():
    """TAB 렌더러의 QFont/QFontMetricsF 사용에 필요한 Qt 앱을 준비한다."""
    global _QT_APPLICATION

    app = QGuiApplication.instance()
    if app is None:
        app = QGuiApplication(["BassSyncScoreViewer"])

    _QT_APPLICATION = app
    return app


def import_tab_renderer():
    """스크립트 직접 실행과 패키지 실행을 모두 지원한다."""
    try:
        from .tab_renderer import render_tab
        return render_tab
    except ImportError:
        try:
            from tab_renderer import render_tab
            return render_tab
        except ImportError as exc:
            raise RuntimeError(
                "tab_renderer.py를 불러오지 못했습니다. "
                "score_analysis 폴더에 tab_renderer.py가 있는지 확인하세요."
            ) from exc


def compose_generated_tab(
    base_image,
    pdf_path,
    metadata_path,
    scale,
    timing_path=TIMING_JSON_PATH,
    map_path=TAB_MAP_JSON_PATH,
    tab_output_dir=TAB_OUTPUT_DIR,
    alt_output_dir=None,
    alt_output_stem="full_score_strip",
):
    """일반 악보 베이스에 새로 생성한 TAB 투명 오버레이(1회차 및 다중 회차)를 합성한다."""
    pdf_path = Path(pdf_path).resolve()
    metadata_path = Path(metadata_path).resolve()
    timing_path = Path(timing_path).resolve()
    map_path = Path(map_path).resolve()
    tab_output_dir = Path(tab_output_dir).resolve()

    for input_path, label in (
        (timing_path, "TAB 타이밍 JSON"),
        (map_path, "TAB 마디 매핑 JSON"),
        (metadata_path, "악보 좌표 metadata"),
    ):
        if not input_path.exists():
            raise FileNotFoundError(f"{label} 파일을 찾을 수 없습니다: {input_path}")

    app = ensure_qgui_application()
    render_tab = import_tab_renderer()

    print("\n새 TAB을 생성하고 일반 악보와 합성합니다.")
    render_tab(
        pdf_path=pdf_path,
        timing_path=timing_path,
        map_path=map_path,
        output_dir=tab_output_dir,
        scale=scale,
        score_metadata_path=metadata_path,
        preview_start=1,
        preview_count=4,
        draw_string_labels=False,
    )
    app.processEvents()

    overlay_path = tab_output_dir / "tab_overlay.png"
    overlay = QImage(str(overlay_path))
    if overlay.isNull():
        raise RuntimeError(f"새 TAB 투명 오버레이를 읽지 못했습니다: {overlay_path}")

    if overlay.width() != base_image.width() or overlay.height() != base_image.height():
        raise RuntimeError(
            "일반 악보와 새 TAB의 이미지 크기가 다릅니다.\n"
            f"일반 악보: {base_image.width()} x {base_image.height()}\n"
            f"새 TAB: {overlay.width()} x {overlay.height()}\n"
            "두 렌더러의 --scale 및 좌표 metadata를 확인하세요."
        )

    combined = base_image.copy()
    painter = QPainter(combined)
    if not painter.isActive():
        raise RuntimeError("새 TAB 오버레이 합성을 시작하지 못했습니다.")

    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
    painter.drawImage(0, 0, overlay)
    painter.end()

    print(f"새 TAB 오버레이 합성 완료: {overlay_path}")
    print(f"최종 악보 크기: {combined.width()} x {combined.height()}")

    # 다중 회차(<2x> 등) 오버레이가 있으면 동일한 일반 악보 베이스에 합성해 별도 파일로 저장한다.
    if alt_output_dir is not None:
        alt_dir = Path(alt_output_dir)
        alt_dir.mkdir(parents=True, exist_ok=True)
        for alt_overlay_path in sorted(tab_output_dir.glob("tab_overlay_pass*.png")):
            suffix_part = alt_overlay_path.stem.replace("tab_overlay_", "")
            alt_overlay = QImage(str(alt_overlay_path))
            if alt_overlay.isNull():
                continue
            if alt_overlay.width() != base_image.width() or alt_overlay.height() != base_image.height():
                continue
            alt_combined = base_image.copy()
            alt_painter = QPainter(alt_combined)
            alt_painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            alt_painter.drawImage(0, 0, alt_overlay)
            alt_painter.end()
            alt_out_path = alt_dir / f"{alt_output_stem}_{suffix_part}.png"
            if alt_combined.save(str(alt_out_path), "PNG"):
                print(f"다중 회차 합성 악보 저장: {alt_out_path}")

    return combined


def render_full_score_strip(
    pdf_path,
    scale=DEFAULT_SCALE,
    use_cache=True,
    db_path=DB_PATH,
    timing_path=TIMING_JSON_PATH,
    map_path=TAB_MAP_JSON_PATH,
    tab_output_dir=TAB_OUTPUT_DIR,
    include_generated_tab=True,
    alt_output_dir=None,
    alt_output_stem="full_score_strip",
):
    """일반 악보 베이스를 렌더링하고, 기본 설정에서는 신규 TAB을 합성해 반환한다."""
    pdf_path = Path(pdf_path).resolve()
    db_path = Path(db_path).resolve()
    timing_path = Path(timing_path).resolve()
    map_path = Path(map_path).resolve()
    tab_output_dir = Path(tab_output_dir).resolve()

    if scale <= 0:
        raise ValueError("렌더링 배율은 0보다 커야 합니다.")

    systems, score_hash = get_score_layout(pdf_path, db_path)
    base_image_path, metadata_path = get_cache_paths(score_hash, scale)

    base_image = None
    positions = None

    if use_cache:
        cached = load_cache(
            base_image_path,
            metadata_path,
            score_hash,
            scale,
        )
        if cached is not None:
            base_image, positions = cached

    if base_image is None:
        common_x0 = min(system["x0"] for system in systems)
        common_x1 = max(system["x1"] for system in systems)
        if common_x1 <= common_x0:
            raise ValueError("전체 악보 X 좌표 범위가 잘못되었습니다.")

        print(
            "\n일반 악보 콘텐츠를 정렬합니다. "
            "TAB은 원본에서 가져오지 않고 별도로 생성합니다."
        )
        with pymupdf.open(pdf_path) as document:
            layout_info = prepare_global_layout(
                document,
                systems,
                common_x0,
                common_x1,
            )

            prepared = layout_info["systems"]
            remove_staff_line_vector_paths(document, prepared)

            panels = []
            for index, item in enumerate(prepared, start=1):
                panel = render_system_panel(
                    item,
                    common_x0,
                    common_x1,
                    layout_info,
                    scale,
                )
                panels.append(panel)
                print(
                    f"\r일반 악보 시스템 렌더링: {index}/{len(prepared)}",
                    end="",
                    flush=True,
                )
        print()

        base_image, positions = combine_systems(
            panels,
            prepared,
            common_x0,
            common_x1,
            layout_info,
            scale,
        )

        save_cache(
            base_image,
            positions,
            base_image_path,
            metadata_path,
            score_hash,
            scale,
            layout_info,
        )

    if positions is None or base_image is None:
        raise RuntimeError("일반 악보 베이스 렌더링 결과가 비어 있습니다.")

    if include_generated_tab:
        final_image = compose_generated_tab(
            base_image=base_image,
            pdf_path=pdf_path,
            metadata_path=metadata_path,
            scale=scale,
            timing_path=timing_path,
            map_path=map_path,
            tab_output_dir=tab_output_dir,
            alt_output_dir=alt_output_dir,
            alt_output_stem=alt_output_stem,
        )
    else:
        final_image = base_image

    print("\n전체 악보 렌더링 완료!")
    print(f"이미지 크기: {final_image.width()} x {final_image.height()}")
    print(f"전체 마디: {len(positions)}")
    return final_image, positions


# ------------------------------------------------------------
# 13. 구간 미리보기
# ------------------------------------------------------------

def save_window_preview(image, positions, start_measure=1, count=4):
    if count < 1:
        raise ValueError("미리보기 마디 수는 1 이상이어야 합니다.")
    end_measure = start_measure + count - 1
    if start_measure not in positions or end_measure not in positions:
        raise ValueError(
            f"미리보기 범위 {start_measure}~{end_measure}의 좌표가 없습니다."
        )

    left = int(positions[start_measure]["left"])
    right = int(positions[end_measure]["right"])
    if right <= left:
        raise ValueError("미리보기 영역이 잘못되었습니다.")

    preview = image.copy(left, 0, right - left, image.height())
    if preview.isNull():
        raise RuntimeError("미리보기 이미지 생성 실패")

    out_dir = TEMP_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    output_path = out_dir / f"preview_{start_measure}_to_{end_measure}.png"
    if not preview.save(str(output_path), "PNG"):
        raise RuntimeError("미리보기 저장 실패")

    print("\n미리보기 생성 완료")
    print(f"마디: {start_measure}~{end_measure}")
    print(f"이미지 크기: {preview.width()} x {preview.height()}")
    print(f"저장 위치: {output_path}")


# ------------------------------------------------------------
# 14. 단독 실행
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=(
            "BassSync: 원본 PDF의 일반 악보와 벡터 데이터로 새로 생성한 TAB을 합성합니다."
        )
    )
    parser.add_argument("pdf", help="PDF 악보 경로")
    parser.add_argument("--scale", type=float, default=DEFAULT_SCALE)
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="기존 일반 악보 베이스 캐시를 무시하고 다시 렌더링",
    )
    parser.add_argument("--preview-start", type=int, default=1)
    parser.add_argument("--preview-count", type=int, default=4)
    parser.add_argument(
        "--output-image", type=Path, default=None,
        help="최종 합성 악보 이미지 저장 경로 (기본: cache/temp/full_score_strip.png)",
    )
    parser.add_argument("--timing", type=Path, default=TIMING_JSON_PATH,
                        help="TAB 타이밍 JSON 경로")
    parser.add_argument("--tab-map", type=Path, default=TAB_MAP_JSON_PATH,
                        help="TAB 마디 매핑 JSON 경로")
    parser.add_argument("--tab-output-dir", type=Path, default=TAB_OUTPUT_DIR,
                        help="새 TAB 렌더링 산출물 폴더")
    parser.add_argument(
        "--without-generated-tab",
        action="store_true",
        help="새 TAB 오버레이를 합성하지 않고 일반 악보 베이스만 출력",
    )
    args = parser.parse_args()

    if args.preview_start < 1 or args.preview_count < 1:
        parser.error("미리보기 시작 마디와 개수는 1 이상이어야 합니다.")

    pdf_path = Path(args.pdf).resolve()
    timing_path = args.timing.resolve()
    map_path = args.tab_map.resolve()
    tab_output_dir = args.tab_output_dir.resolve()

    global TEMP_DIR
    if args.output_image is not None:
        full_path = args.output_image.expanduser().resolve()
        TEMP_DIR = full_path.parent
    else:
        full_path = TEMP_DIR / "full_score_strip.png"
    full_path.parent.mkdir(parents=True, exist_ok=True)

    image, positions = render_full_score_strip(
        pdf_path,
        scale=args.scale,
        use_cache=not args.rebuild,
        timing_path=timing_path,
        map_path=map_path,
        tab_output_dir=tab_output_dir,
        include_generated_tab=not args.without_generated_tab,
        alt_output_dir=full_path.parent,
        alt_output_stem=full_path.stem,
    )

    if not image.save(str(full_path), "PNG"):
        raise RuntimeError("최종 전체 악보 이미지 저장 실패")
    print(f"\n최종 전체 이미지: {full_path}")

    save_window_preview(
        image,
        positions,
        start_measure=args.preview_start,
        count=args.preview_count,
    )

    print("\n마디 좌표 예시:")
    for measure_no in range(1, min(6, len(positions) + 1)):
        print(measure_no, positions[measure_no])


if __name__ == "__main__":
    raise SystemExit(main())