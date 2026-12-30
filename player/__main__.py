from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_MEDIA_BACKEND", "windows")

from PySide6.QtWidgets import QApplication

from player.loaders import load_playback_map, load_score_metadata, load_score_pixmaps
from player.sync_anchors import (
    find_first_lyric_anchor,
    load_sync_anchors_from_manifest,
    load_volume_from_manifest,
)
from player.window import BassSyncWindow
from sync.timing_data import TimingData

DEFAULT_RENDER_SCALE = 3.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BassSync: 로컬 음원 재생과 PDF 악보의 TAB 커서를 실시간 동기화합니다."
    )
    parser.add_argument("--audio", type=Path, required=True, help="재생할 로컬 오디오 파일 경로 (mp3/wav)")
    parser.add_argument("--pdf", type=Path, required=True, help="원본 PDF 악보 경로")
    parser.add_argument("--timing", type=Path, required=True, help="TAB 타이밍 JSON 경로")
    parser.add_argument("--map", dest="map_json", type=Path, required=True, help="TAB 마디 매핑 JSON 경로")
    parser.add_argument("--playback-map", type=Path, required=True, help="TAB 재생 좌표 JSON 경로")
    parser.add_argument("--score-image", type=Path, required=True, help="최종 합성 악보 이미지 경로")
    parser.add_argument("--timeline", type=Path, default=None, help="공통 재생 타임라인 JSON 경로")
    parser.add_argument("--scale", type=float, default=DEFAULT_RENDER_SCALE, help="악보 렌더링 배율")
    parser.add_argument("--offset", type=float, default=0.0, help="오디오 시작 오프셋(초)")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="싱크/음량 정보를 자동 저장할 basssync_project.json 경로",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    audio_path = args.audio.expanduser().resolve()
    pdf_path = args.pdf.expanduser().resolve()
    timing_json_path = args.timing.expanduser().resolve()
    map_json_path = args.map_json.expanduser().resolve()
    playback_map_path = args.playback_map.expanduser().resolve()
    score_image_path = args.score_image.expanduser().resolve()
    timeline_path = args.timeline.expanduser().resolve() if args.timeline else None
    manifest_path = args.manifest.expanduser().resolve() if args.manifest else None
    render_scale = float(args.scale)

    if not audio_path.is_file():
        print(f"오디오 파일을 찾을 수 없습니다: {audio_path}", file=sys.stderr)
        return 1

    app = QApplication([sys.argv[0]])
    app.setApplicationName("BassSync")

    try:
        timing_data = TimingData(
            pdf_path=pdf_path,
            timing_json_path=timing_json_path,
            map_json_path=map_json_path,
            render_scale=render_scale,
            common_timeline_json_path=timeline_path,
        )
        _, score_metadata = load_score_metadata(pdf_path, render_scale)
        score_pixmap, alt_score_pixmaps = load_score_pixmaps(score_image_path)
        playback_map = load_playback_map(
            playback_map_path,
            pdf_path,
            score_pixmap.width(),
            score_pixmap.height(),
        )
        first_lyric_anchor = find_first_lyric_anchor(timeline_path)
        initial_anchors = load_sync_anchors_from_manifest(manifest_path)
        initial_volume = load_volume_from_manifest(manifest_path)

        print("=" * 68)
        print("BassSync - 로컬 음원 실시간 TAB 동기화")
        print("=" * 68)
        print(f"PDF     : {pdf_path.name}")
        print(f"오디오  : {audio_path}")
        print(f"음량    : {initial_volume}%")
        print(f"앵커 수 : {len(initial_anchors)}개 (단일 오프셋 {args.offset:+.3f}초)")
        if alt_score_pixmaps:
            print(f"다중 회차 악보 이미지: {sorted(alt_score_pixmaps.keys())}회차 로드 완료")
        if first_lyric_anchor:
            print(
                f"첫 가사 : \"{first_lyric_anchor['preview']}\" "
                f"({first_lyric_anchor['measure_no']}마디, {first_lyric_anchor['time']:.2f}초)"
            )
    except Exception as exc:
        print(f"BassSync 데이터 로드 실패: {exc}", file=sys.stderr)
        return 1

    window = BassSyncWindow(
        audio_path=audio_path,
        timing_data=timing_data,
        playback_map=playback_map,
        score_pixmap=score_pixmap,
        measure_positions=score_metadata["measure_positions"],
        alt_score_pixmaps=alt_score_pixmaps,
        initial_offset=float(args.offset),
        initial_anchors=initial_anchors,
        initial_volume=initial_volume,
        manifest_path=manifest_path,
        first_lyric_anchor=first_lyric_anchor,
        timeline_path=timeline_path,
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())