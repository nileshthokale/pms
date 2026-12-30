"""Medicine Recall Report & Batch Recall Management screen."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database import auth
from database.recall_report_dao import RecallReportDAO
from ui import components as ui
from ui.input_rules import set_uppercase
from ui.theme import FONT_FAMILY, TYPE_FORM_LABEL, TYPE_VALUE, palette, theme_manager


class RecallReasonDialog(QDialog):
    """Modal dialog requiring a non-empty reason to mark or clear a batch recall."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str,
        summary: str,
        prompt_text: str,
        confirm_label: str,
        confirm_variant: str = "danger",
        placeholder: str = "Enter reason (required)...",
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(480)
        self._confirm_variant = confirm_variant

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        self._summary_label = QLabel(summary)
        self._summary_label.setWordWrap(True)
        root.addWidget(self._summary_label)

        self._prompt_label = QLabel(prompt_text)
        root.addWidget(self._prompt_label)

        self.reason_edit = QLineEdit()
        set_uppercase(self.reason_edit, False)
        self.reason_edit.setPlaceholderText(placeholder)
        self.reason_edit.returnPressed.connect(self._on_confirm)
        root.addWidget(self.reason_edit)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        self.cancel_btn = ui.ActionButton("Cancel", "secondary", self)
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.confirm_btn = ui.ActionButton(confirm_label, confirm_variant, self)
        self.confirm_btn.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.confirm_btn)

        root.addLayout(btn_row)
        self.refresh_theme()
        self.reason_edit.setFocus()

    def _on_confirm(self) -> None:
        if not self.reason_edit.text().strip():
            QMessageBox.warning(
                self,
                "Reason Required",
                "Please enter a non-empty reason before continuing.",
            )
            self.reason_edit.setFocus()
            return
        self.accept()

    def reason(self) -> str:
        return self.reason_edit.text().strip()

    def refresh_theme(self, _mode: str | None = None) -> None:
        p = palette()
        self.setStyleSheet(f"QDialog {{ background-color: {p['bg']}; color: {p['text']}; }}")
        self._summary_label.setStyleSheet(ui.label_style(bold=False))
        self._prompt_label.setStyleSheet(ui.label_style(bold=True))
        ui.style_edit(self.reason_edit, upper=False)
        ui.style_button(self.cancel_btn, "secondary")
        ui.style_button(self.confirm_btn, self._confirm_variant)


