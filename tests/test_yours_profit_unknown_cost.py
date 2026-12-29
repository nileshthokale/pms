"""Focused tests for Point 2: Yours Profit When Cost Unknown.

Runs strictly against an isolated temporary SQLite database via ``PHARMACY_DB``.
``data/pharmacy.db`` is never opened or modified.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QDate
from PySide6.QtWidgets import QApplication

_app = QApplication.instance() or QApplication([])

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.connection import get_connection, init_database
from database.doctor_reports_dao import DoctorReportsDAO
from database.sales_reports_dao import SalesReportsDAO
from screens.counter_sale import (
    CounterSalePage,
    _BillItemRow,
    _UNKNOWN_COST_DISPLAY,
    _UNKNOWN_COST_TOOLTIP,
    _compute_bill_profit_summary,
    _compute_bill_savings_and_profit,
    _compute_line_profit,
)
from screens.daily_profit_calculation import DailyProfitCostReportWidget
from screens.doctor_reports import DoctorwiseItemSalePage
from screens.sales_reports import DailyProfitItemwisePage
from ui.crystal_report_viewer import BlockKind


def _make_row(
    *,
    item_id: int = 1,
    item_name: str = "Test Med",
    stock_batch_id: int = 0,
    pack_size: str = "10",
    mrp: float = 100.0,
    sale_qty: float = 10.0,
    amount: float = 100.0,
    net_rate: float | None = 0.0,
    purchase_rate: float | None = 0.0,
) -> _BillItemRow:
    return _BillItemRow(
        item_id=item_id,
        item_name=item_name,
        stock_batch_id=stock_batch_id,
        pack_size=pack_size,
        location="A1",
        batch_no="B1",
        expiry="12/2028",
        mrp=mrp,
        sale_qty=sale_qty,
        discount_amount=0.0,
        amount=amount,
        net_rate=net_rate,  # type: ignore[arg-type]
        purchase_rate=purchase_rate,  # type: ignore[arg-type]
    )


class TestYoursProfitUnknownCost(unittest.TestCase):
    _DB_PATH: str = ""
    _previous_db: str | None = None

    @classmethod
    def setUpClass(cls):
        fd, cls._DB_PATH = tempfile.mkstemp(prefix="pharmacy_yours_profit_", suffix=".db")
        os.close(fd)
        cls._previous_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = cls._DB_PATH
        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_financial_year_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        ensure_system_ledgers()
        cls._seed_report_data()

    @classmethod
    def tearDownClass(cls):
        if cls._previous_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = cls._previous_db
        try:
            if cls._DB_PATH and os.path.exists(cls._DB_PATH):
                os.unlink(cls._DB_PATH)
        except OSError:
            pass

    @classmethod
    def _seed_report_data(cls):
        today = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        cls.today = today
        cls.yesterday = yesterday

        conn = get_connection()
        try:
            conn.execute("INSERT INTO companies (id, company_name, short_name) VALUES (1, 'Acme Pharma', 'ACM')")
            conn.execute("INSERT INTO units (id, unit_name) VALUES (1, 'TAB')")
            conn.execute("INSERT INTO doctors (id, doctor_name) VALUES (1, 'Dr. Alpha')")
            conn.execute("INSERT INTO suppliers (id, supplier_name) VALUES (1, 'Main Supplier')")

            # Item 1: Known cost (via stock_batch net_rate=80, purchase_rate=75, pack_size=10)
            conn.execute(
                """
                INSERT INTO items (id, item_name, company_id, unit_id, pack_size, rate, mrp, tax_structure)
                VALUES (1, 'KnownCostTab', 1, 1, '10', 75.0, 100.0, 'GST 12%')
                """
            )
            conn.execute(
                """
                INSERT INTO stock_batches (id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty)
                VALUES (1, 1, 'KB1', '12/2028', '10', 100.0, 75.0, 80.0, 100.0)
                """
            )

            # Item 2: Unknown cost (net_rate=0, purchase_rate=0, item.rate=0, no purchase invoice)
            conn.execute(
                """
                INSERT INTO items (id, item_name, company_id, unit_id, pack_size, rate, mrp, tax_structure)
                VALUES (2, 'UnknownCostTab', 1, 1, '10', 0.0, 150.0, 'GST 12%')
                """
            )
            conn.execute(
                """
                INSERT INTO stock_batches (id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty)
                VALUES (2, 2, 'UB1', '12/2028', '10', 150.0, 0.0, 0.0, 100.0)
                """
            )

            # Item 3: Mixed item (1 known-cost batch + 1 unknown-cost batch)
            conn.execute(
                """
                INSERT INTO items (id, item_name, company_id, unit_id, pack_size, rate, mrp, tax_structure)
                VALUES (3, 'MixedCostTab', 1, 1, '10', 0.0, 100.0, 'GST 12%')
                """
            )
            conn.execute(
                """
                INSERT INTO stock_batches (id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty)
                VALUES (3, 3, 'MB_OK', '12/2028', '10', 100.0, 70.0, 70.0, 100.0)
                """
            )
            conn.execute(
                """
                INSERT INTO stock_batches (id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty)
                VALUES (4, 3, 'MB_UNK', '12/2028', '10', 100.0, 0.0, 0.0, 100.0)
                """
            )

            # Item 4: Purchase invoice item exists with rate=0, purchase_rate=0, net_rate=0
            conn.execute(
                """
                INSERT INTO items (id, item_name, company_id, unit_id, pack_size, rate, mrp, tax_structure)
                VALUES (4, 'ZeroPurInvTab', 1, 1, '10', 0.0, 120.0, 'GST 0%')
                """
            )
            conn.execute(
                """
                INSERT INTO stock_batches (id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty)
                VALUES (5, 4, 'ZB1', '12/2028', '10', 120.0, 0.0, 0.0, 100.0)
                """
            )
            conn.execute(
                """
                INSERT INTO purchase_invoices (id, voucher_no, voucher_date, supplier_id, net_amount)
                VALUES (1, 'PI-1', ?, 1, 0.0)
                """,
                (yesterday,),
            )
            conn.execute(
                """
                INSERT INTO purchase_invoice_items
                    (purchase_invoice_id, item_id, batch_no, pack_size, pay_qty, free_qty, rate, discount, gst_percent, purchase_rate, net_rate)
                VALUES (1, 4, 'ZB1', '10', 10.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
                """
            )

            # Sales Invoice 1 (today, doctor=1): Known (10 @ 100 = 100, cost 80 -> profit 20)
            # + Unknown (10 @ 150 = 150, cost 0 -> profit 0, cost_not_recorded)
            # + Mixed known (10 @ 100 = 100, cost 70 -> profit 30) + Mixed unknown (5 @ 100 = 50, cost 0 -> profit 0)
            conn.execute(
                """
                INSERT INTO sales_invoices (id, bill_no, sale_date, sale_type, doctor_id, patient_name, total_amount, net_amount)
                VALUES (1, 'BL-1', ?, 'Cash', 1, 'Alice', 400.0, 400.0)
                """,
                (today,),
            )
            conn.execute(
                """
                INSERT INTO sales_invoice_items (sales_invoice_id, item_id, stock_batch_id, pack_size, batch_no, mrp, sale_qty, amount)
                VALUES (1, 1, 1, '10', 'KB1', 100.0, 10.0, 100.0)
                """
            )
            conn.execute(
                """
                INSERT INTO sales_invoice_items (sales_invoice_id, item_id, stock_batch_id, pack_size, batch_no, mrp, sale_qty, amount)
                VALUES (1, 2, 2, '10', 'UB1', 150.0, 10.0, 150.0)
                """
            )
            conn.execute(
                """
                INSERT INTO sales_invoice_items (sales_invoice_id, item_id, stock_batch_id, pack_size, batch_no, mrp, sale_qty, amount)
                VALUES (1, 3, 3, '10', 'MB_OK', 100.0, 10.0, 100.0)
                """
            )
            conn.execute(
                """
                INSERT INTO sales_invoice_items (sales_invoice_id, item_id, stock_batch_id, pack_size, batch_no, mrp, sale_qty, amount)
                VALUES (1, 3, 4, '10', 'MB_UNK', 100.0, 5.0, 50.0)
                """
            )

            # Sales Invoice 2 (yesterday, doctor=1): ZeroPurInvTab (10 @ 120 = 120, purchase_invoice rate=0 -> profit 0)
            conn.execute(
                """
                INSERT INTO sales_invoices (id, bill_no, sale_date, sale_type, doctor_id, patient_name, total_amount, net_amount)
                VALUES (2, 'BL-2', ?, 'Cash', 1, 'Bob', 120.0, 120.0)
                """,
                (yesterday,),
            )
            conn.execute(
                """
                INSERT INTO sales_invoice_items (sales_invoice_id, item_id, stock_batch_id, pack_size, batch_no, mrp, sale_qty, amount)
                VALUES (2, 4, 5, '10', 'ZB1', 120.0, 10.0, 120.0)
                """
            )

            conn.commit()
        finally:
            conn.close()

    # ── Unit tests for Counter Sale profit math ────────────────────────

    def test_line_profit_unknown_cost_returns_zero(self):
        for nr, pr in ((0.0, 0.0), (None, None), (0.0, None), (None, 0.0)):
            row = _make_row(net_rate=nr, purchase_rate=pr, amount=150.0, mrp=150.0, sale_qty=10.0)
            sav, prof = _compute_line_profit(row)
            self.assertEqual(prof, 0.0)
            self.assertEqual(sav, 0.0)
            self.assertTrue(getattr(row, "_cost_unknown", False))

    def test_line_profit_unknown_cost_with_zero_db_batch(self):
        row = _make_row(item_id=2, stock_batch_id=2, net_rate=0.0, purchase_rate=0.0, amount=150.0, mrp=150.0)
        _sav, prof = _compute_line_profit(row)
        self.assertEqual(prof, 0.0)
        self.assertTrue(getattr(row, "_cost_unknown", False))

    def test_line_profit_known_net_rate_unchanged(self):
        # pack_size=10, net_rate=80 => unit_cost=8, qty=10 => line_cost=80, amount=100 => profit=20
        row = _make_row(net_rate=80.0, purchase_rate=75.0, pack_size="10", sale_qty=10.0, mrp=100.0, amount=100.0)
        sav, prof = _compute_line_profit(row)
        self.assertEqual(prof, 20.0)
        self.assertEqual(sav, 0.0)
        self.assertFalse(getattr(row, "_cost_unknown", True))

    def test_line_profit_fallback_purchase_rate_unchanged(self):
        # net_rate=0, purchase_rate=75 => unit_cost=7.5, qty=10 => line_cost=75, amount=95 => profit=20, sav=5
        row = _make_row(net_rate=0.0, purchase_rate=75.0, pack_size="10", sale_qty=10.0, mrp=100.0, amount=95.0)
        sav, prof = _compute_line_profit(row)
        self.assertEqual(prof, 20.0)
        self.assertEqual(sav, 5.0)
        self.assertFalse(getattr(row, "_cost_unknown", True))

    def test_mixed_bill_excludes_unknown_cost_from_numeric_profit(self):
        known = _make_row(item_id=1, net_rate=80.0, purchase_rate=75.0, pack_size="10", sale_qty=10.0, amount=100.0)
        unknown = _make_row(item_id=2, net_rate=0.0, purchase_rate=0.0, pack_size="10", sale_qty=10.0, amount=150.0)
        sav, prof, has_unk, unk_cnt = _compute_bill_profit_summary([known, unknown], 0.0)
        self.assertEqual(prof, 20.0)  # Must NOT be 170.0!
        self.assertTrue(has_unk)
        self.assertEqual(unk_cnt, 1)
        self.assertEqual(_compute_bill_savings_and_profit([known, unknown], 0.0), (sav, 20.0))

    def test_all_unknown_bill_profit_zero_even_with_discount(self):
        unknown = _make_row(item_id=2, net_rate=0.0, purchase_rate=0.0, pack_size="10", sale_qty=10.0, amount=150.0)
        _sav, prof, has_unk, unk_cnt = _compute_bill_profit_summary([unknown], 10.0)
        self.assertEqual(prof, 0.0)
        self.assertTrue(has_unk)
        self.assertEqual(unk_cnt, 1)

    # ── UI test for Counter Sale Yours summary & tooltips ──────────────

    def test_counter_sale_ui_shows_dash_and_tooltip_on_unknown_cost(self):
        page = CounterSalePage()
        panel = page._sale_panel

        # Initially empty -> 0.00, no tooltip
        panel._recalc_totals()
        self.assertEqual(panel.yours_label.text(), "0.00")
        self.assertEqual(panel.yours_label.toolTip(), "")

        # Add known-cost line -> exact profit 20.00
        known = _make_row(item_id=1, item_name="Known", net_rate=80.0, purchase_rate=75.0, pack_size="10", sale_qty=10.0, amount=100.0)
        panel._item_rows = [known]
        panel._refresh_table()
        panel._recalc_totals()
        page._refresh_status_bar()
        self.assertEqual(panel.yours_label.text(), "20.00")
        self.assertEqual(panel.yours_label.toolTip(), "")
        if hasattr(panel, "strip_yours_label"):
            self.assertEqual(panel.strip_yours_label.text(), "20.00")
        self.assertEqual(page._status_yours_label.text(), "Yours: 20.00")
        self.assertEqual(panel._table.item(0, 9).toolTip(), "")

        # Add unknown-cost line (mixed bill) -> "—" and tooltip "Cost rate not available"
        unknown = _make_row(item_id=2, item_name="Unknown", net_rate=0.0, purchase_rate=0.0, pack_size="10", sale_qty=10.0, amount=150.0)
        panel._item_rows = [known, unknown]
        panel._refresh_table()
        panel._recalc_totals()
        page._refresh_status_bar()
        self.assertEqual(panel.yours_label.text(), _UNKNOWN_COST_DISPLAY)
        self.assertEqual(panel.yours_label.toolTip(), _UNKNOWN_COST_TOOLTIP)
        if hasattr(panel, "strip_yours_label"):
            self.assertEqual(panel.strip_yours_label.text(), _UNKNOWN_COST_DISPLAY)
            self.assertEqual(panel.strip_yours_label.toolTip(), _UNKNOWN_COST_TOOLTIP)
        self.assertEqual(page._status_yours_label.text(), f"Yours: {_UNKNOWN_COST_DISPLAY}")
        self.assertEqual(page._status_yours_label.toolTip(), _UNKNOWN_COST_TOOLTIP)
        self.assertEqual(panel._table.item(0, 9).toolTip(), "")
        self.assertEqual(panel._table.item(1, 9).toolTip(), _UNKNOWN_COST_TOOLTIP)

        # Remove unknown-cost line -> reverts cleanly to 20.00 with cleared tooltip
        panel._item_rows = [known]
        panel._refresh_table()
        panel._recalc_totals()
        page._refresh_status_bar()
        self.assertEqual(panel.yours_label.text(), "20.00")
        self.assertEqual(panel.yours_label.toolTip(), "")
        self.assertEqual(page._status_yours_label.text(), "Yours: 20.00")
        page.close()

        # Also verify popup_mode top strip label (strip_yours_label)
        from screens.counter_sale import _SalePanel
        popup_panel = _SalePanel(popup_mode=True)
        popup_panel._item_rows = [known, unknown]
        popup_panel._refresh_table()
        popup_panel._recalc_totals()
        self.assertEqual(popup_panel.strip_yours_label.text(), _UNKNOWN_COST_DISPLAY)
        self.assertEqual(popup_panel.strip_yours_label.toolTip(), _UNKNOWN_COST_TOOLTIP)
        self.assertEqual(popup_panel.yours_label.text(), _UNKNOWN_COST_DISPLAY)
        self.assertEqual(popup_panel.yours_label.toolTip(), _UNKNOWN_COST_TOOLTIP)
        popup_panel._item_rows = [known]
        popup_panel._refresh_table()
        popup_panel._recalc_totals()
        self.assertEqual(popup_panel.strip_yours_label.text(), "20.00")
        self.assertEqual(popup_panel.strip_yours_label.toolTip(), "")
        popup_panel.close()

    # ── DAO + UI tests for Daily Profit Cost Calculation ───────────────

    def test_daily_profit_cost_calculation_dao_and_ui(self):
        # Single day (today): Known (profit 20), Unknown (profit 0, cnr), Mixed OK (profit 30), Mixed UNK (profit 0, cnr)
        data = SalesReportsDAO.get_daily_profit_cost_calculation(self.today, self.today)
        by_batch = {(r["item_id"], r["batch_no"]): r for r in data["rows"]}

        self.assertEqual(by_batch[(1, "KB1")]["total_profit"], 20.0)
        self.assertFalse(by_batch[(1, "KB1")]["cost_not_recorded"])

        self.assertEqual(by_batch[(2, "UB1")]["total_profit"], 0.0)
        self.assertTrue(by_batch[(2, "UB1")]["cost_not_recorded"])

        self.assertEqual(by_batch[(3, "MB_OK")]["total_profit"], 30.0)
        self.assertFalse(by_batch[(3, "MB_OK")]["cost_not_recorded"])

        self.assertEqual(by_batch[(3, "MB_UNK")]["total_profit"], 0.0)
        self.assertTrue(by_batch[(3, "MB_UNK")]["cost_not_recorded"])

        summary = data["summary"]
        self.assertEqual(summary["total_net_sales"], 400.0)
        self.assertEqual(summary["total_purchase_cost"], 150.0)  # 80 + 70
        self.assertEqual(summary["total_profit"], 50.0)  # 20 + 30 (NOT 250!)
        self.assertEqual(summary["cost_not_recorded_count"], 2)
        self.assertEqual(summary["cost_not_recorded_sales"], 200.0)

        # Multi-day (yesterday..today): includes ZeroPurInvTab (purchase_invoice rate=0)
        multi = SalesReportsDAO.get_daily_profit_cost_calculation(self.yesterday, self.today)
        self.assertEqual(multi["summary"]["total_profit"], 50.0)  # NOT 370!
        self.assertEqual(multi["summary"]["cost_not_recorded_count"], 3)
        daily_by_date = {d["date"]: d for d in multi["daily_rows"]}
        self.assertEqual(daily_by_date[self.yesterday]["total_profit"], 0.0)
        self.assertEqual(daily_by_date[self.yesterday]["cost_not_recorded_count"], 1)
        self.assertEqual(daily_by_date[self.today]["total_profit"], 50.0)
        self.assertEqual(daily_by_date[self.today]["cost_not_recorded_count"], 2)

        # UI check (multi-day)
        w = DailyProfitCostReportWidget()
        w.from_date_edit.setDate(QDate.fromString(self.yesterday, "yyyy-MM-dd"))
        w.to_date_edit.setDate(QDate.fromString(self.today, "yyyy-MM-dd"))
        w.load_data()
        self.assertIn("Cost not recorded: 3", w.lbl_summary.text())
        self.assertIn("cost not recorded", w.table.item(0, 3).toolTip().lower())
        self.assertIn("Cost not recorded: 3", w._pages[0].header.header_line_3)
        summary_boxes = [
            b for p in w._pages for b in p.blocks if b.kind == BlockKind.SUMMARY_BOX
        ]
        self.assertTrue(any("Cost not recorded: 3" in b.data.get("text", "") for b in summary_boxes))
        w.close()

    # ── DAO + UI tests for Daily Profit Itemwise ───────────────────────

    def test_daily_profit_itemwise_dao_and_ui(self):
        data = SalesReportsDAO.get_daily_profit_itemwise(self.today, self.today)
        by_id = {r["item_id"]: r for r in data["rows"]}

        # KnownCostTab: uses sb.purchase_rate=75 => cost=75, sales=100, profit=25
        self.assertEqual(by_id[1]["net_profit"], 25.0)
        self.assertFalse(by_id[1]["cost_not_recorded"])

        # UnknownCostTab: excluded from profit => 0.0
        self.assertEqual(by_id[2]["net_profit"], 0.0)
        self.assertTrue(by_id[2]["cost_not_recorded"])
        self.assertEqual(by_id[2]["cost_not_recorded_count"], 1)

        # MixedCostTab: known line (100 - 70 = 30) + unknown line (excluded, 0.0) => 30.0
        self.assertEqual(by_id[3]["sales"], 150.0)
        self.assertEqual(by_id[3]["purchase"], 70.0)
        self.assertEqual(by_id[3]["net_profit"], 30.0)
        self.assertTrue(by_id[3]["cost_not_recorded"])
        self.assertEqual(by_id[3]["cost_not_recorded_count"], 1)

        summary = data["summary"]
        self.assertEqual(summary["total_net_profit"], 55.0)  # 25 + 0 + 30 (NOT 255!)
        self.assertEqual(summary["cost_not_recorded_count"], 2)
        self.assertEqual(summary["cost_not_recorded_sales"], 200.0)

        page = DailyProfitItemwisePage()
        page.from_date_edit.setDate(QDate.fromString(self.today, "yyyy-MM-dd"))
        page.to_date_edit.setDate(QDate.fromString(self.today, "yyyy-MM-dd"))
        page.generate_report()
        self.assertIn("Cost not recorded: 2", page._pages[0].header.header_line_3)
        data_rows = [b.data["cells"] for p in page._pages for b in p.blocks if b.kind == BlockKind.DATA_ROW]
        unk_row = next(c for c in data_rows if c[1] == "UnknownCostTab")
        self.assertEqual(unk_row[6], _UNKNOWN_COST_DISPLAY)
        page.close()

    # ── DAO + UI tests for Doctorwise Item Sale ────────────────────────

    def test_doctorwise_item_sale_dao_and_ui(self):
        data = DoctorReportsDAO.get_doctorwise_item_sale(self.today, self.today, doctor_id=1)
        by_id = {r["item_id"]: r for r in data["rows"]}

        # DoctorReportsDAO prioritizes sb.net_rate=80 => profit=20
        self.assertEqual(by_id[1]["net_profit"], 20.0)
        self.assertFalse(by_id[1]["cost_not_recorded"])

        self.assertEqual(by_id[2]["net_profit"], 0.0)
        self.assertTrue(by_id[2]["cost_not_recorded"])

        self.assertEqual(by_id[3]["net_profit"], 30.0)
        self.assertTrue(by_id[3]["cost_not_recorded"])
        self.assertEqual(by_id[3]["cost_not_recorded_count"], 1)

        summary = data["summary"]
        self.assertEqual(summary["total_net_profit"], 50.0)  # NOT 250!
        self.assertEqual(summary["cost_not_recorded_count"], 2)
        self.assertEqual(summary["cost_not_recorded_sales"], 200.0)

        page = DoctorwiseItemSalePage()
        page.from_date_edit.setDate(QDate.fromString(self.today, "yyyy-MM-dd"))
        page.to_date_edit.setDate(QDate.fromString(self.today, "yyyy-MM-dd"))
        idx = page.doctor_combo.findData(1)
        if idx >= 0:
            page.doctor_combo.setCurrentIndex(idx)
        page.generate_report()
        self.assertIn("Cost not recorded: 2", page._pages[0].header.header_line_3)
        data_rows = [b.data["cells"] for p in page._pages for b in p.blocks if b.kind == BlockKind.DATA_ROW]
        unk_row = next(c for c in data_rows if c[1] == "UnknownCostTab")
        self.assertEqual(unk_row[6], _UNKNOWN_COST_DISPLAY)
        page.close()


if __name__ == "__main__":
    unittest.main()
