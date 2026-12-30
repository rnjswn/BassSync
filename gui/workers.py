from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from common.io import safe_slug, sha256_file
from paths import BASE_DIR, PROJECTS_DIR

_STEP_PATTERN = re.compile(r"\[(\d+)/(\d+)\s+([^\]]+)\]")


class AnalysisWorker(QThread):
    """9단계 PDF 분석 파이프라인을 백그라운드에서 실행하고 로그·진행률을 전달합니다."""

    log_line = Signal(str)
    progress_changed = Signal(int, str)
    finished_project = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        pdf_path: Path,
        *,
        bpm: float | None = None,
        meter_changes: str | None = None,
        rebuild_layout: bool = False,
        rebuild_render: bool = False,
    ) -> None:
        super().__init__()
        self.pdf_path = pdf_path.expanduser().resolve()
        self.bpm = bpm
        self.meter_changes = meter_changes
        self.rebuild_layout = rebuild_layout
        self.rebuild_render = rebuild_render
        self._process: subprocess.Popen[str] | None = None
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        if self._process is not None and self._process.poll() is None:
            try:
                self._process.terminate()
            except OSError:
                pass

    def run(self) -> None:
        try:
            pdf_hash = sha256_file(self.pdf_path)
            expected_project_dir = PROJECTS_DIR / f"{safe_slug(self.pdf_path.stem)}_{pdf_hash[:8]}"

            command = [
                sys.executable, "-u", str(BASE_DIR / "main.py"),
                "analyze", str(self.pdf_path),
            ]
            if self.bpm is not None:
                command.extend(["--bpm", str(self.bpm)])
            if self.meter_changes:
                command.extend(["--meter-changes", self.meter_changes])
            if self.rebuild_layout:
                command.append("--rebuild-layout")
            if self.rebuild_render:
                command.append("--rebuild-render")

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["PYTHONUNBUFFERED"] = "1"

            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self.progress_changed.emit(2, "분석 파이프라인을 준비하는 중...")

            self._process = subprocess.Popen(
                command,
                cwd=str(BASE_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )

            assert self._process.stdout is not None
            for raw_line in self._process.stdout:
                line = raw_line.rstrip("\r\n")
                self.log_line.emit(line)
                match = _STEP_PATTERN.search(line)
                if match:
                    step_idx = int(match.group(1))
                    step_total = max(1, int(match.group(2)))
                    step_label = match.group(3).strip()
                    percent = min(95, max(5, int(((step_idx - 1) / step_total) * 95) + 5))
                    self.progress_changed.emit(percent, f"{step_idx}/{step_total} {step_label}")

            return_code = self._process.wait()
            if self._cancelled:
                self.failed.emit("사용자가 분석을 취소했습니다.")
                return
            if return_code != 0:
                self.failed.emit(f"분석이 종료 코드 {return_code}로 실패했습니다. 위 로그를 확인하세요.")
                return

            self.progress_changed.emit(100, "분석 완료")
            self.finished_project.emit(str(expected_project_dir))
        except Exception as exc:
            self.failed.emit(str(exc))


class YoutubeSearchWorker(QThread):
    """YouTube 검색(Data API / yt-dlp)을 백그라운드에서 실행합니다."""

    results_ready = Signal(list)
    failed = Signal(str)

    def __init__(self, query: str, max_results: int = 10) -> None:
        super().__init__()
        self.query = query
        self.max_results = max_results

    def run(self) -> None:
        try:
            from youtube.youtube_search import search_videos

            results = search_videos(self.query, max_results=self.max_results)
            self.results_ready.emit(results)
        except Exception as exc:
            self.failed.emit(str(exc))


class AudioDownloadWorker(QThread):
    """연결된 YouTube 음원을 로컬 MP3로 준비합니다(이미 있으면 즉시 재사용)."""

    audio_ready = Signal(str)
    failed = Signal(str)

    def __init__(self, video_id: str, audio_dir: Path) -> None:
        super().__init__()
        self.video_id = video_id
        self.audio_dir = audio_dir

    def run(self) -> None:
        try:
            from youtube.audio_downloader import download_audio

            audio_path = download_audio(self.video_id, self.audio_dir)
            self.audio_ready.emit(str(audio_path))
        except Exception as exc:
            self.failed.emit(str(exc))
