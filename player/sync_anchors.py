from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

from common.io import write_json_atomic

DEFAULT_VOLUME_PERCENT = 100


def format_mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    return f"{minutes:02d}:{secs:02d}"


def slider_percent_to_linear_volume(percent: int) -> float:
    """0~100 슬라이더 값을 청감에 자연스러운 0.0~1.0 선형 음량으로 변환합니다."""
    clamped = max(0, min(100, int(percent)))
    if clamped == 0:
        return 0.0
    if clamped == 100:
        return 1.0
    return float((clamped / 100.0) ** 2)


def find_first_lyric_anchor(timeline_path: Path | None) -> dict[str, Any] | None:
    """common_timeline.json에서 첫 번째 활성 가사의 악보 시작 시간과 텍스트를 찾습니다."""
    if timeline_path is None or not timeline_path.is_file():
        return None
    try:
        data = json.loads(timeline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    candidates: list[tuple[float, int | None, str]] = []

    def _extract_time(item: dict[str, Any]) -> float | None:
        for key in ("playback_onset_seconds", "onset_seconds", "start_seconds", "time_seconds"):
            val = item.get(key)
            if val is not None:
                try:
                    fval = float(val)
                    if math.isfinite(fval):
                        return fval
                except (TypeError, ValueError):
                    pass
        return None

    def _extract_text(item: dict[str, Any]) -> str:
        for key in ("text", "lyric", "char", "syllable"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    raw_lyrics = data.get("lyric_occurrences")
    if isinstance(raw_lyrics, list):
        for item in raw_lyrics:
            if not isinstance(item, dict):
                continue
            if item.get("is_active") is False or item.get("active") is False:
                continue
            t = _extract_time(item)
            txt = _extract_text(item)
            if t is not None and txt:
                m_no = item.get("measure_no")
                candidates.append((t, int(m_no) if m_no is not None else None, txt))

    if not candidates and isinstance(data.get("measure_visits"), list):
        for visit in data["measure_visits"]:
            if not isinstance(visit, dict):
                continue
            m_no = visit.get("measure_no")
            vocal = visit.get("vocal") or {}
            lyric_list = vocal.get("lyrics") or visit.get("lyrics") or []
            for item in lyric_list:
                if not isinstance(item, dict):
                    continue
                if item.get("is_active") is False or item.get("active") is False:
                    continue
                t = _extract_time(item)
                txt = _extract_text(item)
                if t is not None and txt:
                    candidates.append((t, int(m_no) if m_no is not None else None, txt))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0])
    first_time, first_measure, _ = candidates[0]
    preview = "".join(c[2] for c in candidates[:8])
    return {
        "time": first_time,
        "measure_no": first_measure,
        "preview": preview,
    }


def load_sync_anchors_from_manifest(manifest_path: Path | None) -> list[dict[str, Any]]:
    if manifest_path is None or not manifest_path.is_file():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw = manifest.get("sync_anchors")
    if not isinstance(raw, list):
        return []
    anchors: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            audio = float(item["audio"])
            score = float(item["score"])
            if math.isfinite(audio) and math.isfinite(score):
                anchors.append({
                    "audio": round(audio, 4),
                    "score": round(score, 4),
                    "label": str(item.get("label", "")),
                })
        except (KeyError, TypeError, ValueError):
            continue
    anchors.sort(key=lambda x: (x["score"], x["audio"]))
    return anchors


def load_volume_from_manifest(manifest_path: Path | None) -> int:
    if manifest_path is None or not manifest_path.is_file():
        return DEFAULT_VOLUME_PERCENT
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw = manifest.get("audio_volume")
        if raw is None:
            return DEFAULT_VOLUME_PERCENT
        return max(0, min(100, int(round(float(raw)))))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return DEFAULT_VOLUME_PERCENT


