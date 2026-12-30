"""Owner-only Today's Edits & Deletes report screen and mandatory delete-reason dialog."""

from __future__ import annotations

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database import auth
from database.audit_log_dao import AuditLogDAO
from ui import components as ui
from ui.input_rules import set_uppercase
from ui.theme import (
    FONT_FAMILY,
    TYPE_FORM_LABEL,
    TYPE_VALUE,
    palette,
)

_MODULES = (
    ("All Modules", "ALL"),
    ("Sales", "SALES"),
    ("Purchase", "PURCHASE"),
    ("Credit Note", "CREDIT_NOTE"),
    ("Debit Note", "DEBIT_NOTE"),
    ("Day End", "DAY_END"),
    ("GST Period", "GST_PERIOD"),
    ("Master Merge", "MASTER_MERGE"),
    ("Stock Batch", "STOCK_BATCH"),
)

_ACTIONS = (
    ("All Actions", "ALL"),
    ("Edit", "EDIT"),
    ("Delete", "DELETE"),
    ("Backdated Save", "BACKDATED_SAVE"),
    ("Backdated Edit", "BACKDATED_EDIT"),
    ("Day End Close", "DAY_END_CLOSE"),
    ("Day End Unlock", "DAY_END_UNLOCK"),
    ("File", "FILE"),
    ("Unfile", "UNFILE"),
    ("Merge", "MERGE"),
    ("Recall", "RECALL"),
    ("Recall Clear", "UNRECALL"),
    ("No-Bill Return", "NO_BILL_RETURN"),
)


