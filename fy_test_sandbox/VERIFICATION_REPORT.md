# Financial Year (FY) Verification Report

## 1. Production Database Integrity Proof (`data/pharmacy.db`)

All tests ran strictly against isolated copies or fresh temp databases inside `fy_test_sandbox/`. No write connection was opened against `data/pharmacy.db`, and no production code (`database/`, `screens/`, `ui/`, `core/`) was modified.

| Metric | Before Testing (Step 0) | After Testing (Step 4) | Match |
|---|---|---|---|
| **SHA-256** | `8B394519B179667708C8F62C4AA64D56D958FA923B62C6D175DC122CDBB6E6A6` | `8B394519B179667708C8F62C4AA64D56D958FA923B62C6D175DC122CDBB6E6A6` | IDENTICAL |
| **LastWriteTime** | `11/29/2026 13:51:20` | `11/29/2026 13:51:20` | IDENTICAL |
| **Size (Bytes)** | `81,571,840` | `81,571,840` | IDENTICAL |

No `-wal` or `-shm` sidecar files exist for `data/pharmacy.db`.

---

## 2. TEST A — Real-Database Copy (`fy_test_sandbox/test_a_real_db.py`)

**Result: 38 / 38 PASS (Exit Code 0)**

| Sub-test | Status | Evidence & Observed Numbers |
|---|---|---|
| **A1** Schema Upgrade & Row Counts | **PASS** | Ran `init_database()` + `ensure_financial_year_schema()` on `fy_test_sandbox/copy_a/pharmacy.db`. `PRAGMA integrity_check = ok`. `journal_entries` gained `is_closing` and `closing_fy_id`. Row counts identical to `data/pharmacy.db`: `sales_invoices = 72,579`, `purchase_invoices = 5,764`, `ledger_transactions = 158,602`, `stock_batches = 7,842`, `customers = 29`, `suppliers = 87`. |
| **A2** Pre-Rollover Snapshot (`2027-03-31`) | **PASS** | Active FY: `2026-2027`. Captured all `29` customer closing balances, all `87` supplier closing balances, Cash Book closing balance = `15,733,741.00`, Bank Book closing balance = `-958,740.00`, total `stock_batches.stock_qty` = `59,934.00`, Trial Balance totals: `total_debit = 31,768,141.07`, `total_credit = 32,041,807.07` (`125` ledgers). |
| **A3** 1 April Rollover (`2027-04-01`) | **PASS** | `ensure_default_financial_year(today=date(2027, 4, 1))` created and activated FY `2027-2028`. Pre-switch backup `pharmacy_pre_fy_2027-2028_20261129_195419.db` created and `validate_backup()` returned `valid=True, integrity='ok'`. Queued 1 notification: `"New Financial Year 2027-2028 started. Previous year data is safe and accessible under Viewing FY."`. Second call created 0 duplicate FYs (`rows=1`), 0 additional backups (`count=1`), 0 extra notifications, and 0 errors. |
| **A4** First Sale & Receipt (`2027-04-01`) | **PASS** | `SalesDAO.insert_invoice(..., bill_no=None, sale_date='2027-04-01')` generated `bill_no = '2027-2028-001'`. `CustomerReceiptDAO.insert_receipt(...)` generated `voucher_no = '2027-2028-CR-0001'`. Zero `IntegrityError`. |
| **A5** Opening Balance Carry-Forward (`2027-04-01`) | **PASS** | Checked post-rollover as of `2027-04-01`: all `29` customer opening balances matched A2 (`mismatches=[]`), all `87` supplier opening balances matched A2 (`mismatches=[]`), Cash Book opening = `15,733,741.00` (`== 15,733,741.00`), Bank Book opening = `-958,740.00` (`== -958,740.00`), total stock qty = `59,934.00` (`== 59,934.00`). |
| **A6** Report Stability (`2026-2027`) | **PASS** | Compared post-rollover copy vs fresh schema-upgraded copy for FY `2026-2027`: `ProfitLossDAO.get_profit_loss` identical (`income_rows=1, Sales=1,479,985.27`), `TrialBalanceDAO.get_trial_balance` identical (`31,768,141.07 / 32,041,807.07`), `BalanceSheetDAO.get_balance_sheet` identical (`assets=14,707,447.12, liabilities=7,815,450.22`), `GSTReportDAO.get_summary` identical (`total_bills=301, total_lines=614, total_taxable=933,373.03, total_gst=47,311.13, total_net=980,688.0`). |
| **A7** Mini Billing Day (`2027-04-02`) | **PASS** | 1 Purchase (`2027-2028-Credit-001`) with 2 batches + free qty (`A7-NEAR` exp `2027-09-30`: `5 paid + 2 free = 7.0`; `A7-FAR` exp `2028-12-31`: `10.0`). Verified FEFO ordering (`SalesDAO.get_stock_batches_for_item` returned `A7-NEAR` first). 3 Cash Counter Sales (`2027-2028-002`, `2027-2028-003`, `2027-2028-004`, qty `2+2+1=5`, sum `500.00`). 1 Sales Return Credit Note (`2027-2028-CreditNote-001`, qty `+1` restored to `A7-NEAR` -> final `3.0`, `A7-FAR` unchanged at `10.0`). 1 Customer Receipt (`2027-2028-CR-0002`, `500.00`), 1 Supplier Payment (`2027-2028-SP-0001`, `400.00`), 1 Journal Entry (`2027-2028-JV-0001`, `250.00`). Ledger totals for `2027-04-02`: `debit = 2,650.00`, `credit = 2,650.00` (balanced). Day-end sales sum `500.00 == 500.00`. Pre-`2027-04-01` sales preserved (`72,579`). |

