from __future__ import annotations

import hashlib
import json
import math
import sqlite3

from bisect import bisect_right
from pathlib import Path
from typing import Any
from paths import DB_PATH

class TimingDataError(RuntimeError):
    """타이밍 및 마디 매핑 데이터를 안전하게 연결할 수 없을 때 발생."""


class TimingData:
    """TAB/보컬 타이밍과 반복이 반영된 공통 재생 타임라인을 조회한다.

    기본 동작:
      - common_timeline.json이 있으면 실제 재생 순서(반복/엔딩 포함)를 사용한다.
      - common_timeline.json이 없으면 기존 TAB 인쇄 마디 순서 방식으로 동작한다.

    기존 생성자 인자는 유지했고, 마지막에 common_timeline_json_path를 선택적으로
    추가했다. PDF 좌표는 PDF point이며, 렌더링 영역은 render_scale을 적용한 픽셀이다.
    """

    def __init__(
        self,
        pdf_path: str | Path,
        timing_json_path: str | Path,
        map_json_path: str | Path,
        render_scale: float = 2.0,
        common_timeline_json_path: str | Path | None = None,
    ) -> None:
        # ----------------------------------------------------
        # 1. 기본 경로 및 설정
        # ----------------------------------------------------
        self.pdf_path = Path(pdf_path).expanduser().resolve()
        self.timing_json_path = Path(timing_json_path).expanduser().resolve()
        self.map_json_path = Path(map_json_path).expanduser().resolve()
        self.render_scale = float(render_scale)

        if not math.isfinite(self.render_scale) or self.render_scale <= 0:
            raise TimingDataError("PDF 렌더링 배율은 0보다 커야 합니다.")

        # 사용자가 경로를 지정하지 않으면 프로젝트 기본 위치를 자동 탐색한다.
        # 예: <project_root>\\tab_timing\tab_timing.json -> <project_root>\\score_timeline\common_timeline.json
        if common_timeline_json_path is None:
            inferred = (
                self.timing_json_path.parent.parent
                / "score_timeline"
                / "common_timeline.json"
            )
            self.common_timeline_path = inferred.resolve()
        else:
            self.common_timeline_path = (
                Path(common_timeline_json_path).expanduser().resolve()
            )

        # ----------------------------------------------------
        # 2. 필수 파일 확인
        # ----------------------------------------------------
        for path, label in (
            (self.pdf_path, "PDF"),
            (self.timing_json_path, "TAB 타이밍 JSON"),
            (self.map_json_path, "TAB 마디 매핑 JSON"),
        ):
            if not path.exists():
                raise FileNotFoundError(f"{label} 파일을 찾을 수 없습니다.\n{path}")

        # ----------------------------------------------------
        # 3. 기존 TAB 데이터 읽기
        # ----------------------------------------------------
        self.timing = self._read_json(self.timing_json_path, "TAB 타이밍 JSON")
        self.measure_map = self._read_json(self.map_json_path, "TAB 마디 매핑 JSON")

        if not isinstance(self.timing, dict):
            raise TimingDataError("TAB 타이밍 JSON 구조가 올바르지 않습니다.")
        if not isinstance(self.measure_map, dict):
            raise TimingDataError("TAB 마디 매핑 JSON 구조가 올바르지 않습니다.")

        # ----------------------------------------------------
        # 4. 공통 타임라인 읽기 (있으면 필수 검증 후 활성화)
        # ----------------------------------------------------
        self.common_timeline: dict[str, Any] | None = None
        self.uses_common_timeline = False

        if self.common_timeline_path.exists():
            loaded = self._read_json(
                self.common_timeline_path,
                "공통 재생 타임라인 JSON",
            )
            if not isinstance(loaded, dict):
                raise TimingDataError("공통 재생 타임라인 JSON 구조가 올바르지 않습니다.")
            self.common_timeline = loaded
            self.uses_common_timeline = True

        # ----------------------------------------------------
        # 5. 원본 PDF와 입력 JSON 검증
        # ----------------------------------------------------
        self._validate_source_files()

        # ----------------------------------------------------
        # 6. BPM 및 박자 단위 시간
        # ----------------------------------------------------
        self.sec_per_beat = self._get_seconds_per_beat()

        # ----------------------------------------------------
        # 7. 인쇄 마디 인덱스
        # ----------------------------------------------------
        timing_measures = self.timing.get("measures", [])
        map_measures = self.measure_map.get("measures", [])

        if not isinstance(timing_measures, list) or not isinstance(map_measures, list):
            raise TimingDataError("타이밍/마디 매핑 JSON의 measures가 배열이 아닙니다.")

        try:
            self.timing_measures = {
                int(item["measure_no"]): item for item in timing_measures
            }
            self.map_measures = {
                int(item["measure_no"]): item for item in map_measures
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise TimingDataError(f"마디 번호 인덱스를 만들 수 없습니다: {exc}") from exc

        # ----------------------------------------------------
        # 8. 원본 TAB 이벤트 ID 조회 테이블
        # ----------------------------------------------------
        self.event_by_id: dict[str, dict[str, Any]] = {}
        for measure in map_measures:
            for event in measure.get("events", []):
                event_id = str(event.get("event_id", ""))
                if event_id:
                    self.event_by_id[event_id] = event

        # ----------------------------------------------------
        # 9. 인쇄 마디 번호 검증
        # ----------------------------------------------------
        self.measure_count = int(self.timing.get("measure_count", 0))
        if self.measure_count <= 0:
            raise TimingDataError("TAB 타이밍 JSON에 전체 마디 수가 없습니다.")

        expected = set(range(1, self.measure_count + 1))
        if set(self.timing_measures) != expected:
            raise TimingDataError(
                "TAB 타이밍 JSON의 마디 번호가 1부터 연속적이지 않습니다."
            )
        if set(self.map_measures) != expected:
            raise TimingDataError(
                "TAB 마디 매핑 JSON의 마디 번호가 타이밍 JSON과 일치하지 않습니다."
            )

        # ----------------------------------------------------
        # 10. 기존 인쇄 순서 시간 검색 인덱스 (호환 모드)
        # ----------------------------------------------------
        self._ordered_measure_numbers = sorted(self.timing_measures)
        self._measure_start_seconds = [
            float(self.timing_measures[number]["start_seconds"])
            for number in self._ordered_measure_numbers
        ]
        self._validate_strictly_increasing(
            self._measure_start_seconds,
            "TAB 인쇄 마디 시작 시간",
        )

        # ----------------------------------------------------
        # 11. 공통 타임라인 방문 인덱스
        # ----------------------------------------------------
        self.measure_visits: list[dict[str, Any]] = []
        self._visit_start_seconds: list[float] = []
        self._visit_end_seconds: list[float] = []
        self._visit_by_sequence: dict[int, dict[str, Any]] = {}
        self._first_visit_by_measure: dict[int, dict[str, Any]] = {}
        self._tab_occurrences_by_sequence: dict[int, list[dict[str, Any]]] = {}
        self._vocal_notes_by_sequence: dict[int, list[dict[str, Any]]] = {}
        self._vocal_rests_by_sequence: dict[int, list[dict[str, Any]]] = {}
        self._lyrics_by_sequence: dict[int, list[dict[str, Any]]] = {}

        if self.common_timeline is not None:
            self._initialize_common_timeline()

        # ----------------------------------------------------
        # 12. 인쇄 마디의 PDF 렌더링 영역 생성
        # ----------------------------------------------------
        self.regions = self._build_measure_regions()
        self.region_by_measure = {
            int(region["measure_no"]): region for region in self.regions
        }

    # ========================================================
    # 공통 유틸리티
    # ========================================================

    @staticmethod
    def _read_json(path: Path, label: str) -> dict[str, Any] | list[Any]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TimingDataError(f"{label}을 읽을 수 없습니다: {exc}") from exc

    @staticmethod
    def _validate_strictly_increasing(values: list[float], label: str) -> None:
        if any(not math.isfinite(value) for value in values):
            raise TimingDataError(f"{label}에 유효하지 않은 값이 있습니다.")
        if any(current <= previous for previous, current in zip(values, values[1:])):
            raise TimingDataError(f"{label}이 엄격한 오름차순이 아닙니다.")

    @staticmethod
    def _index_occurrences(
        rows: list[dict[str, Any]],
        label: str,
    ) -> dict[int, list[dict[str, Any]]]:
        result: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            try:
                sequence = int(row["sequence_index"])
            except (KeyError, TypeError, ValueError) as exc:
                raise TimingDataError(
                    f"공통 타임라인의 {label}에 sequence_index가 없습니다."
                ) from exc
            result.setdefault(sequence, []).append(row)
        return result

    def _get_seconds_per_beat(self) -> float:
        value = float(self.timing.get("seconds_per_quarter_beat", 0.0) or 0.0)
        if math.isfinite(value) and value > 0:
            return value

        bpm = float(self.timing.get("tempo_bpm", 0.0) or 0.0)
        if not math.isfinite(bpm) or bpm <= 0:
            raise TimingDataError("TAB 타이밍 JSON에 유효한 BPM 정보가 없습니다.")
        return 60.0 / bpm

    # ========================================================
    # PDF 및 JSON 원본 검증
    # ========================================================

    def _calculate_pdf_sha256(self) -> str:
        digest = hashlib.sha256()
        with self.pdf_path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest().lower()

    def _validate_source_files(self) -> None:
        pdf_name = self.pdf_path.name
        timing_pdf = Path(str(self.timing.get("source_pdf", ""))).name
        map_pdf = Path(str(self.measure_map.get("source_pdf", ""))).name

        if timing_pdf and timing_pdf != pdf_name:
            raise TimingDataError(
                "TAB 타이밍 JSON과 선택한 PDF의 파일명이 다릅니다.\n"
                f"타이밍 JSON: {timing_pdf}\n선택한 PDF: {pdf_name}"
            )
        if map_pdf and map_pdf != pdf_name:
            raise TimingDataError(
                "TAB 마디 매핑 JSON과 선택한 PDF의 파일명이 다릅니다.\n"
                f"마디 매핑 JSON: {map_pdf}\n선택한 PDF: {pdf_name}"
            )

        expected_hash = str(
            self.measure_map.get(
                "pdf_sha256",
                self.measure_map.get("source_pdf_sha256", ""),
            )
        ).strip().lower()
        common_hash = ""
        if self.common_timeline is not None:
            common_hash = str(
                self.common_timeline.get("source_pdf_sha256", "")
            ).strip().lower()

        actual_hash: str | None = None
        if expected_hash or common_hash:
            actual_hash = self._calculate_pdf_sha256()

        if expected_hash and actual_hash != expected_hash:
            raise TimingDataError(
                "현재 PDF와 TAB 마디 매핑 JSON의 SHA-256이 다릅니다. "
                "다른 PDF의 좌표를 잘못 적용하지 않도록 연결을 중단했습니다."
            )
        if common_hash and actual_hash != common_hash:
            raise TimingDataError(
                "현재 PDF와 공통 타임라인 JSON의 SHA-256이 다릅니다. "
                "다른 PDF에서 생성한 타임라인을 적용할 수 없습니다."
            )

        if self.common_timeline is not None:
            common_pdf = Path(str(self.common_timeline.get("source_pdf", ""))).name
            if common_pdf and common_pdf != pdf_name:
                raise TimingDataError(
                    "공통 타임라인 JSON과 선택한 PDF의 파일명이 다릅니다.\n"
                    f"공통 타임라인: {common_pdf}\n선택한 PDF: {pdf_name}"
                )

    # ========================================================
    # 공통 타임라인 검증 및 인덱싱
    # ========================================================

    def _initialize_common_timeline(self) -> None:
        assert self.common_timeline is not None
        common = self.common_timeline

        try:
            common_bpm = float(common["tempo_bpm"])
            common_sec_per_beat = float(common["seconds_per_quarter_beat"])
            printed_count = int(common["printed_measure_count"])
            visits = common["measure_visits"]
        except (KeyError, TypeError, ValueError) as exc:
            raise TimingDataError(
                f"공통 타임라인에 필수 메타데이터가 없습니다: {exc}"
            ) from exc

        timing_bpm = float(self.timing.get("tempo_bpm", 0.0) or 0.0)
        if timing_bpm > 0 and not math.isclose(
            common_bpm, timing_bpm, rel_tol=0.0, abs_tol=1e-6
        ):
            raise TimingDataError(
                f"공통 타임라인 BPM({common_bpm})과 TAB 타이밍 BPM({timing_bpm})이 다릅니다."
            )
        if not math.isclose(
            common_sec_per_beat, self.sec_per_beat, rel_tol=0.0, abs_tol=1e-6
        ):
            raise TimingDataError(
                "공통 타임라인과 TAB 타이밍 JSON의 초/박자 값이 다릅니다."
            )
        if printed_count != self.measure_count:
            raise TimingDataError(
                "공통 타임라인의 인쇄 마디 수와 TAB 타이밍의 마디 수가 다릅니다."
            )
        if not isinstance(visits, list) or not visits:
            raise TimingDataError("공통 타임라인의 measure_visits가 비어 있거나 배열이 아닙니다.")

        expected_sequences = list(range(1, len(visits) + 1))
        actual_sequences: list[int] = []
        start_seconds: list[float] = []
        end_seconds: list[float] = []
        visited_measures: set[int] = set()

        for visit in visits:
            try:
                sequence = int(visit["sequence_index"])
                measure_no = int(visit["measure_no"])
                start = float(visit["start_seconds"])
                duration = float(visit["duration_seconds"])
                end = float(visit.get("end_seconds", start + duration))
            except (KeyError, TypeError, ValueError) as exc:
                raise TimingDataError(
                    f"공통 타임라인의 마디 방문 정보가 잘못되었습니다: {exc}"
                ) from exc

            if measure_no not in self.timing_measures or measure_no not in self.map_measures:
                raise TimingDataError(
                    f"공통 타임라인이 존재하지 않는 인쇄 마디를 참조합니다: {measure_no}"
                )
            if not all(math.isfinite(v) for v in (start, duration, end)):
                raise TimingDataError("공통 타임라인에 유효하지 않은 재생 시간이 있습니다.")
            if duration <= 0 or end <= start:
                raise TimingDataError(
                    f"재생 순서 {sequence}의 마디 길이가 0 이하입니다."
                )
            if not math.isclose(end, start + duration, rel_tol=0.0, abs_tol=1e-5):
                raise TimingDataError(
                    f"재생 순서 {sequence}의 end_seconds와 duration_seconds가 일치하지 않습니다."
                )

            actual_sequences.append(sequence)
            start_seconds.append(start)
            end_seconds.append(end)
            visited_measures.add(measure_no)

        if actual_sequences != expected_sequences:
            raise TimingDataError(
                "공통 타임라인 sequence_index가 1부터 연속적이지 않습니다."
            )
        self._validate_strictly_increasing(start_seconds, "공통 타임라인 마디 시작 시간")

        # 재생 시간 구간에 공백이나 중첩이 없는지 검사한다.
        for index in range(1, len(visits)):
            if not math.isclose(
                start_seconds[index], end_seconds[index - 1],
                rel_tol=0.0, abs_tol=1e-5,
            ):
                raise TimingDataError(
                    f"재생 순서 {index}와 {index + 1} 사이에 시간 공백 또는 중첩이 있습니다."
                )

        expected_measures = set(range(1, self.measure_count + 1))
        if visited_measures != expected_measures:
            missing = sorted(expected_measures - visited_measures)
            raise TimingDataError(
                f"공통 타임라인에서 방문하지 않은 인쇄 마디가 있습니다: {missing}"
            )

        total_seconds = float(common.get("total_playback_seconds", end_seconds[-1]))
        if not math.isclose(total_seconds, end_seconds[-1], rel_tol=0.0, abs_tol=1e-4):
            raise TimingDataError(
                "공통 타임라인의 전체 재생 길이와 마지막 마디 종료 시간이 다릅니다."
            )

        self.measure_visits = visits
        self._visit_start_seconds = start_seconds
        self._visit_end_seconds = end_seconds

        for visit in visits:
            sequence = int(visit["sequence_index"])
            measure_no = int(visit["measure_no"])
            self._visit_by_sequence[sequence] = visit
            self._first_visit_by_measure.setdefault(measure_no, visit)

        self._tab_occurrences_by_sequence = self._index_occurrences(
            common.get("tab_event_occurrences", []), "tab_event_occurrences"
        )
        self._vocal_notes_by_sequence = self._index_occurrences(
            common.get("vocal_note_occurrences", []), "vocal_note_occurrences"
        )
        self._vocal_rests_by_sequence = self._index_occurrences(
            common.get("vocal_rest_occurrences", []), "vocal_rest_occurrences"
        )
        self._lyrics_by_sequence = self._index_occurrences(
            common.get("lyric_occurrences", []), "lyric_occurrences"
        )

        expected_visit_count = int(common.get("playback_measure_visit_count", len(visits)))
        if expected_visit_count != len(visits):
            raise TimingDataError(
                "playback_measure_visit_count와 실제 measure_visits 개수가 다릅니다."
            )

    # ========================================================
    # 데이터베이스 경로 탐색
    # ========================================================

    def _find_database_path(self) -> Path:
        raw = str(self.measure_map.get("database", "")).strip()
        candidates: list[Path] = []
        if raw:
            raw_path = Path(raw)
            if not raw_path.is_absolute():
                raw_path = self.pdf_path.parent.parent / raw_path
            candidates.append(raw_path)

        # <project_root>\\scores\score.pdf -> <project_root>\\basssync.db
        candidates.append(self.pdf_path.parent.parent / "basssync.db")
        candidates.insert(0, DB_PATH)
        candidates.append(self.pdf_path.parent / "basssync.db")

        for candidate in candidates:
            try:
                if candidate.exists():
                    return candidate.resolve()
            except OSError:
                continue

        raise FileNotFoundError(
            "시스템 세로 영역을 가져올 basssync.db를 찾지 못했습니다.\n"
            "기본 위치: PDF가 있는 폴더의 상위 폴더\\basssync.db"
        )

    # ========================================================
    # DB에서 악보 시스템 좌표 가져오기
    # ========================================================

    def _load_system_bounds(self) -> dict[tuple[int, int], tuple[float, float]]:
        database_path = self._find_database_path()
        layout_id = self.measure_map.get("layout_id")
        if layout_id is None:
            raise TimingDataError("TAB 마디 매핑 JSON에 layout_id가 없습니다.")

        try:
            with sqlite3.connect(str(database_path)) as conn:
                rows = conn.execute(
                    """
                    SELECT page_no, system_no, y0, y1
                    FROM score_systems
                    WHERE layout_id = ?
                    ORDER BY page_no, system_no
                    """,
                    (int(layout_id),),
                ).fetchall()
        except sqlite3.Error as exc:
            raise TimingDataError(
                f"basssync.db에서 score_systems 좌표를 읽지 못했습니다: {exc}"
            ) from exc

        bounds: dict[tuple[int, int], tuple[float, float]] = {}
        for page_no, system_no, y0, y1 in rows:
            top = float(y0)
            bottom = float(y1)
            if bottom <= top:
                raise TimingDataError(
                    f"페이지 {page_no}, 시스템 {system_no}의 세로 좌표가 잘못되었습니다."
                )
            bounds[(int(page_no), int(system_no))] = (top, bottom)

        required = {
            (int(item["page_no"]), int(item["score_system_no"]))
            for item in self.measure_map.get("measures", [])
        }
        missing = sorted(required - set(bounds))
        if missing:
            raise TimingDataError(
                "DB에서 다음 악보 시스템의 세로 좌표를 찾지 못했습니다: "
                + ", ".join(f"p{page}/s{system}" for page, system in missing)
            )
        return bounds

    # ========================================================
    # 마디별 PDF 렌더링 영역 생성
    # ========================================================

    def _build_measure_regions(self) -> list[dict[str, Any]]:
        system_bounds = self._load_system_bounds()
        regions: list[dict[str, Any]] = []

        for measure_no in range(1, self.measure_count + 1):
            mapped = self.map_measures[measure_no]
            timing = self.timing_measures[measure_no]
            page_no = int(mapped["page_no"])
            system_no = int(mapped["score_system_no"])
            y0_pt, y1_pt = system_bounds[(page_no, system_no)]
            x0_pt = float(mapped["x0"])
            x1_pt = float(mapped["x1"])

            if x1_pt <= x0_pt:
                raise TimingDataError(f"{measure_no}마디의 좌표 범위가 잘못되었습니다.")

            scale = self.render_scale
            rect = [
                int(round(x0_pt * scale)),
                int(round(y0_pt * scale)),
                int(round((x1_pt - x0_pt) * scale)),
                int(round((y1_pt - y0_pt) * scale)),
            ]
            if rect[2] <= 0 or rect[3] <= 0:
                raise TimingDataError(f"{measure_no}마디의 렌더링 영역이 비어 있습니다.")

            has_tab_staff_value = timing.get("has_tab_staff")
            has_tab_staff = (
                bool(has_tab_staff_value)
                if has_tab_staff_value is not None else None
            )

            first_visit = self._first_visit_by_measure.get(measure_no)
            if first_visit is not None:
                first_playback_start = float(first_visit["start_seconds"])
            else:
                first_playback_start = float(timing["start_seconds"])

            regions.append({
                "measure_no": measure_no,
                "page": page_no - 1,
                "rect": rect,
                # 반복이 있는 경우 해당 인쇄 마디가 처음 등장하는 실제 재생 시간
                "start_time": first_playback_start,
                "timing_start_seconds": float(timing["start_seconds"]),
                "first_playback_start_seconds": first_playback_start,
                "time_signature_beats": float(timing["time_signature_beats"]),
                "timing_status": str(timing.get("timing_status", "unknown")),
                "has_tab_staff": has_tab_staff,
            })
        return regions

    # ========================================================
    # 인쇄 마디의 리듬 슬롯 조회 (기존 API 유지)
    # ========================================================

    def get_active_items(
        self,
        measure_no: int,
        seconds_from_measure_start: float,
    ) -> list[dict[str, Any]]:
        """마디 시작 이후 경과 시간으로 TAB 음표/쉼표 슬롯을 조회한다.

        동일한 인쇄 마디가 반복되어도 마디 내부 리듬은 동일하므로 이 API는 유지한다.
        반복별 절대 재생 시간은 get_playback_state()가 common timeline에서 처리한다.
        """
        measure = self.timing_measures.get(int(measure_no))
        if measure is None:
            return []

        elapsed = float(seconds_from_measure_start)
        if not math.isfinite(elapsed):
            raise ValueError("마디 시작 이후 경과 시간이 유효하지 않습니다.")
        if elapsed < 0:
            return []

        local_beats = elapsed / self.sec_per_beat
        active: list[dict[str, Any]] = []
        for item in measure.get("items", []):
            onset = float(item.get("onset_beat", 0.0) or 0.0)
            duration = float(item.get("duration_beats", 0.0) or 0.0)
            if duration <= 0:
                continue
            if onset - 1e-7 <= local_beats < onset + duration - 1e-7:
                active.append(item)
        return active

    # ========================================================
    # 이벤트 ID 조회
    # ========================================================

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        return self.event_by_id.get(str(event_id))

    def get_measure_event_records(
        self,
        measure_no: int,
        event_ids: list[str],
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for event_id in event_ids:
            event = self.get_event(event_id)
            if (
                event is not None
                and int(event.get("measure_no", measure_no)) == int(measure_no)
            ):
                result.append(event)
        return result

    # ========================================================
    # 실제 재생 방문 탐색
    # ========================================================

    def get_current_measure_visit(
        self,
        audio_seconds: float,
    ) -> dict[str, Any] | None:
        """공통 타임라인에서 현재 재생 중인 마디 방문 레코드를 반환한다.

        반복되는 동일 인쇄 마디도 sequence_index/pass_no로 구분한다.
        공통 타임라인이 없으면 None을 반환한다.
        """
        if not self.uses_common_timeline:
            return None

        seconds = float(audio_seconds)
        if not math.isfinite(seconds):
            raise ValueError("재생 시간이 유효하지 않습니다.")
        if seconds < 0:
            raise ValueError("재생 시간은 음수일 수 없습니다.")

        index = bisect_right(self._visit_start_seconds, seconds) - 1
        if index < 0:
            return None
        if seconds >= self._visit_end_seconds[index] - 1e-9:
            return None
        return self.measure_visits[index]

    def get_current_measure(self, audio_seconds: float) -> int | None:
        """재생 시간에 해당하는 인쇄 마디 번호를 반환한다.

        common_timeline.json이 있으면 85회 실제 마디 방문 순서를 사용한다.
        없으면 이전 버전처럼 TAB 인쇄 순서 타이밍을 사용한다.
        """
        seconds = float(audio_seconds)
        if not math.isfinite(seconds):
            raise ValueError("재생 시간이 유효하지 않습니다.")
        if seconds < 0:
            raise ValueError("재생 시간은 음수일 수 없습니다.")

        if self.uses_common_timeline:
            visit = self.get_current_measure_visit(seconds)
            return int(visit["measure_no"]) if visit is not None else None

        index = bisect_right(self._measure_start_seconds, seconds) - 1
        if index < 0:
            return None

        measure_no = self._ordered_measure_numbers[index]
        if index == len(self._ordered_measure_numbers) - 1:
            measure = self.timing_measures[measure_no]
            measure_beats = float(
                measure.get(
                    "measure_duration_beats",
                    measure.get("time_signature_beats", 0),
                )
            )
            if not math.isfinite(measure_beats) or measure_beats <= 0:
                raise TimingDataError(f"{measure_no}마디의 길이가 올바르지 않습니다.")
            measure_end = self._measure_start_seconds[index] + measure_beats * self.sec_per_beat
            if seconds >= measure_end:
                return None
        return measure_no

    # ========================================================
    # 공통 타임라인 활성 이벤트 조회
    # ========================================================

    @staticmethod
    def _is_occurrence_active(
        occurrence: dict[str, Any],
        audio_seconds: float,
    ) -> bool:
        onset_value = occurrence.get("playback_onset_seconds")
        duration_value = occurrence.get("duration_seconds")
        if onset_value is None or duration_value is None:
            return False
        try:
            onset = float(onset_value)
            duration = float(duration_value)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(onset) or not math.isfinite(duration) or duration <= 0:
            return False
        return onset - 1e-7 <= audio_seconds < onset + duration - 1e-7

    def _get_active_lyrics(
        self,
        sequence_index: int,
        audio_seconds: float,
        visit_end_seconds: float,
    ) -> list[dict[str, Any]]:
        """현재 시점에 표시할 가사 문자(활성 대안 가사만)를 반환한다.

        가사 문자의 표시 구간은 같은 가사 행에서 다음 문자의 onset 직전까지다.
        같은 onset에 배치된 복수 문자는 함께 활성화한다.
        """
        rows = [
            row for row in self._lyrics_by_sequence.get(sequence_index, [])
            if bool(row.get("active_for_this_pass", True))
            and row.get("playback_onset_seconds") is not None
        ]
        by_line: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            line_id = str(row.get("lyric_line_id", ""))
            by_line.setdefault(line_id, []).append(row)

        active: list[dict[str, Any]] = []
        for line_rows in by_line.values():
            line_rows.sort(
                key=lambda row: (
                    float(row.get("playback_onset_seconds", 0.0)),
                    int(row.get("char_index_in_line", 0)),
                )
            )
            unique_onsets = sorted({
                round(float(row["playback_onset_seconds"]), 7)
                for row in line_rows
            })
            next_onset_by_onset: dict[float, float] = {
                current: unique_onsets[index + 1]
                for index, current in enumerate(unique_onsets[:-1])
            }

            for row in line_rows:
                onset = round(float(row["playback_onset_seconds"]), 7)
                end = next_onset_by_onset.get(onset, visit_end_seconds)
                if onset - 1e-7 <= audio_seconds < end - 1e-7:
                    active.append(row)

        active.sort(
            key=lambda row: (
                int(row.get("lyric_line_index", 1)),
                int(row.get("char_index_in_line", 0)),
            )
        )
        return active

    def _get_common_playback_state(
        self,
        audio_seconds: float,
        visit: dict[str, Any],
    ) -> dict[str, Any]:
        sequence = int(visit["sequence_index"])
        measure_no = int(visit["measure_no"])
        measure_start = float(visit["start_seconds"])
        measure_end = float(visit["end_seconds"])
        elapsed = audio_seconds - measure_start

        # TAB의 현재 리듬 슬롯
        tab_data = visit.get("tab", {})
        tab_items = tab_data.get("items", [])
        active_items = [
            item for item in tab_items
            if self._is_occurrence_active(item, audio_seconds)
        ]

        active_event_ids: list[str] = []
        for item in active_items:
            active_event_ids.extend(str(value) for value in item.get("event_ids", []))
        active_event_ids = list(dict.fromkeys(active_event_ids))
        active_events = self.get_measure_event_records(measure_no, active_event_ids)

        active_tab_occurrences = [
            row for row in self._tab_occurrences_by_sequence.get(sequence, [])
            if self._is_occurrence_active(row, audio_seconds)
        ]

        # 보컬 음표 및 쉼표
        active_vocal_notes = [
            row for row in self._vocal_notes_by_sequence.get(sequence, [])
            if self._is_occurrence_active(row, audio_seconds)
        ]
        active_vocal_rests = [
            row for row in self._vocal_rests_by_sequence.get(sequence, [])
            if self._is_occurrence_active(row, audio_seconds)
        ]

        # 현재 반복 회차에 해당하는 가사만 활성화
        active_lyrics = self._get_active_lyrics(
            sequence,
            audio_seconds,
            measure_end,
        )
        lyrics_for_measure = [
            row for row in self._lyrics_by_sequence.get(sequence, [])
            if bool(row.get("active_for_this_pass", True))
        ]

        timing_status = str(tab_data.get("timing_status", "unknown"))
        vocal_data = visit.get("vocal", {})
        vocal_timing_status = str(vocal_data.get("timing_status", "unknown"))

        region = self.region_by_measure.get(measure_no)
        has_tab_staff_value = tab_data.get("has_staff")
        has_tab_staff = (
            bool(has_tab_staff_value)
            if has_tab_staff_value is not None else None
        )

        return {
            # 기존 호출부와의 호환을 위해 기존 키를 유지한다.
            "measure_no": measure_no,
            "measure_start_seconds": measure_start,
            "seconds_from_measure_start": elapsed,
            "has_tab_staff": has_tab_staff,
            "timing_status": timing_status,
            "active_items": active_items,
            "active_events": active_events,

            # 반복/엔딩을 반영한 추가 상태
            "uses_common_timeline": True,
            "sequence_index": sequence,
            "pass_no": int(visit.get("pass_no", 1)),
            "section": str(visit.get("section", "")),
            "playback_measure_start_seconds": measure_start,
            "playback_measure_end_seconds": measure_end,
            "playback_measure_duration_seconds": float(visit.get("duration_seconds", measure_end - measure_start)),
            "playback_measure_start_beat": float(visit.get("start_beat", 0.0)),
            "playback_measure_duration_beats": float(visit.get("duration_beats", visit.get("meter_beats", 0.0))),
            "region": region,

            # TAB occurrence 단위: 같은 원본 event가 반복 회차마다 구분된다.
            "active_tab_event_occurrences": active_tab_occurrences,

            # 보컬 파트
            "vocal_timing_status": vocal_timing_status,
            "active_vocal_notes": active_vocal_notes,
            "active_vocal_rests": active_vocal_rests,
            "active_lyrics": active_lyrics,
            "lyrics_for_measure": lyrics_for_measure,
        }

    # ========================================================
    # 재생 시간에 따른 통합 상태 조회
    # ========================================================

    def get_playback_state(self, audio_seconds: float) -> dict[str, Any] | None:
        """재생 시간에 해당하는 마디와 활성 TAB/보컬/가사 정보를 반환한다.

        common_timeline.json이 활성화된 경우 반복/엔딩 방문 순서를 기준으로 한다.
        반환값에는 기존 API의 measure_no, active_items, active_events 등을 유지하고,
        sequence_index, pass_no, active_vocal_notes, active_lyrics 등을 추가한다.
        """
        seconds = float(audio_seconds)
        if not math.isfinite(seconds):
            raise ValueError("재생 시간이 유효하지 않습니다.")
        if seconds < 0:
            raise ValueError("재생 시간은 음수일 수 없습니다.")

        if self.uses_common_timeline:
            visit = self.get_current_measure_visit(seconds)
            if visit is None:
                return None
            return self._get_common_playback_state(seconds, visit)

        # ----------------------------------------------------
        # 공통 타임라인이 없을 때의 기존 호환 동작
        # ----------------------------------------------------
        measure_no = self.get_current_measure(seconds)
        if measure_no is None:
            return None

        measure = self.timing_measures[measure_no]
        measure_start = float(measure["start_seconds"])
        elapsed = seconds - measure_start
        has_tab_staff_value = measure.get("has_tab_staff")
        has_tab_staff = (
            bool(has_tab_staff_value)
            if has_tab_staff_value is not None else None
        )
        timing_status = str(measure.get("timing_status", "unknown"))
        active_items = self.get_active_items(measure_no, elapsed)

        active_event_ids: list[str] = []
        for item in active_items:
            active_event_ids.extend(
                str(event_id) for event_id in item.get("event_ids", [])
            )
        active_event_ids = list(dict.fromkeys(active_event_ids))
        active_events = self.get_measure_event_records(measure_no, active_event_ids)

        return {
            "measure_no": measure_no,
            "measure_start_seconds": measure_start,
            "seconds_from_measure_start": elapsed,
            "has_tab_staff": has_tab_staff,
            "timing_status": timing_status,
            "active_items": active_items,
            "active_events": active_events,
            "uses_common_timeline": False,
            "sequence_index": None,
            "pass_no": None,
            "section": None,
            "active_tab_event_occurrences": [],
            "active_vocal_notes": [],
            "active_vocal_rests": [],
            "active_lyrics": [],
            "lyrics_for_measure": [],
            "vocal_timing_status": None,
        }
