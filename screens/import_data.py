from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from database import auth, import_service, incremental_sql_import
from ui import components as ui
from ui.async_worker import run_in_background, suspend_table_layout
from ui.theme import FONT_FAMILY, palette


# ── Step Indicator Bar ────────────────────────────────────────────────────────

class StepIndicatorBar(QFrame):
    """Clean, horizontal 4-step wizard progress indicator."""

    step_clicked = Signal(int)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("StepIndicatorBar")
        self._current_step = 0
        self._completed_steps: set[int] = set()

        self._steps = [
            ("1", "Choose Master"),
            ("2", "Select File"),
            ("3", "Match Columns"),
            ("4", "Review & Import"),
        ]

        self._buttons: list[QPushButton] = []
        self._arrows: list[QLabel] = []

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)

        for i, (num, label) in enumerate(self._steps):
            btn = QPushButton(f"  {num}  {label}  ")
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda checked=False, idx=i: self._on_step_click(idx))
            self._buttons.append(btn)
            layout.addWidget(btn)

            if i < len(self._steps) - 1:
                arrow = QLabel("→")
                arrow.setAlignment(Qt.AlignCenter)
                self._arrows.append(arrow)
                layout.addWidget(arrow)

        layout.addStretch()
        self.refresh_theme()

    def set_step(self, current: int, completed: set[int] | None = None) -> None:
        self._current_step = current
        if completed is not None:
            self._completed_steps = set(completed)
        self.refresh_theme()

    def _on_step_click(self, index: int) -> None:
        # User can navigate to current step, any completed step, or Step 0/1
        if index <= max(self._completed_steps, default=0) + 1 or index <= self._current_step:
            self.step_clicked.emit(index)

    def refresh_theme(self, p: dict[str, str] | None = None) -> None:
        p = p or palette()
        self.setStyleSheet(
            f"#StepIndicatorBar {{ background-color: {p['surface_alt']};"
            f" border-bottom: 1px solid {p['border']}; }}"
        )

        for i, btn in enumerate(self._buttons):
            num, label = self._steps[i]
            is_active = (i == self._current_step)
            is_done = (i in self._completed_steps)
            can_click = (i <= max(self._completed_steps, default=0) + 1 or i <= self._current_step)

            if is_done and not is_active:
                btn.setText(f"  ✓  {label}  ")
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {p['surface']}; color: {p['success']};"
                    f" border: 1px solid {p['success']}; border-radius: 14px;"
                    f" font-weight: bold; font-size: 12px; padding: 4px 10px; }}"
                    f"QPushButton:hover {{ background-color: {p['selected']}; }}"
                )
                btn.setEnabled(True)
            elif is_active:
                btn.setText(f"  {num}  {label}  ")
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {p['accent']}; color: #ffffff;"
                    f" border: 1px solid {p['accent_hover']}; border-radius: 14px;"
                    f" font-weight: bold; font-size: 12px; padding: 4px 12px; }}"
                )
                btn.setEnabled(True)
            else:
                btn.setText(f"  {num}  {label}  ")
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: transparent; color: {p['text_dim']};"
                    f" border: 1px dashed {p['border']}; border-radius: 14px;"
                    f" font-size: 12px; padding: 4px 10px; }}"
                    f"QPushButton:hover {{ border-color: {p['accent']}; color: {p['text']}; }}"
                )
                btn.setEnabled(can_click)

        for arrow in self._arrows:
            arrow.setStyleSheet(f"color: {p['text_dim']}; font-weight: bold; font-size: 13px;")


# ── Metric Dashboard Card ────────────────────────────────────────────────────

class MetricCard(QFrame):
    """Compact summary card displaying a single validation metric."""

    def __init__(self, title: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("MetricCard")
        self._title_text = title
        self._color_role = "neutral"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(2)

        self._value_lbl = QLabel("0")
        self._value_lbl.setAlignment(Qt.AlignCenter)
        self._value_lbl.setFont(ui.readable_font(20, bold=True))
        layout.addWidget(self._value_lbl)

        self._title_lbl = QLabel(title.upper())
        self._title_lbl.setAlignment(Qt.AlignCenter)
        self._title_lbl.setFont(ui.readable_font(10, bold=True))
        layout.addWidget(self._title_lbl)

        self.refresh_theme()

    def set_value(self, val: int | str, color_role: str = "neutral") -> None:
        self._value_lbl.setText(str(val))
        self._color_role = color_role
        self.refresh_theme()

    def refresh_theme(self, p: dict[str, str] | None = None) -> None:
        p = p or palette()
        self.setStyleSheet(
            f"#MetricCard {{ background-color: {p['surface']};"
            f" border: 1px solid {p['border']}; border-radius: 4px; }}"
        )
        self._title_lbl.setStyleSheet(f"color: {p['text_dim']};")

        color_map = {
            "neutral": p["text"],
            "success": p["success"],
            "danger": p["danger"],
            "warning": p["warning"],
        }
        val_color = color_map.get(self._color_role, p["text"])
        self._value_lbl.setStyleSheet(f"color: {val_color};")


# ── Collapsible Advanced Options Section ─────────────────────────────────────

class CollapsibleSection(QWidget):
    """Toggleable collapsible panel for Advanced Options."""

    def __init__(self, title: str = "Advanced Options", parent: QWidget | None = None):
        super().__init__(parent)
        self._is_expanded = False
        self._title_text = title

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        self._toggle_btn = QPushButton(f"▶  {title}")
        self._toggle_btn.setCursor(Qt.PointingHandCursor)
        self._toggle_btn.setCheckable(True)
        self._toggle_btn.setChecked(False)
        self._toggle_btn.clicked.connect(self._toggle)
        outer.addWidget(self._toggle_btn)

        self._container = QFrame()
        self._container.setObjectName("CollapsibleContainer")
        self._container_layout = QVBoxLayout(self._container)
        self._container_layout.setContentsMargins(12, 10, 12, 10)
        self._container_layout.setSpacing(8)
        self._container.setVisible(False)
        outer.addWidget(self._container)

        self.refresh_theme()

    def _toggle(self) -> None:
        self._is_expanded = not self._is_expanded
        self._toggle_btn.setText(f"{'▼' if self._is_expanded else '▶'}  {self._title_text}")
        self._container.setVisible(self._is_expanded)

    def add_widget(self, widget: QWidget) -> None:
        self._container_layout.addWidget(widget)

    def add_layout(self, layout) -> None:
        self._container_layout.addLayout(layout)

    def refresh_theme(self, p: dict[str, str] | None = None) -> None:
        p = p or palette()
        self._toggle_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['surface_alt']}; color: {p['text']};"
            f" border: 1px solid {p['border']}; border-radius: 4px;"
            f" font-weight: bold; font-size: 12px; padding: 6px 12px; text-align: left; }}"
            f"QPushButton:hover {{ background-color: {p['surface']}; }}"
        )
        self._container.setStyleSheet(
            f"#CollapsibleContainer {{ background-color: {p['surface_alt']};"
            f" border: 1px solid {p['border']}; border-radius: 4px; }}"
        )


# ── Main Import Data Page ────────────────────────────────────────────────────

