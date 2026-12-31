from __future__ import annotations

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDateEdit,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database import auth, document_printing
from database.date_lock import DateLockError
from database.day_end_dao import DayEndDAO, DayEndError
from ui.theme import date_subcontrols, palette

_p = palette()
_DARK_BG = _p["bg"]
_SURFACE = _p["surface"]
_BORDER = _p["border"]
_ACCENT = _p["accent"]
_ACCENT_HOVER = _p["accent_hover"]
_TEXT = _p["text"]
_TEXT_DIM = _p["text_dim"]

_BTN_PRIMARY = (
    f"QPushButton {{ background-color: {_ACCENT}; color: white;"
    f"  border: none; border-radius: 2px; padding: 7px 18px;"
    f"  font-weight: bold; font-size: 15px; font-family: 'Segoe UI'; }}"
    f"QPushButton:hover {{ background-color: {_ACCENT_HOVER}; }}"
)

_BTN_SECONDARY = (
    f"QPushButton {{ background-color: {_BORDER}; color: {_TEXT};"
    f"  border: none; border-radius: 2px; padding: 7px 18px;"
    f"  font-size: 15px; font-family: 'Segoe UI'; }}"
    f"QPushButton:hover {{ background-color: #7d93a8; }}"
)

_DATE_STYLE = (
    f"QDateEdit {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: 4px 6px; font-size: 15px; font-family: 'Segoe UI';"
    f"}}"
    # Shared calendar chevron (ui.theme.date_subcontrols) — replaces the
    # bare `border: none` drop-down that left no visible button or arrow.
    + date_subcontrols(_p, width=24)
)

_LABEL_STYLE = (
    f"color: {_TEXT}; font-size: 15px; background: transparent;"
    f"font-family: 'Segoe UI';"
)

_SECTION_ORDER = [
    ("Sales", "sales"),
    ("Purchases", "purchases"),
    ("Returns", "returns"),
    ("Receipts", "receipts"),
    ("Payments", "payments"),
    ("Cash", "cash"),
    ("Bank", "bank"),
    ("Stock Impact", "stock"),
    ("Overall Summary", "overall"),
    ("Reconciliation", "reconciliation"),
]


def _format_value(value) -> str:
    if isinstance(value, float):
        return f"{value:,.2f}"
    return str(value)


class _UnlockDayEndDialog(QDialog):
    """Admin-only confirmation dialog requiring a non-empty unlock reason."""

    def __init__(self, day: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"Unlock Day End — {day}")
        self.setModal(True)
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        info = QLabel(
            f"Unlocking Day End for <b>{day}</b> will allow new bills, edits, "
            "and deletions on that date again until re-closed.\n"
            "This action will be recorded in the immutable audit log."
        )
        info.setWordWrap(True)
        info.setStyleSheet(_LABEL_STYLE)
        layout.addWidget(info)

        prompt = QLabel("Reason for unlocking (mandatory):")
        prompt.setStyleSheet(_LABEL_STYLE + " font-weight: bold;")
        layout.addWidget(prompt)

        self.reason_edit = QLineEdit()
        self.reason_edit.setPlaceholderText("Enter mandatory reason to unlock...")
        self.reason_edit.setStyleSheet(
            f"QLineEdit {{ background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  padding: 5px 8px; font-size: 14px; font-family: 'Segoe UI'; }}"
        )
        self.reason_edit.returnPressed.connect(self._on_confirm)
        layout.addWidget(self.reason_edit)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(_BTN_SECONDARY)
        cancel_btn.clicked.connect(self.reject)
        btns.addWidget(cancel_btn)

        confirm_btn = QPushButton("Unlock Day")
        confirm_btn.setStyleSheet(_BTN_PRIMARY)
        confirm_btn.clicked.connect(self._on_confirm)
        btns.addWidget(confirm_btn)
        layout.addLayout(btns)
        self.reason_edit.setFocus()

    def _on_confirm(self):
        if not self.reason_edit.text().strip():
            QMessageBox.warning(
                self,
                "Reason Required",
                "A non-empty reason is mandatory to unlock a closed Day End date.",
            )
            self.reason_edit.setFocus()
            return
        self.accept()

    def reason(self) -> str:
        return self.reason_edit.text().strip()