class RecallReportPage(QWidget):
    """Report screen to trace batch purchase sources, sold patient bills, and recall status."""

    window_title_text = "Medicine Recall Report"

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._current_report: dict[str, Any] | None = None
        self._items_cache: list[dict[str, Any]] = []
        self._batches_cache: list[dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header
        self._header = ui.PageHeader(
            "Medicine Recall Report",
            "Batch source & patient traceability",
            self,
        )
        self.refresh_btn = ui.ActionButton("Refresh", "secondary", self)
        self.refresh_btn.clicked.connect(self._on_refresh)
        self._header.add_action(self.refresh_btn)

        self.mark_recall_btn = ui.ActionButton("Mark Batch Recalled", "danger", self)
        self.mark_recall_btn.clicked.connect(self._on_mark_recalled)
        self._header.add_action(self.mark_recall_btn)

        self.clear_recall_btn = ui.ActionButton("Clear Recall", "secondary", self)
        self.clear_recall_btn.clicked.connect(self._on_clear_recall)
        self._header.add_action(self.clear_recall_btn)

        self.export_excel_btn = ui.ActionButton("Export Excel", "primary", self)
        self.export_excel_btn.clicked.connect(self._on_export_excel)
        self._header.add_action(self.export_excel_btn)

        self.export_csv_btn = ui.ActionButton("Export CSV", "secondary", self)
        self.export_csv_btn.clicked.connect(self._on_export_csv)
        self._header.add_action(self.export_csv_btn)

        root.addWidget(self._header)

        # Filter bar
        self._filter_bar = QFrame(self)
        self._filter_bar.setObjectName("RecallFilterBar")
        fl = QHBoxLayout(self._filter_bar)
        fl.setContentsMargins(12, 8, 12, 8)
        fl.setSpacing(10)

        self._lbl_item = QLabel("Item:")
        fl.addWidget(self._lbl_item)

        self.item_combo = QComboBox()
        self.item_combo.setEditable(True)
        self.item_combo.setInsertPolicy(QComboBox.NoInsert)
        self.item_combo.setMinimumWidth(280)
        self.item_combo.completer().setCompletionMode(QCompleter.PopupCompletion)
        self.item_combo.completer().setFilterMode(Qt.MatchContains)
        self.item_combo.completer().setCaseSensitivity(Qt.CaseInsensitive)
        self.item_combo.currentIndexChanged.connect(self._on_item_changed)
        ui.style_combo(self.item_combo, upper=False)
        fl.addWidget(self.item_combo, 2)

        self._lbl_batch = QLabel("Batch:")
        fl.addWidget(self._lbl_batch)

        self.batch_combo = QComboBox()
        self.batch_combo.setMinimumWidth(340)
        self.batch_combo.currentIndexChanged.connect(self._on_batch_changed)
        ui.style_combo(self.batch_combo, upper=False)
        fl.addWidget(self.batch_combo, 3)

        self.load_btn = ui.ActionButton("Load Report", "primary", self)
        self.load_btn.clicked.connect(self.load_selected_report)
        fl.addWidget(self.load_btn)

        root.addWidget(self._filter_bar)

        # Batch Summary Card
        self._summary_card = QFrame(self)
        self._summary_card.setObjectName("RecallSummaryCard")
        card_layout = QVBoxLayout(self._summary_card)
        card_layout.setContentsMargins(14, 10, 14, 10)
        card_layout.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        self._status_badge = QLabel("SELECT BATCH")
        self._status_badge.setAlignment(Qt.AlignCenter)
        self._status_badge.setMinimumWidth(110)
        top_row.addWidget(self._status_badge)

        self._title_label = QLabel("Select an item and batch to view recall traceability.")
        self._title_label.setWordWrap(True)
        top_row.addWidget(self._title_label, 1)
        card_layout.addLayout(top_row)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        self._summary_values: dict[str, QLabel] = {}
        self._summary_field_labels: list[QLabel] = []
        fields = [
            ("company", "Company:", 0, 0),
            ("expiry", "Expiry:", 0, 2),
            ("mrp", "MRP:", 0, 4),
            ("stock", "Current Stock:", 1, 0),
            ("purchased", "Total Purchased:", 1, 2),
            ("sold", "Total Sold:", 1, 4),
            ("bills", "Bills Affected:", 2, 0),
            ("patients", "Unique Patients:", 2, 2),
            ("sales_amt", "Sales Amount:", 2, 4),
        ]
        for key, label_text, r, c in fields:
            lbl = QLabel(label_text)
            val = QLabel("-")
            val.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(lbl, r, c)
            grid.addWidget(val, r, c + 1)
            self._summary_field_labels.append(lbl)
            self._summary_values[key] = val
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setColumnStretch(5, 1)
        card_layout.addLayout(grid)

        self._recall_info_label = QLabel("")
        self._recall_info_label.setWordWrap(True)
        self._recall_info_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._recall_info_label.hide()
        card_layout.addWidget(self._recall_info_label)

        root.addWidget(self._summary_card)

        # Tables splitter: Purchase Source(s) + Sales / Patient Bills
        self._splitter = QSplitter(Qt.Vertical, self)
        self._splitter.setChildrenCollapsible(False)

        # Purchase table section
        pur_wrap = QWidget(self._splitter)
        pur_layout = QVBoxLayout(pur_wrap)
        pur_layout.setContentsMargins(10, 6, 10, 4)
        pur_layout.setSpacing(4)
        self._pur_heading = QLabel("Purchase Source(s)")
        pur_layout.addWidget(self._pur_heading)

        self._pur_columns = [
            "Supplier",
            "Invoice No",
            "Voucher No",
            "Invoice Date",
            "Pay Qty",
            "Free Qty",
            "Loose Qty",
            "Rate",
            "Net Rate",
            "Amount",
        ]
        self.purchase_table = QTableWidget(0, len(self._pur_columns), pur_wrap)
        self.purchase_table.setHorizontalHeaderLabels(self._pur_columns)
        ui.style_data_table(
            self.purchase_table,
            stretch_columns=(0,),
            resize_to_contents=(1, 2, 3, 4, 5, 6, 7, 8, 9),
        )
        self.purchase_table.horizontalHeader().setStretchLastSection(False)
        self.purchase_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        pur_layout.addWidget(self.purchase_table, 1)

        # Sales table section
        sale_wrap = QWidget(self._splitter)
        sale_layout = QVBoxLayout(sale_wrap)
        sale_layout.setContentsMargins(10, 4, 10, 6)
        sale_layout.setSpacing(4)
        self._sale_heading = QLabel("Sales / Patient Bills")
        sale_layout.addWidget(self._sale_heading)

        self._sale_columns = [
            "Date",
            "Time",
            "Bill No",
            "Patient Name",
            "Customer Name",
            "Phone / Mobile",
            "Doctor",
            "Qty Sold",
            "Unit / Pack",
            "Amount",
        ]
        self.sales_table = QTableWidget(0, len(self._sale_columns), sale_wrap)
        self.sales_table.setHorizontalHeaderLabels(self._sale_columns)
        ui.style_data_table(
            self.sales_table,
            stretch_columns=(3, 4),
            resize_to_contents=(0, 1, 2, 5, 6, 7, 8, 9),
        )
        self.sales_table.horizontalHeader().setStretchLastSection(False)
        self.sales_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        sale_layout.addWidget(self.sales_table, 1)

        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 2)
        root.addWidget(self._splitter, 1)

        # Footer status bar
        self._footer = QFrame(self)
        self._footer.setObjectName("RecallFooterBar")
        self._footer.setFixedHeight(34)
        foot_layout = QHBoxLayout(self._footer)
        foot_layout.setContentsMargins(12, 0, 12, 0)
        self._footer_label = QLabel("Ready")
        foot_layout.addWidget(self._footer_label, 1)
        root.addWidget(self._footer)

        theme_manager.on_changed(self.refresh_theme)
        self.refresh_theme()
        self.refresh_permissions()
        self.reload_items()

    def refresh_permissions(self) -> None:
        user = getattr(auth.session, "user", None)
        if user is None:
            can_mark = True
            can_clear = True
        else:
            is_active = bool(user.get("is_active"))
            is_admin = is_active and user.get("role") == auth.ROLE_ADMIN
            can_mark = is_admin or (
                is_active
                and (
                    auth.has_permission(user, auth.PERM_REPORTS)
                    or auth.has_permission(user, auth.PERM_STOCK_ADJUSTMENT)
                )
            )
            can_clear = is_admin

        self.mark_recall_btn.setVisible(can_mark)
        self.clear_recall_btn.setVisible(can_clear)
        self._update_action_buttons_state()

    def _update_action_buttons_state(self) -> None:
        has_report = self._current_report is not None
        is_recalled = bool(
            has_report and self._current_report.get("batch", {}).get("is_recalled")
        )
        self.mark_recall_btn.setEnabled(has_report and not is_recalled)
        self.clear_recall_btn.setEnabled(has_report and is_recalled)
        self.export_excel_btn.setEnabled(has_report)
        self.export_csv_btn.setEnabled(has_report)

    def reload_items(self, keep_item_id: int | None = None, keep_batch_id: int | None = None) -> None:
        try:
            self._items_cache = RecallReportDAO.list_items_with_batches()
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to load items:\n{exc}")
            self._items_cache = []

        self.item_combo.blockSignals(True)
        self.item_combo.clear()
        self.item_combo.addItem("-- Select Item --", None)
        for item in self._items_cache:
            rec_cnt = int(item.get("recalled_count") or 0)
            suffix = f" [RECALLED: {rec_cnt}]" if rec_cnt else ""
            comp = str(item.get("company_name") or "").strip()
            comp_txt = f" ({comp})" if comp else ""
            label = f"{item['item_name']}{comp_txt}{suffix}"
            self.item_combo.addItem(label, int(item["id"]))
        self.item_combo.blockSignals(False)

        if keep_item_id is not None:
            idx = self.item_combo.findData(int(keep_item_id))
            if idx >= 0:
                self.item_combo.setCurrentIndex(idx)
                self._reload_batches(int(keep_item_id), keep_batch_id=keep_batch_id)
                return
        self._reload_batches(None)

    def _on_item_changed(self, _idx: int) -> None:
        item_id = self.item_combo.currentData()
        self._reload_batches(int(item_id) if item_id is not None else None)

    def _reload_batches(self, item_id: int | None, keep_batch_id: int | None = None) -> None:
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        self._batches_cache = []

        if item_id is None:
            self.batch_combo.addItem("-- Select Batch --", None)
            self.batch_combo.blockSignals(False)
            self._clear_report_view()
            return

        try:
            self._batches_cache = RecallReportDAO.list_batches_for_item(item_id)
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to load batches:\n{exc}")
            self._batches_cache = []

        if not self._batches_cache:
            self.batch_combo.addItem("-- No Batches --", None)
            self.batch_combo.blockSignals(False)
            self._clear_report_view()
            return

        danger = QColor(palette().get("danger", "#dc2626"))
        for b in self._batches_cache:
            prefix = "[RECALLED] " if b.get("is_recalled") else ""
            exp = b.get("expiry") or "-"
            label = f"{prefix}{b['batch_no']} | Exp: {exp} | Stock: {b['stock_display']}"
            self.batch_combo.addItem(label, int(b["id"]))
            if b.get("is_recalled"):
                self.batch_combo.setItemData(
                    self.batch_combo.count() - 1, danger, Qt.ForegroundRole
                )

        target_idx = 0
        if keep_batch_id is not None:
            found = self.batch_combo.findData(int(keep_batch_id))
            if found >= 0:
                target_idx = found
        self.batch_combo.setCurrentIndex(target_idx)
        self.batch_combo.blockSignals(False)
        self.load_selected_report()

    def _on_batch_changed(self, _idx: int) -> None:
        if self.batch_combo.currentData() is not None:
            self.load_selected_report()

    def _on_refresh(self) -> None:
        item_id = self.item_combo.currentData()
        batch_id = self.batch_combo.currentData()
        self.reload_items(
            keep_item_id=int(item_id) if item_id is not None else None,
            keep_batch_id=int(batch_id) if batch_id is not None else None,
        )

    def select_item_and_batch(self, item_id: int, batch_no_or_id: int | str) -> None:
        """Programmatically select an item and batch and load its recall report."""
        self.reload_items(keep_item_id=int(item_id))
        if isinstance(batch_no_or_id, int):
            idx = self.batch_combo.findData(int(batch_no_or_id))
            if idx >= 0:
                self.batch_combo.setCurrentIndex(idx)
                self.load_selected_report()
                return
        needle = str(batch_no_or_id or "").strip().upper()
        for i, b in enumerate(self._batches_cache):
            if str(b.get("batch_no") or "").strip().upper() == needle:
                self.batch_combo.setCurrentIndex(i)
                self.load_selected_report()
                return

    def _clear_report_view(self) -> None:
        self._current_report = None
        self._status_badge.setText("SELECT BATCH")
        self._title_label.setText("Select an item and batch to view recall traceability.")
        for v in self._summary_values.values():
            v.setText("-")
        self._recall_info_label.hide()
        self._recall_info_label.setText("")
        self.purchase_table.setRowCount(0)
        self.sales_table.setRowCount(0)
        self._pur_heading.setText("Purchase Source(s)")
        self._sale_heading.setText("Sales / Patient Bills")
        self._footer_label.setText("Ready")
        self._update_summary_card_style()
        self._update_action_buttons_state()

    def load_selected_report(self) -> None:
        item_id = self.item_combo.currentData()
        batch_id = self.batch_combo.currentData()
        if item_id is None or batch_id is None:
            self._clear_report_view()
            return
        try:
            report = RecallReportDAO.get_batch_recall_report(int(item_id), int(batch_id))
        except Exception as exc:
            QMessageBox.critical(self, "Error", f"Failed to load recall report:\n{exc}")
            self._clear_report_view()
            return
        self._render_report(report)

    def _render_report(self, report: dict[str, Any]) -> None:
        self._current_report = report
        item = report.get("item", {})
        batch = report.get("batch", {})
        summary = report.get("summary", {})
        purchases = report.get("purchase_sources", [])
        sales = report.get("sales_bills", [])
        recalled = bool(batch.get("is_recalled"))

        self._status_badge.setText("RECALLED" if recalled else "ACTIVE")
        self._title_label.setText(
            f"{item.get('item_name', '')}  —  Batch: {batch.get('batch_no', '')}"
            + (f"  [Pack: {batch.get('pack_size')}]" if batch.get("pack_size") else "")
        )
        self._summary_values["company"].setText(item.get("company_name") or "-")
        self._summary_values["expiry"].setText(batch.get("expiry") or "-")
        self._summary_values["mrp"].setText(f"{float(batch.get('mrp') or 0.0):.2f}")
        self._summary_values["stock"].setText(batch.get("stock_display") or "0")
        self._summary_values["purchased"].setText(
            f"{summary.get('total_purchased_pay_qty', 0):g} pay + "
            f"{summary.get('total_purchased_free_qty', 0):g} free "
            f"({summary.get('total_purchased_loose_qty', 0):g} loose)"
        )
        self._summary_values["sold"].setText(f"{summary.get('total_sold_qty', 0):g} loose")
        self._summary_values["bills"].setText(str(summary.get("bill_count", 0)))
        self._summary_values["patients"].setText(str(summary.get("unique_patient_count", 0)))
        self._summary_values["sales_amt"].setText(
            f"Rs. {float(summary.get('total_sales_amount') or 0.0):,.2f}"
        )

        if recalled:
            by_txt = batch.get("recalled_by") or "Unknown"
            at_txt = batch.get("recalled_at") or "-"
            reason_txt = batch.get("recalled_reason") or "-"
            self._recall_info_label.setText(
                f"RECALL ACTIVE — Marked on {at_txt} by {by_txt} | Reason: {reason_txt} "
                f"(Sales from this batch are blocked.)"
            )
            self._recall_info_label.show()
        else:
            self._recall_info_label.setText("")
            self._recall_info_label.hide()

        # Populate Purchase Sources
        self._pur_heading.setText(f"Purchase Source(s) ({len(purchases)})")
        self.purchase_table.setRowCount(len(purchases))
        for row_idx, pr in enumerate(purchases):
            vals = [
                (pr.get("supplier_name") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (pr.get("invoice_no") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (pr.get("voucher_no") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (pr.get("invoice_date") or "-", Qt.AlignCenter),
                (f"{float(pr.get('pay_qty') or 0.0):g}", Qt.AlignRight | Qt.AlignVCenter),
                (f"{float(pr.get('free_qty') or 0.0):g}", Qt.AlignRight | Qt.AlignVCenter),
                (f"{float(pr.get('total_loose_qty') or 0.0):g}", Qt.AlignRight | Qt.AlignVCenter),
                (f"{float(pr.get('rate') or 0.0):.2f}", Qt.AlignRight | Qt.AlignVCenter),
                (f"{float(pr.get('net_rate') or 0.0):.2f}", Qt.AlignRight | Qt.AlignVCenter),
                (f"{float(pr.get('amount') or 0.0):.2f}", Qt.AlignRight | Qt.AlignVCenter),
            ]
            for col_idx, (text, align) in enumerate(vals):
                cell = QTableWidgetItem(str(text))
                cell.setTextAlignment(align)
                self.purchase_table.setItem(row_idx, col_idx, cell)

        # Populate Sales / Patient Bills
        self._sale_heading.setText(
            f"Sales / Patient Bills ({len(sales)} lines, {summary.get('bill_count', 0)} bills)"
        )
        self.sales_table.setRowCount(len(sales))
        for row_idx, sr in enumerate(sales):
            vals = [
                (sr.get("sale_date") or "-", Qt.AlignCenter),
                (sr.get("sale_time") or "-", Qt.AlignCenter),
                (sr.get("display_bill_no") or "(Blank)", Qt.AlignLeft | Qt.AlignVCenter),
                (sr.get("patient_name") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (sr.get("customer_name") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (sr.get("phone") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (sr.get("doctor_name") or "-", Qt.AlignLeft | Qt.AlignVCenter),
                (f"{float(sr.get('sale_qty') or 0.0):g}", Qt.AlignRight | Qt.AlignVCenter),
                (sr.get("pack_size") or sr.get("unit_name") or "-", Qt.AlignCenter),
                (f"{float(sr.get('net_amount') or 0.0):.2f}", Qt.AlignRight | Qt.AlignVCenter),
            ]
            for col_idx, (text, align) in enumerate(vals):
                cell = QTableWidgetItem(str(text))
                cell.setTextAlignment(align)
                self.sales_table.setItem(row_idx, col_idx, cell)

        status_txt = "RECALLED (Sale Blocked)" if recalled else "Active"
        self._footer_label.setText(
            f"Batch {batch.get('batch_no', '')} | Status: {status_txt} | "
            f"Stock: {batch.get('stock_display', '0')} | "
            f"Purchases: {len(purchases)} | Bills Affected: {summary.get('bill_count', 0)}"
        )
        self._update_summary_card_style()
        self._update_action_buttons_state()

    def _on_mark_recalled(self) -> None:
        if not self._current_report:
            return
        item = self._current_report["item"]
        batch = self._current_report["batch"]
        dlg = RecallReasonDialog(
            self,
            title="Mark Batch Recalled",
            summary=(
                f"Mark batch <b>{batch['batch_no']}</b> of <b>{item['item_name']}</b> "
                f"as RECALLED?<br>Current stock: {batch['stock_display']}. "
                f"New sales from this batch will be blocked immediately."
            ),
            prompt_text="Reason for recall (mandatory):",
            confirm_label="Mark Recalled",
            confirm_variant="danger",
            placeholder="e.g. Manufacturer recall circular / quality defect...",
        )
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            RecallReportDAO.mark_batch_recalled(batch["id"], dlg.reason())
        except Exception as exc:
            QMessageBox.warning(self, "Recall Failed", str(exc))
            return
        QMessageBox.information(
            self,
            "Batch Recalled",
            f"Batch {batch['batch_no']} of {item['item_name']} is now marked RECALLED.\n"
            f"All new sales from this batch are blocked.",
        )
        self.reload_items(keep_item_id=item["id"], keep_batch_id=batch["id"])

    def _on_clear_recall(self) -> None:
        if not self._current_report:
            return
        item = self._current_report["item"]
        batch = self._current_report["batch"]
        dlg = RecallReasonDialog(
            self,
            title="Clear Batch Recall (Admin Only)",
            summary=(
                f"Clear the recall flag on batch <b>{batch['batch_no']}</b> of "
                f"<b>{item['item_name']}</b>?<br>Sales from this batch will be re-enabled."
            ),
            prompt_text="Reason for clearing recall (mandatory):",
            confirm_label="Clear Recall",
            confirm_variant="primary",
            placeholder="e.g. False alarm / cleared by distributor circular...",
        )
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            RecallReportDAO.unmark_batch_recalled(batch["id"], dlg.reason())
        except Exception as exc:
            QMessageBox.warning(self, "Clear Recall Failed", str(exc))
            return
        QMessageBox.information(
            self,
            "Recall Cleared",
            f"Recall flag cleared for batch {batch['batch_no']} of {item['item_name']}.\n"
            f"Sales from this batch are now re-enabled.",
        )
        self.reload_items(keep_item_id=item["id"], keep_batch_id=batch["id"])

    def _suggested_filename(self, ext: str) -> str:
        item_name = str(self._current_report["item"].get("item_name") or "item")
        batch_no = str(self._current_report["batch"].get("batch_no") or "batch")
        safe_item = "".join(c if c.isalnum() or c in "-_" else "_" for c in item_name).strip("_")
        safe_batch = "".join(c if c.isalnum() or c in "-_" else "_" for c in batch_no).strip("_")
        return f"recall_{safe_item}_{safe_batch}.{ext}"

    def _on_export_excel(self) -> None:
        if not self._current_report:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Recall Report (Excel)",
            self._suggested_filename("xlsx"),
            "Excel Files (*.xlsx)",
        )
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        try:
            RecallReportDAO.export_to_excel(self._current_report, path)
            QMessageBox.information(self, "Export Complete", f"Recall report exported to:\n{path}")
        except Exception as exc:
            QMessageBox.critical(self, "Export Failed", f"Failed to export Excel:\n{exc}")

    def _on_export_csv(self) -> None:
        if not self._current_report:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Recall Report (CSV)",
            self._suggested_filename("csv"),
            "CSV Files (*.csv)",
        )
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        try:
            RecallReportDAO.export_to_csv(self._current_report, path)
            QMessageBox.information(self, "Export Complete", f"Recall report exported to:\n{path}")
        except Exception as exc:
            QMessageBox.critical(self, "Export Failed", f"Failed to export CSV:\n{exc}")

    def _update_summary_card_style(self) -> None:
        p = palette()
        is_dark = p["bg"] == "#000000"
        recalled = bool(
            self._current_report and self._current_report.get("batch", {}).get("is_recalled")
        )
        has_report = self._current_report is not None

        if recalled:
            card_bg = "#2b1010" if is_dark else "#fef2f2"
            border = "#ef4444" if is_dark else "#dc2626"
            badge_bg = "#dc2626"
            badge_fg = "#ffffff"
            info_fg = "#fecaca" if is_dark else "#991b1b"
        elif has_report:
            card_bg = p["surface"]
            border = p["border"]
            badge_bg = "#15803d" if is_dark else "#16a34a"
            badge_fg = "#ffffff"
            info_fg = p["text"]
        else:
            card_bg = p["surface"]
            border = p["border"]
            badge_bg = "#475569" if is_dark else "#64748b"
            badge_fg = "#ffffff"
            info_fg = p["text_dim"]

        self._summary_card.setStyleSheet(
            f"QFrame#RecallSummaryCard {{ background-color: {card_bg}; "
            f"border: 1px solid {border}; }}"
        )
        self._status_badge.setStyleSheet(
            f"background-color: {badge_bg}; color: {badge_fg}; font-weight: bold; "
            f"font-size: 11px; border-radius: 3px; padding: 3px 10px; "
            f"font-family: {FONT_FAMILY};"
        )
        self._title_label.setStyleSheet(
            f"color: {p['text']}; background: transparent; font-size: 14px; "
            f"font-weight: bold; font-family: {FONT_FAMILY};"
        )
        for lbl in self._summary_field_labels:
            lbl.setStyleSheet(
                f"color: {p['text_dim']}; background: transparent; font-size: {TYPE_FORM_LABEL}px; "
                f"font-family: {FONT_FAMILY};"
            )
        for val in self._summary_values.values():
            val.setStyleSheet(
                f"color: {p['text']}; background: transparent; font-size: {TYPE_VALUE}px; "
                f"font-weight: bold; font-family: {FONT_FAMILY};"
            )
        self._recall_info_label.setStyleSheet(
            f"color: {info_fg}; background: transparent; font-size: 12px; "
            f"font-weight: bold; font-family: {FONT_FAMILY};"
        )

    def refresh_theme(self, _mode: str | None = None) -> None:
        p = palette()
        self.setStyleSheet(f"background-color: {p['bg']}; color: {p['text']}; font-family: {FONT_FAMILY};")
        self._header.setStyleSheet(f"#PageHeader {{ {ui.strip_style()} }}")
        self._filter_bar.setStyleSheet(
            f"QFrame#RecallFilterBar {{ {ui.strip_style()} }}"
        )
        self._lbl_item.setStyleSheet(ui.label_style(bold=True))
        self._lbl_batch.setStyleSheet(ui.label_style(bold=True))
        ui.style_combo(self.item_combo, upper=False)
        ui.style_combo(self.batch_combo, upper=False)
        ui.style_button(self.refresh_btn, "secondary")
        ui.style_button(self.mark_recall_btn, "danger")
        ui.style_button(self.clear_recall_btn, "secondary")
        ui.style_button(self.export_excel_btn, "primary")
        ui.style_button(self.export_csv_btn, "secondary")
        ui.style_button(self.load_btn, "primary")

        heading_style = (
            f"color: {p['text']}; font-size: 12px; font-weight: bold; "
            f"font-family: {FONT_FAMILY}; padding: 2px 0;"
        )
        self._pur_heading.setStyleSheet(heading_style)
        self._sale_heading.setStyleSheet(heading_style)
        ui.style_data_table(
            self.purchase_table,
            stretch_columns=(0,),
            resize_to_contents=(1, 2, 3, 4, 5, 6, 7, 8, 9),
        )
        self.purchase_table.horizontalHeader().setStretchLastSection(False)
        self.purchase_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        ui.style_data_table(
            self.sales_table,
            stretch_columns=(3, 4),
            resize_to_contents=(0, 1, 2, 5, 6, 7, 8, 9),
        )
        self.sales_table.horizontalHeader().setStretchLastSection(False)
        self.sales_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self._footer.setStyleSheet(
            f"QFrame#RecallFooterBar {{ background-color: {p['surface']}; "
            f"border-top: 1px solid {p['border']}; }}"
        )
        self._footer_label.setStyleSheet(
            f"color: {p['text_dim']}; background: transparent; font-size: 11px; "
            f"font-family: {FONT_FAMILY};"
        )
        self._update_summary_card_style()
