
import argparse
import hashlib
import sqlite3
import statistics
import pymupdf

from paths import DB_PATH
from pathlib import Path
# ==========================================
# 기본 설정
# ==========================================

# 이 파일은 score_analysis/ 안에 있으므로 상위 폴더를 프로젝트 루트로 사용한다.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DETECTOR_VERSION = "0.1-vector"


class LayoutDetectionError(Exception):
    pass


# ==========================================
# PDF 파일 식별
# ==========================================

def sha256_file(pdf_path):
    """
    PDF 파일의 고유 해시값을 계산한다.
    """

    digest = hashlib.sha256()

    with open(pdf_path, "rb") as file:

        for chunk in iter(
            lambda: file.read(1024 * 1024), b""
        ):
            digest.update(chunk)

    return digest.hexdigest()


# ==========================================
# PDF 벡터 데이터 추출
# ==========================================

def extract_vector_lines(page):
    """
    PDF 내부 벡터 도형에서 수평선과 수직선을 추출한다.
    """

    horizontal = []
    vertical = []

    for drawing in page.get_drawings():

        for item in drawing["items"]:

            if item[0] != "l":
                continue

            p1, p2 = item[1], item[2]

            dx = abs(p2.x - p1.x)
            dy = abs(p2.y - p1.y)

            # 긴 수평선: 오선 및 TAB 후보
            if dy <= 0.6 and dx >= 250:

                horizontal.append((
                    round((p1.y + p2.y) / 2, 2),
                    min(p1.x, p2.x),
                    max(p1.x, p2.x)
                ))

            # 수직선: 마디 경계 후보
            elif dx <= 0.6 and dy >= 10:

                vertical.append((
                    round((p1.x + p2.x) / 2, 2),
                    min(p1.y, p2.y),
                    max(p1.y, p2.y)
                ))

    return horizontal, vertical


# ==========================================
# 오선 검출
# ==========================================

def group_horizontal_lines(horizontal):
    """
    동일한 높이에 있는 수평선을 하나로 묶는다.
    """

    rows = sorted(horizontal, key=lambda row: row[0])

    groups = []

    for y, x0, x1 in rows:

        if (
            not groups
            or abs(y - groups[-1][-1][0]) > 0.8
        ):
            groups.append([(y, x0, x1)])

        else:
            groups[-1].append((y, x0, x1))

    grouped = []

    for group in groups:

        grouped.append({
            "y": statistics.mean(
                row[0] for row in group
            ),
            "x0": statistics.mean(
                row[1] for row in group
            ),
            "x1": statistics.mean(
                row[2] for row in group
            )
        })

    return grouped


def find_five_line_staffs(grouped_lines):
    """
    일정한 간격으로 배치된 5개의 수평선을 찾아
    오선 후보를 검출한다.
    """

    staffs = []

    for start in range(len(grouped_lines) - 4):

        group = grouped_lines[start:start + 5]

        ys = [line["y"] for line in group]

        gaps = [
            ys[i + 1] - ys[i]
            for i in range(4)
        ]

        # 오선 간격 검사
        if not all(3.5 <= gap <= 4.8 for gap in gaps):
            continue

        x0_values = [line["x0"] for line in group]
        x1_values = [line["x1"] for line in group]

        if max(x0_values) - min(x0_values) > 1.0:
            continue

        if max(x1_values) - min(x1_values) > 1.0:
            continue

        staff = {
            "top": ys[0],
            "bottom": ys[-1],
            "ys": ys,
            "x0": statistics.mean(x0_values),
            "x1": statistics.mean(x1_values)
        }

        # 동일한 오선 중복 검출 방지
        if (
            staffs
            and abs(staff["top"] - staffs[-1]["top"]) < 1.0
        ):
            continue

        staffs.append(staff)

    return staffs


# ==========================================
# 인쇄된 마디 번호 추출
# ==========================================