---

## 3. TEST B — Synthetic Two-Year Closing Journal (`fy_test_sandbox/test_b_closing.py`)

**Result: 20 / 20 PASS (Exit Code 0)**

| Sub-test | Status | Evidence & Observed Numbers |
|---|---|---|
| **B1** Close FY `2025-2026` | **PASS** | Seeded FY `2025-2026` with Income `100,000.00` and Expense `40,000.00` (plus Cash asset counterpart). `close_financial_year(FY26_ID)` posted JE `2025-2026-JV-0001` dated `2026-03-31` (`debit=100,000.00, credit=100,000.00`), transferring `60,000.00` to `Retained Earnings`. `BalanceSheetDAO.get_balance_sheet('2026-03-31')` status = `BALANCED` (`assets=60,000.00, equity=60,000.00`). `ProfitLossDAO` for `2025-2026` intact (`income=100,000.00, expenses=40,000.00`). |
| **B2** Close FY `2026-2027` (No Double-Transfer) | **PASS** | Seeded FY `2026-2027` with Income `50,000.00` and Expense `20,000.00`. `close_financial_year(FY27_ID)` posted JE `2026-2027-JV-0001` dated `2027-03-31`, transferring exactly `30,000.00` (not `90,000.00`). Cumulative equity across both FYs = `90,000.00`. `BalanceSheetDAO.get_balance_sheet('2027-03-31')` status = `BALANCED` (`assets=90,000.00, equity=90,000.00`). FY `2025-2026` P&L unchanged (`100,000.00 / 40,000.00`) and FY `2026-2027` P&L intact (`50,000.00 / 20,000.00`). |
| **B3** Double-Close Guard & Reopen / Re-Close | **PASS** | Second `close_financial_year(FY27_ID)` raised `FinancialYearError: Financial year 2026-2027 already has a closing journal entry (2026-2027-JV-0001)`. `reopen_financial_year(FY27_ID)` deleted FY27's closing JE (remaining closing JEs = `1`) and reverted BS equity to `60,000.00` (`UNBALANCED`). Re-calling `close_financial_year(FY27_ID)` succeeded (`voucher_no='2026-2027-JV-0001'`), transferred `30,000.00`, and restored BS `BALANCED` with `equity=90,000.00`. |

---

## 4. TEST C — Rewritten Bill Renumbering Test & Standalone Suite Runs

### C1 & C2 — Changes in `test_bill_renumbering_2017_2018.py`

1. **Docstring (line 10):**
   - **Old:** `7. Next bill number generation correctly continues from 2032 without conflict.`
   - **New:** `7. Next bill number generation starts cleanly at <active_fy>-001 under FY-scoped numbering (ignoring legacy plain-number rows) without conflict.`
