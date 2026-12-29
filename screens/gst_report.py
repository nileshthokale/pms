from __future__ import annotations

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database import auth
from database.financial_year import active_date_range
from database.gst_period_lock import (
    STATUS_FILED,
    get_period_status,
    mark_period_filed,
    unfile_period,
)
from database.gst_report_dao import GSTReportDAO
from ui.components import ReportFilterSearchCombo
from ui.theme import (
    FONT_FAMILY,
    TYPE_BUTTON,
    TYPE_FORM_LABEL,
    TYPE_HINT,
    TYPE_INPUT,
    TYPE_PAGE_TITLE,
    TYPE_SECTION_HEADER,
    TYPE_TABLE_DATA,
    TYPE_TABLE_HEADER,
    TYPE_VALUE,
    combo_subcontrols,
    date_subcontrols,
    palette,
)


def _format_rate(rate: object) -> str:
    try:
        val = float(rate or 0.0)
    except (TypeError, ValueError):
        return "0"
    return f"{val:g}"


class UnfileReasonDialog(QDialog):
    """Modal prompt requiring a non-empty reason to unfile a GST period."""

    def __init__(self, period_ym: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"Unfile GST Period {period_ym}")
        self.setModal(True)
        self.setMinimumWidth(420)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        info_lbl = QLabel(
            f"Re-opening GST period {period_ym} unlocks editing/deleting of "
            "records in that month. This action will be recorded in the "
            "immutable audit log."
        )
        info_lbl.setWordWrap(True)
        root.addWidget(info_lbl)

        prompt_lbl = QLabel("Reason for unfiling (mandatory):")
        prompt_lbl.setStyleSheet("font-weight: bold;")
        root.addWidget(prompt_lbl)

        self.reason_edit = QLineEdit()
        self.reason_edit.setPlaceholderText("Enter reason for unfiling (required)...")
        self.reason_edit.returnPressed.connect(self._on_confirm)
        root.addWidget(self.reason_edit)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.confirm_btn = QPushButton("Confirm Unfile")
        self.confirm_btn.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.confirm_btn)

        root.addLayout(btn_row)
        p = palette()
        self.setStyleSheet(
            f"QDialog {{ background-color: {p['bg']}; color: {p['text']}; font-family: {FONT_FAMILY}; }}"
            f"QLabel {{ color: {p['text']}; background: transparent; font-size: {TYPE_FORM_LABEL}px; }}"
            f"QLineEdit {{ background-color: {p['bg']}; color: {p['text']};"
            f"  border: 1px solid {p['border']}; border-radius: 2px; padding: 5px 8px;"
            f"  font-size: {TYPE_INPUT}px; }}"
        )
        self.cancel_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['border']}; color: {p['text']};"
            f"  border: none; border-radius: 2px; padding: 6px 14px; font-weight: bold; }}"
        )
        self.confirm_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p.get('danger', p['warning'])}; color: white;"
            f"  border: none; border-radius: 2px; padding: 6px 14px; font-weight: bold; }}"
        )
        self.reason_edit.setFocus()

    def _on_confirm(self) -> None:
        if not self.reason_edit.text().strip():
            QMessageBox.warning(
                self,
                "Unfile Reason Required",
                "Please enter a non-empty reason before unfiling this GST period.",
            )
            self.reason_edit.setFocus()
            return
        self.accept()

    def reason(self) -> str:
        return self.reason_edit.text().strip()


