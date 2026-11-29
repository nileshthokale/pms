"""
TEST B — Synthetic isolated DB: two-year closing journal, no double-transfer, reopen/re-close.

Uses a fresh temp SQLite DB (never touches data/pharmacy.db).
Sub-tests:
  B1: Close FY 2025-2026 (income 100,000, expense 40,000 -> net profit 60,000)
  B2: Close FY 2026-2027 (income 50,000, expense 20,000 -> transfers 30,000, NOT 90,000)
  B3: Double-close raises FinancialYearError; reopen deletes closing JE & reverts BS;
      re-close succeeds and transfers 30,000 again.
"""

import os
import sqlite3
import sys
import tempfile
import traceback

# ── Redirect DB to a fresh temp file BEFORE importing any app module ──────
_tmpfile = tempfile.NamedTemporaryFile(
    prefix="fy_test_b_", suffix=".db",
    dir="fy_test_sandbox",
    delete=False,
)
_tmpfile.close()
TEMP_DB = _tmpfile.name

os.environ["PHARMACY_DB"] = TEMP_DB
os.environ.pop("PHARMACY_MODE", None)
os.environ.pop("PHARMACY_TEST_RELEASE", None)

# ── Now import app modules ──────────────────────────────────────────────────
from database.connection import init_database, get_connection  # noqa: E402
from database import financial_year  # noqa: E402
from database.account_roles import (  # noqa: E402
    ensure_account_groups,
    ensure_system_ledgers,
    migrate_legacy_ledger_groups,
)
from database.profit_loss_dao import ProfitLossDAO  # noqa: E402
from database.balance_sheet_dao import BalanceSheetDAO  # noqa: E402

RESULTS: list[tuple[str, str, str]] = []


def record(name: str, passed: bool, detail: str = "") -> None:
    status = "PASS" if passed else "FAIL"
    RESULTS.append((name, status, detail))
    print(f"  [{status}] {name}: {detail}")


def run_test(label: str, fn):
    print(f"\n{'='*60}\nRunning {label}\n{'='*60}")
    try:
        fn()
    except Exception:
        tb = traceback.format_exc()
        record(label, False, f"EXCEPTION:\n{tb}")


# ── Seed the isolated DB ───────────────────────────────────────────────────
init_database()
financial_year.ensure_financial_year_schema()
ensure_account_groups()
ensure_system_ledgers()
migrate_legacy_ledger_groups()

conn0 = get_connection()
try:
    conn0.execute(
        "INSERT INTO financial_years (name, start_date, end_date, is_active, created_at) "
        "VALUES ('2025-2026', '2025-04-01', '2026-03-31', 0, '2025-04-01T00:00:00')"
    )
    FY26_ID = conn0.execute(
        "SELECT id FROM financial_years WHERE name='2025-2026'"
    ).fetchone()[0]

    conn0.execute(
        "INSERT INTO financial_years (name, start_date, end_date, is_active, created_at) "
        "VALUES ('2026-2027', '2026-04-01', '2027-03-31', 1, '2026-04-01T00:00:00')"
    )
    FY27_ID = conn0.execute(
        "SELECT id FROM financial_years WHERE name='2026-2027'"
    ).fetchone()[0]
    conn0.commit()
finally:
    conn0.close()

print(f"Created FY26_ID={FY26_ID}, FY27_ID={FY27_ID}")

