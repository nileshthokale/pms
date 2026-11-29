"""
TEST A — Real-database copy: schema upgrade + 1 April rollover + billing day.
Runs entirely against fy_test_sandbox/copy_a/pharmacy.db; never touches
data/pharmacy.db.

Sub-tests:
  A1: Schema upgrade + integrity check + unchanged table row counts
  A2: Pre-rollover snapshot as of 2027-03-31 (all customers, suppliers, cash, bank, stock, TB)
  A3: Rollover to 2027-04-01 (backup + validate_backup + 1 notification + idempotent 2nd call)
  A5: Opening balances as of 2027-04-01 match A2 closing snapshot identically
  A6: Report stability (P&L, Trial Balance, Balance Sheet, GST) for FY 2026-2027 vs fresh copy
  A4: First sale ('2027-2028-001') and first receipt ('2027-2028-CR-0001') on 2027-04-01
  A7: Mini billing day (3 sales w/ FEFO, 1 CN return, 1 purchase w/ 2 batches + free qty,
      1 customer receipt, 1 supplier payment, 1 journal entry)
"""

import os
import pathlib
import shutil
import sqlite3
import sys
import traceback
from datetime import date

# ── 0. Redirect DB BEFORE importing any application code ──────────────────
PROD_DB = str(pathlib.Path("data/pharmacy.db").resolve())
SANDBOX = pathlib.Path("fy_test_sandbox/copy_a")
SANDBOX.mkdir(parents=True, exist_ok=True)
COPY_DB = str(SANDBOX / "pharmacy.db")

if os.path.normcase(os.path.abspath(COPY_DB)) == os.path.normcase(
    os.path.abspath(PROD_DB)
):
    sys.exit("SAFETY ABORT: sandbox path == production path!")

# Clear prior backups inside sandbox copy_a/backups so A3 counts are clean
backup_dir_path = SANDBOX / "backups"
if backup_dir_path.exists():
    shutil.rmtree(backup_dir_path)

shutil.copy2(PROD_DB, COPY_DB)

os.environ["PHARMACY_DB"] = COPY_DB
os.environ.pop("PHARMACY_MODE", None)
os.environ.pop("PHARMACY_TEST_RELEASE", None)


