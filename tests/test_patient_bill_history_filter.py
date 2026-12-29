"""Focused tests for Patient Bill History (SalesHistoryPage) date filtering.

Covers:
1. Default From/To = today on screen open, with date filter active so old
   2019-2023 bills are excluded immediately.
2. Patient with old bills (2019-2023) + filter today (e.g. 29/12/2026..29/12/2026)
   returns 0 bills (or only today's bill when one exists).
3. Same patient + wide date range (2019-01-01..2026-12-31) returns all bills.
4. Same patient + narrow historical range (2021-01-01..2021-12-31) returns only
   2021 bills with inclusive start/end bounds.
5. Reset button clears patient text AND resets From/To to today while keeping
   the date filter active.
6. Search with ONLY a patient name (no date change) applies AND logic with the
   active default From/To = today range.
7. Works with ISO (`YYYY-MM-DD`, `YYYY-MM-DD HH:MM:SS`, `YYYY-MM-DDTHH:MM:SS`,
   `YYYY/MM/DD`) and legacy (`DD/MM/YYYY`, `DD-MM-YYYY`) date formats stored in
   `sales_invoices.sale_date` as well as passed to `SalesDAO` methods.
8. Print Report (`_on_open_report`) and `SalesDAO.search_patient_bill_history`
   apply the same inclusive date filtering.
9. Invalid range (From > To) warns without crashing.
10. Manual From/To edits clear any hidden `_fy_combo` selection so the user's
    dates always win.

Runs offscreen on an isolated temporary database via `PHARMACY_DB`.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from database import auth, financial_year
from database.account_roles import ensure_system_ledgers
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.doctor_dao import DoctorDAO
from database.item_dao import ItemDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.unit_dao import UnitDAO
from screens.sales_history import SalesHistoryPage


class PatientBillHistoryDateFilterTests(unittest.TestCase):
    _DB_PATH = os.path.join(
        tempfile.gettempdir(), "_test_patient_bill_history_filter.db"
    )
    _PATIENT = "RAMESH KULKARNI"
    _OTHER_PATIENT = "ANITA DESHMUKH"

    @classmethod
    def setUpClass(cls):
        if os.path.exists(cls._DB_PATH):
            os.remove(cls._DB_PATH)
        os.environ["PHARMACY_DB"] = cls._DB_PATH
        init_database()
        auth.ensure_auth_schema()
        financial_year.ensure_financial_year_schema()
        financial_year.ensure_default_financial_year()
        if auth.user_count() == 0:
            auth.create_first_admin("admin", "admin-pass-1")
        auth.session.login("admin", "admin-pass-1")
        ensure_system_ledgers()
        cls._app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        for suffix in ("", "-wal", "-shm"):
            p = cls._DB_PATH + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def setUp(self):
        conn = get_connection()
        try:
            for tbl in (
                "ledger_transactions", "sales_invoice_items", "sales_invoices",
                "purchase_invoice_items", "purchase_invoices", "stock_batches",
                "hold_bill_items", "hold_bills", "items", "customers",
                "doctors", "suppliers", "drugs", "units", "companies",
            ):
                try:
                    conn.execute(f"DELETE FROM {tbl}")
                except Exception:
                    pass
            conn.commit()
        finally:
            conn.close()

        financial_year.ensure_default_financial_year()
        company_id = CompanyDAO.insert("TestPharma", "TP")
        unit_id = UnitDAO.insert("Strip")
        supplier_id = SupplierDAO.insert("MainSupplier")
        self.customer_id = CustomerDAO.insert("Walkin Customer")
        self.doctor_id = DoctorDAO.insert("Dr. Patil", specialty="General")
        self.item_id = ItemDAO.insert(
            item_name="Paracetamol 500mg",
            unit_id=unit_id,
            company_id=company_id,
            pack_size="10x10",
        )
        ensure_system_ledgers()

        PurchaseDAO.insert_invoice(
            voucher_no="PV-0001", voucher_date="2019-01-01", voucher_time="10:00",
            purchase_type="Cash", supplier_id=supplier_id,
            invoice_no="PINV-001", invoice_date="2019-01-01",
            invoice_net_amount=5000.0, bill_discount=0, due_date="",
            total_amount=5000.0, gst_amount=0, debit_note_amount=0,
            other_amount=0, paid_amount=5000.0, round_off=0,
            net_amount=5000.0, remarks="",
            items=[{
                "item_id": self.item_id, "pack_size": "10x10",
                "pay_qty": 200.0, "free_qty": 0, "batch_no": "BATCH-P1",
                "expiry": "12/29", "rate": 25.0, "mrp": 40.0,
                "discount": 0, "gst_percent": 0, "gst_amount": 0,
                "amount": 5000.0, "purchase_rate": 25.0,
                "net_rate": 25.0, "pp": 25.0,
            }],
        )
        self.batch_id = StockDAO.get_stock_batches_for_item(self.item_id)[0]["id"]

        for target in ("warning", "information"):
            patcher = mock.patch.object(QMessageBox, target, return_value=QMessageBox.Ok)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _pump(self, n: int = 3):
        for _ in range(n):
            self._app.processEvents()

    def _insert_bill(self, bill_no: str, sale_date: str, patient: str, sale_time: str = "10:00") -> int:
        inv_id = SalesDAO.insert_invoice(
            bill_no=bill_no,
            sale_date=sale_date,
            sale_time=sale_time,
            sale_type="Cash",
            customer_id=self.customer_id,
            patient_name=patient,
            doctor_id=self.doctor_id,
            discount=0.0,
            paid_amount=40.0,
            total_amount=40.0,
            round_off=0.0,
            net_amount=40.0,
            remarks="",
            items=[{
                "item_id": self.item_id,
                "stock_batch_id": self.batch_id,
                "pack_size": "10x10",
                "location": "",
                "batch_no": "BATCH-P1",
                "expiry": "12/29",
                "mrp": 40.0,
                "sale_qty": 1.0,
                "discount_amount": 0.0,
                "amount": 40.0,
            }],
        )
        return inv_id

    def _seed_historical_bills(self) -> dict[str, int]:
        return {
            "b2019": self._insert_bill("2019-2020-101", "2019-06-15", self._PATIENT),
            "b2020_end": self._insert_bill("2020-2021-201", "2020-12-31", self._PATIENT),
            "b2021_start": self._insert_bill("2020-2021-202", "2021-01-01", self._PATIENT),
            "b2021_mid": self._insert_bill("2021-2022-301", "2021-07-20", self._PATIENT),
            "b2021_end": self._insert_bill("2021-2022-302", "2021-12-31", self._PATIENT),
            "b2022_start": self._insert_bill("2021-2022-303", "2022-01-01", self._PATIENT),
            "b2023": self._insert_bill("2023-2024-401", "2023-08-10", self._PATIENT),
            "other_2021": self._insert_bill("2021-2022-399", "2021-05-05", self._OTHER_PATIENT),
        }

    def _make_page(self) -> SalesHistoryPage:
        page = SalesHistoryPage()
        page.show()
        self._pump()
        self.addCleanup(lambda: (page.hide(), page.deleteLater()))
        return page

    def _table_ids(self, page: SalesHistoryPage) -> list[int]:
        return [
            page._table.item(r, 0).data(Qt.UserRole)
            for r in range(page._table.rowCount())
        ]

    # ------------------------------------------------------------------
    # 1. Default From/To = today on open; old bills are NOT shown.
    # ------------------------------------------------------------------
    def test_01_default_dates_are_today_and_filter_is_active(self):
        self._seed_historical_bills()
        today = QDate.currentDate()
        page = self._make_page()

        self.assertEqual(page._from_date.date(), today)
        self.assertEqual(page._to_date.date(), today)
        self.assertEqual(page._from_date.displayFormat(), "dd/MM/yyyy")
        self.assertEqual(page._to_date.displayFormat(), "dd/MM/yyyy")
        self.assertTrue(page._date_check.isChecked())
        self.assertEqual(page._table.rowCount(), 0)
        self.assertIn("0 bills", page._page_lbl.text())

    # ------------------------------------------------------------------
    # 2. Old bills (2019-2023) + filter today -> 0 bills (or only today's).
    # ------------------------------------------------------------------
    def test_02_today_filter_excludes_2019_to_2023_bills(self):
        ids = self._seed_historical_bills()
        today = QDate.currentDate()
        page = self._make_page()

        page._patient_edit.setText(self._PATIENT)
        page._from_date.setDate(today)
        page._to_date.setDate(today)
        page._on_search_clicked()
        self._pump()
        self.assertEqual(self._table_ids(page), [])

        # Adding a bill dated today returns ONLY today's bill.
        today_id = self._insert_bill(
            "2026-2027-901", today.toString("yyyy-MM-dd"), self._PATIENT
        )
        page._on_search_clicked()
        self._pump()
        self.assertEqual(self._table_ids(page), [today_id])
        self.assertNotIn(ids["b2019"], self._table_ids(page))
        self.assertNotIn(ids["b2023"], self._table_ids(page))

    # ------------------------------------------------------------------
    # 3. Same patient + wide date range (2019-01-01..2026-12-31) -> all bills.
    # ------------------------------------------------------------------
    def test_03_wide_date_range_returns_all_patient_bills(self):
        ids = self._seed_historical_bills()
        page = self._make_page()

        page._patient_edit.setText(self._PATIENT)
        page._from_date.setDate(QDate(2019, 1, 1))
        page._to_date.setDate(QDate(2026, 12, 31))
        page._on_search_clicked()
        self._pump()

        got = set(self._table_ids(page))
        expected = {
            ids["b2019"], ids["b2020_end"], ids["b2021_start"],
            ids["b2021_mid"], ids["b2021_end"], ids["b2022_start"], ids["b2023"],
        }
        self.assertEqual(got, expected)
        self.assertNotIn(ids["other_2021"], got)

    # ------------------------------------------------------------------
    # 4. Same patient + narrow historical range (2021-01-01..2021-12-31)
    #    returns ONLY 2021 bills (inclusive bounds + AND with patient).
    # ------------------------------------------------------------------
    def test_04_narrow_2021_range_inclusive_with_patient(self):
        ids = self._seed_historical_bills()
        page = self._make_page()

        page._patient_edit.setText("RAMESH")
        page._from_date.setDate(QDate(2021, 1, 1))
        page._to_date.setDate(QDate(2021, 12, 31))
        page._on_search_clicked()
        self._pump()

        got = set(self._table_ids(page))
        self.assertEqual(got, {ids["b2021_start"], ids["b2021_mid"], ids["b2021_end"]})
        # Boundaries outside 2021 and other patient inside 2021 are excluded.
        self.assertNotIn(ids["b2020_end"], got)
        self.assertNotIn(ids["b2022_start"], got)
        self.assertNotIn(ids["other_2021"], got)

    # ------------------------------------------------------------------
    # 5. Reset clears patient text AND resets From/To back to today.
    # ------------------------------------------------------------------
    def test_05_reset_clears_patient_and_resets_dates_to_today(self):
        self._seed_historical_bills()
        today = QDate.currentDate()
        today_id = self._insert_bill(
            "2026-2027-902", today.toString("yyyy-MM-dd"), self._OTHER_PATIENT
        )
        page = self._make_page()

        page._patient_edit.setText(self._PATIENT)
        page._from_date.setDate(QDate(2019, 1, 1))
        page._to_date.setDate(QDate(2023, 12, 31))
        page._on_search_clicked()
        self._pump()
        self.assertEqual(page._table.rowCount(), 7)

        page._on_reset_clicked()
        self._pump()

        self.assertEqual(page._patient_edit.text(), "")
        self.assertEqual(page._from_date.date(), today)
        self.assertEqual(page._to_date.date(), today)
        self.assertTrue(page._date_check.isChecked())
        self.assertEqual(self._table_ids(page), [today_id])

    # ------------------------------------------------------------------
    # 6. Patient-only search (no date change) uses default today..today.
    # ------------------------------------------------------------------
    def test_06_patient_only_search_respects_default_today_dates(self):
        self._seed_historical_bills()
        today = QDate.currentDate()
        today_id = self._insert_bill(
            "2026-2027-903", today.toString("yyyy-MM-dd"), self._PATIENT
        )
        page = self._make_page()

        # Do NOT touch From/To — type patient name only and click Search.
        page._patient_edit.setText(self._PATIENT)
        page._on_search_clicked()
        self._pump()

        self.assertEqual(self._table_ids(page), [today_id])

    # ------------------------------------------------------------------
    # 7. Legacy and ISO date formats stored in DB and passed to DAO.
    # ------------------------------------------------------------------
    def test_07_iso_and_legacy_date_formats(self):
        id_iso = self._insert_bill("L-1", "2021-03-10", self._PATIENT)
        id_iso_dt = self._insert_bill("L-2", "2021-03-11 14:25:00", self._PATIENT)
        id_iso_t = self._insert_bill("L-3", "2021-03-12T09:15:00", self._PATIENT)
        id_iso_slash = self._insert_bill("L-4", "2021/03/13", self._PATIENT)
        id_dmy_slash = self._insert_bill("L-5", "14/03/2021", self._PATIENT)
        id_dmy_slash_t = self._insert_bill("L-6", "15/03/2021 18:00", self._PATIENT)
        id_dmy_dash = self._insert_bill("L-7", "16-03-2021", self._PATIENT)
        id_out_dmy = self._insert_bill("L-8", "10/03/2020", self._PATIENT)

        # Query with ISO dates via SalesDAO.search_sales_history
        rows, total = SalesDAO.search_sales_history(
            patient_name=self._PATIENT,
            start_date="2021-03-10",
            end_date="2021-03-16",
            limit=50,
        )
        got = {r["id"] for r in rows}
        expected = {
            id_iso, id_iso_dt, id_iso_t, id_iso_slash,
            id_dmy_slash, id_dmy_slash_t, id_dmy_dash,
        }
        self.assertEqual(total, 7)
        self.assertEqual(got, expected)
        self.assertNotIn(id_out_dmy, got)

        # Query with DD/MM/YYYY strings directly
        rows_dmy, total_dmy = SalesDAO.search_sales_history(
            patient_name=self._PATIENT,
            start_date="14/03/2021",
            end_date="16/03/2021",
            limit=50,
        )
        self.assertEqual(total_dmy, 3)
        self.assertEqual({r["id"] for r in rows_dmy}, {id_dmy_slash, id_dmy_slash_t, id_dmy_dash})

        # Same normalization in search_patient_bill_history
        rows_bw, total_bw = SalesDAO.search_patient_bill_history(
            patient_name=self._PATIENT,
            start_date="10-03-2021",
            end_date="16-03-2021",
            limit=50,
        )
        self.assertEqual(total_bw, 7)
        self.assertEqual({r["id"] for r in rows_bw}, expected)

        # Same through the live SalesHistoryPage UI
        page = self._make_page()
        page._patient_edit.setText(self._PATIENT)
        page._from_date.setDate(QDate(2021, 3, 10))
        page._to_date.setDate(QDate(2021, 3, 16))
        page._on_search_clicked()
        self._pump()
        self.assertEqual(set(self._table_ids(page)), expected)

    # ------------------------------------------------------------------
    # 8. Invalid range (From > To) warns without crashing.
    # ------------------------------------------------------------------
    def test_08_invalid_date_range_warns(self):
        self._seed_historical_bills()
        page = self._make_page()
        page._from_date.setDate(QDate(2026, 12, 30))
        page._to_date.setDate(QDate(2026, 12, 29))
        with mock.patch.object(QMessageBox, "warning") as warn_mock:
            page._on_search_clicked()
            self._pump()
            warn_mock.assert_called_once()

    # ------------------------------------------------------------------
    # 9. Manual date edit overrides hidden _fy_combo selection.
    # ------------------------------------------------------------------
    def test_09_user_date_change_clears_hidden_fy_filter(self):
        ids = self._seed_historical_bills()
        try:
            financial_year.create_financial_year(
                "2020-2021", "2020-04-01", "2021-03-31", activate=False
            )
        except Exception:
            pass
        page = self._make_page()
        # Simulate main window selecting a financial year
        page.set_history_financial_year({
            "name": "2020-2021",
            "start_date": "2020-04-01",
            "end_date": "2021-03-31",
        })
        self._pump()
        self.assertGreater(page._fy_combo.currentIndex(), 0)

        # User manually changes From/To to 2023-08-10
        page._from_date.setDate(QDate(2023, 8, 10))
        page._to_date.setDate(QDate(2023, 8, 10))
        page._from_date.userDateChanged.emit(QDate(2023, 8, 10))
        page._on_search_clicked()
        self._pump()

        self.assertEqual(page._fy_combo.currentIndex(), 0)
        self.assertEqual(self._table_ids(page), [ids["b2023"]])

    # ------------------------------------------------------------------
    # 10. Print Report respects active From/To date filter.
    # ------------------------------------------------------------------
    def test_10_print_report_respects_date_filter(self):
        self._seed_historical_bills()
        page = self._make_page()
        with mock.patch("screens.sales_history.SalesHistoryReportDialog") as mock_dlg:
            page._on_open_report()
            self._pump()
            # No bills today -> report dialog must NOT open with 2019-2023 bills
            mock_dlg.assert_not_called()

        page._from_date.setDate(QDate(2021, 1, 1))
        page._to_date.setDate(QDate(2021, 12, 31))
        page._patient_edit.setText(self._PATIENT)
        with mock.patch("screens.sales_history.SalesHistoryReportDialog") as mock_dlg, \
             mock.patch("screens.sales_history.build_sales_history_report_pages", return_value=[object()]) as mock_build:
            mock_dlg.return_value = mock.MagicMock()
            page._on_open_report()
            self._pump()
            self.assertEqual(len(mock_build.call_args.kwargs["rows"]), 3)
            self.assertEqual(mock_build.call_args.kwargs["from_date"], "01/01/2021")
            self.assertEqual(mock_build.call_args.kwargs["to_date"], "31/12/2021")


if __name__ == "__main__":
    unittest.main()