conn1 = get_connection()
try:
    inc_grp = conn1.execute(
        "SELECT id, group_name FROM account_groups WHERE statement_type='INCOME' LIMIT 1"
    ).fetchone()
    exp_grp = conn1.execute(
        "SELECT id, group_name FROM account_groups WHERE statement_type='EXPENSE' LIMIT 1"
    ).fetchone()
    eq_grp = conn1.execute(
        "SELECT id, group_name FROM account_groups WHERE statement_type='EQUITY' LIMIT 1"
    ).fetchone()
    asset_grp = conn1.execute(
        "SELECT id, group_name FROM account_groups WHERE statement_type='ASSET' LIMIT 1"
    ).fetchone()

    INC_GID = inc_grp["id"]
    EXP_GID = exp_grp["id"]
    EQ_GID = eq_grp["id"]
    ASSET_GID = asset_grp["id"]

    sales_row = conn1.execute(
        "SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id "
        "WHERE g.statement_type='INCOME' LIMIT 1"
    ).fetchone()
    if not sales_row:
        conn1.execute(
            "INSERT INTO account_ledgers (ledger_name, account_group, opening_balance, opening_balance_type, account_group_id) "
            "VALUES ('Sales', ?, 0.0, 'Credit', ?)",
            (inc_grp["group_name"], INC_GID),
        )
        SALES_LID = conn1.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        SALES_LID = sales_row[0]

    purch_row = conn1.execute(
        "SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id "
        "WHERE g.statement_type='EXPENSE' LIMIT 1"
    ).fetchone()
    if not purch_row:
        conn1.execute(
            "INSERT INTO account_ledgers (ledger_name, account_group, opening_balance, opening_balance_type, account_group_id) "
            "VALUES ('Purchase', ?, 0.0, 'Debit', ?)",
            (exp_grp["group_name"], EXP_GID),
        )
        PURCH_LID = conn1.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        PURCH_LID = purch_row[0]

    cash_row = conn1.execute(
        "SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id "
        "WHERE g.statement_type='ASSET' LIMIT 1"
    ).fetchone()
    if not cash_row:
        conn1.execute(
            "INSERT INTO account_ledgers (ledger_name, account_group, opening_balance, opening_balance_type, account_group_id) "
            "VALUES ('Cash', ?, 0.0, 'Debit', ?)",
            (asset_grp["group_name"], ASSET_GID),
        )
        CASH_LID = conn1.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        CASH_LID = cash_row[0]

    conn1.commit()
    print(f"Ledgers: Sales={SALES_LID}, Purchase={PURCH_LID}, Cash={CASH_LID}")

    # Seed balanced double-entry transactions:
    # FY 2025-2026: Sales 100,000 (Dr Cash 100k, Cr Sales 100k), Purchase 40,000 (Dr Purchase 40k, Cr Cash 40k)
    # FY 2026-2027: Sales 50,000 (Dr Cash 50k, Cr Sales 50k), Purchase 20,000 (Dr Purchase 20k, Cr Cash 20k)
    txns = [
        # FY26 Sale
        (CASH_LID,  "2025-10-01", "10:00:00", "SALES",    "2025-2026-001", "sales_invoice",    1, "FY26 income cash",   100000.0, 0.0),
        (SALES_LID, "2025-10-01", "10:00:00", "SALES",    "2025-2026-001", "sales_invoice",    1, "FY26 income seed",        0.0, 100000.0),
        # FY26 Purchase
        (PURCH_LID, "2025-10-02", "10:00:00", "PURCHASE", "2025-2026-P01", "purchase_invoice", 1, "FY26 expense seed",   40000.0, 0.0),
        (CASH_LID,  "2025-10-02", "10:00:00", "PURCHASE", "2025-2026-P01", "purchase_invoice", 1, "FY26 expense cash",       0.0, 40000.0),
        # FY27 Sale
        (CASH_LID,  "2026-10-01", "10:00:00", "SALES",    "2026-2027-001", "sales_invoice",    2, "FY27 income cash",    50000.0, 0.0),
        (SALES_LID, "2026-10-01", "10:00:00", "SALES",    "2026-2027-001", "sales_invoice",    2, "FY27 income seed",        0.0, 50000.0),
        # FY27 Purchase
        (PURCH_LID, "2026-10-02", "10:00:00", "PURCHASE", "2026-2027-P01", "purchase_invoice", 2, "FY27 expense seed",   20000.0, 0.0),
        (CASH_LID,  "2026-10-02", "10:00:00", "PURCHASE", "2026-2027-P01", "purchase_invoice", 2, "FY27 expense cash",       0.0, 20000.0),
    ]
    conn1.executemany(
        "INSERT INTO ledger_transactions "
        "(ledger_id, transaction_date, transaction_time, voucher_type, voucher_no, "
        "reference_type, reference_id, description, debit, credit) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        txns,
    )
    conn1.commit()
    print("Seeded balanced double-entry ledger transactions")
finally:
    conn1.close()


