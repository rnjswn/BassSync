from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Any

from youtube.music_database import validate_video_id


def check_dependencies() -> None:
    """yt-dlp와 ffmpeg 설치 여부를 확인합니다."""
    try:
        import yt_dlp  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "yt-dlp가 설치되어 있지 않습니다. 'pip install yt-dlp'를 실행하세요."
        ) from exc

    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "ffmpeg를 찾을 수 없습니다. 'winget install Gyan.FFmpeg'로 설치 후 터미널을 재시작하세요."
        )


def _cleanup_partial_files(out_dir: Path, filename: str, keep_path: Path | None = None) -> None:
    """실패한 시도에서 남은 임시/부분 다운로드 파일을 정리합니다."""
    for candidate in out_dir.glob(f"{filename}.*"):
        if keep_path is not None and candidate.resolve() == keep_path.resolve():
            continue
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _build_download_strategies(cookies_from_browser: str | None) -> list[tuple[str, dict[str, Any]]]:
    """YouTube 403 차단을 우회하기 위한 클라이언트/포맷 재시도 전략 목록."""
    strategies: list[tuple[str, dict[str, Any]]] = [
        (
            "default (deno JS solver)",
            {
                "format": "bestaudio/best",
            },
        ),
        (
            "android_vr (m4a/bestaudio)",
            {
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "extractor_args": {"youtube": {"player_client": ["android_vr"]}},
            },
        ),
        (
            "web_safari (HLS/m4a)",
            {
                "format": "bestaudio[protocol*=m3u8]/bestaudio[ext=m4a]/bestaudio/best",
                "extractor_args": {"youtube": {"player_client": ["web_safari"]}},
            },
        ),
        (
            "tv (bestaudio)",
            {
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "extractor_args": {"youtube": {"player_client": ["tv"]}},
            },
        ),
        (
            "mweb (bestaudio)",
            {
                "format": "bestaudio/best",
                "extractor_args": {"youtube": {"player_client": ["mweb"]}},
            },
        ),
    ]

    if cookies_from_browser:
        strategies.insert(
            0,
            (
                f"cookies({cookies_from_browser})",
                {
                    "format": "bestaudio/best",
                    "cookiesfrombrowser": (cookies_from_browser,),
                },
            ),
        )

    return strategies


def download_audio(
    video_id: str,
    output_dir: str | Path,
    *,
    audio_format: str = "mp3",
    filename: str = "track",
    force: bool = False,
    cookies_from_browser: str | None = None,
) -> Path:
    """YouTube 영상 ID에서 오디오만 추출해 로컬 파일로 저장합니다."""
    checked_id = validate_video_id(video_id)
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    target_path = out_dir / f"{filename}.{audio_format}"
    if target_path.is_file() and target_path.stat().st_size > 0 and not force:
        print(f"기존 음원 파일을 재사용합니다: {target_path}")
        return target_path

    check_dependencies()
    import yt_dlp

    url = f"https://www.youtube.com/watch?v={checked_id}"
    outtmpl = str(out_dir / f"{filename}.%(ext)s")

    base_opts: dict[str, Any] = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": False,
        "no_warnings": True,
        "cachedir": False,
        "retries": 3,
        "fragment_retries": 3,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": "192",
            }
        ],
    }

    print(f"YouTube 음원 추출 시작: {url}")
    last_error: Exception | None = None

    for idx, (label, extra_opts) in enumerate(_build_download_strategies(cookies_from_browser), start=1):
        _cleanup_partial_files(out_dir, filename)
        ydl_opts = {**base_opts, **extra_opts}
        print(f"[시도 {idx}] 클라이언트 전략: {label}")
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
            if target_path.is_file() and target_path.stat().st_size > 0:
                print(f"음원 추출 완료: {target_path}")
                return target_path
        except Exception as exc:
            last_error = exc
            print(f"[시도 {idx} 실패 - {label}] {exc}", file=sys.stderr)

    _cleanup_partial_files(out_dir, filename)
    raise RuntimeError(
        "모든 YouTube 다운로드 전략이 실패했습니다. "
        "'pip install -U --pre \"yt-dlp[default]\"'로 yt-dlp를 최신 nightly 버전으로 업데이트하거나, "
        f"로컬 MP3 파일을 '{target_path}' 경로에 직접 넣어 재생하세요.\n"
        f"마지막 오류: {last_error}"
    ) from last_error


def main() -> int:
    parser = argparse.ArgumentParser(
        description="YouTube 영상 ID를 로컬 오디오 파일(mp3/wav)로 변환합니다."
    )
    parser.add_argument("video_id", help="11자리 YouTube 영상 ID")
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="음원 파일을 저장할 폴더 경로",
    )
    parser.add_argument(
        "--format",
        choices=("mp3", "wav"),
        default="mp3",
        help="출력 오디오 형식 (기본: mp3)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="기존 음원 파일이 있어도 다시 다운로드",
    )
    parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="(선택) 403 우회용 브라우저 쿠키 소스 (예: chrome, edge, firefox)",
    )
    args = parser.parse_args()

    download_audio(
        args.video_id,
        args.output_dir,
        audio_format=args.format,
        force=args.force,
        cookies_from_browser=args.cookies_from_browser,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"\n[음원 추출 오류] {exc}", file=sys.stderr)
        raise SystemExit(1)