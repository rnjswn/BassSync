from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Sequence


PROJECT_ROOT = Path(__file__).resolve().parent
SCORES_DIR = PROJECT_ROOT / "scores"
PROJECTS_DIR = PROJECT_ROOT / "projects"
from paths import DB_PATH as DATABASE_PATH
DEFAULT_SCALE = 2.0


class PipelineError(RuntimeError):
    """BassSync 통합 분석 파이프라인의 실행 오류."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_slug(value: str) -> str:
    value = re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", value.strip())
    value = re.sub(r"_+", "_", value).strip("._-")
    return value[:70] or "score"


def parse_meter_changes(value: str) -> dict[int, float]:
    if not value.strip():
        raise argparse.ArgumentTypeError("박자표 설정은 비어 있을 수 없습니다.")
    result: dict[int, float] = {}
    try:
        for part in value.split(","):
            measure_text, beats_text = part.split(":", 1)
            measure = int(measure_text.strip())
            beats = float(beats_text.strip())
            if measure < 1 or beats <= 0:
                raise ValueError
            result[measure] = beats
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError(
            "박자표 형식이 잘못되었습니다. 예: 1:4,17:3,33:4"
        ) from exc
    if 1 not in result:
        raise argparse.ArgumentTypeError("1마디의 기본 박자를 반드시 지정해야 합니다. 예: 1:4")
    return dict(sorted(result.items()))


def format_meter_changes(changes: dict[int, float]) -> str:
    return ",".join(f"{measure}:{beats:g}" for measure, beats in sorted(changes.items()))


def _detect_five_line_staff_centers(page: Any) -> list[float]:
    """PDF 페이지 벡터 도형에서 5선 보표(일반 오선지)의 중심 Y좌표를 위에서 아래로 추출합니다."""
    page_width = float(page.rect.width)
    min_line_width = page_width * 0.35
    y_values: list[float] = []

    for drawing in page.get_drawings():
        rect = drawing.get("rect")
        if rect is not None:
            w = float(rect.x1) - float(rect.x0)
            h = float(rect.y1) - float(rect.y0)
            if w >= min_line_width and h <= 1.6:
                y_values.append((float(rect.y0) + float(rect.y1)) / 2.0)
                continue
        for item in drawing.get("items", []):
            if not item or item[0] != "l":
                continue
            p1, p2 = item[1], item[2]
            if abs(float(p1.y) - float(p2.y)) <= 1.0 and abs(float(p2.x) - float(p1.x)) >= min_line_width:
                y_values.append((float(p1.y) + float(p2.y)) / 2.0)

    if not y_values:
        return []

    y_values.sort()
    deduped: list[float] = [y_values[0]]
    for y in y_values[1:]:
        if y - deduped[-1] > 0.8:
            deduped.append(y)
        else:
            deduped[-1] = (deduped[-1] + y) / 2.0

    groups: list[list[float]] = [[deduped[0]]]
    for y in deduped[1:]:
        if 2.0 <= y - groups[-1][-1] <= 9.0:
            groups[-1].append(y)
        else:
            groups.append([y])

    return [(g[0] + g[-1]) / 2.0 for g in groups if len(g) == 5]


def _extract_maestro_time_signature_tokens(page: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """페이지에서 Maestro 폰트의 박자표 토큰(숫자 분수, C/¢)과 음자리표 좌표를 추출합니다."""
    digit_chars: list[dict[str, Any]] = []
    symbol_chars: list[dict[str, Any]] = []
    clef_chars: list[dict[str, Any]] = []

    raw = page.get_text("rawdict")
    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                font = str(span.get("font", ""))
                if "maestro" not in font.lower():
                    continue
                size = float(span.get("size", 0.0))
                if size < 10.5:
                    continue
                for ch in span.get("chars", []):
                    c = str(ch.get("c", ""))
                    bbox = ch.get("bbox")
                    if not bbox:
                        continue
                    x0, y0, x1, y1 = map(float, bbox)
                    rec = {
                        "char": c,
                        "size": size,
                        "x0": x0,
                        "y0": y0,
                        "x1": x1,
                        "y1": y1,
                        "x_center": (x0 + x1) / 2.0,
                        "y_center": (y0 + y1) / 2.0,
                        "width": x1 - x0,
                    }
                    if c in "0123456789":
                        digit_chars.append(rec)
                    elif c in {"c", "C"}:
                        symbol_chars.append(rec)
                    elif c in {"&", "?"}:
                        clef_chars.append(rec)

    # 같은 행에 붙어 있는 두 자리 숫자(예: 12/8의 '1','2')를 하나의 수로 병합
    digit_chars.sort(key=lambda d: (round(d["y_center"], 1), d["x0"]))
    number_tokens: list[dict[str, Any]] = []
    used_digits: set[int] = set()
    for i, d in enumerate(digit_chars):
        if i in used_digits:
            continue
        group = [d]
        used_digits.add(i)
        for j in range(i + 1, len(digit_chars)):
            if j in used_digits:
                continue
            cand = digit_chars[j]
            if (
                abs(cand["y_center"] - group[-1]["y_center"]) <= 2.5
                and -1.0 <= cand["x0"] - group[-1]["x1"] <= 3.5
                and abs(cand["size"] - group[-1]["size"]) <= 1.5
            ):
                group.append(cand)
                used_digits.add(j)
        text = "".join(item["char"] for item in group)
        x0 = min(item["x0"] for item in group)
        x1 = max(item["x1"] for item in group)
        number_tokens.append({
            "text": text,
            "value": int(text),
            "x0": x0,
            "x1": x1,
            "x_center": (x0 + x1) / 2.0,
            "y_center": sum(item["y_center"] for item in group) / len(group),
            "width": x1 - x0,
            "size": sum(item["size"] for item in group) / len(group),
        })

    # 위/아래로 쌓인 숫자 쌍(분자/분모)을 박자표로 매칭
    valid_denominators = {2, 4, 8, 16}
    pair_candidates: list[tuple[float, int, int]] = []
    for i, top in enumerate(number_tokens):
        if not (1 <= top["value"] <= 24):
            continue
        for j, bot in enumerate(number_tokens):
            if i == j or bot["value"] not in valid_denominators:
                continue
            dy = bot["y_center"] - top["y_center"]
            if not (3.0 <= dy <= max(20.0, top["size"] * 1.3)):
                continue
            dx = abs(bot["x_center"] - top["x_center"])
            max_dx = max(8.0, (top["width"] + bot["width"]) * 0.6)
            if dx > max_dx:
                continue
            score = dx + abs(dy - top["size"] * 0.5)
            pair_candidates.append((score, i, j))

    pair_candidates.sort(key=lambda item: item[0])
    paired_indices: set[int] = set()
    ts_tokens: list[dict[str, Any]] = []
    for _, i, j in pair_candidates:
        if i in paired_indices or j in paired_indices:
            continue
        paired_indices.add(i)
        paired_indices.add(j)
        top, bot = number_tokens[i], number_tokens[j]
        num, den = top["value"], bot["value"]
        beats = round(num * (4.0 / den), 6)
        ts_tokens.append({
            "x_center": (top["x_center"] + bot["x_center"]) / 2.0,
            "y_center": (top["y_center"] + bot["y_center"]) / 2.0,
            "beats": beats,
            "label": f"{num}/{den}",
        })

    # Common time ('c' = 4/4) 및 Cut time ('C' = 2/2) 추가
    for sym in symbol_chars:
        label = "4/4(C)" if sym["char"] == "c" else "2/2(¢)"
        ts_tokens.append({
            "x_center": sym["x_center"],
            "y_center": sym["y_center"],
            "beats": 4.0,
            "label": label,
        })

    return ts_tokens, clef_chars


def detect_meter_changes(pdf_path: Path, map_json_path: Path) -> tuple[dict[int, float], list[str]]:
    """PDF의 Maestro 박자표와 마디 경계(tab_measure_map.json)로 마디별 박자표를 자동 인식합니다."""
    if not map_json_path.is_file():
        return {1: 4.0}, []

    try:
        import pymupdf

        map_data = json.loads(map_json_path.read_text(encoding="utf-8"))
        measures = map_data.get("measures") or []
        if not measures:
            return {1: 4.0}, []

        measures_by_page_sys: dict[int, dict[int, list[dict[str, Any]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for m in measures:
            measures_by_page_sys[int(m["page_no"])][int(m["score_system_no"])].append(m)

        detected_by_measure: dict[int, tuple[float, str]] = {}

        with pymupdf.open(pdf_path) as doc:
            for page_no in sorted(measures_by_page_sys):
                if not (1 <= page_no <= len(doc)):
                    continue
                page = doc[page_no - 1]
                sys_map = measures_by_page_sys[page_no]
                sys_nos = sorted(sys_map)

                ts_tokens, clef_chars = _extract_maestro_time_signature_tokens(page)
                if not ts_tokens:
                    continue

                # 페이지 내 각 시스템(score_system_no)의 5선 보표 중심 Y좌표 결정
                staff_centers = _detect_five_line_staff_centers(page)
                sys_y_lookup: dict[int, float] = {}
                if len(staff_centers) == len(sys_nos):
                    for sys_no, yc in zip(sys_nos, staff_centers):
                        sys_y_lookup[sys_no] = yc
                else:
                    min_x0 = min(
                        float(m["x0"])
                        for sys_list in sys_map.values()
                        for m in sys_list
                    )
                    left_clefs = sorted(
                        (c for c in clef_chars if c["x0"] <= min_x0 + 40.0),
                        key=lambda c: c["y_center"],
                    )
                    clef_clusters: list[float] = []
                    for c in left_clefs:
                        if not clef_clusters or c["y_center"] - clef_clusters[-1] > 18.0:
                            clef_clusters.append(c["y_center"])
                    if len(clef_clusters) == len(sys_nos):
                        for sys_no, yc in zip(sys_nos, clef_clusters):
                            sys_y_lookup[sys_no] = yc

                if not sys_y_lookup:
                    continue

                for token in ts_tokens:
                    ty = float(token["y_center"])
                    tx = float(token["x_center"])
                    best_sys, best_y = min(
                        sys_y_lookup.items(),
                        key=lambda kv: abs(kv[1] - ty),
                    )
                    if abs(best_y - ty) > 28.0:
                        continue

                    sys_measures = sorted(sys_map[best_sys], key=lambda m: float(m["x0"]))
                    sys_right = max(float(m["x1"]) for m in sys_measures)
                    # 줄 끝 바깥 예고 박자표 제외
                    if tx >= sys_right - 2.0:
                        continue

                    target_measure = None
                    for m in sys_measures:
                        if float(m["x0"]) - 2.0 <= tx <= float(m["x1"]) + 2.0:
                            target_measure = m
                            break
                    if target_measure is None:
                        continue

                    mx0 = float(target_measure["x0"])
                    mx1 = float(target_measure["x1"])
                    if mx1 <= mx0:
                        continue
                    # 마디 오른쪽(55% 이후)에 찍힌 예고 박자표는 제외
                    ratio = (tx - mx0) / (mx1 - mx0)
                    if ratio > 0.55:
                        continue

                    m_no = int(target_measure["measure_no"])
                    detected_by_measure[m_no] = (float(token["beats"]), str(token["label"]))

        if not detected_by_measure:
            return {1: 4.0}, []

        changes: dict[int, float] = {}
        details: list[str] = []
        if 1 in detected_by_measure:
            first_beats, first_label = detected_by_measure[1]
            changes[1] = first_beats
            details.append(f"1마디 {first_label}")
        else:
            changes[1] = 4.0
            details.append("1마디 4/4(기본값)")

        prev_beats = changes[1]
        for m_no in sorted(detected_by_measure):
            if m_no == 1:
                continue
            beats, label = detected_by_measure[m_no]
            if abs(beats - prev_beats) > 1e-6:
                changes[m_no] = beats
                details.append(f"{m_no}마디 {label}")
                prev_beats = beats

        return changes, details
    except Exception as exc:
        print(f"박자표 자동 인식 중 예외가 발생해 기본값(1:4)을 사용합니다: {exc}")
        return {1: 4.0}, []


def resolve_pdf(raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = (PROJECT_ROOT / candidate).resolve()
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


def run_step(label: str, command: Sequence[str]) -> None:
    print("\n" + "=" * 76)
    print(f"[{label}]")
    print(" ".join(f'"{part}"' if " " in part else part for part in command))
    print("=" * 76, flush=True)
    result = subprocess.run(list(command), cwd=PROJECT_ROOT, check=False)
    if result.returncode != 0:
        raise PipelineError(
            f"{label} 단계가 종료 코드 {result.returncode}로 실패했습니다. "
            "위 단계의 오류 내용을 확인하세요."
        )


def write_manifest(paths: dict[str, Path], manifest: dict) -> None:
    paths["project_dir"].mkdir(parents=True, exist_ok=True)
    temp = paths["manifest"].with_suffix(".json.tmp")
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(paths["manifest"])


def _manifest_artifact_path(raw_path: str | Path, project_dir: Path) -> Path:
    """Resolve an artifact path stored in a project manifest."""
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = project_dir / path
    return path.resolve()


def find_reusable_project(pdf_path: Path, args: argparse.Namespace) -> Path | None:
    """Return a complete project for this exact PDF, or None when analysis is needed."""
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
        artifact = _manifest_artifact_path(raw_path, project_dir)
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


def analyze_score(args: argparse.Namespace) -> Path:
    pdf_path = resolve_pdf(args.pdf)
    pdf_hash = sha256_file(pdf_path)
    bpm = detect_bpm(pdf_path, args.bpm)

    from youtube.music_database import initialize_database
    initialize_database(DATABASE_PATH)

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

    meter_preview = format_meter_changes(meter_changes) if meter_changes is not None else "(PDF에서 자동 인식)"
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
            "--database", str(DATABASE_PATH),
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
            "--database", str(DATABASE_PATH),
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
        "--database", str(DATABASE_PATH),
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

    # 기존 싱크 오프셋/앵커가 있다면 재분석 후에도 유지
    existing_offset = 0.0
    existing_anchors: list[dict[str, Any]] = []
    if paths["manifest"].is_file():
        try:
            old_manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
            existing_offset = float(old_manifest.get("audio_offset", 0.0))
            if isinstance(old_manifest.get("sync_anchors"), list):
                existing_anchors = old_manifest["sync_anchors"]
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass

    manifest = {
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
        "database": str(DATABASE_PATH),
        "paths": {
            "tab_timing": str(paths["tab_timing"] / "tab_timing.json"),
            "tab_map": str(paths["tab_mapping"] / "tab_measure_map.json"),
            "playback_map": str(paths["tab_rendering"] / "tab_playback_map.json"),
            "common_timeline": str(paths["timeline"] / "common_timeline.json"),
            "score_image": str(paths["score_image"]),
        },
    }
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


def load_project(project_arg: str) -> tuple[Path, dict]:
    candidate = Path(project_arg).expanduser()
    if not candidate.is_absolute():
        candidate = (PROJECT_ROOT / candidate).resolve()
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


def play_project(args: argparse.Namespace) -> int:
    project_dir, manifest = load_project(args.project)

    stored_paths = manifest.get("paths", {})
    required = {
        "pdf": manifest.get("source_pdf"),
        "timing": stored_paths.get("tab_timing"),
        "map": stored_paths.get("tab_map"),
        "playback_map": stored_paths.get("playback_map"),
        "score_image": stored_paths.get("score_image"),
        "timeline": stored_paths.get("common_timeline"),
    }
    for label, raw in required.items():
        if not raw or not Path(raw).is_file():
            raise FileNotFoundError(f"프로젝트의 {label} 파일을 찾을 수 없습니다: {raw}")

    from youtube.music_database import (
        get_project_video,
        initialize_database,
        save_project_video,
    )
    initialize_database(DATABASE_PATH)

    source_pdf = str(required["pdf"])
    score_hash = str(manifest.get("source_pdf_sha256") or "").strip().lower()
    if not score_hash:
        score_hash = sha256_file(Path(source_pdf))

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
        "--pdf", required["pdf"],
        "--timing", required["timing"],
        "--map", required["map"],
        "--playback-map", required["playback_map"],
        "--score-image", required["score_image"],
        "--timeline", required["timeline"],
        "--scale", str(manifest.get("render_scale", DEFAULT_SCALE)),
        "--offset", str(manifest.get("audio_offset", 0.0)),
        "--manifest", str(project_dir / "basssync_project.json"),
    ]
    print(f"프로젝트: {project_dir}")
    subprocess.run(command, cwd=PROJECT_ROOT, check=True)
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
        pdf_sha256=str(manifest.get("source_pdf_sha256") or sha256_file(Path(manifest["source_pdf"]))),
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
        pdf_path = Path(source_pdf).expanduser()
        if not pdf_path.is_absolute():
            pdf_path = (PROJECT_ROOT / pdf_path).resolve()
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


def add_analysis_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("pdf", help="분석할 PDF 악보 경로")
    parser.add_argument("--bpm", type=float, default=None, help="BPM 직접 지정 (미지정 시 PDF 텍스트에서 자동 추출)")
    parser.add_argument(
        "--meter-changes", type=parse_meter_changes, default=None,
        help="마디별 4분음표 박 수 수동 지정 (미지정 시 PDF 박자표 자동 인식). 예: 1:4,17:3,33:4",
    )
    parser.add_argument(
        "--no-tab-starts", default=None,
        help="TAB 오선이 없는 악보 시스템의 시작 마디. 예: 9,33,41 (미지정 시 자동 판별)",
    )
    parser.add_argument("--scale", type=float, default=DEFAULT_SCALE, help="악보 렌더링 배율")
    parser.add_argument("--rebuild-layout", action="store_true", help="기존 DB 레이아웃 캐시를 무시하고 재분석")
    parser.add_argument("--rebuild-render", action="store_true", help="일반 악보 베이스 캐시를 무시하고 재렌더링")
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

    play_parser = subparsers.add_parser("play", help="연결된 영상은 바로 재생하고, 미연결이면 검색·저장 후 재생")
    play_parser.add_argument("project", help="projects 폴더의 프로젝트 이름/경로 또는 basssync_project.json")
    play_parser.add_argument(
        "video_id", nargs="?", default=None,
        help="YouTube 영상 ID (지정하면 DB에 저장, 생략하면 DB에서 자동 조회)",
    )

    run_parser = subparsers.add_parser(
        "run",
        help="분석 결과가 있으면 재사용하고, 없으면 분석한 뒤 연결 영상 재생",
    )
    add_analysis_arguments(run_parser)
    run_parser.add_argument(
        "video_id", nargs="?", default=None,
        help="YouTube 영상 ID (지정하면 DB에 저장, 생략하면 기존 연결 조회)",
    )

    set_video_parser = subparsers.add_parser(
        "set-video", help="프로젝트에 연결된 YouTube 영상 ID만 변경하고 DB에 저장"
    )
    set_video_parser.add_argument(
        "project", help="projects 폴더의 프로젝트 이름/경로 또는 basssync_project.json"
    )
    set_video_parser.add_argument("video_id", help="새 YouTube 영상 ID (11자리)")

    search_parser = subparsers.add_parser(
        "search", help="프로젝트의 아티스트/곡 제목으로 YouTube를 검색하고 재생"
    )
    search_parser.add_argument(
        "project", help="projects 폴더의 프로젝트 이름/경로 또는 basssync_project.json"
    )
    search_parser.add_argument(
        "--query", default=None, help="YouTube 검색어 직접 지정 (기본: PDF에서 추출한 아티스트+곡 제목)"
    )
    search_parser.add_argument(
        "--max-results", type=int, default=10, help="검색 결과 개수 (1~50)"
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

    project_dir = analyze_score(args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PipelineError, FileNotFoundError, ValueError, RuntimeError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        print(f"\n[BassSync 오류] {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)