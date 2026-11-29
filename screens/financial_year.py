from __future__ import annotations

from PySide6.QtWidgets import QDateEdit, QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget
from PySide6.QtCore import QDate

from database import auth, financial_year
from ui import components as ui
from ui.fy_view import subscribe_active_fy


class _NewFinancialYearDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent); self.setWindowTitle("New Financial Year")
        form = QFormLayout(self)
        self.name = QLabel("Enter dates to name the year")
        self.start = QDateEdit(QDate(2027, 4, 1)); self.start.setCalendarPopup(True)
        self.end = QDateEdit(QDate(2028, 3, 31)); self.end.setCalendarPopup(True)
        form.addRow("Year", self.name); form.addRow("Start Date", self.start); form.addRow("End Date", self.end)
        buttons = QHBoxLayout()
        create = ui.ActionButton("Create", "primary"); create.clicked.connect(self.accept)
        cancel = ui.ActionButton("Cancel", "secondary"); cancel.clicked.connect(self.reject)
        buttons.addWidget(create); buttons.addWidget(cancel); form.addRow(buttons)

    def values(self):
        start = self.start.date().toString("yyyy-MM-dd"); end = self.end.date().toString("yyyy-MM-dd")
        return f"{start[:4]}-{end[:4]}", start, end


class FinancialYearPage(QWidget):
    """Financial-year viewer; creation and switching are ADMIN-only."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._table = QTableWidget(0, 5); self._table.setHorizontalHeaderLabels(["Financial Year", "Start Date", "End Date", "Active", "Closed"])
        self._new = ui.ActionButton("New Financial Year", "primary"); self._new.clicked.connect(self._create)
        self._activate = ui.ActionButton("Set Active", "secondary"); self._activate.clicked.connect(self._activate_selected)
        self._close_fy = ui.ActionButton("Close Financial Year", "secondary"); self._close_fy.clicked.connect(self._close_selected)
        self._reopen_fy = ui.ActionButton("Reverse Closing", "secondary"); self._reopen_fy.clicked.connect(self._reopen_selected)
        refresh = ui.ActionButton("Refresh", "secondary"); refresh.clicked.connect(self._refresh)
        actions = ui.FilterBar()
        actions.add_widget(self._new); actions.add_widget(self._activate); actions.add_widget(self._close_fy); actions.add_widget(self._reopen_fy); actions.add_widget(refresh); actions.add_stretch()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0); layout.setSpacing(0)
        layout.addWidget(ui.PageHeader("Master / Financial Year"))
        layout.addWidget(actions)
        ui.style_data_table(self._table, stretch_columns=(0,))
        layout.addWidget(self._table, 1)
        self._refresh()
        subscribe_active_fy(self, lambda _fy: self._refresh())

    def _is_admin(self):
        if auth.session.has_permission(auth.PERM_FINANCIAL_YEAR_MANAGEMENT): return True
        QMessageBox.warning(self, "Permission denied", "Only ADMIN can manage financial years."); return False

    def _refresh(self):
        rows = financial_year.get_financial_years()
        closing_map = financial_year.get_closing_entries_by_fy()
        self._table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            closing = closing_map.get(row["id"])
            closed_text = (
                f"Yes ({closing['voucher_no']})"
                if closing
                else "No"
            )
            for column, value in enumerate((row["name"], row["start_date"], row["end_date"], "Yes" if row["is_active"] else "No", closed_text)):
                self._table.setItem(index, column, QTableWidgetItem(str(value)))
            self._table.item(index, 0).setData(32, row["id"])

    def _selected_id(self):
        rows = self._table.selectionModel().selectedRows(); return rows[0].data(32) if rows else None

    def _create(self):
        if not self._is_admin(): return
        dialog = _NewFinancialYearDialog(self)
        if dialog.exec() != QDialog.Accepted: return
        name, start, end = dialog.values()
        if QMessageBox.question(self, "Confirm", f"Create financial year {name}?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes: return
        try: financial_year.create_financial_year(name, start, end, actor=auth.session.user); self._refresh()
        except (financial_year.FinancialYearError, auth.AuthenticationError) as exc: QMessageBox.warning(self, "Financial Year", str(exc))

    def _activate_selected(self):
        if not self._is_admin(): return
        year_id = self._selected_id()
        if year_id is None: return
        if QMessageBox.question(self, "Confirm", "Switch the active financial year?", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes: return
        try: financial_year.set_active_financial_year(year_id, actor=auth.session.user); self._refresh()
        except (financial_year.FinancialYearError, auth.AuthenticationError) as exc: QMessageBox.warning(self, "Financial Year", str(exc))

    def _close_selected(self):
        if not self._is_admin(): return
        year_id = self._selected_id()
        if year_id is None:
            QMessageBox.information(self, "Close Financial Year", "Please select a financial year to close.")
            return
        fy = financial_year.get_financial_year_by_id(year_id)
        if fy is None:
            return
        if QMessageBox.question(
            self,
            "Close Financial Year",
            f"Close Financial Year {fy['name']}?\n\n"
            f"This posts a reversible Year-End Closing Journal dated {fy['end_date']} "
            f"transferring Net Profit/Loss to Equity / Retained Earnings.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            res = financial_year.close_financial_year(year_id, actor=auth.session.user)
            self._refresh()
            QMessageBox.information(
                self,
                "Financial Year Closed",
                f"Financial Year {fy['name']} closed cleanly.\n"
                f"Closing Journal: {res['voucher_no']}\n"
                f"Transferred to {res['equity_ledger_name']}: {res['net_profit']:.2f}",
            )
        except (financial_year.FinancialYearError, auth.AuthenticationError, Exception) as exc:
            QMessageBox.warning(self, "Close Financial Year", str(exc))

    def _reopen_selected(self):
        if not self._is_admin(): return
        year_id = self._selected_id()
        if year_id is None:
            return
        fy = financial_year.get_financial_year_by_id(year_id)
        if fy is None:
            return
        if QMessageBox.question(
            self,
            "Reverse Closing Entry",
            f"Reverse the closing journal entry for Financial Year {fy['name']}?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            financial_year.reopen_financial_year(year_id, actor=auth.session.user)
            self._refresh()
            QMessageBox.information(
                self,
                "Closing Reversed",
                f"Closing journal entry for FY {fy['name']} was reversed cleanly.",
            )
        except (financial_year.FinancialYearError, auth.AuthenticationError, Exception) as exc:
            QMessageBox.warning(self, "Reverse Closing Entry", str(exc))
