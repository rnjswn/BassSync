from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

from common.io import sha256_file
from core.pipeline import PipelineError, analyze_score, resolve_pdf
from core.project_store import (
    DEFAULT_SCALE,
    find_reusable_project,
    list_projects,
    load_project,
    resolve_manifest_artifact,
)
from paths import BASE_DIR, DB_PATH as DATABASE_PATH
from score_analysis.meter_detector import parse_meter_changes


def play_project(args: argparse.Namespace) -> int:
    project_dir, manifest = load_project(args.project)

    stored_paths = manifest.get("paths", {})
    raw_required = {
        "pdf": manifest.get("source_pdf"),
        "timing": stored_paths.get("tab_timing"),
        "map": stored_paths.get("tab_map"),
        "playback_map": stored_paths.get("playback_map"),
        "score_image": stored_paths.get("score_image"),
        "timeline": stored_paths.get("common_timeline"),
    }
    required: dict[str, Path] = {}
    for label, raw in raw_required.items():
        if not raw:
            raise FileNotFoundError(f"프로젝트의 {label} 경로가 설정되어 있지 않습니다.")
        resolved = resolve_manifest_artifact(raw, project_dir)
        if not resolved.is_file():
            raise FileNotFoundError(f"프로젝트의 {label} 파일을 찾을 수 없습니다: {resolved}")
        required[label] = resolved

    from youtube.music_database import (
        get_project_video,
        initialize_database,
        save_project_video,
    )
    initialize_database(DATABASE_PATH)

    source_pdf = str(required["pdf"])
    score_hash = str(manifest.get("source_pdf_sha256") or "").strip().lower()
    if not score_hash:
        score_hash = sha256_file(required["pdf"])

    video_id = getattr(args, "video_id", None)
    if video_id:
        linked = save_project_video(
            score_hash,
            video_id,
            project_name=str(manifest.get("project_name") or project_dir.name),
            source_pdf=source_pdf,
            artist=manifest.get("artist"),
            title=manifest.get("title"),
            search_query="manual video ID",
            db_path=DATABASE_PATH,
        )
        print("프로젝트 영상 ID를 DB에 저장했습니다.")
    else:
        linked = get_project_video(score_hash, db_path=DATABASE_PATH)
        if linked is None:
            print("\n이 악보에 연결된 YouTube 영상 ID가 없습니다.")
            print("YouTube 검색을 시작합니다. 검색 결과에서 재생할 영상을 선택하세요.")
            search_args = argparse.Namespace(
                project=str(project_dir),
                query=None,
                max_results=10,
            )
            return search_and_play_project(search_args)
        video_id = str(linked["video_id"])
        print("DB에 저장된 프로젝트 영상 ID를 사용합니다.")

    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video_id)):
        raise ValueError("YouTube 영상 ID는 11자리 영문자/숫자/_/- 형식이어야 합니다.")

    print(f"영상 ID : {video_id}")
    if linked.get("video_title"):
        print(f"영상 제목: {linked['video_title']}")
    if linked.get("channel_title"):
        print(f"채널    : {linked['channel_title']}")

    from youtube.audio_downloader import download_audio
    audio_path = download_audio(str(video_id), project_dir / "audio")
    print(f"로컬 음원: {audio_path}")

    command = [
        sys.executable, "-m", "youtube.youtube_player", str(video_id),
        "--audio", str(audio_path),
        "--pdf", str(required["pdf"]),
        "--timing", str(required["timing"]),
        "--map", str(required["map"]),
        "--playback-map", str(required["playback_map"]),
        "--score-image", str(required["score_image"]),
        "--timeline", str(required["timeline"]),
        "--scale", str(manifest.get("render_scale", DEFAULT_SCALE)),
        "--offset", str(manifest.get("audio_offset", 0.0)),
        "--manifest", str(project_dir / "basssync_project.json"),
    ]
    print(f"프로젝트: {project_dir}")
    subprocess.run(command, cwd=BASE_DIR, check=True)
    return 0


