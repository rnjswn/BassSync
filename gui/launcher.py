from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from common.io import sha256_file
from core.project_store import DEFAULT_SCALE, resolve_manifest_artifact
from gui.dialogs import AnalyzeDialog, YoutubeSearchDialog
from gui.workers import AudioDownloadWorker
from paths import DB_PATH, PROJECTS_DIR
from player.loaders import load_playback_map, load_score_metadata, load_score_pixmaps
from player.sync_anchors import (
    find_first_lyric_anchor,
    load_sync_anchors_from_manifest,
    load_volume_from_manifest,
)
from player.window import BassSyncWindow
from sync.timing_data import TimingData
from youtube.music_database import (
    get_all_project_videos,
    get_project_video,
    initialize_database,
)


class LauncherWindow(QMainWindow):
    """BassSync 프로젝트 대시보드 및 원클릭 실행 런처."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("BassSync")
        self.resize(980, 620)
        self.setMinimumSize(760, 480)
        self.setAcceptDrops(True)

        self._all_entries: list[dict[str, Any]] = []
        self._visible_entries: list[dict[str, Any]] = []
        self._download_worker: AudioDownloadWorker | None = None
        self._is_downloading = False
        self._pending_launch: dict[str, Any] | None = None
        self._player_window: BassSyncWindow | None = None

        self._build_ui()
        self.refresh_projects()

    def _build_ui(self) -> None:
        title_label = QLabel("BassSync")
        title_label.setStyleSheet("font-size: 20px; font-weight: 700;")

        subtitle_label = QLabel("PDF 악보를 이 창에 끌어다 놓거나 목록에서 곡을 더블클릭해 바로 재생하세요.")
        subtitle_label.setStyleSheet("color: #555;")

        header_text = QVBoxLayout()
        header_text.setSpacing(2)
        header_text.addWidget(title_label)
        header_text.addWidget(subtitle_label)

        self.add_pdf_button = QPushButton("+ 새 악보 추가 (PDF)")
        self.add_pdf_button.setFixedHeight(36)
        self.add_pdf_button.setStyleSheet(
            "QPushButton { background-color: #2563eb; color: white; font-weight: 600; "
            "padding: 0 14px; border-radius: 6px; }"
            "QPushButton:hover { background-color: #1d4ed8; }"
        )
        self.add_pdf_button.clicked.connect(lambda: self.open_analyze_dialog())

        self.refresh_button = QPushButton("새로고침")
        self.refresh_button.setFixedHeight(36)
        self.refresh_button.clicked.connect(lambda: self.refresh_projects())

        header_row = QHBoxLayout()
        header_row.addLayout(header_text, 1)
        header_row.addWidget(self.add_pdf_button)
        header_row.addWidget(self.refresh_button)

        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("곡 제목, 아티스트, 프로젝트 이름으로 필터링...")
        self.filter_input.textChanged.connect(self._apply_filter)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["곡 / 프로젝트", "아티스트", "BPM", "연결된 YouTube 음원", "음원 상태"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.itemSelectionChanged.connect(self._update_action_buttons)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self.play_selected_project())

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)

        self.play_button = QPushButton("▶ 플레이어 실행")
        self.play_button.setFixedHeight(38)
        self.play_button.setStyleSheet(
            "QPushButton { background-color: #16a34a; color: white; font-weight: 700; "
            "padding: 0 18px; border-radius: 6px; }"
            "QPushButton:hover { background-color: #15803d; }"
            "QPushButton:disabled { background-color: #9ca3af; }"
        )
        self.play_button.clicked.connect(self.play_selected_project)

        self.youtube_button = QPushButton("YouTube 음원 연결/변경")
        self.youtube_button.setFixedHeight(38)
        self.youtube_button.clicked.connect(self.change_selected_youtube)

        self.reanalyze_button = QPushButton("재분석")
        self.reanalyze_button.setFixedHeight(38)
        self.reanalyze_button.clicked.connect(self.reanalyze_selected_project)

        self.open_folder_button = QPushButton("폴더 열기")
        self.open_folder_button.setFixedHeight(38)
        self.open_folder_button.clicked.connect(self.open_selected_folder)

        action_row = QHBoxLayout()
        action_row.addWidget(self.play_button)
        action_row.addWidget(self.youtube_button)
        action_row.addWidget(self.reanalyze_button)
        action_row.addWidget(self.open_folder_button)
        action_row.addStretch(1)

        self.status_label = QLabel("준비됨")
        self.status_label.setStyleSheet("color: #444; padding-top: 2px;")

        root = QVBoxLayout()
        root.setContentsMargins(16, 16, 16, 12)
        root.setSpacing(10)
        root.addLayout(header_row)
        root.addWidget(self.filter_input)
        root.addWidget(self.table, 1)
        root.addLayout(action_row)
        root.addWidget(self.status_label)

        container = QWidget()
        container.setLayout(root)
        self.setCentralWidget(container)
        self._update_action_buttons()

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
                event.acceptProposedAction()
                self._handle_dropped_pdf(Path(local_path))
                return

    def _handle_dropped_pdf(self, pdf_path: Path) -> None:
        if not pdf_path.is_file():
            return
        try:
            pdf_hash = sha256_file(pdf_path).lower()
        except OSError:
            pdf_hash = ""

        for entry in self._all_entries:
            if pdf_hash and entry["score_hash"] == pdf_hash:
                reply = QMessageBox.question(
                    self,
                    "이미 분석된 악보",
                    f"'{entry['display_title']}' 악보는 이미 분석되어 있습니다.\n"
                    "기존 프로젝트를 바로 재생할까요?\n\n"
                    "(아니오를 누르면 재분석 설정 창이 열립니다.)",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No
                    | QMessageBox.StandardButton.Cancel,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    self._select_project_dir(entry["project_dir"])
                    self.play_selected_project()
                elif reply == QMessageBox.StandardButton.No:
                    self.open_analyze_dialog(initial_pdf=pdf_path, default_rebuild=True)
                return

        self.open_analyze_dialog(initial_pdf=pdf_path)

    def refresh_projects(self, select_dir: Path | None = None) -> None:
        PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
        initialize_database(DB_PATH)

        video_by_hash: dict[str, dict[str, Any]] = {}
        for row in get_all_project_videos(db_path=DB_PATH):
            key = str(row.get("pdf_sha256") or "").strip().lower()
            if key:
                video_by_hash[key] = row

        entries: list[dict[str, Any]] = []
        manifests = sorted(
            PROJECTS_DIR.glob("*/basssync_project.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for manifest_path in manifests:
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue

            project_dir = manifest_path.parent
            score_hash = str(manifest.get("source_pdf_sha256") or "").strip().lower()
            linked = video_by_hash.get(score_hash)
            audio_ready = (project_dir / "audio" / "track.mp3").is_file()

            title = str(manifest.get("title") or manifest.get("project_name") or project_dir.name)
            artist = str(manifest.get("artist") or "-")
            bpm = manifest.get("bpm")
            bpm_text = f"{float(bpm):g}" if isinstance(bpm, (int, float)) else "-"

            if linked:
                vid_title = linked.get("video_title") or linked.get("video_id") or ""
                youtube_text = (
                    f"{vid_title} ({linked['video_id']})"
                    if linked.get("video_title")
                    else str(linked["video_id"])
                )
            else:
                youtube_text = "(미연결 - 재생 시 자동 검색)"

            if audio_ready and linked:
                status_text = "로컬 음원 준비됨"
            elif linked:
                status_text = "YouTube 연결됨"
            else:
                status_text = "음원 미연결"

            entries.append({
                "project_dir": project_dir,
                "manifest_path": manifest_path,
                "manifest": manifest,
                "score_hash": score_hash,
                "display_title": title,
                "artist": artist,
                "bpm_text": bpm_text,
                "youtube_text": youtube_text,
                "status_text": status_text,
                "linked_video": linked,
            })

        self._all_entries = entries
        self._apply_filter()
        if isinstance(select_dir, Path):
            self._select_project_dir(select_dir)
        self.status_label.setText(f"총 {len(entries)}개의 프로젝트")

    def _apply_filter(self) -> None:
        keyword = self.filter_input.text().strip().lower()
        if not keyword:
            self._visible_entries = list(self._all_entries)
        else:
            self._visible_entries = [
                e for e in self._all_entries
                if keyword in e["display_title"].lower()
                or keyword in e["artist"].lower()
                or keyword in e["project_dir"].name.lower()
                or keyword in e["youtube_text"].lower()
            ]

        self.table.setRowCount(len(self._visible_entries))
        for row_idx, entry in enumerate(self._visible_entries):
            self.table.setItem(row_idx, 0, QTableWidgetItem(entry["display_title"]))
            self.table.setItem(row_idx, 1, QTableWidgetItem(entry["artist"]))
            bpm_item = QTableWidgetItem(entry["bpm_text"])
            bpm_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row_idx, 2, bpm_item)
            self.table.setItem(row_idx, 3, QTableWidgetItem(entry["youtube_text"]))
            status_item = QTableWidgetItem(entry["status_text"])
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row_idx, 4, status_item)

        if self._visible_entries and self.table.currentRow() < 0:
            self.table.selectRow(0)
        self._update_action_buttons()

    def _select_project_dir(self, target_dir: Path) -> None:
        target_resolved = target_dir.resolve()
        for row_idx, entry in enumerate(self._visible_entries):
            if entry["project_dir"].resolve() == target_resolved:
                self.table.selectRow(row_idx)
                return

    def _current_entry(self) -> dict[str, Any] | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._visible_entries):
            return self._visible_entries[row]
        return None

    def _update_action_buttons(self) -> None:
        busy = self._is_downloading
        has_selection = self._current_entry() is not None
        self.play_button.setEnabled(has_selection and not busy)
        self.youtube_button.setEnabled(has_selection and not busy)
        self.reanalyze_button.setEnabled(has_selection and not busy)
        self.open_folder_button.setEnabled(has_selection)
        self.add_pdf_button.setEnabled(not busy)

    def open_analyze_dialog(
        self,
        *,
        initial_pdf: Path | None = None,
        default_rebuild: bool = False,
    ) -> None:
        dialog = AnalyzeDialog(
            self,
            initial_pdf=initial_pdf,
            default_rebuild=default_rebuild,
        )
        if dialog.exec() == AnalyzeDialog.DialogCode.Accepted and dialog.result_project_dir:
            self.refresh_projects(select_dir=dialog.result_project_dir)

    def reanalyze_selected_project(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        raw_pdf = entry["manifest"].get("source_pdf")
        pdf_path = resolve_manifest_artifact(raw_pdf, entry["project_dir"]) if raw_pdf else None
        self.open_analyze_dialog(
            initial_pdf=pdf_path if (pdf_path and pdf_path.is_file()) else None,
            default_rebuild=True,
        )

    def change_selected_youtube(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        score_hash = self._ensure_score_hash(entry)
        dialog = YoutubeSearchDialog(entry["project_dir"], entry["manifest"], score_hash, self)
        if dialog.exec() == YoutubeSearchDialog.DialogCode.Accepted:
            self.refresh_projects(select_dir=entry["project_dir"])
            self.status_label.setText(f"YouTube 음원 연결 완료: {dialog.selected_video_id}")

    def open_selected_folder(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        target = entry["project_dir"]
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])

    def _ensure_score_hash(self, entry: dict[str, Any]) -> str:
        score_hash = entry["score_hash"]
        if score_hash:
            return score_hash
        raw_pdf = entry["manifest"].get("source_pdf")
        if not raw_pdf:
            raise FileNotFoundError("프로젝트 매니페스트에 원본 PDF 경로가 없습니다.")
        pdf_path = resolve_manifest_artifact(raw_pdf, entry["project_dir"])
        return sha256_file(pdf_path)

    def play_selected_project(self) -> None:
        entry = self._current_entry()
        if entry is None or self._is_downloading:
            return

        project_dir: Path = entry["project_dir"]
        manifest: dict[str, Any] = entry["manifest"]

        try:
            stored_paths = manifest.get("paths", {})
            raw_required = {
                "pdf": manifest.get("source_pdf"),
                "timing": stored_paths.get("tab_timing"),
                "map": stored_paths.get("tab_map"),
                "playback_map": stored_paths.get("playback_map"),
                "score_image": stored_paths.get("score_image"),
                "timeline": stored_paths.get("common_timeline"),
            }
            required: dict[str, Path] = {}
            for label, raw in raw_required.items():
                if not raw:
                    raise FileNotFoundError(f"프로젝트의 {label} 경로가 없습니다.")
                resolved = resolve_manifest_artifact(raw, project_dir)
                if not resolved.is_file():
                    raise FileNotFoundError(f"프로젝트의 {label} 파일을 찾을 수 없습니다:\n{resolved}")
                required[label] = resolved

            score_hash = self._ensure_score_hash(entry)
        except Exception as exc:
            QMessageBox.critical(self, "프로젝트 오류", str(exc))
            return

        initialize_database(DB_PATH)
        linked = get_project_video(score_hash, db_path=DB_PATH)
        if linked is None:
            dialog = YoutubeSearchDialog(project_dir, manifest, score_hash, self)
            if dialog.exec() != YoutubeSearchDialog.DialogCode.Accepted or not dialog.selected_video_id:
                return
            video_id = dialog.selected_video_id
            self.refresh_projects(select_dir=project_dir)
        else:
            video_id = str(linked["video_id"])

        self._pending_launch = {
            "project_dir": project_dir,
            "manifest_path": entry["manifest_path"],
            "manifest": manifest,
            "required": required,
        }

        self._is_downloading = True
        self.status_label.setText(f"YouTube 음원 준비 중... ({video_id})")
        self._download_worker = AudioDownloadWorker(video_id, project_dir / "audio")
        self._download_worker.audio_ready.connect(self._on_audio_ready)
        self._download_worker.failed.connect(self._on_audio_failed)
        self._download_worker.start()
        self._update_action_buttons()

    def _on_audio_ready(self, audio_path_str: str) -> None:
        self._is_downloading = False
        self._update_action_buttons()
        ctx = self._pending_launch
        self._pending_launch = None
        if ctx is None:
            return

        try:
            audio_path = Path(audio_path_str)
            required = ctx["required"]
            manifest = ctx["manifest"]
            manifest_path: Path = ctx["manifest_path"]
            render_scale = float(manifest.get("render_scale", DEFAULT_SCALE))

            timing_data = TimingData(
                pdf_path=required["pdf"],
                timing_json_path=required["timing"],
                map_json_path=required["map"],
                render_scale=render_scale,
                common_timeline_json_path=required["timeline"],
            )
            _, score_metadata = load_score_metadata(required["pdf"], render_scale)
            score_pixmap, alt_score_pixmaps = load_score_pixmaps(required["score_image"])
            playback_map = load_playback_map(
                required["playback_map"],
                required["pdf"],
                score_pixmap.width(),
                score_pixmap.height(),
            )
            first_lyric_anchor = find_first_lyric_anchor(required["timeline"])
            initial_anchors = load_sync_anchors_from_manifest(manifest_path)
            initial_volume = load_volume_from_manifest(manifest_path)

            if self._player_window is not None:
                self._player_window.close()

            self._player_window = BassSyncWindow(
                audio_path=audio_path,
                timing_data=timing_data,
                playback_map=playback_map,
                score_pixmap=score_pixmap,
                measure_positions=score_metadata["measure_positions"],
                alt_score_pixmaps=alt_score_pixmaps,
                initial_offset=float(manifest.get("audio_offset", 0.0)),
                initial_anchors=initial_anchors,
                initial_volume=initial_volume,
                manifest_path=manifest_path,
                first_lyric_anchor=first_lyric_anchor,
                timeline_path=required["timeline"],
            )
            self._player_window.show()
            self._player_window.raise_()
            self._player_window.activateWindow()
            self.refresh_projects(select_dir=ctx["project_dir"])
            self.status_label.setText(f"재생 창 열림: {ctx['project_dir'].name}")
        except Exception as exc:
            self.status_label.setText("플레이어 실행 실패")
            QMessageBox.critical(self, "플레이어 실행 오류", str(exc))

    def _on_audio_failed(self, error_message: str) -> None:
        self._is_downloading = False
        self._pending_launch = None
        self._update_action_buttons()
        self.status_label.setText("음원 다운로드 실패")
        QMessageBox.critical(self, "음원 다운로드 실패", error_message)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._player_window is not None:
            self._player_window.close()
        super().closeEvent(event)
