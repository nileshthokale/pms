"""Daily Profit Calculation Screen.

Calculates actual medicine purchase cost per tablet/unit accounting for
free quantities and purchase discounts, then computes profit on quantities sold.

Adheres strictly to the formula:
- Net Purchase Cost = (Paid Quantity × Purchase Rate) − Purchase Discount
- Total Quantity Received = Paid Quantity + Free Quantity
- Actual Net Purchase Cost Per Tablet = Net Purchase Cost ÷ Total Quantity Received
- Profit Per Tablet = Actual Selling Rate − Actual Net Purchase Cost
- Total Profit = Total Net Sales − Total Purchase Cost of Sold Quantity
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from PySide6.QtCore import QDate, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database.sales_reports_dao import SalesReportsDAO
from ui import components as ui
from screens.sales_reports import paginate_sales_blocks
from ui.crystal_report_viewer import (
    BlockKind,
    ReportBlock,
    ReportHeaderData,
    ReportPage,
    fmt_date_dash,
    get_default_store_identity,
    print_or_export_report_pages,
)
from ui.theme import theme_manager


def palette() -> Dict[str, Any]:
    return theme_manager.palette()


class DailyProfitCostReportWidget(QWidget):
    """Wide tabular profit calculation view with actual purchase cost per tablet."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._pages: List[ReportPage] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # ── 1. Filter Strip ──────────────────────────────────────────
        filter_box = QFrame()
        filter_box.setObjectName("FilterBox")
        fb_layout = QVBoxLayout(filter_box)
        fb_layout.setContentsMargins(8, 8, 8, 8)
        fb_layout.setSpacing(8)

        # Row 1: Filters (From, To, Medicine, Company)
        row1 = QHBoxLayout()
        row1.setSpacing(10)

        row1.addWidget(QLabel("From Date:"))
        self.from_date_edit = QDateEdit()
        self.from_date_edit.setDisplayFormat("dd/MM/yyyy")
        self.from_date_edit.setCalendarPopup(True)
        self.from_date_edit.setDate(QDate.currentDate())
        row1.addWidget(self.from_date_edit)

        row1.addWidget(QLabel("To Date:"))
        self.to_date_edit = QDateEdit()
        self.to_date_edit.setDisplayFormat("dd/MM/yyyy")
        self.to_date_edit.setCalendarPopup(True)
        self.to_date_edit.setDate(QDate.currentDate())
        row1.addWidget(self.to_date_edit)

        row1.addWidget(QLabel("Medicine:"))
        self.item_combo = QComboBox()
        self.item_combo.setMinimumWidth(180)
        self.item_combo.setEditable(True)
        self.item_combo.setInsertPolicy(QComboBox.NoInsert)
        ui.style_combo(self.item_combo)
        row1.addWidget(self.item_combo)

        row1.addWidget(QLabel("Company:"))
        self.company_combo = QComboBox()
        self.company_combo.setMinimumWidth(180)
        self.company_combo.setEditable(True)
        self.company_combo.setInsertPolicy(QComboBox.NoInsert)
        ui.style_combo(self.company_combo)
        row1.addWidget(self.company_combo)

        row1.addStretch()
        fb_layout.addLayout(row1)

        # Row 2: Action Buttons
        row2 = QHBoxLayout()
        row2.setSpacing(8)

        self.btn_search = QPushButton("Search")
        self.btn_search.clicked.connect(self.load_data)
        row2.addWidget(self.btn_search)

        self.btn_clear = QPushButton("Clear")
        self.btn_clear.clicked.connect(self.clear_filters)
        row2.addWidget(self.btn_clear)

        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.clicked.connect(self.load_data)
        row2.addWidget(self.btn_refresh)

        self.btn_export = QPushButton("Export CSV")
        self.btn_export.clicked.connect(self.export_csv)
        row2.addWidget(self.btn_export)

        self.btn_print = QPushButton("Print")
        self.btn_print.setEnabled(False)
        self.btn_print.clicked.connect(self.print_report)
        row2.addWidget(self.btn_print)

        row2.addStretch()
        fb_layout.addLayout(row2)

        root.addWidget(filter_box)

        # Populate combos
        self._populate_filter_lookups()

        # ── 2. Table Widget ──────────────────────────────────────────
        self.table = QTableWidget()
        headers = [
            "Date",
            "Total Net Sales",
            "Total Purchase Cost of Sold Quantity",
            "Total Profit",
        ]
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        root.addWidget(self.table, 1)

        # ── 3. Summary Strip ─────────────────────────────────────────
        self.lbl_summary = QLabel("Ready")
        self.lbl_summary.setStyleSheet("font-weight: bold; font-size: 13px; padding: 4px;")
        root.addWidget(self.lbl_summary)

        self.refresh_theme()

    def _populate_filter_lookups(self):
        """Populate medicine and company combos from database masters."""
        # Items
        self.item_combo.clear()
        self.item_combo.addItem("-- All Medicines --", None)
        try:
            seen_ids = set()
            for it in SalesReportsDAO.get_filter_items():
                item_id = it.get("id")
                if item_id is None or item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                unit = (it.get("unit_name") or "").strip()
                item_label = f"{it['item_name']} ({unit})" if unit else it["item_name"]
                comp = it.get('company_code') or it.get('company_name')
                disp = f"{item_label} ({comp})" if comp else item_label
                self.item_combo.addItem(disp, item_id)
        except Exception:
            pass
        if self.item_combo.completer():
            self.item_combo.completer().setFilterMode(Qt.MatchStartsWith)

        # Companies
        self.company_combo.clear()
        self.company_combo.addItem("-- All Companies --", None)
        try:
            for c in SalesReportsDAO.get_filter_companies():
                self.company_combo.addItem(c["company_name"], c["id"])
        except Exception:
            pass
        if self.company_combo.completer():
            self.company_combo.completer().setFilterMode(Qt.MatchStartsWith)

    def clear_filters(self):
        """Reset date range and combo filters to default."""
        self.from_date_edit.setDate(QDate.currentDate())
        self.to_date_edit.setDate(QDate.currentDate())
        self.item_combo.setCurrentIndex(0)
        self.company_combo.setCurrentIndex(0)
        self.table.setRowCount(0)
        self._pages = []
        self.btn_print.setEnabled(False)
        self.lbl_summary.setText("Filters cleared. Ready.")

    def load_data(self):
        """Query actual purchase cost and sales profit for selected criteria."""
        from_iso = self.from_date_edit.date().toString("yyyy-MM-dd")
        to_iso = self.to_date_edit.date().toString("yyyy-MM-dd")
        if from_iso > to_iso:
            QMessageBox.warning(self, "Invalid Range", "From Date cannot be later than To Date.")
            return

        item_id = self.item_combo.currentData()
        company_id = self.company_combo.currentData()

        data = SalesReportsDAO.get_daily_profit_cost_calculation(
            from_iso, to_iso, item_id=item_id, company_id=company_id
        )
        rows = data.get("rows", [])
        totals = data.get("summary", {})
        daily_rows = data.get("daily_rows", [])

        if not rows:
            self.table.setRowCount(0)
            self.lbl_summary.setText("No sales records found for the selected period.")
            self._pages = []
            self.btn_print.setEnabled(False)
            return

        is_multi_day = from_iso != to_iso

        if is_multi_day:
            # Multi-day selected: show every day's data row-wise, and total in the last row
            row_count = len(daily_rows) + 1
            self.table.setRowCount(row_count)

            for i, day in enumerate(daily_rows):
                d_item = QTableWidgetItem(fmt_date_dash(day["date"]))
                d_item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(i, 0, d_item)

                s_item = QTableWidgetItem(f"{float(day['total_net_sales']):,.2f}")
                s_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(i, 1, s_item)

                c_item = QTableWidgetItem(f"{float(day['total_purchase_cost']):,.2f}")
                c_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(i, 2, c_item)

                p_item = QTableWidgetItem(f"{float(day['total_profit']):,.2f}")
                p_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                day_cnr = int(day.get("cost_not_recorded_count") or 0)
                if day_cnr > 0:
                    p_item.setToolTip(
                        f"{day_cnr} item(s) — cost not recorded (excluded from profit)"
                    )
                self.table.setItem(i, 3, p_item)

            # Last Row: Total of all days
            tot_row_idx = len(daily_rows)
            t_label = QTableWidgetItem("Total :")
            t_label.setTextAlignment(Qt.AlignCenter)
            t_label.setFont(QFont("Segoe UI", 10, QFont.Bold))
            self.table.setItem(tot_row_idx, 0, t_label)

            tot_sales = QTableWidgetItem(f"{float(totals.get('total_net_sales', 0.0)):,.2f}")
            tot_sales.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tot_sales.setFont(QFont("Segoe UI", 10, QFont.Bold))
            self.table.setItem(tot_row_idx, 1, tot_sales)

            tot_cost = QTableWidgetItem(f"{float(totals.get('total_purchase_cost', 0.0)):,.2f}")
            tot_cost.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tot_cost.setFont(QFont("Segoe UI", 10, QFont.Bold))
            self.table.setItem(tot_row_idx, 2, tot_cost)

            cnr_total = int(totals.get("cost_not_recorded_count") or 0)
            tot_prof = QTableWidgetItem(f"{float(totals.get('total_profit', 0.0)):,.2f}")
            tot_prof.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tot_prof.setFont(QFont("Segoe UI", 10, QFont.Bold))
            if cnr_total > 0:
                tot_prof.setToolTip(
                    f"{cnr_total} item(s) — cost not recorded (excluded from profit)"
                )
            self.table.setItem(tot_row_idx, 3, tot_prof)
            self.table.setRowHeight(tot_row_idx, 32)

            summary_text = (
                f"Days: {len(daily_rows)}  |  "
                f"Records: {len(rows)}  |  "
                f"Total Net Sales: ₹{totals.get('total_net_sales', 0.0):,.2f}  |  "
                f"Total Purchase Cost: ₹{totals.get('total_purchase_cost', 0.0):,.2f}  |  "
                f"Total Profit: ₹{totals.get('total_profit', 0.0):,.2f}"
            )
            if cnr_total > 0:
                summary_text += f"  |  Cost not recorded: {cnr_total}"
            self.lbl_summary.setText(summary_text)
        else:
            # Single day entered: show total row for that day
            self.table.setRowCount(1)
            date_str = fmt_date_dash(from_iso)

            d_item = QTableWidgetItem(date_str)
            d_item.setTextAlignment(Qt.AlignCenter)
            d_item.setFont(QFont("Segoe UI", 10, QFont.Bold))
            d_item.setToolTip(f"Consolidated total for {date_str} ({len(rows)} items sold)")
            self.table.setItem(0, 0, d_item)

            tot_sales = QTableWidgetItem(f"{float(totals.get('total_net_sales', 0.0)):,.2f}")
            tot_sales.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tot_sales.setFont(QFont("Segoe UI", 10, QFont.Bold))
            self.table.setItem(0, 1, tot_sales)

            tot_cost = QTableWidgetItem(f"{float(totals.get('total_purchase_cost', 0.0)):,.2f}")
            tot_cost.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tot_cost.setFont(QFont("Segoe UI", 10, QFont.Bold))
            self.table.setItem(0, 2, tot_cost)

            cnr_total = int(totals.get("cost_not_recorded_count") or 0)
            tot_prof = QTableWidgetItem(f"{float(totals.get('total_profit', 0.0)):,.2f}")
            tot_prof.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tot_prof.setFont(QFont("Segoe UI", 10, QFont.Bold))
            if cnr_total > 0:
                tot_prof.setToolTip(
                    f"{cnr_total} item(s) — cost not recorded (excluded from profit)"
                )
            self.table.setItem(0, 3, tot_prof)
            self.table.setRowHeight(0, 36)

            summary_text = (
                f"Date: {date_str}  |  "
                f"Records: {len(rows)}  |  "
                f"Total Net Sales: ₹{totals.get('total_net_sales', 0.0):,.2f}  |  "
                f"Total Purchase Cost: ₹{totals.get('total_purchase_cost', 0.0):,.2f}  |  "
                f"Total Profit: ₹{totals.get('total_profit', 0.0):,.2f}"
            )
            if cnr_total > 0:
                summary_text += f"  |  Cost not recorded: {cnr_total}"
            self.lbl_summary.setText(summary_text)

        self._pages = self._build_report_pages(rows, totals, from_iso, to_iso, daily_rows)
        self.btn_print.setEnabled(bool(rows))

    def print_report(self):
        if not self._pages:
            return
        print_or_export_report_pages(self._pages, parent=self)

    def _build_report_pages(
        self,
        rows: List[dict],
        totals: dict,
        from_iso: str,
        to_iso: str,
        daily_rows: Optional[List[dict]] = None,
    ) -> List[ReportPage]:
        """Build printable report pages matching on-screen multi-day or single-day view."""
        store_name, store_address = get_default_store_identity()
        is_multi_day = from_iso != to_iso
        date_str = (
            f"From: {fmt_date_dash(from_iso)} To: {fmt_date_dash(to_iso)}"
            if is_multi_day
            else f"Date: {fmt_date_dash(from_iso)}"
        )
        cnr_total = int(totals.get("cost_not_recorded_count") or 0)
        line3 = (
            f"Total Net Sales: ₹{float(totals.get('total_net_sales', 0.0) or 0.0):,.2f}  |  "
            f"Total Purchase Cost: ₹{float(totals.get('total_purchase_cost', 0.0) or 0.0):,.2f}  |  "
            f"Total Profit: ₹{float(totals.get('total_profit', 0.0) or 0.0):,.2f}"
        )
        if cnr_total > 0:
            line3 += f"  |  Cost not recorded: {cnr_total}"
        header = ReportHeaderData(
            store_name=store_name,
            store_address=store_address,
            header_line_1="DAILY PROFIT CALCULATION",
            header_line_2=date_str,
            header_line_3=line3,
        )

        cols = [
            "Date",
            "Total Net Sales",
            "Total Purchase Cost of Sold Quantity",
            "Total Profit",
        ]
        # Sums to CONTENT_WIDTH_LANDSCAPE (1053.0)
        widths = [200.0, 284.0, 284.0, 285.0]
        aligns = ["center", "right", "right", "right"]

        table_header_block = ReportBlock(
            kind=BlockKind.TABLE_HEADER,
            height=24.0,
            data={"columns": cols, "widths": widths, "aligns": aligns},
        )
        blocks: List[ReportBlock] = [table_header_block]

        if not rows:
            blocks.append(
                ReportBlock(
                    kind=BlockKind.EMPTY,
                    height=32.0,
                    data={"message": "No sales records found for the selected period and criteria."},
                )
            )
        elif is_multi_day and daily_rows:
            for day in daily_rows:
                cells = [
                    fmt_date_dash(day["date"]),
                    f"{float(day['total_net_sales']):,.2f}",
                    f"{float(day['total_purchase_cost']):,.2f}",
                    f"{float(day['total_profit']):,.2f}",
                ]
                blocks.append(
                    ReportBlock(
                        kind=BlockKind.DATA_ROW,
                        height=18.0,
                        data={"cells": cells, "widths": widths, "aligns": aligns},
                    )
                )

            custom_cells = [
                {"width": widths[0], "text": "Total :", "align": "center", "is_bold": True},
                {"width": widths[1], "text": f"{float(totals.get('total_net_sales', 0.0)):,.2f}", "align": "right", "is_bold": True},
                {"width": widths[2], "text": f"{float(totals.get('total_purchase_cost', 0.0)):,.2f}", "align": "right", "is_bold": True},
                {"width": widths[3], "text": f"{float(totals.get('total_profit', 0.0)):,.2f}", "align": "right", "is_bold": True},
            ]
            blocks.append(
                ReportBlock(
                    kind=BlockKind.GRAND_TOTAL,
                    height=24.0,
                    data={"custom_cells": custom_cells},
                )
            )
        else:
            custom_cells = [
                {"width": widths[0], "text": fmt_date_dash(from_iso), "align": "center", "is_bold": True},
                {"width": widths[1], "text": f"{float(totals.get('total_net_sales', 0.0)):,.2f}", "align": "right", "is_bold": True},
                {"width": widths[2], "text": f"{float(totals.get('total_purchase_cost', 0.0)):,.2f}", "align": "right", "is_bold": True},
                {"width": widths[3], "text": f"{float(totals.get('total_profit', 0.0)):,.2f}", "align": "right", "is_bold": True},
            ]
            blocks.append(
                ReportBlock(
                    kind=BlockKind.GRAND_TOTAL,
                    height=24.0,
                    data={"custom_cells": custom_cells},
                )
            )

        if cnr_total > 0:
            blocks.append(
                ReportBlock(
                    kind=BlockKind.SUMMARY_BOX,
                    height=22.0,
                    data={
                        "text": (
                            f"Cost not recorded: {cnr_total} item(s) excluded from profit "
                            f"(sales ₹{float(totals.get('cost_not_recorded_sales', 0.0) or 0.0):,.2f})"
                        )
                    },
                )
            )

        return paginate_sales_blocks(
            header, blocks, table_header_block, orientation="landscape"
        )

    def export_csv(self):
        if self.table.rowCount() == 0:
            QMessageBox.information(self, "Export CSV", "No data to export.")
            return

        path, _ = QFileDialog.getSaveFileName(
            self, "Export Daily Profit Calculation", "daily_profit_calculation.csv", "CSV Files (*.csv)"
        )
        if not path:
            return

        lines = []
        headers = [self.table.horizontalHeaderItem(c).text() for c in range(self.table.columnCount())]
        lines.append(",".join(f'"{h}"' for h in headers))

        for r in range(self.table.rowCount()):
            row_vals = []
            for c in range(self.table.columnCount()):
                item = self.table.item(r, c)
                row_vals.append(f'"{item.text() if item else ""}"')
            lines.append(",".join(row_vals))

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            QMessageBox.information(self, "Export", f"File saved:\n{path}")
        except Exception as exc:
            QMessageBox.warning(self, "Error", f"Failed to export CSV: {exc}")

    def refresh_theme(self):
        p = palette()
        is_dark = p.get("mode") == "dark" or p.get("bg", "").lower() in ("#1e1e1e", "#121212", "#222222")
        self.setStyleSheet(f"background-color: {p['bg']}; color: {p['text']}; font-family: 'Segoe UI';")
        self.table.setStyleSheet(
            f"QTableWidget {{ background-color: {p['surface']}; color: {p['text']}; gridline-color: {p['border']}; border: 1px solid {p['border']}; }}"
            f"QHeaderView::section {{ background-color: {'#2A2A2A' if is_dark else '#E8EEF5'}; color: {p['text']}; font-weight: bold; border: 1px solid {p['border']}; padding: 4px; }}"
        )
        self.btn_search.setStyleSheet(
            f"QPushButton {{ background-color: #1B5299; color: white; border: none; border-radius: 3px; padding: 6px 14px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: #2669B8; }}"
        )
        self.btn_clear.setStyleSheet(
            f"QPushButton {{ background-color: {p['border']}; color: {p['text']}; border: none; border-radius: 3px; padding: 6px 14px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {p['text_dim']}; color: white; }}"
        )
        self.btn_refresh.setStyleSheet(
            f"QPushButton {{ background-color: {p['border']}; color: {p['text']}; border: none; border-radius: 3px; padding: 6px 14px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {p['text_dim']}; color: white; }}"
        )
        self.btn_export.setStyleSheet(
            f"QPushButton {{ background-color: {p['border']}; color: {p['text']}; border: none; border-radius: 3px; padding: 6px 14px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {p['text_dim']}; color: white; }}"
        )
        self.btn_print.setStyleSheet(
            f"QPushButton {{ background-color: #1B5299; color: white; border: none; border-radius: 3px; padding: 6px 14px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: #2669B8; }}"
            f"QPushButton:disabled {{ background-color: {'#404040' if is_dark else '#A0B8D0'}; color: {'#707070' if is_dark else '#E0E8F0'}; }}"
        )