def search_and_play_project(args: argparse.Namespace) -> int:
    """프로젝트의 곡 정보를 바탕으로 YouTube 영상을 검색·선택해 재생합니다."""
    project_dir, manifest = load_project(args.project)

    artist = str(manifest.get("artist") or "").strip()
    title = str(manifest.get("title") or manifest.get("project_name") or "").strip()
    if args.query:
        query = args.query.strip()
    elif artist and title:
        query = f"{artist} {title}"
    else:
        query = title

    if not query:
        raise ValueError("YouTube 검색어를 만들 수 없습니다. --query로 직접 지정하세요.")

    try:
        from youtube.music_database import initialize_database, save_search_result
        from youtube.youtube_search import search_videos, select_video
    except ImportError as exc:
        raise PipelineError(f"YouTube 검색 모듈을 불러오지 못했습니다: {exc}") from exc

    initialize_database(DATABASE_PATH)
    print("=" * 76)
    print("BassSync - 프로젝트 기반 YouTube 음원 검색")
    print("=" * 76)
    print(f"프로젝트 : {project_dir.name}")
    print(f"아티스트 : {artist or '(정보 없음)'}")
    print(f"곡 제목  : {title or '(정보 없음)'}")
    print(f"검색어   : {query}")

    results = search_videos(query, max_results=args.max_results)
    if not results:
        print("YouTube 검색 결과가 없습니다. API 키, 네트워크, 검색어를 확인하세요.")
        return 1

    selected = select_video(results)
    if selected is None:
        print("영상 선택이 취소되었거나 유효하지 않습니다.")
        return 1

    video_id = save_search_result(
        query,
        selected,
        artist=artist or None,
        title=title or None,
        pdf_sha256=str(
            manifest.get("source_pdf_sha256") or sha256_file(Path(manifest["source_pdf"]))
        ),
        project_name=str(manifest.get("project_name") or project_dir.name),
        source_pdf=str(manifest.get("source_pdf") or ""),
        db_path=DATABASE_PATH,
    )
    snippet = selected.get("snippet", {})
    print("\nYouTube 영상 등록 완료")
    print(f"제목     : {snippet.get('title', '(제목 없음)')}")
    print(f"채널     : {snippet.get('channelTitle', '(채널 정보 없음)')}")
    print(f"Video ID : {video_id}")

    play_args = argparse.Namespace(project=str(project_dir), video_id=None)
    return play_project(play_args)


def list_saved_videos() -> int:
    from youtube.music_database import get_all_project_videos, initialize_database

    initialize_database(DATABASE_PATH)
    rows = get_all_project_videos(db_path=DATABASE_PATH)
    if not rows:
        print("저장된 악보-YouTube 영상 연결이 없습니다.")
        return 0

    print("저장된 악보별 YouTube 영상:")
    for row in rows:
        print("-" * 68)
        print(f"프로젝트: {row.get('project_name') or '(이름 없음)'}")
        print(f"악보    : {row.get('source_pdf') or '(경로 없음)'}")
        print(f"곡      : {(row.get('artist') or '')} - {(row.get('title') or '')}")
        print(f"영상 ID : {row['video_id']}")
        print(f"영상명  : {row.get('video_title') or '(직접 등록)'}")
        print(f"채널    : {row.get('channel_title') or '(정보 없음)'}")
        print(f"갱신일  : {row.get('updated_at') or ''}")
    return 0


def set_project_video(args: argparse.Namespace) -> int:
    """프로젝트에 연결된 YouTube 영상 ID만 변경하고 재생은 시작하지 않습니다."""
    project_dir, manifest = load_project(args.project)

    source_pdf = str(manifest.get("source_pdf") or "").strip()
    if not source_pdf:
        raise FileNotFoundError("프로젝트 설정에 원본 PDF 경로가 없습니다.")

    score_hash = str(manifest.get("source_pdf_sha256") or "").strip().lower()
    if not score_hash:
        pdf_path = resolve_manifest_artifact(source_pdf, project_dir)
        if not pdf_path.is_file():
            raise FileNotFoundError(f"PDF 악보를 찾을 수 없습니다: {pdf_path}")
        score_hash = sha256_file(pdf_path)

    from youtube.music_database import (
        get_project_video,
        initialize_database,
        save_project_video,
    )

    initialize_database(DATABASE_PATH)
    previous = get_project_video(score_hash, db_path=DATABASE_PATH)
    previous_id = previous.get("video_id") if previous else None

    saved = save_project_video(
        score_hash,
        args.video_id,
        project_name=str(manifest.get("project_name") or project_dir.name),
        source_pdf=source_pdf,
        artist=manifest.get("artist"),
        title=manifest.get("title"),
        search_query="manual video ID update",
        db_path=DATABASE_PATH,
    )

    print("프로젝트 YouTube 영상 연결을 변경했습니다.")
    print(f"프로젝트 : {project_dir}")
    print(f"이전 ID  : {previous_id or '(연결 없음)'}")
    print(f"현재 ID  : {saved['video_id']}")
    if saved.get("video_title"):
        print(f"영상 제목: {saved['video_title']}")
    else:
        print("영상 제목: 직접 입력한 ID이므로 메타데이터 없음")
    print("플레이어는 실행하지 않았습니다.")
    return 0


