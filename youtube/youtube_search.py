from __future__ import annotations

import html
import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .music_database import initialize_database, save_search_result

API_URL = "https://www.googleapis.com/youtube/v3/search"


def _search_with_data_api(query: str, max_results: int, api_key: str) -> list[dict[str, Any]]:
    params = {
        "part": "snippet",
        "key": api_key,
        "q": query,
        "type": "video",
        "maxResults": max_results,
        "videoEmbeddable": "true",
    }
    url = f"{API_URL}?{urlencode(params)}"

    try:
        with urlopen(Request(url), timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        print(f"YouTube API HTTP 오류 ({error.code}): {error.read().decode('utf-8', errors='replace')}")
        return []
    except URLError as error:
        print(f"네트워크 오류: {error.reason}")
        return []

    items = data.get("items", [])
    for item in items:
        snippet = item.get("snippet")
        if isinstance(snippet, dict):
            if "title" in snippet:
                snippet["title"] = html.unescape(str(snippet["title"]))
            if "channelTitle" in snippet:
                snippet["channelTitle"] = html.unescape(str(snippet["channelTitle"]))
    return items


def _search_with_yt_dlp(query: str, max_results: int) -> list[dict[str, Any]]:
    """YOUTUBE_API_KEY가 없을 때 yt-dlp로 YouTube 영상을 검색합니다."""
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError(
            "YOUTUBE_API_KEY가 설정되어 있지 않고 yt-dlp도 설치되어 있지 않습니다. "
            "'pip install yt-dlp'로 설치하거나 YOUTUBE_API_KEY를 설정하세요."
        ) from exc

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch{max_results}:{query}", download=False)

    results: list[dict[str, Any]] = []
    for entry in (info or {}).get("entries") or []:
        if not isinstance(entry, dict):
            continue
        video_id = str(entry.get("id") or "").strip()
        if not video_id:
            continue
        results.append({
            "id": {"videoId": video_id},
            "snippet": {
                "title": str(entry.get("title") or "(제목 없음)"),
                "channelTitle": str(
                    entry.get("channel") or entry.get("uploader") or "(채널 정보 없음)"
                ),
                "publishedAt": str(entry.get("upload_date") or ""),
            },
        })
    return results


def search_videos(query: str, max_results: int = 10) -> list[dict[str, Any]]:
    """YouTube에서 영상을 검색합니다. API 키가 없으면 yt-dlp 검색으로 자동 전환합니다."""
    api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if api_key:
        results = _search_with_data_api(query, max_results, api_key)
        if results:
            return results
        print("YouTube Data API 검색에 실패해 yt-dlp 검색으로 전환합니다.")
    else:
        print("YOUTUBE_API_KEY가 미설정되어 yt-dlp로 YouTube를 검색합니다.")
    return _search_with_yt_dlp(query, max_results)


def select_video(results: list[dict[str, Any]]) -> dict[str, Any] | None:
    """검색 결과를 출력하고 사용자가 영상을 선택합니다."""
    if not results:
        print("검색 결과가 없습니다.")
        return None

    for index, item in enumerate(results, start=1):
        snippet = item["snippet"]
        print(f"\n[{index}] {snippet['title']}")
        print(f"채널: {snippet['channelTitle']}")

    try:
        choice = int(input("\n재생할 영상 번호를 선택하세요: "))
    except ValueError:
        print("숫자를 입력해 주세요.")
        return None

    if not 1 <= choice <= len(results):
        print("올바르지 않은 번호입니다.")
        return None

    return results[choice - 1]


def save_selected_video(search_query: str, selected_item: dict[str, Any]) -> str:
    video_id = save_search_result(search_query, selected_item)
    snippet = selected_item["snippet"]
    print("\n선택한 음원 DB 저장 완료!")
    print(f"제목: {snippet['title']}")
    print(f"채널: {snippet['channelTitle']}")
    print(f"Video ID: {video_id}")
    return video_id


def main() -> None:
    initialize_database()
    keyword = input("검색할 노래: ").strip()
    if not keyword:
        print("검색어를 입력해 주세요.")
        return

    results = search_videos(keyword)
    if not results:
        return

    selected_item = select_video(results)
    if selected_item is None:
        return

    video_id = save_selected_video(keyword, selected_item)
    print(f"\n프로젝트에 연결하려면: python main.py set-video <프로젝트경로> {video_id}")


if __name__ == "__main__":
    main()