"""Core GST foundation tests: schema upgrades, tax math, SettingsDAO, GST ledgers."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import auth
from database.account_group_dao import AccountGroupDAO
from database.account_roles import (
    ACCOUNT_ROLES,
    ALL_ACCOUNT_ROLES,
    GST_ACCOUNT_ROLES,
    GST_ROLES,
    REQUIRED_ROLES,
    ROLE_INPUT_CGST,
    ROLE_INPUT_IGST,
    ROLE_INPUT_SGST,
    ROLE_OUTPUT_CGST,
    ROLE_OUTPUT_IGST,
    ROLE_OUTPUT_SGST,
    ensure_gst_ledgers,
    ensure_system_ledgers,
)
from database.backup_restore import create_backup, restore_backup, validate_backup
from database.balance_sheet_dao import BalanceSheetDAO
from database.connection import get_connection, init_database
from database.ledger_dao import LedgerDAO
from database.settings_dao import SettingsDAO
from database.tax_structures import (
    GST_STATE_CODES,
    compute_gst_split,
    extract_gstin_state_code,
    is_inter_state,
    normalize_gstin,
    parse_gst_percent,
    state_to_code,
)
from database.trial_balance_dao import TrialBalanceDAO

PROD_DB = os.path.abspath(
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "pharmacy.db")
)


def _temp_db_path(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".db")
    os.close(fd)
    os.remove(path)
    return path


def _cleanup_db(path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass


class TestTaxParsingAndMath(unittest.TestCase):
    def test_parse_gst_percent_valid_and_labels(self):
        for rate, expected in (("0", 0.0), ("5", 5.0), ("12", 12.0), ("18", 18.0), ("28", 28.0)):
            self.assertEqual(parse_gst_percent(rate), expected)
        self.assertEqual(parse_gst_percent("ZERO GST"), 0.0)
        self.assertEqual(parse_gst_percent("zero gst"), 0.0)
        self.assertEqual(parse_gst_percent("GST @ 5% (CGST-2.5% & SGST-2.5%)"), 5.0)
        self.assertEqual(parse_gst_percent("GST @ 12% (CGST-6% & SGST-6%)"), 12.0)
        self.assertEqual(parse_gst_percent("GST @ 18% (CGST-9% & SGST-9%)"), 18.0)
        self.assertEqual(parse_gst_percent("GST @ 28% (CGST-14% & SGST-14%)"), 28.0)
        self.assertEqual(parse_gst_percent("5%"), 5.0)
        self.assertEqual(parse_gst_percent("12.5%"), 12.5)

    def test_parse_gst_percent_legacy_and_empty(self):
        self.assertIsNone(parse_gst_percent(None))
        self.assertIsNone(parse_gst_percent(""))
        self.assertIsNone(parse_gst_percent("   "))
        # Empty tax_structure must stay None even if legacy_tax_id was verified
        self.assertIsNone(parse_gst_percent("", 6))
        # Unmapped legacy codes stay None
        for code in ("1", "4", "15"):
            self.assertIsNone(parse_gst_percent(code))
            self.assertIsNone(parse_gst_percent(code, int(code)))
        # Verified legacy codes resolve
        for code in ("2", "6", "7", "11", "13", "14"):
            self.assertEqual(parse_gst_percent(code), 5.0)
        self.assertEqual(parse_gst_percent("12", 12), 12.0)

    def test_compute_gst_split_inclusive_and_exclusive(self):
        # Exclusive intra-state with 1-paisa half-up check: 10.50 * 5% = 0.525 -> 0.53
        res_ex = compute_gst_split(10.50, 5.0, inclusive=False, inter_state=False)
        self.assertEqual(res_ex["taxable_amount"], 10.50)
        self.assertEqual(res_ex["gst_amount"], 0.53)
        self.assertEqual(res_ex["cgst_amount"], 0.27)
        self.assertEqual(res_ex["sgst_amount"], 0.26)
        self.assertEqual(res_ex["igst_amount"], 0.0)
        self.assertEqual(res_ex["total_amount"], 11.03)
        self.assertEqual(
            round(res_ex["cgst_amount"] + res_ex["sgst_amount"], 2),
            res_ex["gst_amount"],
        )

        # Inclusive intra-state with odd paise: 100 / 1.12 = 89.29, gst = 10.71
        res_in = compute_gst_split(100.0, 12.0, inclusive=True, inter_state=False)
        self.assertEqual(res_in["total_amount"], 100.0)
        self.assertEqual(res_in["taxable_amount"], 89.29)
        self.assertEqual(res_in["gst_amount"], 10.71)
        self.assertEqual(res_in["cgst_amount"], 5.36)
        self.assertEqual(res_in["sgst_amount"], 5.35)
        self.assertEqual(res_in["igst_amount"], 0.0)
        self.assertEqual(
            round(res_in["taxable_amount"] + res_in["gst_amount"], 2),
            res_in["total_amount"],
        )

        # Inter-state IGST
        res_igst = compute_gst_split(1000.0, 18.0, inclusive=False, inter_state=True)
        self.assertEqual(res_igst["taxable_amount"], 1000.0)
        self.assertEqual(res_igst["cgst_amount"], 0.0)
        self.assertEqual(res_igst["sgst_amount"], 0.0)
        self.assertEqual(res_igst["igst_amount"], 180.0)
        self.assertEqual(res_igst["gst_amount"], 180.0)
        self.assertEqual(res_igst["total_amount"], 1180.0)

        # Zero GST
        res_zero = compute_gst_split(250.0, 0.0, inclusive=True, inter_state=True)
        self.assertEqual(res_zero["taxable_amount"], 250.0)
        self.assertEqual(res_zero["gst_amount"], 0.0)
        self.assertEqual(res_zero["cgst_amount"], 0.0)
        self.assertEqual(res_zero["sgst_amount"], 0.0)
        self.assertEqual(res_zero["igst_amount"], 0.0)

    def test_gstin_and_state_code_helpers(self):
        self.assertEqual(GST_STATE_CODES["27"], "MAHARASHTRA")
        self.assertEqual(normalize_gstin(" gstno-27afsfs8828m1zt "), "27AFSFS8828M1ZT")
        self.assertEqual(normalize_gstin("GSTIN: 29ABCDE1234F1Z5"), "29ABCDE1234F1Z5")
        self.assertEqual(extract_gstin_state_code("GSTNO-27AFSFS8828M1ZT"), "27")
        # Phone numbers / TINs must not be treated as GSTINs
        self.assertEqual(extract_gstin_state_code("9890965437"), "")
        self.assertEqual(extract_gstin_state_code("2712345678"), "")
        self.assertEqual(state_to_code("Maharashtra"), "27")
        self.assertEqual(state_to_code("MH"), "27")
        self.assertEqual(state_to_code("27-MAHARASHTRA"), "27")
        self.assertEqual(state_to_code("Orissa"), "21")
        self.assertEqual(state_to_code("New Delhi"), "07")

        # Inter-state detection
        self.assertFalse(is_inter_state(party_state="MAHARASHTRA", shop_state="MAHARASHTRA"))
        self.assertFalse(is_inter_state(party_state="", party_gstin="", shop_state="MAHARASHTRA"))
        self.assertTrue(is_inter_state(party_state="GUJARAT", shop_state="MAHARASHTRA"))
        self.assertTrue(
            is_inter_state(
                party_state="MAHARASHTRA",
                party_gstin="24ABCDE1234F1Z5",
                shop_state="MAHARASHTRA",
                shop_gstin="27AABCU9603R1ZM",
            )
        )
        self.assertFalse(
            is_inter_state(
                party_state="",
                party_gstin="GSTNO-27AFSFS8828M1ZT",
                shop_state="MAHARASHTRA",
                shop_gstin="",
            )
        )


class TestSchemaAndSettingsDAO(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("core_gst_schema_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def test_settings_dao_pre_init_defaults_and_persistence(self):
        # Before init_database() runs, reads degrade gracefully to safe defaults
        prof = SettingsDAO.get_shop_profile()
        self.assertEqual(prof["shop_state"], "MAHARASHTRA")
        self.assertEqual(prof["shop_state_code"], "27")
        self.assertEqual(prof["shop_gstin"], "")
        self.assertFalse(SettingsDAO.is_gst_on_free_qty())
        self.assertEqual(SettingsDAO.get_all(), {})

        init_database()
        SettingsDAO.save_shop_profile(
            shop_name="NEW PHARMA",
            shop_address="MAIN ROAD, PUNE",
            shop_phone="9876543210",
            shop_gstin="gstin: 27abcde1234f1z5",
            shop_state="Maharashtra",
        )
        prof2 = SettingsDAO.get_shop_profile()
        self.assertEqual(prof2["shop_name"], "NEW PHARMA")
        self.assertEqual(prof2["name"], "NEW PHARMA")
        self.assertEqual(prof2["shop_gstin"], "27ABCDE1234F1Z5")
        self.assertEqual(prof2["shop_state_code"], "27")
        self.assertEqual(prof2["shop_phone"], "9876543210")

        SettingsDAO.set_gst_on_free_qty(True)
        self.assertTrue(SettingsDAO.is_gst_on_free_qty())
        SettingsDAO.set_gst_on_free_qty(False)
        self.assertFalse(SettingsDAO.is_gst_on_free_qty())

    def test_schema_upgrade_from_legacy_tables_and_inline_bill_unique(self):
        # Build a minimal legacy schema without app_settings, gstin, GST cols,
        # or credit_note_items.is_pack_qty, and with inline UNIQUE on bill_no.
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE companies (id INTEGER PRIMARY KEY AUTOINCREMENT, company_name TEXT NOT NULL UNIQUE, short_name TEXT NOT NULL);
            CREATE TABLE units (id INTEGER PRIMARY KEY AUTOINCREMENT, unit_name TEXT NOT NULL UNIQUE);
            CREATE TABLE drugs (id INTEGER PRIMARY KEY AUTOINCREMENT, drug_name TEXT NOT NULL UNIQUE);
            CREATE TABLE doctors (id INTEGER PRIMARY KEY AUTOINCREMENT, doctor_name TEXT NOT NULL, city TEXT DEFAULT '', specialty TEXT DEFAULT '', phone_no TEXT DEFAULT '');
            CREATE TABLE suppliers (id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_name TEXT NOT NULL UNIQUE, sales_tax_no TEXT DEFAULT '', vat_or_tin TEXT DEFAULT '', city TEXT DEFAULT '', contact_person TEXT DEFAULT '', contact_no TEXT DEFAULT '', address TEXT DEFAULT '', state TEXT DEFAULT '', discount REAL DEFAULT 0.0, credit_limit REAL DEFAULT 0.0, credit_period INTEGER DEFAULT 0, vat_tin TEXT DEFAULT '', opening_balance REAL DEFAULT 0.0);
            CREATE TABLE customers (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_name TEXT NOT NULL UNIQUE, city TEXT DEFAULT '', contact_person TEXT DEFAULT '', contact_no TEXT DEFAULT '', address TEXT DEFAULT '', state TEXT DEFAULT '', discount REAL DEFAULT 0.0, credit_limit REAL DEFAULT 0.0, credit_period INTEGER DEFAULT 0, opening_balance REAL DEFAULT 0.0);
            CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, item_name TEXT NOT NULL, unit_id INTEGER, company_id INTEGER, pack_size TEXT DEFAULT '', tax_structure TEXT DEFAULT '', discount REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, rate REAL DEFAULT 0.0, reorder_stock_level INTEGER DEFAULT 0, scheduled TEXT DEFAULT '', location TEXT DEFAULT '', pathy TEXT DEFAULT '', dpco TEXT DEFAULT '', UNIQUE(item_name, unit_id));
            CREATE TABLE stock_batches (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', pack_size TEXT DEFAULT '', mrp REAL DEFAULT 0.0, purchase_rate REAL DEFAULT 0.0, net_rate REAL DEFAULT 0.0, stock_qty REAL DEFAULT 0.0, UNIQUE(item_id, batch_no));
            CREATE TABLE purchase_invoices (id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_no TEXT NOT NULL UNIQUE, voucher_date TEXT NOT NULL, voucher_time TEXT DEFAULT '', purchase_type TEXT DEFAULT 'Credit', supplier_id INTEGER, invoice_no TEXT DEFAULT '', invoice_date TEXT DEFAULT '', invoice_net_amount REAL DEFAULT 0.0, bill_discount REAL DEFAULT 0.0, due_date TEXT DEFAULT '', total_amount REAL DEFAULT 0.0, gst_amount REAL DEFAULT 0.0, net_amount REAL DEFAULT 0.0);
            CREATE TABLE purchase_invoice_items (id INTEGER PRIMARY KEY AUTOINCREMENT, purchase_invoice_id INTEGER NOT NULL, item_id INTEGER NOT NULL, pack_size TEXT DEFAULT '', pay_qty REAL DEFAULT 0.0, free_qty REAL DEFAULT 0.0, batch_no TEXT DEFAULT '', expiry TEXT DEFAULT '', rate REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, discount REAL DEFAULT 0.0, gst_percent REAL DEFAULT 0.0, gst_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0, purchase_rate REAL DEFAULT 0.0, net_rate REAL DEFAULT 0.0, pp REAL DEFAULT 0.0);
            CREATE TABLE sales_invoices (id INTEGER PRIMARY KEY AUTOINCREMENT, bill_no TEXT NOT NULL UNIQUE, sale_date TEXT NOT NULL, sale_time TEXT DEFAULT '', sale_type TEXT DEFAULT 'Cash', customer_id INTEGER, patient_name TEXT DEFAULT '', doctor_id INTEGER, discount REAL DEFAULT 0.0, paid_amount REAL DEFAULT 0.0, total_amount REAL DEFAULT 0.0, round_off REAL DEFAULT 0.0, cn_amount REAL DEFAULT 15.0, dr_amount REAL DEFAULT 5.0, net_amount REAL DEFAULT 0.0, remarks TEXT DEFAULT '');
            CREATE TABLE sales_invoice_items (id INTEGER PRIMARY KEY AUTOINCREMENT, sales_invoice_id INTEGER NOT NULL, item_id INTEGER NOT NULL, stock_batch_id INTEGER NOT NULL, pack_size TEXT DEFAULT '', location TEXT DEFAULT '', batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', mrp REAL DEFAULT 0.0, sale_qty REAL DEFAULT 0.0, discount_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0);
            CREATE TABLE credit_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_no TEXT NOT NULL UNIQUE, voucher_date TEXT NOT NULL, voucher_time TEXT DEFAULT '', cn_date TEXT DEFAULT '', cn_type TEXT DEFAULT 'Customer', customer_id INTEGER NOT NULL, total_amount REAL DEFAULT 0.0, ledger_amount REAL DEFAULT 0.0, remarks TEXT DEFAULT '');
            CREATE TABLE credit_note_items (id INTEGER PRIMARY KEY AUTOINCREMENT, credit_note_id INTEGER NOT NULL, item_id INTEGER NOT NULL, stock_batch_id INTEGER NOT NULL, batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', pack_size TEXT DEFAULT '', rate REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, return_qty REAL DEFAULT 0.0, less_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0, return_reason TEXT DEFAULT '', price_factor REAL DEFAULT 1.0);
            CREATE TABLE debit_notes (id INTEGER PRIMARY KEY AUTOINCREMENT, voucher_no TEXT NOT NULL UNIQUE, voucher_date TEXT NOT NULL, voucher_time TEXT DEFAULT '', dn_date TEXT DEFAULT '', dn_type TEXT DEFAULT 'Supplier', supplier_id INTEGER NOT NULL, total_amount REAL DEFAULT 0.0, ledger_amount REAL DEFAULT 0.0, remarks TEXT DEFAULT '');
            CREATE TABLE debit_note_items (id INTEGER PRIMARY KEY AUTOINCREMENT, debit_note_id INTEGER NOT NULL, item_id INTEGER NOT NULL, stock_batch_id INTEGER NOT NULL, batch_no TEXT NOT NULL, expiry TEXT DEFAULT '', pack_size TEXT DEFAULT '', rate REAL DEFAULT 0.0, mrp REAL DEFAULT 0.0, return_qty REAL DEFAULT 0.0, less_amount REAL DEFAULT 0.0, amount REAL DEFAULT 0.0, return_reason TEXT DEFAULT '', price_factor REAL DEFAULT 1.0);
            INSERT INTO sales_invoices (bill_no, sale_date, total_amount, cn_amount, dr_amount, net_amount)
            VALUES ('B-1', '2026-04-01', 100.0, 15.0, 5.0, 90.0);
            """
        )
        conn.commit()
        conn.close()

        init_database()

        c = get_connection()
        try:
            def cols(tbl: str) -> set[str]:
                return {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}

            self.assertIn("app_settings", {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")})
            self.assertIn("gstin", cols("customers"))
            self.assertIn("gstin", cols("suppliers"))
            self.assertTrue({"gst_percent", "taxable_amount", "cgst_amount", "sgst_amount", "igst_amount"}.issubset(cols("sales_invoice_items")))
            self.assertTrue({"taxable_amount", "cgst_amount", "sgst_amount", "igst_amount", "total_gst_amount"}.issubset(cols("sales_invoices")))
            self.assertTrue({"cgst_amount", "sgst_amount", "igst_amount"}.issubset(cols("purchase_invoice_items")))
            self.assertTrue({"taxable_amount", "cgst_amount", "sgst_amount", "igst_amount"}.issubset(cols("purchase_invoices")))
            self.assertTrue({"is_pack_qty", "gst_percent", "taxable_amount", "cgst_amount", "sgst_amount", "igst_amount"}.issubset(cols("credit_note_items")))
            self.assertTrue({"taxable_amount", "cgst_amount", "sgst_amount", "igst_amount", "total_gst_amount"}.issubset(cols("credit_notes")))
            self.assertTrue({"gst_percent", "taxable_amount", "cgst_amount", "sgst_amount", "igst_amount"}.issubset(cols("debit_note_items")))
            self.assertTrue({"taxable_amount", "cgst_amount", "sgst_amount", "igst_amount", "total_gst_amount"}.issubset(cols("debit_notes")))

            # Verify _migrate_sales_invoices_blank_bill_no preserved cn_amount & dr_amount and left GST cols NULL
            row = c.execute("SELECT * FROM sales_invoices WHERE bill_no = 'B-1'").fetchone()
            self.assertEqual(row["cn_amount"], 15.0)
            self.assertEqual(row["dr_amount"], 5.0)
            self.assertIsNone(row["taxable_amount"])
            self.assertIsNone(row["total_gst_amount"])

            # Verify multiple blank bill_no rows are now permitted
            c.execute("INSERT INTO sales_invoices (bill_no, sale_date) VALUES ('', '2026-04-02')")
            c.execute("INSERT INTO sales_invoices (bill_no, sale_date) VALUES ('', '2026-04-03')")
            c.commit()
        finally:
            c.close()

    def test_backup_restore_backward_compat_without_app_settings(self):
        init_database()
        tmp_dir = tempfile.mkdtemp(prefix="bkp_compat_")
        self.addCleanup(shutil.rmtree, tmp_dir, True)
        bkp = create_backup(os.path.join(tmp_dir, "full.db"), record_last=False)
        self.assertTrue(validate_backup(bkp["path"])["valid"])

        # Simulate an older backup that lacks app_settings
        old_bkp = os.path.join(tmp_dir, "old_without_settings.db")
        shutil.copy2(bkp["path"], old_bkp)
        c = sqlite3.connect(old_bkp)
        c.execute("DROP TABLE app_settings")
        c.commit()
        c.close()

        val = validate_backup(old_bkp)
        self.assertTrue(val["valid"], val["reason"])
        res = restore_backup(old_bkp)
        self.assertTrue(res["restored"])
        init_database()
        self.assertEqual(SettingsDAO.get_shop_profile()["shop_state_code"], "27")


class TestGSTLedgersAndAccountingSafety(unittest.TestCase):
    def setUp(self):
        self.db_path = _temp_db_path("core_gst_ledgers_")
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.db_path)

    def test_core_roles_and_gst_roles_separation_and_group_classification(self):
        self.assertEqual(len(ACCOUNT_ROLES), 6)
        self.assertEqual(len(REQUIRED_ROLES), 6)
        self.assertEqual(len(GST_ACCOUNT_ROLES), 6)
        self.assertEqual(len(GST_ROLES), 6)
        self.assertEqual(len(ALL_ACCOUNT_ROLES), 12)

        core_res = ensure_system_ledgers()
        self.assertEqual(len(core_res["created"]), 6)
        self.assertEqual(len(LedgerDAO.get_system_ledgers()), 6)
        for role in REQUIRED_ROLES:
            led = LedgerDAO.get_by_system_role(role)
            self.assertIsNotNone(led["account_group_id"])

        gst_res = ensure_gst_ledgers()
        self.assertEqual(len(gst_res["created"]), 6)
        self.assertEqual(len(LedgerDAO.get_system_ledgers()), 12)

        # Verify BalanceSheet classifications for all 6 GST ledgers
        ca = AccountGroupDAO.get_by_name("Current Assets")
        cl = AccountGroupDAO.get_by_name("Current Liabilities")
        for role in (ROLE_INPUT_CGST, ROLE_INPUT_SGST, ROLE_INPUT_IGST):
            led = LedgerDAO.get_by_system_role(role)
            self.assertEqual(led["account_group_id"], ca["id"])
        for role in (ROLE_OUTPUT_CGST, ROLE_OUTPUT_SGST, ROLE_OUTPUT_IGST):
            led = LedgerDAO.get_by_system_role(role)
            self.assertEqual(led["account_group_id"], cl["id"])

        # Re-run is idempotent
        gst_res2 = ensure_gst_ledgers()
        self.assertEqual(gst_res2["created"], [])
        self.assertEqual(len(gst_res2["already_configured"]), 6)

    def test_existing_unclassified_system_ledger_repaired_and_open_cur_safe(self):
        # Simulate pre-existing Input CGST ledger without system_role or account_group_id
        lid = LedgerDAO.insert_ledger("Input CGST", account_group="Current Assets", account_group_id=None)
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")
            resolved_id = LedgerDAO.resolve_gst_ledger_id_cur(cur, ROLE_INPUT_CGST)
            self.assertEqual(resolved_id, lid)
            conn.commit()
        finally:
            conn.close()

        led = LedgerDAO.get_by_system_role(ROLE_INPUT_CGST)
        self.assertIsNotNone(led["account_group_id"])

        # Clear account_group_id to verify repair on already_configured path too
        conn = get_connection()
        try:
            conn.execute("UPDATE account_ledgers SET account_group_id = NULL WHERE id = ?", (lid,))
            conn.commit()
            cur = conn.cursor()
            cur.execute("BEGIN")
            resolved_id2 = LedgerDAO.resolve_gst_ledger_id_cur(cur, ROLE_INPUT_CGST)
            self.assertEqual(resolved_id2, lid)
            conn.commit()
        finally:
            conn.close()
        self.assertIsNotNone(LedgerDAO.get_ledger_by_id(lid)["account_group_id"])

        with self.assertRaises(ValueError):
            conn = get_connection()
            try:
                LedgerDAO.resolve_gst_ledger_id_cur(conn.cursor(), "INVALID_ROLE")
            finally:
                conn.close()

    def test_balance_sheet_and_trial_balance_with_gst_ledger_activity(self):
        ensure_system_ledgers()
        ensure_gst_ledgers()
        cash_id = LedgerDAO.get_by_system_role("CASH")["id"]
        in_cgst = LedgerDAO.get_by_system_role(ROLE_INPUT_CGST)["id"]
        out_cgst = LedgerDAO.get_by_system_role(ROLE_OUTPUT_CGST)["id"]

        LedgerDAO.add_transaction({
            "ledger_id": in_cgst, "transaction_date": "2026-04-10",
            "voucher_type": "Purchase Invoice", "voucher_no": "PV-1",
            "debit": 25.0, "credit": 0.0,
        })
        LedgerDAO.add_transaction({
            "ledger_id": cash_id, "transaction_date": "2026-04-10",
            "voucher_type": "Purchase Invoice", "voucher_no": "PV-1",
            "debit": 0.0, "credit": 25.0,
        })
        LedgerDAO.add_transaction({
            "ledger_id": cash_id, "transaction_date": "2026-04-10",
            "voucher_type": "Counter Sale", "voucher_no": "CS-1",
            "debit": 30.0, "credit": 0.0,
        })
        LedgerDAO.add_transaction({
            "ledger_id": out_cgst, "transaction_date": "2026-04-10",
            "voucher_type": "Counter Sale", "voucher_no": "CS-1",
            "debit": 0.0, "credit": 30.0,
        })

        tb = TrialBalanceDAO.get_trial_balance("2026-04-10")
        self.assertTrue(tb["totals"]["balanced"])
        bs = BalanceSheetDAO.get_balance_sheet("2026-04-10")
        self.assertFalse(bs["totals"]["has_unclassified"])
        self.assertEqual(bs["totals"]["status"], "BALANCED")
        self.assertIn(in_cgst, {r["ledger_id"] for r in bs["assets"]})
        self.assertIn(out_cgst, {r["ledger_id"] for r in bs["liabilities"]})


@unittest.skipUnless(os.path.isfile(PROD_DB), "data/pharmacy.db not available")
class TestRealDbCopyUpgradeSafety(unittest.TestCase):
    def setUp(self):
        self.copy_path = _temp_db_path("real_db_copy_")
        shutil.copy2(PROD_DB, self.copy_path)
        self.prev_db = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.copy_path

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = self.prev_db
        _cleanup_db(self.copy_path)

    def test_real_db_copy_upgrade_preserves_data_and_null_gst_cols(self):
        # Validate pre-upgrade snapshot (without app_settings) passes backup validation
        self.assertTrue(validate_backup(self.copy_path)["valid"])

        conn = sqlite3.connect(self.copy_path)
        si_count_before = conn.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0]
        pi_count_before = conn.execute("SELECT COUNT(*) FROM purchase_invoices").fetchone()[0]
        cn_count_before = conn.execute("SELECT COUNT(*) FROM credit_notes").fetchone()[0]
        dn_count_before = conn.execute("SELECT COUNT(*) FROM debit_notes").fetchone()[0]
        conn.close()

        init_database()
        auth.ensure_auth_schema()

        c = get_connection()
        try:
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM sales_invoices").fetchone()[0], si_count_before)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM purchase_invoices").fetchone()[0], pi_count_before)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM credit_notes").fetchone()[0], cn_count_before)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM debit_notes").fetchone()[0], dn_count_before)

            # Old rows must have NULL in new GST columns (not 0.0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM sales_invoices WHERE total_gst_amount IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM sales_invoice_items WHERE gst_percent IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM purchase_invoices WHERE taxable_amount IS NOT NULL OR cgst_amount IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM purchase_invoice_items WHERE cgst_amount IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM credit_notes WHERE total_gst_amount IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM debit_notes WHERE total_gst_amount IS NOT NULL").fetchone()[0], 0)
            self.assertIn("is_pack_qty", {r[1] for r in c.execute("PRAGMA table_info(credit_note_items)")})
        finally:
            c.close()

        ensure_gst_ledgers()
        bs = BalanceSheetDAO.get_balance_sheet()
        unclassified_ids = {r["ledger_id"] for r in bs["unclassified"]}
        for role in GST_ROLES:
            led = LedgerDAO.get_by_system_role(role)
            self.assertIsNotNone(led)
            self.assertIsNotNone(led["account_group_id"])
            self.assertNotIn(led["id"], unclassified_ids)

        tb = TrialBalanceDAO.get_trial_balance()
        self.assertGreater(tb["totals"]["ledger_count"], 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
