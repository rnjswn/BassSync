from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from common.io import safe_slug, sha256_file, write_json_atomic
from paths import BASE_DIR, PROJECTS_DIR

DEFAULT_SCALE = 2.0


def project_paths(project_dir: Path) -> dict[str, Path]:
    return {
        "project_dir": project_dir,
        "manifest": project_dir / "basssync_project.json",
        "audio": project_dir / "audio",
        "tab_extraction": project_dir / "tab_extraction",
        "tab_mapping": project_dir / "tab_measure_mapping",
        "tab_timing": project_dir / "tab_timing",
        "vocal_extraction": project_dir / "vocal_extraction",
        "vocal_timing": project_dir / "vocal_timing",
        "structure": project_dir / "score_structure",
        "timeline": project_dir / "score_timeline",
        "tab_rendering": project_dir / "tab_rendering",
        "cache": project_dir / "cache",
        "score_image": project_dir / "cache" / "full_score_strip.png",
    }


def write_manifest(paths: dict[str, Path], manifest: dict[str, Any]) -> None:
    write_json_atomic(paths["manifest"], manifest)


def resolve_manifest_artifact(raw_path: str | Path, project_dir: Path) -> Path:
    """프로젝트 매니페스트에 기록된 산출물 경로를 절대 경로로 해석합니다."""
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = project_dir / path
    return path.resolve()


def load_project(project_arg: str) -> tuple[Path, dict[str, Any]]:
    candidate = Path(project_arg).expanduser()
    if not candidate.is_absolute():
        candidate = (BASE_DIR / candidate).resolve()
    else:
        candidate = candidate.resolve()

    if candidate.is_file() and candidate.name.lower() == "basssync_project.json":
        manifest_path = candidate
        project_dir = candidate.parent
    else:
        project_dir = candidate
        manifest_path = project_dir / "basssync_project.json"

    if not manifest_path.is_file():
        raise FileNotFoundError(
            "BassSync 프로젝트 설정 파일을 찾을 수 없습니다.\n"
            f"확인 경로: {manifest_path}\n"
            "먼저 'python main.py analyze <PDF>'를 실행하세요."
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return project_dir, manifest


def find_reusable_project(pdf_path: Path, args: argparse.Namespace) -> Path | None:
    """동일한 PDF와 옵션으로 완료된 기존 프로젝트가 있으면 경로를 반환합니다."""
    pdf_path = pdf_path.resolve()
    pdf_hash = sha256_file(pdf_path)
    project_dir = PROJECTS_DIR / f"{safe_slug(pdf_path.stem)}_{pdf_hash[:8]}"
    paths = project_paths(project_dir)
    manifest_path = paths["manifest"]

    if getattr(args, "rebuild_layout", False) or getattr(args, "rebuild_render", False):
        print("강제 재분석 옵션이 지정되어 기존 분석 데이터를 재사용하지 않습니다.")
        return None

    if not manifest_path.is_file():
        print("기존 분석 프로젝트가 없습니다. 새로 분석합니다.")
        return None

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"프로젝트 설정을 읽을 수 없어 다시 분석합니다: {exc}")
        return None

    saved_hash = str(manifest.get("source_pdf_sha256") or "").strip().lower()
    if saved_hash != pdf_hash.lower():
        print("기존 프로젝트의 PDF 해시가 일치하지 않습니다. 다시 분석합니다.")
        return None

    if args.bpm is not None:
        try:
            if abs(float(manifest.get("bpm")) - float(args.bpm)) > 1e-6:
                print("지정한 BPM이 기존 분석과 달라 다시 분석합니다.")
                return None
        except (TypeError, ValueError):
            return None

    if args.meter_changes is not None:
        saved_meter = {
            int(key): float(value)
            for key, value in (manifest.get("meter_changes") or {}).items()
        }
        requested_meter = {int(key): float(value) for key, value in args.meter_changes.items()}
        if saved_meter != requested_meter:
            print("지정한 박자표 설정이 기존 분석과 달라 다시 분석합니다.")
            return None

    if args.no_tab_starts is not None:
        saved_no_tab = sorted(
            int(value) for value in manifest.get("no_tab_system_start_measures", [])
        )
        requested_no_tab = sorted(
            int(value.strip())
            for value in str(args.no_tab_starts).split(",")
            if value.strip()
        )
        if saved_no_tab != requested_no_tab:
            print("지정한 TAB 없는 시스템 설정이 기존 분석과 달라 다시 분석합니다.")
            return None

    saved_scale = float(manifest.get("render_scale", DEFAULT_SCALE))
    if abs(saved_scale - float(args.scale)) > 1e-6:
        print("렌더링 배율이 기존 프로젝트와 달라 다시 분석합니다.")
        return None

    repeat_options = (
        "repeat_start", "repeat_end", "first_ending_start", "second_ending_start"
    )
    if any(getattr(args, name, None) is not None for name in repeat_options):
        print("반복·엔딩 수동 설정이 지정되어 기존 분석 데이터를 재사용하지 않습니다.")
        return None

    stored_paths = manifest.get("paths") or {}
    required_keys = (
        "tab_timing", "tab_map", "playback_map", "score_image", "common_timeline"
    )
    missing = []
    for key in required_keys:
        raw_path = stored_paths.get(key)
        if not raw_path:
            missing.append(key)
            continue
        artifact = resolve_manifest_artifact(raw_path, project_dir)
        if not artifact.is_file() or artifact.stat().st_size == 0:
            missing.append(f"{key} ({artifact})")

    if missing:
        print("기존 프로젝트의 필수 분석 결과가 누락되어 다시 분석합니다:")
        for item in missing:
            print(f"  - {item}")
        return None

    if str(manifest.get("source_pdf") or "") != str(pdf_path):
        manifest["source_pdf"] = str(pdf_path)
        write_manifest(paths, manifest)

    print("기존 분석 프로젝트를 확인했습니다. 분석 결과를 재사용합니다.")
    print(f"프로젝트: {project_dir}")
    print("TAB/보컬 타이밍, 공통 타임라인, 악보 렌더링 단계를 건너뜁니다.")
    return project_dir


def list_projects() -> int:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    manifests = sorted(PROJECTS_DIR.glob("*/basssync_project.json"))
    if not manifests:
        print("저장된 프로젝트가 없습니다. 먼저 악보를 분석하세요.")
        return 0
    print("저장된 BassSync 프로젝트:")
    for path in manifests:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            print(
                f"- {path.parent.name} | {data.get('project_name', path.parent.name)} "
                f"| BPM {data.get('bpm', '?')}"
            )
        except (OSError, json.JSONDecodeError):
            print(f"- {path.parent.name} | 프로젝트 설정을 읽을 수 없음")
    return 0