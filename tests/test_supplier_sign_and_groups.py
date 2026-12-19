"""Tests for supplier opening-balance sign normalisation, account_group_id
assignment, extended _CLASSIFICATION_MAP, and SupplierDAO rename guard."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest

from database.account_group_dao import AccountGroupDAO
from database.account_roles import (
    ensure_account_groups,
    migrate_legacy_ledger_groups,
    resolve_account_group_id,
)
from database.connection import get_connection, init_database
from database.customer_dao import CustomerDAO
from database.ledger_dao import LedgerDAO
from database.migrate_supplier_sign_and_groups import run_migration
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO


class TestSupplierSignAndGroups(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="pms_test_sup_sign_")
        self.db_path = os.path.join(self.tmp_dir, "test.db")
        self._orig_env = os.environ.get("PHARMACY_DB")
        os.environ["PHARMACY_DB"] = self.db_path
        init_database()
        ensure_account_groups()

    def tearDown(self):
        if self._orig_env is not None:
            os.environ["PHARMACY_DB"] = self._orig_env
        else:
            os.environ.pop("PHARMACY_DB", None)
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _gid(self, name: str) -> int:
        g = AccountGroupDAO.get_by_name(name)
        self.assertIsNotNone(g, f"Expected account group {name!r}")
        return g["id"]

    # ── _CLASSIFICATION_MAP & resolve_account_group_id ───────────────
    def test_classification_map_extensions(self):
        conn = get_connection()
        try:
            cur = conn.cursor()
            self.assertEqual(
                resolve_account_group_id(cur, "Direct Income"), self._gid("Income")
            )
            self.assertEqual(
                resolve_account_group_id(cur, "Indirect Income"), self._gid("Income")
            )
            self.assertEqual(
                resolve_account_group_id(cur, "Direct Expenses"),
                self._gid("Operating Expenses"),
            )
            self.assertEqual(
                resolve_account_group_id(cur, "Indirect Expenses"),
                self._gid("Operating Expenses"),
            )
            self.assertEqual(
                resolve_account_group_id(cur, "Capital Account"), self._gid("Capital")
            )
            self.assertEqual(
                resolve_account_group_id(cur, "Sundry Creditors"),
                self._gid("Current Liabilities"),
            )
            self.assertEqual(
                resolve_account_group_id(cur, "Sundry Debtors"),
                self._gid("Current Assets"),
            )
            # No "Investments" group in default hierarchy -> unmapped (None)
            self.assertIsNone(resolve_account_group_id(cur, "Investments"))
        finally:
            conn.close()

        # When an "Investments" group DOES exist, resolve_account_group_id maps to it
        inv_gid = AccountGroupDAO.insert(
            "Investments", statement_type="ASSET", normal_balance="DEBIT"
        )
        conn = get_connection()
        try:
            self.assertEqual(
                resolve_account_group_id(conn.cursor(), "Investments"), inv_gid
            )
        finally:
            conn.close()

    # ── Sign normalisation migration ─────────────────────────────────
    def test_migration_normalises_matching_only_and_is_idempotent(self):
        conn = get_connection()
        try:
            cur = conn.cursor()
            # 1. Valid migrated supplier: sup=-1000, ledger=1000 Credit
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('LEGACY SUP OK', 'Sundry Creditors', ?, 1000.0, 'Credit')",
                (self._gid("Current Liabilities"),),
            )
            l_ok = cur.lastrowid
            cur.execute(
                "INSERT INTO suppliers (supplier_name, opening_balance, ledger_id) VALUES ('LEGACY SUP OK', -1000.0, ?)",
                (l_ok,),
            )
            s_ok = cur.lastrowid

            # 2. Mismatch: sup=-500, ledger=400 Credit -> must NOT modify, must flag
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('MISMATCH SUP', 'Sundry Creditors', ?, 400.0, 'Credit')",
                (self._gid("Current Liabilities"),),
            )
            l_mm = cur.lastrowid
            cur.execute(
                "INSERT INTO suppliers (supplier_name, opening_balance, ledger_id) VALUES ('MISMATCH SUP', -500.0, ?)",
                (l_mm,),
            )
            s_mm = cur.lastrowid

            # 3. Debit ledger type: sup=-300, ledger=300 Debit -> must NOT modify, must flag
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('DEBIT SUP', 'Sundry Creditors', ?, 300.0, 'Debit')",
                (self._gid("Current Liabilities"),),
            )
            l_dr = cur.lastrowid
            cur.execute(
                "INSERT INTO suppliers (supplier_name, opening_balance, ledger_id) VALUES ('DEBIT SUP', -300.0, ?)",
                (l_dr,),
            )
            s_dr = cur.lastrowid

            # 4. Unlinked supplier with negative OB -> must NOT modify, must flag
            cur.execute(
                "INSERT INTO suppliers (supplier_name, opening_balance, ledger_id) VALUES ('ORPHAN SUP', -200.0, NULL)"
            )
            s_un = cur.lastrowid

            # 5. NULL account_group_id ledgers
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('NULL SC', 'Sundry Creditors', NULL, 0.0, 'Credit')"
            )
            l_null_sc = cur.lastrowid
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('DISC REC', 'Direct Income', NULL, 0.0, 'Debit')"
            )
            l_disc_rec = cur.lastrowid
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('UNKNOWN INV', 'Investments', NULL, 0.0, 'Debit')"
            )
            l_inv = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        tb_before = TrialBalanceDAO.get_totals()

        # Dry run rolls back everything
        dry = run_migration(db_path=self.db_path, dry_run=True)
        self.assertEqual(dry["status"], "dry_run")
        self.assertEqual(dry["suppliers_normalized_count"], 1)
        self.assertEqual(dry["suppliers_flagged_count"], 3)
        self.assertEqual(dry["groups_assigned_count"], 2)
        self.assertEqual(dry["groups_unmapped_count"], 1)
        self.assertEqual(SupplierDAO.get_by_id(s_ok)["opening_balance"], -1000.0)
        self.assertIsNone(LedgerDAO.get_ledger_by_id(l_null_sc)["account_group_id"])

        # Apply run 1
        res1 = run_migration(db_path=self.db_path, dry_run=False)
        self.assertEqual(res1["status"], "success")
        self.assertEqual(res1["suppliers_normalized_count"], 1)
        self.assertEqual(res1["suppliers_flagged_count"], 3)
        self.assertEqual(res1["groups_assigned_count"], 2)
        self.assertEqual(res1["groups_unmapped_count"], 1)
        self.assertEqual(res1["groups_unmapped"][0]["ledger_id"], l_inv)

        self.assertEqual(SupplierDAO.get_by_id(s_ok)["opening_balance"], 1000.0)
        self.assertEqual(SupplierDAO.get_by_id(s_mm)["opening_balance"], -500.0)
        self.assertEqual(SupplierDAO.get_by_id(s_dr)["opening_balance"], -300.0)
        self.assertEqual(SupplierDAO.get_by_id(s_un)["opening_balance"], -200.0)

        self.assertEqual(
            LedgerDAO.get_ledger_by_id(l_null_sc)["account_group_id"],
            self._gid("Current Liabilities"),
        )
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(l_disc_rec)["account_group_id"],
            self._gid("Income"),
        )
        self.assertIsNone(LedgerDAO.get_ledger_by_id(l_inv)["account_group_id"])

        # TB totals completely unchanged
        tb_after = TrialBalanceDAO.get_totals()
        self.assertEqual(tb_before, tb_after)

        # Apply run 2: 0 rows changed (idempotent)
        res2 = run_migration(db_path=self.db_path, dry_run=False)
        self.assertEqual(res2["suppliers_normalized_count"], 0)
        self.assertEqual(res2["groups_assigned_count"], 0)
        self.assertEqual(res2["suppliers_flagged_count"], 3)
        self.assertEqual(res2["groups_unmapped_count"], 1)

    # ── Targeted id=67 DISCOUNT GIVEN override ───────────────────────
    def test_discount_given_override_only_when_zero_balance_and_txns(self):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO account_ledgers (id, ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES (67, 'DISCOUNT GIVEN', 'Investments', NULL, 0.0, 'Debit')"
            )
            conn.commit()
        finally:
            conn.close()

        res = run_migration(db_path=self.db_path, dry_run=False)
        self.assertEqual(res["groups_assigned_count"], 1)
        self.assertEqual(len(res["reversible_overrides"]), 1)
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(67)["account_group_id"],
            self._gid("Operating Expenses"),
        )

    def test_discount_given_override_blocked_when_nonzero_balance(self):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO account_ledgers (id, ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES (67, 'DISCOUNT GIVEN', 'Investments', NULL, 100.0, 'Debit')"
            )
            conn.commit()
        finally:
            conn.close()

        res = run_migration(db_path=self.db_path, dry_run=False)
        self.assertEqual(res["groups_assigned_count"], 0)
        self.assertEqual(res["groups_unmapped_count"], 1)
        self.assertIsNone(LedgerDAO.get_ledger_by_id(67)["account_group_id"])

    # ── SupplierDAO / CustomerDAO group_id + rename guard ────────────
    def test_party_daos_set_account_group_id_and_supplier_rename_guard(self):
        sup_id = SupplierDAO.insert("Acme Pharma", opening_balance=2500.0)
        sup_lid = SupplierDAO.get_ledger_id(sup_id)
        sup_led = LedgerDAO.get_ledger_by_id(sup_lid)
        self.assertEqual(sup_led["account_group"], "Sundry Creditors")
        self.assertEqual(sup_led["account_group_id"], self._gid("Current Liabilities"))
        self.assertEqual(sup_led["opening_balance"], 2500.0)
        self.assertEqual(sup_led["opening_balance_type"], "Credit")
        self.assertEqual(sup_led["ledger_name"], "Supplier - Acme Pharma")

        # Non-migrated ("Supplier - ") ledger IS renamed on update
        SupplierDAO.update(sup_id, "Acme Pharma Ltd", opening_balance=2500.0)
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(sup_lid)["ledger_name"],
            "Supplier - Acme Pharma Ltd",
        )

        # Customer insert + group_id
        cust_id = CustomerDAO.insert("Alpha Clinic", opening_balance=1200.0)
        cust_lid = CustomerDAO.get_ledger_id(cust_id)
        cust_led = LedgerDAO.get_ledger_by_id(cust_lid)
        self.assertEqual(cust_led["account_group"], "Sundry Debtors")
        self.assertEqual(cust_led["account_group_id"], self._gid("Current Assets"))
        self.assertEqual(cust_led["opening_balance"], 1200.0)
        self.assertEqual(cust_led["opening_balance_type"], "Debit")

        # Migrated supplier (no "Supplier - " prefix, NULL account_group_id)
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id, opening_balance, opening_balance_type) "
                "VALUES ('BHARAT SURGICALS', 'Sundry Creditors', NULL, 38401.0, 'Credit')"
            )
            mig_lid = cur.lastrowid
            cur.execute(
                "INSERT INTO suppliers (supplier_name, opening_balance, ledger_id) VALUES ('BHARAT SURGICALS', 38401.0, ?)",
                (mig_lid,),
            )
            mig_sid = cur.lastrowid

            # Supplier without ledger yet (update creates ledger with group_id)
            cur.execute(
                "INSERT INTO suppliers (supplier_name, opening_balance, ledger_id) VALUES ('NO LEDGER SUP', 500.0, NULL)"
            )
            no_led_sid = cur.lastrowid

            # Customer without ledger yet (update creates ledger with group_id)
            cur.execute(
                "INSERT INTO customers (customer_name, opening_balance, ledger_id) VALUES ('NO LEDGER CUST', 300.0, NULL)"
            )
            no_led_cid = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        # Editing migrated supplier preserves ledger_name, Credit opening, AND fills group_id
        SupplierDAO.update(mig_sid, "BHARAT SURGICALS", city="PUNE", opening_balance=38401.0)
        mig_led = LedgerDAO.get_ledger_by_id(mig_lid)
        self.assertEqual(mig_led["ledger_name"], "BHARAT SURGICALS")
        self.assertEqual(mig_led["opening_balance"], 38401.0)
        self.assertEqual(mig_led["opening_balance_type"], "Credit")
        self.assertEqual(mig_led["account_group_id"], self._gid("Current Liabilities"))

        # Even if supplier_name changes, migrated ledger name is preserved
        SupplierDAO.update(mig_sid, "BHARAT SURGICALS PVT", opening_balance=38401.0)
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(mig_lid)["ledger_name"], "BHARAT SURGICALS"
        )

        # Missing-ledger update paths populate account_group_id
        SupplierDAO.update(no_led_sid, "NO LEDGER SUP", opening_balance=500.0)
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(SupplierDAO.get_ledger_id(no_led_sid))["account_group_id"],
            self._gid("Current Liabilities"),
        )
        CustomerDAO.update(no_led_cid, "NO LEDGER CUST", opening_balance=300.0)
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(CustomerDAO.get_ledger_id(no_led_cid))["account_group_id"],
            self._gid("Current Assets"),
        )

    def test_migrate_legacy_ledger_groups_maps_direct_income_leaves_investments(self):
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id) "
                "VALUES ('DISC IN', 'Direct Income', NULL)"
            )
            l_in = cur.lastrowid
            cur.execute(
                "INSERT INTO account_ledgers (ledger_name, account_group, account_group_id) "
                "VALUES ('INV TEST', 'Investments', NULL)"
            )
            l_inv = cur.lastrowid
            conn.commit()
        finally:
            conn.close()

        res = migrate_legacy_ledger_groups()
        self.assertEqual(res["migrated"], 1)
        self.assertEqual(res["skipped_unmapped"], 1)
        self.assertEqual(
            LedgerDAO.get_ledger_by_id(l_in)["account_group_id"],
            self._gid("Income"),
        )
        self.assertIsNone(LedgerDAO.get_ledger_by_id(l_inv)["account_group_id"])


if __name__ == "__main__":
    unittest.main()
