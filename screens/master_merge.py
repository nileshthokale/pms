"""Admin-only Duplicate Master Merge screen (Customer / Supplier / Item)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QSplitter,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database import auth
from database.master_merge_dao import (
    MasterMergeError,
    ensure_schema,
    find_duplicates,
    list_active_records,
    merge_masters,
    preview_merge,
)
from ui import components as ui
from ui.input_rules import set_uppercase
from ui.theme import FONT_FAMILY, TYPE_FORM_LABEL, TYPE_HINT, TYPE_SECTION_HEADER, TYPE_VALUE, palette

_ENTITY_TABS = (
    ("Customer", "customer"),
    ("Supplier", "supplier"),
    ("Item", "item"),
)

_COUNT_LABELS = {
    "sales_invoices": "Sales Invoices",
    "credit_notes": "Credit Notes",
    "customer_receipts": "Customer Receipts",
    "patient_addresses": "Patient Addresses",
    "hold_bills": "Hold Bills",
    "purchase_invoices": "Purchase Invoices",
    "debit_notes": "Debit Notes",
    "supplier_payments": "Supplier Payments",
    "ledger_transactions": "Ledger Transactions",
    "journal_entry_items": "Journal Entry Lines",
    "purchase_invoice_items": "Purchase Line Items",
    "sales_invoice_items": "Sales Line Items",
    "credit_note_items": "Credit Note Lines",
    "debit_note_items": "Debit Note Lines",
    "stock_adjustments": "Stock Adjustments",
    "hold_bill_items": "Hold Bill Lines",
    "stock_batches_move": "Stock Batches (Moved)",
    "stock_batches_blend": "Stock Batches (Overlapping Blend)",
    "item_ingredients_move": "Ingredients (Moved)",
    "item_ingredients_dedup": "Ingredients (Deduplicated)",
    "item_opening_balances_move": "Opening Balance Rows (Moved)",
    "item_opening_balances_blend": "Opening Balance Rows (Summed)",
}


def _record_label(rec: dict, entity_type: str) -> str:
    rid = rec.get("id", "")
    name = rec.get("name", "")
    if entity_type == "item":
        unit = rec.get("unit_name") or ""
        pack = rec.get("pack_size") or ""
        suffix = " / ".join(x for x in (unit, pack) if x)
        return f"[{rid}] {name}" + (f" ({suffix})" if suffix else "")
    phone = rec.get("contact_no") or ""
    city = rec.get("city") or ""
    extra = " | ".join(x for x in (phone, city) if x)
    return f"[{rid}] {name}" + (f" ({extra})" if extra else "")


class MasterMergeConfirmDialog(QDialog):
    """Irreversible merge warning requiring BOTH reason and explicit checkbox."""

    def __init__(self, preview: dict, parent: QWidget | None = None):
        super().__init__(parent)
        self._preview = preview
        et = preview["entity_type"].capitalize()
        keep = preview["keep_record"]
        merge = preview["merge_record"]
        total_rows = preview["total_rows_to_move"]

        self.setWindowTitle(f"Irreversible Warning — Confirm {et} Merge")
        self.setModal(True)
        self.setMinimumWidth(640)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        # Danger warning banner
        self._warn_box = QFrame(self)
        self._warn_box.setObjectName("MergeIrreversibleWarning")
        wl = QVBoxLayout(self._warn_box)
        wl.setContentsMargins(14, 12, 14, 12)
        wl.setSpacing(6)
        self._warn_title = QLabel("IRREVERSIBLE ACTION — READ CAREFULLY")
        wl.addWidget(self._warn_title)
        self._warn_body = QLabel(
            f"Merging {et} records permanently moves all linked bills, notes, "
            "payments, stock batches, and ledger history into the KEEP record, "
            "and marks the MERGE record inactive. It cannot be undone from the UI.\n"
            "An automatic SQLite online backup will be created and integrity-checked "
            "BEFORE any change is made."
        )
        self._warn_body.setWordWrap(True)
        wl.addWidget(self._warn_body)
        root.addWidget(self._warn_box)

        # Summary grid
        self._summary_box = QFrame(self)
        self._summary_box.setObjectName("MergeSummaryBox")
        sg = QGridLayout(self._summary_box)
        sg.setContentsMargins(12, 10, 12, 10)
        sg.setHorizontalSpacing(12)
        sg.setVerticalSpacing(6)

        lbl_keep = QLabel("KEEP (Active):")
        lbl_keep.setStyleSheet(ui.label_style(bold=True))
        val_keep = QLabel(f"[ID {keep['id']}] {keep['name']}")
        val_keep.setWordWrap(True)
        sg.addWidget(lbl_keep, 0, 0)
        sg.addWidget(val_keep, 0, 1)

        lbl_merge = QLabel("MERGE (Deactivate):")
        lbl_merge.setStyleSheet(ui.label_style(bold=True))
        val_merge = QLabel(f"[ID {merge['id']}] {merge['name']}")
        val_merge.setWordWrap(True)
        sg.addWidget(lbl_merge, 1, 0)
        sg.addWidget(val_merge, 1, 1)

        lbl_rows = QLabel("Rows to Move / Blend:")
        lbl_rows.setStyleSheet(ui.label_style(bold=True))
        val_rows = QLabel(str(total_rows))
        sg.addWidget(lbl_rows, 2, 0)
        sg.addWidget(val_rows, 2, 1)

        lbl_tb = QLabel("Trial Balance Diff:")
        lbl_tb.setStyleSheet(ui.label_style(bold=True))
        val_tb = QLabel(f"{preview['tb_diff_before']:.2f} (verified identical after merge)")
        sg.addWidget(lbl_tb, 3, 0)
        sg.addWidget(val_tb, 3, 1)
        root.addWidget(self._summary_box)

        if preview.get("warnings"):
            warn_notes = QLabel("\n".join(f"• {w}" for w in preview["warnings"]))
            warn_notes.setWordWrap(True)
            warn_notes.setStyleSheet(ui.label_style(size=TYPE_HINT))
            root.addWidget(warn_notes)

        # Mandatory reason
        self._reason_label = QLabel("Reason for merge (mandatory):")
        self._reason_label.setStyleSheet(ui.label_style(bold=True))
        root.addWidget(self._reason_label)

        self.reason_edit = QLineEdit(self)
        ui.style_edit(self.reason_edit)
        set_uppercase(self.reason_edit, False)
        self.reason_edit.setPlaceholderText("e.g., Duplicate entry with typo in name / same phone")
        self.reason_edit.textChanged.connect(self._sync_confirm_state)
        root.addWidget(self.reason_edit)

        # Explicit checkbox
        self.confirm_checkbox = QCheckBox(
            "I confirm this merge is irreversible and will deactivate the merged record.",
            self,
        )
        self.confirm_checkbox.toggled.connect(self._sync_confirm_state)
        root.addWidget(self.confirm_checkbox)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        self.cancel_btn = ui.ActionButton("Cancel", "secondary", self)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.confirm_btn = ui.ActionButton("Backup && Execute Merge", "danger", self)
        self.confirm_btn.setEnabled(False)
        self.confirm_btn.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.confirm_btn)
        root.addLayout(btn_row)

        self.refresh_theme()
        self.adjustSize()
        self.reason_edit.setFocus()

    def _sync_confirm_state(self) -> None:
        ready = bool(self.reason_edit.text().strip()) and self.confirm_checkbox.isChecked()
        self.confirm_btn.setEnabled(ready)

    def _on_confirm(self) -> None:
        if not self.reason_edit.text().strip():
            QMessageBox.warning(self, "Reason Required", "Please enter a reason for the merge.")
            self.reason_edit.setFocus()
            return
        if not self.confirm_checkbox.isChecked():
            QMessageBox.warning(
                self,
                "Confirmation Required",
                "Please check the irreversible-action confirmation box to proceed.",
            )
            return
        self.accept()

    def reason(self) -> str:
        return self.reason_edit.text().strip()

    def refresh_theme(self) -> None:
        p = palette()
        is_dark = p["bg"] == "#000000"
        warn_bg = "#3b1111" if is_dark else "#fdecec"
        warn_border = "#ef4444" if is_dark else "#dc2626"
        warn_fg = "#fecaca" if is_dark else "#7f1d1d"
        self.setStyleSheet(f"QDialog {{ background-color: {p['bg']}; color: {p['text']}; }}")
        self._warn_box.setStyleSheet(
            f"QFrame#MergeIrreversibleWarning {{ background-color: {warn_bg}; "
            f"border: 1px solid {warn_border}; border-radius: 4px; }}"
        )
        self._warn_title.setStyleSheet(
            f"color: {warn_fg}; font-weight: bold; font-size: {TYPE_SECTION_HEADER}px; "
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._warn_body.setStyleSheet(
            f"color: {warn_fg}; font-size: {TYPE_FORM_LABEL}px; "
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._summary_box.setStyleSheet(
            f"QFrame#MergeSummaryBox {{ background-color: {p['surface']}; border: 1px solid {p['border']}; border-radius: 4px; }}"
            f"QFrame#MergeSummaryBox QLabel {{ background: transparent; border: none; }}"
        )
        self.confirm_checkbox.setStyleSheet(
            f"QCheckBox {{ color: {p['text']}; font-size: {TYPE_FORM_LABEL}px; font-family: {FONT_FAMILY}; }}"
        )
        ui.style_edit(self.reason_edit)
        ui.style_button(self.cancel_btn, "secondary")
        ui.style_button(self.confirm_btn, "danger")


class MasterMergePage(QWidget):
    """Owner/ADMIN-only Duplicate Master Merge page."""

    window_title_text = "Duplicate Master Merge"

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._entity_type = "customer"
        self._groups: list[dict] = []
        self._current_preview: dict | None = None
        self._active_records: list[dict] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header
        self._header = ui.PageHeader(
            "Duplicate Master Merge",
            "Owner-only tool — automatic verified backup before every merge",
            self,
        )
        self.find_btn = ui.ActionButton("Find Duplicates", "primary", self)
        self.find_btn.clicked.connect(self._on_find_duplicates)
        self._header.add_action(self.find_btn)
        root.addWidget(self._header)

        # Entity tabs + threshold bar
        self._toolbar = QFrame(self)
        self._toolbar.setObjectName("MergeToolbar")
        tl = QHBoxLayout(self._toolbar)
        tl.setContentsMargins(12, 6, 12, 6)
        tl.setSpacing(12)

        self.entity_tabs = QTabBar(self)
        self.entity_tabs.setExpanding(False)
        for label, _code in _ENTITY_TABS:
            self.entity_tabs.addTab(label)
        self.entity_tabs.currentChanged.connect(self._on_tab_changed)
        tl.addWidget(self.entity_tabs)

        tl.addStretch()

        self._sim_label = QLabel("Name Similarity ≥")
        self._sim_label.setStyleSheet(ui.label_style())
        tl.addWidget(self._sim_label)

        self.similarity_spin = QDoubleSpinBox(self)
        self.similarity_spin.setRange(60.0, 100.0)
        self.similarity_spin.setSingleStep(2.0)
        self.similarity_spin.setValue(84.0)
        self.similarity_spin.setSuffix("%")
        self.similarity_spin.setFixedWidth(92)
        tl.addWidget(self.similarity_spin)

        self.refresh_btn = ui.ActionButton("Reload Lists", "secondary", self)
        self.refresh_btn.clicked.connect(self._load_active_records)
        tl.addWidget(self.refresh_btn)

        root.addWidget(self._toolbar)

        # Main splitter: duplicate groups on left, keep/merge + preview on right
        splitter = QSplitter(Qt.Horizontal, self)
        splitter.setContentsMargins(10, 10, 10, 8)

        # Left panel: duplicate groups
        left = QWidget(self)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 6, 0)
        ll.setSpacing(6)

        self._groups_title = QLabel("Detected Duplicate Groups")
        self._groups_title.setStyleSheet(ui.label_style(bold=True, size=TYPE_SECTION_HEADER))
        ll.addWidget(self._groups_title)

        self.groups_table = QTableWidget(0, 4, self)
        self.groups_table.setHorizontalHeaderLabels(["Grp", "Match Reason", "Count", "Records"])
        ui.style_data_table(
            self.groups_table,
            stretch_columns=(3,),
            resize_to_contents=(0, 1, 2),
        )
        self.groups_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.groups_table.itemSelectionChanged.connect(self._on_group_selected)
        ll.addWidget(self.groups_table, 1)

        self._groups_hint = QLabel("Click Find Duplicates to scan, or pick records manually on the right.")
        self._groups_hint.setWordWrap(True)
        self._groups_hint.setStyleSheet(ui.label_style(dim=True, size=TYPE_HINT))
        ll.addWidget(self._groups_hint)
        splitter.addWidget(left)

        # Right panel: selection + preview + action
        right = QWidget(self)
        rl = QVBoxLayout(right)
        rl.setContentsMargins(6, 0, 0, 0)
        rl.setSpacing(8)

        self._pick_card = QFrame(self)
        self._pick_card.setObjectName("MergePickCard")
        pl = QGridLayout(self._pick_card)
        pl.setContentsMargins(12, 10, 12, 10)
        pl.setHorizontalSpacing(10)
        pl.setVerticalSpacing(8)

        lbl_k = QLabel("KEEP (Active Master):")
        lbl_k.setStyleSheet(ui.label_style(bold=True))
        self.keep_combo = QComboBox(self)
        self.keep_combo.setEditable(False)
        ui.style_combo(self.keep_combo, upper=False)
        pl.addWidget(lbl_k, 0, 0)
        pl.addWidget(self.keep_combo, 0, 1)

        lbl_m = QLabel("MERGE (Deactivate):")
        lbl_m.setStyleSheet(ui.label_style(bold=True))
        self.merge_combo = QComboBox(self)
        self.merge_combo.setEditable(False)
        ui.style_combo(self.merge_combo, upper=False)
        pl.addWidget(lbl_m, 1, 0)
        pl.addWidget(self.merge_combo, 1, 1)

        btns_pick = QHBoxLayout()
        btns_pick.setSpacing(8)
        self.swap_btn = ui.ActionButton("Swap Keep / Merge", "secondary", self)
        self.swap_btn.clicked.connect(self._on_swap)
        btns_pick.addWidget(self.swap_btn)

        self.preview_btn = ui.ActionButton("Preview Counts", "primary", self)
        self.preview_btn.clicked.connect(self._on_preview)
        btns_pick.addWidget(self.preview_btn)
        btns_pick.addStretch()

        self.merge_btn = ui.ActionButton("Merge Duplicates…", "danger", self)
        self.merge_btn.setEnabled(False)
        self.merge_btn.clicked.connect(self._on_merge_clicked)
        btns_pick.addWidget(self.merge_btn)

        pl.addLayout(btns_pick, 2, 0, 1, 2)
        rl.addWidget(self._pick_card)

        # Preview warning strip
        self._warning_banner = QFrame(self)
        self._warning_banner.setObjectName("MergePreviewWarnings")
        wbl = QVBoxLayout(self._warning_banner)
        wbl.setContentsMargins(10, 8, 10, 8)
        self._warning_label = QLabel("")
        self._warning_label.setWordWrap(True)
        wbl.addWidget(self._warning_label)
        self._warning_banner.hide()
        rl.addWidget(self._warning_banner)

        # Preview counts table
        preview_hdr = QHBoxLayout()
        self._preview_title = QLabel("Merge Preview — Exact Rows to Move")
        self._preview_title.setStyleSheet(ui.label_style(bold=True, size=TYPE_SECTION_HEADER))
        preview_hdr.addWidget(self._preview_title)
        preview_hdr.addStretch()
        self._tb_label = QLabel("")
        self._tb_label.setStyleSheet(ui.label_style(size=TYPE_VALUE, bold=True))
        preview_hdr.addWidget(self._tb_label)
        rl.addLayout(preview_hdr)

        self.preview_table = QTableWidget(0, 2, self)
        self.preview_table.setHorizontalHeaderLabels(["Data Category", "Row Count"])
        ui.style_data_table(
            self.preview_table,
            stretch_columns=(0,),
            resize_to_contents=(1,),
        )
        self.preview_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        rl.addWidget(self.preview_table, 1)

        # Overlapping batch table (items only)
        self._batch_title = QLabel("Overlapping Stock Batches (Weighted-Average net_rate Blend)")
        self._batch_title.setStyleSheet(ui.label_style(bold=True))
        self._batch_title.hide()
        rl.addWidget(self._batch_title)

        self.batch_table = QTableWidget(0, 5, self)
        self.batch_table.setHorizontalHeaderLabels(
            ["Batch No", "Keep Qty", "Merge Qty", "Combined Qty", "Blended Net Rate"]
        )
        ui.style_data_table(
            self.batch_table,
            stretch_columns=(0,),
            resize_to_contents=(1, 2, 3, 4),
        )
        self.batch_table.hide()
        rl.addWidget(self.batch_table)

        splitter.addWidget(right)
        splitter.setSizes([520, 820])
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)
        root.addWidget(splitter, 1)

        # Footer status bar
        self._footer = QFrame(self)
        self._footer.setObjectName("MergeStatusBar")
        self._footer.setFixedHeight(40)
        fl = QHBoxLayout(self._footer)
        fl.setContentsMargins(14, 0, 14, 0)
        self._status_label = QLabel("Ready — select entity type and click Find Duplicates.")
        self._status_label.setStyleSheet(ui.label_style(size=TYPE_VALUE))
        fl.addWidget(self._status_label, 1)
        root.addWidget(self._footer)

        self.keep_combo.currentIndexChanged.connect(self._invalidate_preview)
        self.merge_combo.currentIndexChanged.connect(self._invalidate_preview)

        self.refresh_theme()
        self._guard(silent=True)
        self._load_active_records()

    # ── Permissions ──────────────────────────────────────────────────

    def _guard(self, *, silent: bool = False) -> bool:
        user = getattr(auth.session, "user", None)
        if user is not None and (
            not auth.session.is_admin()
            or not auth.session.has_permission(auth.PERM_MASTER_MERGE)
        ):
            self.groups_table.setRowCount(0)
            self.preview_table.setRowCount(0)
            self.merge_btn.setEnabled(False)
            self.find_btn.setEnabled(False)
            self.preview_btn.setEnabled(False)
            if not silent:
                QMessageBox.warning(
                    self,
                    "Permission denied",
                    "Owner (ADMIN) permission required for Duplicate Master Merge.",
                )
            return False
        self.find_btn.setEnabled(True)
        self.preview_btn.setEnabled(True)
        return True

    def refresh_permissions(self) -> None:
        if self._guard(silent=True):
            self._load_active_records()

    # ── Data loading & selection ─────────────────────────────────────

    def _on_tab_changed(self, index: int) -> None:
        if 0 <= index < len(_ENTITY_TABS):
            self._entity_type = _ENTITY_TABS[index][1]
            self._groups = []
            self.groups_table.setRowCount(0)
            self._invalidate_preview()
            self._load_active_records()
            self._status_label.setText(
                f"{_ENTITY_TABS[index][0]} tab selected — click Find Duplicates to scan."
            )

    def _load_active_records(self) -> None:
        if not self._guard(silent=True):
            return
        try:
            ensure_schema()
            self._active_records = list_active_records(self._entity_type)
        except Exception as exc:
            self._status_label.setText(f"Could not load records: {exc}")
            return

        self.keep_combo.blockSignals(True)
        self.merge_combo.blockSignals(True)
        self.keep_combo.clear()
        self.merge_combo.clear()
        self.keep_combo.addItem("— Select Keep record —", None)
        self.merge_combo.addItem("— Select Merge record —", None)
        for rec in self._active_records:
            lbl = _record_label(rec, self._entity_type)
            self.keep_combo.addItem(lbl, int(rec["id"]))
            self.merge_combo.addItem(lbl, int(rec["id"]))
        self.keep_combo.blockSignals(False)
        self.merge_combo.blockSignals(False)

    def _on_find_duplicates(self) -> None:
        if not self._guard(silent=False):
            return
        threshold = float(self.similarity_spin.value()) / 100.0
        try:
            self._groups = find_duplicates(self._entity_type, similarity_threshold=threshold)
        except Exception as exc:
            QMessageBox.critical(self, "Duplicate Scan Error", f"Scan failed:\n{exc}")
            return

        self.groups_table.setRowCount(len(self._groups))
        for row_idx, g in enumerate(self._groups):
            reasons = "; ".join(g["reasons"])
            names = ", ".join(f"[{r['id']}] {r['name']}" for r in g["records"])
            cells = (
                str(g["group_id"]),
                reasons,
                str(len(g["records"])),
                names,
            )
            for col_idx, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                if col_idx in (0, 2):
                    item.setTextAlignment(Qt.AlignCenter)
                self.groups_table.setItem(row_idx, col_idx, item)

        if self._groups:
            self._status_label.setText(
                f"Found {len(self._groups)} likely duplicate {self._entity_type} group(s)."
            )
            self.groups_table.selectRow(0)
        else:
            self._status_label.setText(
                f"No likely duplicate {self._entity_type} records found at ≥{self.similarity_spin.value():.0f}%."
            )

    def _on_group_selected(self) -> None:
        sel = self.groups_table.selectedItems()
        if not sel:
            return
        row_idx = sel[0].row()
        if not (0 <= row_idx < len(self._groups)):
            return
        group = self._groups[row_idx]
        keep_id = int(group["suggested_keep_id"])
        others = [r for r in group["records"] if int(r["id"]) != keep_id]
        merge_id = int(others[0]["id"]) if others else None

        self.keep_combo.blockSignals(True)
        self.merge_combo.blockSignals(True)
        ki = self.keep_combo.findData(keep_id)
        if ki >= 0:
            self.keep_combo.setCurrentIndex(ki)
        if merge_id is not None:
            mi = self.merge_combo.findData(merge_id)
            if mi >= 0:
                self.merge_combo.setCurrentIndex(mi)
        self.keep_combo.blockSignals(False)
        self.merge_combo.blockSignals(False)
        self._on_preview(silent=True)

    def _on_swap(self) -> None:
        k_val = self.keep_combo.currentData()
        m_val = self.merge_combo.currentData()
        self.keep_combo.blockSignals(True)
        self.merge_combo.blockSignals(True)
        ki = self.keep_combo.findData(m_val)
        mi = self.merge_combo.findData(k_val)
        if ki >= 0:
            self.keep_combo.setCurrentIndex(ki)
        if mi >= 0:
            self.merge_combo.setCurrentIndex(mi)
        self.keep_combo.blockSignals(False)
        self.merge_combo.blockSignals(False)
        self._invalidate_preview()
        if self.keep_combo.currentData() and self.merge_combo.currentData():
            self._on_preview(silent=True)

    def _invalidate_preview(self) -> None:
        self._current_preview = None
        self.merge_btn.setEnabled(False)
        self.preview_table.setRowCount(0)
        self._tb_label.setText("")
        self._warning_banner.hide()
        self._batch_title.hide()
        self.batch_table.hide()

    # ── Preview & Execute ────────────────────────────────────────────

    def _on_preview(self, *, silent: bool = False) -> None:
        if not self._guard(silent=silent):
            return
        keep_id = self.keep_combo.currentData()
        merge_id = self.merge_combo.currentData()
        if not keep_id or not merge_id:
            if not silent:
                QMessageBox.information(
                    self,
                    "Select Records",
                    "Please choose both a KEEP record and a MERGE record first.",
                )
            return

        try:
            prev = preview_merge(self._entity_type, int(keep_id), int(merge_id))
        except MasterMergeError as exc:
            self._invalidate_preview()
            if not silent:
                QMessageBox.warning(self, "Invalid Selection", str(exc))
            return
        except Exception as exc:
            self._invalidate_preview()
            if not silent:
                QMessageBox.critical(self, "Preview Error", f"Could not preview merge:\n{exc}")
            return

        self._current_preview = prev
        self.merge_btn.setEnabled(True)

        # Warnings
        warnings = list(prev.get("warnings") or [])
        if warnings:
            self._warning_label.setText("\n".join(f"⚠ {w}" for w in warnings))
            self._warning_banner.show()
        else:
            self._warning_banner.hide()

        # Counts table
        rows_data: list[tuple[str, str, bool]] = []
        for key, cnt in prev["counts"].items():
            label = _COUNT_LABELS.get(key, key.replace("_", " ").title())
            rows_data.append((label, str(cnt), cnt > 0))
        ledger_tx = prev.get("ledger_transfer")
        if ledger_tx:
            rows_data.append(
                (
                    "Ledger Opening Balance Transfer (signed Dr+/Cr-)",
                    f"{ledger_tx['merge_opening_balance_signed']:+.2f}",
                    abs(ledger_tx["merge_opening_balance_signed"]) > 0,
                )
            )
        rows_data.append(("TOTAL ROWS TO MOVE / BLEND", str(prev["total_rows_to_move"]), True))

        p = palette()
        self.preview_table.setRowCount(len(rows_data))
        for r_idx, (label, val, highlight) in enumerate(rows_data):
            it_l = QTableWidgetItem(label)
            it_v = QTableWidgetItem(val)
            it_l.setFlags(it_l.flags() & ~Qt.ItemIsEditable)
            it_v.setFlags(it_v.flags() & ~Qt.ItemIsEditable)
            it_v.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            if r_idx == len(rows_data) - 1:
                f = it_l.font()
                f.setBold(True)
                it_l.setFont(f)
                it_v.setFont(f)
            elif highlight:
                it_v.setForeground(QColor(p["accent"]))
            self.preview_table.setItem(r_idx, 0, it_l)
            self.preview_table.setItem(r_idx, 1, it_v)

        self._tb_label.setText(f"TB Diff: {prev['tb_diff_before']:.2f}")

        # Overlapping batches table (items)
        overlaps = prev.get("overlapping_batches") or []
        if overlaps:
            self.batch_table.setRowCount(len(overlaps))
            for r_idx, ov in enumerate(overlaps):
                vals = (
                    str(ov["batch_no"]),
                    f"{ov['keep_qty']:.2f}",
                    f"{ov['merge_qty']:.2f}",
                    f"{ov['combined_qty']:.2f}",
                    f"{ov['blended_net_rate']:.2f}",
                )
                for c_idx, v in enumerate(vals):
                    it = QTableWidgetItem(v)
                    it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                    if c_idx > 0:
                        it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    self.batch_table.setItem(r_idx, c_idx, it)
            self._batch_title.show()
            self.batch_table.show()
        else:
            self._batch_title.hide()
            self.batch_table.hide()

        self._status_label.setText(
            f"Preview ready: merge [{merge_id}] '{prev['merge_record']['name']}' → "
            f"keep [{keep_id}] '{prev['keep_record']['name']}' "
            f"({prev['total_rows_to_move']} row(s))."
        )

    def _on_merge_clicked(self) -> None:
        if not self._guard(silent=False):
            return
        if not self._current_preview:
            self._on_preview(silent=False)
            if not self._current_preview:
                return

        dlg = MasterMergeConfirmDialog(self._current_preview, self)
        if dlg.exec() != QDialog.Accepted:
            return

        reason = dlg.reason()
        et = self._current_preview["entity_type"]
        keep_id = int(self._current_preview["keep_id"])
        merge_id = int(self._current_preview["merge_id"])

        try:
            result = merge_masters(et, keep_id, merge_id, reason=reason)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc))
            return
        except Exception as exc:
            QMessageBox.critical(self, "Merge Aborted", f"Merge did not complete:\n{exc}")
            return

        moved_lines = [
            f"• {_COUNT_LABELS.get(k, k)}: {v}"
            for k, v in result["moved_counts"].items()
            if v
        ]
        if result.get("ob_transferred"):
            moved_lines.append(
                f"• Ledger Opening Balance Folded: {result['ob_transferred']:+.2f}"
            )
        summary_msg = (
            f"Successfully merged {et.upper()} '{result['merge_name']}' (ID {merge_id}) "
            f"into '{result['keep_name']}' (ID {keep_id}).\n\n"
            f"Backup Created & Verified ({result['backup_integrity']}):\n{result['backup_path']}\n\n"
            f"Audit Log ID: #{result['audit_log_id']}\n"
            f"Trial Balance Diff: {result['tb_diff_before']:.2f} → {result['tb_diff_after']:.2f}\n\n"
            "Moved / Blended:\n" + ("\n".join(moved_lines) if moved_lines else "• None (master deactivated)")
        )
        QMessageBox.information(self, "Merge Complete", summary_msg)
        self._status_label.setText(
            f"Merged [{merge_id}] → [{keep_id}] | Backup: {result['backup_path']} | "
            f"TB diff: {result['tb_diff_after']:.2f}"
        )
        self._invalidate_preview()
        self._load_active_records()
        self._on_find_duplicates()

    # ── Theme ────────────────────────────────────────────────────────

    def refresh_theme(self) -> None:
        p = palette()
        is_dark = p["bg"] == "#000000"
        warn_bg = "#3b2508" if is_dark else "#fff3e0"
        warn_border = "#f59e0b" if is_dark else "#d97706"
        warn_fg = "#fde68a" if is_dark else "#78350f"

        self.setStyleSheet(f"background-color: {p['bg']}; color: {p['text']};")
        self._toolbar.setStyleSheet(
            f"QFrame#MergeToolbar {{ background-color: {p['surface']}; "
            f"border-bottom: 1px solid {p['border']}; }}"
        )
        self._pick_card.setStyleSheet(
            f"QFrame#MergePickCard {{ background-color: {p['surface']}; "
            f"border: 1px solid {p['border']}; border-radius: 4px; }}"
        )
        self._warning_banner.setStyleSheet(
            f"QFrame#MergePreviewWarnings {{ background-color: {warn_bg}; "
            f"border: 1px solid {warn_border}; border-radius: 4px; }}"
        )
        self._warning_label.setStyleSheet(
            f"color: {warn_fg}; font-size: {TYPE_FORM_LABEL}px; "
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._footer.setStyleSheet(
            f"QFrame#MergeStatusBar {{ background-color: {p['surface']}; "
            f"border-top: 1px solid {p['border']}; }}"
        )
        self.entity_tabs.setStyleSheet(
            f"QTabBar::tab {{ padding: 6px 18px; margin-right: 4px; "
            f"border: 1px solid {p['border']}; border-radius: 3px; "
            f"background-color: {p['bg']}; color: {p['text']}; "
            f"font-family: {FONT_FAMILY}; font-weight: 600; }}"
            f"QTabBar::tab:selected {{ background-color: {p['accent']}; color: #ffffff; "
            f"border-color: {p['accent']}; }}"
        )
        self._header.setStyleSheet(f"#PageHeader {{ {ui.strip_style()} }}")
        ui.style_combo(self.keep_combo, upper=False)
        ui.style_combo(self.merge_combo, upper=False)
        ui.style_button(self.find_btn, "primary")
        ui.style_button(self.refresh_btn, "secondary")
        ui.style_button(self.swap_btn, "secondary")
        ui.style_button(self.preview_btn, "primary")
        ui.style_button(self.merge_btn, "danger")
        self._sim_label.setStyleSheet(ui.label_style())
        self._groups_title.setStyleSheet(ui.label_style(bold=True, size=TYPE_SECTION_HEADER))
        self._preview_title.setStyleSheet(ui.label_style(bold=True, size=TYPE_SECTION_HEADER))
        self._batch_title.setStyleSheet(ui.label_style(bold=True))
        self._tb_label.setStyleSheet(ui.label_style(size=TYPE_VALUE, bold=True))
        self._status_label.setStyleSheet(ui.label_style(size=TYPE_VALUE))