# ─────────────────────────────────────────────────────────────────────────
# B1 — close FY 2025-2026 -> closing journal on 2026-03-31
# ─────────────────────────────────────────────────────────────────────────
def test_b1():
    result = financial_year.close_financial_year(FY26_ID)
    print(f"    close_financial_year(FY26_ID) returned: {result}")

    conn = get_connection()
    try:
        je = conn.execute(
            "SELECT * FROM journal_entries WHERE COALESCE(is_closing,0)=1 AND closing_fy_id=?",
            (FY26_ID,),
        ).fetchone()
        if je is None:
            record("B1-closing-je-exists", False, "No closing journal entry found for FY26")
            return

        record("B1-closing-je-exists", True, f"JE id={je['id']} voucher={je['voucher_no']} date={je['entry_date']}")
        record("B1-closing-je-date", je["entry_date"] == "2026-03-31",
               f"entry_date={je['entry_date']} (expected 2026-03-31)")

        items = conn.execute(
            "SELECT SUM(debit), SUM(credit) FROM journal_entry_items WHERE journal_entry_id=?",
            (je["id"],),
        ).fetchone()
        total_debit = items[0] or 0.0
        total_credit = items[1] or 0.0
        record("B1-je-balanced", abs(total_debit - total_credit) < 0.02,
               f"JE items: debit={total_debit:.2f} credit={total_credit:.2f}")

        eq_line = conn.execute(
            "SELECT COALESCE(SUM(credit),0)-COALESCE(SUM(debit),0) AS net FROM journal_entry_items "
            "WHERE journal_entry_id=? AND ledger_id IN ("
            "  SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id WHERE g.statement_type='EQUITY'"
            ")",
            (je["id"],),
        ).fetchone()
        net_to_equity = eq_line[0] or 0.0
        record("B1-net-profit-60000", abs(net_to_equity - 60000.0) < 0.02,
               f"Net to equity: {net_to_equity:.2f} (expected 60000.00)")

        bs26 = BalanceSheetDAO.get_balance_sheet("2026-03-31")
        record("B1-bs-balanced", bs26["totals"]["status"] == "BALANCED",
               f"BS 2026-03-31 status={bs26['totals']['status']} assets={bs26['totals']['total_assets']:.2f} equity={bs26['totals']['total_equity']:.2f}")

        pl = ProfitLossDAO.get_profit_loss("2025-04-01", "2026-03-31")
        income_rows = pl.get("income") or []
        expense_rows = pl.get("expenses") or []
        total_income = sum(r["amount"] for r in income_rows)
        total_expense = sum(r["amount"] for r in expense_rows)
        record("B1-pl-intact",
               abs(total_income - 100000.0) < 0.02 and abs(total_expense - 40000.0) < 0.02,
               f"P&L 2025-2026 income={total_income:.2f} expenses={total_expense:.2f} (expected 100000.00 / 40000.00)")
    finally:
        conn.close()

run_test("B1", test_b1)


# ─────────────────────────────────────────────────────────────────────────
# B2 — close FY 2026-2027 -> net profit 30,000 transferred (no double transfer)
# ─────────────────────────────────────────────────────────────────────────
def test_b2():
    result = financial_year.close_financial_year(FY27_ID)
    print(f"    close_financial_year(FY27_ID) returned: {result}")

    conn = get_connection()
    try:
        je_count = conn.execute(
            "SELECT COUNT(*) FROM journal_entries WHERE COALESCE(is_closing,0)=1"
        ).fetchone()[0]
        record("B2-two-closing-jes", je_count == 2,
               f"Closing JE count: {je_count} (expected 2)")

        je27 = conn.execute(
            "SELECT * FROM journal_entries WHERE COALESCE(is_closing,0)=1 AND closing_fy_id=?",
            (FY27_ID,),
        ).fetchone()
        if je27 is None:
            record("B2-fy27-je-exists", False, "No FY27 closing JE")
            return

        record("B2-fy27-je-date", je27["entry_date"] == "2027-03-31",
               f"entry_date={je27['entry_date']} (expected 2027-03-31)")

        eq_line = conn.execute(
            "SELECT COALESCE(SUM(credit),0)-COALESCE(SUM(debit),0) AS net FROM journal_entry_items "
            "WHERE journal_entry_id=? AND ledger_id IN ("
            "  SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id WHERE g.statement_type='EQUITY'"
            ")",
            (je27["id"],),
        ).fetchone()
        net_to_equity = eq_line[0] or 0.0
        record("B2-net-profit-30000", abs(net_to_equity - 30000.0) < 0.02,
               f"FY27 net to equity: {net_to_equity:.2f} (expected 30000.00)")

        eq_total = conn.execute(
            "SELECT COALESCE(SUM(credit),0)-COALESCE(SUM(debit),0) FROM journal_entry_items "
            "WHERE ledger_id IN ("
            "  SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id WHERE g.statement_type='EQUITY'"
            ")",
        ).fetchone()[0]
        record("B2-total-equity-90000", abs(eq_total - 90000.0) < 0.02,
               f"Total equity across both FYs: {eq_total:.2f} (expected 90000.00)")

        bs27 = BalanceSheetDAO.get_balance_sheet("2027-03-31")
        record("B2-bs-balanced", bs27["totals"]["status"] == "BALANCED",
               f"BS 2027-03-31 status={bs27['totals']['status']} assets={bs27['totals']['total_assets']:.2f} equity={bs27['totals']['total_equity']:.2f}")

        pl26 = ProfitLossDAO.get_profit_loss("2025-04-01", "2026-03-31")
        total_income26 = sum(r["amount"] for r in (pl26.get("income") or []))
        total_exp26 = sum(r["amount"] for r in (pl26.get("expenses") or []))
        record("B2-fy26-pl-unchanged",
               abs(total_income26 - 100000.0) < 0.02 and abs(total_exp26 - 40000.0) < 0.02,
               f"FY26 P&L after FY27 close: income={total_income26:.2f} exp={total_exp26:.2f}")

        pl27 = ProfitLossDAO.get_profit_loss("2026-04-01", "2027-03-31")
        total_income27 = sum(r["amount"] for r in (pl27.get("income") or []))
        total_exp27 = sum(r["amount"] for r in (pl27.get("expenses") or []))
        record("B2-fy27-pl-intact",
               abs(total_income27 - 50000.0) < 0.02 and abs(total_exp27 - 20000.0) < 0.02,
               f"FY27 P&L intact: income={total_income27:.2f} exp={total_exp27:.2f}")
    finally:
        conn.close()

