from __future__ import annotations

import sys
from collections import Counter, defaultdict
from pathlib import Path

import fitz  # PyMuPDF


def rgb_to_hex(color: tuple[float, ...] | None) -> str:
    if not color:
        return "None"
    if len(color) == 1:
        v = int(round(color[0] * 255))
        return f"#{v:02x}{v:02x}{v:02x}"
    if len(color) >= 3:
        r, g, b = (int(round(c * 255)) for c in color[:3])
        return f"#{r:02x}{g:02x}{b:02x}"
    return str(color)


def is_dark(color: tuple[float, ...] | None) -> bool:
    if not color:
        return False
    if len(color) == 1:
        return color[0] < 0.35
    if len(color) >= 3:
        return (color[0] + color[1] + color[2]) / 3.0 < 0.35
    return False


def diagnose_pdf(pdf_path: Path) -> None:
    doc = fitz.open(pdf_path)
    print(f"=== PDF 진단: {pdf_path.name} (총 {len(doc)}페이지) ===\n")

    font_chars: dict[str, Counter[str]] = defaultdict(Counter)
    font_sizes: dict[str, list[float]] = defaultdict(list)

    color_counts: Counter[str] = Counter()
    dark_shape_counts: Counter[str] = Counter()
    tiny_dot_sizes: Counter[tuple[float, float]] = Counter()
    curve_rest_sizes: Counter[tuple[float, float]] = Counter()

    for page_idx, page in enumerate(doc, start=1):
        # 1. 텍스트/폰트 글리프 분석
        raw = page.get_text("rawdict")
        for block in raw.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    font_name = span.get("font", "UNKNOWN")
                    size = round(float(span.get("size", 0.0)), 1)
                    font_sizes[font_name].append(size)
                    for ch in span.get("chars", []):
                        c = ch.get("c", "")
                        if c and not c.isspace():
                            font_chars[font_name][c] += 1

        # 2. 벡터 도형(drawings) 분석
        for d in page.get_drawings():
            stroke = d.get("color")
            fill = d.get("fill")
            color = fill if fill is not None else stroke
            color_counts[rgb_to_hex(color)] += 1

            if not is_dark(color):
                continue

            rect = d.get("rect")
            if not rect:
                continue
            w = round(rect.width, 1)
            h = round(rect.height, 1)
            ops = {item[0] for item in d.get("items", [])}
            has_curve = "c" in ops

            if w <= 3.5 and h <= 3.5 and (w >= 0.5 or h >= 0.5):
                dark_shape_counts["점(Dot) 후보 (<=3.5pt)"] += 1
                tiny_dot_sizes[(w, h)] += 1
            elif w <= 2.0 and h >= 8.0:
                dark_shape_counts["세로선(기둥/마디선) 후보"] += 1
            elif h <= 3.0 and w >= 8.0:
                dark_shape_counts["가로선(오선/빔) 후보"] += 1
            elif has_curve and 3.0 <= w <= 15.0 and 5.0 <= h <= 25.0:
                dark_shape_counts["곡선 기호(쉼표/음표머리/슬러) 후보"] += 1
                curve_rest_sizes[(round(w), round(h))] += 1
            else:
                dark_shape_counts["기타 어두운 벡터 도형"] += 1

    print("[1] 사용된 폰트 및 대표 문자 (악보 전용 폰트 여부 확인)")
    for font_name, counter in sorted(font_chars.items(), key=lambda x: -sum(x[1].values())):
        total = sum(counter.values())
        sizes = sorted(set(font_sizes[font_name]))
        top_chars = [
            f"{repr(ch)}(U+{ord(ch):04X}):{cnt}"
            for ch, cnt in counter.most_common(10)
        ]
        print(f"  - {font_name} | 총 {total}자 | 크기 {sizes[:5]}")
        print(f"    상위 문자: {', '.join(top_chars)}")

    print("\n[2] 벡터 도형 색상 분포 (상위 8개 — 워터마크 색상 확인)")
    for hex_color, cnt in color_counts.most_common(8):
        print(f"  - {hex_color}: {cnt}개")

    print("\n[3] 어두운 색 벡터 도형 유형별 개수")
    for label, cnt in dark_shape_counts.most_common():
        print(f"  - {label}: {cnt}개")

    if tiny_dot_sizes:
        print("\n[4] 점(Dot) 후보 크기 분포 (가로x세로 pt, 상위 6개)")
        for (w, h), cnt in tiny_dot_sizes.most_common(6):
            print(f"  - {w} x {h} pt: {cnt}개")

    if curve_rest_sizes:
        print("\n[5] 곡선 기호(쉼표 등) 후보 크기 분포 (가로x세로 pt, 상위 8개)")
        for (w, h), cnt in curve_rest_sizes.most_common(8):
            print(f"  - {w} x {h} pt: {cnt}개")


if __name__ == "__main__":
    default_pdf = Path(r"scores\Suiheisen(수평선) - 악보바다.pdf")
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else default_pdf
    if not target.is_file():
        print(f"파일을 찾을 수 없습니다: {target}")
        sys.exit(1)
    diagnose_pdf(target)