def find_measure_labels(page):
    """
    페이지 왼쪽에 인쇄된 마디 번호를 찾는다.
    """

    labels = []

    for word in page.get_text("words"):

        x0, y0, x1, y1, text = word[:5]

        text = text.strip()

        if not text.isdigit() or len(text) > 3:
            continue

        if x0 > 55 or y0 <= 0:
            continue

        labels.append({
            "measure_no": int(text),
            "y": float(y0)
        })

    return sorted(labels, key=lambda item: item["y"])


# ==========================================
# 페이지별 악보 줄 검출
# ==========================================

def detect_systems_on_page(page, page_no):

    horizontal, vertical = extract_vector_lines(page)

    grouped_lines = group_horizontal_lines(horizontal)

    staffs = find_five_line_staffs(grouped_lines)

    labels = find_measure_labels(page)

    detected = []
    used_staff_tops = set()

    # 마디 번호와 해당 오선을 연결한다.
    for label in labels:

        candidates = [
            staff
            for staff in staffs
            if 7 <= staff["top"] - label["y"] <= 25
        ]

        if not candidates:
            continue

        staff = min(
            candidates,
            key=lambda item: abs(
                (item["top"] - label["y"]) - 14
            )
        )

        key = round(staff["top"], 1)

        if key in used_staff_tops:
            continue

        used_staff_tops.add(key)

        detected.append({
            "page_no": page_no,
            "start_measure": label["measure_no"],
            "staff": staff,
            "horizontal": horizontal,
            "vertical": vertical,
            "page_width": float(page.rect.width),
            "page_height": float(page.rect.height)
        })

    detected.sort(
        key=lambda item: item["staff"]["top"]
    )

    # 첫 페이지 첫 줄은 마디 번호 1이 생략될 수 있다.
    if detected:

        first_top = detected[0]["staff"]["top"]

        earlier_staffs = [
            staff
            for staff in staffs
            if staff["top"] < first_top - 50
        ]

        if earlier_staffs:

            first_staff = min(
                earlier_staffs,
                key=lambda item: item["top"]
            )

            detected.insert(0, {
                "page_no": page_no,
                "start_measure": None,
                "staff": first_staff,
                "horizontal": horizontal,
                "vertical": vertical,
                "page_width": float(page.rect.width),
                "page_height": float(page.rect.height)
            })

    elif staffs:

        first_staff = min(
            staffs,
            key=lambda item: item["top"]
        )

        detected.append({
            "page_no": page_no,
            "start_measure": None,
            "staff": first_staff,
            "horizontal": horizontal,
            "vertical": vertical,
            "page_width": float(page.rect.width),
            "page_height": float(page.rect.height)
        })

    return detected


# ==========================================
# 마디 경계 후보 계산
# ==========================================

def cluster_x_positions(values, tolerance=18.0):
    """
    가까운 x 좌표를 하나의 경계 후보로 병합한다.
    """

    values = sorted(
        set(round(value, 1) for value in values)
    )

    clusters = []

    for value in values:

        if (
            not clusters
            or value - clusters[-1][-1] > tolerance
        ):
            clusters.append([value])

        else:
            clusters[-1].append(value)

    return [
        statistics.mean(cluster)
        for cluster in clusters
    ]


def find_vertical_boundary_candidates(system):

    staff = system["staff"]

    candidates = []

    for x, y0, y1 in system["vertical"]:

        if not (
            staff["x0"] - 2
            <= x
            <= staff["x1"] + 2
        ):
            continue

        # 오선 5개를 관통하는 수직선만 선택
        if (
            y0 <= staff["top"] + 0.5
            and y1 >= staff["bottom"] - 0.5
        ):
            candidates.append(x)

    return cluster_x_positions(candidates)


# ==========================================
# 마디 경계 조합 선택
# ==========================================

