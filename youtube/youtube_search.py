
import os
import sys
import json
import subprocess

from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from .music_database import (
    initialize_database,
    save_search_result
)


# ============================================================
# 기본 설정
# ============================================================

# 프로젝트 최상위 폴더 (D:\Bass)
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# YouTube Data API 주소
API_URL = "https://www.googleapis.com/youtube/v3/search"

# Windows 환경변수에서 API 키 가져오기
API_KEY = os.getenv("YOUTUBE_API_KEY")


# ============================================================
# 1. YouTube 영상 검색
# ============================================================

def search_videos(query, max_results=10):
    """
    YouTube에서 영상을 검색한다.
    """

    if not API_KEY:
        raise RuntimeError(
            "YouTube API 키가 설정되지 않았습니다."
        )

    params = {
        "part": "snippet",
        "key": API_KEY,
        "q": query,
        "type": "video",
        "maxResults": max_results,
        "videoEmbeddable": "true"
    }

    url = f"{API_URL}?{urlencode(params)}"

    request = Request(url)

    try:
        with urlopen(request, timeout=15) as response:
            data = json.loads(
                response.read().decode("utf-8")
            )

    except HTTPError as error:
        print("YouTube API HTTP 오류:", error.code)
        print(error.read().decode("utf-8"))
        return []

    except URLError as error:
        print("네트워크 오류:", error.reason)
        return []

    return data.get("items", [])


# ============================================================
# 2. 검색 결과 선택
# ============================================================

def select_video(results):
    """
    검색 결과를 출력하고 사용자가 영상을 선택한다.
    """

    if not results:
        print("검색 결과가 없습니다.")
        return None

    for index, item in enumerate(results, start=1):

        snippet = item["snippet"]

        print(f"\n[{index}] {snippet['title']}")
        print(f"채널: {snippet['channelTitle']}")

    try:
        choice = int(
            input("\n재생할 영상 번호를 선택하세요: ")
        )

    except ValueError:
        print("숫자를 입력해 주세요.")
        return None

    if not 1 <= choice <= len(results):
        print("올바르지 않은 번호입니다.")
        return None

    return results[choice - 1]


# ============================================================
# 3. 선택한 영상 데이터베이스 저장
# ============================================================

def save_selected_video(search_query, selected_item):
    """
    선택한 YouTube 영상을 데이터베이스에 저장한다.
    """

    video_id = save_search_result(
        search_query,
        selected_item
    )

    snippet = selected_item["snippet"]

    print("\n선택한 음원 DB 저장 완료!")
    print(f"제목: {snippet['title']}")
    print(f"채널: {snippet['channelTitle']}")
    print(f"Video ID: {video_id}")

    return video_id


# ============================================================
# 4. YouTube 플레이어 실행
# ============================================================

def play_video(video_id):
    """
    선택한 Video ID를 YouTube 플레이어에 전달한다.
    """

    player_path = (
        Path(__file__).resolve().parent
        / "youtube_player.py"
    )

    if not player_path.exists():
        raise FileNotFoundError(
            f"YouTube 플레이어를 찾을 수 없습니다: {player_path}"
        )

    subprocess.Popen(
        [
            sys.executable,
            "-m",
            "youtube.youtube_player",
            video_id
        ],
        cwd=PROJECT_ROOT
    )


# ============================================================
# 5. 프로그램 실행
# ============================================================

def main():

    # 데이터베이스 초기화
    initialize_database()

    # 검색어 입력
    keyword = input("검색할 노래: ").strip()

    if not keyword:
        print("검색어를 입력해 주세요.")
        return

    # YouTube 검색
    results = search_videos(keyword)

    if not results:
        return

    # 검색 결과 선택
    selected_item = select_video(results)

    if selected_item is None:
        return

    # 선택 결과 자동 저장
    video_id = save_selected_video(
        keyword,
        selected_item
    )

    # 플레이어 실행
    play_video(video_id)


if __name__ == "__main__":
    main()