class GSTReportPage(QWidget):
    """GST Report page (Reports -> GST Report) — read-only.

    Displays Input GST (Purchases & Debit Notes), Output GST (Sales & Credit
    Notes), Rate-wise Summaries (0/5/12/18/28), GSTR-1 B2B/B2C breakdown,
    Net GST Payable (Output - Input), and CA-ready Excel/CSV exports.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._history_financial_year: dict | None = None
        self._last_report: dict | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Header ───────────────────────────────────────────────
        self._header = QWidget()
        self._header.setFixedHeight(52)
        hl = QHBoxLayout(self._header)
        hl.setContentsMargins(16, 0, 16, 0)
        hl.setSpacing(10)

        self._title_lbl = QLabel("GST Report")
        hl.addWidget(self._title_lbl)

        self._shop_gstin_lbl = QLabel("")
        hl.addWidget(self._shop_gstin_lbl)

        hl.addStretch()

        self.export_excel_btn = QPushButton("Export Excel")
        self.export_excel_btn.clicked.connect(self._on_export_excel)
        hl.addWidget(self.export_excel_btn)

        self.export_csv_btn = QPushButton("Export CSV")
        self.export_csv_btn.clicked.connect(self._on_export_csv)
        hl.addWidget(self.export_csv_btn)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._on_refresh)
        hl.addWidget(self.refresh_btn)

        root.addWidget(self._header)

        # ── Notice / Legacy status bar ───────────────────────────
        self._notice_bar = QWidget()
        nl = QHBoxLayout(self._notice_bar)
        nl.setContentsMargins(16, 4, 16, 4)
        nl.setSpacing(20)

        self._legacy_notice_lbl = QLabel("GST not recorded (old bills): 0")
        nl.addWidget(self._legacy_notice_lbl)

        self._unsplit_notice_lbl = QLabel("")
        nl.addWidget(self._unsplit_notice_lbl)

        nl.addStretch()
        root.addWidget(self._notice_bar)

        # ── GST Filed Period Lock control bar ────────────────────
        self._period_lock_bar = QWidget()
        pl = QHBoxLayout(self._period_lock_bar)
        pl.setContentsMargins(16, 4, 16, 4)
        pl.setSpacing(10)

        self._period_lbl = QLabel("Filed Period Lock:")
        pl.addWidget(self._period_lbl)

        self.period_month_edit = QDateEdit()
        self.period_month_edit.setCalendarPopup(True)
        self.period_month_edit.setDisplayFormat("yyyy-MM")
        self.period_month_edit.setDate(QDate.currentDate())
        self.period_month_edit.setFixedWidth(96)
        self.period_month_edit.dateChanged.connect(lambda _d: self._refresh_period_status())
        pl.addWidget(self.period_month_edit)

        self.period_status_badge = QLabel("OPEN")
        pl.addWidget(self.period_status_badge)

        self.mark_filed_btn = QPushButton("Mark Filed")
        self.mark_filed_btn.clicked.connect(self._on_mark_period_filed)
        pl.addWidget(self.mark_filed_btn)

        self.unfile_period_btn = QPushButton("Unfile")
        self.unfile_period_btn.clicked.connect(self._on_unfile_period)
        pl.addWidget(self.unfile_period_btn)

        pl.addStretch()
        root.addWidget(self._period_lock_bar)

        # ── Filter area ──────────────────────────────────────────
        self._filters_panel = QWidget()
        fv = QVBoxLayout(self._filters_panel)
        fv.setContentsMargins(16, 6, 16, 6)
        fv.setSpacing(6)

        # Row 1: dates + supplier + customer + company
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self.from_check = QCheckBox("From")
        self.from_check.toggled.connect(self._on_date_toggle)
        row1.addWidget(self.from_check)

        self.from_edit = QDateEdit()
        self.from_edit.setCalendarPopup(True)
        self.from_edit.setDisplayFormat("yyyy-MM-dd")
        fy_start, fy_end = active_date_range()
        self.from_edit.setDate(QDate.fromString(fy_start, "yyyy-MM-dd"))
        self.from_edit.setFixedWidth(120)
        self.from_edit.setEnabled(False)
        row1.addWidget(self.from_edit)

        self.to_check = QCheckBox("To")
        self.to_check.toggled.connect(self._on_date_toggle)
        row1.addWidget(self.to_check)

        self.to_edit = QDateEdit()
        self.to_edit.setCalendarPopup(True)
        self.to_edit.setDisplayFormat("yyyy-MM-dd")
        self.to_edit.setDate(QDate.fromString(fy_end, "yyyy-MM-dd"))
        self.to_edit.setFixedWidth(120)
        self.to_edit.setEnabled(False)
        row1.addWidget(self.to_edit)

        row1.addSpacing(8)
        self._lbl_supplier = QLabel("Supplier")
        row1.addWidget(self._lbl_supplier)
        self.supplier_combo = ReportFilterSearchCombo(
            self,
            min_width=190,
            prefix_only=False,
            max_visible=12,
            max_height=318,
            max_popup_width=460,
        )
        self.supplier_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.supplier_combo.setMinimumWidth(190)
        self.supplier_combo.setMaximumWidth(280)
        row1.addWidget(self.supplier_combo)

        self._lbl_customer = QLabel("Customer")
        row1.addWidget(self._lbl_customer)
        self.customer_combo = ReportFilterSearchCombo(
            self,
            min_width=190,
            prefix_only=False,
            max_visible=12,
            max_height=318,
            max_popup_width=460,
        )
        self.customer_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.customer_combo.setMinimumWidth(190)
        self.customer_combo.setMaximumWidth(280)
        row1.addWidget(self.customer_combo)

        self._lbl_company = QLabel("Company")
        row1.addWidget(self._lbl_company)
        self.company_combo = ReportFilterSearchCombo(
            self,
            min_width=180,
            prefix_only=False,
            max_visible=12,
            max_height=318,
            max_popup_width=440,
        )
        self.company_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.company_combo.setMinimumWidth(180)
        self.company_combo.setMaximumWidth(260)
        row1.addWidget(self.company_combo)
        row1.addStretch()
        fv.addLayout(row1)

        # Row 2: item + GST % + invoice/voucher + actions
        row2 = QHBoxLayout()
        row2.setSpacing(8)

        self._lbl_item = QLabel("Item")
        row2.addWidget(self._lbl_item)
        self.item_combo = ReportFilterSearchCombo(
            self,
            min_width=240,
            prefix_only=False,
            max_visible=12,
            max_height=318,
            max_popup_width=480,
        )
        self.item_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.item_combo.setMinimumWidth(240)
        self.item_combo.setMaximumWidth(360)
        row2.addWidget(self.item_combo)

        self._lbl_gst = QLabel("GST %")
        row2.addWidget(self._lbl_gst)
        self.gst_combo = QComboBox()
        self.gst_combo.setMinimumWidth(84)
        row2.addWidget(self.gst_combo)

        self._lbl_invoice = QLabel("Invoice / Bill No")
        row2.addWidget(self._lbl_invoice)
        self.invoice_edit = QLineEdit()
        self.invoice_edit.setPlaceholderText("e.g. INV-001 / Bill No")
        self.invoice_edit.setFixedWidth(135)
        self.invoice_edit.returnPressed.connect(self._on_generate)
        row2.addWidget(self.invoice_edit)

        self._lbl_voucher = QLabel("Voucher No")
        row2.addWidget(self._lbl_voucher)
        self.voucher_edit = QLineEdit()
        self.voucher_edit.setPlaceholderText("e.g. PV-0001")
        self.voucher_edit.setFixedWidth(115)
        self.voucher_edit.returnPressed.connect(self._on_generate)
        row2.addWidget(self.voucher_edit)

        row2.addStretch()

        self.search_btn = QPushButton("Search")
        self.search_btn.clicked.connect(self._on_generate)
        row2.addWidget(self.search_btn)

        self.clear_btn = QPushButton("Clear")
        self.clear_btn.clicked.connect(self._on_clear)
        row2.addWidget(self.clear_btn)
        fv.addLayout(row2)

        root.addWidget(self._filters_panel)

        # ── Tabbed body ──────────────────────────────────────────
        self._tabs = QTabWidget()

        # Tab 0: Purchase GST (Input) + Sales GST (Output) side-by-side vertically
        tab_io = QWidget()
        io_layout = QVBoxLayout(tab_io)
        io_layout.setContentsMargins(6, 6, 6, 6)
        io_layout.setSpacing(6)

        splitter = QSplitter(Qt.Vertical)

        # Top pane: Purchase GST (Input)
        pur_pane = QWidget()
        pur_vl = QVBoxLayout(pur_pane)
        pur_vl.setContentsMargins(0, 0, 0, 0)
        pur_vl.setSpacing(2)

        pur_hdr_row = QHBoxLayout()
        self._pur_section_lbl = QLabel("Purchase GST (Input)")
        pur_hdr_row.addWidget(self._pur_section_lbl)
        pur_hdr_row.addStretch()
        self._pur_subtotal_lbl = QLabel("")
        pur_hdr_row.addWidget(self._pur_subtotal_lbl)
        pur_vl.addLayout(pur_hdr_row)

        self._columns = [
            "Voucher No", "Voucher Date", "Invoice No", "Invoice Date",
            "Supplier", "Item Name", "Company", "Batch No",
            "Pay Qty", "Free Qty", "GST %", "Taxable Amt",
            "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount",
        ]
        self._table = self._make_table(self._columns, stretch_col=5)
        pur_vl.addWidget(self._table, 1)
        splitter.addWidget(pur_pane)

        # Bottom pane: Sales GST (Output)
        sal_pane = QWidget()
        sal_vl = QVBoxLayout(sal_pane)
        sal_vl.setContentsMargins(0, 0, 0, 0)
        sal_vl.setSpacing(2)

        sal_hdr_row = QHBoxLayout()
        self._sal_section_lbl = QLabel("Sales GST (Output)")
        sal_hdr_row.addWidget(self._sal_section_lbl)
        sal_hdr_row.addStretch()
        self._sal_subtotal_lbl = QLabel("")
        sal_hdr_row.addWidget(self._sal_subtotal_lbl)
        sal_vl.addLayout(sal_hdr_row)

        self._sales_columns = [
            "Bill No", "Sale Date", "Sale Type", "Supply",
            "Customer", "GSTIN", "Patient", "Item Name",
            "Company", "Batch No", "Qty", "GST %",
            "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt",
            "Total GST", "Amount",
        ]
        self._sales_table = self._make_table(self._sales_columns, stretch_col=7)
        sal_vl.addWidget(self._sales_table, 1)
        splitter.addWidget(sal_pane)

        splitter.setSizes([320, 320])
        io_layout.addWidget(splitter, 1)
        self._tabs.addTab(tab_io, "Purchase && Sales GST")

        # Tab 1: Rate-wise Summary (0/5/12/18/28)
        tab_rates = QWidget()
        rates_layout = QVBoxLayout(tab_rates)
        rates_layout.setContentsMargins(8, 8, 8, 8)
        rates_layout.setSpacing(8)

        two_col = QHBoxLayout()
        two_col.setSpacing(10)

        # Left: Purchase Rate Summary (preserved as self._rate_table)
        p_rate_box = QWidget()
        p_rate_vl = QVBoxLayout(p_rate_box)
        p_rate_vl.setContentsMargins(0, 0, 0, 0)
        p_rate_vl.setSpacing(4)
        self._rate_pur_lbl = QLabel("Purchase GST Rate Summary (Input: 0/5/12/18/28%)")
        p_rate_vl.addWidget(self._rate_pur_lbl)

        self._rate_columns = [
            "GST %", "Taxable Amount", "CGST Amt", "SGST Amt",
            "IGST Amt", "GST Amount",
        ]
        self._rate_table = self._make_table(self._rate_columns, stretch_col=1)
        p_rate_vl.addWidget(self._rate_table, 1)
        two_col.addWidget(p_rate_box, 1)

        # Right: Sales Rate Summary
        s_rate_box = QWidget()
        s_rate_vl = QVBoxLayout(s_rate_box)
        s_rate_vl.setContentsMargins(0, 0, 0, 0)
        s_rate_vl.setSpacing(4)
        self._rate_sal_lbl = QLabel("Sales GST Rate Summary (Output: 0/5/12/18/28%)")
        s_rate_vl.addWidget(self._rate_sal_lbl)

        self._sales_rate_columns = [
            "GST %", "Taxable Amount", "CGST Amt", "SGST Amt",
            "IGST Amt", "Total GST",
        ]
        self._sales_rate_table = self._make_table(self._sales_rate_columns, stretch_col=1)
        s_rate_vl.addWidget(self._sales_rate_table, 1)
        two_col.addWidget(s_rate_box, 1)

        rates_layout.addLayout(two_col, 1)

        self._rate_net_lbl = QLabel(
            "Net Rate-wise GST Summary (Output [Sales - CN] minus Input [Purchase - DN])"
        )
        rates_layout.addWidget(self._rate_net_lbl)

        self._combined_rate_cols = [
            "GST %", "Input Taxable", "Input GST",
            "Output Taxable", "Output GST",
            "Net CGST", "Net SGST", "Net IGST", "Net Payable",
        ]
        self._combined_rate_table = self._make_table(self._combined_rate_cols, stretch_col=0)
        self._combined_rate_table.setMaximumHeight(220)
        rates_layout.addWidget(self._combined_rate_table, 0)

        self._tabs.addTab(tab_rates, "Rate Summary (0/5/12/18/28)")

        # Tab 2: GSTR-1 Style B2B / B2C Summary
        tab_gstr1 = QWidget()
        g1_vl = QVBoxLayout(tab_gstr1)
        g1_vl.setContentsMargins(8, 8, 8, 8)
        g1_vl.setSpacing(8)

        self._gstr1_notice_lbl = QLabel("")
        g1_vl.addWidget(self._gstr1_notice_lbl)

        self._b2b_container = QWidget()
        b2b_vl = QVBoxLayout(self._b2b_container)
        b2b_vl.setContentsMargins(0, 0, 0, 0)
        b2b_vl.setSpacing(4)
        self._b2b_title_lbl = QLabel("GSTR-1 B2B Supplies (Customer GSTIN Present)")
        b2b_vl.addWidget(self._b2b_title_lbl)

        self._gstr1_b2b_table = self._make_table(
            ["GST %", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Bill Amt"],
            stretch_col=2,
        )
        self._gstr1_b2b_table.setMaximumHeight(190)
        b2b_vl.addWidget(self._gstr1_b2b_table)

        self._b2b_party_lbl = QLabel("B2B Party GSTIN Breakup (CA Ready)")
        b2b_vl.addWidget(self._b2b_party_lbl)
        self._gstr1_b2b_party_table = self._make_table(
            ["Customer GSTIN", "Customer Name", "GST %", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST"],
            stretch_col=1,
        )
        self._gstr1_b2b_party_table.setMaximumHeight(180)
        b2b_vl.addWidget(self._gstr1_b2b_party_table)
        g1_vl.addWidget(self._b2b_container)

        self._b2c_title_lbl = QLabel("GSTR-1 B2C Totals by Rate (Without Customer GSTIN)")
        g1_vl.addWidget(self._b2c_title_lbl)
        self._gstr1_b2c_table = self._make_table(
            ["GST %", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Bill Amt"],
            stretch_col=2,
        )
        g1_vl.addWidget(self._gstr1_b2c_table, 1)

        self._tabs.addTab(tab_gstr1, "GSTR-1 B2B / B2C")

        # Tab 3: Credit & Debit Notes (Returns)
        tab_notes = QWidget()
        n_vl = QVBoxLayout(tab_notes)
        n_vl.setContentsMargins(8, 8, 8, 8)
        n_vl.setSpacing(6)

        n_hdr = QHBoxLayout()
        self._notes_section_lbl = QLabel("Credit Notes (Output Reversal) & Debit Notes (Input Reversal)")
        n_hdr.addWidget(self._notes_section_lbl)
        n_hdr.addStretch()
        self._notes_summary_lbl = QLabel("")
        n_hdr.addWidget(self._notes_summary_lbl)
        n_vl.addLayout(n_hdr)

        self._notes_table = self._make_table(
            [
                "Type", "Voucher No", "Date", "Party Name", "Party GSTIN",
                "Item Name", "Batch No", "Qty", "GST %",
                "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount",
            ],
            stretch_col=5,
        )
        n_vl.addWidget(self._notes_table, 1)
        self._tabs.addTab(tab_notes, "Credit / Debit Notes")

        # Tab 4: HSN Summary
        tab_hsn = QWidget()
        hsn_vl = QVBoxLayout(tab_hsn)
        hsn_vl.setContentsMargins(8, 8, 8, 8)
        hsn_vl.setSpacing(6)

        hsn_hdr = QHBoxLayout()
        self._hsn_section_lbl = QLabel("HSN-wise GST Summary (Sales & Purchase)")
        hsn_hdr.addWidget(self._hsn_section_lbl)
        hsn_hdr.addStretch()
        self._hsn_summary_lbl = QLabel("")
        hsn_hdr.addWidget(self._hsn_summary_lbl)
        hsn_vl.addLayout(hsn_hdr)

        self._hsn_columns = [
            "HSN Code", "Type", "UQC", "Total Qty",
            "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt",
            "Total GST", "Total Value",
        ]
        self._hsn_table = self._make_table(self._hsn_columns, stretch_col=0)
        hsn_vl.addWidget(self._hsn_table, 1)
        self._tabs.addTab(tab_hsn, "HSN Summary")

        root.addWidget(self._tabs, 1)

        # ── Net GST Payable + Purchase Summary footer ────────────
        self._net_payable_bar = QWidget()
        self._net_payable_bar.setFixedHeight(36)
        npl = QHBoxLayout(self._net_payable_bar)
        npl.setContentsMargins(16, 0, 16, 0)
        npl.setSpacing(18)

        self._net_payable_title = QLabel("Net GST Payable (Output - Input):")
        npl.addWidget(self._net_payable_title)

        self._net_labels: dict[str, QLabel] = {}
        for key, text in (
            ("output", "Output: 0.00"),
            ("input", "Input: 0.00"),
            ("cgst", "Net CGST: 0.00"),
            ("sgst", "Net SGST: 0.00"),
            ("igst", "Net IGST: 0.00"),
            ("total", "Net Payable: 0.00"),
        ):
            lbl = QLabel(text)
            self._net_labels[key] = lbl
            npl.addWidget(lbl)
        npl.addStretch()
        root.addWidget(self._net_payable_bar)

        self._summary_bar = QWidget()
        self._summary_bar.setFixedHeight(34)
        sl = QHBoxLayout(self._summary_bar)
        sl.setContentsMargins(16, 0, 16, 0)
        sl.setSpacing(18)

        self._summary_labels: dict[str, QLabel] = {}
        for key, text in (
            ("bills", "Bills: 0"),
            ("lines", "Items: 0"),
            ("taxable", "Taxable: 0.00"),
            ("gst", "GST: 0.00"),
            ("discount", "Discount: 0.00"),
            ("net", "Net: 0.00"),
        ):
            lbl = QLabel(text)
            self._summary_labels[key] = lbl
            sl.addWidget(lbl)
        sl.addStretch()
        root.addWidget(self._summary_bar)

        self.refresh_theme()
        self._load_filter_options()
        self._refresh_period_status()
        self._on_generate()

    # ------------------------------------------------------------------
    @staticmethod
    def _make_table(columns: list[str], *, stretch_col: int) -> QTableWidget:
        table = QTableWidget()
        table.setColumnCount(len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(True)
        hv = table.horizontalHeader()
        hv.setStretchLastSection(True)
        if 0 <= stretch_col < len(columns):
            hv.setSectionResizeMode(stretch_col, QHeaderView.Stretch)
        return table

    def refresh_theme(self) -> None:
        p = palette()
        bg = p["bg"]
        surface = p["surface"]
        surface_alt = p["surface_alt"]
        border = p["border"]
        accent = p["accent"]
        accent_hover = p["accent_hover"]
        text = p["text"]
        text_dim = p["text_dim"]
        selected = p["selected"]
        selected_text = p["selected_text"]
        warning = p["warning"]

        self.setStyleSheet(f"background-color: {bg};")
        self._header.setStyleSheet(
            f"background-color: {surface}; border-bottom: 1px solid {border};"
        )
        self._title_lbl.setStyleSheet(
            f"color: {text}; font-size: {TYPE_PAGE_TITLE}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._shop_gstin_lbl.setStyleSheet(
            f"color: {text_dim}; font-size: {TYPE_HINT}px; font-weight: normal;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._notice_bar.setStyleSheet(
            f"background-color: {surface_alt}; border-bottom: 1px solid {border};"
        )
        self._legacy_notice_lbl.setStyleSheet(
            f"color: {warning}; font-size: {TYPE_HINT}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._unsplit_notice_lbl.setStyleSheet(
            f"color: {text_dim}; font-size: {TYPE_HINT}px; font-weight: normal;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._period_lock_bar.setStyleSheet(
            f"background-color: {surface}; border-bottom: 1px solid {border};"
        )
        self._period_lbl.setStyleSheet(
            f"color: {text}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self._filters_panel.setStyleSheet(
            f"background-color: {surface}; border-bottom: 1px solid {border};"
        )

        combo_css = (
            f"QComboBox {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px;"
            f"  padding: 5px 8px; font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
            f"}}"
            f"QComboBox:hover {{ border: 1px solid {accent}; }}"
            + combo_subcontrols(p, width=22)
            + f"QComboBox QAbstractItemView {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; selection-background-color: {selected};"
            f"  selection-color: {selected_text};"
            f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
            f"}}"
        )
        edit_css = (
            f"QLineEdit {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px;"
            f"  padding: 5px 8px; font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {accent}; }}"
        )
        date_css = (
            f"QDateEdit {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px;"
            f"  padding: 4px 6px; font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
            f"}}"
            f"QDateEdit:disabled {{ color: {text_dim}; }}"
            + date_subcontrols(p, width=24)
        )
        btn_primary = (
            f"QPushButton {{ background-color: {accent}; color: white;"
            f"  border: none; border-radius: 2px; padding: 6px 16px;"
            f"  font-weight: bold; font-size: {TYPE_BUTTON}px; font-family: {FONT_FAMILY}; }}"
            f"QPushButton:hover {{ background-color: {accent_hover}; }}"
        )
        btn_secondary = (
            f"QPushButton {{ background-color: {border}; color: {text};"
            f"  border: none; border-radius: 2px; padding: 6px 14px;"
            f"  font-weight: bold; font-size: {TYPE_BUTTON}px; font-family: {FONT_FAMILY}; }}"
            f"QPushButton:hover {{ background-color: {surface}; }}"
        )
        lbl_css = (
            f"color: {text}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        check_css = (
            f"QCheckBox {{ color: {text}; font-size: {TYPE_FORM_LABEL}px;"
            f"  font-weight: bold; font-family: {FONT_FAMILY}; background: transparent; }}"
            f"QCheckBox::indicator {{ width: 14px; height: 14px;"
            f"  border: 1px solid {border}; border-radius: 3px;"
            f"  background-color: {bg}; }}"
        )
        section_css = (
            f"color: {text}; font-size: {TYPE_SECTION_HEADER}px; font-weight: bold;"
            f"background: {surface}; padding: 4px 10px; border-left: 3px solid {accent};"
            f"font-family: {FONT_FAMILY};"
        )
        subtot_css = (
            f"color: {text}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        hdr_css = (
            f"QHeaderView::section {{"
            f"  background-color: {surface}; color: {text};"
            f"  border: none; border-bottom: 2px solid {accent};"
            f"  padding: 3px 6px; font-weight: bold; font-size: {TYPE_TABLE_HEADER}px;"
            f"  font-family: {FONT_FAMILY};"
            f"}}"
        )
        tbl_css = (
            f"QTableWidget {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; gridline-color: {p['grid']};"
            f"  font-size: {TYPE_TABLE_DATA}px; font-family: {FONT_FAMILY};"
            f"  selection-background-color: {selected}; selection-color: {selected_text};"
            f"}}"
            f"QTableWidget::item {{ padding: 2px 5px; }}"
        )

        self.from_check.setStyleSheet(check_css)
        self.to_check.setStyleSheet(check_css)
        self.from_edit.setStyleSheet(date_css)
        self.to_edit.setStyleSheet(date_css)
        self.period_month_edit.setStyleSheet(date_css)
        for lbl in (
            self._lbl_supplier, self._lbl_customer, self._lbl_company,
            self._lbl_item, self._lbl_gst, self._lbl_invoice, self._lbl_voucher,
        ):
            lbl.setStyleSheet(lbl_css)

        self.gst_combo.setStyleSheet(combo_css)
        self.invoice_edit.setStyleSheet(edit_css)
        self.voucher_edit.setStyleSheet(edit_css)
        for combo in (
            self.supplier_combo, self.customer_combo,
            self.company_combo, self.item_combo,
        ):
            if hasattr(combo, "refresh_theme"):
                combo.refresh_theme()

        self.search_btn.setStyleSheet(btn_primary)
        self.export_excel_btn.setStyleSheet(btn_primary)
        self.export_csv_btn.setStyleSheet(btn_secondary)
        self.refresh_btn.setStyleSheet(btn_secondary)
        self.clear_btn.setStyleSheet(btn_secondary)
        self.mark_filed_btn.setStyleSheet(btn_primary)
        self.unfile_period_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p.get('danger', warning)}; color: white;"
            f"  border: none; border-radius: 2px; padding: 5px 14px;"
            f"  font-weight: bold; font-size: {TYPE_BUTTON}px; font-family: {FONT_FAMILY}; }}"
            f"QPushButton:disabled {{ background-color: {border}; color: {text_dim}; }}"
        )
        self._style_period_badge(
            is_filed=(
                get_period_status(self._selected_period_ym()).get("status") == STATUS_FILED
            )
        )

        self._tabs.setStyleSheet(
            f"QTabWidget::pane {{ border: 1px solid {border}; background: {bg}; }}"
            f"QTabBar::tab {{ background: {surface_alt}; color: {text};"
            f"  border: 1px solid {border}; padding: 6px 14px;"
            f"  font-size: {TYPE_BUTTON}px; font-weight: bold; font-family: {FONT_FAMILY}; }}"
            f"QTabBar::tab:selected {{ background: {surface}; border-bottom: 2px solid {accent}; }}"
        )

        for lbl in (
            self._pur_section_lbl, self._sal_section_lbl,
            self._rate_pur_lbl, self._rate_sal_lbl, self._rate_net_lbl,
            self._b2b_title_lbl, self._b2b_party_lbl, self._b2c_title_lbl,
            self._notes_section_lbl, self._hsn_section_lbl,
        ):
            lbl.setStyleSheet(section_css)

        for lbl in (
            self._pur_subtotal_lbl,
            self._sal_subtotal_lbl,
            self._notes_summary_lbl,
            self._hsn_summary_lbl,
        ):
            lbl.setStyleSheet(subtot_css)

        self._gstr1_notice_lbl.setStyleSheet(
            f"color: {text}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: {surface_alt}; padding: 6px 10px; border: 1px solid {border};"
            f"font-family: {FONT_FAMILY};"
        )

        for tbl in (
            self._table, self._sales_table, self._rate_table,
            self._sales_rate_table, self._combined_rate_table,
            self._gstr1_b2b_table, self._gstr1_b2b_party_table,
            self._gstr1_b2c_table, self._notes_table, self._hsn_table,
        ):
            tbl.horizontalHeader().setStyleSheet(hdr_css)
            tbl.setStyleSheet(tbl_css)

        self._net_payable_bar.setStyleSheet(
            f"background-color: {surface}; border-top: 2px solid {accent};"
        )
        self._net_payable_title.setStyleSheet(
            f"color: {accent}; font-size: {TYPE_VALUE}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        for key, lbl in self._net_labels.items():
            color = accent if key == "total" else text
            lbl.setStyleSheet(
                f"color: {color}; font-size: {TYPE_VALUE}px; font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )

        self._summary_bar.setStyleSheet(
            f"background-color: {surface_alt}; border-top: 1px solid {border};"
        )
        for lbl in self._summary_labels.values():
            lbl.setStyleSheet(
                f"color: {text}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )

    # ------------------------------------------------------------------
    def _load_filter_options(self):
        options = GSTReportDAO.get_filter_options()
        for combo, rows, id_key, name_key in (
            (self.supplier_combo, options.get("suppliers", []), "id", "supplier_name"),
            (self.customer_combo, options.get("customers", []), "id", "customer_name"),
            (self.company_combo, options.get("companies", []), "id", "company_name"),
            (self.item_combo, options.get("items", []), "id", "item_name"),
        ):
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("All", None)
            for row in rows:
                if name_key == "item_name" and row.get("unit_name"):
                    disp = f"{row['item_name']} ({row['unit_name']})"
                elif name_key == "customer_name" and row.get("gstin"):
                    disp = f"{row['customer_name']} [{row['gstin']}]"
                else:
                    disp = row[name_key]
                combo.addItem(disp, row[id_key], raw_name=row[name_key])
            combo.setCurrentIndex(0)
            combo.blockSignals(False)

        self.gst_combo.blockSignals(True)
        self.gst_combo.clear()
        self.gst_combo.addItem("All", None)
        for row in options.get("gst_percents", []):
            self.gst_combo.addItem(f"{_format_rate(row['gst_percent'])}%", row["gst_percent"])
        self.gst_combo.setCurrentIndex(0)
        self.gst_combo.blockSignals(False)

    def _on_date_toggle(self):
        self.from_edit.setEnabled(self.from_check.isChecked())
        self.to_edit.setEnabled(self.to_check.isChecked())

    def _current_filters(self) -> dict:
        return {
            "from_date": (
                self.from_edit.date().toString("yyyy-MM-dd")
                if self.from_check.isChecked() else None
            ),
            "to_date": (
                self.to_edit.date().toString("yyyy-MM-dd")
                if self.to_check.isChecked() else None
            ),
            "supplier_id": self.supplier_combo.currentData(),
            "customer_id": self.customer_combo.currentData(),
            "item_id": self.item_combo.currentData(),
            "company_id": self.company_combo.currentData(),
            "gst_percent": self.gst_combo.currentData(),
            "invoice_no": self.invoice_edit.text().strip() or None,
            "voucher_no": self.voucher_edit.text().strip() or None,
        }

    def set_history_financial_year(self, year: dict | None):
        """Apply the navbar's view-only financial-year selection."""
        self._history_financial_year = dict(year) if year else None
        start, end = (year or {}).get("start_date"), (year or {}).get("end_date")
        if not start or not end:
            start, end = active_date_range()
        self.from_check.setChecked(True)
        self.to_check.setChecked(True)
        self.from_edit.setDate(QDate.fromString(start, "yyyy-MM-dd"))
        self.to_edit.setDate(QDate.fromString(end, "yyyy-MM-dd"))
        self._on_generate()

    # ------------------------------------------------------------------
    @staticmethod
    def _populate_table(table: QTableWidget, rows_values: list[tuple], *, right_from_col: int) -> None:
        align_right = Qt.AlignRight | Qt.AlignVCenter
        was_sorting = table.isSortingEnabled()
        table.setUpdatesEnabled(False)
        if was_sorting:
            table.setSortingEnabled(False)
        try:
            table.setRowCount(len(rows_values))
            for i, values in enumerate(rows_values):
                for col, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    if col >= right_from_col:
                        item.setTextAlignment(align_right)
                    table.setItem(i, col, item)
        finally:
            if was_sorting:
                table.setSortingEnabled(True)
            table.setUpdatesEnabled(True)

    def _render(self, report: dict):
        self._last_report = report
        from core.doc_formatter import format_document_number

        shop = report.get("shop_profile") or {}
        shop_gstin = (shop.get("shop_gstin") or "").strip()
        is_comp_mode = str(shop.get("gst_mode") or "").strip().upper() == "COMPOSITION"
        mode_tag = " [COMPOSITION]" if is_comp_mode else ""
        self._shop_gstin_lbl.setText(
            f"Shop GSTIN: {shop_gstin} ({shop.get('shop_state', '')}){mode_tag}"
            if shop_gstin
            else f"Shop GSTIN: Not set ({shop.get('shop_state', '')}){mode_tag}"
        )

        # 1. Purchase GST (Input)
        pur = report["purchase"]
        pur_rows = []
        for r in pur["rows"]:
            split_ok = bool(r.get("gst_split_recorded"))
            pur_rows.append((
                format_document_number(r["voucher_no"]),
                r["voucher_date"],
                r["invoice_no"] or "",
                r["invoice_date"] or "",
                r["supplier_name"] or "",
                r["item_name"] or "",
                r["company_name"] or "",
                r["batch_no"] or "",
                f"{r['pay_qty']:g}",
                f"{r['free_qty']:g}",
                _format_rate(r["gst_percent"]),
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}" if split_ok else "Not recorded",
                f"{r['sgst_amount']:,.2f}" if split_ok else "Not recorded",
                f"{r['igst_amount']:,.2f}" if split_ok else "Not recorded",
                f"{r['gst_amount']:,.2f}",
                f"{r['amount']:,.2f}",
            ))
        self._populate_table(self._table, pur_rows, right_from_col=8)
        ps = pur["summary"]
        eligible_gst = float(ps.get("eligible_gst", ps["total_gst"]) or 0.0)
        comp_gst = float(ps.get("composition_gst_amount", 0.0) or 0.0)
        if is_comp_mode or comp_gst > 0.0:
            self._pur_subtotal_lbl.setText(
                f"Bills: {ps['total_bills']} | Taxable: {ps['total_taxable']:,.2f} | "
                f"CGST: {ps['total_cgst']:,.2f} | SGST: {ps['total_sgst']:,.2f} | "
                f"IGST: {ps['total_igst']:,.2f} | Purchase GST (Cost): {ps['total_gst']:,.2f} | "
                f"Eligible ITC: {eligible_gst:,.2f}"
            )
        else:
            self._pur_subtotal_lbl.setText(
                f"Bills: {ps['total_bills']} | Taxable: {ps['total_taxable']:,.2f} | "
                f"CGST: {ps['total_cgst']:,.2f} | SGST: {ps['total_sgst']:,.2f} | "
                f"IGST: {ps['total_igst']:,.2f} | Total Input GST: {ps['total_gst']:,.2f}"
            )

        # 2. Sales GST (Output)
        sal = report["sales"]
        sal_rows = []
        for r in sal["rows"]:
            sal_rows.append((
                format_document_number(r["bill_no"]) if r["bill_no"] else "(Blank)",
                r["sale_date"],
                r["sale_type"] or "",
                r["b2b_or_b2c"],
                r["customer_name"] or "",
                r["customer_gstin"] or "",
                r["patient_name"] or "",
                r["item_name"] or "",
                r["company_name"] or "",
                r["batch_no"] or "",
                f"{r['sale_qty']:g}",
                _format_rate(r["gst_percent"]),
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}",
                f"{r['sgst_amount']:,.2f}",
                f"{r['igst_amount']:,.2f}",
                f"{r['total_gst_amount']:,.2f}",
                f"{r['amount']:,.2f}",
            ))
        self._populate_table(self._sales_table, sal_rows, right_from_col=10)
        ss = sal["summary"]
        self._sal_subtotal_lbl.setText(
            f"Bills: {ss['total_bills']} | Taxable: {ss['total_taxable']:,.2f} | "
            f"CGST: {ss['total_cgst']:,.2f} | SGST: {ss['total_sgst']:,.2f} | "
            f"IGST: {ss['total_igst']:,.2f} | Total Output GST: {ss['total_gst']:,.2f}"
        )

        # Legacy notices (honest counts, never mixed into totals)
        leg = sal["legacy_unrecorded"]
        if leg["unclassified_bill_count"] > 0:
            if leg["bill_count"] != leg["unclassified_bill_count"]:
                self._legacy_notice_lbl.setText(
                    f"GST not recorded (old bills): {leg['unclassified_bill_count']} bill(s) "
                    f"(Rs {leg['unclassified_total_amount']:,.2f}) excluded from GST totals"
                )
            else:
                self._legacy_notice_lbl.setText(
                    f"GST not recorded (old bills): {leg['bill_count']} bill(s) "
                    f"(Rs {leg['total_amount']:,.2f}) — excluded from GST totals"
                )
        else:
            self._legacy_notice_lbl.setText("GST not recorded (old bills): 0")

        if ps["unsplit_lines_count"] > 0:
            self._unsplit_notice_lbl.setText(
                f"Legacy purchase lines without CGST/SGST/IGST split: {ps['unsplit_lines_count']} "
                f"(Rs {ps['unsplit_gst_amount']:,.2f} GST shown as 'Not recorded')"
            )
        else:
            self._unsplit_notice_lbl.setText("All recorded Purchase & Sales GST splits up to date")

        # 3. Rate Summaries (0/5/12/18/28)
        self._render_rate_summary(pur["rate_summary"])
        s_rate_vals = [
            (
                f"{_format_rate(r['gst_percent'])}%",
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}",
                f"{r['sgst_amount']:,.2f}",
                f"{r['igst_amount']:,.2f}",
                f"{r['total_gst']:,.2f}",
            )
            for r in sal["rate_summary"]
        ]
        self._populate_table(self._sales_rate_table, s_rate_vals, right_from_col=1)

        comb_vals = [
            (
                f"{_format_rate(r['gst_percent'])}%",
                f"{r['input_taxable']:,.2f}",
                f"{r['input_total_gst']:,.2f}" + (" *" if r["input_has_unrecorded_split"] else ""),
                f"{r['output_taxable']:,.2f}",
                f"{r['output_total_gst']:,.2f}",
                f"{r['net_cgst']:,.2f}",
                f"{r['net_sgst']:,.2f}",
                f"{r['net_igst']:,.2f}",
                f"{r['net_gst']:,.2f}",
            )
            for r in report["rate_summary_combined"]
        ]
        self._populate_table(self._combined_rate_table, comb_vals, right_from_col=1)

        # 4. GSTR-1 B2B / B2C
        g1 = report["gstr1_summary"]
        self._gstr1_notice_lbl.setText(g1["notice"])
        self._b2b_container.setVisible(bool(g1["has_b2b"]))
        if g1["has_b2b"]:
            b2b_vals = [
                (
                    f"{_format_rate(r['gst_percent'])}%",
                    str(r["bill_count"]),
                    f"{r['taxable_amount']:,.2f}",
                    f"{r['cgst_amount']:,.2f}",
                    f"{r['sgst_amount']:,.2f}",
                    f"{r['igst_amount']:,.2f}",
                    f"{r['total_gst']:,.2f}",
                    f"{r['amount']:,.2f}",
                )
                for r in g1["b2b_rows"]
            ]
            self._populate_table(self._gstr1_b2b_table, b2b_vals, right_from_col=1)
            bp_vals = [
                (
                    r["customer_gstin"],
                    r["customer_name"],
                    f"{_format_rate(r['gst_percent'])}%",
                    str(r["bill_count"]),
                    f"{r['taxable_amount']:,.2f}",
                    f"{r['cgst_amount']:,.2f}",
                    f"{r['sgst_amount']:,.2f}",
                    f"{r['igst_amount']:,.2f}",
                    f"{r['total_gst']:,.2f}",
                )
                for r in g1["b2b_party_rows"]
            ]
            self._populate_table(self._gstr1_b2b_party_table, bp_vals, right_from_col=3)
        else:
            self._gstr1_b2b_table.setRowCount(0)
            self._gstr1_b2b_party_table.setRowCount(0)

        b2c_vals = [
            (
                f"{_format_rate(r['gst_percent'])}%",
                str(r["bill_count"]),
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}",
                f"{r['sgst_amount']:,.2f}",
                f"{r['igst_amount']:,.2f}",
                f"{r['total_gst']:,.2f}",
                f"{r['amount']:,.2f}",
            )
            for r in g1["b2c_rows"]
        ]
        self._populate_table(self._gstr1_b2c_table, b2c_vals, right_from_col=1)

        # 5. Credit & Debit Notes
        cn = report["credit_notes"]
        dn = report["debit_notes"]
        note_rows = []
        for r in cn["rows"] + dn["rows"]:
            note_rows.append((
                r["note_type"],
                format_document_number(r["voucher_no"]),
                r["voucher_date"],
                r["party_name"] or "",
                r.get("party_gstin") or "",
                r["item_name"] or "",
                r["batch_no"] or "",
                f"{r['qty']:g}",
                _format_rate(r["gst_percent"]),
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}",
                f"{r['sgst_amount']:,.2f}",
                f"{r['igst_amount']:,.2f}",
                f"{r['total_gst_amount']:,.2f}",
                f"{r['amount']:,.2f}",
            ))
        self._populate_table(self._notes_table, note_rows, right_from_col=7)
        cns = cn["summary"]
        dns = dn["summary"]
        self._notes_summary_lbl.setText(
            f"Credit Notes (Output Reversal): {cns['total_notes']} (GST {cns['total_gst']:,.2f}) | "
            f"Debit Notes (Input Reversal): {dns['total_notes']} (GST {dns['total_gst']:,.2f})"
        )

        # 5b. HSN Summary
        hsn = report.get("hsn_summary") or GSTReportDAO.build_hsn_summary(
            purchase_rows=pur["rows"],
            sales_rows=sal["rows"],
            credit_note_rows=cn["rows"],
            debit_note_rows=dn["rows"],
        )
        hsn_rows = [
            (
                r["hsn_display"],
                r["type"],
                r["uqc"],
                f"{r['total_qty']:g}",
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}" + ("*" if r.get("has_unrecorded_split") else ""),
                f"{r['sgst_amount']:,.2f}" + ("*" if r.get("has_unrecorded_split") else ""),
                f"{r['igst_amount']:,.2f}" + ("*" if r.get("has_unrecorded_split") else ""),
                f"{r['total_gst']:,.2f}",
                f"{r['total_value']:,.2f}",
            )
            for r in hsn["rows"]
        ]
        self._populate_table(self._hsn_table, hsn_rows, right_from_col=3)
        ht = hsn["totals"]
        self._hsn_summary_lbl.setText(
            f"Groups: {len(hsn['rows'])} | Qty: {ht['total_qty']:g} | "
            f"Taxable: {ht['taxable_amount']:,.2f} | Total GST: {ht['total_gst']:,.2f}"
        )

        # 6. Net Payable & Purchase Summary Bars
        np_d = report["net_payable"]
        self._net_labels["output"].setText(
            f"Net Output: {np_d['net_output']['total_gst']:,.2f}"
        )
        self._net_labels["input"].setText(
            f"Net Input: {np_d['net_input']['total_gst']:,.2f}"
        )
        self._net_labels["cgst"].setText(f"Net CGST: {np_d['cgst']:,.2f}")
        self._net_labels["sgst"].setText(f"Net SGST: {np_d['sgst']:,.2f}")
        self._net_labels["igst"].setText(f"Net IGST: {np_d['igst']:,.2f}")
        self._net_labels["total"].setText(f"Net Payable: {np_d['total']:,.2f}")

        self._summary_labels["bills"].setText(f"Bills: {ps['total_bills']}")
        self._summary_labels["lines"].setText(f"Items: {ps['total_lines']}")
        self._summary_labels["taxable"].setText(
            f"Taxable: {ps['total_taxable']:,.2f}"
        )
        self._summary_labels["gst"].setText(f"GST: {ps['total_gst']:,.2f}")
        self._summary_labels["discount"].setText(
            f"Discount: {ps['total_bill_discount']:,.2f}"
        )
        self._summary_labels["net"].setText(f"Net: {ps['total_net']:,.2f}")

    def _render_rate_summary(self, rate_summary: list[dict]):
        vals = [
            (
                f"{_format_rate(r['gst_percent'])}%",
                f"{r['taxable_amount']:,.2f}",
                f"{r['cgst_amount']:,.2f}" if not r.get("has_unrecorded_split") else f"{r['cgst_amount']:,.2f}*",
                f"{r['sgst_amount']:,.2f}" if not r.get("has_unrecorded_split") else f"{r['sgst_amount']:,.2f}*",
                f"{r['igst_amount']:,.2f}" if not r.get("has_unrecorded_split") else f"{r['igst_amount']:,.2f}*",
                f"{r['gst_amount']:,.2f}",
            )
            for r in rate_summary
        ]
        self._populate_table(self._rate_table, vals, right_from_col=1)

    def _on_generate(self):
        try:
            filters = self._current_filters()
            report = GSTReportDAO.get_full_gst_report(**filters)
            self._render(report)
        except Exception as e:
            QMessageBox.critical(
                self, "Error", f"Failed to generate GST Report:\n{e}"
            )

    def _on_export_excel(self):
        report = self._last_report or GSTReportDAO.get_full_gst_report(**self._current_filters())
        path, _ = QFileDialog.getSaveFileName(
            self, "Export GST Report to Excel", "GST_Report.xlsx", "Excel Files (*.xlsx)"
        )
        if not path:
            return
        try:
            GSTReportDAO.export_gst_report_excel(report, path)
            QMessageBox.information(self, "Exported", f"GST Report exported to:\n{path}")
        except Exception as e:
            QMessageBox.critical(self, "Export Error", f"Failed to export Excel:\n{e}")

    def _on_export_csv(self):
        report = self._last_report or GSTReportDAO.get_full_gst_report(**self._current_filters())
        path, _ = QFileDialog.getSaveFileName(
            self, "Export GST Report to CSV", "GST_Report.csv", "CSV Files (*.csv)"
        )
        if not path:
            return
        try:
            GSTReportDAO.export_gst_report_csv(report, path)
            QMessageBox.information(self, "Exported", f"GST Report exported to:\n{path}")
        except Exception as e:
            QMessageBox.critical(self, "Export Error", f"Failed to export CSV:\n{e}")

    # ------------------------------------------------------------------
    def _selected_period_ym(self) -> str:
        return self.period_month_edit.date().toString("yyyy-MM")

    def set_period_month(self, period_ym: str) -> None:
        qdate = QDate.fromString(f"{period_ym}-01", "yyyy-MM-dd")
        if qdate.isValid():
            self.period_month_edit.setDate(qdate)
        self._refresh_period_status()

    def _style_period_badge(self, *, is_filed: bool) -> None:
        p = palette()
        border = p["border"]
        if is_filed:
            fg = p.get("warning", "#b45309")
            bg = p["surface_alt"]
        else:
            fg = p.get("accent", p["text"])
            bg = p["bg"]
        self.period_status_badge.setStyleSheet(
            f"color: {fg}; background-color: {bg}; border: 1px solid {border};"
            f"border-radius: 3px; padding: 2px 10px;"
            f"font-size: {TYPE_HINT}px; font-weight: bold; font-family: {FONT_FAMILY};"
        )

    def _refresh_period_status(self) -> None:
        ym = self._selected_period_ym()
        status_info = get_period_status(ym)
        is_filed = str(status_info.get("status") or "").upper() == STATUS_FILED
        if is_filed:
            filed_at = str(status_info.get("filed_at") or "").strip()
            filed_date = filed_at[:10] if filed_at else ""
            filed_by = str(status_info.get("filed_by") or "").strip() or auth.ROLE_ADMIN
            if filed_date:
                badge_text = f"FILED ({filed_date}, {filed_by})"
            else:
                badge_text = f"FILED ({filed_by})"
        else:
            badge_text = "OPEN"
        self.period_status_badge.setText(badge_text)
        self._style_period_badge(is_filed=is_filed)

        is_admin = auth.session.is_admin()
        self.mark_filed_btn.setVisible(is_admin)
        self.unfile_period_btn.setVisible(is_admin)
        self.mark_filed_btn.setEnabled(is_admin and not is_filed)
        self.unfile_period_btn.setEnabled(is_admin and is_filed)

    def refresh_permissions(self) -> None:
        self._refresh_period_status()

    def _on_mark_period_filed(self) -> None:
        if not auth.session.is_admin():
            QMessageBox.warning(
                self,
                "Permission denied",
                "Owner (ADMIN) permission required to mark a GST period as Filed.",
            )
            return
        ym = self._selected_period_ym()
        reply = QMessageBox.question(
            self,
            "Mark GST Period Filed",
            f"Mark GST period {ym} as Filed?\n\n"
            "Bills, purchases, and notes in this month will be locked against "
            "edit, delete, and backdated entry. Future adjustments must be "
            "recorded via Credit/Debit Note in the current open month.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            mark_period_filed(ym, actor=auth.session.user)
            self._refresh_period_status()
            QMessageBox.information(
                self,
                "GST Period Filed",
                f"GST period {ym} is now marked Filed and locked.",
            )
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc))
        except Exception as exc:
            QMessageBox.critical(
                self, "Error", f"Failed to mark period {ym} as Filed:\n{exc}"
            )

    def _on_unfile_period(self) -> None:
        if not auth.session.is_admin():
            QMessageBox.warning(
                self,
                "Permission denied",
                "Owner (ADMIN) permission required to unfile a GST period.",
            )
            return
        ym = self._selected_period_ym()
        dlg = UnfileReasonDialog(ym, parent=self)
        if dlg.exec() != QDialog.Accepted:
            return
        reason = dlg.reason()
        if not reason:
            QMessageBox.warning(
                self,
                "Unfile Reason Required",
                "Please enter a non-empty reason before unfiling this GST period.",
            )
            return
        try:
            unfile_period(ym, reason=reason, actor=auth.session.user)
            self._refresh_period_status()
            QMessageBox.information(
                self,
                "GST Period Unfiled",
                f"GST period {ym} has been re-opened and logged in the audit log.",
            )
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc))
        except ValueError as exc:
            QMessageBox.warning(self, "Validation", str(exc))
        except Exception as exc:
            QMessageBox.critical(
                self, "Error", f"Failed to unfile period {ym}:\n{exc}"
            )

    # ------------------------------------------------------------------
    def _on_refresh(self):
        self._load_filter_options()
        self._refresh_period_status()
        self._on_generate()

    def _on_clear(self):
        self.from_check.setChecked(False)
        self.to_check.setChecked(False)
        self.supplier_combo.setCurrentIndex(0)
        self.customer_combo.setCurrentIndex(0)
        self.company_combo.setCurrentIndex(0)
        self.item_combo.setCurrentIndex(0)
        self.gst_combo.setCurrentIndex(0)
        self.invoice_edit.clear()
        self.voucher_edit.clear()
        self._on_generate()