class DailyProfitCalculationReportPage(QWidget):
    """Daily Profit Calculation Report Page embedded in MainWindow stack."""

    close_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.window_title_text = "Daily Profit Calculation"
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Title bar
        title_bar = QFrame()
        title_bar.setFixedHeight(32)
        title_bar.setStyleSheet(
            "QFrame { background-color: #1B5299; border-bottom: 1px solid #0E356A; }"
            "QLabel { color: #FFFFFF; font-size: 13px; font-weight: bold; font-family: 'Segoe UI'; }"
            "QPushButton { background: transparent; color: #FFFFFF; font-size: 14px; font-weight: bold; border: none; width: 28px; height: 28px; }"
            "QPushButton:hover { background-color: #E81123; }"
        )
        tb_layout = QHBoxLayout(title_bar)
        tb_layout.setContentsMargins(10, 0, 4, 0)
        lbl_title = QLabel("Daily Profit Calculation")
        tb_layout.addWidget(lbl_title)
        tb_layout.addStretch()

        btn_close = QPushButton("✕")
        btn_close.setToolTip("Close")
        btn_close.clicked.connect(self.close_requested.emit)
        tb_layout.addWidget(btn_close)
        root.addWidget(title_bar)

        self.widget = DailyProfitCostReportWidget(self)
        root.addWidget(self.widget, 1)

    def set_history_financial_year(self, year: Optional[Dict]):
        if year:
            s_date = year.get("start_date")
            e_date = year.get("end_date")
            if s_date:
                self.widget.from_date_edit.setDate(QDate.fromString(s_date, "yyyy-MM-dd"))
            if e_date:
                self.widget.to_date_edit.setDate(QDate.fromString(e_date, "yyyy-MM-dd"))

    def refresh_theme(self):
        self.widget.refresh_theme()


class DailyProfitCostCalculationDialog(QDialog):
    """Separate wide dialog for Daily Profit Calculation."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("Daily Profit Calculation")
        self.resize(1300, 680)
        self.setMinimumSize(1000, 500)
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.widget = DailyProfitCostReportWidget(self)
        root.addWidget(self.widget)
        self.widget.load_data()
