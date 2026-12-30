from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from PySide6.QtGui import QPixmap

from common.io import read_json, sha256_file
from paths import CACHE_DIR


class BassSyncError(RuntimeError):
    """BassSync 실행에 필요한 악보/재생 데이터가 올바르지 않을 때 발생."""


def _read_player_json(path: Path, label: str) -> dict[str, Any]:
    try:
        return read_json(path, label)
    except RuntimeError as exc:
        raise BassSyncError(str(exc)) from exc


def load_score_metadata(pdf_path: Path, scale: float) -> tuple[Path, dict[str, Any]]:
    score_hash = sha256_file(pdf_path)
    scale_key = str(scale).replace(".", "_")
    metadata_path = CACHE_DIR / f"score_strip_{score_hash}_{scale_key}.json"
    metadata = _read_player_json(metadata_path, "전체 악보 좌표 metadata")

    if metadata.get("score_hash") != score_hash:
        raise BassSyncError("악보 좌표 metadata와 현재 PDF의 SHA-256이 일치하지 않습니다.")
    if abs(float(metadata.get("scale", -1)) - scale) > 1e-9:
        raise BassSyncError("악보 좌표 metadata의 렌더링 배율이 다릅니다.")

    raw_positions = metadata.get("measure_positions")
    if not isinstance(raw_positions, dict) or not raw_positions:
        raise BassSyncError("악보 좌표 metadata에 measure_positions가 없습니다.")

    positions: dict[str, dict[str, float]] = {}
    for key, value in raw_positions.items():
        if not isinstance(value, dict):
            raise BassSyncError(f"{key}마디 좌표 metadata가 올바르지 않습니다.")
        try:
            left = float(value["left"])
            right = float(value["right"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BassSyncError(f"{key}마디의 좌우 좌표를 읽을 수 없습니다.") from exc
        if not math.isfinite(left) or not math.isfinite(right) or right <= left:
            raise BassSyncError(f"{key}마디의 좌우 좌표가 유효하지 않습니다.")
        positions[str(int(key))] = {"left": left, "right": right}

    expected = [str(number) for number in range(1, len(positions) + 1)]
    if sorted(positions, key=int) != expected:
        raise BassSyncError("악보 좌표 metadata의 마디 번호가 연속적이지 않습니다.")

    metadata["measure_positions"] = positions
    return metadata_path, metadata


def load_playback_map(
    path: Path,
    pdf_path: Path,
    image_width: int,
    image_height: int,
) -> dict[str, Any]:
    data = _read_player_json(path, "TAB 재생 연결")

    if data.get("purpose") != "playback_time_to_tab_event_coordinates":
        raise BassSyncError("tab_playback_map.json의 목적/형식이 예상과 다릅니다.")
    if data.get("coordinate_space") != "score_strip_pixel":
        raise BassSyncError("TAB 재생 좌표가 score_strip_pixel 형식이 아닙니다.")

    source_pdf = str(data.get("source_pdf", "")).strip()
    if source_pdf and Path(source_pdf).name.lower() != pdf_path.name.lower():
        raise BassSyncError(
            "TAB 재생 연결 JSON의 원본 PDF 파일명이 현재 PDF와 다릅니다.\n"
            f"JSON: {Path(source_pdf).name}\n현재: {pdf_path.name}"
        )

    image_info = data.get("image", {})
    if (
        int(image_info.get("width", -1)) != image_width
        or int(image_info.get("height", -1)) != image_height
    ):
        raise BassSyncError(
            "TAB 재생 좌표와 전체 악보 이미지 크기가 다릅니다.\n"
            f"재생 좌표: {image_info.get('width')} x {image_info.get('height')}\n"
            f"악보 이미지: {image_width} x {image_height}"
        )

    events_by_id = data.get("events_by_id")
    measures_by_no = data.get("measures_by_no")
    if not isinstance(events_by_id, dict) or not isinstance(measures_by_no, dict):
        raise BassSyncError("재생 연결 JSON에 events_by_id 또는 measures_by_no가 없습니다.")

    return data


def load_score_pixmaps(score_image_path: Path) -> tuple[QPixmap, dict[int, QPixmap]]:
    """기본 악보 이미지와 다중 회차(<2x> 등) 이미지를 함께 로드합니다."""
    base_pixmap = QPixmap(str(score_image_path))
    if base_pixmap.isNull():
        raise BassSyncError(f"전체 악보 이미지를 읽지 못했습니다: {score_image_path}")

    alt_pixmaps: dict[int, QPixmap] = {}
    pattern = f"{score_image_path.stem}_pass*{score_image_path.suffix}"
    for alt_path in sorted(score_image_path.parent.glob(pattern)):
        pass_str = alt_path.stem.rsplit("_pass", 1)[-1]
        if pass_str.isdigit():
            pixmap = QPixmap(str(alt_path))
            if not pixmap.isNull() and pixmap.size() == base_pixmap.size():
                alt_pixmaps[int(pass_str)] = pixmap

    return base_pixmap, alt_pixmaps