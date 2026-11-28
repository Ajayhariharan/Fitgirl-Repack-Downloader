from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import Qt, QObject, QRectF, pyqtSignal
from PyQt6.QtGui import QAction, QBrush, QColor, QFont, QIcon, QPainter, QPalette, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStyle,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from browser_factory import find_brave_executable, open_url_in_browser
from downloader import AutomationDownloader
from link_extractor import extract_links_from_raw_input, fetch_links_from_url
from models import (
    AppConfig,
    DownloadPart,
    PartStatus,
    format_bytes,
    format_duration,
    get_app_data_dir,
    get_resource_path,
)

SETTINGS_PATH = get_app_data_dir() / "settings.json"

DARK_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #0f172a;
    color: #e2e8f0;
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
}
QFrame#Card {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 10px;
}
QLabel {
    color: #cbd5e1;
}
QLabel#TitleLabel {
    color: #f8fafc;
    font-size: 18px;
    font-weight: 700;
}
QLabel#SubtitleLabel {
    color: #94a3b8;
    font-size: 12px;
}
QLabel#StatusPill {
    background-color: #334155;
    color: #e2e8f0;
    border-radius: 12px;
    padding: 4px 12px;
    font-weight: 600;
    font-size: 12px;
}
QLineEdit, QSpinBox, QPlainTextEdit, QComboBox {
    background-color: #0f172a;
    color: #f1f5f9;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 10px;
    selection-background-color: #2563eb;
}
QLineEdit:focus, QSpinBox:focus, QPlainTextEdit:focus, QComboBox:focus {
    border: 1px solid #3b82f6;
}
QComboBox::drop-down {
    border: none;
    width: 22px;
}
QComboBox QAbstractItemView {
    background-color: #1e293b;
    color: #f1f5f9;
    border: 1px solid #334155;
    selection-background-color: #2563eb;
}
QPushButton {
    background-color: #334155;
    color: #f8fafc;
    border: 1px solid #475569;
    border-radius: 6px;
    padding: 7px 14px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #475569;
}
QPushButton:disabled {
    background-color: #1e293b;
    color: #64748b;
    border-color: #334155;
}
QPushButton#StartBtn {
    background-color: #16a34a;
    border-color: #22c55e;
    color: #ffffff;
    padding: 8px 20px;
}
QPushButton#StartBtn:hover {
    background-color: #15803d;
}
QPushButton#StartBtn:disabled {
    background-color: #14532d;
    color: #86efac;
    border-color: #166534;
}
QPushButton#PauseBtn {
    background-color: #d97706;
    border-color: #f59e0b;
    color: #ffffff;
}
QPushButton#PauseBtn:hover {
    background-color: #b45309;
}
QPushButton#StopBtn {
    background-color: #dc2626;
    border-color: #ef4444;
    color: #ffffff;
}
QPushButton#StopBtn:hover {
    background-color: #b91c1c;
}
QPushButton#FetchBtn {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
}
QPushButton#FetchBtn:hover {
    background-color: #1d4ed8;
}
QCheckBox {
    color: #cbd5e1;
    spacing: 8px;
}
QTableWidget {
    background-color: #0f172a;
    alternate-background-color: #141f35;
    color: #e2e8f0;
    gridline-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
    selection-background-color: #1d4ed8;
}
QHeaderView::section {
    background-color: #1e293b;
    color: #94a3b8;
    font-weight: 700;
    border: none;
    border-bottom: 1px solid #334155;
    padding: 7px 8px;
}
QProgressBar {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 5px;
    text-align: center;
    color: #f8fafc;
    font-size: 11px;
    font-weight: 600;
}
QProgressBar::chunk {
    background-color: #2563eb;
    border-radius: 4px;
}
"""

STATUS_COLORS = {
    PartStatus.PENDING: "#94a3b8",
    PartStatus.PREPARING: "#38bdf8",
    PartStatus.WAITING: "#fbbf24",
    PartStatus.DOWNLOADING: "#60a5fa",
    PartStatus.PAUSED: "#f59e0b",
    PartStatus.COMPLETED: "#4ade80",
    PartStatus.SKIPPED: "#a78bfa",
    PartStatus.ERROR: "#f87171",
    PartStatus.STOPPED: "#fb7185",
}


class WorkerSignals(QObject):
    links_fetched = pyqtSignal(list)
    fetch_failed = pyqtSignal(str)
    part_updated = pyqtSignal(int, str, object, object, float, float, str, str, object)
    log_message = pyqtSignal(str)
    queue_finished = pyqtSignal(int, int, int)


class ChunkMapBar(QWidget):
    """Plexo/IDM-style multi-chunk piece progress bar showing parallel byte segments live."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(20)
        self._total_bytes: int = 0
        self._chunks: list[tuple[int, int, int]] = []

    def set_chunks(self, total_bytes: int, chunks: list[tuple[int, int, int]]) -> None:
        self._total_bytes = max(0, int(total_bytes))
        self._chunks = list(chunks) if chunks else []
        self.update()

    def clear(self) -> None:
        self._total_bytes = 0
        self._chunks = []
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))

        # Background track
        painter.setPen(QPen(QColor("#334155"), 1.0))
        painter.setBrush(QBrush(QColor("#0f172a")))
        painter.drawRoundedRect(rect, 5.0, 5.0)

        if self._total_bytes <= 0 or not self._chunks:
            return

        w = rect.width() - 2.0
        h = rect.height() - 2.0
        top = rect.top() + 1.0
        left = rect.left() + 1.0

        painter.setPen(Qt.PenStyle.NoPen)
        for start, end, cur in self._chunks:
            seg_len = max(1, (end - start) + 1)
            x0 = left + (start / self._total_bytes) * w
            seg_w = max(2.0, (seg_len / self._total_bytes) * w)
            done = max(0, min(cur, end + 1) - start)
            ratio = min(1.0, done / seg_len)

            # Segment slot background
            painter.setBrush(QBrush(QColor("#1e293b")))
            painter.drawRect(QRectF(x0, top, max(1.0, seg_w - 1.0), h))

            if ratio > 0.0:
                fill_w = max(1.5, (seg_w - 1.0) * ratio)
                color = QColor("#22c55e") if cur > end else QColor("#3b82f6")
                painter.setBrush(QBrush(color))
                painter.drawRect(QRectF(x0, top, fill_w, h))

                # Bright leading edge for active chunks
                if cur <= end and fill_w >= 3.0:
                    painter.setBrush(QBrush(QColor("#38bdf8")))
                    painter.drawRect(QRectF(x0 + fill_w - 2.0, top, 2.0, h))