def _row_counts_sqlite(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        tbls = [
            "sales_invoices",
            "purchase_invoices",
            "ledger_transactions",
            "stock_batches",
            "customers",
            "suppliers",
        ]
        return {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tbls
        }
    finally:
        conn.close()


prod_counts = _row_counts_sqlite(PROD_DB)

from database.connection import init_database  # noqa: E402
from database import financial_year, backup_restore  # noqa: E402
from database.ledger_report_dao import LedgerReportDAO  # noqa: E402
from database.cash_book_dao import CashBookDAO  # noqa: E402
from database.bank_book_dao import BankBookDAO  # noqa: E402
from database.trial_balance_dao import TrialBalanceDAO  # noqa: E402
from database.profit_loss_dao import ProfitLossDAO  # noqa: E402
from database.balance_sheet_dao import BalanceSheetDAO  # noqa: E402
from database.gst_report_dao import GSTReportDAO  # noqa: E402
from database.sales_dao import SalesDAO  # noqa: E402
from database.purchase_dao import PurchaseDAO  # noqa: E402
from database.credit_note_dao import CreditNoteDAO  # noqa: E402
from database.customer_receipt_dao import CustomerReceiptDAO  # noqa: E402
from database.supplier_payment_dao import SupplierPaymentDAO  # noqa: E402
from database.journal_dao import JournalDAO  # noqa: E402
from database.item_dao import ItemDAO  # noqa: E402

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


# ─────────────────────────────────────────────────────────────────────────
# A1 — init_database on copy; verify schema + integrity + row counts
# ─────────────────────────────────────────────────────────────────────────
def test_a1():
    init_database()
    financial_year.ensure_financial_year_schema()

    conn = sqlite3.connect(COPY_DB)
    try:
        ic = conn.execute("PRAGMA integrity_check").fetchone()[0]
        record("A1-integrity", ic == "ok", f"PRAGMA integrity_check = {ic}")

        je_cols = {r[1] for r in conn.execute("PRAGMA table_info(journal_entries)").fetchall()}
        record("A1-is_closing-col", "is_closing" in je_cols, f"journal_entries cols: {sorted(je_cols)}")
        record("A1-closing_fy_id-col", "closing_fy_id" in je_cols, f"closing_fy_id present: {'closing_fy_id' in je_cols}")

        copy_counts = _row_counts_sqlite(COPY_DB)
        for t, prod_n in prod_counts.items():
            record(f"A1-rowcount-{t}", prod_n == copy_counts[t], f"prod={prod_n} copy={copy_counts[t]}")
    finally:
        conn.close()


run_test("A1", test_a1)


# ─────────────────────────────────────────────────────────────────────────
# A2 — Snapshot before-rollover figures as of 2027-03-31
# ─────────────────────────────────────────────────────────────────────────
A2_SNAPSHOT: dict = {}


def test_a2():
    conn = sqlite3.connect(COPY_DB)
    conn.row_factory = sqlite3.Row
    try:
        cids = [r["id"] for r in conn.execute("SELECT id FROM customers ORDER BY id").fetchall()]
        sids = [r["id"] for r in conn.execute("SELECT id FROM suppliers ORDER BY id").fetchall()]
        stock_qty = float(conn.execute("SELECT COALESCE(SUM(stock_qty), 0.0) FROM stock_batches").fetchone()[0])
        active_fy = conn.execute("SELECT * FROM financial_years WHERE is_active=1").fetchone()
    finally:
        conn.close()

    cust_closing = {}
    for cid in cids:
        rep = LedgerReportDAO.get_customer_ledger(cid, "2026-04-01", "2027-03-31")
        cust_closing[cid] = (round(float(rep["closing_balance"]), 2), rep["closing_balance_type"])

    supp_closing = {}
    for sid in sids:
        rep = LedgerReportDAO.get_supplier_ledger(sid, "2026-04-01", "2027-03-31")
        supp_closing[sid] = (round(float(rep["closing_balance"]), 2), rep["closing_balance_type"])

    cash_closing = round(float(CashBookDAO.get_closing_balance("2026-04-01", "2027-03-31")), 2)
    bank_closing = round(float(BankBookDAO.get_closing_balance("2026-04-01", "2027-03-31")), 2)
    tb_totals = TrialBalanceDAO.get_totals("2027-03-31")

    A2_SNAPSHOT.update({
        "customers": cust_closing,
        "suppliers": supp_closing,
        "cash_closing": cash_closing,
        "bank_closing": bank_closing,
        "stock_qty": stock_qty,
        "tb_totals": tb_totals,
        "active_fy": dict(active_fy) if active_fy else None,
    })

    record(
        "A2-snapshot",
        len(cust_closing) == prod_counts["customers"] and len(supp_closing) == prod_counts["suppliers"],
        (
            f"customers={len(cust_closing)}, suppliers={len(supp_closing)}, "
            f"cash={cash_closing:.2f}, bank={bank_closing:.2f}, stock={stock_qty:.2f}, "
            f"TB debit={tb_totals['total_debit']:.2f} credit={tb_totals['total_credit']:.2f}"
        ),
    )


run_test("A2", test_a2)


# ─────────────────────────────────────────────────────────────────────────
# A3 — Simulate rollover to 2027-04-01
# ─────────────────────────────────────────────────────────────────────────
def test_a3():
    financial_year.consume_rollover_notifications()
    financial_year.consume_rollover_errors()

    result = financial_year.ensure_default_financial_year(today=date(2027, 4, 1))
    fy_new = financial_year.get_active_financial_year()
    record("A3-new-fy-active", fy_new is not None and fy_new["name"] == "2027-2028",
           f"Active FY: {fy_new['name'] if fy_new else None} (result={result.get('name')})")

    bk_dir = pathlib.Path(COPY_DB).parent / "backups"
    bk_files = sorted(bk_dir.glob("pharmacy_pre_fy_2027-2028*.db")) if bk_dir.exists() else []
    record("A3-backup-exists", len(bk_files) == 1, f"Backups after 1st call: {[f.name for f in bk_files]}")
    if bk_files:
        val = backup_restore.validate_backup(str(bk_files[0]))
        record("A3-backup-valid", bool(val.get("valid")), f"validate_backup valid={val.get('valid')} integrity={val.get('integrity')}")
    else:
        record("A3-backup-valid", False, "No backup found")

    notifs1 = financial_year.consume_rollover_notifications()
    record("A3-notification-count", len(notifs1) == 1, f"Notifications (1st call): {notifs1}")

    # 2nd call must be strict no-op
    financial_year.ensure_default_financial_year(today=date(2027, 4, 1))
    fy_count_27_28 = sum(1 for y in financial_year.get_financial_years() if y["name"] == "2027-2028")
    bk_files2 = sorted(bk_dir.glob("pharmacy_pre_fy_2027-2028*.db")) if bk_dir.exists() else []
    notifs2 = financial_year.consume_rollover_notifications()
    errors = financial_year.consume_rollover_errors()

    record("A3-no-duplicate-fy", fy_count_27_28 == 1, f"2027-2028 FY rows={fy_count_27_28}")
    record("A3-no-second-backup", len(bk_files2) == 1, f"Backup count after 2nd call={len(bk_files2)}")
    record("A3-no-second-notification", len(notifs2) == 0, f"2nd call notifications={notifs2}")
    record("A3-no-errors", len(errors) == 0, f"errors={errors}")


run_test("A3", test_a3)


# ─────────────────────────────────────────────────────────────────────────
# A5 — Opening-balance check as of 2027-04-01 vs A2 snapshot as of 2027-03-31
# ─────────────────────────────────────────────────────────────────────────
def test_a5():
    cust_mismatches = []
    for cid, expected in A2_SNAPSHOT["customers"].items():
        rep = LedgerReportDAO.get_customer_ledger(cid, "2027-04-01", "2028-03-31")
        got = (round(float(rep["opening_balance"]), 2), rep["opening_balance_type"])
        if got != expected:
            cust_mismatches.append((cid, expected, got))
    record("A5-customers-opening-match", len(cust_mismatches) == 0,
           f"Checked {len(A2_SNAPSHOT['customers'])} customers; mismatches={cust_mismatches[:5]}")

    supp_mismatches = []
    for sid, expected in A2_SNAPSHOT["suppliers"].items():
        rep = LedgerReportDAO.get_supplier_ledger(sid, "2027-04-01", "2028-03-31")
        got = (round(float(rep["opening_balance"]), 2), rep["opening_balance_type"])
        if got != expected:
            supp_mismatches.append((sid, expected, got))
    record("A5-suppliers-opening-match", len(supp_mismatches) == 0,
           f"Checked {len(A2_SNAPSHOT['suppliers'])} suppliers; mismatches={supp_mismatches[:5]}")

    cash_open = round(float(CashBookDAO.get_opening_balance("2027-04-01")), 2)
    bank_open = round(float(BankBookDAO.get_opening_balance("2027-04-01")), 2)
    record("A5-cash-opening-match", cash_open == A2_SNAPSHOT["cash_closing"],
           f"cash open={cash_open:.2f} vs A2 closing={A2_SNAPSHOT['cash_closing']:.2f}")
    record("A5-bank-opening-match", bank_open == A2_SNAPSHOT["bank_closing"],
           f"bank open={bank_open:.2f} vs A2 closing={A2_SNAPSHOT['bank_closing']:.2f}")

    conn = sqlite3.connect(COPY_DB)
    try:
        stock_after = float(conn.execute("SELECT COALESCE(SUM(stock_qty), 0.0) FROM stock_batches").fetchone()[0])
    finally:
        conn.close()
    record("A5-stock-opening-match", abs(stock_after - A2_SNAPSHOT["stock_qty"]) < 1e-6,
           f"stock={stock_after:.2f} vs A2={A2_SNAPSHOT['stock_qty']:.2f}")


run_test("A5", test_a5)


# ─────────────────────────────────────────────────────────────────────────
# A6 — Report stability (P&L, Trial Balance, Balance Sheet, GST) for FY 2026-2027
# ─────────────────────────────────────────────────────────────────────────
def test_a6():
    fresh_path = str(SANDBOX / "pharmacy_fresh_a6.db")
    shutil.copy2(PROD_DB, fresh_path)

    def _capture_reports():
        return {
            "pl": ProfitLossDAO.get_profit_loss("2026-04-01", "2027-03-31"),
            "tb": TrialBalanceDAO.get_trial_balance("2027-03-31"),
            "bs": BalanceSheetDAO.get_balance_sheet("2027-03-31"),
            "gst": GSTReportDAO.get_summary("2026-04-01", "2027-03-31"),
        }

    rep_copy = _capture_reports()

    saved_db = os.environ.get("PHARMACY_DB")
    os.environ["PHARMACY_DB"] = fresh_path
    try:
        financial_year.ensure_financial_year_schema()
        rep_fresh = _capture_reports()
    finally:
        os.environ["PHARMACY_DB"] = saved_db
        try:
            os.remove(fresh_path)
        except Exception:
            pass

    for key, label in [("pl", "P&L"), ("tb", "TrialBalance"), ("bs", "BalanceSheet"), ("gst", "GSTSummary")]:
        equal = rep_copy[key] == rep_fresh[key]
        detail = f"{label} identical={equal}"
        if key == "pl":
            detail += f" (income_rows={len(rep_copy[key].get('income', []))}, net_profit={rep_copy[key].get('net_profit')})"
        elif key == "tb":
            detail += f" (totals={rep_copy[key].get('totals')})"
        elif key == "bs":
            detail += f" (totals={rep_copy[key].get('totals')})"
        elif key == "gst":
            detail += f" ({rep_copy[key]})"
        record(f"A6-{key}-stable", equal, detail)


run_test("A6", test_a6)


# ─────────────────────────────────────────────────────────────────────────
# A4 — First bill ('2027-2028-001') and first receipt ('2027-2028-CR-0001')
# ─────────────────────────────────────────────────────────────────────────
def test_a4():
    conn = sqlite3.connect(COPY_DB)
    conn.row_factory = sqlite3.Row
    try:
        cust = conn.execute("SELECT id FROM customers LIMIT 1").fetchone()
        batch = conn.execute(
            "SELECT id, item_id, mrp, pack_size, batch_no, expiry FROM stock_batches "
            "WHERE stock_qty > 10 AND expiry > '2027-05-01' ORDER BY stock_qty DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    amt = float(batch["mrp"] or 100.0)
    bill_id = SalesDAO.insert_invoice(
        bill_no=None,
        sale_date="2027-04-01",
        sale_time="10:00:00",
        sale_type="Cash",
        customer_id=None,
        patient_name="TEST PATIENT A4",
        doctor_id=None,
        discount=0.0,
        paid_amount=amt,
        total_amount=amt,
        round_off=0.0,
        net_amount=amt,
        remarks="TEST A4",
        items=[{
            "item_id": batch["item_id"],
            "stock_batch_id": batch["id"],
            "batch_no": batch["batch_no"],
            "expiry": batch["expiry"],
            "mrp": amt,
            "sale_qty": 1,
            "discount_amount": 0.0,
            "amount": amt,
            "pack_size": str(batch["pack_size"] or "10"),
            "location": "",
        }],
        cn_amount=0.0,
    )

    receipt_id = CustomerReceiptDAO.insert_receipt({
        "voucher_no": None,
        "receipt_date": "2027-04-01",
        "receipt_time": "10:05:00",
        "customer_id": cust["id"],
        "receipt_mode": "Cash",
        "amount": 100.0,
        "reference_no": "",
        "remarks": "TEST A4 RECEIPT",
    }, allocations=[])

    conn2 = sqlite3.connect(COPY_DB)
    try:
        bill_no = conn2.execute("SELECT bill_no FROM sales_invoices WHERE id=?", (bill_id,)).fetchone()[0]
        vno = conn2.execute("SELECT voucher_no FROM customer_receipts WHERE id=?", (receipt_id,)).fetchone()[0]
    finally:
        conn2.close()

    record("A4-bill-no", bill_no == "2027-2028-001", f"bill_no={bill_no!r} (expected '2027-2028-001')")
    record("A4-receipt-vno", vno == "2027-2028-CR-0001", f"voucher_no={vno!r} (expected '2027-2028-CR-0001')")


run_test("A4", test_a4)


# ─────────────────────────────────────────────────────────────────────────
# A7 — Mini billing day (2027-04)
# ─────────────────────────────────────────────────────────────────────────
def test_a7():
    conn = sqlite3.connect(COPY_DB)
    conn.row_factory = sqlite3.Row
    try:
        cust_id = conn.execute("SELECT id FROM customers LIMIT 1").fetchone()["id"]
        supp_id = conn.execute("SELECT id FROM suppliers LIMIT 1").fetchone()["id"]
        unit_id = conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]
        comp_id = conn.execute("SELECT id FROM companies LIMIT 1").fetchone()["id"]
        cash_lid = conn.execute("SELECT id FROM account_ledgers WHERE system_role='CASH' OR LOWER(ledger_name)='cash' LIMIT 1").fetchone()["id"]
        exp_lid = conn.execute(
            "SELECT l.id FROM account_ledgers l JOIN account_groups g ON l.account_group_id=g.id "
            "WHERE g.statement_type='EXPENSE' LIMIT 1"
        ).fetchone()["id"]
    finally:
        conn.close()

    # Dedicated test item so FEFO batch checks are clean & deterministic
    test_item_id = ItemDAO.insert(
        item_name="A7 FEFO TEST MEDICINE",
        unit_id=unit_id,
        company_id=comp_id,
        pack_size="10",
        tax_structure="0%",
        mrp=100.0,
        rate=60.0,
    )

    # 1. Purchase Invoice with 2 batches (far inserted BEFORE near) + free-qty scheme on near
    pur_id = PurchaseDAO.insert_invoice(
        voucher_no=None,
        voucher_date="2027-04-02",
        voucher_time="09:30:00",
        purchase_type="Credit",
        supplier_id=supp_id,
        invoice_no="SUP-A7-001",
        invoice_date="2027-04-02",
        invoice_net_amount=900.0,
        bill_discount=0.0,
        due_date="2027-05-02",
        total_amount=900.0,
        gst_amount=0.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=0.0,
        round_off=0.0,
        net_amount=900.0,
        remarks="A7 2-batch purchase",
        items=[
            {
                "item_id": test_item_id,
                "pack_size": "1",
                "pay_qty": 10.0,
                "free_qty": 0.0,
                "batch_no": "A7-FAR",
                "expiry": "2028-12-31",
                "rate": 60.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 600.0,
                "purchase_rate": 60.0,
                "net_rate": 60.0,
                "pp": 60.0,
            },
            {
                "item_id": test_item_id,
                "pack_size": "1",
                "pay_qty": 5.0,
                "free_qty": 2.0,  # 5 paid + 2 free = 7 units added!
                "batch_no": "A7-NEAR",
                "expiry": "2027-09-30",
                "rate": 60.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 300.0,
                "purchase_rate": 60.0,
                "net_rate": 60.0,
                "pp": 60.0,
            },
        ],
    )

    conn_p = sqlite3.connect(COPY_DB)
    conn_p.row_factory = sqlite3.Row
    try:
        pur_vno = conn_p.execute("SELECT voucher_no FROM purchase_invoices WHERE id=?", (pur_id,)).fetchone()["voucher_no"]
        near_row = conn_p.execute("SELECT id, stock_qty FROM stock_batches WHERE item_id=? AND batch_no='A7-NEAR'", (test_item_id,)).fetchone()
        far_row = conn_p.execute("SELECT id, stock_qty FROM stock_batches WHERE item_id=? AND batch_no='A7-FAR'", (test_item_id,)).fetchone()
    finally:
        conn_p.close()

    record("A7-purchase-vno", pur_vno == "2027-2028-Credit-001", f"purchase voucher_no={pur_vno!r}")
    record("A7-purchase-free-qty", near_row["stock_qty"] == 7.0 and far_row["stock_qty"] == 10.0,
           f"A7-NEAR stock={near_row['stock_qty']} (5 paid + 2 free = 7), A7-FAR stock={far_row['stock_qty']}")

    # Check FEFO ordering: near-expiry batch must appear first
    fefo_batches = SalesDAO.get_stock_batches_for_item(test_item_id)
    record("A7-fefo-near-expiry-first",
           len(fefo_batches) == 2 and fefo_batches[0]["batch_no"] == "A7-NEAR",
           f"FEFO order={[ (b['batch_no'], b['expiry']) for b in fefo_batches ]}")

    # 2. 3 Counter Sales consuming from FEFO-first batch (2 + 2 + 1 = 5 units from A7-NEAR)
    sale_bills = []
    sale_qtys = [2.0, 2.0, 1.0]
    sales_total = 0.0
    for idx, q in enumerate(sale_qtys, start=1):
        bt = SalesDAO.get_stock_batches_for_item(test_item_id)[0]  # FEFO first
        amt = 100.0 * q
        sales_total += amt
        sid = SalesDAO.insert_invoice(
            bill_no=None,
            sale_date="2027-04-02",
            sale_time=f"10:{10+idx:02d}:00",
            sale_type="Cash",
            customer_id=None,
            patient_name=f"A7 PT {idx}",
            doctor_id=None,
            discount=0.0,
            paid_amount=amt,
            total_amount=amt,
            round_off=0.0,
            net_amount=amt,
            remarks=f"A7 sale {idx}",
            items=[{
                "item_id": test_item_id,
                "stock_batch_id": bt["id"],
                "batch_no": bt["batch_no"],
                "expiry": bt["expiry"],
                "mrp": 100.0,
                "sale_qty": q,
                "discount_amount": 0.0,
                "amount": amt,
                "pack_size": "1",
                "location": "",
            }],
            cn_amount=0.0,
        )
        conn_s = sqlite3.connect(COPY_DB)
        try:
            sale_bills.append(conn_s.execute("SELECT bill_no FROM sales_invoices WHERE id=?", (sid,)).fetchone()[0])
        finally:
            conn_s.close()

    record("A7-3-sales", sale_bills == ["2027-2028-002", "2027-2028-003", "2027-2028-004"],
           f"bills={sale_bills}, total={sales_total:.2f}")

    # 3. 1 Sales Return with Credit Note (return 1 unit to A7-NEAR)
    cn_id = CreditNoteDAO.insert_credit_note(
        header={
            "voucher_no": None,
            "voucher_date": "2027-04-02",
            "voucher_time": "11:00:00",
            "cn_date": "2027-04-02",
            "cn_type": "Customer",
            "customer_id": cust_id,
            "total_amount": 100.0,
            "add_to_ledger": True,
            "discount_pct": 0.0,
            "less_amount": 0.0,
            "remarks": "A7 return",
        },
        items=[{
            "item_id": test_item_id,
            "stock_batch_id": near_row["id"],
            "batch_no": "A7-NEAR",
            "expiry": "2027-09-30",
            "pack_size": "1",
            "rate": 100.0,
            "mrp": 100.0,
            "return_qty": 1.0,
            "less_amount": 0.0,
            "amount": 100.0,
            "return_reason": "Sales Return",
        }],
    )

    # 4. 1 Customer Receipt, 1 Supplier Payment, 1 Journal Entry
    cr_id = CustomerReceiptDAO.insert_receipt({
        "voucher_no": None,
        "receipt_date": "2027-04-02",
        "receipt_time": "12:00:00",
        "customer_id": cust_id,
        "receipt_mode": "Cash",
        "amount": 500.0,
        "reference_no": "",
        "remarks": "A7 receipt",
    }, allocations=[])

    sp_id = SupplierPaymentDAO.insert_payment({
        "voucher_no": None,
        "payment_date": "2027-04-02",
        "payment_time": "12:30:00",
        "supplier_id": supp_id,
        "payment_mode": "Cash",
        "amount": 400.0,
        "reference_no": "",
        "remarks": "A7 payment",
    }, allocations=[])

    je_id = JournalDAO.insert_entry(
        header={
            "voucher_no": None,
            "entry_date": "2027-04-02",
            "entry_time": "13:00:00",
            "narration": "A7 petty expense",
        },
        items=[
            {"ledger_id": exp_lid, "description": "Stationery", "debit": 250.0, "credit": 0.0},
            {"ledger_id": cash_lid, "description": "Paid cash", "debit": 0.0, "credit": 250.0},
        ],
    )

    conn_f = sqlite3.connect(COPY_DB)
    conn_f.row_factory = sqlite3.Row
    try:
        cn_vno = conn_f.execute("SELECT voucher_no FROM credit_notes WHERE id=?", (cn_id,)).fetchone()["voucher_no"]
        cr_vno = conn_f.execute("SELECT voucher_no FROM customer_receipts WHERE id=?", (cr_id,)).fetchone()["voucher_no"]
        sp_vno = conn_f.execute("SELECT voucher_no FROM supplier_payments WHERE id=?", (sp_id,)).fetchone()["voucher_no"]
        je_vno = conn_f.execute("SELECT voucher_no FROM journal_entries WHERE id=?", (je_id,)).fetchone()["voucher_no"]

        near_after = conn_f.execute("SELECT stock_qty FROM stock_batches WHERE id=?", (near_row["id"],)).fetchone()[0]
        far_after = conn_f.execute("SELECT stock_qty FROM stock_batches WHERE id=?", (far_row["id"],)).fetchone()[0]

        day_ledger = conn_f.execute(
            "SELECT COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c "
            "FROM ledger_transactions WHERE transaction_date='2027-04-02'"
        ).fetchone()

        day_sales_sum = conn_f.execute(
            "SELECT COALESCE(SUM(net_amount),0) FROM sales_invoices WHERE sale_date='2027-04-02'"
        ).fetchone()[0]
        old_sales = conn_f.execute(
            "SELECT COUNT(*) FROM sales_invoices WHERE sale_date < '2027-04-01'"
        ).fetchone()[0]
    finally:
        conn_f.close()

    # 7 (purchase w/ free qty) - 5 (3 sales) + 1 (credit note) = 3.0
    record("A7-batch-stock-movement", near_after == 3.0 and far_after == 10.0,
           f"A7-NEAR={near_after} (7 - 5 + 1 = 3.0), A7-FAR={far_after} (unchanged 10.0)")
    record("A7-voucher-numbers",
           cn_vno == "2027-2028-CreditNote-001"
           and cr_vno == "2027-2028-CR-0002"
           and sp_vno == "2027-2028-SP-0001"
           and je_vno == "2027-2028-JV-0001",
           f"CN={cn_vno}, CR={cr_vno}, SP={sp_vno}, JV={je_vno}")
    record("A7-ledger-balanced",
           abs((day_ledger["d"] or 0.0) - (day_ledger["c"] or 0.0)) < 0.01 and day_ledger["d"] > 0,
           f"2027-04-02 ledger debit={day_ledger['d']:.2f} credit={day_ledger['c']:.2f}")
    record("A7-day-end-totals", abs(day_sales_sum - sales_total) < 0.01,
           f"Sales sum={day_sales_sum:.2f} vs docs={sales_total:.2f}")
    record("A7-old-data-intact", old_sales == prod_counts["sales_invoices"],
           f"Pre-2027-04-01 sales={old_sales} (expected {prod_counts['sales_invoices']})")


run_test("A7", test_a7)


print("\n" + "=" * 60)
print("TEST A SUMMARY")
print("=" * 60)
passed = sum(1 for _, s, _ in RESULTS if s == "PASS")
failed = sum(1 for _, s, _ in RESULTS if s == "FAIL")
for name, status, detail in RESULTS:
    marker = "✓" if status == "PASS" else "✗"
    print(f"  {marker} [{status}] {name}: {detail[:130]}")

print(f"\n  Total: {passed} PASS, {failed} FAIL out of {len(RESULTS)}")
if failed:
    sys.exit(1)
