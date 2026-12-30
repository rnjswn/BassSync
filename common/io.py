from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any


def sha256_file(path: Path) -> str:
    """파일의 SHA-256 해시를 16진수 문자열로 반환합니다."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_slug(value: str, max_length: int = 70) -> str:
    """파일·폴더명으로 안전한 슬러그 문자열을 생성합니다."""
    cleaned = re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", value.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return cleaned[:max_length] or "score"


def read_json(path: Path, label: str = "JSON") -> dict[str, Any]:
    """JSON 파일을 읽어 최상위가 dict인지 검증한 뒤 반환합니다."""
    if not path.exists():
        raise FileNotFoundError(f"{label} 파일을 찾을 수 없습니다:\n{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} JSON을 읽지 못했습니다: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{label} JSON의 최상위 구조가 객체가 아닙니다.")
    return data


def write_json_atomic(path: Path, payload: Any) -> None:
    """임시 파일에 먼저 기록한 뒤 교체해 JSON 파일 손상을 방지합니다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f"{path.suffix}.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)