def choose_measure_boundaries(
    x0,
    x1,
    candidates,
    measure_count
):
    """
    검출된 경계 후보 중 예상 마디 수에 맞는
    좌표 조합을 선택한다.

    구간 폭이 지나치게 불균형해지지 않도록
    동적 계획법으로 조합을 선택한다.
    """

    internal = sorted(
        x
        for x in candidates
        if x0 + 8 < x < x1 - 8
    )

    points = [x0] + internal + [x1]

    target_width = (x1 - x0) / measure_count

    states = {
        (0, 0): (0.0, [x0])
    }

    for segment_index in range(measure_count):

        next_states = {}

        for (
            current_index, _
        ), (current_cost, path) in states.items():

            max_index = (
                len(points)
                - (measure_count - segment_index)
            )

            for next_index in range(
                current_index + 1,
                max_index + 1
            ):

                if segment_index == measure_count - 1:

                    if next_index != len(points) - 1:
                        continue

                elif next_index == len(points) - 1:
                    continue

                width = (
                    points[next_index]
                    - points[current_index]
                )

                ratio = width / target_width

                # 지나치게 좁거나 넓은 마디 제외
                if not 0.35 <= ratio <= 2.0:
                    continue

                cost = (
                    current_cost
                    + (ratio - 1.0) ** 2
                )

                key = (
                    next_index,
                    segment_index + 1
                )

                value = (
                    cost,
                    path + [points[next_index]]
                )

                if (
                    key not in next_states
                    or cost < next_states[key][0]
                ):
                    next_states[key] = value

        states = next_states

    result = states.get(
        (len(points) - 1, measure_count)
    )

    if result is None:
        raise LayoutDetectionError(
            f"{measure_count}개 마디를 구분하지 못했습니다."
        )

    cost, boundaries = result

    confidence = max(
        0.0,
        1.0 - cost / measure_count
    )

    return boundaries, confidence


# ==========================================
# 악보 줄 전체 영역 계산
# ==========================================

def detect_system_bounds(system, next_system_top):

    staff = system["staff"]

    lower_y = staff["bottom"]

    for y, line_x0, line_x1 in system["horizontal"]:

        if (
            staff["bottom"] + 10
            < y
            < next_system_top - 5
        ):

            if line_x1 - line_x0 >= 250:
                lower_y = max(lower_y, y)

    return (
        max(0.0, staff["top"] - 5.0),
        min(
            system["page_height"],
            lower_y + 5.0
        )
    )


# ==========================================
# PDF 전체 레이아웃 분석
# ==========================================

def detect_pdf_layout(pdf_path):

    systems = []

    with pymupdf.open(pdf_path) as document:

        for page_index, page in enumerate(document):

            systems.extend(
                detect_systems_on_page(
                    page,
                    page_index + 1
                )
            )

        if not systems:
            raise LayoutDetectionError(
                "악보 시스템을 찾지 못했습니다."
            )

        systems.sort(
            key=lambda item: (
                item["page_no"],
                item["staff"]["top"]
            )
        )

        # 첫 번째 마디 번호가 없는 경우 1로 설정
        if systems[0]["start_measure"] is None:
            systems[0]["start_measure"] = 1

        for index, system in enumerate(systems):

            # 다음 악보 줄의 시작 번호로 현재 마디 수 계산
            if index + 1 < len(systems):

                next_measure = (
                    systems[index + 1]["start_measure"]
                )

                if next_measure is None:
                    raise LayoutDetectionError(
                        "다음 악보 줄의 마디 번호를 찾지 못했습니다."
                    )

                measure_count = (
                    next_measure - system["start_measure"]
                )

            else:

                raw = find_vertical_boundary_candidates(system)

                measure_count = max(1, len(raw) - 1)

            if not 1 <= measure_count <= 12:
                raise LayoutDetectionError(
                    f"비정상적인 마디 수: {measure_count}"
                )

            system["measure_count"] = measure_count

            candidates = find_vertical_boundary_candidates(
                system
            )

            boundaries, confidence = choose_measure_boundaries(
                system["staff"]["x0"],
                system["staff"]["x1"],
                candidates,
                measure_count
            )

            # 같은 페이지의 다음 악보 줄 위치
            if (
                index + 1 < len(systems)
                and systems[index + 1]["page_no"] == system["page_no"]
            ):
                next_top = systems[index + 1]["staff"]["top"]

            else:
                next_top = system["page_height"]

            y0, y1 = detect_system_bounds(
                system,
                next_top
            )

            system["system_no"] = sum(
                1
                for previous in systems[:index]
                if previous["page_no"] == system["page_no"]
            ) + 1

            system["x0"] = system["staff"]["x0"]
            system["x1"] = system["staff"]["x1"]
            system["y0"] = y0
            system["y1"] = y1
            system["confidence"] = confidence
            system["boundaries"] = boundaries

            # 개별 마디 좌표 생성
            system["measures"] = []

            for offset in range(measure_count):

                system["measures"].append({

                    "measure_no": (
                        system["start_measure"] + offset
                    ),

                    "x0": boundaries[offset],
                    "y0": y0,

                    "x1": boundaries[offset + 1],
                    "y1": y1
                })

        return systems, len(document)