class DayEndPage(QWidget):
    """Day End report page (Sales → Day End) — read-only.

    Daily operational summary of the selected business date. This
    implementation performs NO end-of-day closing: it does not post
    accounting entries, lock the date, change stock, or alter ledger
    balances. Printing produces a "Day End" PDF and is also read-only.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(f"background-color: {_DARK_BG};")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Header ───────────────────────────────────────────────
        header = QWidget()
        header.setFixedHeight(52)
        header.setStyleSheet(
            f"background-color: {_SURFACE}; border-bottom: 1px solid {_BORDER};"
        )
        hl = QHBoxLayout(header)
        hl.setContentsMargins(16, 0, 16, 0)

        title = QLabel("Day End")
        title.setStyleSheet(
            f"color: {_TEXT}; font-size: 22px; font-weight: bold;"
            f"background: transparent; font-family: 'Segoe UI';"
        )
        hl.addWidget(title)
        hl.addStretch()

        hint = QLabel(
            "Read-only daily summary — no closing entries, no date locking"
        )
        hint.setStyleSheet(
            f"color: {_TEXT_DIM}; font-size: 13px; background: transparent;"
            f"font-family: 'Segoe UI'; margin-right: 10px;"
        )
        hl.addWidget(hint)

        print_btn = QPushButton("Print / PDF")
        print_btn.setStyleSheet(_BTN_SECONDARY)
        print_btn.clicked.connect(self._print)
        hl.addWidget(print_btn)

        refresh_btn = QPushButton("Generate / Refresh")
        refresh_btn.setStyleSheet(_BTN_PRIMARY)
        refresh_btn.clicked.connect(self._refresh)
        hl.addWidget(refresh_btn)
        root.addWidget(header)

        # ── Controls ─────────────────────────────────────────────
        controls = QWidget()
        controls.setStyleSheet(
            f"background-color: {_SURFACE}; border-bottom: 1px solid {_BORDER};"
        )
        cl = QHBoxLayout(controls)
        cl.setContentsMargins(16, 8, 16, 8)
        cl.setSpacing(8)

        date_lbl = QLabel("Business Date")
        date_lbl.setStyleSheet(_LABEL_STYLE)
        cl.addWidget(date_lbl)

        self._date = QDateEdit()
        self._date.setCalendarPopup(True)
        self._date.setDisplayFormat("yyyy-MM-dd")
        self._date.setFixedWidth(120)
        self._date.setStyleSheet(_DATE_STYLE)
        self._date.setDate(QDate.fromString(DayEndDAO.default_date(), "yyyy-MM-dd"))
        self._date.dateChanged.connect(self._refresh)
        cl.addWidget(self._date)

        generate_btn = QPushButton("Generate")
        generate_btn.setStyleSheet(_BTN_PRIMARY)
        generate_btn.clicked.connect(self._refresh)
        cl.addWidget(generate_btn)

        self._status_badge = QLabel("OPEN")
        self._status_badge.setStyleSheet(
            f"color: {_TEXT}; font-size: 13px; font-weight: bold;"
            f"background: transparent; font-family: 'Segoe UI'; padding: 2px 8px;"
        )
        cl.addWidget(self._status_badge)
        cl.addStretch()

        self._close_day_btn = QPushButton("Close Day")
        self._close_day_btn.setStyleSheet(_BTN_SECONDARY)
        self._close_day_btn.clicked.connect(self._on_close_day)
        cl.addWidget(self._close_day_btn)

        self._unlock_day_btn = QPushButton("Unlock Day")
        self._unlock_day_btn.setStyleSheet(_BTN_PRIMARY)
        self._unlock_day_btn.clicked.connect(self._on_unlock_day)
        cl.addWidget(self._unlock_day_btn)

        root.addWidget(controls)

        # ── Table ────────────────────────────────────────────────
        self._table = QTableWidget(0, 3)
        self._table.setHorizontalHeaderLabels(["Section", "Metric", "Value"])
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(True)

        hv = self._table.horizontalHeader()
        hv.setStretchLastSection(True)
        hv.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(1, QHeaderView.Stretch)
        hv.setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: none; border-bottom: 2px solid {_ACCENT};"
            f"  padding: 3px 6px; font-weight: bold; font-size: 15px;"
            f"  font-family: 'Segoe UI';"
            f"}}"
        )
        self._table.setStyleSheet(
            f"QTableWidget {{"
            f"  background-color: {_DARK_BG}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; gridline-color: {_BORDER};"
            f"  font-size: 15px; font-family: 'Segoe UI';"
            f"  selection-background-color: {_ACCENT}; selection-color: white;"
            f"}}"
            f"QTableWidget::item {{ padding: 2px 5px; }}"
        )
        root.addWidget(self._table, 1)

        # ── Summary bar ──────────────────────────────────────────
        summary = QWidget()
        summary.setMinimumHeight(40)
        summary.setStyleSheet(
            f"background-color: {_SURFACE}; border-top: 1px solid {_BORDER};"
        )
        sl = QHBoxLayout(summary)
        sl.setContentsMargins(16, 6, 16, 6)
        sl.setSpacing(20)

        self._summary = QLabel("")
        self._summary.setWordWrap(True)
        self._summary.setMinimumWidth(0)
        self._summary.setStyleSheet(
            f"color: {_TEXT}; font-size: 13px; font-weight: bold;"
            f"background: transparent; font-family: 'Segoe UI';"
        )
        sl.addWidget(self._summary, 1)
        root.addWidget(summary)

        self._refresh()

    # ------------------------------------------------------------------
    def _day(self) -> str:
        return self._date.date().toString("yyyy-MM-dd")

    def _report(self) -> dict:
        return DayEndDAO.get_day_end_report(self._day())

    def _refresh(self):
        try:
            report = self._report()
        except DayEndError as exc:
            QMessageBox.warning(self, "Day End", str(exc))
            return

        rows: list[tuple[str, str, str]] = []
        for section_label, key in _SECTION_ORDER:
            data = report[key]
            for metric, value in data.items():
                rows.append(
                    (
                        section_label,
                        metric.replace("_", " ").title(),
                        _format_value(value),
                    )
                )

        self._table.setRowCount(len(rows))
        for index, (section, metric, value) in enumerate(rows):
            self._table.setItem(index, 0, QTableWidgetItem(section))
            self._table.setItem(index, 1, QTableWidgetItem(metric))
            value_item = QTableWidgetItem(value)
            value_item.setTextAlignment(
                Qt.AlignRight | Qt.AlignVCenter
            )
            self._table.setItem(index, 2, value_item)

        overall = report["overall"]
        empty = all(
            value == 0
            for key in ("sales", "purchases", "returns", "receipts", "payments")
            for value in report[key].values()
        )
        text = (
            "Read-only summary.  ·  "
            f"Business Date: {report['date']}  ·  "
            f"Sales: {overall['sales']:,.2f}  ·  "
            f"Purchases: {overall['purchases']:,.2f}  ·  "
            f"Receipts: {overall['customer_receipts']:,.2f}  ·  "
            f"Payments: {overall['supplier_payments']:,.2f}  ·  "
            f"Cash Movement: {overall['cash_movement']:,.2f}  ·  "
            f"Bank Movement: {overall['bank_movement']:,.2f}"
        )
        if empty:
            text += "  ·  No transactions found for the selected date."
        self._summary.setText(text)
        self._update_lock_controls(report["date"])

    def _update_lock_controls(self, day: str | None = None) -> None:
        target_day = day or self._day()
        try:
            status = DayEndDAO.get_closing_status(target_day)
        except Exception:
            status = None
        is_closed = bool(status and status.get("is_closed"))
        is_admin = auth.session.is_admin()

        if is_closed:
            who = (status.get("closed_by") or "user").strip()
            when = (status.get("closed_at") or "").strip()
            label = f"CLOSED ({who}{' @ ' + when if when else ''})"
            self._status_badge.setText(label)
            self._status_badge.setStyleSheet(
                "color: #ffffff; background-color: #b91c1c; font-size: 12px;"
                "font-weight: bold; border-radius: 3px; padding: 3px 8px;"
                "font-family: 'Segoe UI';"
            )
        else:
            self._status_badge.setText("OPEN")
            self._status_badge.setStyleSheet(
                "color: #ffffff; background-color: #15803d; font-size: 12px;"
                "font-weight: bold; border-radius: 3px; padding: 3px 8px;"
                "font-family: 'Segoe UI';"
            )

        self._close_day_btn.setEnabled(not is_closed)
        self._unlock_day_btn.setVisible(is_closed and is_admin)
        self._unlock_day_btn.setEnabled(is_closed and is_admin)
        if is_closed and not is_admin:
            self._unlock_day_btn.setToolTip("Owner (ADMIN) permission required to unlock.")
        else:
            self._unlock_day_btn.setToolTip("")

    def refresh_permissions(self) -> None:
        self._update_lock_controls()

    def _on_close_day(self) -> None:
        day = self._day()
        if DayEndDAO.is_date_closed(day):
            QMessageBox.information(self, "Day End", f"Day End for {day} is already closed.")
            self._update_lock_controls(day)
            return
        answer = QMessageBox.question(
            self,
            "Close Day End",
            f"Close Day End for {day}?\n\n"
            "Once closed, no new bills, edits, or deletions will be allowed on "
            f"{day} until an Admin unlocks it with a mandatory reason.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            DayEndDAO.close_day(day, actor=auth.session.user)
        except (DateLockError, auth.PermissionDenied, Exception) as exc:
            QMessageBox.warning(self, "Day End", str(exc))
            return
        self._update_lock_controls(day)
        QMessageBox.information(self, "Day End Closed", f"Day End for {day} is now CLOSED.")

    def _on_unlock_day(self) -> None:
        day = self._day()
        if not auth.session.is_admin():
            QMessageBox.warning(
                self,
                "Permission denied",
                "Owner (ADMIN) permission required to unlock a closed Day End date.",
            )
            return
        if not DayEndDAO.is_date_closed(day):
            QMessageBox.information(self, "Day End", f"Day End for {day} is not closed.")
            self._update_lock_controls(day)
            return
        dlg = _UnlockDayEndDialog(day, self)
        if dlg.exec() != QDialog.Accepted:
            return
        reason = dlg.reason()
        try:
            DayEndDAO.unlock_day(day, reason=reason, actor=auth.session.user)
        except (DateLockError, auth.PermissionDenied, Exception) as exc:
            QMessageBox.warning(self, "Unlock Failed", str(exc))
            return
        self._update_lock_controls(day)
        QMessageBox.information(
            self,
            "Day End Unlocked",
            f"Day End for {day} has been unlocked and logged in the audit log.",
        )

    def _print(self):
        try:
            report = self._report()
        except DayEndError as exc:
            QMessageBox.warning(self, "Day End", str(exc))
            return

        path, _ = QFileDialog.getSaveFileName(
            self, "Save Day End PDF",
            f"day_end_{report['date']}.pdf", "PDF (*.pdf)",
        )
        if not path:
            return

        items: list[dict] = []
        for section_label, key in _SECTION_ORDER:
            for metric, value in report[key].items():
                items.append({
                    "item_name": (
                        f"{section_label} | "
                        f"{metric.replace('_', ' ').title()} | "
                        f"{_format_value(value)}"
                    )
                })

        record = {
            "voucher_no": report["date"],
            "voucher_date": report["date"],
        }
        try:
            output = document_printing.generate_document(
                "Day End", record, items, path
            )
        except document_printing.DocumentPrintError as exc:
            QMessageBox.warning(self, "Day End", str(exc))
            return
        QMessageBox.information(
            self, "PDF Saved", f"Day End saved to:\n{output}"
        )
