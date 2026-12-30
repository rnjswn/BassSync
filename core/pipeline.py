from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from common.io import safe_slug, sha256_file
from core.project_store import project_paths, write_manifest
from paths import BASE_DIR, DB_PATH, PROJECTS_DIR
from score_analysis.meter_detector import detect_meter_changes, format_meter_changes


class PipelineError(RuntimeError):
    """BassSync 통합 분석 파이프라인의 실행 오류."""


def resolve_pdf(raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = (BASE_DIR / candidate).resolve()
    else:
        candidate = candidate.resolve()
    if not candidate.is_file():
        raise FileNotFoundError(f"PDF 악보를 찾을 수 없습니다: {candidate}")
    if candidate.suffix.lower() != ".pdf":
        raise ValueError(f"PDF 파일만 분석할 수 있습니다: {candidate.name}")
    return candidate


def detect_bpm(pdf_path: Path, requested_bpm: float | None) -> float:
    if requested_bpm is not None:
        bpm = float(requested_bpm)
    else:
        try:
            from score_analysis.score_converter import extract_bpm
            bpm = float(extract_bpm(pdf_path))
            print(f"악보 텍스트에서 BPM 자동 추출: {bpm:g}")
        except Exception as exc:
            raise PipelineError(
                "악보에서 BPM을 자동으로 읽지 못했습니다. "
                "--bpm 옵션으로 직접 지정하세요. "
                f"세부 정보: {exc}"
            ) from exc
    if bpm <= 0:
        raise ValueError("BPM은 0보다 커야 합니다.")
    return bpm


def run_step(label: str, command: Sequence[str]) -> None:
    print("\n" + "=" * 76)
    print(f"[{label}]")
    print(" ".join(f'"{part}"' if " " in part else part for part in command))
    print("=" * 76, flush=True)
    result = subprocess.run(list(command), cwd=BASE_DIR, check=False)
    if result.returncode != 0:
        raise PipelineError(
            f"{label} 단계가 종료 코드 {result.returncode}로 실패했습니다. "
            "위 단계의 오류 내용을 확인하세요."
        )


def analyze_score(args: argparse.Namespace) -> Path:
    """9단계 악보 분석 파이프라인을 순서대로 실행하고 프로젝트 매니페스트를 저장합니다."""
    pdf_path = resolve_pdf(args.pdf)
    pdf_hash = sha256_file(pdf_path)
    bpm = detect_bpm(pdf_path, args.bpm)

    from youtube.music_database import initialize_database
    initialize_database(DB_PATH)

    try:
        from score_analysis.score_converter import extract_score_metadata
        score_metadata = extract_score_metadata(pdf_path)
    except (ValueError, RuntimeError, OSError):
        score_metadata = {"artist": None, "title": pdf_path.stem.split(" - ")[0].strip()}

    meter_changes = args.meter_changes
    no_tab_starts = (args.no_tab_starts or "").strip()

    slug = safe_slug(pdf_path.stem)
    project_dir = PROJECTS_DIR / f"{slug}_{pdf_hash[:8]}"
    paths = project_paths(project_dir)
    for key, path in paths.items():
        if key not in {"project_dir", "manifest", "score_image"}:
            path.mkdir(parents=True, exist_ok=True)
    paths["score_image"].parent.mkdir(parents=True, exist_ok=True)

    meter_preview = (
        format_meter_changes(meter_changes)
        if meter_changes is not None
        else "(PDF에서 자동 인식)"
    )
    print("=" * 76)
    print("BassSync - 악보 통합 분석")
    print("=" * 76)
    print(f"PDF           : {pdf_path}")
    print(f"SHA-256       : {pdf_hash}")
    print(f"BPM           : {bpm:g}")
    print(f"박자 설정      : {meter_preview}")
    print(f"TAB 없는 마디  : {no_tab_starts or '(자동 판별)'}")
    print(f"프로젝트 폴더 : {project_dir}")

    # 1. 악보 전체의 시스템/마디 레이아웃을 공용 DB에 등록합니다.
    layout_command = [
        sys.executable, "-m", "score_analysis.score_layout_detector", str(pdf_path)
    ]
    if args.rebuild_layout:
        layout_command.append("--rebuild")
    run_step("1/9 악보 레이아웃 및 마디 좌표 분석", layout_command)

    # 2. TAB 숫자와 주법 표시를 추출합니다.
    run_step(
        "2/9 TAB 숫자 및 주법 추출",
        [
            sys.executable, "-m", "score_analysis.tab_extractor",
            "--pdf", str(pdf_path),
            "--output-dir", str(paths["tab_extraction"]),
        ],
    )

    # 3. TAB 이벤트를 PDF의 실제 마디 경계에 연결합니다.
    run_step(
        "3/9 TAB 이벤트와 마디 매핑",
        [
            sys.executable, "-m", "score_analysis.tab_measure_mapper",
            "--pdf", str(pdf_path),
            "--database", str(DB_PATH),
            "--tab-json", str(paths["tab_extraction"] / "tab_extraction.json"),
            "--output-dir", str(paths["tab_mapping"]),
            "--no-tab-starts", no_tab_starts,
        ],
    )

    # --meter-changes 미지정 시 PDF 박자표를 마디 경계에 매칭해 자동 인식합니다.
    if meter_changes is None:
        meter_changes, meter_details = detect_meter_changes(
            pdf_path, paths["tab_mapping"] / "tab_measure_map.json"
        )
        meter_arg = format_meter_changes(meter_changes)
        detail_text = f" ({', '.join(meter_details)})" if meter_details else ""
        print(f"\n[박자표 자동 인식] {meter_arg}{detail_text}")
    else:
        meter_arg = format_meter_changes(meter_changes)

    # 4. TAB의 음표 onset/duration을 분석합니다.
    run_step(
        "4/9 TAB 음표 타이밍 분석",
        [
            sys.executable, "-m", "score_analysis.tab_timing_extractor",
            "--pdf", str(pdf_path),
            "--map-json", str(paths["tab_mapping"] / "tab_measure_map.json"),
            "--output-dir", str(paths["tab_timing"]),
            "--bpm", str(bpm),
            "--meter-changes", meter_arg,
        ],
    )

    # 5. 보컬 음표, 가사, 쉼표를 추출합니다.
    run_step(
        "5/9 보컬 음표·가사 추출",
        [
            sys.executable, "-m", "score_analysis.vocal_extractor",
            "--pdf", str(pdf_path),
            "--database", str(DB_PATH),
            "--output-dir", str(paths["vocal_extraction"]),
        ],
    )

    # 6. 보컬 타이밍과 가사-음표 대응 관계를 분석합니다.
    run_step(
        "6/9 보컬 타이밍 분석",
        [
            sys.executable, "-m", "score_analysis.vocal_timing_extractor",
            "--pdf", str(pdf_path),
            "--vocal-json", str(paths["vocal_extraction"] / "vocal_extraction.json"),
            "--output-dir", str(paths["vocal_timing"]),
            "--bpm", str(bpm),
            "--meter-changes", meter_arg,
        ],
    )

    # 7. 반복/엔딩 또는 직선 진행 구조를 분석합니다.
    structure_command = [
        sys.executable, "-m", "score_analysis.score_structure_analyzer",
        "--pdf", str(pdf_path),
        "--database", str(DB_PATH),
        "--output-dir", str(paths["structure"]),
        "--bpm", str(bpm),
        "--meter-changes", meter_arg,
    ]
    for option, value in (
        ("--repeat-start", args.repeat_start),
        ("--repeat-end", args.repeat_end),
        ("--first-ending-start", args.first_ending_start),
        ("--second-ending-start", args.second_ending_start),
    ):
        if value is not None:
            structure_command.extend([option, str(value)])
    run_step("7/9 반복·엔딩 및 연주 순서 분석", structure_command)

    # 8. TAB/보컬/반복 정보를 실제 연주 순서의 공통 타임라인으로 결합합니다.
    run_step(
        "8/9 공통 재생 타임라인 생성",
        [
            sys.executable, "-m", "score_analysis.score_timeline_builder",
            "--tab-json", str(paths["tab_timing"] / "tab_timing.json"),
            "--vocal-json", str(paths["vocal_timing"] / "vocal_timing.json"),
            "--structure-json", str(paths["structure"] / "score_structure.json"),
            "--output-dir", str(paths["timeline"]),
        ],
    )

    # 9. 일반 악보와 새 TAB을 합성하고 플레이어용 좌표를 생성합니다.
    render_command = [
        sys.executable, "-m", "score_analysis.score_viewer",
        str(pdf_path),
        "--scale", str(args.scale),
        "--timing", str(paths["tab_timing"] / "tab_timing.json"),
        "--tab-map", str(paths["tab_mapping"] / "tab_measure_map.json"),
        "--tab-output-dir", str(paths["tab_rendering"]),
        "--output-image", str(paths["score_image"]),
        "--preview-start", "1",
        "--preview-count", "4",
    ]
    if args.rebuild_render:
        render_command.append("--rebuild")
    run_step("9/9 일반 악보 + TAB 합성 및 재생 좌표 렌더링", render_command)

    # 기존 사용자 설정(싱크 오프셋, 앵커, 음량)이 있다면 재분석 후에도 유지
    existing_offset = 0.0
    existing_anchors: list[dict[str, Any]] = []
    existing_volume: int | None = None
    if paths["manifest"].is_file():
        try:
            old_manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
            existing_offset = float(old_manifest.get("audio_offset", 0.0))
            if isinstance(old_manifest.get("sync_anchors"), list):
                existing_anchors = old_manifest["sync_anchors"]
            if old_manifest.get("audio_volume") is not None:
                existing_volume = int(round(float(old_manifest["audio_volume"])))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "project_name": pdf_path.stem,
        "artist": score_metadata.get("artist"),
        "title": score_metadata.get("title"),
        "source_pdf": str(pdf_path),
        "source_pdf_name": pdf_path.name,
        "source_pdf_sha256": pdf_hash,
        "bpm": bpm,
        "meter_changes": {str(k): float(v) for k, v in meter_changes.items()},
        "no_tab_system_start_measures": [
            int(value.strip()) for value in no_tab_starts.split(",") if value.strip()
        ],
        "render_scale": float(args.scale),
        "audio_offset": existing_offset,
        "sync_anchors": existing_anchors,
        "database": str(DB_PATH),
        "paths": {
            "tab_timing": str(paths["tab_timing"] / "tab_timing.json"),
            "tab_map": str(paths["tab_mapping"] / "tab_measure_map.json"),
            "playback_map": str(paths["tab_rendering"] / "tab_playback_map.json"),
            "common_timeline": str(paths["timeline"] / "common_timeline.json"),
            "score_image": str(paths["score_image"]),
        },
    }
    if existing_volume is not None:
        manifest["audio_volume"] = existing_volume

    write_manifest(paths, manifest)

    print("\n" + "=" * 76)
    print("악보 통합 분석 완료")
    print("=" * 76)
    print(f"프로젝트 : {project_dir}")
    print(f"박자 설정: {meter_arg}")
    print(f"타임라인 : {paths['timeline'] / 'common_timeline.json'}")
    print(f"악보 이미지: {paths['score_image']}")
    print(f"재생 좌표 : {paths['tab_rendering'] / 'tab_playback_map.json'}")
    print("\n다음 단계:")
    print(f'python main.py search "{project_dir}"')
    print(f'python main.py play "{project_dir}" VIDEO_ID  # 직접 지정 및 DB 저장')
    print(f'python main.py play "{project_dir}"           # 연결된 ID 사용, 없으면 검색 후 저장')
    print(f'python main.py set-video "{project_dir}" VIDEO_ID  # 영상 ID만 변경 (재생하지 않음)')
    return project_dir