# ==========================================
# SQLite 테이블 생성
# ==========================================

def initialize_layout_tables(connection):

    connection.execute(
        "PRAGMA foreign_keys = ON"
    )

    # PDF 파일 단위 정보
    connection.execute("""
        CREATE TABLE IF NOT EXISTS score_layouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            score_hash TEXT NOT NULL UNIQUE,
            pdf_path TEXT NOT NULL,
            page_count INTEGER NOT NULL,
            detector_version TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # 페이지별 정보
    connection.execute("""
        CREATE TABLE IF NOT EXISTS score_pages (
            layout_id INTEGER NOT NULL,
            page_no INTEGER NOT NULL,
            page_width REAL NOT NULL,
            page_height REAL NOT NULL,

            PRIMARY KEY (layout_id, page_no),

            FOREIGN KEY (layout_id)
                REFERENCES score_layouts(id)
                ON DELETE CASCADE
        )
    """)

    # 악보 줄별 정보
    connection.execute("""
        CREATE TABLE IF NOT EXISTS score_systems (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            layout_id INTEGER NOT NULL,
            page_no INTEGER NOT NULL,
            system_no INTEGER NOT NULL,
            start_measure INTEGER NOT NULL,
            measure_count INTEGER NOT NULL,
            x0 REAL NOT NULL,
            y0 REAL NOT NULL,
            x1 REAL NOT NULL,
            y1 REAL NOT NULL,
            confidence REAL NOT NULL,

            UNIQUE (layout_id, page_no, system_no),

            FOREIGN KEY (layout_id)
                REFERENCES score_layouts(id)
                ON DELETE CASCADE
        )
    """)

    # 개별 마디별 좌표
    connection.execute("""
        CREATE TABLE IF NOT EXISTS score_measures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            layout_id INTEGER NOT NULL,
            page_no INTEGER NOT NULL,
            system_no INTEGER NOT NULL,
            measure_no INTEGER NOT NULL,
            x0 REAL NOT NULL,
            y0 REAL NOT NULL,
            x1 REAL NOT NULL,
            y1 REAL NOT NULL,

            UNIQUE (layout_id, measure_no),

            FOREIGN KEY (layout_id)
                REFERENCES score_layouts(id)
                ON DELETE CASCADE
        )
    """)


# ==========================================
# 분석 결과 DB 저장
# ==========================================

def save_layout_to_database(
    pdf_path,
    score_hash,
    page_count,
    systems
):

    with sqlite3.connect(DB_PATH) as connection:

        initialize_layout_tables(connection)

        existing = connection.execute(
            """
            SELECT id
            FROM score_layouts
            WHERE score_hash = ?
            """,
            (score_hash,)
        ).fetchone()

        if existing:

            layout_id = existing[0]

            # 기존 좌표 삭제 후 재등록
            for table in (
                "score_pages",
                "score_systems",
                "score_measures"
            ):
                connection.execute(
                    f"DELETE FROM {table} WHERE layout_id = ?",
                    (layout_id,)
                )

            connection.execute("""
                UPDATE score_layouts
                SET pdf_path = ?,
                    page_count = ?,
                    detector_version = ?,
                    created_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (
                str(pdf_path),
                page_count,
                DETECTOR_VERSION,
                layout_id
            ))

        else:

            cursor = connection.execute("""
                INSERT INTO score_layouts (
                    score_hash,
                    pdf_path,
                    page_count,
                    detector_version
                )
                VALUES (?, ?, ?, ?)
            """, (
                score_hash,
                str(pdf_path),
                page_count,
                DETECTOR_VERSION
            ))

            layout_id = cursor.lastrowid

        # 페이지 크기 저장
        with pymupdf.open(pdf_path) as document:

            for page_no, page in enumerate(
                document,
                start=1
            ):

                connection.execute("""
                    INSERT INTO score_pages (
                        layout_id,
                        page_no,
                        page_width,
                        page_height
                    )
                    VALUES (?, ?, ?, ?)
                """, (
                    layout_id,
                    page_no,
                    float(page.rect.width),
                    float(page.rect.height)
                ))

        # 악보 줄과 개별 마디 저장
        for system in systems:

            connection.execute("""
                INSERT INTO score_systems (
                    layout_id,
                    page_no,
                    system_no,
                    start_measure,
                    measure_count,
                    x0, y0, x1, y1,
                    confidence
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                layout_id,
                system["page_no"],
                system["system_no"],
                system["start_measure"],
                system["measure_count"],
                system["x0"],
                system["y0"],
                system["x1"],
                system["y1"],
                system["confidence"]
            ))

            for measure in system["measures"]:

                connection.execute("""
                    INSERT INTO score_measures (
                        layout_id,
                        page_no,
                        system_no,
                        measure_no,
                        x0, y0, x1, y1
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    layout_id,
                    system["page_no"],
                    system["system_no"],
                    measure["measure_no"],
                    measure["x0"],
                    measure["y0"],
                    measure["x1"],
                    measure["y1"]
                ))

        return layout_id


