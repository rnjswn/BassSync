
import fitz
import json
import os
from collections import Counter

# ==========================================
# 설정
# ==========================================

PDF_PATH = r"D:\Bass\scores\Hikoutei(비행정) - 악보바다.pdf"
OUTPUT_PATH = r"D:\Bass\pdf_analysis_report.json"

# 콘솔에 출력할 최대 객체 수
MAX_TEXT_PRINT = 30
MAX_DRAWING_PRINT = 20

# JSON에 저장할 벡터 명령 샘플 수
MAX_VECTOR_SAMPLES = 20


# ==========================================
# 공통 함수
# ==========================================

def rect_to_dict(rect):
    return {
        "x0": round(rect.x0, 2),
        "y0": round(rect.y0, 2),
        "x1": round(rect.x1, 2),
        "y1": round(rect.y1, 2),
        "width": round(rect.width, 2),
        "height": round(rect.height, 2)
    }


def analyze_text(page):
    """PDF 내부의 텍스트 객체 분석"""

    data = page.get_text("dict")

    text_objects = []
    full_text = []

    for block in data["blocks"]:
        if block["type"] != 0:
            continue

        for line in block["lines"]:
            for span in line["spans"]:
                content = span["text"]

                if not content.strip():
                    continue

                full_text.append(content)

                text_objects.append({
                    "text": content,
                    "font": span["font"],
                    "font_size": round(span["size"], 2),
                    "color": span["color"],
                    "bbox": rect_to_dict(
                        fitz.Rect(span["bbox"])
                    )
                })

    return {
        "count": len(text_objects),
        "objects": text_objects,
        "full_text": "\n".join(full_text)
    }


def analyze_drawings(page):
    """PDF 내부의 벡터 그래픽 분석"""

    drawings = page.get_drawings()

    item_types = Counter()
    drawing_objects = []
    vector_samples = []

    for index, drawing in enumerate(drawings):

        items = drawing["items"]
        current_types = Counter()

        for item in items:
            if not item:
                continue

            command = item[0]

            item_types[command] += 1
            current_types[command] += 1

            # 벡터 명령의 좌표 일부 저장
            if len(vector_samples) < MAX_VECTOR_SAMPLES:
                vector_samples.append({
                    "drawing_index": index,
                    "command": command,
                    "coordinates": [
                        str(value)
                        for value in item[1:]
                    ]
                })

        drawing_objects.append({
            "index": index,
            "rect": rect_to_dict(drawing["rect"]),
            "item_count": len(items),
            "item_types": dict(current_types),
            "fill": drawing.get("fill"),
            "color": drawing.get("color"),
            "width": drawing.get("width"),
            "type": drawing.get("type")
        })

    return {
        "drawing_count": len(drawings),
        "item_type_counts": dict(item_types),
        "objects": drawing_objects,
        "vector_samples": vector_samples
    }


def analyze_images(page, doc):
    """PDF에 삽입된 이미지 분석"""

    image_list = page.get_images(full=True)
    images = []

    for image in image_list:

        xref = image[0]

        try:
            image_data = doc.extract_image(xref)
            extension = image_data.get("ext")
        except Exception:
            extension = None

        rects = page.get_image_rects(xref)

        images.append({
            "xref": xref,
            "width": image[2],
            "height": image[3],
            "bits_per_component": image[4],
            "colorspace": image[5],
            "extension": extension,
            "rectangles": [
                rect_to_dict(rect)
                for rect in rects
            ]
        })

    return {
        "image_count": len(images),
        "images": images
    }


def find_music_text(text):
    """악보 관련 텍스트 후보 검색"""

    keywords = [
        "BPM",
        "King Gnu",
        "Hikoutei",
        "F#m",
        "F#m7",
        "DM7",
        "Bm7",
        "C#m7"
    ]

    candidates = []

    for line_number, line in enumerate(text.splitlines(), start=1):

        stripped = line.strip()

        if not stripped:
            continue

        if any(
            keyword.lower() in stripped.lower()
            for keyword in keywords
        ):
            candidates.append({
                "line": line_number,
                "text": stripped
            })

        elif stripped.isdigit() and len(stripped) <= 3:
            candidates.append({
                "line": line_number,
                "text": stripped,
                "possible_tab_number": True
            })

    return candidates