class SyncAnchorManager:
    """오디오 시간과 악보 시간 사이의 단일 오프셋 및 다중 앵커 보간을 관리합니다."""

    def __init__(
        self,
        *,
        initial_offset: float = 0.0,
        initial_anchors: list[dict[str, Any]] | None = None,
        manifest_path: Path | None = None,
    ) -> None:
        self.audio_offset = float(initial_offset)
        self.anchors: list[dict[str, Any]] = list(initial_anchors or [])
        self.manifest_path = manifest_path

    def audio_to_score_time(self, audio_time: float) -> float:
        anchors = self.anchors
        if not anchors:
            return audio_time - self.audio_offset
        if len(anchors) == 1:
            return anchors[0]["score"] + (audio_time - anchors[0]["audio"])

        if audio_time <= anchors[0]["audio"]:
            return anchors[0]["score"] + (audio_time - anchors[0]["audio"])
        if audio_time >= anchors[-1]["audio"]:
            return anchors[-1]["score"] + (audio_time - anchors[-1]["audio"])

        for i in range(len(anchors) - 1):
            a0, s0 = anchors[i]["audio"], anchors[i]["score"]
            a1, s1 = anchors[i + 1]["audio"], anchors[i + 1]["score"]
            if a0 <= audio_time <= a1:
                if a1 - a0 <= 1e-6:
                    return s1
                ratio = (audio_time - a0) / (a1 - a0)
                return s0 + ratio * (s1 - s0)

        return audio_time - self.audio_offset

    def format_status(self) -> str:
        if not self.anchors:
            return f"단일 오프셋: {self.audio_offset:+.2f}s (앵커 0개)"
        parts = []
        for anchor in self.anchors:
            name = anchor["label"] if anchor["label"] else f"{anchor['score']:.1f}s"
            offset = anchor["audio"] - anchor["score"]
            parts.append(f"{name}({offset:+.2f}s)")
        return f"앵커 {len(self.anchors)}개: " + " → ".join(parts)

    def upsert(self, audio_sec: float, score_sec: float, label: str) -> None:
        audio_sec = round(float(audio_sec), 4)
        score_sec = round(float(score_sec), 4)
        updated = False
        for anchor in self.anchors:
            if abs(anchor["score"] - score_sec) <= 1.0:
                anchor["audio"] = audio_sec
                anchor["score"] = score_sec
                if label:
                    anchor["label"] = label
                updated = True
                break
        if not updated:
            self.anchors.append({"audio": audio_sec, "score": score_sec, "label": label})

        self.anchors.sort(key=lambda x: x["score"])
        print(
            f"앵커 저장: [{label}] 오디오 {audio_sec:.3f}s ↔ 악보 {score_sec:.3f}s "
            f"(오프셋 {audio_sec - score_sec:+.3f}s)"
        )

    def adjust_nearest(self, current_audio: float, delta: float) -> None:
        if not self.anchors:
            self.audio_offset = round(self.audio_offset + delta, 4)
            print(f"단일 오프셋 변경: {self.audio_offset:+.3f}s")
            return

        nearest = min(self.anchors, key=lambda a: abs(a["audio"] - current_audio))
        nearest["audio"] = round(nearest["audio"] + delta, 4)
        print(
            f"앵커 미세 조정 [{nearest['label']}]: "
            f"오디오 {nearest['audio']:.3f}s (오프셋 {nearest['audio'] - nearest['score']:+.3f}s)"
        )

    def reset_all(self) -> None:
        self.anchors.clear()
        self.audio_offset = 0.0
        print("모든 싱크 앵커 및 오프셋 초기화 완료")

    def save_to_manifest(self, *, volume_percent: int, is_muted: bool) -> None:
        if self.manifest_path is None or not self.manifest_path.is_file():
            return
        try:
            manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            manifest["audio_offset"] = round(self.audio_offset, 4)
            manifest["sync_anchors"] = self.anchors
            manifest["audio_volume"] = 0 if is_muted else int(volume_percent)
            write_json_atomic(self.manifest_path, manifest)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"설정 저장 실패: {exc}", file=sys.stderr)