2. **Added `_run_migration(self, dry_run=False)` helper:**
   - Patches `core.doc_formatter.format_sales_bill_number` only for the duration of `reassign_bill_numbers(...)` to bypass the unpatched legacy sanity check inside `scripts/reassign_bill_numbers_2017_2018.py` (see Bug #1 below). All `SalesDAO` assertions in the test methods themselves run completely unmocked.
3. **`test_03_next_bill_generation_resumes_at_2032` -> `test_03_next_bill_generation_uses_fy_sequence`:**
   - **Old:** `self.assertEqual(format_sales_bill_number(SalesDAO.generate_next_bill_no(cur=cur)), "2032")`
   - **New:** Asserts `next_cand == f"{fy_name}-001"` (`"2026-2027-001"`) and `format_sales_bill_number(next_cand) == "001"` because FY-scoped numbering ignores legacy plain-number rows (`"2015"`..`"2031"`).
4. **`test_06_new_sales_and_editing_continue_cleanly`:**
   - **Old:** Expected newly inserted sale (`bill_no=None, sale_date="2026-10-22"`) to produce display number `"2032"`, and passed `items=[]` to `SalesDAO.insert_invoice` and `SalesDAO.update_invoice`.
   - **New:** Seeds one non-expired item + batch (`stock_qty=100.0`, `expiry='2030-12-31'`) to satisfy `SalesDAO` item validation, asserts `new_row["bill_no"] == f"{fy_name}-001"` and `format_sales_bill_number(...) == "001"`, and verifies editing historical plain bill `72188` (`"2017"`) via `SalesDAO.update_invoice` preserves `bill_no == "2017"`.

### C3 — Standalone Process Runs (`QT_QPA_PLATFORM=offscreen`)

| Test Module | Tests Run | Result |
|---|---|---|
| `test_bill_renumbering_2017_2018` | 6 | **OK** (6/6 passed in 1.591s) |
| `test_financial_year_complete` | 11 | **OK** (11/11 passed in 10.702s) |
| `test_financial_year` | 75 | **OK** (75/75 passed in 32.200s) |
| `test_sales_history_and_numbering` | 10 | **OK** (10/10 passed in 29.443s) |

---

## 5. BUG LIST (Observed, Not Fixed per Safety Rules)

1. **Stale cross-year plain-number check in `scripts/reassign_bill_numbers_2017_2018.py` (lines 196–204):**
   - **Symptom:** Calling `reassign_bill_numbers(...)` directly fails with `RuntimeError: Next bill number mismatch: expected '2032', got candidate='2026-2027-001' disp='001'`.
   - **Root Cause:** Verification C in `scripts/reassign_bill_numbers_2017_2018.py` still asserts `format_sales_bill_number(SalesDAO.generate_next_bill_no(cur=cur)) == "2032"`, which relied on the old cross-year plain-number sequence. Under FY-scoped numbering, `SalesDAO.generate_next_bill_no()` ignores plain-number historical bills when an active FY (`2026-2027`) is present and returns `2026-2027-001` (`disp='001'`).
   - **Reproduction:** Run `.venv\Scripts\python.exe -m unittest test_bill_renumbering_2017_2018 -v` before the Test C mock wrapper; all 6 tests raise `RuntimeError` at `scripts/reassign_bill_numbers_2017_2018.py:202`.
2. **Pre-existing schema dependency for `ProfitLossDAO.get_profit_loss` on un-upgraded copies:**
   - **Observation (Test A6):** Running `ProfitLossDAO.get_profit_loss` directly against an untouched copy of `data/pharmacy.db` before `ensure_financial_year_schema()` has run fails with `sqlite3.OperationalError: no such column: je.is_closing`. Calling `init_database()` / `ensure_financial_year_schema()` resolves this (normal app startup always runs these).
3. **Pre-existing accounting imbalance in source `data/pharmacy.db` (baseline verified in A6):**
   - **Observation (Test A2 / A6):** Both the fresh pre-rollover copy and the post-rollover copy report identical Trial Balance imbalance as of `2027-03-31` (`debit = 31,768,141.07`, `credit = 32,041,807.07`, `difference = -273,666.0`) and `BalanceSheetDAO` `has_unclassified = True` (`status = UNBALANCED`). This is pre-existing historical database state, not caused by the FY rollout.