class ImportDataPage(QWidget):
    """Modern 4-step master-data import wizard + incremental .sql importer.

    Modes:
      - Master Import (CSV / Excel): 4-step wizard for Company, Item, Supplier, Customer, Doctor, etc.
      - Add data from old software (.sql): Read-only dry-run analysis, validated backup,
        atomic incremental import, and post-import verification report.
    """

    _sql_progress = Signal(str, int, str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ImportDataPage")

        self._data: dict[str, Any] | None = None
        self._preview: dict[str, Any] | None = None
        self._mapping: dict[str, str] = {}
        self._file_path: str = ""

        # Incremental .sql state
        self._sql_file_path: str = ""
        self._sql_analysis: dict[str, Any] | None = None
        self._sql_apply_result: dict[str, Any] | None = None
        self._sql_busy: bool = False
        self._sql_progress.connect(self._on_sql_progress)

        # Main Layout
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Page Header Strip
        self._page_header = ui.PageHeader("Master / Import Data")
        
        # Header action buttons (secondary actions)
        self._btn_template = ui.ActionButton("Download Template", "secondary", height=28)
        self._btn_template.setToolTip("Download blank CSV/Excel template with supported fields")
        self._btn_template.clicked.connect(self._template)
        
        self._btn_history = ui.ActionButton("Import History", "secondary", height=28)
        self._btn_history.setToolTip("View audit log of previous imports")
        self._btn_history.clicked.connect(self._history)
        
        self._page_header.add_actions([self._btn_template, self._btn_history])
        root.addWidget(self._page_header)

        # 1b. Mode Switcher Bar (Master CSV/XLSX vs Incremental .sql)
        self._mode_bar = QFrame()
        self._mode_bar.setObjectName("ImportModeBar")
        mode_layout = QHBoxLayout(self._mode_bar)
        mode_layout.setContentsMargins(14, 8, 14, 8)
        mode_layout.setSpacing(10)

        mode_lbl = QLabel("Import Mode:")
        mode_lbl.setFont(ui.readable_font(12, bold=True))
        mode_layout.addWidget(mode_lbl)

        self._btn_mode_csv = QPushButton("📋  Master Import (CSV / Excel)")
        self._btn_mode_csv.setObjectName("ModeBtnCsv")
        self._btn_mode_csv.setCursor(Qt.PointingHandCursor)
        self._btn_mode_csv.setCheckable(True)
        self._btn_mode_csv.setChecked(True)
        self._btn_mode_csv.clicked.connect(lambda: self._set_import_mode("csv"))
        mode_layout.addWidget(self._btn_mode_csv)

        self._btn_mode_sql = QPushButton("🗄️  Add data from old software (.sql)")
        self._btn_mode_sql.setObjectName("ModeBtnSql")
        self._btn_mode_sql.setCursor(Qt.PointingHandCursor)
        self._btn_mode_sql.setCheckable(True)
        self._btn_mode_sql.setChecked(False)
        self._btn_mode_sql.clicked.connect(lambda: self._set_import_mode("sql"))
        mode_layout.addWidget(self._btn_mode_sql)

        mode_layout.addStretch()
        root.addWidget(self._mode_bar)

        # Outer Mode Stack: 0 = CSV/XLSX 4-step wizard, 1 = Incremental .sql flow
        self._mode_stack = QStackedWidget()
        root.addWidget(self._mode_stack, 1)

        csv_container = QWidget()
        csv_layout = QVBoxLayout(csv_container)
        csv_layout.setContentsMargins(0, 0, 0, 0)
        csv_layout.setSpacing(0)

        # 2. Step Indicator Bar
        self._step_bar = StepIndicatorBar()
        self._step_bar.step_clicked.connect(self._go_to_step)
        csv_layout.addWidget(self._step_bar)

        # 3. Wizard Stack (Pages 0, 1, 2)
        # Page 0: Initial View (Step 1: Choose Master + Step 2: Select File)
        # Page 1: Step 3 (Match Columns)
        # Page 2: Step 4 (Review and Import)
        self._stack = QStackedWidget()
        csv_layout.addWidget(self._stack, 1)
        self._mode_stack.addWidget(csv_container)

        self._build_page_0_setup()
        self._build_page_1_mapping()
        self._build_page_2_review()
        self._build_sql_import_panel()

        self._update_wizard_state(step=0)
        self._set_import_mode("csv")
        self.refresh_theme()

    # ── Wizard Page 0: Choose Master & Select File (Steps 1 & 2) ─────────────

    def _build_page_0_setup(self) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(14)

        # ── Step 1: Choose What to Import Card ──
        self._card_step1 = QFrame()
        self._card_step1.setObjectName("Step1Card")
        step1_layout = QVBoxLayout(self._card_step1)
        step1_layout.setContentsMargins(14, 12, 14, 12)
        step1_layout.setSpacing(10)

        s1_title_row = QHBoxLayout()
        s1_title = QLabel("Step 1 — Choose What to Import")
        s1_title.setFont(ui.readable_font(13, bold=True))
        s1_title_row.addWidget(s1_title)
        s1_title_row.addStretch()
        step1_layout.addLayout(s1_title_row)

        s1_desc = QLabel("Select the type of master records you want to import into your pharmacy system:")
        s1_desc.setStyleSheet(ui.label_style(dim=True))
        step1_layout.addWidget(s1_desc)

        # Dropdown selection
        select_row = QHBoxLayout()
        lbl_master = QLabel("Master Type:")
        lbl_master.setFont(ui.readable_font(12, bold=True))
        select_row.addWidget(lbl_master)

        self._master_combo = ui.style_combo(QComboBox())
        self._master_combo.setMinimumWidth(220)
        self._master_combo.addItems([import_service.DISPLAY_NAMES[m] for m in import_service.MASTER_TYPES])
        self._master_combo.currentTextChanged.connect(self._on_master_changed)
        select_row.addWidget(self._master_combo)

        # Quick-select master pills
        select_row.addSpacing(16)
        lbl_quick = QLabel("Quick Select:")
        lbl_quick.setStyleSheet(ui.label_style(dim=True))
        select_row.addWidget(lbl_quick)

        self._master_pill_group = QButtonGroup(self)
        for m in import_service.MASTER_TYPES:
            d_name = import_service.DISPLAY_NAMES[m]
            pill = QPushButton(d_name)
            pill.setCursor(Qt.PointingHandCursor)
            pill.clicked.connect(lambda checked=False, name=d_name: self._master_combo.setCurrentText(name))
            select_row.addWidget(pill)

        select_row.addStretch()
        step1_layout.addLayout(select_row)

        # Master info badge
        self._master_info_lbl = QLabel()
        self._master_info_lbl.setWordWrap(True)
        self._master_info_lbl.setStyleSheet(
            "padding: 8px 12px; border-radius: 4px; font-size: 12px;"
        )
        step1_layout.addWidget(self._master_info_lbl)
        self._update_master_info()

        layout.addWidget(self._card_step1)

        # ── Step 2: Select Your File Card ──
        self._card_step2 = QFrame()
        self._card_step2.setObjectName("Step2Card")
        step2_layout = QVBoxLayout(self._card_step2)
        step2_layout.setContentsMargins(14, 12, 14, 12)
        step2_layout.setSpacing(10)

        s2_title_row = QHBoxLayout()
        s2_title = QLabel("Step 2 — Select Your File")
        s2_title.setFont(ui.readable_font(13, bold=True))
        s2_title_row.addWidget(s2_title)
        s2_title_row.addStretch()
        step2_layout.addLayout(s2_title_row)

        # File Dropzone / Status Box
        self._dropzone = QFrame()
        self._dropzone.setObjectName("FileDropzone")
        dz_layout = QHBoxLayout(self._dropzone)
        dz_layout.setContentsMargins(14, 12, 14, 12)
        dz_layout.setSpacing(12)

        self._file_icon_lbl = QLabel("📁")
        self._file_icon_lbl.setFont(ui.readable_font(24))
        dz_layout.addWidget(self._file_icon_lbl)

        file_text_vbox = QVBoxLayout()
        file_text_vbox.setSpacing(3)
        self._file_name_lbl = QLabel("No file selected")
        self._file_name_lbl.setFont(ui.readable_font(13, bold=True))
        file_text_vbox.addWidget(self._file_name_lbl)

        self._file_details_lbl = QLabel("Please choose a CSV or Excel (.xlsx) file to import.")
        self._file_details_lbl.setStyleSheet(ui.label_style(dim=True))
        file_text_vbox.addWidget(self._file_details_lbl)
        dz_layout.addLayout(file_text_vbox, 1)

        # Primary Browse button
        self._btn_browse = ui.ActionButton("Browse File", "primary", height=34)
        self._btn_browse.clicked.connect(self._browse)
        dz_layout.addWidget(self._btn_browse)

        # Refresh / Inspect button
        self._btn_inspect = ui.ActionButton("Inspect File", "secondary", height=34)
        self._btn_inspect.setEnabled(False)
        self._btn_inspect.clicked.connect(self._inspect)
        dz_layout.addWidget(self._btn_inspect)

        step2_layout.addWidget(self._dropzone)

        # Excel Sheet Selector (revealed if workbook has multiple sheets)
        self._sheet_row_widget = QWidget()
        sheet_row = QHBoxLayout(self._sheet_row_widget)
        sheet_row.setContentsMargins(0, 0, 0, 0)
        sheet_row.setSpacing(8)

        lbl_sheet = QLabel("Worksheet in Excel Workbook:")
        lbl_sheet.setFont(ui.readable_font(12, bold=True))
        sheet_row.addWidget(lbl_sheet)

        self._sheet_combo = ui.style_combo(QComboBox())
        self._sheet_combo.setMinimumWidth(200)
        self._sheet_combo.currentTextChanged.connect(self._on_sheet_changed)
        sheet_row.addWidget(self._sheet_combo)
        sheet_row.addStretch()
        self._sheet_row_widget.setVisible(False)
        step2_layout.addWidget(self._sheet_row_widget)

        # Format help text
        fmt_note = QLabel("✓ Supported formats: UTF-8 CSV (.csv) and Microsoft Excel (.xlsx).  Legacy .xls is not supported.")
        fmt_note.setStyleSheet(ui.label_style(dim=True))
        step2_layout.addWidget(fmt_note)

        layout.addWidget(self._card_step2)

        # ── Helpful Instructions Card ──
        self._guide_box = QFrame()
        self._guide_box.setObjectName("GuideBox")
        guide_layout = QVBoxLayout(self._guide_box)
        guide_layout.setContentsMargins(12, 10, 12, 10)
        guide_layout.setSpacing(4)

        guide_title = QLabel("💡 Master Data Import Guide")
        guide_title.setFont(ui.readable_font(12, bold=True))
        guide_layout.addWidget(guide_title)

        guide_text = QLabel(
            "• Step 1: Pick the master type (e.g., Company, Item, Supplier, Customer).\n"
            "• Step 2: Browse and inspect your CSV or Excel file.\n"
            "• Step 3: Match your spreadsheet columns with pharmacy application fields.\n"
            "• Step 4: Review data preview, check validation results, and confirm import.\n"
            "• Safety: Preview and validation are 100% read-only. Database writes only happen when you click 'Import Data'."
        )
        guide_text.setStyleSheet(ui.label_style(dim=True))
        guide_layout.addWidget(guide_text)
        layout.addWidget(self._guide_box)

        # ── Prominent Card for Incremental .sql Import ──
        self._card_sql_promo = QFrame()
        self._card_sql_promo.setObjectName("SqlPromoCard")
        promo_layout = QHBoxLayout(self._card_sql_promo)
        promo_layout.setContentsMargins(14, 12, 14, 12)
        promo_layout.setSpacing(14)

        promo_icon = QLabel("🗄️")
        promo_icon.setFont(ui.readable_font(22))
        promo_layout.addWidget(promo_icon)

        promo_text_col = QVBoxLayout()
        promo_text_col.setSpacing(3)
        promo_title = QLabel("Add data from old software (.sql)")
        promo_title.setFont(ui.readable_font(13, bold=True))
        promo_text_col.addWidget(promo_title)

        promo_desc = QLabel(
            "Bring in new sales bills, purchases, credit/debit notes, stock adjustments, receipts, payments, "
            "and masters from a Pharma-WINNER MySQL (.sql) dump after your current cutoff. "
            "Runs a read-only dry run first and creates a SHA-256 validated backup before writing."
        )
        promo_desc.setWordWrap(True)
        promo_desc.setStyleSheet(ui.label_style(dim=True))
        promo_text_col.addWidget(promo_desc)
        promo_layout.addLayout(promo_text_col, 1)

        self._btn_open_sql_mode = ui.ActionButton("Open .sql Importer →", "primary", height=34)
        self._btn_open_sql_mode.clicked.connect(lambda: self._set_import_mode("sql"))
        promo_layout.addWidget(self._btn_open_sql_mode)

        layout.addWidget(self._card_sql_promo)

        layout.addStretch()

        # ── Bottom Action Bar for Page 0 ──
        bot_bar = QHBoxLayout()
        self._btn_step1_next = ui.ActionButton("Inspect File & Match Columns →", "primary", height=36)
        self._btn_step1_next.setEnabled(False)
        self._btn_step1_next.clicked.connect(self._inspect_and_proceed)
        bot_bar.addStretch()
        bot_bar.addWidget(self._btn_step1_next)
        layout.addLayout(bot_bar)

        scroll.setWidget(container)
        self._stack.addWidget(scroll)

    # ── Wizard Page 1: Match Your Columns (Step 3) ───────────────────────────

    def _build_page_1_mapping(self) -> None:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)

        # Top breadcrumb / source chip
        top_bar = QHBoxLayout()
        self._mapping_title = QLabel("Step 3 — Match Your Columns")
        self._mapping_title.setFont(ui.readable_font(13, bold=True))
        top_bar.addWidget(self._mapping_title)

        top_bar.addSpacing(16)
        self._mapping_info_chip = QLabel("")
        self._mapping_info_chip.setStyleSheet(
            "padding: 4px 10px; border-radius: 12px; font-size: 11px; font-weight: bold;"
        )
        top_bar.addWidget(self._mapping_info_chip)

        top_bar.addStretch()

        # Sheet selector on mapping page as well (for quick sheet switching)
        self._mapping_sheet_label = QLabel("Worksheet:")
        self._mapping_sheet_label.setFont(ui.readable_font(12, bold=True))
        top_bar.addWidget(self._mapping_sheet_label)

        self._mapping_sheet_combo = ui.style_combo(QComboBox())
        self._mapping_sheet_combo.setMinimumWidth(160)
        self._mapping_sheet_combo.currentTextChanged.connect(self._on_mapping_sheet_changed)
        top_bar.addWidget(self._mapping_sheet_combo)

        layout.addLayout(top_bar)

        # Toolbar above mapping table
        tb_layout = QHBoxLayout()
        self._btn_auto_map = ui.ActionButton("Auto Match Columns", "primary", height=30)
        self._btn_auto_map.clicked.connect(self._auto_map)
        tb_layout.addWidget(self._btn_auto_map)

        self._mapping_status_lbl = QLabel("Map each source column to a target application field.")
        self._mapping_status_lbl.setStyleSheet(ui.label_style(dim=True))
        tb_layout.addWidget(self._mapping_status_lbl)

        tb_layout.addStretch()
        layout.addLayout(tb_layout)

        # Missing required fields alert banner
        self._missing_req_banner = QFrame()
        self._missing_req_banner.setObjectName("MissingReqBanner")
        mrb_layout = QHBoxLayout(self._missing_req_banner)
        mrb_layout.setContentsMargins(10, 6, 10, 6)
        self._missing_req_lbl = QLabel("")
        self._missing_req_lbl.setFont(ui.readable_font(11, bold=True))
        mrb_layout.addWidget(self._missing_req_lbl)
        self._missing_req_banner.setVisible(False)
        layout.addWidget(self._missing_req_banner)

        # Mapping Table: [File Column | Import Into | Result]
        self._mapping_table = QTableWidget(0, 3)
        self._mapping_table.setHorizontalHeaderLabels(["File Column", "Import Into", "Result"])
        ui.style_data_table(self._mapping_table, stretch_columns=(0, 1))
        self._mapping_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self._mapping_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self._mapping_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._mapping_table.verticalHeader().setDefaultSectionSize(ui.ROW_HEIGHT)
        layout.addWidget(self._mapping_table, 1)

        # Bottom Navigation Bar
        bot_bar = QHBoxLayout()
        btn_back = ui.ActionButton("← Back to File Selection", "secondary", height=34)
        btn_back.clicked.connect(lambda: self._go_to_step(1))
        bot_bar.addWidget(btn_back)

        bot_bar.addStretch()

        self._btn_step2_next = ui.ActionButton("Validate & Review Data →", "primary", height=34)
        self._btn_step2_next.clicked.connect(self._validate_and_proceed)
        bot_bar.addWidget(self._btn_step2_next)

        layout.addLayout(bot_bar)

        self._stack.addWidget(container)

    # ── Wizard Page 2: Review and Import (Step 4) ────────────────────────────

    def _build_page_2_review(self) -> None:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)

        # Top strip
        top_bar = QHBoxLayout()
        self._review_title = QLabel("Step 4 — Review and Import")
        self._review_title.setFont(ui.readable_font(13, bold=True))
        top_bar.addWidget(self._review_title)

        top_bar.addSpacing(16)
        self._review_info_chip = QLabel("")
        self._review_info_chip.setStyleSheet(
            "padding: 4px 10px; border-radius: 12px; font-size: 11px; font-weight: bold;"
        )
        top_bar.addWidget(self._review_info_chip)
        top_bar.addStretch()
        layout.addLayout(top_bar)

        # ── Metric Dashboard Cards ──
        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(10)

        self._card_total = MetricCard("Total Rows Found")
        self._card_valid = MetricCard("Valid Rows")
        self._card_invalid = MetricCard("Invalid Rows")
        self._card_duplicates = MetricCard("Duplicate Rows")
        self._card_missing_req = MetricCard("Missing Required")

        metrics_row.addWidget(self._card_total)
        metrics_row.addWidget(self._card_valid)
        metrics_row.addWidget(self._card_invalid)
        metrics_row.addWidget(self._card_duplicates)
        metrics_row.addWidget(self._card_missing_req)
        layout.addLayout(metrics_row)

        # ── Tabbed View: Sample Data Preview & Validation Issues ──
        self._review_tabs = QTabWidget()
        self._review_tabs.setObjectName("ReviewTabs")

        # Tab 1: Sample Data Preview
        tab_preview = QWidget()
        pv_layout = QVBoxLayout(tab_preview)
        pv_layout.setContentsMargins(8, 8, 8, 8)
        pv_layout.setSpacing(6)

        self._pv_note = QLabel("Sample rows with mapped target fields:")
        self._pv_note.setStyleSheet(ui.label_style(dim=True))
        pv_layout.addWidget(self._pv_note)

        self._preview_table = QTableWidget(0, 0)
        ui.style_data_table(self._preview_table)
        self._preview_table.verticalHeader().setDefaultSectionSize(ui.ROW_HEIGHT)
        pv_layout.addWidget(self._preview_table, 1)
        self._review_tabs.addTab(tab_preview, "Sample Rows Preview")

        # Tab 2: Validation Issues & Explanations
        tab_issues = QWidget()
        iss_layout = QVBoxLayout(tab_issues)
        iss_layout.setContentsMargins(8, 8, 8, 8)
        iss_layout.setSpacing(6)

        # Success banner (shown if 0 issues)
        self._clean_banner = QFrame()
        self._clean_banner.setObjectName("CleanBanner")
        cb_layout = QHBoxLayout(self._clean_banner)
        cb_layout.setContentsMargins(12, 10, 12, 10)
        self._clean_lbl = QLabel("✓ All rows passed validation successfully! Data is clean and ready for import.")
        self._clean_lbl.setFont(ui.readable_font(12, bold=True))
        cb_layout.addWidget(self._clean_lbl)
        iss_layout.addWidget(self._clean_banner)

        # Issues table (shown if issues exist)
        self._issues_table = QTableWidget(0, 5)
        self._issues_table.setHorizontalHeaderLabels(["Row", "Field", "Value", "Issue / Explanation", "Severity"])
        ui.style_data_table(self._issues_table, stretch_columns=(3,))
        self._issues_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._issues_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._issues_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._issues_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self._issues_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self._issues_table.verticalHeader().setDefaultSectionSize(ui.ROW_HEIGHT)
        iss_layout.addWidget(self._issues_table, 1)

        self._review_tabs.addTab(tab_issues, "Validation Issues (0)")
        layout.addWidget(self._review_tabs, 1)

        # ── Collapsible Advanced Options: Duplicate Handling ──
        self._adv_section = CollapsibleSection("Advanced Options: Duplicate Records Handling")

        dup_box = QVBoxLayout()
        dup_box.setSpacing(6)

        dup_desc = QLabel("How should the system handle records that already exist in the database or are duplicated within your file?")
        dup_desc.setStyleSheet(ui.label_style(dim=True))
        dup_box.addWidget(dup_desc)

        dup_row = QHBoxLayout()
        dup_row.setSpacing(18)

        self._rb_skip = QRadioButton("Skip duplicates (Recommended)")
        self._rb_skip.setToolTip("Existing database records are preserved. Duplicates in the file are skipped.")
        self._rb_skip.setChecked(True)

        self._rb_update = QRadioButton("Update existing records")
        self._rb_update.setToolTip("Overwrite existing database records with the new values from this file.")

        self._rb_cancel = QRadioButton("Cancel entire import")
        self._rb_cancel.setToolTip("Stop and roll back the entire import if any duplicate record is detected.")

        self._dup_group = QButtonGroup(self)
        self._dup_group.addButton(self._rb_skip, 0)
        self._dup_group.addButton(self._rb_update, 1)
        self._dup_group.addButton(self._rb_cancel, 2)

        dup_row.addWidget(self._rb_skip)
        dup_row.addWidget(self._rb_update)
        dup_row.addWidget(self._rb_cancel)
        dup_row.addStretch()
        dup_box.addLayout(dup_row)

        self._adv_section.add_layout(dup_box)
        layout.addWidget(self._adv_section)

        # ── Bottom Action Bar for Page 2 ──
        bot_bar = QHBoxLayout()

        btn_back_to_map = ui.ActionButton("← Back to Column Mapping", "secondary", height=34)
        btn_back_to_map.clicked.connect(lambda: self._go_to_step(2))
        bot_bar.addWidget(btn_back_to_map)

        btn_revalidate = ui.ActionButton("Re-Validate Data", "secondary", height=34)
        btn_revalidate.clicked.connect(self._validate)
        bot_bar.addWidget(btn_revalidate)

        bot_bar.addStretch()

        self._btn_import = ui.ActionButton("Import Data", "success", height=34)
        self._btn_import.setEnabled(False)
        self._btn_import.clicked.connect(self._import)
        bot_bar.addWidget(self._btn_import)

        layout.addLayout(bot_bar)

        self._stack.addWidget(container)

    # ── Wizard Navigation & State ────────────────────────────────────────────

    def _update_wizard_state(self, step: int) -> None:
        """Update wizard stack page and step indicator."""
        completed: set[int] = set()
        if self._data is not None:
            completed.add(0)
            completed.add(1)
        if self._preview is not None:
            completed.add(2)

        # Mapping between 4-step wizard and 3 stack pages:
        # Step 0 or 1 -> Page 0 (Setup / File)
        # Step 2 -> Page 1 (Column Mapping)
        # Step 3 -> Page 2 (Review and Import)
        if step in (0, 1):
            page_idx = 0
        elif step == 2:
            page_idx = 1
        else:
            page_idx = 2

        self._stack.setCurrentIndex(page_idx)
        self._step_bar.set_step(step, completed)

    def _go_to_step(self, step_idx: int) -> None:
        """User clicked a step in the step indicator bar."""
        if step_idx in (0, 1):
            self._update_wizard_state(step=step_idx)
        elif step_idx == 2:
            if self._data is None:
                QMessageBox.information(self, "Step 3", "Please browse and inspect a file first.")
                return
            self._update_wizard_state(step=2)
        elif step_idx == 3:
            if self._preview is None:
                if self._data is not None:
                    self._validate_and_proceed()
                else:
                    QMessageBox.information(self, "Step 4", "Please inspect a file and validate columns first.")
                return
            self._update_wizard_state(step=3)

    # ── Master Type Selection ────────────────────────────────────────────────

    def _master_type(self) -> str:
        return self._master_combo.currentText().casefold()

    def _on_master_changed(self) -> None:
        self._update_master_info()
        self._reset_mapping()

    def _update_master_info(self) -> None:
        master = self._master_type()
        info_texts = {
            "company": "🏢 <b>Company Master:</b> Imports pharmaceutical manufacturers and marketing company names and short codes.",
            "unit": "📏 <b>Unit Master:</b> Imports packaging & measurement units (e.g., TAB, STRIP, BOTTLE, BOX, VIAL).",
            "drug": "💊 <b>Drug Master:</b> Imports generic formulation names, molecules, and chemical ingredients.",
            "supplier": "🚚 <b>Supplier Master:</b> Imports distributors and vendors with contact numbers, GST/VAT details, credit terms, and automatically creates linked Sundry Creditor ledger accounts.",
            "customer": "👥 <b>Customer Master:</b> Imports clients and patients with contact numbers, credit limits, and automatically creates linked Sundry Debtor ledger accounts.",
            "doctor": "👨‍⚕️ <b>Doctor Master:</b> Imports prescribing doctors, specialties, cities, and phone numbers.",
            "item": "📦 <b>Item Master:</b> Imports medicines & products with packaging, pricing (MRP, Rate), tax structures, and references to Company, Unit, Category, and Drug. <i>Ensure referenced Company, Unit, and Drug masters are imported first.</i>",
        }
        self._master_info_lbl.setText(info_texts.get(master, f"Imports {master.title()} master records."))

    def _reset_mapping(self) -> None:
        self._data = None
        self._preview = None
        self._mapping = {}
        self._mapping_table.setRowCount(0)
        self._preview_table.setRowCount(0)
        self._preview_table.setColumnCount(0)
        self._issues_table.setRowCount(0)
        self._btn_step1_next.setEnabled(False)
        self._btn_import.setEnabled(False)
        if hasattr(self, "_step_bar"):
            self._update_wizard_state(step=0)

    # ── File Selection & Inspection (Step 2) ─────────────────────────────────

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Master Import File",
            "",
            "Supported Files (*.csv *.xlsx);;CSV Files (*.csv);;Excel Files (*.xlsx)",
        )
        if path:
            self._file_path = path
            p = Path(path)
            fmt = p.suffix.upper().lstrip(".")
            size_kb = p.stat().st_size / 1024.0

            self._file_name_lbl.setText(p.name)
            self._file_details_lbl.setText(f"Format: {fmt}  •  Size: {size_kb:.1f} KB  •  Path: {path}")
            self._file_icon_lbl.setText("📊" if fmt == "XLSX" else "📄")

            self._sheet_combo.blockSignals(True)
            self._sheet_combo.clear()
            self._sheet_combo.blockSignals(False)
            self._sheet_row_widget.setVisible(False)

            self._btn_inspect.setEnabled(True)
            self._btn_step1_next.setEnabled(True)
            self._inspect()

    def _set_busy(self, busy: bool, status_text: str = "") -> None:
        self.setCursor(Qt.WaitCursor if busy else Qt.ArrowCursor)
        for btn_attr in ("_btn_inspect", "_btn_step1_next", "_btn_step2_next"):
            btn = getattr(self, btn_attr, None)
            if btn is not None:
                btn.setEnabled(not busy)
        if hasattr(self, "_btn_import"):
            if busy:
                self._btn_import.setEnabled(False)
            elif self._preview is not None:
                valid = self._preview.get("valid_rows", 0)
                invalid = self._preview.get("invalid_rows", 0)
                self._btn_import.setEnabled(invalid == 0 and valid > 0)
        if busy and status_text and hasattr(self, "_file_details_lbl"):
            self._file_details_lbl.setText(status_text)

    def _inspect(self, _checked: bool = False, *, on_complete=None) -> bool:
        if not self._file_path or not Path(self._file_path).is_file():
            if on_complete is not None:
                on_complete(False)
            return False

        file_path = self._file_path
        selected_sheet = self._sheet_combo.currentText() or None
        master_type = self._master_type()

        def _work():
            data = import_service.inspect_file(file_path, selected_sheet)
            sheets = data.get("sheets") if isinstance(data, dict) else None
            if sheets:
                data = import_service.inspect_file(file_path, sheets[0])
            mapping = import_service.detect_columns(data.get("headers", []), master_type)
            return (data, sheets, mapping)

        self._set_busy(True, "Inspecting file…")

        def _done(payload):
            self._set_busy(False)
            data, sheets, mapping = payload
            if sheets:
                self._sheet_combo.blockSignals(True)
                self._sheet_combo.clear()
                self._sheet_combo.addItems(sheets)
                self._sheet_combo.blockSignals(False)
                self._sheet_row_widget.setVisible(len(sheets) > 1)

                self._mapping_sheet_combo.blockSignals(True)
                self._mapping_sheet_combo.clear()
                self._mapping_sheet_combo.addItems(sheets)
                self._mapping_sheet_combo.blockSignals(False)
                self._mapping_sheet_label.setVisible(len(sheets) > 1)
                self._mapping_sheet_combo.setVisible(len(sheets) > 1)
            else:
                self._sheet_row_widget.setVisible(False)
                self._mapping_sheet_label.setVisible(False)
                self._mapping_sheet_combo.setVisible(False)

            self._data = data
            self._mapping = mapping
            self._show_mapping()

            total_cols = len(data.get("headers", []))
            total_rows = len(data.get("rows", []))
            self._file_details_lbl.setText(
                f"Inspected: {total_cols} columns detected, {total_rows} data rows found."
            )
            self._btn_step1_next.setEnabled(True)
            if on_complete is not None:
                on_complete(True)

        def _err(exc: Exception):
            self._set_busy(False)
            QMessageBox.warning(self, "Inspect Failed", f"Could not inspect file:\n{exc}")
            if on_complete is not None:
                on_complete(False)

        run_in_background(self, _work, on_success=_done, on_error=_err)
        return True

    def _inspect_and_proceed(self) -> None:
        self._inspect(on_complete=lambda ok: ok and self._update_wizard_state(step=2))

    def _on_sheet_changed(self, sheet_name: str) -> None:
        if sheet_name and self._file_path:
            self._mapping_sheet_combo.blockSignals(True)
            self._mapping_sheet_combo.setCurrentText(sheet_name)
            self._mapping_sheet_combo.blockSignals(False)
            self._inspect()

    def _on_mapping_sheet_changed(self, sheet_name: str) -> None:
        if sheet_name and self._file_path:
            self._sheet_combo.blockSignals(True)
            self._sheet_combo.setCurrentText(sheet_name)
            self._sheet_combo.blockSignals(False)
            self._inspect()

    # ── Column Mapping (Step 3) ──────────────────────────────────────────────

    def _show_mapping(self) -> None:
        with suspend_table_layout(self._mapping_table):
            self._mapping_table.setRowCount(0)
            if not self._data:
                return

            master = self._master_type()
            field_defs = import_service.FIELD_DEFINITIONS[master]
            field_names = list(field_defs)

            headers = self._data.get("headers", [])
            p_name = Path(self._file_path).name if self._file_path else ""
            sheet_text = f" • Sheet: {self._sheet_combo.currentText()}" if self._sheet_row_widget.isVisible() else ""
            self._mapping_info_chip.setText(f"{self._master_combo.currentText()} Master • File: {p_name}{sheet_text}")

            # Build dropdown items with "(Required)" indicators
            display_to_field: dict[str, str] = {"(unmapped)": "(unmapped)"}
            combo_items = ["(unmapped)"]
            for f in field_names:
                is_req = field_defs[f].get("required", False)
                disp = f"{f}  * (Required)" if is_req else f"{f}  (Optional)"
                display_to_field[disp] = f
                combo_items.append(disp)

            # 1. Populate rows for each source column in the file
            for col_idx, source in enumerate(headers):
                target_field = self._mapping.get(source, "(unmapped)")
                row = self._mapping_table.rowCount()
                self._mapping_table.insertRow(row)

                # Col 0: File Column
                item_src = QTableWidgetItem(source)
                item_src.setFont(ui.readable_font(12, bold=True))
                item_src.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self._mapping_table.setItem(row, 0, item_src)

                # Col 1: Import Into (styled QComboBox)
                combo = ui.style_combo(QComboBox())
                combo.addItems(combo_items)

                # Select target
                selected_disp = "(unmapped)"
                for disp, f in display_to_field.items():
                    if f == target_field:
                        selected_disp = disp
                        break
                combo.setCurrentText(selected_disp)
                combo.setProperty("display_to_field", display_to_field)
                combo.currentTextChanged.connect(self._on_mapping_combo_changed)
                self._mapping_table.setCellWidget(row, 1, combo)

                # Col 2: Result Status
                self._update_row_status(row, target_field, master)

            # 2. Check for required target fields missing entirely from mapping
            mapped_targets = set(self._mapping.values())
            missing_required = []
            for f, defn in field_defs.items():
                if defn.get("required") and f not in mapped_targets:
                    missing_required.append(f)
                    row = self._mapping_table.rowCount()
                    self._mapping_table.insertRow(row)

                    item_src = QTableWidgetItem("(no source column in file)")
                    item_src.setForeground(QColor("#b23a3a"))
                    f_italic = ui.readable_font(11)
                    f_italic.setItalic(True)
                    item_src.setFont(f_italic)
                    item_src.setFlags(Qt.ItemIsEnabled)
                    self._mapping_table.setItem(row, 0, item_src)

                    item_target = QTableWidgetItem(f"{f}  * (Required)")
                    item_target.setFont(ui.readable_font(12, bold=True))
                    item_target.setFlags(Qt.ItemIsEnabled)
                    self._mapping_table.setItem(row, 1, item_target)

                    item_res = QTableWidgetItem("⚠️ Required target missing")
                    item_res.setFont(ui.readable_font(11, bold=True))
                    item_res.setForeground(QColor("#b23a3a"))
                    self._mapping_table.setItem(row, 2, item_res)

        self._update_mapping_summary(missing_required)

    def _update_row_status(self, row: int, target_field: str, master: str) -> None:
        field_defs = import_service.FIELD_DEFINITIONS[master]
        p = palette()

        if target_field == "(unmapped)":
            item = QTableWidgetItem("Optional (Unmapped)")
            item.setForeground(QColor(p['text_dim']))
        else:
            is_req = field_defs.get(target_field, {}).get("required", False)
            if is_req:
                item = QTableWidgetItem("✓ Matched (Required)")
                item.setFont(ui.readable_font(11, bold=True))
                item.setForeground(QColor(p['success']))
            else:
                item = QTableWidgetItem("✓ Matched (Optional)")
                item.setForeground(QColor(p['accent']))

        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        self._mapping_table.setItem(row, 2, item)

    def _on_mapping_combo_changed(self) -> None:
        master = self._master_type()
        field_defs = import_service.FIELD_DEFINITIONS[master]
        mapped_targets: set[str] = set()

        for row in range(self._mapping_table.rowCount()):
            combo = self._mapping_table.cellWidget(row, 1)
            if combo is None:
                continue
            display_to_field = combo.property("display_to_field") or {}
            target_field = display_to_field.get(combo.currentText(), "(unmapped)")
            if target_field != "(unmapped)":
                mapped_targets.add(target_field)
            self._update_row_status(row, target_field, master)

        missing_required = [f for f, d in field_defs.items() if d.get("required") and f not in mapped_targets]
        self._update_mapping_summary(missing_required)

    def _update_mapping_summary(self, missing_required: list[str]) -> None:
        master = self._master_type()
        field_defs = import_service.FIELD_DEFINITIONS[master]
        current_map = self._current_mapping()

        req_fields = [f for f, d in field_defs.items() if d.get("required")]
        mapped_req = sum(1 for f in req_fields if f in current_map.values())
        mapped_opt = len(current_map) - mapped_req

        self._mapping_status_lbl.setText(
            f"✓ {mapped_req} of {len(req_fields)} required fields mapped  •  "
            f"{mapped_opt} optional fields mapped"
        )

        p = palette()
        if missing_required:
            missing_str = ", ".join(f"'{m}'" for m in missing_required)
            self._missing_req_lbl.setText(
                f"⚠️ Required field mapping missing: {missing_str}. Please select a source column for each required field."
            )
            self._missing_req_banner.setStyleSheet(
                f"#MissingReqBanner {{ background-color: {p['surface_alt']};"
                f" border: 1px solid {p['danger']}; border-radius: 4px; color: {p['danger']}; }}"
            )
            self._missing_req_banner.setVisible(True)
        else:
            self._missing_req_banner.setVisible(False)

    def _auto_map(self) -> None:
        if not self._data:
            return
        self._mapping = import_service.detect_columns(self._data.get("headers", []), self._master_type())
        self._show_mapping()

    def _current_mapping(self) -> dict[str, str]:
        mapping = {}
        for row in range(self._mapping_table.rowCount()):
            item_src = self._mapping_table.item(row, 0)
            if not item_src:
                continue
            source = item_src.text()
            if source == "(no source column in file)":
                continue
            combo = self._mapping_table.cellWidget(row, 1)
            if combo is None:
                continue
            display_to_field = combo.property("display_to_field") or {}
            target = display_to_field.get(combo.currentText(), "(unmapped)")
            if target != "(unmapped)":
                mapping[source] = target
        return mapping

    def _validate_and_proceed(self) -> None:
        self._validate(
            on_complete=lambda ok: ok and self._preview is not None and self._update_wizard_state(step=3)
        )

    # ── Review and Validate (Step 4) ─────────────────────────────────────────

    def _apply_preview_result(self, preview: dict) -> None:
        self._preview = preview
        self._preview["filename"] = self._file_path

        p_name = Path(self._file_path).name if self._file_path else ""
        self._review_info_chip.setText(f"{self._master_combo.currentText()} Master • File: {p_name}")

        # Update Metric Dashboard
        total = self._preview["total_rows"]
        valid = self._preview["valid_rows"]
        invalid = self._preview["invalid_rows"]
        dups = len(self._preview["duplicate_rows"])
        missing_req = len(self._preview["missing_required_fields"])

        self._card_total.set_value(total, "neutral")
        self._card_valid.set_value(valid, "success")
        self._card_invalid.set_value(invalid, "danger" if invalid > 0 else "success")
        self._card_duplicates.set_value(dups, "warning" if dups > 0 else "neutral")
        self._card_missing_req.set_value(missing_req, "danger" if missing_req > 0 else "success")

        # 1. Populate Sample Rows Preview Table
        sample_rows = self._preview.get("sample_rows", [])
        headers = list(self._mapping.values()) if self._mapping else list(self._data.get("headers", []))
        with suspend_table_layout(self._preview_table):
            self._preview_table.clear()
            self._preview_table.setColumnCount(len(headers))
            self._preview_table.setHorizontalHeaderLabels(headers)
            self._preview_table.setRowCount(len(sample_rows))

            inv_map = {tgt: src for src, tgt in self._mapping.items()}

            for r_idx, row_dict in enumerate(sample_rows):
                for c_idx, tgt_col in enumerate(headers):
                    src_key = inv_map.get(tgt_col, tgt_col)
                    val = row_dict.get(src_key, "")
                    item = QTableWidgetItem(str(val))
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    self._preview_table.setItem(r_idx, c_idx, item)

        self._pv_note.setText(f"Displaying {len(sample_rows)} sample rows using current column mappings:")

        # 2. Populate Validation Issues Table
        issues = self._preview.get("issues", [])
        with suspend_table_layout(self._issues_table):
            self._issues_table.setRowCount(len(issues))

            p = palette()
            for r_idx, iss in enumerate(issues):
                row_num = str(iss.get("row", ""))
                field = str(iss.get("field", ""))
                val = str(iss.get("value", ""))
                msg = str(iss.get("message", ""))
                sev = str(iss.get("severity", "error"))

                for c_idx, text in enumerate((row_num, field, val, msg, sev)):
                    item = QTableWidgetItem(text)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if sev == "error":
                        item.setForeground(QColor(p['danger']))
                    elif sev == "warning":
                        item.setForeground(QColor(p['warning']))
                    self._issues_table.setItem(r_idx, c_idx, item)

        self._review_tabs.setTabText(1, f"Validation Issues ({len(issues)})")
        self._clean_banner.setVisible(len(issues) == 0)
        self._issues_table.setVisible(len(issues) > 0)

        # Enable/Disable Import Data button according to existing rules
        can_import = (invalid == 0 and valid > 0)
        self._btn_import.setEnabled(can_import)

        if not can_import:
            if invalid > 0:
                self._btn_import.setToolTip(f"Cannot import: {invalid} rows have validation errors. Fix them in Step 3 or in your file.")
            elif valid == 0:
                self._btn_import.setToolTip("Cannot import: No valid records found.")
        else:
            self._btn_import.setToolTip(f"Ready to import {valid} valid records into the database.")

    def _validate(self, _checked: bool = False, *, on_complete=None) -> None:
        if not self._data:
            QMessageBox.information(self, "Validation", "Select and inspect a file first.")
            if on_complete is not None:
                on_complete(False)
            return

        self._mapping = self._current_mapping()
        master_type = self._master_type()
        data = self._data
        mapping = dict(self._mapping)

        self._set_busy(True)

        def _done(preview: dict):
            self._set_busy(False)
            self._apply_preview_result(preview)
            if on_complete is not None:
                on_complete(True)

        def _err(exc: Exception):
            self._set_busy(False)
            QMessageBox.warning(self, "Validation Failed", f"Could not validate file:\n{exc}")
            if on_complete is not None:
                on_complete(False)

        run_in_background(
            self,
            lambda: import_service.preview_import(master_type, data, mapping),
            on_success=_done,
            on_error=_err,
        )

    # ── Database Import Execution ────────────────────────────────────────────

    def _import(self) -> None:
        try:
            auth.session.require(auth.PERM_IMPORT_DATA)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission Denied", str(exc))
            return

        if not self._preview:
            self._validate(on_complete=lambda ok: ok and self._import())
            return

        if not self._preview or self._preview.get("invalid_rows", 0) > 0:
            QMessageBox.warning(
                self,
                "Cannot Import",
                "Your data contains validation errors. Please correct the mappings or fix the source file before importing.",
            )
            return

        valid_count = self._preview.get("valid_rows", 0)
        master_title = self._master_combo.currentText()

        confirm = QMessageBox.question(
            self,
            "Confirm Master Data Import",
            f"Are you sure you want to import {valid_count} validated {master_title} records into the database?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        # Determine duplicate mode from Advanced Options radio group
        dup_idx = self._dup_group.checkedId()
        mode_map = {0: "skip", 1: "update", 2: "cancel"}
        mode = mode_map.get(dup_idx, "skip")
        master_type = self._master_type()
        preview = self._preview

        self._set_busy(True)

        def _work():
            result = import_service.import_rows(
                master_type,
                preview,
                duplicate_mode=mode,
                confirm=True,
            )
            return import_service.generate_import_report(result)

        def _done(report: str):
            self._set_busy(False)
            QMessageBox.information(
                self,
                "Import Complete",
                f"Master data import completed successfully!\n\n{report}",
            )
            self._reset_mapping()

        def _err(exc: Exception):
            self._set_busy(False)
            QMessageBox.critical(self, "Import Failed", f"An error occurred during import:\n{exc}")

        run_in_background(self, _work, on_success=_done, on_error=_err)

    # ── Secondary Actions: Template & History ────────────────────────────────

    def _template(self) -> None:
        fmt = "xlsx" if import_service.openpyxl is not None else "csv"
        suffix = f".{fmt}"
        master = self._master_type()
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Import Template",
            f"{master}_template{suffix}",
            f"{fmt.upper()} (*{suffix})",
        )
        if path:
            try:
                Path(path).write_bytes(import_service.get_import_template(master, fmt))
                QMessageBox.information(
                    self,
                    "Template Saved",
                    f"Blank template for '{master.title()}' saved successfully to:\n{path}",
                )
            except Exception as exc:
                QMessageBox.warning(self, "Template Failed", f"Could not create template:\n{exc}")

    def _history(self) -> None:
        history = import_service.get_import_history()
        if not history:
            QMessageBox.information(self, "Import History", "No imports have been recorded yet.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Recent Import History")
        dialog.resize(980, 420)
        p = palette()
        dialog.setStyleSheet(f"background-color: {p['bg']}; color: {p['text']};")

        dlg_layout = QVBoxLayout(dialog)
        dlg_layout.setContentsMargins(14, 12, 14, 12)
        dlg_layout.setSpacing(10)

        header_lbl = QLabel("Audit Log: Recent Master Data Imports")
        header_lbl.setFont(ui.readable_font(13, bold=True))
        dlg_layout.addWidget(header_lbl)

        table = QTableWidget(len(history), 8)
        table.setHorizontalHeaderLabels([
            "Date/Time (UTC)", "Master Type", "Source Filename", "Total Rows",
            "Inserted", "Updated", "Skipped", "Failed",
        ])
        ui.style_data_table(table)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.horizontalHeader().setStretchLastSection(True)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)

        for row_index, record in enumerate(history):
            values = (
                record.get("timestamp", ""),
                str(record.get("master_type", "")).title(),
                record.get("filename", ""),
                record.get("total_rows", 0),
                record.get("inserted", 0),
                record.get("updated", 0),
                record.get("skipped", 0),
                record.get("failed", 0),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                table.setItem(row_index, column, item)

        dlg_layout.addWidget(table, 1)

        btn_close = QPushButton("Close")
        btn_close.setMinimumHeight(ui.CONTROL_HEIGHT)
        btn_close.clicked.connect(dialog.accept)
        dlg_layout.addWidget(btn_close, alignment=Qt.AlignRight)

        dialog.exec()

    # ── Mode Switcher & Incremental .sql Import Flow ─────────────────────────

    def _set_import_mode(self, mode: str) -> None:
        if self._sql_busy:
            return
        is_sql = (mode == "sql")
        self._mode_stack.setCurrentIndex(1 if is_sql else 0)
        self._btn_mode_csv.setChecked(not is_sql)
        self._btn_mode_sql.setChecked(is_sql)
        self._btn_template.setVisible(not is_sql)
        self._btn_history.setVisible(not is_sql)
        self._refresh_mode_bar_style()

    def _refresh_mode_bar_style(self, p: dict[str, str] | None = None) -> None:
        p = p or palette()
        self._mode_bar.setStyleSheet(
            f"#ImportModeBar {{ background-color: {p['surface_alt']};"
            f" border-bottom: 1px solid {p['border']}; }}"
        )
        for btn, active in (
            (self._btn_mode_csv, self._mode_stack.currentIndex() == 0),
            (self._btn_mode_sql, self._mode_stack.currentIndex() == 1),
        ):
            if active:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {p['accent']}; color: #ffffff;"
                    f" border: 1px solid {p['accent_hover']}; border-radius: 4px;"
                    f" font-weight: bold; font-size: 13px; padding: 6px 14px; }}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {p['surface']}; color: {p['text']};"
                    f" border: 1px solid {p['border']}; border-radius: 4px;"
                    f" font-weight: bold; font-size: 13px; padding: 6px 14px; }}"
                    f"QPushButton:hover {{ background-color: {p['selected']}; border-color: {p['accent']}; }}"
                )

    def _build_sql_import_panel(self) -> None:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._sql_scroll = scroll

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 14, 16, 18)
        layout.setSpacing(14)

        # Top header bar inside .sql panel
        top_row = QHBoxLayout()
        top_title = QLabel("Add data from old software (.sql)")
        top_title.setFont(ui.readable_font(16, bold=True))
        top_row.addWidget(top_title)

        top_sub = QLabel("Incremental Pharma-WINNER MySQL Dump Importer (Non-Destructive)")
        top_sub.setStyleSheet(ui.label_style(dim=True))
        top_row.addWidget(top_sub)
        top_row.addStretch()

        self._sql_btn_back_csv = ui.ActionButton("← Back to CSV / Excel Import", "secondary", height=30)
        self._sql_btn_back_csv.clicked.connect(lambda: self._set_import_mode("csv"))
        top_row.addWidget(self._sql_btn_back_csv)
        layout.addLayout(top_row)

        # ── Card 1: Select .sql File & Analyze / Dry Run ──
        self._sql_card_file = QFrame()
        self._sql_card_file.setObjectName("SqlFileCard")
        f_layout = QVBoxLayout(self._sql_card_file)
        f_layout.setContentsMargins(14, 12, 14, 12)
        f_layout.setSpacing(10)

        f_title = QLabel("Step 1 — Select .sql Backup File & Analyze (Read-Only Dry Run)")
        f_title.setFont(ui.readable_font(13, bold=True))
        f_layout.addWidget(f_title)

        self._sql_dropzone = QFrame()
        self._sql_dropzone.setObjectName("SqlFileDropzone")
        dz_layout = QHBoxLayout(self._sql_dropzone)
        dz_layout.setContentsMargins(14, 12, 14, 12)
        dz_layout.setSpacing(12)

        sql_icon = QLabel("🗄️")
        sql_icon.setFont(ui.readable_font(24))
        dz_layout.addWidget(sql_icon)

        sql_info_col = QVBoxLayout()
        sql_info_col.setSpacing(3)
        self._sql_file_name_lbl = QLabel("No .sql file selected")
        self._sql_file_name_lbl.setFont(ui.readable_font(13, bold=True))
        sql_info_col.addWidget(self._sql_file_name_lbl)

        self._sql_file_details_lbl = QLabel(
            "Choose a Pharma-WINNER MySQL dump (*.sql) to compare against your current PMS database."
        )
        self._sql_file_details_lbl.setWordWrap(True)
        self._sql_file_details_lbl.setStyleSheet(ui.label_style(dim=True))
        sql_info_col.addWidget(self._sql_file_details_lbl)
        dz_layout.addLayout(sql_info_col, 1)

        self._sql_btn_browse = ui.ActionButton("Browse .sql File", "secondary", height=34)
        self._sql_btn_browse.clicked.connect(self._sql_browse)
        dz_layout.addWidget(self._sql_btn_browse)

        self._sql_btn_analyze = ui.ActionButton("Analyze / Dry Run", "primary", height=34)
        self._sql_btn_analyze.setEnabled(False)
        self._sql_btn_analyze.clicked.connect(self._sql_run_analyze)
        dz_layout.addWidget(self._sql_btn_analyze)

        f_layout.addWidget(self._sql_dropzone)

        # Analyze Progress Row
        self._sql_analyze_progress_box = QWidget()
        ap_layout = QHBoxLayout(self._sql_analyze_progress_box)
        ap_layout.setContentsMargins(0, 2, 0, 0)
        ap_layout.setSpacing(10)

        self._sql_analyze_progress = QProgressBar()
        self._sql_analyze_progress.setRange(0, 100)
        self._sql_analyze_progress.setValue(0)
        self._sql_analyze_progress.setFixedHeight(20)
        self._sql_analyze_progress.setMinimumWidth(260)
        ap_layout.addWidget(self._sql_analyze_progress, 1)

        self._sql_analyze_status = QLabel("Ready to analyze.")
        self._sql_analyze_status.setStyleSheet(ui.label_style(dim=True))
        ap_layout.addWidget(self._sql_analyze_status, 2)

        self._sql_analyze_progress_box.setVisible(False)
        f_layout.addWidget(self._sql_analyze_progress_box)
        layout.addWidget(self._sql_card_file)

        # ── Card 2: Dry-Run Preview Card ──
        self._sql_card_preview = QFrame()
        self._sql_card_preview.setObjectName("SqlPreviewCard")
        pv_layout = QVBoxLayout(self._sql_card_preview)
        pv_layout.setContentsMargins(14, 12, 14, 12)
        pv_layout.setSpacing(10)

        pv_head = QHBoxLayout()
        pv_title = QLabel("Step 2 — Dry-Run Preview (Read-Only, Zero Database Writes)")
        pv_title.setFont(ui.readable_font(13, bold=True))
        pv_head.addWidget(pv_title)
        pv_head.addStretch()

        self._sql_ready_chip = QLabel("Ready")
        self._sql_ready_chip.setObjectName("SqlReadyChip")
        pv_head.addWidget(self._sql_ready_chip)
        pv_layout.addLayout(pv_head)

        # Cutoff & Trial Balance Before banner
        self._sql_cutoff_banner = QFrame()
        self._sql_cutoff_banner.setObjectName("SqlCutoffBanner")
        cb_layout = QGridLayout(self._sql_cutoff_banner)
        cb_layout.setContentsMargins(12, 8, 12, 8)
        cb_layout.setHorizontalSpacing(18)
        cb_layout.setVerticalSpacing(4)

        self._sql_cutoff_lbl = QLabel("PMS Cutoff: —")
        self._sql_cutoff_lbl.setFont(ui.readable_font(12, bold=True))
        cb_layout.addWidget(self._sql_cutoff_lbl, 0, 0)

        self._sql_tb_before_lbl = QLabel("Trial Balance Before: —")
        self._sql_tb_before_lbl.setFont(ui.readable_font(12, bold=True))
        cb_layout.addWidget(self._sql_tb_before_lbl, 0, 1)

        self._sql_elapsed_lbl = QLabel("")
        self._sql_elapsed_lbl.setStyleSheet(ui.label_style(dim=True))
        cb_layout.addWidget(self._sql_elapsed_lbl, 1, 0, 1, 2)
        pv_layout.addWidget(self._sql_cutoff_banner)

        # Headline Metric Cards
        mc_row = QHBoxLayout()
        mc_row.setSpacing(8)
        self._sql_mc_sales = MetricCard("Sales Bills")
        self._sql_mc_purchases = MetricCard("Purchase Bills")
        self._sql_mc_returns = MetricCard("Returns (CN/DN)")
        self._sql_mc_adjustments = MetricCard("Stock Adj.")
        self._sql_mc_rec_pay = MetricCard("Receipts & Pay")
        self._sql_mc_masters_batches = MetricCard("New Masters/Batch")
        self._sql_mc_ledger = MetricCard("Ledger Entries")
        for mc in (
            self._sql_mc_sales,
            self._sql_mc_purchases,
            self._sql_mc_returns,
            self._sql_mc_adjustments,
            self._sql_mc_rec_pay,
            self._sql_mc_masters_batches,
            self._sql_mc_ledger,
        ):
            mc_row.addWidget(mc)
        pv_layout.addLayout(mc_row)

        # Detailed Summary Table (with bill range, date range, total Rs)
        self._sql_summary_table = QTableWidget(0, 4)
        self._sql_summary_table.setHorizontalHeaderLabels([
            "Category", "To Import", "Skipped Duplicates", "Details (Bill / Date Ranges & Totals ₹)",
        ])
        ui.style_data_table(self._sql_summary_table, stretch_columns=(3,))
        self._sql_summary_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._sql_summary_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._sql_summary_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._sql_summary_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self._sql_summary_table.setMinimumHeight(294)
        pv_layout.addWidget(self._sql_summary_table)

        # Detail Inspection Tabs (Skipped Duplicates / Master Matching / Stock & Warnings)
        self._sql_detail_tabs = QTabWidget()
        self._sql_detail_tabs.setMinimumHeight(250)

        # Tab 1: Skipped Duplicates
        tab_skip = QWidget()
        sk_layout = QVBoxLayout(tab_skip)
        sk_layout.setContentsMargins(6, 6, 6, 6)
        self._sql_skipped_note = QLabel("Already present in PMS (will be skipped cleanly):")
        self._sql_skipped_note.setStyleSheet(ui.label_style(dim=True))
        sk_layout.addWidget(self._sql_skipped_note)
        self._sql_skipped_table = QTableWidget(0, 6)
        self._sql_skipped_table.setHorizontalHeaderLabels([
            "Entity", "Legacy ID", "Voucher / Bill No", "Date", "Amount (₹)", "Skip Reason",
        ])
        ui.style_data_table(self._sql_skipped_table, stretch_columns=(5,))
        self._sql_skipped_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._sql_skipped_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._sql_skipped_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._sql_skipped_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._sql_skipped_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self._sql_skipped_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        sk_layout.addWidget(self._sql_skipped_table, 1)
        self._sql_detail_tabs.addTab(tab_skip, "Skipped Duplicates (0)")

        # Tab 2: Master Matching
        tab_masters = QWidget()
        mm_layout = QVBoxLayout(tab_masters)
        mm_layout.setContentsMargins(6, 6, 6, 6)
        self._sql_masters_note = QLabel("Master resolution plan (ambiguous matches are highlighted in amber and never guessed):")
        self._sql_masters_note.setStyleSheet(ui.label_style(dim=True))
        mm_layout.addWidget(self._sql_masters_note)
        self._sql_masters_table = QTableWidget(0, 5)
        self._sql_masters_table.setHorizontalHeaderLabels([
            "Type", "Match Status", "Legacy ID", "Name", "Matched / Candidate Details",
        ])
        ui.style_data_table(self._sql_masters_table, stretch_columns=(4,))
        self._sql_masters_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._sql_masters_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._sql_masters_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._sql_masters_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._sql_masters_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        mm_layout.addWidget(self._sql_masters_table, 1)
        self._sql_detail_tabs.addTab(tab_masters, "Master Matching (0)")

        # Tab 3: Missing / Short Stock & Warnings
        tab_warn = QWidget()
        wn_layout = QVBoxLayout(tab_warn)
        wn_layout.setContentsMargins(6, 6, 6, 6)
        self._sql_warnings_note = QLabel("Missing / short stock batch alerts and import warnings:")
        self._sql_warnings_note.setStyleSheet(ui.label_style(dim=True))
        wn_layout.addWidget(self._sql_warnings_note)
        self._sql_warnings_table = QTableWidget(0, 5)
        self._sql_warnings_table.setHorizontalHeaderLabels([
            "Type / Status", "Bill / Context", "Item / Batch", "Qty / Stock", "Details",
        ])
        ui.style_data_table(self._sql_warnings_table, stretch_columns=(4,))
        self._sql_warnings_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._sql_warnings_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._sql_warnings_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._sql_warnings_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._sql_warnings_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        wn_layout.addWidget(self._sql_warnings_table, 1)
        self._sql_detail_tabs.addTab(tab_warn, "Stock & Warnings (0)")

        pv_layout.addWidget(self._sql_detail_tabs)
        self._sql_card_preview.setVisible(False)
        layout.addWidget(self._sql_card_preview)

        # ── Card 3: Apply Incremental Import ──
        self._sql_card_apply = QFrame()
        self._sql_card_apply.setObjectName("SqlApplyCard")
        ap_card_layout = QVBoxLayout(self._sql_card_apply)
        ap_card_layout.setContentsMargins(14, 12, 14, 12)
        ap_card_layout.setSpacing(10)

        ap_title = QLabel("Step 3 — Apply Incremental Import (Atomic + Automatic Backup)")
        ap_title.setFont(ui.readable_font(13, bold=True))
        ap_card_layout.addWidget(ap_title)

        self._sql_confirm_instruction = QLabel(
            "Type IMPORT to confirm applying incremental data (validated backup will be created first)"
        )
        self._sql_confirm_instruction.setWordWrap(True)
        self._sql_confirm_instruction.setFont(ui.readable_font(12, bold=True))
        ap_card_layout.addWidget(self._sql_confirm_instruction)

        confirm_row = QHBoxLayout()
        confirm_row.setSpacing(10)
        self._sql_confirm_edit = ui.style_edit(QLineEdit())
        self._sql_confirm_edit.setPlaceholderText("Type IMPORT here to enable Apply")
        self._sql_confirm_edit.setMaximumWidth(260)
        self._sql_confirm_edit.setFixedHeight(ui.CONTROL_HEIGHT)
        self._sql_confirm_edit.textChanged.connect(self._update_sql_apply_enabled)
        confirm_row.addWidget(self._sql_confirm_edit)

        self._sql_btn_apply = ui.ActionButton("Apply Incremental Import", "success", height=34)
        self._sql_btn_apply.setEnabled(False)
        self._sql_btn_apply.clicked.connect(self._sql_run_apply)
        confirm_row.addWidget(self._sql_btn_apply)
        confirm_row.addStretch()
        ap_card_layout.addLayout(confirm_row)

        # Apply Progress Row
        self._sql_apply_progress_box = QWidget()
        apr_layout = QHBoxLayout(self._sql_apply_progress_box)
        apr_layout.setContentsMargins(0, 2, 0, 0)
        apr_layout.setSpacing(10)

        self._sql_apply_progress = QProgressBar()
        self._sql_apply_progress.setRange(0, 100)
        self._sql_apply_progress.setValue(0)
        self._sql_apply_progress.setFixedHeight(20)
        self._sql_apply_progress.setMinimumWidth(260)
        apr_layout.addWidget(self._sql_apply_progress, 1)

        self._sql_apply_status = QLabel("Waiting for confirmation.")
        self._sql_apply_status.setStyleSheet(ui.label_style(dim=True))
        apr_layout.addWidget(self._sql_apply_status, 2)

        self._sql_apply_progress_box.setVisible(False)
        ap_card_layout.addWidget(self._sql_apply_progress_box)

        self._sql_card_apply.setEnabled(False)
        self._sql_card_apply.setVisible(False)
        layout.addWidget(self._sql_card_apply)

        # ── Card 4a: Success Result Report Card ──
        self._sql_card_result = QFrame()
        self._sql_card_result.setObjectName("SqlResultCard")
        res_layout = QVBoxLayout(self._sql_card_result)
        res_layout.setContentsMargins(14, 12, 14, 12)
        res_layout.setSpacing(10)

        res_head = QHBoxLayout()
        self._sql_res_title = QLabel("✓ Incremental Import Completed Successfully")
        self._sql_res_title.setFont(ui.readable_font(14, bold=True))
        res_head.addWidget(self._sql_res_title)
        res_head.addStretch()
        self._sql_res_integrity_chip = QLabel("Integrity Check: OK")
        res_head.addWidget(self._sql_res_integrity_chip)
        res_layout.addLayout(res_head)

        # Validated Backup Strip
        self._sql_backup_box = QFrame()
        self._sql_backup_box.setObjectName("SqlBackupBox")
        bk_layout = QGridLayout(self._sql_backup_box)
        bk_layout.setContentsMargins(12, 8, 12, 8)
        bk_layout.setHorizontalSpacing(12)
        bk_layout.setVerticalSpacing(6)

        bk_lbl_title = QLabel("Validated Pre-Import Backup:")
        bk_lbl_title.setFont(ui.readable_font(12, bold=True))
        bk_layout.addWidget(bk_lbl_title, 0, 0)

        self._sql_res_backup_path = QLabel("—")
        self._sql_res_backup_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._sql_res_backup_path.setWordWrap(True)
        bk_layout.addWidget(self._sql_res_backup_path, 0, 1)

        bk_btn_row = QHBoxLayout()
        bk_btn_row.setSpacing(6)
        self._sql_btn_copy_backup = ui.ActionButton("Copy Path", "secondary", height=28)
        self._sql_btn_copy_backup.clicked.connect(self._sql_copy_backup_path)
        bk_btn_row.addWidget(self._sql_btn_copy_backup)

        self._sql_btn_open_backup = ui.ActionButton("Open Folder", "secondary", height=28)
        self._sql_btn_open_backup.clicked.connect(self._sql_open_backup_folder)
        bk_btn_row.addWidget(self._sql_btn_open_backup)
        bk_layout.addLayout(bk_btn_row, 0, 2)

        self._sql_res_sha_lbl = QLabel("SHA-256: —")
        self._sql_res_sha_lbl.setStyleSheet(ui.label_style(dim=True))
        bk_layout.addWidget(self._sql_res_sha_lbl, 1, 0, 1, 3)

        bk_layout.setColumnStretch(1, 1)
        res_layout.addWidget(self._sql_backup_box)

        # Trial Balance & Bill Number Continuity Strip
        self._sql_continuity_box = QFrame()
        self._sql_continuity_box.setObjectName("SqlContinuityBox")
        cont_layout = QGridLayout(self._sql_continuity_box)
        cont_layout.setContentsMargins(12, 8, 12, 8)
        cont_layout.setHorizontalSpacing(18)
        cont_layout.setVerticalSpacing(4)

        self._sql_res_tb_lbl = QLabel("Trial Balance: —")
        self._sql_res_tb_lbl.setFont(ui.readable_font(12, bold=True))
        cont_layout.addWidget(self._sql_res_tb_lbl, 0, 0)

        self._sql_res_bill_lbl = QLabel("Bill Numbering: —")
        self._sql_res_bill_lbl.setFont(ui.readable_font(12, bold=True))
        cont_layout.addWidget(self._sql_res_bill_lbl, 0, 1)

        self._sql_res_notes_lbl = QLabel("")
        self._sql_res_notes_lbl.setWordWrap(True)
        self._sql_res_notes_lbl.setStyleSheet(ui.label_style(dim=True))
        cont_layout.addWidget(self._sql_res_notes_lbl, 1, 0, 1, 2)
        res_layout.addWidget(self._sql_continuity_box)

        # Imported vs Skipped Table
        self._sql_result_table = QTableWidget(0, 4)
        self._sql_result_table.setHorizontalHeaderLabels([
            "Entity / Metric", "Imported", "Skipped", "Summary / Notes",
        ])
        ui.style_data_table(self._sql_result_table, stretch_columns=(3,))
        self._sql_result_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._sql_result_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._sql_result_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._sql_result_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self._sql_result_table.setMinimumHeight(294)
        res_layout.addWidget(self._sql_result_table)

        self._sql_card_result.setVisible(False)
        layout.addWidget(self._sql_card_result)

        # ── Card 4b: Honest Failure / Rollback Error Box ──
        self._sql_card_error = QFrame()
        self._sql_card_error.setObjectName("SqlErrorCard")
        err_layout = QVBoxLayout(self._sql_card_error)
        err_layout.setContentsMargins(14, 12, 14, 12)
        err_layout.setSpacing(6)

        self._sql_error_title = QLabel("✕ Incremental Import Failed — Full Rollback Executed")
        self._sql_error_title.setFont(ui.readable_font(13, bold=True))
        err_layout.addWidget(self._sql_error_title)

        self._sql_error_safety_lbl = QLabel(
            "All database changes were rolled back (or aborted during pre-import backup validation). "
            "Your PMS database was NOT modified."
        )
        self._sql_error_safety_lbl.setWordWrap(True)
        err_layout.addWidget(self._sql_error_safety_lbl)

        self._sql_error_detail_lbl = QLabel("")
        self._sql_error_detail_lbl.setWordWrap(True)
        self._sql_error_detail_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        err_layout.addWidget(self._sql_error_detail_lbl)

        self._sql_card_error.setVisible(False)
        layout.addWidget(self._sql_card_error)

        layout.addStretch()
        scroll.setWidget(container)
        self._mode_stack.addWidget(scroll)

    # ── Incremental .sql Actions & Rendering ─────────────────────────────────

    def _sql_browse(self) -> None:
        if self._sql_busy:
            return
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Pharma-WINNER SQL Dump",
            "",
            "SQL Dump Files (*.sql);;All Files (*)",
        )
        if path:
            self._set_sql_file(path)

    def _set_sql_file(self, path: str) -> None:
        self._sql_file_path = path
        p = Path(path)
        size_mb = (p.stat().st_size / (1024.0 * 1024.0)) if p.is_file() else 0.0
        self._sql_file_name_lbl.setText(p.name)
        self._sql_file_details_lbl.setText(f"Size: {size_mb:.2f} MB  •  Path: {path}")
        self._sql_btn_analyze.setEnabled(p.is_file())

        # Clear previous analysis/apply state so user always runs fresh dry run on new file
        self._sql_analysis = None
        self._sql_apply_result = None
        self._sql_card_preview.setVisible(False)
        self._sql_card_apply.setEnabled(False)
        self._sql_card_apply.setVisible(False)
        self._sql_card_result.setVisible(False)
        self._sql_card_error.setVisible(False)
        self._sql_confirm_edit.clear()
        self._sql_analyze_progress_box.setVisible(False)
        self._sql_apply_progress_box.setVisible(False)

    def _set_sql_busy(self, busy: bool, phase: str = "") -> None:
        self._sql_busy = busy
        self.setCursor(Qt.WaitCursor if busy else Qt.ArrowCursor)
        self._btn_mode_csv.setEnabled(not busy)
        self._btn_mode_sql.setEnabled(not busy)
        self._sql_btn_back_csv.setEnabled(not busy)
        self._sql_btn_browse.setEnabled(not busy)
        self._sql_btn_analyze.setEnabled((not busy) and bool(self._sql_file_path) and Path(self._sql_file_path).is_file())
        self._sql_confirm_edit.setEnabled(not busy)
        if busy:
            self._sql_btn_apply.setEnabled(False)
            if phase == "analyze":
                self._sql_analyze_progress_box.setVisible(True)
                self._sql_analyze_progress.setRange(0, 0)
                self._sql_analyze_status.setText("Starting read-only analysis…")
            elif phase == "apply":
                self._sql_apply_progress_box.setVisible(True)
                self._sql_apply_progress.setRange(0, 0)
                self._sql_apply_status.setText("Creating validated backup before applying…")
        else:
            self._update_sql_apply_enabled()

    def _on_sql_progress(self, phase: str, pct: int, msg: str) -> None:
        if phase == "analyze":
            if self._sql_analyze_progress.maximum() == 0:
                self._sql_analyze_progress.setRange(0, 100)
            self._sql_analyze_progress.setValue(max(0, min(100, pct)))
            self._sql_analyze_status.setText(msg)
        elif phase == "apply":
            if self._sql_apply_progress.maximum() == 0:
                self._sql_apply_progress.setRange(0, 100)
            self._sql_apply_progress.setValue(max(0, min(100, pct)))
            self._sql_apply_status.setText(msg)

    def _update_sql_apply_enabled(self) -> None:
        ready = (
            not self._sql_busy
            and self._sql_analysis is not None
            and bool(self._sql_analysis.get("ready_to_apply", False))
        )
        self._sql_card_apply.setEnabled(ready)
        exact_confirm = self._sql_confirm_edit.text() == "IMPORT"
        self._sql_btn_apply.setEnabled(ready and exact_confirm)

    def _sql_run_analyze(self, _checked: bool = False, *, db_path: str | None = None) -> None:
        if self._sql_busy or not self._sql_file_path or not Path(self._sql_file_path).is_file():
            return

        sql_path = self._sql_file_path
        self._sql_analysis = None
        self._sql_apply_result = None
        self._sql_card_result.setVisible(False)
        self._sql_card_error.setVisible(False)
        self._sql_card_apply.setEnabled(False)
        self._sql_card_apply.setVisible(False)
        self._sql_confirm_edit.clear()
        self._set_sql_busy(True, phase="analyze")

        def _work():
            return incremental_sql_import.analyze_incremental_sql(
                sql_path,
                db_path=db_path,
                progress_cb=lambda pct, msg: self._sql_progress.emit("analyze", pct, msg),
            )

        def _done(res: dict[str, Any]):
            self._set_sql_busy(False)
            self._sql_analyze_progress.setRange(0, 100)
            self._sql_analyze_progress.setValue(100)
            self._sql_analyze_status.setText(
                f"Dry run complete in {res.get('elapsed_seconds', 0):.2f}s (read-only)."
            )
            self._populate_sql_preview(res)

        def _err(exc: Exception):
            self._set_sql_busy(False)
            self._sql_analyze_progress.setRange(0, 100)
            self._sql_analyze_progress.setValue(0)
            self._sql_analyze_status.setText(f"Analysis failed: {exc}")
            QMessageBox.warning(self, "Dry-Run Analysis Failed", f"Could not analyze SQL dump:\n{exc}")

        run_in_background(self, _work, on_success=_done, on_error=_err)

    def _populate_sql_preview(self, res: dict[str, Any]) -> None:
        self._sql_analysis = res
        p = palette()

        cutoff = res.get("cutoff", {})
        last_bill = cutoff.get("last_bill_no") or "—"
        last_date = cutoff.get("last_sale_date") or "—"
        max_sale_lid = (cutoff.get("max_legacy_ids") or {}).get("sale", "—")
        self._sql_cutoff_lbl.setText(
            f"PMS Cutoff: Last Bill {last_bill}  •  Date {last_date}  •  Max Legacy Sale ID {max_sale_lid}"
        )

        tb = res.get("trial_balance_before", {}).get("totals", {})
        tb_dr = float(tb.get("total_debit", 0.0) or 0.0)
        tb_cr = float(tb.get("total_credit", 0.0) or 0.0)
        tb_diff = float(tb.get("difference", 0.0) or 0.0)
        self._sql_tb_before_lbl.setText(
            f"Trial Balance Before: Dr ₹{tb_dr:,.2f}  |  Cr ₹{tb_cr:,.2f}  |  Diff ₹{tb_diff:,.2f}"
        )

        sql_mb = float(res.get("sql_bytes", 0) or 0) / (1024.0 * 1024.0)
        self._sql_elapsed_lbl.setText(
            f"Dump size: {sql_mb:.2f} MB  •  Analyzed in {res.get('elapsed_seconds', 0):.2f}s (0 bytes written)"
        )

        to_imp = res.get("to_import", {})
        skip = res.get("skipped_duplicates", {})
        mm = res.get("master_matching", {})
        mm_counts = mm.get("counts", {})
        missing_batches = res.get("missing_batches", [])
        warnings = res.get("warnings", [])
        ready = bool(res.get("ready_to_apply", False))

        # Status chip
        amb_total = int(mm_counts.get("ambiguous_total", 0) or 0)
        if not ready:
            self._sql_ready_chip.setText("Blocked — Cannot Apply")
            self._sql_ready_chip.setStyleSheet(
                f"background-color: {p['danger']}; color: #ffffff;"
                f" border-radius: 10px; padding: 3px 12px; font-weight: bold; font-size: 11px;"
            )
        elif amb_total > 0 or missing_batches or warnings:
            self._sql_ready_chip.setText(f"Ready (with {len(warnings)} notice/warning)")
            self._sql_ready_chip.setStyleSheet(
                f"background-color: {p['warning']}; color: #ffffff;"
                f" border-radius: 10px; padding: 3px 12px; font-weight: bold; font-size: 11px;"
            )
        else:
            self._sql_ready_chip.setText("✓ Clean & Ready to Apply")
            self._sql_ready_chip.setStyleSheet(
                f"background-color: {p['success']}; color: #ffffff;"
                f" border-radius: 10px; padding: 3px 12px; font-weight: bold; font-size: 11px;"
            )

        # Headline Metric Cards
        sales_cnt = int(to_imp.get("sales_bills", 0) or 0)
        pur_cnt = int(to_imp.get("purchase_bills", 0) or 0)
        cn_cnt = int(to_imp.get("credit_notes", 0) or 0)
        dn_cnt = int(to_imp.get("debit_notes", 0) or 0)
        adj_cnt = int(to_imp.get("stock_adjustments", 0) or 0)
        rec_cnt = int(to_imp.get("receipts", 0) or 0)
        pay_cnt = int(to_imp.get("payments", 0) or 0)
        mst_cnt = int(to_imp.get("new_masters", 0) or 0)
        bat_cnt = int(to_imp.get("new_batches", 0) or 0)
        led_cnt = int(to_imp.get("ledger_entries", 0) or 0)

        self._sql_mc_sales.set_value(sales_cnt, "success" if sales_cnt else "neutral")
        self._sql_mc_purchases.set_value(pur_cnt, "success" if pur_cnt else "neutral")
        self._sql_mc_returns.set_value(f"{cn_cnt}/{dn_cnt}", "neutral")
        self._sql_mc_adjustments.set_value(adj_cnt, "neutral")
        self._sql_mc_rec_pay.set_value(f"{rec_cnt}/{pay_cnt}", "neutral")
        self._sql_mc_masters_batches.set_value(f"{mst_cnt}/{bat_cnt}", "neutral")
        self._sql_mc_ledger.set_value(led_cnt, "neutral")

        # Detailed Summary Table
        summary_rows = [
            (
                "Sales Bills",
                f"{sales_cnt} bills ({to_imp.get('sales_lines', 0)} lines)",
                f"{skip.get('sales_bills', 0)} ({skip.get('sales_lines', 0)} lines)",
                f"Bills: {to_imp.get('sales_bill_range') or '—'}  •  "
                f"Dates: {to_imp.get('sales_date_range') or '—'}  •  "
                f"Total: ₹{float(to_imp.get('sales_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Purchase Bills",
                f"{pur_cnt} bills ({to_imp.get('purchase_lines', 0)} lines)",
                f"{skip.get('purchase_bills', 0)} ({skip.get('purchase_lines', 0)} lines)",
                f"Total: ₹{float(to_imp.get('purchase_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Returns (CN / DN)",
                f"CN: {cn_cnt} ({to_imp.get('credit_note_lines', 0)} ln) / DN: {dn_cnt} ({to_imp.get('debit_note_lines', 0)} ln)",
                f"CN: {skip.get('credit_notes', 0)} / DN: {skip.get('debit_notes', 0)}",
                f"CN Total: ₹{float(to_imp.get('credit_notes_total_amount', 0.0) or 0.0):,.2f}  •  "
                f"DN Total: ₹{float(to_imp.get('debit_notes_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Stock Adjustments",
                f"{adj_cnt}",
                f"{skip.get('stock_adjustments', 0)}",
                f"Adjustments strictly after cutoff date ({last_date})",
            ),
            (
                "Receipts & Payments",
                f"Rec: {rec_cnt} / Pay: {pay_cnt}",
                f"Rec: {skip.get('receipts', 0)} / Pay: {skip.get('payments', 0)}",
                f"Receipts: ₹{float(to_imp.get('receipts_total_amount', 0.0) or 0.0):,.2f}  •  "
                f"Payments: ₹{float(to_imp.get('payments_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Journals",
                f"{to_imp.get('journals', 0)} ({to_imp.get('journal_lines', 0)} lines)",
                f"{skip.get('journals', 0)}",
                "Accounting journal vouchers",
            ),
            (
                "New Masters / Batches",
                f"Masters: {mst_cnt} / Batches: {bat_cnt}",
                "—",
                f"Reused masters: {mm_counts.get('reused_total', 0)}  •  "
                f"Ambiguous: {amb_total} (txns skipped: {to_imp.get('ambiguous_skipped', 0)})",
            ),
            (
                "Ledger Entries",
                f"{led_cnt}",
                "—",
                f"Trial Balance Diff Before: ₹{tb_diff:,.2f}",
            ),
        ]
        with suspend_table_layout(self._sql_summary_table):
            self._sql_summary_table.setRowCount(len(summary_rows))
            for r_idx, row_vals in enumerate(summary_rows):
                for c_idx, val in enumerate(row_vals):
                    item = QTableWidgetItem(str(val))
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if c_idx == 0:
                        item.setFont(ui.readable_font(12, bold=True))
                    self._sql_summary_table.setItem(r_idx, c_idx, item)

        # Tab 1: Skipped Duplicates
        samples = skip.get("samples", [])
        total_skipped = int(skip.get("total", 0) or 0)
        self._sql_skipped_note.setText(
            f"Total skipped duplicates: {total_skipped} (showing {len(samples)} sample records)."
        )
        with suspend_table_layout(self._sql_skipped_table):
            self._sql_skipped_table.setRowCount(len(samples))
            for r_idx, s in enumerate(samples):
                vals = (
                    str(s.get("entity", "")),
                    str(s.get("legacy_id", "")),
                    str(s.get("voucher_no", "")),
                    str(s.get("date", "")),
                    f"₹{float(s.get('amount', 0.0) or 0.0):,.2f}",
                    str(s.get("reason", "")),
                )
                for c_idx, val in enumerate(vals):
                    item = QTableWidgetItem(val)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    self._sql_skipped_table.setItem(r_idx, c_idx, item)
        self._sql_detail_tabs.setTabText(0, f"Skipped Duplicates ({total_skipped})")

        # Tab 2: Master Matching (ambiguous first, highlighted in amber)
        master_rows: list[tuple[str, str, str, str, str, str]] = []
        for kind, amb_key, new_key, reuse_key in (
            ("Customer", "ambiguous_customers", "new_customers", "reused_customers"),
            ("Supplier", "ambiguous_suppliers", "new_suppliers", "reused_suppliers"),
            ("Item", "ambiguous_items", "new_items", "reused_items"),
            ("Ledger", "ambiguous_ledgers", "new_ledgers", "reused_ledgers"),
        ):
            for entry in mm.get(amb_key, []):
                cands = entry.get("candidates", [])
                cand_txt = entry.get("reason") or f"Candidates: {cands}"
                master_rows.append(("ambiguous", kind, "AMBIGUOUS", str(entry.get("legacy_id", "")), str(entry.get("name", "")), str(cand_txt)))
        for kind, items in (mm.get("ambiguous_other", {}) or {}).items():
            for entry in items:
                master_rows.append(("ambiguous", kind.title(), "AMBIGUOUS", str(entry.get("legacy_id", "")), str(entry.get("name", "")), str(entry.get("reason") or entry.get("candidates", ""))))
        for kind, new_key in (
            ("Customer", "new_customers"),
            ("Supplier", "new_suppliers"),
            ("Item", "new_items"),
            ("Ledger", "new_ledgers"),
        ):
            for entry in mm.get(new_key, []):
                detail = entry.get("phone") or entry.get("group") or f"MRP ₹{entry.get('mrp', '')}" if entry.get("mrp") is not None else "Will be created"
                master_rows.append(("new", kind, "NEW", str(entry.get("legacy_id", "")), str(entry.get("name", "")), str(detail)))
        for kind, reuse_key in (
            ("Customer", "reused_customers"),
            ("Supplier", "reused_suppliers"),
            ("Item", "reused_items"),
            ("Ledger", "reused_ledgers"),
        ):
            for entry in mm.get(reuse_key, [])[:100]:
                detail = entry.get("reason") or f"Matched existing ID {entry.get('existing_id', '')}"
                master_rows.append(("reused", kind, "REUSED", str(entry.get("legacy_id", "")), str(entry.get("name", "")), str(detail)))

        amber_bg = QColor("#fff3cd") if p["bg"] == "#ffffff" else QColor("#4d3800")
        amber_fg = QColor(p["warning"])
        with suspend_table_layout(self._sql_masters_table):
            self._sql_masters_table.setRowCount(len(master_rows))
            for r_idx, (role, kind, status_txt, lid_txt, name_txt, det_txt) in enumerate(master_rows):
                for c_idx, val in enumerate((kind, status_txt, lid_txt, name_txt, det_txt)):
                    item = QTableWidgetItem(val)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if role == "ambiguous":
                        item.setBackground(amber_bg)
                        item.setForeground(amber_fg)
                        item.setFont(ui.readable_font(12, bold=True))
                    elif role == "new" and c_idx == 1:
                        item.setForeground(QColor(p["accent"]))
                        item.setFont(ui.readable_font(12, bold=True))
                    elif role == "reused" and c_idx == 1:
                        item.setForeground(QColor(p["success"]))
                    self._sql_masters_table.setItem(r_idx, c_idx, item)
        self._sql_masters_note.setText(
            f"Reused: {mm_counts.get('reused_total', 0)}  •  "
            f"New: {mm_counts.get('new_total', 0)}  •  "
            f"Ambiguous (amber, never guessed): {amb_total}"
        )
        self._sql_detail_tabs.setTabText(
            1,
            f"Master Matching ({amb_total} ambiguous)" if amb_total else f"Master Matching ({len(master_rows)})",
        )

        # Tab 3: Missing / Short Stock & Warnings
        warn_rows: list[tuple[str, str, str, str, str, str]] = []
        for mb in missing_batches:
            st = str(mb.get("status", "missing"))
            sev = "danger" if not mb.get("fefo_covered") else "warning"
            status_label = "SHORTAGE" if not mb.get("fefo_covered") else "FEFO FALLBACK"
            bill_ctx = f"{mb.get('bill_no', '')} ({mb.get('sale_date', '')})"
            item_bat = f"{mb.get('item_name', '')} | Batch: {mb.get('requested_batch', '')}"
            qty_txt = f"Req {mb.get('requested_qty', 0)} / Exact {mb.get('exact_batch_available', 0)} (Total {mb.get('item_total_available', 0)})"
            used = ", ".join(f"{u.get('batch_no')}×{u.get('qty')}" for u in mb.get("batches_used", []))
            det = f"Used: {used or 'none'}; Shortage: {mb.get('shortage_qty', 0)}"
            warn_rows.append((sev, status_label, bill_ctx, item_bat, qty_txt, det))
        for w in warnings:
            warn_rows.append(("warning", str(w.get("kind", "warning")), "Dry Run", "—", "—", str(w.get("message", ""))))

        with suspend_table_layout(self._sql_warnings_table):
            self._sql_warnings_table.setRowCount(len(warn_rows))
            for r_idx, (sev, st_lbl, b_ctx, it_bat, q_txt, det) in enumerate(warn_rows):
                for c_idx, val in enumerate((st_lbl, b_ctx, it_bat, q_txt, det)):
                    item = QTableWidgetItem(val)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if sev == "danger":
                        item.setForeground(QColor(p["danger"]))
                    elif sev == "warning":
                        item.setForeground(QColor(p["warning"]))
                    self._sql_warnings_table.setItem(r_idx, c_idx, item)
        self._sql_detail_tabs.setTabText(2, f"Stock & Warnings ({len(warn_rows)})")

        self._sql_card_preview.setVisible(True)
        self._sql_card_apply.setVisible(True)
        self._update_sql_apply_enabled()

    def _sql_run_apply(self, _checked: bool = False, *, db_path: str | None = None, backup_dir: str | None = None) -> None:
        if self._sql_busy or self._sql_analysis is None:
            return
        if not self._sql_analysis.get("ready_to_apply", False):
            return
        if self._sql_confirm_edit.text() != "IMPORT":
            QMessageBox.warning(self, "Confirmation Required", "Type IMPORT in the confirmation box to proceed.")
            return
        try:
            auth.session.require(auth.PERM_IMPORT_DATA)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission Denied", str(exc))
            return

        sql_path = self._sql_file_path
        self._sql_card_result.setVisible(False)
        self._sql_card_error.setVisible(False)
        self._set_sql_busy(True, phase="apply")

        def _work():
            return incremental_sql_import.apply_incremental_sql(
                sql_path,
                db_path=db_path,
                backup_dir=backup_dir,
                progress_cb=lambda pct, msg: self._sql_progress.emit("apply", pct, msg),
            )

        def _done(res: dict[str, Any]):
            self._set_sql_busy(False)
            self._sql_apply_progress.setRange(0, 100)
            self._sql_apply_progress.setValue(100)
            self._sql_apply_status.setText(f"Applied in {res.get('elapsed_seconds', 0):.2f}s.")
            self._populate_sql_result(res)

        def _err(exc: Exception):
            self._set_sql_busy(False)
            self._sql_apply_progress.setRange(0, 100)
            self._sql_apply_progress.setValue(0)
            self._sql_apply_status.setText("Import aborted — full rollback executed.")
            self._populate_sql_error(exc)

        run_in_background(self, _work, on_success=_done, on_error=_err)

    def _populate_sql_result(self, res: dict[str, Any]) -> None:
        self._sql_apply_result = res
        p = palette()
        self._sql_card_error.setVisible(False)
        self._sql_card_result.setVisible(True)

        backup = res.get("backup", {})
        bk_path = str(backup.get("path", "—"))
        sha = str(backup.get("sha256", ""))
        sha_prefix = sha[:16] + "…" if len(sha) > 16 else (sha or "—")
        integrity = str(res.get("integrity_check", backup.get("integrity_check", "—")))

        self._sql_res_title.setText(
            f"✓ Incremental Import Applied Successfully ({res.get('elapsed_seconds', 0):.2f}s)"
        )
        self._sql_res_integrity_chip.setText(
            f"Integrity: {integrity.upper()}  •  Backup Validated"
        )
        self._sql_res_integrity_chip.setStyleSheet(
            f"background-color: {p['success']}; color: #ffffff;"
            f" border-radius: 10px; padding: 3px 12px; font-weight: bold; font-size: 11px;"
        )

        self._sql_res_backup_path.setText(bk_path)
        self._sql_res_sha_lbl.setText(
            f"SHA-256 Prefix: {sha_prefix}  •  SHA-256 Match: {backup.get('sha256_match', False)}  •  "
            f"Backup Integrity: {backup.get('integrity_check', '—')}"
        )

        tb_before = res.get("trial_balance_before", {}).get("totals", {})
        tb_after = res.get("trial_balance_after", {}).get("totals", {})
        diff_before = float(tb_before.get("difference", 0.0) or 0.0)
        diff_after = float(tb_after.get("difference", 0.0) or 0.0)
        delta = float(res.get("tb_diff_delta", 0.0) or 0.0)
        self._sql_res_tb_lbl.setText(
            f"Trial Balance Diff — Before: ₹{diff_before:,.2f}  →  After: ₹{diff_after:,.2f}  "
            f"(Delta: ₹{delta:,.2f} — Unchanged)"
        )

        last_bno = res.get("last_bill_no") or "—"
        next_bno = res.get("next_bill_no") or "—"
        self._sql_res_bill_lbl.setText(
            f"Highest Imported Bill: {last_bno}  →  Next PMS Bill No: {next_bno}"
        )

        mb_cnt = len(res.get("missing_batches", []))
        amb_txns = len((res.get("ambiguous_matches", {}) or {}).get("skipped_transactions", []))
        self._sql_res_notes_lbl.setText(
            f"Stock batch alerts during apply: {mb_cnt}  •  Ambiguous transactions skipped: {amb_txns}"
        )

        imp = res.get("imported", {})
        skp = res.get("skipped", {})
        rows = [
            (
                "Sales Bills",
                f"{imp.get('sales_bills', 0)} ({imp.get('sales_lines', 0)} lines)",
                f"{skp.get('sales_bills', 0)}",
                f"Range: {imp.get('sales_bill_range') or '—'}  •  Total: ₹{float(imp.get('sales_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Purchase Bills",
                f"{imp.get('purchase_bills', 0)} ({imp.get('purchase_lines', 0)} lines)",
                f"{skp.get('purchase_bills', 0)}",
                f"Total: ₹{float(imp.get('purchase_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Credit Notes",
                f"{imp.get('credit_notes', 0)} ({imp.get('credit_note_lines', 0)} lines)",
                f"{skp.get('credit_notes', 0)}",
                f"Total: ₹{float(imp.get('credit_notes_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Debit Notes",
                f"{imp.get('debit_notes', 0)} ({imp.get('debit_note_lines', 0)} lines)",
                f"{skp.get('debit_notes', 0)}",
                f"Total: ₹{float(imp.get('debit_notes_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "Stock Adjustments",
                f"{imp.get('stock_adjustments', 0)}",
                f"{skp.get('stock_adjustments', 0)}",
                "Applied after cutoff date",
            ),
            (
                "Receipts & Payments",
                f"Rec: {imp.get('receipts', 0)} / Pay: {imp.get('payments', 0)}",
                f"Rec: {skp.get('receipts', 0)} / Pay: {skp.get('payments', 0)}",
                f"Receipts: ₹{float(imp.get('receipts_total_amount', 0.0) or 0.0):,.2f}  •  "
                f"Payments: ₹{float(imp.get('payments_total_amount', 0.0) or 0.0):,.2f}",
            ),
            (
                "New Masters & Batches",
                f"Masters: {imp.get('new_masters', 0)} / Batches: {imp.get('new_batches', 0)}",
                f"Ambiguous txns: {skp.get('ambiguous_transactions', 0)}",
                "Recorded in legacy_id_map for idempotency",
            ),
            (
                "Ledger Entries",
                f"{imp.get('ledger_entries', 0)}",
                "—",
                f"TB Diff Delta: ₹{delta:,.2f}",
            ),
        ]
        with suspend_table_layout(self._sql_result_table):
            self._sql_result_table.setRowCount(len(rows))
            for r_idx, row_vals in enumerate(rows):
                for c_idx, val in enumerate(row_vals):
                    item = QTableWidgetItem(str(val))
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if c_idx == 0:
                        item.setFont(ui.readable_font(12, bold=True))
                    self._sql_result_table.setItem(r_idx, c_idx, item)

        # Lock/clear confirmation input to prevent accidental double-apply
        self._sql_confirm_edit.clear()

    def _populate_sql_error(self, exc: Exception) -> None:
        self._sql_card_result.setVisible(False)
        self._sql_card_error.setVisible(True)
        self._sql_error_detail_lbl.setText(f"Error details: {exc}")

    def _sql_copy_backup_path(self) -> None:
        path = self._sql_res_backup_path.text().strip()
        if path and path != "—":
            clipboard = QApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(path)
            self._sql_btn_copy_backup.setText("Copied ✓")

    def _sql_open_backup_folder(self) -> None:
        path = self._sql_res_backup_path.text().strip()
        if not path or path == "—":
            return
        p = Path(path)
        folder = p.parent if p.parent.exists() else p
        if sys.platform == "win32" and p.is_file():
            try:
                subprocess.Popen(["explorer", "/select,", str(p)])
                return
            except Exception:
                pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ── Day / Night Theme Refresh ────────────────────────────────────────────

    def refresh_theme(self) -> None:
        """Re-apply live Day/Night colors in place (state preserved)."""
        p = palette()
        self.setStyleSheet(f"background-color: {p['bg']}; color: {p['text']}; font-family: {FONT_FAMILY};")

        # Mode switcher bar
        self._refresh_mode_bar_style(p)

        # Step Indicator
        self._step_bar.refresh_theme(p)

        # Step 1 & 2 Cards
        card_style = (
            f"background-color: {p['surface_alt']}; border: 1px solid {p['border']}; border-radius: 4px;"
        )
        self._card_step1.setStyleSheet(f"#Step1Card {{ {card_style} }}")
        self._card_step2.setStyleSheet(f"#Step2Card {{ {card_style} }}")
        self._guide_box.setStyleSheet(f"#GuideBox {{ {card_style} }}")
        self._card_sql_promo.setStyleSheet(
            f"#SqlPromoCard {{ background-color: {p['surface']};"
            f" border: 1px solid {p['accent']}; border-radius: 4px; }}"
        )

        # Dropzone
        self._dropzone.setStyleSheet(
            f"#FileDropzone {{ background-color: {p['surface']};"
            f" border: 1px dashed {p['border']}; border-radius: 4px; }}"
        )

        # Master info badge
        self._master_info_lbl.setStyleSheet(
            f"background-color: {p['surface']}; color: {p['text']};"
            f" border: 1px solid {p['border']}; border-radius: 4px; padding: 8px 12px;"
        )

        # Quick select pills
        for btn in self._card_step1.findChildren(QPushButton):
            if btn.text() in [import_service.DISPLAY_NAMES[m] for m in import_service.MASTER_TYPES]:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {p['surface']}; color: {p['text']};"
                    f" border: 1px solid {p['border']}; border-radius: 12px;"
                    f" font-size: 11px; padding: 3px 10px; }}"
                    f"QPushButton:hover {{ background-color: {p['selected']}; border-color: {p['accent']}; }}"
                )

        # Chips
        chip_style = (
            f"background-color: {p['surface']}; color: {p['accent']};"
            f" border: 1px solid {p['border']}; border-radius: 12px; padding: 4px 10px;"
        )
        self._mapping_info_chip.setStyleSheet(chip_style)
        self._review_info_chip.setStyleSheet(chip_style)

        # Metric cards
        self._card_total.refresh_theme(p)
        self._card_valid.refresh_theme(p)
        self._card_invalid.refresh_theme(p)
        self._card_duplicates.refresh_theme(p)
        self._card_missing_req.refresh_theme(p)

        # Advanced Options Collapsible
        self._adv_section.refresh_theme(p)

        # Clean Banner
        self._clean_banner.setStyleSheet(
            f"#CleanBanner {{ background-color: {p['surface_alt']};"
            f" border: 1px solid {p['success']}; border-radius: 4px; color: {p['success']}; }}"
        )
        self._clean_lbl.setStyleSheet(f"color: {p['success']};")

        # Tables
        ui.style_data_table(self._mapping_table, stretch_columns=(0, 1))
        ui.style_data_table(self._preview_table)
        ui.style_data_table(self._issues_table, stretch_columns=(3,))

        # Missing required banner
        if self._missing_req_banner.isVisible():
            self._missing_req_banner.setStyleSheet(
                f"#MissingReqBanner {{ background-color: {p['surface_alt']};"
                f" border: 1px solid {p['danger']}; border-radius: 4px; color: {p['danger']}; }}"
            )

        # Incremental .sql cards & tables
        self._sql_card_file.setStyleSheet(f"#SqlFileCard {{ {card_style} }}")
        self._sql_card_preview.setStyleSheet(f"#SqlPreviewCard {{ {card_style} }}")
        self._sql_card_apply.setStyleSheet(f"#SqlApplyCard {{ {card_style} }}")
        self._sql_card_result.setStyleSheet(
            f"#SqlResultCard {{ background-color: {p['surface_alt']};"
            f" border: 1px solid {p['success']}; border-radius: 4px; }}"
        )
        self._sql_card_error.setStyleSheet(
            f"#SqlErrorCard {{ background-color: {p['surface_alt']};"
            f" border: 1px solid {p['danger']}; border-radius: 4px; }}"
        )
        self._sql_error_title.setStyleSheet(f"color: {p['danger']};")
        self._sql_res_title.setStyleSheet(f"color: {p['success']};")
        self._sql_dropzone.setStyleSheet(
            f"#SqlFileDropzone {{ background-color: {p['surface']};"
            f" border: 1px dashed {p['border']}; border-radius: 4px; }}"
        )
        self._sql_cutoff_banner.setStyleSheet(
            f"#SqlCutoffBanner {{ background-color: {p['surface']};"
            f" border: 1px solid {p['border']}; border-radius: 4px; }}"
        )
        self._sql_backup_box.setStyleSheet(
            f"#SqlBackupBox {{ background-color: {p['surface']};"
            f" border: 1px solid {p['border']}; border-radius: 4px; }}"
        )
        self._sql_continuity_box.setStyleSheet(
            f"#SqlContinuityBox {{ background-color: {p['surface']};"
            f" border: 1px solid {p['border']}; border-radius: 4px; }}"
        )
        for mc in (
            self._sql_mc_sales,
            self._sql_mc_purchases,
            self._sql_mc_returns,
            self._sql_mc_adjustments,
            self._sql_mc_rec_pay,
            self._sql_mc_masters_batches,
            self._sql_mc_ledger,
        ):
            mc.refresh_theme(p)
        ui.style_data_table(self._sql_summary_table, stretch_columns=(3,))
        ui.style_data_table(self._sql_skipped_table, stretch_columns=(5,))
        ui.style_data_table(self._sql_masters_table, stretch_columns=(4,))
        ui.style_data_table(self._sql_warnings_table, stretch_columns=(4,))
        ui.style_data_table(self._sql_result_table, stretch_columns=(3,))