class DeleteReasonDialog(QDialog):
    """Confirmation dialog that requires a non-empty deletion reason."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str = "Confirm Delete",
        summary: str = "",
        prompt_text: str = "Reason for deletion (mandatory):",
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        self._summary_label = QLabel(summary)
        self._summary_label.setWordWrap(True)
        self._summary_label.setStyleSheet(ui.label_style(bold=False))
        root.addWidget(self._summary_label)

        self._prompt_label = QLabel(prompt_text)
        self._prompt_label.setStyleSheet(ui.label_style(bold=True))
        root.addWidget(self._prompt_label)

        self.reason_edit = QLineEdit()
        ui.style_edit(self.reason_edit)
        set_uppercase(self.reason_edit, False)
        self.reason_edit.setPlaceholderText("Enter reason for deletion (required)...")
        self.reason_edit.returnPressed.connect(self._on_confirm)
        root.addWidget(self.reason_edit)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        self.cancel_btn = ui.ActionButton("Cancel", "secondary", self)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.confirm_btn = ui.ActionButton("Confirm Delete", "danger", self)
        self.confirm_btn.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.confirm_btn)

        root.addLayout(btn_row)
        self.refresh_theme()
        self.reason_edit.setFocus()

    def _on_confirm(self) -> None:
        if not self.reason_edit.text().strip():
            QMessageBox.warning(
                self,
                "Delete Reason Required",
                "Please enter a non-empty reason before deleting this record.",
            )
            self.reason_edit.setFocus()
            return
        self.accept()

    def reason(self) -> str:
        return self.reason_edit.text().strip()

    def refresh_theme(self) -> None:
        p = palette()
        self.setStyleSheet(f"QDialog {{ background-color: {p['bg']}; color: {p['text']}; }}")
        self._summary_label.setStyleSheet(ui.label_style(bold=False))
        self._prompt_label.setStyleSheet(ui.label_style(bold=True))
        ui.style_edit(self.reason_edit)
        ui.style_button(self.cancel_btn, "secondary")
        ui.style_button(self.confirm_btn, "danger")


class AuditLogReportPage(QWidget):
    """Owner/ADMIN-only report showing bill/voucher edits and deletions."""

    window_title_text = "Today's Edits & Deletes"

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header strip
        self._header = ui.PageHeader(
            "Today's Edits & Deletes",
            "Owner-only immutable audit log",
            self,
        )
        self.refresh_btn = ui.ActionButton("Refresh", "secondary", self)
        self.refresh_btn.clicked.connect(self._on_refresh)
        self._header.add_action(self.refresh_btn)
        root.addWidget(self._header)

        # Filter bar
        self._filter_bar = QFrame(self)
        self._filter_bar.setObjectName("AuditFilterBar")
        fl = QHBoxLayout(self._filter_bar)
        fl.setContentsMargins(12, 6, 12, 6)
        fl.setSpacing(8)

        self._lbl_from = QLabel("From")
        self._lbl_from.setStyleSheet(ui.label_style())
        fl.addWidget(self._lbl_from)

        self.from_date = QDateEdit()
        self.from_date.setCalendarPopup(True)
        self.from_date.setDisplayFormat("yyyy-MM-dd")
        self.from_date.setDate(QDate.currentDate())
        self.from_date.setFixedWidth(130)
        ui.style_date(self.from_date)
        fl.addWidget(self.from_date)

        self._lbl_to = QLabel("To")
        self._lbl_to.setStyleSheet(ui.label_style())
        fl.addWidget(self._lbl_to)

        self.to_date = QDateEdit()
        self.to_date.setCalendarPopup(True)
        self.to_date.setDisplayFormat("yyyy-MM-dd")
        self.to_date.setDate(QDate.currentDate())
        self.to_date.setFixedWidth(130)
        ui.style_date(self.to_date)
        fl.addWidget(self.to_date)

        self.today_btn = ui.ActionButton("Today", "secondary", self)
        self.today_btn.clicked.connect(self._on_today)
        fl.addWidget(self.today_btn)

        self._lbl_module = QLabel("Module")
        self._lbl_module.setStyleSheet(ui.label_style())
        fl.addWidget(self._lbl_module)

        self.module_combo = QComboBox()
        for label, code in _MODULES:
            self.module_combo.addItem(label, code)
        self.module_combo.setMinimumWidth(130)
        ui.style_combo(self.module_combo, upper=False)
        fl.addWidget(self.module_combo)

        self._lbl_action = QLabel("Action")
        self._lbl_action.setStyleSheet(ui.label_style())
        fl.addWidget(self._lbl_action)

        self.action_combo = QComboBox()
        for label, code in _ACTIONS:
            self.action_combo.addItem(label, code)
        self.action_combo.setMinimumWidth(120)
        ui.style_combo(self.action_combo, upper=False)
        fl.addWidget(self.action_combo)

        self._lbl_search = QLabel("Search")
        self._lbl_search.setStyleSheet(ui.label_style())
        fl.addWidget(self._lbl_search)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Doc No / User / Reason")
        self.search_edit.setMinimumWidth(170)
        ui.style_edit(self.search_edit, upper=False)
        fl.addWidget(self.search_edit, 1)

        self.search_btn = ui.ActionButton("Search", "primary", self)
        self.search_btn.clicked.connect(self._on_generate)
        fl.addWidget(self.search_btn)

        self.clear_btn = ui.ActionButton("Clear", "secondary", self)
        self.clear_btn.clicked.connect(self._on_clear)
        fl.addWidget(self.clear_btn)

        root.addWidget(self._filter_bar)

        # Table
        self._columns = [
            "Date & Time",
            "User",
            "Role",
            "Module",
            "Action",
            "Doc No",
            "Doc ID",
            "Old Amount",
            "New Amount",
            "Difference",
            "Reason",
        ]
        self._table = QTableWidget(0, len(self._columns), self)
        self._table.setHorizontalHeaderLabels(self._columns)
        ui.style_data_table(
            self._table,
            stretch_columns=(10,),
            resize_to_contents=(0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
        )
        hv = self._table.horizontalHeader()
        hv.setSectionResizeMode(10, QHeaderView.Stretch)
        root.addWidget(self._table, 1)

        # Footer summary
        self._footer = QFrame(self)
        self._footer.setObjectName("AuditSummaryBar")
        self._footer.setFixedHeight(38)
        sl = QHBoxLayout(self._footer)
        sl.setContentsMargins(14, 0, 14, 0)
        self._summary_label = QLabel("")
        self._summary_label.setStyleSheet(ui.label_style(size=TYPE_VALUE))
        sl.addWidget(self._summary_label)
        sl.addStretch()
        root.addWidget(self._footer)

        # Connect filter signals after initial state is ready
        self.from_date.dateChanged.connect(lambda _d: self._on_generate())
        self.to_date.dateChanged.connect(lambda _d: self._on_generate())
        self.module_combo.currentIndexChanged.connect(lambda _i: self._on_generate())
        self.action_combo.currentIndexChanged.connect(lambda _i: self._on_generate())
        self.search_edit.returnPressed.connect(self._on_generate)

        self.refresh_theme()
        self._refresh(silent=True)

    # ── Permissions ──────────────────────────────────────────────────

    def _guard(self, *, silent: bool = False) -> bool:
        user = getattr(auth.session, "user", None)
        if user is not None and (
            not auth.session.is_admin()
            or not auth.session.has_permission(auth.PERM_SECURITY_AUDIT)
        ):
            self._clear_table()
            if not silent:
                QMessageBox.warning(
                    self,
                    "Permission denied",
                    "Owner (ADMIN) permission required to view Today's Edits & Deletes.",
                )
            return False
        return True

    def refresh_permissions(self) -> None:
        if self._guard(silent=True):
            self._refresh(silent=True)

    # ── Actions ──────────────────────────────────────────────────────

    def _clear_table(self) -> None:
        self._table.setRowCount(0)
        self._summary_label.setText(
            "Events: 0  |  Edits: 0  |  Deletes: 0  |  Old Total: 0.00  |  New Total: 0.00"
        )

    def _on_today(self) -> None:
        today = QDate.currentDate()
        self.from_date.blockSignals(True)
        self.to_date.blockSignals(True)
        self.from_date.setDate(today)
        self.to_date.setDate(today)
        self.from_date.blockSignals(False)
        self.to_date.blockSignals(False)
        self._on_generate()

    def _on_clear(self) -> None:
        self.module_combo.blockSignals(True)
        self.action_combo.blockSignals(True)
        self.module_combo.setCurrentIndex(0)
        self.action_combo.setCurrentIndex(0)
        self.search_edit.clear()
        self.module_combo.blockSignals(False)
        self.action_combo.blockSignals(False)
        self._on_today()

    def _on_refresh(self) -> None:
        self._refresh(silent=False)

    def _on_generate(self) -> None:
        self._refresh(silent=False)

    def _refresh(self, *, silent: bool = False) -> None:
        if not self._guard(silent=silent):
            return
        from_str = self.from_date.date().toString("yyyy-MM-dd")
        to_str = self.to_date.date().toString("yyyy-MM-dd")
        mod_val = self.module_combo.currentData() or "ALL"
        act_val = self.action_combo.currentData() or "ALL"
        search_val = self.search_edit.text().strip()

        try:
            rows = AuditLogDAO.get_audit_logs(
                from_date=from_str,
                to_date=to_str,
                module=mod_val,
                action=act_val,
                search_text=search_val,
            )
        except auth.PermissionDenied as exc:
            self._clear_table()
            if not silent:
                QMessageBox.warning(self, "Permission denied", str(exc))
            return
        except Exception as exc:
            self._clear_table()
            if not silent:
                QMessageBox.critical(self, "Audit Log Error", f"Failed to load audit log:\n{exc}")
            return

        p = palette()
        delete_fg = QColor(p["danger"])
        edit_fg = QColor(p["warning"])

        self._table.setRowCount(len(rows))
        edit_count = 0
        delete_count = 0
        total_old = 0.0
        total_new = 0.0

        for row_idx, r in enumerate(rows):
            act = str(r.get("action") or "").upper()
            mod = str(r.get("module") or "").upper()
            doc_id = int(r.get("doc_id") or 0)
            raw_doc_no = str(r.get("doc_no") or "").strip()
            if raw_doc_no:
                doc_no_disp = raw_doc_no
            elif mod == "SALES":
                doc_no_disp = f"WALKIN (#{doc_id})"
            else:
                doc_no_disp = f"#{doc_id}"

            old_amt = float(r.get("old_amount") or 0.0)
            new_amt = float(r.get("new_amount") or 0.0)
            diff_amt = new_amt - old_amt

            if act == "EDIT":
                edit_count += 1
            elif act == "DELETE":
                delete_count += 1
            total_old += old_amt
            total_new += new_amt

            values = [
                str(r.get("event_time") or ""),
                str(r.get("user_name") or "") or "(system)",
                str(r.get("user_role") or "") or "-",
                mod,
                act,
                doc_no_disp,
                str(doc_id),
                f"{old_amt:,.2f}",
                f"{new_amt:,.2f}",
                f"{diff_amt:+,.2f}",
                str(r.get("reason") or ""),
            ]
            for col_idx, text in enumerate(values):
                item = QTableWidgetItem(text)
                if col_idx in (6, 7, 8, 9):
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                elif col_idx in (3, 4):
                    item.setTextAlignment(Qt.AlignCenter)
                if col_idx == 4:
                    item.setForeground(delete_fg if act in ("DELETE", "UNFILE") else edit_fg)
                self._table.setItem(row_idx, col_idx, item)

        self._summary_label.setText(
            f"Events: {len(rows)}  |  Edits: {edit_count}  |  Deletes: {delete_count}"
            f"  |  Old Total: {total_old:,.2f}  |  New Total: {total_new:,.2f}"
        )

    def refresh_theme(self) -> None:
        p = palette()
        self.setStyleSheet(f"background-color: {p['bg']}; color: {p['text']}; font-family: {FONT_FAMILY};")
        self._header.setStyleSheet(f"#PageHeader {{ {ui.strip_style()} }}")
        self._filter_bar.setStyleSheet(f"#AuditFilterBar {{ {ui.strip_style()} }}")
        self._footer.setStyleSheet(
            f"#AuditSummaryBar {{ background-color: {p['surface']}; border-top: 1px solid {p['border']}; }}"
        )
        for lbl in (self._lbl_from, self._lbl_to, self._lbl_module, self._lbl_action, self._lbl_search):
            lbl.setStyleSheet(ui.label_style(size=TYPE_FORM_LABEL))
        self._summary_label.setStyleSheet(ui.label_style(size=TYPE_VALUE))
        ui.style_date(self.from_date)
        ui.style_date(self.to_date)
        ui.style_combo(self.module_combo, upper=False)
        ui.style_combo(self.action_combo, upper=False)
        ui.style_edit(self.search_edit, upper=False)
        ui.style_data_table(
            self._table,
            stretch_columns=(10,),
            resize_to_contents=(0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
        )