class PasteLinksDialog(QDialog):
    """Dialog allowing users to paste raw download URLs directly."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Paste Download Links Directly")
        self.resize(620, 380)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Paste one URL per line (or mixed text containing URLs):"))

        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText("https://filekeeper.net/...\nhttps://filekeeper.net/...")
        layout.addWidget(self.editor)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def raw_text(self) -> str:
        return self.editor.toPlainText()


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("FitGirl Repack Downloader — Sequential Background Automation")
        icon_file = get_resource_path("assets/app.ico")
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))
        self.resize(1120, 780)
        self.setMinimumSize(940, 660)

        self.parts: list[DownloadPart] = []
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.is_running = False
        self.is_fetching = False

        self.signals = WorkerSignals()
        self.signals.links_fetched.connect(self._on_links_fetched)
        self.signals.fetch_failed.connect(self._on_fetch_failed)
        self.signals.part_updated.connect(self._on_part_updated)
        self.signals.log_message.connect(self._append_log)
        self.signals.queue_finished.connect(self._on_queue_finished)

        self._build_ui()
        self._setup_tray()
        self._load_settings()
        self._update_controls()

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # Header
        header = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title_lbl = QLabel("FitGirl Repack Downloader")
        title_lbl.setObjectName("TitleLabel")
        sub_lbl = QLabel(
            "Background browser automation for multi-part links — waits out timers, closes popups, and downloads sequentially."
        )
        sub_lbl.setObjectName("SubtitleLabel")
        title_col.addWidget(title_lbl)
        title_col.addWidget(sub_lbl)
        header.addLayout(title_col, 1)

        self.status_pill = QLabel("Idle")
        self.status_pill.setObjectName("StatusPill")
        header.addWidget(self.status_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Config Card
        cfg_card = QFrame()
        cfg_card.setObjectName("Card")
        cfg_layout = QVBoxLayout(cfg_card)
        cfg_layout.setContentsMargins(14, 12, 14, 12)
        cfg_layout.setSpacing(10)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        grid.addWidget(QLabel("Website / Paste URL:"), 0, 0)
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://paste.fitgirl-repacks.site/?...")
        grid.addWidget(self.url_input, 0, 1)

        self.fetch_btn = QPushButton("Fetch Links")
        self.fetch_btn.setObjectName("FetchBtn")
        self.fetch_btn.clicked.connect(self._fetch_links_only)
        grid.addWidget(self.fetch_btn, 0, 2)

        self.paste_raw_btn = QPushButton("Paste Links...")
        self.paste_raw_btn.clicked.connect(self._open_paste_dialog)
        grid.addWidget(self.paste_raw_btn, 0, 3)

        grid.addWidget(QLabel("Download Folder:"), 1, 0)
        self.dir_input = QLineEdit()
        grid.addWidget(self.dir_input, 1, 1)

        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self._browse_folder)
        grid.addWidget(self.browse_btn, 1, 2)

        self.open_dir_btn = QPushButton("Open Folder")
        self.open_dir_btn.clicked.connect(self._open_download_folder)
        grid.addWidget(self.open_dir_btn, 1, 3)

        grid.setColumnStretch(1, 1)
        cfg_layout.addLayout(grid)

        # Options Rows (2 clean rows so labels never clip)
        opts_row1 = QHBoxLayout()
        opts_row1.setSpacing(18)

        self.headless_chk = QCheckBox("Run in Background (Headless)")
        self.headless_chk.setChecked(True)
        opts_row1.addWidget(self.headless_chk)

        self.skip_chk = QCheckBox("Skip Existing Completed Files")
        self.skip_chk.setChecked(True)
        opts_row1.addWidget(self.skip_chk)

        self.tray_chk = QCheckBox("Minimize to Tray on Close")
        self.tray_chk.setChecked(False)
        opts_row1.addWidget(self.tray_chk)

        opts_row1.addStretch(1)

        self.adv_toggle_btn = QPushButton("Advanced Options ▾")
        self.adv_toggle_btn.setCheckable(True)
        self.adv_toggle_btn.toggled.connect(self._toggle_advanced)
        opts_row1.addWidget(self.adv_toggle_btn)

        cfg_layout.addLayout(opts_row1)

        opts_row2 = QHBoxLayout()
        opts_row2.setSpacing(14)

        opts_row2.addWidget(QLabel("Browser:"))
        self.browser_combo = QComboBox()
        self.browser_combo.addItem("Brave", "brave")
        self.browser_combo.addItem("Auto (Prefer Brave)", "auto")
        self.browser_combo.addItem("Chromium", "chromium")
        self.browser_combo.setMinimumWidth(145)
        opts_row2.addWidget(self.browser_combo)

        opts_row2.addWidget(QLabel("Parallel Parts:"))
        self.parallel_spin = QSpinBox()
        self.parallel_spin.setRange(1, 4)
        self.parallel_spin.setValue(2)
        self.parallel_spin.setFixedWidth(58)
        self.parallel_spin.setToolTip("Number of parts to download simultaneously (default: 2)")
        opts_row2.addWidget(self.parallel_spin)

        opts_row2.addWidget(QLabel("Connections:"))
        self.conns_spin = QSpinBox()
        self.conns_spin.setRange(1, 16)
        self.conns_spin.setValue(8)
        self.conns_spin.setFixedWidth(58)
        self.conns_spin.setToolTip("Parallel HTTP Range connections per file (accelerates host-throttled downloads)")
        opts_row2.addWidget(self.conns_spin)

        opts_row2.addWidget(QLabel("Retries:"))
        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(1, 10)
        self.retries_spin.setValue(3)
        self.retries_spin.setFixedWidth(58)
        opts_row2.addWidget(self.retries_spin)

        opts_row2.addWidget(QLabel("Start Part:"))
        self.start_part_spin = QSpinBox()
        self.start_part_spin.setRange(1, 9999)
        self.start_part_spin.setValue(1)
        self.start_part_spin.setFixedWidth(64)
        self.start_part_spin.setToolTip("Start downloading from this part number (earlier parts are skipped)")
        self.start_part_spin.valueChanged.connect(self._apply_start_part_filter)
        opts_row2.addWidget(self.start_part_spin)

        opts_row2.addStretch(1)
        cfg_layout.addLayout(opts_row2)

        # Advanced collapsible section
        self.adv_panel = QWidget()
        self.adv_panel.setVisible(False)
        adv_grid = QGridLayout(self.adv_panel)
        adv_grid.setContentsMargins(0, 4, 0, 0)
        adv_grid.setHorizontalSpacing(10)
        adv_grid.setVerticalSpacing(8)

        adv_grid.addWidget(QLabel("Paste Password (optional):"), 0, 0)
        self.paste_pwd_input = QLineEdit()
        self.paste_pwd_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.paste_pwd_input.setPlaceholderText("Only if paste is password-protected")
        adv_grid.addWidget(self.paste_pwd_input, 0, 1)

        adv_grid.addWidget(QLabel("File Password (optional):"), 0, 2)
        self.file_pwd_input = QLineEdit()
        self.file_pwd_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.file_pwd_input.setPlaceholderText("Only if FileKeeper asks for file password")
        adv_grid.addWidget(self.file_pwd_input, 0, 3)

        adv_grid.addWidget(QLabel("URL Filter Regex:"), 1, 0)
        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("Leave empty for auto (filekeeper / fuckingfast / .rar / .zip / part)")
        adv_grid.addWidget(self.filter_input, 1, 1)

        adv_grid.addWidget(QLabel("Page Timeout (s):"), 1, 2)
        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(10, 180)
        self.timeout_spin.setValue(30)
        adv_grid.addWidget(self.timeout_spin, 1, 3)

        adv_grid.addWidget(QLabel("Brave Executable (optional):"), 2, 0)
        brave_row = QHBoxLayout()
        brave_row.setContentsMargins(0, 0, 0, 0)
        brave_row.setSpacing(6)
        self.brave_path_input = QLineEdit()
        detected_brave = find_brave_executable() or "Not auto-detected"
        self.brave_path_input.setPlaceholderText(f"Auto: {detected_brave}")
        brave_row.addWidget(self.brave_path_input, 1)
        self.brave_browse_btn = QPushButton("Browse...")
        self.brave_browse_btn.clicked.connect(self._browse_brave_exe)
        brave_row.addWidget(self.brave_browse_btn)
        adv_grid.addLayout(brave_row, 2, 1, 1, 3)

        adv_grid.setColumnStretch(1, 1)
        adv_grid.setColumnStretch(3, 1)
        cfg_layout.addWidget(self.adv_panel)

        root.addWidget(cfg_card)

        # Controls + Overall Progress
        ctrl_card = QFrame()
        ctrl_card.setObjectName("Card")
        ctrl_layout = QVBoxLayout(ctrl_card)
        ctrl_layout.setContentsMargins(14, 10, 14, 10)
        ctrl_layout.setSpacing(8)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        self.start_btn = QPushButton("▶ Start")
        self.start_btn.setObjectName("StartBtn")
        self.start_btn.clicked.connect(self._on_start_clicked)
        btn_row.addWidget(self.start_btn)

        self.pause_btn = QPushButton("⏸ Pause")
        self.pause_btn.setObjectName("PauseBtn")
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        btn_row.addWidget(self.pause_btn)

        self.stop_btn = QPushButton("■ Stop")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        btn_row.addWidget(self.stop_btn)

        btn_row.addStretch(1)

        self.retry_failed_btn = QPushButton("Retry Failed")
        self.retry_failed_btn.clicked.connect(self._retry_failed)
        btn_row.addWidget(self.retry_failed_btn)

        self.clear_done_btn = QPushButton("Clear Completed")
        self.clear_done_btn.clicked.connect(self._clear_completed)
        btn_row.addWidget(self.clear_done_btn)

        self.clear_all_btn = QPushButton("Clear Queue")
        self.clear_all_btn.clicked.connect(self._clear_queue)
        btn_row.addWidget(self.clear_all_btn)

        ctrl_layout.addLayout(btn_row)

        prog_row = QHBoxLayout()
        prog_row.setSpacing(12)
        self.overall_bar = QProgressBar()
        self.overall_bar.setRange(0, 1000)
        self.overall_bar.setValue(0)
        self.overall_bar.setFixedHeight(20)
        prog_row.addWidget(self.overall_bar, 1)

        self.overall_lbl = QLabel("0 / 0 parts  •  0 B  •  Idle")
        self.overall_lbl.setMinimumWidth(270)
        self.overall_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        prog_row.addWidget(self.overall_lbl)
        ctrl_layout.addLayout(prog_row)

        # Plexo-style live multi-chunk panel
        self.chunk_panel = QWidget()
        chunk_vbox = QVBoxLayout(self.chunk_panel)
        chunk_vbox.setContentsMargins(0, 4, 0, 0)
        chunk_vbox.setSpacing(4)

        chunk_hdr = QHBoxLayout()
        self.chunk_title_lbl = QLabel("Multi-Chunk Transfer: Ready")
        self.chunk_title_lbl.setStyleSheet("color: #94a3b8; font-size: 11px; font-weight: 600;")
        chunk_hdr.addWidget(self.chunk_title_lbl, 1)

        self.chunk_stats_lbl = QLabel("0 chunks")
        self.chunk_stats_lbl.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 600;")
        chunk_hdr.addWidget(self.chunk_stats_lbl)
        chunk_vbox.addLayout(chunk_hdr)

        self.chunk_map_bar = ChunkMapBar()
        chunk_vbox.addWidget(self.chunk_map_bar)

        self.chunk_pills_lbl = QLabel("")
        self.chunk_pills_lbl.setStyleSheet("color: #94a3b8; font-family: Consolas, monospace; font-size: 10px;")
        self.chunk_pills_lbl.setWordWrap(True)
        self.chunk_pills_lbl.setVisible(False)
        chunk_vbox.addWidget(self.chunk_pills_lbl)

        ctrl_layout.addWidget(self.chunk_panel)

        root.addWidget(ctrl_card)

        # Parts Queue Table
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["#", "Part / File Name", "Status", "Progress", "Size", "Speed / ETA"])
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_table_menu)
        self.table.itemChanged.connect(self._on_item_changed)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(3, 165)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setVisible(False)

        root.addWidget(self.table, 3)

        # Activity Log
        log_header = QHBoxLayout()
        log_lbl = QLabel("Activity Log")
        log_lbl.setStyleSheet("font-weight: 700; color: #94a3b8;")
        log_header.addWidget(log_lbl)
        log_header.addStretch(1)
        clear_log_btn = QPushButton("Clear Log")
        clear_log_btn.setStyleSheet("padding: 4px 12px;")
        clear_log_btn.clicked.connect(lambda: self.log_box.clear())
        log_header.addWidget(clear_log_btn)
        root.addLayout(log_header)

        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(1000)
        self.log_box.setFont(QFont("Consolas", 10))
        self.log_box.setMinimumHeight(130)
        root.addWidget(self.log_box, 1)

    def _setup_tray(self) -> None:
        icon_file = get_resource_path("assets/app.ico")
        tray_qicon = (
            QIcon(str(icon_file))
            if icon_file.exists()
            else self.style().standardIcon(QStyle.StandardPixmap.SP_ArrowDown)
        )
        self.tray_icon = QSystemTrayIcon(tray_qicon, self)
        self.tray_icon.setToolTip("FitGirl Repack Downloader")
        menu = QMenu(self)
        show_action = QAction("Show Window", self)
        show_action.triggered.connect(self._restore_from_tray)
        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._force_quit)
        menu.addAction(show_action)
        menu.addSeparator()
        menu.addAction(quit_action)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(
            lambda reason: self._restore_from_tray()
            if reason == QSystemTrayIcon.ActivationReason.DoubleClick
            else None
        )
        self.tray_icon.show()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.activateWindow()

    def _force_quit(self) -> None:
        self.tray_chk.setChecked(False)
        self.close()

    def _toggle_advanced(self, checked: bool) -> None:
        self.adv_panel.setVisible(checked)
        self.adv_toggle_btn.setText("Advanced Options ▴" if checked else "Advanced Options ▾")

    def _browse_folder(self) -> None:
        current = self.dir_input.text().strip() or str(Path.home() / "Downloads")
        chosen = QFileDialog.getExistingDirectory(self, "Select Download Folder", current)
        if chosen:
            self.dir_input.setText(chosen)
            self._save_settings()

    def _browse_brave_exe(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select brave.exe",
            self.brave_path_input.text().strip() or r"C:\Program Files\BraveSoftware\Brave-Browser\Application",
            "Executables (*.exe);;All Files (*.*)",
        )
        if chosen:
            self.brave_path_input.setText(chosen)
            self._save_settings()

    def _selected_browser_engine(self) -> str:
        return str(self.browser_combo.currentData() or "brave")

    def _open_download_folder(self) -> None:
        folder = Path(self.dir_input.text().strip() or (Path.home() / "Downloads" / "AutoParts"))
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(str(folder))

    def _open_paste_dialog(self) -> None:
        if self.is_running or self.is_fetching:
            return
        dlg = PasteLinksDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            parts = extract_links_from_raw_input(dlg.raw_text(), self.filter_input.text().strip())
            if not parts:
                QMessageBox.information(self, "No Links", "No valid http/https links were found in the pasted text.")
                return
            self.parts = parts
            self._rebuild_table()
            self._append_log(f"Loaded {len(parts)} link(s) from pasted text.")
            self._update_controls()

    def _current_config(self) -> AppConfig:
        return AppConfig(
            source_url=self.url_input.text().strip(),
            download_dir=self.dir_input.text().strip() or str(Path.home() / "Downloads" / "AutoParts"),
            headless=self.headless_chk.isChecked(),
            skip_existing=self.skip_chk.isChecked(),
            max_retries=self.retries_spin.value(),
            connections=self.conns_spin.value(),
            parallel_parts=self.parallel_spin.value(),
            browser_engine=self._selected_browser_engine(),
            brave_path=self.brave_path_input.text().strip(),
            url_filter_regex=self.filter_input.text().strip(),
            paste_password=self.paste_pwd_input.text(),
            file_password=self.file_pwd_input.text(),
            timeout_seconds=self.timeout_spin.value(),
        )

    def _set_status_pill(self, text: str, bg_hex: str = "#334155") -> None:
        self.status_pill.setText(text)
        self.status_pill.setStyleSheet(
            f"background-color: {bg_hex}; color: #f8fafc; border-radius: 12px; padding: 4px 12px; font-weight: 600; font-size: 12px;"
        )

    def _append_log(self, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_box.appendPlainText(f"[{ts}] {message}")

    def _fetch_links_only(self) -> None:
        self._start_fetch(auto_start_downloads=False)

    def _on_start_clicked(self) -> None:
        self._save_settings()
        if not self.parts:
            url = self.url_input.text().strip()
            if not url:
                QMessageBox.warning(
                    self,
                    "Missing Source",
                    "Enter a Website / Paste URL or click 'Paste Links...' first.",
                )
                return
            self._start_fetch(auto_start_downloads=True)
            return

        # Reset stopped/paused statuses to pending before starting
        for part in self.parts:
            if part.status in (PartStatus.STOPPED, PartStatus.PAUSED):
                part.status = PartStatus.PENDING
        self._rebuild_table()
        self._start_download_worker()

    def _start_fetch(self, auto_start_downloads: bool) -> None:
        cfg = self._current_config()
        if not cfg.source_url:
            QMessageBox.warning(self, "Missing URL", "Please enter a Website / Paste URL.")
            return

        self.is_fetching = True
        self.stop_event.clear()
        self.pause_event.clear()
        self._set_status_pill("Fetching Links...", "#1d4ed8")
        self._update_controls()
        self._append_log(f"Fetching links from: {cfg.source_url}")

        def worker() -> None:
            try:
                parts = fetch_links_from_url(
                    source_url=cfg.source_url,
                    paste_password=cfg.paste_password,
                    filter_regex=cfg.url_filter_regex,
                    headless=cfg.headless,
                    timeout_seconds=cfg.timeout_seconds,
                    browser_engine=cfg.browser_engine,
                    brave_path=cfg.brave_path,
                    brave_profile_dir=cfg.brave_profile_dir,
                    log_cb=lambda m: self.signals.log_message.emit(m),
                    stop_event=self.stop_event,
                )
                self.signals.links_fetched.emit([parts, auto_start_downloads])
            except Exception as exc:
                self.signals.fetch_failed.emit(str(exc))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _on_links_fetched(self, payload: list) -> None:
        parts, auto_start = payload
        self.is_fetching = False
        self.parts = parts
        start_from = self.start_part_spin.value()
        if start_from > 1:
            for p in self.parts:
                p.enabled = p.index >= start_from
        self._rebuild_table()

        if auto_start and not self.stop_event.is_set():
            self._start_download_worker()
        else:
            self._set_status_pill(f"Ready ({len(parts)} parts)", "#334155")
            self._update_controls()

    def _on_fetch_failed(self, err: str) -> None:
        self.is_fetching = False
        self._set_status_pill("Fetch Failed", "#b91c1c")
        self._append_log(f"Link fetch error: {err}")
        self._update_controls()
        QMessageBox.critical(self, "Link Extraction Failed", err)

    def _start_download_worker(self) -> None:
        enabled_pending = [
            p for p in self.parts if p.enabled and p.status not in (PartStatus.COMPLETED, PartStatus.SKIPPED)
        ]
        if not enabled_pending:
            QMessageBox.information(self, "Nothing to Download", "All enabled parts are already completed or skipped.")
            return

        cfg = self._current_config()
        self.is_running = True
        self.stop_event.clear()
        self.pause_event.clear()
        self._set_status_pill("Running in Background" if cfg.headless else "Running (Browser Visible)", "#15803d")
        self._update_controls()
        self._append_log(f"Starting sequential download of {len(enabled_pending)} part(s) -> {cfg.download_dir}")

        def on_part_update(part: DownloadPart) -> None:
            self.signals.part_updated.emit(
                part.index,
                part.status.value,
                part.downloaded_bytes,
                part.total_bytes,
                float(part.speed_bps),
                float(part.eta_seconds),
                part.filename,
                part.error_message,
                list(part.chunks),
            )

        def worker() -> None:
            engine = AutomationDownloader(
                config=cfg,
                stop_event=self.stop_event,
                pause_event=self.pause_event,
                on_part_update=on_part_update,
                on_log=lambda m: self.signals.log_message.emit(m),
            )
            completed, skipped, failed = engine.run_queue(self.parts)
            self.signals.queue_finished.emit(completed, skipped, failed)

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _on_pause_clicked(self) -> None:
        if not self.is_running:
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.setText("⏸ Pause")
            self._set_status_pill("Running in Background" if self.headless_chk.isChecked() else "Running", "#15803d")
        else:
            self.pause_event.set()
            self.pause_btn.setText("▶ Resume")
            self._set_status_pill("Paused", "#b45309")

    def _on_stop_clicked(self) -> None:
        self.stop_event.set()
        self.pause_event.clear()
        self._append_log("Stop requested — finishing active cleanup...")
        self._set_status_pill("Stopping...", "#b91c1c")
        self._update_controls()

    def _on_queue_finished(self, completed: int, skipped: int, failed: int) -> None:
        self.is_running = False
        self.pause_event.clear()
        self.pause_btn.setText("⏸ Pause")

        if self.stop_event.is_set():
            self._set_status_pill("Stopped", "#9f1239")
            self._append_log(f"Queue stopped. Completed: {completed}, Skipped: {skipped}, Failed: {failed}")
        elif failed > 0:
            self._set_status_pill(f"Finished ({failed} failed)", "#b91c1c")
            self._append_log(f"Queue finished with errors. Completed: {completed}, Skipped: {skipped}, Failed: {failed}")
        else:
            self._set_status_pill("All Downloads Complete", "#15803d")
            self._append_log(f"All parts finished! Completed: {completed}, Skipped: {skipped}")
            if self.tray_icon.isVisible():
                self.tray_icon.showMessage(
                    "FitGirl Repack Downloader",
                    f"Finished! Completed: {completed}, Skipped: {skipped}",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )

        self._refresh_overall_stats()
        self._update_controls()
        if failed == 0 and not self.stop_event.is_set():
            self.chunk_title_lbl.setText("Multi-Chunk Transfer: All parts complete")
            self.chunk_stats_lbl.setText("Done")
            self.chunk_pills_lbl.setVisible(False)
            self.chunk_map_bar.clear()

    def _rebuild_table(self) -> None:
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.parts))
        for row, part in enumerate(self.parts):
            idx_item = QTableWidgetItem(f"{part.index:03d}")
            idx_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
            idx_item.setCheckState(Qt.CheckState.Checked if part.enabled else Qt.CheckState.Unchecked)
            self.table.setItem(row, 0, idx_item)

            name_item = QTableWidgetItem(part.filename)
            name_item.setToolTip(part.url)
            self.table.setItem(row, 1, name_item)

            status_item = QTableWidgetItem(part.status.value)
            status_item.setForeground(QColor(STATUS_COLORS.get(part.status, "#e2e8f0")))
            self.table.setItem(row, 2, status_item)

            pbar = QProgressBar()
            pbar.setRange(0, 1000)
            pbar.setValue(int(part.progress_percent * 10))
            pbar.setFormat(f"{part.progress_percent:.1f}%")
            pbar.setFixedHeight(18)
            self.table.setCellWidget(row, 3, pbar)

            size_text = self._format_part_size(part.downloaded_bytes, part.total_bytes)
            self.table.setItem(row, 4, QTableWidgetItem(size_text))
            self.table.setItem(row, 5, QTableWidgetItem(self._format_speed_eta(part.speed_bps, part.eta_seconds, part.error_message)))
        self.table.blockSignals(False)
        self._refresh_overall_stats()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 0:
            return
        row = item.row()
        if 0 <= row < len(self.parts):
            self.parts[row].enabled = item.checkState() == Qt.CheckState.Checked

    def _on_part_updated(
        self,
        part_index: int,
        status_str: str,
        downloaded: int,
        total: int,
        speed_bps: float,
        eta_sec: float,
        filename: str,
        error_msg: str,
        chunks: list | None = None,
    ) -> None:
        row = part_index - 1
        if not (0 <= row < len(self.parts)):
            return

        part = self.parts[row]
        prev_status = part.status
        status_enum = PartStatus(status_str)
        part.status = status_enum
        part.downloaded_bytes = int(downloaded)
        part.total_bytes = int(total)
        part.speed_bps = speed_bps
        part.eta_seconds = eta_sec
        part.filename = filename
        part.error_message = error_msg
        part.chunks = list(chunks) if chunks else []

        self.table.blockSignals(True)
        self.table.item(row, 1).setText(filename)

        status_text = status_str
        if status_enum == PartStatus.WAITING and error_msg:
            status_text = error_msg
        elif status_enum == PartStatus.PAUSED and "verification" in (error_msg or "").lower():
            status_text = "Paused (Verify)"
        elif status_enum == PartStatus.ERROR and error_msg:
            status_text = "Error"

        status_item = self.table.item(row, 2)
        status_item.setText(status_text)
        status_item.setForeground(QColor(STATUS_COLORS.get(status_enum, "#e2e8f0")))
        if error_msg:
            status_item.setToolTip(error_msg)

        pbar = self.table.cellWidget(row, 3)
        if isinstance(pbar, QProgressBar):
            pct = part.progress_percent
            pbar.setValue(int(pct * 10))
            pbar.setFormat(f"{pct:.1f}%")

        self.table.item(row, 4).setText(self._format_part_size(part.downloaded_bytes, part.total_bytes))
        self.table.item(row, 5).setText(self._format_speed_eta(speed_bps, eta_sec, error_msg if status_enum == PartStatus.ERROR else ""))
        self.table.blockSignals(False)

        if status_enum == PartStatus.PAUSED and "verification" in (error_msg or "").lower():
            self.pause_btn.setText("▶ Resume")
            self._set_status_pill("Paused — Verify in Brave, then click Resume", "#b45309")

        if prev_status != status_enum and status_enum in (PartStatus.PREPARING, PartStatus.DOWNLOADING):
            self.table.scrollToItem(self.table.item(row, 0))

        self._update_chunk_visualizer(part)
        self._refresh_overall_stats()

    def _update_chunk_visualizer(self, latest_part: DownloadPart) -> None:
        active_downloading = [p for p in self.parts if p.status == PartStatus.DOWNLOADING]
        display_part = next((p for p in active_downloading if p.chunks and p.total_bytes > 0), latest_part)

        if display_part.chunks and display_part.total_bytes > 0:
            active_c = sum(1 for _, end, cur in display_part.chunks if cur <= end)
            total_c = len(display_part.chunks)
            if len(active_downloading) > 1:
                active_ids = ", ".join(f"#{p.index:03d}" for p in active_downloading[:4])
                total_spd = sum(p.speed_bps for p in active_downloading)
                self.chunk_title_lbl.setText(
                    f"Active Chunks ({len(active_downloading)} parts: {active_ids}) — Showing #{display_part.index:03d} {display_part.filename}"
                )
                speed_txt = f"{format_bytes(total_spd)}/s total" if total_spd > 0 else display_part.status.value
            else:
                self.chunk_title_lbl.setText(f"Active Chunks — #{display_part.index:03d} {display_part.filename}")
                speed_txt = f"{format_bytes(display_part.speed_bps)}/s" if display_part.speed_bps > 0 else display_part.status.value

            self.chunk_stats_lbl.setText(f"{active_c}/{total_c} active chunks • {speed_txt}")
            self.chunk_map_bar.set_chunks(display_part.total_bytes, display_part.chunks)

            pills: list[str] = []
            for idx, (s, e, c) in enumerate(display_part.chunks[:16], start=1):
                seg_len = max(1, (e - s) + 1)
                pct = min(100, int((max(0, min(c, e + 1) - s) / seg_len) * 100))
                pills.append(f"C{idx}:{pct:3d}%")
            if len(display_part.chunks) > 16:
                pills.append(f"+{len(display_part.chunks) - 16} more")
            self.chunk_pills_lbl.setText("   ".join(pills))
            self.chunk_pills_lbl.setVisible(True)
        elif display_part.status == PartStatus.COMPLETED and not active_downloading:
            self.chunk_title_lbl.setText(f"Completed — #{display_part.index:03d} {display_part.filename}")
            self.chunk_stats_lbl.setText("100%")
            self.chunk_pills_lbl.setVisible(False)
            if display_part.total_bytes > 0:
                self.chunk_map_bar.set_chunks(
                    display_part.total_bytes, [(0, display_part.total_bytes - 1, display_part.total_bytes)]
                )
        elif display_part.status in (PartStatus.PREPARING, PartStatus.WAITING) and not active_downloading:
            self.chunk_title_lbl.setText(f"Preparing — #{display_part.index:03d} {display_part.filename}")
            self.chunk_stats_lbl.setText(display_part.error_message or display_part.status.value)
            self.chunk_pills_lbl.setVisible(False)
            self.chunk_map_bar.clear()

    @staticmethod
    def _format_part_size(downloaded: int, total: int) -> str:
        if total > 0:
            return f"{format_bytes(downloaded)} / {format_bytes(total)}"
        if downloaded > 0:
            return format_bytes(downloaded)
        return "--"

    @staticmethod
    def _format_speed_eta(speed_bps: float, eta_sec: float, err_msg: str) -> str:
        if err_msg and speed_bps <= 0:
            return err_msg[:42] + ("..." if len(err_msg) > 42 else "")
        if speed_bps > 0:
            return f"{format_bytes(speed_bps)}/s • {format_duration(eta_sec)}"
        return "--"

    def _refresh_overall_stats(self) -> None:
        enabled = [p for p in self.parts if p.enabled]
        total_parts = len(enabled)
        done_parts = sum(1 for p in enabled if p.status in (PartStatus.COMPLETED, PartStatus.SKIPPED))
        total_bytes = sum(p.total_bytes for p in enabled if p.total_bytes > 0)
        done_bytes = sum(p.downloaded_bytes for p in enabled)
        active_speed = sum(p.speed_bps for p in enabled if p.status == PartStatus.DOWNLOADING)

        if total_parts == 0:
            self.overall_bar.setValue(0)
            self.overall_lbl.setText("0 / 0 parts  •  0 B  •  Idle")
            return

        # Blend part count + active progress for smooth bar even when sizes of unvisited parts aren't known yet
        pct_sum = sum(p.progress_percent for p in enabled)
        overall_pct = pct_sum / total_parts
        self.overall_bar.setValue(int(overall_pct * 10))
        self.overall_bar.setFormat(f"{overall_pct:.1f}%")

        size_str = f"{format_bytes(done_bytes)} / {format_bytes(total_bytes)}" if total_bytes > 0 else format_bytes(done_bytes)
        speed_str = f"{format_bytes(active_speed)}/s" if active_speed > 0 else "Idle"
        self.overall_lbl.setText(f"{done_parts} / {total_parts} parts  •  {size_str}  •  {speed_str}")

    def _show_table_menu(self, pos) -> None:
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()})
        if not rows:
            return
        menu = QMenu(self)
        enable_act = QAction("Enable Selected", self)
        disable_act = QAction("Disable Selected", self)
        retry_act = QAction("Reset / Retry Selected", self)
        open_url_act = QAction("Open First Selected URL in Brave", self)

        enable_act.triggered.connect(lambda: self._set_rows_enabled(rows, True))
        disable_act.triggered.connect(lambda: self._set_rows_enabled(rows, False))
        retry_act.triggered.connect(lambda: self._reset_rows(rows))
        open_url_act.triggered.connect(
            lambda: open_url_in_browser(
                self.parts[rows[0]].url,
                self._selected_browser_engine(),
                self.brave_path_input.text().strip(),
            )
        )

        menu.addAction(enable_act)
        menu.addAction(disable_act)
        menu.addAction(retry_act)
        menu.addSeparator()
        menu.addAction(open_url_act)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _apply_start_part_filter(self, start_from: int) -> None:
        if self.is_running or not self.parts:
            return
        self.table.blockSignals(True)
        for row, p in enumerate(self.parts):
            p.enabled = p.index >= start_from
            item = self.table.item(row, 0)
            if item is not None:
                item.setCheckState(Qt.CheckState.Checked if p.enabled else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._refresh_overall_stats()

    def _set_rows_enabled(self, rows: list[int], enabled: bool) -> None:
        if self.is_running:
            return
        self.table.blockSignals(True)
        for r in rows:
            if 0 <= r < len(self.parts):
                self.parts[r].enabled = enabled
                self.table.item(r, 0).setCheckState(Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._refresh_overall_stats()

    def _reset_rows(self, rows: list[int]) -> None:
        if self.is_running:
            return
        for r in rows:
            if 0 <= r < len(self.parts):
                p = self.parts[r]
                p.status = PartStatus.PENDING
                p.error_message = ""
                p.speed_bps = 0.0
                p.eta_seconds = 0.0
        self._rebuild_table()

    def _retry_failed(self) -> None:
        if self.is_running:
            return
        count = 0
        for p in self.parts:
            if p.status in (PartStatus.ERROR, PartStatus.STOPPED):
                p.status = PartStatus.PENDING
                p.error_message = ""
                count += 1
        if count:
            self._rebuild_table()
            self._start_download_worker()

    def _clear_completed(self) -> None:
        if self.is_running:
            return
        self.parts = [p for p in self.parts if p.status not in (PartStatus.COMPLETED, PartStatus.SKIPPED)]
        for idx, part in enumerate(self.parts, start=1):
            part.index = idx
        self._rebuild_table()
        self._update_controls()

    def _clear_queue(self) -> None:
        if self.is_running:
            return
        self.parts.clear()
        self._rebuild_table()
        self._set_status_pill("Idle", "#334155")
        self._update_controls()

    def _update_controls(self) -> None:
        busy = self.is_running or self.is_fetching
        self.start_btn.setEnabled(not busy)
        self.fetch_btn.setEnabled(not busy)
        self.paste_raw_btn.setEnabled(not busy)
        self.url_input.setEnabled(not busy)
        self.dir_input.setEnabled(not busy)
        self.browse_btn.setEnabled(not busy)
        self.headless_chk.setEnabled(not busy)
        self.skip_chk.setEnabled(not busy)
        self.browser_combo.setEnabled(not busy)
        self.parallel_spin.setEnabled(not busy)
        self.conns_spin.setEnabled(not busy)
        self.retries_spin.setEnabled(not busy)
        self.start_part_spin.setEnabled(not busy)
        self.clear_done_btn.setEnabled(not busy and bool(self.parts))
        self.clear_all_btn.setEnabled(not busy and bool(self.parts))
        self.retry_failed_btn.setEnabled(
            not busy and any(p.status in (PartStatus.ERROR, PartStatus.STOPPED) for p in self.parts)
        )

        self.pause_btn.setEnabled(self.is_running)
        self.stop_btn.setEnabled(busy)

    def _load_settings(self) -> None:
        default_dir = str(Path.home() / "Downloads" / "AutoParts")
        self.dir_input.setText(default_dir)
        if not SETTINGS_PATH.exists():
            return
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            self.url_input.setText(data.get("source_url", ""))
            self.dir_input.setText(data.get("download_dir", default_dir))
            self.headless_chk.setChecked(bool(data.get("headless", True)))
            self.skip_chk.setChecked(bool(data.get("skip_existing", True)))
            self.tray_chk.setChecked(bool(data.get("minimize_to_tray", False)))
            self.retries_spin.setValue(int(data.get("max_retries", 3)))
            self.parallel_spin.setValue(int(data.get("parallel_parts", 2)))
            self.conns_spin.setValue(int(data.get("connections", 8)))
            saved_engine = data.get("browser_engine", "brave")
            idx = self.browser_combo.findData(saved_engine)
            if idx >= 0:
                self.browser_combo.setCurrentIndex(idx)
            self.brave_path_input.setText(data.get("brave_path", ""))
            self.filter_input.setText(data.get("url_filter_regex", ""))
            self.timeout_spin.setValue(int(data.get("timeout_seconds", 30)))
        except Exception:
            pass

    def _save_settings(self) -> None:
        data = {
            "source_url": self.url_input.text().strip(),
            "download_dir": self.dir_input.text().strip(),
            "headless": self.headless_chk.isChecked(),
            "skip_existing": self.skip_chk.isChecked(),
            "minimize_to_tray": self.tray_chk.isChecked(),
            "max_retries": self.retries_spin.value(),
            "parallel_parts": self.parallel_spin.value(),
            "connections": self.conns_spin.value(),
            "browser_engine": self._selected_browser_engine(),
            "brave_path": self.brave_path_input.text().strip(),
            "url_filter_regex": self.filter_input.text().strip(),
            "timeout_seconds": self.timeout_spin.value(),
        }
        try:
            SETTINGS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def closeEvent(self, event) -> None:
        if (self.is_running or self.is_fetching) and self.tray_chk.isChecked():
            event.ignore()
            self.hide()
            self.tray_icon.showMessage(
                "FitGirl Repack Downloader",
                "Downloads continue running in the background.",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )
            return

        if self.is_running or self.is_fetching:
            reply = QMessageBox.question(
                self,
                "Downloads In Progress",
                "Downloads are currently active. Stop and exit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.stop_event.set()
            self.pause_event.clear()
            if self.worker_thread and self.worker_thread.is_alive():
                self.worker_thread.join(timeout=3.0)

        self._save_settings()
        self.tray_icon.hide()
        super().closeEvent(event)


def _apply_dark_palette(app: QApplication) -> None:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#e2e8f0"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#0f172a"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#141f35"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#1e293b"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#f8fafc"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#f1f5f9"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#1e293b"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#f8fafc"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2563eb"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Mid, QColor("#475569"))
    palette.setColor(QPalette.ColorRole.Dark, QColor("#0f172a"))
    app.setPalette(palette)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("FitGirl Repack Downloader")
    icon_file = get_resource_path("assets/app.ico")
    if icon_file.exists():
        app.setWindowIcon(QIcon(str(icon_file)))
    app.setStyle("Fusion")
    _apply_dark_palette(app)
    app.setStyleSheet(DARK_STYLESHEET)
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