run_test("B2", test_b2)


# ─────────────────────────────────────────────────────────────────────────
# B3 — double-close raises error; reopen; re-close succeeds
# ─────────────────────────────────────────────────────────────────────────
def test_b3():
    try:
        financial_year.close_financial_year(FY27_ID)
        record("B3-double-close-raises", False,
               "Expected FinancialYearError but no exception was raised")
    except financial_year.FinancialYearError as e:
        record("B3-double-close-raises", True, f"FinancialYearError: {e}")
    except Exception as e:
        record("B3-double-close-raises", False,
               f"Wrong exception type {type(e).__name__}: {e}")

    try:
        reopen_result = financial_year.reopen_financial_year(FY27_ID)
        record("B3-reopen-ok", True, f"reopen returned: {reopen_result.get('name')}")
    except Exception as e:
        record("B3-reopen-ok", False, f"reopen failed: {e}")
        return

    conn = get_connection()
    try:
        je_count = conn.execute(
            "SELECT COUNT(*) FROM journal_entries WHERE COALESCE(is_closing,0)=1"
        ).fetchone()[0]
        record("B3-fy27-je-deleted", je_count == 1,
               f"Closing JEs after reopen: {je_count} (expected 1 - only FY26)")

        bs_reopen = BalanceSheetDAO.get_balance_sheet("2027-03-31")
        eq_after_reopen = bs_reopen["totals"]["total_equity"]
        record("B3-equity-reverts-to-60000", abs(eq_after_reopen - 60000.0) < 0.02,
               f"BS equity after reopen: {eq_after_reopen:.2f} (status={bs_reopen['totals']['status']}, expected 60000.00)")
    finally:
        conn.close()

    try:
        result = financial_year.close_financial_year(FY27_ID)
        record("B3-reclose-ok", True, f"re-close returned: {result}")
    except Exception as e:
        record("B3-reclose-ok", False, f"re-close failed: {e}")
        return

    conn2 = get_connection()
    try:
        je27_new = conn2.execute(
            "SELECT * FROM journal_entries WHERE COALESCE(is_closing,0)=1 AND closing_fy_id=?",
            (FY27_ID,),
        ).fetchone()
        if je27_new:
            eq_line = conn2.execute(
                "SELECT COALESCE(SUM(credit),0)-COALESCE(SUM(debit),0) AS net FROM journal_entry_items "
                "WHERE journal_entry_id=? AND ledger_id IN ("
                "  SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id WHERE g.statement_type='EQUITY'"
                ")",
                (je27_new["id"],),
            ).fetchone()
            net = eq_line[0] or 0.0
            record("B3-reclose-transfers-30000", abs(net - 30000.0) < 0.02,
                   f"Re-close net to equity: {net:.2f} (expected 30000.00)")
            bs_final = BalanceSheetDAO.get_balance_sheet("2027-03-31")
            record("B3-final-bs-balanced", bs_final["totals"]["status"] == "BALANCED",
                   f"Final BS status={bs_final['totals']['status']} equity={bs_final['totals']['total_equity']:.2f}")
        else:
            record("B3-reclose-transfers-30000", False, "No closing JE found after re-close")
    finally:
        conn2.close()

run_test("B3", test_b3)


try:
    os.remove(TEMP_DB)
except Exception:
    pass


print("\n" + "="*60)
print("TEST B SUMMARY")
print("="*60)
passed = sum(1 for _, s, _ in RESULTS if s == "PASS")
failed = sum(1 for _, s, _ in RESULTS if s == "FAIL")
for name, status, detail in RESULTS:
    marker = "✓" if status == "PASS" else "✗"
    short = detail[:120].replace("\n", " ")
    print(f"  {marker} [{status}] {name}: {short}")

print(f"\n  Total: {passed} PASS, {failed} FAIL out of {len(RESULTS)}")

if failed:
    sys.exit(1)