def add_analysis_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("pdf", help="분석할 PDF 악보 경로")
    parser.add_argument(
        "--bpm",
        type=float,
        default=None,
        help="BPM 직접 지정 (미지정 시 PDF 텍스트에서 자동 추출)",
    )
    parser.add_argument(
        "--meter-changes",
        type=parse_meter_changes,
        default=None,
        help="마디별 4분음표 박 수 수동 지정 (미지정 시 PDF 박자표 자동 인식). 예: 1:4,17:3,33:4",
    )
    parser.add_argument(
        "--no-tab-starts",
        default=None,
        help="TAB 오선이 없는 악보 시스템의 시작 마디. 예: 9,33,41 (미지정 시 자동 판별)",
    )
    parser.add_argument("--scale", type=float, default=DEFAULT_SCALE, help="악보 렌더링 배율")
    parser.add_argument(
        "--rebuild-layout",
        action="store_true",
        help="기존 DB 레이아웃 캐시를 무시하고 재분석",
    )
    parser.add_argument(
        "--rebuild-render",
        action="store_true",
        help="일반 악보 베이스 캐시를 무시하고 재렌더링",
    )
    parser.add_argument("--repeat-start", type=int, default=None, help="반복 시작 마디 수동 지정")
    parser.add_argument("--repeat-end", type=int, default=None, help="반복 종료 마디 수동 지정")
    parser.add_argument("--first-ending-start", type=int, default=None, help="1번 엔딩 시작 마디 수동 지정")
    parser.add_argument("--second-ending-start", type=int, default=None, help="2번 엔딩 시작 마디 수동 지정")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BassSync 분석·렌더링·YouTube 재생을 하나의 흐름으로 실행합니다."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze_parser = subparsers.add_parser("analyze", help="PDF 악보를 분석하고 재생 데이터를 생성")
    add_analysis_arguments(analyze_parser)

    play_parser = subparsers.add_parser(
        "play",
        help="연결된 영상은 바로 재생하고, 미연결이면 검색·저장 후 재생",
    )
    play_parser.add_argument(
        "project",
        help="projects 폴더의 프로젝트 이름/경로 또는 basssync_project.json",
    )
    play_parser.add_argument(
        "video_id",
        nargs="?",
        default=None,
        help="YouTube 영상 ID (지정하면 DB에 저장, 생략하면 DB에서 자동 조회)",
    )

    run_parser = subparsers.add_parser(
        "run",
        help="분석 결과가 있으면 재사용하고, 없으면 분석한 뒤 연결 영상 재생",
    )
    add_analysis_arguments(run_parser)
    run_parser.add_argument(
        "video_id",
        nargs="?",
        default=None,
        help="YouTube 영상 ID (지정하면 DB에 저장, 생략하면 기존 연결 조회)",
    )

    set_video_parser = subparsers.add_parser(
        "set-video",
        help="프로젝트에 연결된 YouTube 영상 ID만 변경하고 DB에 저장",
    )
    set_video_parser.add_argument(
        "project",
        help="projects 폴더의 프로젝트 이름/경로 또는 basssync_project.json",
    )
    set_video_parser.add_argument("video_id", help="새 YouTube 영상 ID (11자리)")

    search_parser = subparsers.add_parser(
        "search",
        help="프로젝트의 아티스트/곡 제목으로 YouTube를 검색하고 재생",
    )
    search_parser.add_argument(
        "project",
        help="projects 폴더의 프로젝트 이름/경로 또는 basssync_project.json",
    )
    search_parser.add_argument(
        "--query",
        default=None,
        help="YouTube 검색어 직접 지정 (기본: PDF에서 추출한 아티스트+곡 제목)",
    )
    search_parser.add_argument(
        "--max-results",
        type=int,
        default=10,
        help="검색 결과 개수 (1~50)",
    )

    subparsers.add_parser("projects", help="분석 완료된 프로젝트 목록 표시")
    subparsers.add_parser("videos", help="DB에 저장된 악보별 YouTube 영상 연결 표시")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "projects":
        return list_projects()
    if args.command == "videos":
        return list_saved_videos()
    if args.command == "play":
        return play_project(args)
    if args.command == "set-video":
        return set_project_video(args)
    if args.command == "search":
        if not 1 <= args.max_results <= 50:
            raise ValueError("--max-results는 1~50 범위여야 합니다.")
        return search_and_play_project(args)

    if args.command == "run":
        pdf_path = resolve_pdf(args.pdf)
        project_dir = find_reusable_project(pdf_path, args)
        if project_dir is None:
            project_dir = analyze_score(args)
        play_args = argparse.Namespace(project=str(project_dir), video_id=args.video_id)
        return play_project(play_args)

    analyze_score(args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (
        PipelineError,
        FileNotFoundError,
        ValueError,
        RuntimeError,
        KeyError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"\n[BassSync 오류] {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)