import re
import pymupdf
from pathlib import Path


def extract_pdf_text(pdf_path):
    """
    PDF 파일을 읽고 모든 페이지의 텍스트를 추출한다.

    Args:
        pdf_path: PDF 파일 경로

    Returns:
        PDF에서 추출한 전체 텍스트
    """

    pdf_path = Path(pdf_path)

    # 파일 존재 여부 확인
    if not pdf_path.exists():
        raise FileNotFoundError(
            f"PDF 파일을 찾을 수 없습니다: {pdf_path}"
        )

    # PDF 열기
    with pymupdf.open(pdf_path) as document:

        extracted_pages = []

        # 페이지별 텍스트 추출
        for page_number, page in enumerate(document, start=1):

            text = page.get_text("text")

            extracted_pages.append(
                f"\n===== PAGE {page_number} =====\n{text}"
            )

    return "\n".join(extracted_pages)


def render_pdf_page(pdf_path, page_number, output_path, scale=2.0):

    pdf_path = Path(pdf_path)
    output_path = Path(output_path)

    if not pdf_path.exists():
        raise FileNotFoundError(
            f"PDF 파일을 찾을 수 없습니다: {pdf_path}"
        )

    with pymupdf.open(pdf_path) as document:

        if not 1 <= page_number <= len(document):
            raise ValueError("올바르지 않은 페이지 번호입니다.")

        page = document[page_number - 1]

        matrix = pymupdf.Matrix(scale, scale)

        pixmap = page.get_pixmap(
            matrix=matrix,
            alpha=False
        )

        output_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        pixmap.save(output_path)

    return output_path

def extract_bpm(pdf_path):

    # PDF 전체 텍스트 추출
    text = extract_pdf_text(pdf_path)

    # 텍스트를 줄 단위로 확인
    for line in text.splitlines():

        # 4분음표 기호와 = 숫자 패턴 검색
        match = re.search(
            r"(?:q|♩).*?=\s*(\d+(?:\.\d+)?)",
            line
        )

        if match:
            bpm = float(match.group(1))

            if bpm <= 0:
                raise ValueError("올바르지 않은 BPM입니다.")

            return bpm

    raise ValueError("악보에서 BPM을 찾을 수 없습니다.")


def render_pdf_region(pdf_path, page_number, clip_rect, scale=2.0):

    pdf_path = Path(pdf_path)

    if not pdf_path.exists():
        raise FileNotFoundError(
            f"PDF 파일을 찾을 수 없습니다: {pdf_path}"
        )

    with pymupdf.open(pdf_path) as document:

        if not 1 <= page_number <= len(document):
            raise ValueError("올바르지 않은 페이지 번호입니다.")

        page = document[page_number - 1]

        # 추출할 영역 지정
        clip = pymupdf.Rect(clip_rect)

        # PDF 페이지 범위 안으로 제한
        clip = clip & page.rect

        if clip.is_empty:
            raise ValueError("잘라낼 영역이 올바르지 않습니다.")

        # 지정한 영역만 이미지로 렌더링
        pixmap = page.get_pixmap(
            matrix=pymupdf.Matrix(scale, scale),
            clip=clip,
            alpha=False
        )

        # PNG 바이트 데이터 반환
        return pixmap.tobytes("png")

def extract_score_metadata(pdf_path):

    pdf_path = Path(pdf_path)

    # PDF 텍스트 추출
    text = extract_pdf_text(pdf_path)

    # 가수 이름 추출
    artist_match = re.search(
        r"(?m)^\s*(.+?)\s*노래\s*$",
        text
    )

    if not artist_match:
        raise ValueError("악보에서 가수 정보를 찾을 수 없습니다.")

    artist = artist_match.group(1).strip()

    # 파일 이름에서 곡 제목 추출
    # 예: Hikoutei(비행정) - 악보바다.pdf
    title = pdf_path.stem.split(" - ")[0].strip()

    # 괄호 안의 번역명 제거
    title = re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()

    if not title:
        raise ValueError("곡 제목을 찾을 수 없습니다.")

    return {
        "artist": artist,
        "title": title
    }