# ==========================================
# 프로그램 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser(
        description="PDF 악보의 마디 좌표 자동 검출"
    )

    parser.add_argument(
        "pdf",
        help="분석할 PDF 파일 경로"
    )

    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="기존 분석 결과를 무시하고 다시 분석"
    )

    args = parser.parse_args()

    pdf_path = Path(args.pdf).expanduser().resolve()

    if not pdf_path.exists():
        raise FileNotFoundError(
            f"PDF 파일을 찾을 수 없습니다: {pdf_path}"
        )

    # PDF 고유 해시 생성
    score_hash = sha256_file(pdf_path)

    # 이미 분석한 PDF인지 확인
    if not args.rebuild:

        with sqlite3.connect(DB_PATH) as connection:

            initialize_layout_tables(connection)

            cached = connection.execute("""
                SELECT id
                FROM score_layouts
                WHERE score_hash = ?
            """, (score_hash,)).fetchone()

        if cached:

            print(
                f"이미 분석된 악보입니다. "
                f"layout_id={cached[0]}"
            )

            print(
                "다시 분석하려면 --rebuild 옵션을 사용하세요."
            )

            return

    # PDF 전체 분석
    systems, page_count = detect_pdf_layout(pdf_path)

    # DB 저장
    layout_id = save_layout_to_database(
        pdf_path,
        score_hash,
        page_count,
        systems
    )

    total_measures = sum(
        system["measure_count"]
        for system in systems
    )

    print("\n악보 레이아웃 저장 완료")
    print(f"PDF: {pdf_path.name}")
    print(f"페이지 수: {page_count}")
    print(f"악보 줄 수: {len(systems)}")
    print(f"저장한 마디 수: {total_measures}")
    print(f"DB: {DB_PATH}")
    print(f"layout_id: {layout_id}")

    print("\n페이지별 검출 결과")

    for system in systems:

        end_measure = (
            system["start_measure"]
            + system["measure_count"] - 1
        )

        print(
            f"페이지 {system['page_no']} / "
            f"줄 {system['system_no']} / "
            f"{system['start_measure']}~"
            f"{end_measure}마디 / "
            f"검출 점수={system['confidence']:.2f}"
        )


if __name__ == "__main__":
    main()
