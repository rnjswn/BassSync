from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from gui.workers import AnalysisWorker, YoutubeSearchWorker
from paths import DB_PATH, SCORES_DIR
from score_analysis.meter_detector import parse_meter_changes
from youtube.music_database import (
    initialize_database,
    save_project_video,
    save_search_result,
)


def extract_video_id(raw: str) -> str | None:
    """11자리 Video ID 또는 일반 YouTube URL에서 Video ID를 추출합니다."""
    text = raw.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    match = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", text)
    return match.group(1) if match else None


class AnalyzeDialog(QDialog):
    """새 PDF 악보 선택 및 9단계 분석 진행률을 표시하는 대화상자."""

    def __init__(
        self,
        parent=None,
        *,
        initial_pdf: Path | None = None,
        default_rebuild: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("BassSync - 악보 PDF 분석")
        self.resize(680, 480)
        self.setAcceptDrops(True)

        self.result_project_dir: Path | None = None
        self._worker: AnalysisWorker | None = None

        self.pdf_input = QLineEdit(str(initial_pdf) if initial_pdf else "")
        self.pdf_input.setPlaceholderText("PDF 악보 파일을 선택하거나 이 창으로 끌어다 놓으세요")
        self.browse_button = QPushButton("찾아보기...")
        self.browse_button.clicked.connect(self._browse_pdf)

        pdf_row = QHBoxLayout()
        pdf_row.addWidget(self.pdf_input, 1)
        pdf_row.addWidget(self.browse_button)

        self.bpm_input = QLineEdit()
        self.bpm_input.setPlaceholderText("비워두면 PDF에서 자동 추출 (예: 120)")

        self.meter_input = QLineEdit()
        self.meter_input.setPlaceholderText("비워두면 PDF 박자표 자동 인식 (예: 1:4,17:3,33:4)")

        self.rebuild_layout_chk = QCheckBox("레이아웃 DB 캐시 무시하고 재분석")
        self.rebuild_render_chk = QCheckBox("악보 이미지 강제 재렌더링")
        self.rebuild_layout_chk.setChecked(default_rebuild)
        self.rebuild_render_chk.setChecked(default_rebuild)

        form = QFormLayout()
        form.addRow("악보 PDF:", pdf_row)
        form.addRow("BPM (선택):", self.bpm_input)
        form.addRow("박자표 (선택):", self.meter_input)
        form.addRow("", self.rebuild_layout_chk)
        form.addRow("", self.rebuild_render_chk)

        self.step_label = QLabel("분석할 PDF를 선택한 뒤 '분석 시작'을 누르세요.")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText("분석 실행 로그가 실시간으로 표시됩니다...")

        self.start_button = QPushButton("분석 시작")
        self.start_button.setDefault(True)
        self.start_button.clicked.connect(self._start_analysis)

        self.close_button = QPushButton("닫기")
        self.close_button.clicked.connect(self._on_close_clicked)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(self.start_button)
        button_row.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.step_label)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.log_view, 1)
        layout.addLayout(button_row)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.toLocalFile().lower().endswith(".pdf"):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            local_path = url.toLocalFile()
            if local_path.lower().endswith(".pdf"):
                self.pdf_input.setText(local_path)
                event.acceptProposedAction()
                return

    def _browse_pdf(self) -> None:
        start_dir = str(SCORES_DIR if SCORES_DIR.is_dir() else Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "베이스 악보 PDF 선택",
            start_dir,
            "PDF 파일 (*.pdf)",
        )
        if file_path:
            self.pdf_input.setText(file_path)

    def _set_controls_enabled(self, enabled: bool) -> None:
        self.pdf_input.setEnabled(enabled)
        self.browse_button.setEnabled(enabled)
        self.bpm_input.setEnabled(enabled)
        self.meter_input.setEnabled(enabled)
        self.rebuild_layout_chk.setEnabled(enabled)
        self.rebuild_render_chk.setEnabled(enabled)
        self.start_button.setEnabled(enabled)

    def _start_analysis(self) -> None:
        raw_pdf = self.pdf_input.text().strip()
        if not raw_pdf:
            QMessageBox.warning(self, "PDF 필요", "분석할 PDF 악보 파일을 선택해 주세요.")
            return
        pdf_path = Path(raw_pdf).expanduser()
        if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
            QMessageBox.warning(self, "잘못된 파일", f"유효한 PDF 파일이 아닙니다:\n{pdf_path}")
            return

        bpm_val: float | None = None
        raw_bpm = self.bpm_input.text().strip()
        if raw_bpm:
            try:
                bpm_val = float(raw_bpm)
                if bpm_val <= 0:
                    raise ValueError
            except ValueError:
                QMessageBox.warning(self, "BPM 오류", "BPM은 0보다 큰 숫자로 입력해 주세요.")
                return

        raw_meter = self.meter_input.text().strip() or None
        if raw_meter:
            try:
                parse_meter_changes(raw_meter)
            except Exception as exc:
                QMessageBox.warning(self, "박자표 오류", str(exc))
                return

        self.log_view.clear()
        self.progress_bar.setValue(0)
        self._set_controls_enabled(False)
        self.close_button.setText("취소")

        self._worker = AnalysisWorker(
            pdf_path,
            bpm=bpm_val,
            meter_changes=raw_meter,
            rebuild_layout=self.rebuild_layout_chk.isChecked(),
            rebuild_render=self.rebuild_render_chk.isChecked(),
        )
        self._worker.log_line.connect(self.log_view.appendPlainText)
        self._worker.progress_changed.connect(self._on_progress)
        self._worker.finished_project.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()

    def _on_progress(self, percent: int, message: str) -> None:
        self.progress_bar.setValue(percent)
        self.step_label.setText(message)

    def _on_finished(self, project_dir_str: str) -> None:
        self.result_project_dir = Path(project_dir_str)
        self._set_controls_enabled(True)
        self.close_button.setText("닫기")
        QMessageBox.information(self, "분석 완료", "악보 분석이 완료되었습니다.")
        self.accept()

    def _on_failed(self, error_message: str) -> None:
        self._set_controls_enabled(True)
        self.close_button.setText("닫기")
        self.step_label.setText("분석 실패")
        QMessageBox.critical(self, "분석 실패", error_message)

    def _on_close_clicked(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self.step_label.setText("분석을 중단하는 중...")
            return
        self.reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(2000)
        super().closeEvent(event)


class YoutubeSearchDialog(QDialog):
    """YouTube 검색 결과를 클릭해 선택하거나 링크/Video ID를 직접 연결하는 팝업."""

    def __init__(
        self,
        project_dir: Path,
        manifest: dict[str, Any],
        score_hash: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.project_dir = project_dir
        self.manifest = manifest
        self.score_hash = score_hash
        self.selected_video_id: str | None = None
        self._results: list[dict[str, Any]] = []
        self._worker: YoutubeSearchWorker | None = None

        self.setWindowTitle("BassSync - YouTube 음원 연결")
        self.resize(640, 480)

        artist = str(manifest.get("artist") or "").strip()
        title = str(manifest.get("title") or manifest.get("project_name") or "").strip()
        default_query = f"{artist} {title}".strip() if (artist and title) else title

        self.query_input = QLineEdit(default_query)
        self.query_input.setPlaceholderText("YouTube 검색어 입력 (예: 아티스트 곡제목)")
        self.query_input.returnPressed.connect(self._run_search)

        self.search_button = QPushButton("검색")
        self.search_button.clicked.connect(self._run_search)

        search_row = QHBoxLayout()
        search_row.addWidget(self.query_input, 1)
        search_row.addWidget(self.search_button)

        self.status_label = QLabel("검색어를 확인하고 원하는 음원(Topic/오디오 영상 권장)을 선택하세요.")

        self.result_list = QListWidget()
        self.result_list.itemDoubleClicked.connect(lambda _: self._confirm_selected())

        self.manual_input = QLineEdit()
        self.manual_input.setPlaceholderText("또는 YouTube URL / 11자리 Video ID 직접 붙여넣기")
        self.manual_button = QPushButton("직접 연결")
        self.manual_button.clicked.connect(self._confirm_manual_id)

        manual_row = QHBoxLayout()
        manual_row.addWidget(self.manual_input, 1)
        manual_row.addWidget(self.manual_button)

        self.select_button = QPushButton("선택한 영상 연결")
        self.select_button.setEnabled(False)
        self.select_button.clicked.connect(self._confirm_selected)

        self.cancel_button = QPushButton("취소")
        self.cancel_button.clicked.connect(self.reject)

        self.result_list.currentRowChanged.connect(
            lambda row: self.select_button.setEnabled(0 <= row < len(self._results))
        )

        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(self.select_button)
        footer.addWidget(self.cancel_button)

        layout = QVBoxLayout(self)
        layout.addLayout(search_row)
        layout.addWidget(self.status_label)
        layout.addWidget(self.result_list, 1)
        layout.addLayout(manual_row)
        layout.addLayout(footer)

        if default_query:
            self._run_search()

    def _run_search(self) -> None:
        query = self.query_input.text().strip()
        if not query:
            QMessageBox.warning(self, "검색어 필요", "검색어를 입력해 주세요.")
            return

        self.search_button.setEnabled(False)
        self.select_button.setEnabled(False)
        self.result_list.clear()
        self._results = []
        self.status_label.setText(f"'{query}' 검색 중...")

        self._worker = YoutubeSearchWorker(query, max_results=10)
        self._worker.results_ready.connect(self._on_results)
        self._worker.failed.connect(self._on_search_failed)
        self._worker.start()

    def _on_results(self, results: list[dict[str, Any]]) -> None:
        self.search_button.setEnabled(True)
        self._results = results
        self.result_list.clear()

        if not results:
            self.status_label.setText("검색 결과가 없습니다. 검색어를 바꾸거나 Video ID를 직접 입력해 주세요.")
            return

        for idx, item in enumerate(results, start=1):
            snippet = item.get("snippet", {})
            title = snippet.get("title", "(제목 없음)")
            channel = snippet.get("channelTitle", "(채널 정보 없음)")
            vid = item.get("id", {}).get("videoId", "")
            list_item = QListWidgetItem(f"[{idx}] {title}\n     채널: {channel}  |  ID: {vid}")
            list_item.setData(Qt.ItemDataRole.UserRole, idx - 1)
            self.result_list.addItem(list_item)

        self.result_list.setCurrentRow(0)
        self.status_label.setText(f"검색 결과 {len(results)}건 — 더블클릭 또는 '선택한 영상 연결'을 누르세요.")

    def _on_search_failed(self, error_message: str) -> None:
        self.search_button.setEnabled(True)
        self.status_label.setText("검색 실패 — 아래에 YouTube URL 또는 Video ID를 직접 입력할 수 있습니다.")
        QMessageBox.warning(self, "YouTube 검색 실패", error_message)

    def _confirm_selected(self) -> None:
        row = self.result_list.currentRow()
        if not (0 <= row < len(self._results)):
            return
        selected = self._results[row]
        initialize_database(DB_PATH)
        video_id = save_search_result(
            self.query_input.text().strip(),
            selected,
            artist=self.manifest.get("artist"),
            title=self.manifest.get("title"),
            pdf_sha256=self.score_hash,
            project_name=str(self.manifest.get("project_name") or self.project_dir.name),
            source_pdf=str(self.manifest.get("source_pdf") or ""),
            db_path=DB_PATH,
        )
        self.selected_video_id = video_id
        self.accept()

    def _confirm_manual_id(self) -> None:
        video_id = extract_video_id(self.manual_input.text())
        if not video_id:
            QMessageBox.warning(
                self,
                "잘못된 입력",
                "올바른 YouTube URL 또는 11자리 Video ID를 입력해 주세요.",
            )
            return
        initialize_database(DB_PATH)
        save_project_video(
            self.score_hash,
            video_id,
            project_name=str(self.manifest.get("project_name") or self.project_dir.name),
            source_pdf=str(self.manifest.get("source_pdf") or ""),
            artist=self.manifest.get("artist"),
            title=self.manifest.get("title"),
            search_query="manual video ID (GUI)",
            db_path=DB_PATH,
        )
        self.selected_video_id = video_id
        self.accept()