# ==========================================
# 페이지 분석
# ==========================================

def analyze_page(page, page_number, doc):

    print("\n" + "=" * 60)
    print(f"페이지 {page_number} 분석")
    print("=" * 60)

    text_result = analyze_text(page)
    drawing_result = analyze_drawings(page)
    image_result = analyze_images(page, doc)

    page_result = {
        "page_number": page_number,

        "page_size": {
            "width": round(page.rect.width, 2),
            "height": round(page.rect.height, 2)
        },

        "rotation": page.rotation,

        "text": {
            "count": text_result["count"],
            "objects": text_result["objects"],
            "full_text": text_result["full_text"],
            "music_candidates": find_music_text(
                text_result["full_text"]
            )
        },

        "drawings": drawing_result,
        "images": image_result
    }

    # 콘솔 출력
    print(f"페이지 크기: {page.rect.width:.2f} x "
          f"{page.rect.height:.2f} pt")

    print(f"텍스트 객체: {text_result['count']}개")

    print(f"벡터 그래픽 객체: "
          f"{drawing_result['drawing_count']}개")

    print(f"벡터 명령 종류별 개수: "
          f"{drawing_result['item_type_counts']}")

    print(f"이미지 객체: {image_result['image_count']}개")

    print("\n[악보 관련 텍스트 후보]")

    for item in page_result["text"]["music_candidates"][:MAX_TEXT_PRINT]:
        print(f"  {item}")

    print("\n[텍스트 객체 예시]")

    for item in text_result["objects"][:MAX_TEXT_PRINT]:
        print(
            f"  텍스트: {item['text']!r} | "
            f"폰트: {item['font']} | "
            f"크기: {item['font_size']} | "
            f"좌표: {item['bbox']}"
        )

    print("\n[벡터 그래픽 객체 예시]")

    for item in drawing_result["objects"][:MAX_DRAWING_PRINT]:
        print(
            f"  객체 {item['index']} | "
            f"요소 {item['item_count']}개 | "
            f"종류: {item['item_types']} | "
            f"좌표: {item['rect']}"
        )

    print("\n[이미지 정보]")

    for item in image_result["images"]:
        print(
            f"  XREF: {item['xref']} | "
            f"크기: {item['width']}x{item['height']} | "
            f"형식: {item['extension']} | "
            f"위치: {item['rectangles']}"
        )

    return page_result


# ==========================================
# 전체 PDF 분석
# ==========================================

def main():

    if not os.path.exists(PDF_PATH):
        print(f"PDF 파일을 찾을 수 없습니다: {PDF_PATH}")
        return

    print("BassSync PDF 분석 시작")

    try:
        doc = fitz.open(PDF_PATH)

        print(f"파일: {os.path.basename(PDF_PATH)}")
        print(f"전체 페이지: {len(doc)}")

        results = {
            "file": os.path.basename(PDF_PATH),
            "page_count": len(doc),
            "pages": []
        }

        for index, page in enumerate(doc):

            result = analyze_page(
                page,
                index + 1,
                doc
            )

            results["pages"].append(result)

        doc.close()

        # JSON 저장
        with open(
            OUTPUT_PATH,
            "w",
            encoding="utf-8"
        ) as file:

            json.dump(
                results,
                file,
                ensure_ascii=False,
                indent=2
            )

        print("\n" + "=" * 60)
        print("PDF 분석 완료")
        print("=" * 60)

        print(f"분석 결과: {OUTPUT_PATH}")

    except Exception as error:

        print("\n분석 중 오류 발생")
        print(f"오류 종류: {type(error).__name__}")
        print(f"오류 내용: {error}")


if __name__ == "__main__":
    main()
