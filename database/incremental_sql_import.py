"""Incremental SQL import from Pharma-WINNER MySQL dumps (.sql).

Safely analyzes and applies ONLY new records after the PMS cutoff into an
existing SQLite pharmacy database without clearing or overwriting existing
business data.

Design guarantees
-----------------
- ``analyze_incremental_sql`` is **strictly read-only**: opens the target DB
  with ``?mode=ro`` + ``PRAGMA query_only = ON`` and performs zero writes.
- ``apply_incremental_sql``:
  1. Creates a validated pre-import backup first (WAL checkpoint + file copy +
     SHA-256 comparison against source + read-only ``PRAGMA integrity_check``).
  2. Executes the entire incremental import inside ONE SQLite transaction
     (``BEGIN IMMEDIATE`` -> ``COMMIT``; full ``ROLLBACK`` on any exception).
  3. Matches masters via ``legacy_id_map`` first, then normalized natural keys
     (``name + phone`` / GSTIN / item name + unit). Ambiguous matches are
     never guessed silently — they are flagged and their dependent
     transactions are skipped safely.
  4. Never invents phantom positive stock: FEFO deducts from exact batch first
     if positive, then earliest-expiry active batches; shortages are recorded
     honestly in ``missing_batches``.
  5. Preserves GST splits only when present in the dump; leaves unrecorded
     legacy GST columns as ``NULL``.
  6. Preserves Trial Balance difference (``tb_diff_delta == 0.0``) and
     verifies ``PRAGMA integrity_check == 'ok'`` before commit.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from database import account_roles
from database.backup_restore import compute_sha256, validate_backup
from database.connection import get_db_path
from database.financial_year import financial_year_for_date
from database.legacy_migration import (
    ACCOUNTING_SOURCES,
    DEMO_TABLES,
    LEGACY_GROUP_TEXT,
    LEGACY_GROUP_TO_ROLE,
    LegacyDump,
    LegacyMigrationError,
    _INSERT_RE,
    _column_list,
    _date,
    _is_literal_row,
    _number,
    _pack,
    _reorder,
    _text,
    decode_token,
    split_value_tuples,
)
from database.purchase_dao import _split_purchase_gst, pack_factor
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.sync_events import notify_data_changed
from database.tax_structures import extract_gstin_state_code, is_inter_state, normalize_gstin
from database.trial_balance_dao import EPSILON as TB_EPSILON

ProgressCallback = Callable[[int, str], None]

_NEEDED_DUMP_TABLES: frozenset[str] = frozenset({
    "acyear",
    "companymst",
    "unitmst",
    "drugmst",
    "doctormst",
    "pathymst",
    "statemst",
    "gpmst",
    "itemmst",
    "itemdrugs",
    "ledger",
    "sundaryinfo",
    "invoicevhheader",
    "invoiceitemdetail",
    "invoicevhdetail",
    "salesvhheader",
    "salesitemdetail",
    "salesvhdetail",
    "creditnotevhheader",
    "creditnoteitemdetail",
    "creditnotevhdetail",
    "debitnotevhheader",
    "debitnoteitemdetail",
    "debitnotevhdetail",
    "receiptvhheader",
    "receiptvhdetail",
    "paymentvhheader",
    "paymentvhdetail",
    "journalvhheader",
    "journalvhdetail",
    "stockadjusted",
})

_REMARK_ID_RE = re.compile(r"Legacy\s+(\w+)\s+ID\s+(\d+)", re.IGNORECASE)
_TRAILING_NUM_RE = re.compile(r"(\d+)(?:#\d+)?\s*$")


class IncrementalImportError(Exception):
    """Raised when incremental SQL analysis, backup, or apply cannot proceed."""


# ── Normalization & small helpers ────────────────────────────────────────────

def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip().upper()


def _norm_phone(value: Any) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) >= 10:
        return digits[-10:]
    return digits


def _extract_trailing_int(doc_no: str) -> int:
    text = (doc_no or "").strip()
    if not text:
        return 0
    m = _TRAILING_NUM_RE.search(text)
    if not m:
        return 0
    try:
        return int(m.group(1))
    except ValueError:
        return 0


def _emit_progress(cb: ProgressCallback | None, pct: int, msg: str) -> None:
    if cb is None:
        return
    try:
        cb(max(0, min(100, int(pct))), str(msg))
    except Exception:
        pass


def _resolve_db_path(db_path: str | os.PathLike[str] | None) -> str:
    return os.path.abspath(str(db_path)) if db_path else os.path.abspath(get_db_path())


def _open_readonly_conn(db_path: str) -> sqlite3.Connection:
    if not os.path.isfile(db_path):
        raise IncrementalImportError(f"Target database not found: {db_path}")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_exists(conn_or_cur: sqlite3.Connection | sqlite3.Cursor, name: str) -> bool:
    row = conn_or_cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _table_columns(conn_or_cur: sqlite3.Connection | sqlite3.Cursor, name: str) -> set[str]:
    if not _table_exists(conn_or_cur, name):
        return set()
    return {
        row[1] for row in conn_or_cur.execute(f'PRAGMA table_info("{name}")').fetchall()
    }


def _compute_trial_balance_cur(conn_or_cur: sqlite3.Connection | sqlite3.Cursor) -> dict:
    """Compute Trial Balance matching TrialBalanceDAO.get_trial_balance() on a connection/cursor."""
    if not _table_exists(conn_or_cur, "account_ledgers"):
        return {
            "as_of_date": None,
            "rows": [],
            "totals": {
                "total_debit": 0.0,
                "total_credit": 0.0,
                "difference": 0.0,
                "balanced": True,
                "ledger_count": 0,
            },
        }
    has_txns = _table_exists(conn_or_cur, "ledger_transactions")
    if has_txns:
        rows = conn_or_cur.execute(
            """
            SELECT
                l.id            AS ledger_id,
                l.ledger_name   AS ledger_name,
                l.account_group AS account_group,
                l.system_role   AS system_role,
                l.opening_balance      AS opening_balance,
                l.opening_balance_type AS opening_balance_type,
                COALESCE(SUM(t.debit), 0.0)  AS txn_debit,
                COALESCE(SUM(t.credit), 0.0) AS txn_credit
            FROM account_ledgers l
            LEFT JOIN ledger_transactions t ON t.ledger_id = l.id
            GROUP BY
                l.id, l.ledger_name, l.account_group, l.system_role,
                l.opening_balance, l.opening_balance_type
            ORDER BY l.ledger_name COLLATE NOCASE
            """
        ).fetchall()
    else:
        rows = conn_or_cur.execute(
            """
            SELECT
                id AS ledger_id, ledger_name, account_group, system_role,
                opening_balance, opening_balance_type,
                0.0 AS txn_debit, 0.0 AS txn_credit
            FROM account_ledgers
            ORDER BY ledger_name COLLATE NOCASE
            """
        ).fetchall()

    report_rows: list[dict] = []
    total_debit = 0.0
    total_credit = 0.0
    for r in rows:
        opening = r["opening_balance"] or 0.0
        ob_type = r["opening_balance_type"] or "Debit"
        debit_total = (r["txn_debit"] or 0.0) + (opening if ob_type == "Debit" else 0.0)
        credit_total = (r["txn_credit"] or 0.0) + (opening if ob_type == "Credit" else 0.0)
        net = debit_total - credit_total
        if net > TB_EPSILON:
            debit, credit = net, 0.0
        elif net < -TB_EPSILON:
            debit, credit = 0.0, -net
        else:
            debit, credit = 0.0, 0.0
        total_debit += debit
        total_credit += credit
        report_rows.append({
            "ledger_id": r["ledger_id"],
            "ledger_name": r["ledger_name"],
            "account_group": r["account_group"] or "",
            "system_role": r["system_role"],
            "debit": round(debit, 2),
            "credit": round(credit, 2),
            "is_zero": debit == 0.0 and credit == 0.0,
        })

    difference = total_debit - total_credit
    return {
        "as_of_date": None,
        "rows": report_rows,
        "totals": {
            "total_debit": round(total_debit, 2),
            "total_credit": round(total_credit, 2),
            "difference": round(difference, 2),
            "balanced": abs(difference) <= TB_EPSILON,
            "ledger_count": len(report_rows),
        },
    }


# ── Single-pass SQL dump collector ───────────────────────────────────────────

def _parse_dump(
    sql_path: str | os.PathLike[str],
    progress_cb: ProgressCallback | None = None,
) -> tuple[LegacyDump, dict[str, list[list]], dict[str, list[str]]]:
    """Parse ``sql_path`` via ``LegacyDump`` in one streaming pass."""
    _emit_progress(progress_cb, 5, "Discovering SQL dump schema...")
    try:
        dump = LegacyDump(sql_path)
    except LegacyMigrationError as exc:
        raise IncrementalImportError(str(exc)) from exc

    if not dump.table_columns:
        raise IncrementalImportError(f"No SQL table definitions found in {sql_path}")

    tables: dict[str, list[list]] = {t: [] for t in _NEEDED_DUMP_TABLES}
    total_bytes = max(1, dump.size_bytes)
    bytes_read = 0
    last_pct = 10

    _emit_progress(progress_cb, 10, "Streaming SQL dump rows...")
    with dump._open() as handle:
        for lineno, line in enumerate(handle, 1):
            bytes_read += len(line)
            if lineno in dump.trigger_lines:
                continue
            stripped = line.lstrip()
            if not stripped[:11].upper().startswith("INSERT INTO"):
                continue
            match = _INSERT_RE.match(line)
            if not match:
                continue
            table = match.group(1)
            if table in DEMO_TABLES or table not in _NEEDED_DUMP_TABLES:
                continue
            blob = match.group(3).strip()
            if blob.endswith(";"):
                blob = blob[:-1]
            if not blob.startswith("("):
                continue
            columns = dump.table_columns.get(table)
            explicit = _column_list(match.group(2))
            bucket = tables[table]
            for raw in split_value_tuples(blob):
                if not _is_literal_row(raw):
                    continue
                decoded = [decode_token(token) for token in raw]
                if explicit and columns:
                    bucket.append(_reorder(explicit, decoded, columns))
                else:
                    bucket.append(decoded)

            pct = 10 + int(35 * min(1.0, bytes_read / total_bytes))
            if pct >= last_pct + 5:
                last_pct = pct
                _emit_progress(progress_cb, pct, f"Parsing SQL dump ({pct}%)...")

    return dump, tables, dict(dump.table_columns)


# ── Snapshot of existing PMS database state ──────────────────────────────────

def _load_db_snapshot(conn_or_cur: sqlite3.Connection | sqlite3.Cursor) -> dict[str, Any]:
    """Read existing cutoff, legacy_id_map, masters, batches, and doc keys."""
    snap: dict[str, Any] = {}

    # 1. legacy_id_map
    legacy_map: dict[str, dict[int, int]] = defaultdict(dict)
    max_legacy_ids: dict[str, int] = {}
    if _table_exists(conn_or_cur, "legacy_id_map"):
        for r in conn_or_cur.execute(
            "SELECT entity, legacy_id, new_id FROM legacy_id_map"
        ).fetchall():
            ent = str(r["entity"])
            try:
                lid = int(r["legacy_id"])
            except (TypeError, ValueError):
                continue
            nid = int(r["new_id"])
            legacy_map[ent][lid] = nid
            if lid > max_legacy_ids.get(ent, 0):
                max_legacy_ids[ent] = lid
    snap["legacy_map"] = legacy_map
    snap["max_legacy_ids"] = max_legacy_ids

    # 2. Cutoff from sales_invoices
    last_bill_no = ""
    last_bill_numeric = 0
    last_sale_date = ""
    last_sale_id = None
    existing_bill_nos: dict[str, dict] = {}
    existing_sale_remark_ids: set[int] = set()
    existing_sale_sigs: set[tuple[str, str, float]] = set()
    if _table_exists(conn_or_cur, "sales_invoices"):
        row = conn_or_cur.execute(
            "SELECT id, bill_no, sale_date, remarks FROM sales_invoices "
            "WHERE TRIM(COALESCE(bill_no, '')) != '' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        any_row = conn_or_cur.execute(
            "SELECT id, bill_no, sale_date, remarks FROM sales_invoices ORDER BY id DESC LIMIT 1"
        ).fetchone()
        ref = row or any_row
        if ref:
            last_sale_id = int(ref["id"])
            last_bill_no = str(ref["bill_no"] or "")
            last_bill_numeric = _extract_trailing_int(last_bill_no)
            last_sale_date = str(ref["sale_date"] or "")
        max_dt_row = conn_or_cur.execute(
            "SELECT MAX(sale_date) FROM sales_invoices"
        ).fetchone()
        if max_dt_row and max_dt_row[0] and str(max_dt_row[0]) > last_sale_date:
            last_sale_date = str(max_dt_row[0])

        for r in conn_or_cur.execute(
            "SELECT id, bill_no, sale_date, sale_time, patient_name, net_amount, remarks FROM sales_invoices"
        ).fetchall():
            bno = str(r["bill_no"] or "").strip()
            if bno:
                existing_bill_nos[bno] = {
                    "id": r["id"],
                    "sale_date": str(r["sale_date"] or ""),
                    "net_amount": float(r["net_amount"] or 0.0),
                }
            rem = str(r["remarks"] or "")
            for m in _REMARK_ID_RE.finditer(rem):
                if m.group(1).lower() in ("salesvhheader", "sale"):
                    existing_sale_remark_ids.add(int(m.group(2)))
            existing_sale_sigs.add((
                str(r["sale_date"] or ""),
                str(r["sale_time"] or "").strip(),
                round(float(r["net_amount"] or 0.0), 2),
                _norm_text(r["patient_name"]) or "WALKIN",
            ))

    snap["cutoff"] = {
        "last_bill_no": last_bill_no,
        "last_bill_numeric": last_bill_numeric,
        "last_sale_date": last_sale_date,
        "last_sale_id": last_sale_id,
        "max_legacy_ids": dict(max_legacy_ids),
    }
    snap["existing_bill_nos"] = existing_bill_nos
    snap["existing_sale_remark_ids"] = existing_sale_remark_ids
    snap["existing_sale_sigs"] = existing_sale_sigs

    # 3. Other voucher tables for natural duplicate detection
    def _load_vouchers(table: str, remark_entities: tuple[str, ...]) -> tuple[set[str], set[int], set]:
        vnos: set[str] = set()
        rem_ids: set[int] = set()
        extra_sigs: set = set()
        if not _table_exists(conn_or_cur, table):
            return vnos, rem_ids, extra_sigs
        cols = _table_columns(conn_or_cur, table)
        extra_cols = ""
        if table == "purchase_invoices":
            extra_cols = ", supplier_id, invoice_no, invoice_date"
        elif table == "customer_receipts":
            extra_cols = ", customer_id, receipt_date, amount"
        elif table == "supplier_payments":
            extra_cols = ", supplier_id, payment_date, amount"
        rem_col = "remarks" if "remarks" in cols else "'' AS remarks"
        for r in conn_or_cur.execute(f"SELECT voucher_no, {rem_col}{extra_cols} FROM {table}").fetchall():
            vno = str(r["voucher_no"] or "").strip()
            if vno:
                vnos.add(vno)
            for m in _REMARK_ID_RE.finditer(str(r["remarks"] or "")):
                if m.group(1).lower() in remark_entities:
                    rem_ids.add(int(m.group(2)))
            if table == "purchase_invoices" and str(r["invoice_no"] or "").strip():
                extra_sigs.add((r["supplier_id"], str(r["invoice_no"]).strip(), str(r["invoice_date"] or "").strip()))
            elif table == "customer_receipts":
                extra_sigs.add((r["customer_id"], str(r["receipt_date"] or ""), round(float(r["amount"] or 0.0), 2)))
            elif table == "supplier_payments":
                extra_sigs.add((r["supplier_id"], str(r["payment_date"] or ""), round(float(r["amount"] or 0.0), 2)))
        return vnos, rem_ids, extra_sigs

    snap["pur_vnos"], snap["pur_rem_ids"], snap["pur_sigs"] = _load_vouchers(
        "purchase_invoices", ("invoicevhheader", "purchase")
    )
    snap["cn_vnos"], snap["cn_rem_ids"], _ = _load_vouchers(
        "credit_notes", ("creditnotevhheader", "credit_note")
    )
    snap["dn_vnos"], snap["dn_rem_ids"], _ = _load_vouchers(
        "debit_notes", ("debitnotevhheader", "debit_note")
    )
    snap["rec_vnos"], snap["rec_rem_ids"], snap["rec_sigs"] = _load_vouchers(
        "customer_receipts", ("receiptvhheader", "receipt")
    )
    snap["pay_vnos"], snap["pay_rem_ids"], snap["pay_sigs"] = _load_vouchers(
        "supplier_payments", ("paymentvhheader", "payment")
    )
    if _table_exists(conn_or_cur, "journal_entries"):
        snap["je_vnos"] = {
            str(r[0] or "").strip()
            for r in conn_or_cur.execute("SELECT voucher_no FROM journal_entries").fetchall()
            if r[0]
        }
    else:
        snap["je_vnos"] = set()

    adj_rem_ids: set[int] = set()
    if _table_exists(conn_or_cur, "stock_adjustments"):
        for r in conn_or_cur.execute("SELECT reason FROM stock_adjustments").fetchall():
            for m in _REMARK_ID_RE.finditer(str(r[0] or "")):
                if m.group(1).lower() in ("stockadjusted", "stock_adjustment"):
                    adj_rem_ids.add(int(m.group(2)))
    snap["adj_rem_ids"] = adj_rem_ids

    # 4. Financial years & shop profile
    fys: list[dict] = []
    if _table_exists(conn_or_cur, "financial_years"):
        fys = [
            dict(r) for r in conn_or_cur.execute(
                "SELECT id, name, start_date, end_date, is_active FROM financial_years ORDER BY start_date"
            ).fetchall()
        ]
    snap["financial_years"] = fys

    shop_state = "MAHARASHTRA"
    shop_gstin = ""
    if _table_exists(conn_or_cur, "app_settings"):
        settings = {
            r["key"]: r["value"]
            for r in conn_or_cur.execute("SELECT key, value FROM app_settings").fetchall()
        }
        if settings.get("shop_state"):
            shop_state = settings["shop_state"]
        if settings.get("shop_gstin"):
            shop_gstin = settings["shop_gstin"]
    snap["shop_state"] = shop_state
    snap["shop_gstin"] = shop_gstin

    # 5. Existing masters
    snap["companies"] = (
        [dict(r) for r in conn_or_cur.execute("SELECT id, company_name, short_name FROM companies").fetchall()]
        if _table_exists(conn_or_cur, "companies") else []
    )
    snap["units"] = (
        [dict(r) for r in conn_or_cur.execute("SELECT id, unit_name FROM units").fetchall()]
        if _table_exists(conn_or_cur, "units") else []
    )
    snap["drugs"] = (
        [dict(r) for r in conn_or_cur.execute("SELECT id, drug_name FROM drugs").fetchall()]
        if _table_exists(conn_or_cur, "drugs") else []
    )
    snap["doctors"] = (
        [dict(r) for r in conn_or_cur.execute("SELECT id, doctor_name, phone_no FROM doctors").fetchall()]
        if _table_exists(conn_or_cur, "doctors") else []
    )
    snap["items"] = (
        [dict(r) for r in conn_or_cur.execute(
            "SELECT id, item_name, unit_id, company_id, pack_size, tax_structure FROM items"
        ).fetchall()]
        if _table_exists(conn_or_cur, "items") else []
    )
    snap["ledgers"] = (
        [dict(r) for r in conn_or_cur.execute(
            "SELECT id, ledger_name, account_group, system_role, contact_no, tax_no FROM account_ledgers"
        ).fetchall()]
        if _table_exists(conn_or_cur, "account_ledgers") else []
    )
    cust_cols = _table_columns(conn_or_cur, "customers")
    cust_gstin_sel = "COALESCE(c.gstin, '') AS gstin" if "gstin" in cust_cols else "'' AS gstin"
    cust_ledger_sel = "c.ledger_id" if "ledger_id" in cust_cols else "NULL AS ledger_id"
    snap["customers"] = (
        [dict(r) for r in conn_or_cur.execute(
            f"""SELECT c.id, c.customer_name, c.contact_no, c.state, {cust_gstin_sel},
                       {cust_ledger_sel}, COALESCE(al.tax_no, '') AS ledger_tax_no
                FROM customers c
                LEFT JOIN account_ledgers al ON al.id = { 'c.ledger_id' if 'ledger_id' in cust_cols else 'NULL' }"""
        ).fetchall()]
        if _table_exists(conn_or_cur, "customers") else []
    )
    sup_cols = _table_columns(conn_or_cur, "suppliers")
    sup_gstin_sel = "COALESCE(s.gstin, '') AS gstin" if "gstin" in sup_cols else "'' AS gstin"
    sup_ledger_sel = "s.ledger_id" if "ledger_id" in sup_cols else "NULL AS ledger_id"
    snap["suppliers"] = (
        [dict(r) for r in conn_or_cur.execute(
            f"""SELECT s.id, s.supplier_name, s.contact_no, s.state, {sup_gstin_sel},
                       s.sales_tax_no, s.vat_or_tin, s.vat_tin, {sup_ledger_sel},
                       COALESCE(al.tax_no, '') AS ledger_tax_no
                FROM suppliers s
                LEFT JOIN account_ledgers al ON al.id = { 's.ledger_id' if 'ledger_id' in sup_cols else 'NULL' }"""
        ).fetchall()]
        if _table_exists(conn_or_cur, "suppliers") else []
    )

    # 6. Existing stock_batches
    snap["batches"] = (
        [dict(r) for r in conn_or_cur.execute(
            "SELECT id, item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty FROM stock_batches"
        ).fetchall()]
        if _table_exists(conn_or_cur, "stock_batches") else []
    )

    return snap


# ── Master Matching Plan ─────────────────────────────────────────────────────

def _match_simple_master(
    rows: list[list],
    existing_rows: list[dict],
    legacy_mapped: dict[int, int],
    name_col: str,
    legacy_name_idx: int,
    extra_fn: Callable[[list], dict] | None = None,
) -> tuple[dict[int, dict], list[dict], list[dict], list[dict]]:
    """Match simple masters (company/unit/drug/doctor) against existing DB rows."""
    by_norm: dict[str, list[dict]] = defaultdict(list)
    existing_ids = {int(r["id"]): r for r in existing_rows}
    for r in existing_rows:
        by_norm[_norm_text(r[name_col])].append(r)

    resolution: dict[int, dict] = {}
    reused: list[dict] = []
    created: list[dict] = []
    ambiguous: list[dict] = []

    for row in rows:
        lid = int(row[0])
        raw_name = _text(row[legacy_name_idx])
        if lid in legacy_mapped and legacy_mapped[lid] in existing_ids:
            resolution[lid] = {"action": "mapped", "id": legacy_mapped[lid], "name": raw_name}
            continue
        if not raw_name:
            continue
        cands = by_norm.get(_norm_text(raw_name), [])
        if len(cands) == 1:
            eid = int(cands[0]["id"])
            resolution[lid] = {"action": "reuse", "id": eid, "name": raw_name}
            reused.append({"legacy_id": lid, "name": raw_name, "existing_id": eid})
        elif len(cands) == 0:
            payload = extra_fn(row) if extra_fn else {}
            resolution[lid] = {"action": "create", "id": None, "name": raw_name, "payload": payload}
            created.append({"legacy_id": lid, "name": raw_name})
        else:
            cand_info = [{"id": int(c["id"]), "name": c[name_col]} for c in cands]
            resolution[lid] = {"action": "ambiguous", "id": None, "name": raw_name, "candidates": cand_info}
            ambiguous.append({"legacy_id": lid, "name": raw_name, "candidates": cand_info})
    return resolution, reused, created, ambiguous


def _match_party(
    *,
    legacy_id: int,
    name: str,
    phone: str,
    gstin: str,
    existing_parties: list[dict],
    name_col: str,
    gstin_fields: tuple[str, ...],
) -> tuple[str, int | None, list[dict], str]:
    """Match a customer or supplier using GSTIN (if present) and name + phone."""
    norm_name = _norm_text(name)
    norm_phone = _norm_phone(phone)
    norm_gstin = normalize_gstin(gstin) if gstin else ""

    if norm_gstin:
        gstin_cands = []
        for p in existing_parties:
            p_gstins = {normalize_gstin(p.get(f, "")) for f in gstin_fields if p.get(f)}
            if norm_gstin in p_gstins:
                gstin_cands.append(p)
        if len(gstin_cands) == 1:
            c = gstin_cands[0]
            return "reuse", int(c["id"]), [{"id": int(c["id"]), "name": c[name_col]}], "Matched by GSTIN"
        if len(gstin_cands) > 1:
            cands = [{"id": int(c["id"]), "name": c[name_col], "phone": c.get("contact_no", "")} for c in gstin_cands]
            return "ambiguous", None, cands, f"Multiple existing parties share GSTIN {norm_gstin}"

    name_cands = [p for p in existing_parties if _norm_text(p.get(name_col, "")) == norm_name]
    if not name_cands:
        return "create", None, [], ""

    if len(name_cands) == 1:
        cand = name_cands[0]
        cand_phone = _norm_phone(cand.get("contact_no", ""))
        if norm_phone and cand_phone and norm_phone != cand_phone:
            cands = [{"id": int(cand["id"]), "name": cand[name_col], "phone": cand.get("contact_no", "")}]
            return (
                "ambiguous",
                None,
                cands,
                f"Name '{name}' matches existing ID {cand['id']} but phone differs ({norm_phone} vs {cand_phone})",
            )
        reason = "Matched by name + phone" if (norm_phone and cand_phone) else "Matched by exact unique name"
        return "reuse", int(cand["id"]), [{"id": int(cand["id"]), "name": cand[name_col]}], reason

    # >1 candidates with same normalized name
    if norm_phone:
        phone_cands = [p for p in name_cands if _norm_phone(p.get("contact_no", "")) == norm_phone]
        if len(phone_cands) == 1:
            c = phone_cands[0]
            return "reuse", int(c["id"]), [{"id": int(c["id"]), "name": c[name_col]}], "Matched by name + phone"
        cands = [{"id": int(c["id"]), "name": c[name_col], "phone": c.get("contact_no", "")} for c in (phone_cands or name_cands)]
        return "ambiguous", None, cands, f"Ambiguous party '{name}': {len(cands)} candidates"

    cands = [{"id": int(c["id"]), "name": c[name_col], "phone": c.get("contact_no", "")} for c in name_cands]
    return "ambiguous", None, cands, f"Ambiguous party '{name}': {len(cands)} candidates (phone missing)"


def _build_master_plan(tables: dict[str, list[list]], snap: dict[str, Any]) -> dict[str, Any]:
    """Compute master matching plan (reused / new / ambiguous) without writing."""
    lmap = snap["legacy_map"]
    warnings: list[dict] = []

    comp_res, comp_reused, comp_new, comp_amb = _match_simple_master(
        tables["companymst"], snap["companies"], lmap.get("company", {}), "company_name", 1,
        extra_fn=lambda r: {"short_name": _text(r[2])[:10]},
    )
    unit_res, unit_reused, unit_new, unit_amb = _match_simple_master(
        tables["unitmst"], snap["units"], lmap.get("unit", {}), "unit_name", 1,
    )
    drug_res, drug_reused, drug_new, drug_amb = _match_simple_master(
        tables["drugmst"], snap["drugs"], lmap.get("drug", {}), "drug_name", 1,
    )
    doc_res, doc_reused, doc_new, doc_amb = _match_simple_master(
        tables["doctormst"], snap["doctors"], lmap.get("doctor", {}), "doctor_name", 1,
        extra_fn=lambda r: {"specialty": _text(r[2]), "city": _text(r[3]), "phone_no": _text(r[4])},
    )

    # Items
    existing_items = snap["items"]
    existing_items_by_id = {int(r["id"]): r for r in existing_items}
    items_by_norm: dict[str, list[dict]] = defaultdict(list)
    for it in existing_items:
        items_by_norm[_norm_text(it["item_name"])].append(it)
    pathy = {row[0]: _text(row[1]) for row in tables["pathymst"]}

    item_res: dict[int, dict] = {}
    reused_items: list[dict] = []
    new_items: list[dict] = []
    ambiguous_items: list[dict] = []

    for row in tables["itemmst"]:
        lid = int(row[0])
        name = _text(row[1])
        if lid in lmap.get("item", {}) and lmap["item"][lid] in existing_items_by_id:
            item_res[lid] = {"action": "mapped", "id": lmap["item"][lid], "name": name}
            continue
        if not name:
            continue

        unit_info = unit_res.get(row[2], {}) if row[2] is not None else {}
        comp_info = comp_res.get(row[4], {}) if row[4] is not None else {}
        target_unit_id = unit_info.get("id")
        target_comp_id = comp_info.get("id")

        cands = items_by_norm.get(_norm_text(name), [])
        matched_cand = None
        amb_cands: list[dict] = []

        if len(cands) == 1:
            c = cands[0]
            if target_unit_id is not None and c["unit_id"] is not None and int(c["unit_id"]) != int(target_unit_id):
                # Same name, different unit -> distinct item per UNIQUE(item_name, unit_id)
                matched_cand = None
            elif unit_info.get("action") == "create" and c["unit_id"] is not None:
                matched_cand = None
            else:
                matched_cand = c
        elif len(cands) > 1:
            narrowed = cands
            if target_unit_id is not None:
                u_cands = [c for c in narrowed if c["unit_id"] == target_unit_id]
                if len(u_cands) == 1:
                    matched_cand = u_cands[0]
                elif len(u_cands) == 0:
                    narrowed = []
                else:
                    narrowed = u_cands
            if matched_cand is None and narrowed and target_comp_id is not None:
                co_cands = [c for c in narrowed if c["company_id"] == target_comp_id]
                if len(co_cands) == 1:
                    matched_cand = co_cands[0]
                elif co_cands:
                    narrowed = co_cands
            if matched_cand is None and narrowed:
                amb_cands = narrowed

        if amb_cands:
            cand_list = [{"id": int(c["id"]), "name": c["item_name"], "unit_id": c["unit_id"], "company_id": c["company_id"]} for c in amb_cands]
            item_res[lid] = {"action": "ambiguous", "id": None, "name": name, "candidates": cand_list}
            ambiguous_items.append({"legacy_id": lid, "name": name, "candidates": cand_list})
            warnings.append({
                "kind": "ambiguous_item",
                "message": f"Ambiguous item '{name}' (legacy ID {lid}): matches {len(cand_list)} existing items.",
            })
        elif matched_cand is not None:
            eid = int(matched_cand["id"])
            item_res[lid] = {"action": "reuse", "id": eid, "name": name}
            reused_items.append({"legacy_id": lid, "name": name, "existing_id": eid})
        else:
            payload = {
                "item_name": name,
                "legacy_unit_id": row[2],
                "legacy_company_id": row[4],
                "pack_size": _pack(row[5]),
                "tax_structure": _text(row[10]),
                "legacy_tax_id": row[10],
                "discount": _number(row[6]),
                "mrp": _number(row[9]),
                "rate": _number(row[8]),
                "reorder_stock_level": int(_number(row[7])),
                "scheduled": _text(row[12]),
                "location": _text(row[11]),
                "pathy": pathy.get(row[3], ""),
                "dpco": _text(row[15]),
            }
            item_res[lid] = {"action": "create", "id": None, "name": name, "payload": payload}
            new_items.append({"legacy_id": lid, "name": name})

    # Ledgers, Customers, Suppliers
    groups = {row[0]: _text(row[1]).upper() for row in tables["gpmst"]}
    states = {row[0]: _text(row[1]) for row in tables["statemst"]}
    info_by_ledger = {row[1]: row for row in tables["sundaryinfo"]}

    existing_ledgers = snap["ledgers"]
    ledgers_by_id = {int(r["id"]): r for r in existing_ledgers}
    ledgers_by_role = {r["system_role"]: int(r["id"]) for r in existing_ledgers if r.get("system_role")}
    ledgers_by_norm: dict[str, list[dict]] = defaultdict(list)
    for lr in existing_ledgers:
        ledgers_by_norm[_norm_text(lr["ledger_name"])].append(lr)

    existing_customers = snap["customers"]
    customers_by_id = {int(r["id"]): r for r in existing_customers}
    existing_suppliers = snap["suppliers"]
    suppliers_by_id = {int(r["id"]): r for r in existing_suppliers}

    ledger_res: dict[int, dict] = {}
    customer_res: dict[int, dict] = {}
    supplier_res: dict[int, dict] = {}

    reused_customers: list[dict] = []
    new_customers: list[dict] = []
    ambiguous_customers: list[dict] = []
    reused_suppliers: list[dict] = []
    new_suppliers: list[dict] = []
    ambiguous_suppliers: list[dict] = []
    reused_ledgers: list[dict] = []
    new_ledgers: list[dict] = []
    ambiguous_ledgers: list[dict] = []

    for row in tables["ledger"]:
        lid = int(row[0])
        name = _text(row[1])
        if not name:
            continue
        group = groups.get(row[2], "")
        opening = _number(row[4])
        info = info_by_ledger.get(lid)
        phone = _text(info[11]) if info else ""
        tax_no = (_text(info[2]) or _text(info[3])) if info else ""
        state_val = states.get(info[9], "") if info else ""
        payload = {
            "ledger_name": name,
            "account_group": LEGACY_GROUP_TEXT.get(group, group.title() or "Sundry Debtors"),
            "opening_balance": abs(opening),
            "opening_balance_type": "Debit" if opening >= 0 else "Credit",
            "discount": _number(info[4]) if info else 0.0,
            "credit_limit": _number(info[5]) if info else 0.0,
            "credit_period": int(_number(info[6])) if info else 0,
            "address": _text(info[7]) if info else "",
            "city": _text(info[8]) if info else "",
            "state": state_val,
            "contact_person": _text(info[10]) if info else "",
            "contact_no": phone,
            "tax_no": tax_no,
            "sales_tax_no": _text(info[2]) if info else "",
            "vat_or_tin": _text(info[3]) if info else "",
            "raw_opening": opening,
            "group_upper": group,
        }

        if group == "SUNDRY DEBTORS":
            mapped_cust_id = lmap.get("customer_by_ledger", {}).get(lid) or lmap.get("customer_ledger", {}).get(lid)
            if mapped_cust_id and mapped_cust_id in customers_by_id:
                cust = customers_by_id[mapped_cust_id]
                customer_res[lid] = {"action": "mapped", "id": mapped_cust_id, "ledger_id": cust.get("ledger_id"), "name": name}
                mapped_lid = lmap.get("ledger", {}).get(lid) or cust.get("ledger_id")
                if mapped_lid:
                    ledger_res[lid] = {"action": "mapped", "id": mapped_lid, "name": name}
                continue

            action, eid, cands, reason = _match_party(
                legacy_id=lid, name=name, phone=phone, gstin=tax_no,
                existing_parties=existing_customers, name_col="customer_name",
                gstin_fields=("gstin", "ledger_tax_no"),
            )
            if action == "reuse" and eid is not None:
                cust = customers_by_id[eid]
                cid_ledger = cust.get("ledger_id")
                customer_res[lid] = {"action": "reuse", "id": eid, "ledger_id": cid_ledger, "name": name, "reason": reason}
                reused_customers.append({"legacy_id": lid, "name": name, "existing_id": eid, "reason": reason})
                if cid_ledger:
                    ledger_res[lid] = {"action": "reuse", "id": int(cid_ledger), "name": name}
            elif action == "ambiguous":
                customer_res[lid] = {"action": "ambiguous", "id": None, "ledger_id": None, "name": name, "candidates": cands, "reason": reason}
                ledger_res[lid] = {"action": "ambiguous", "id": None, "name": name, "candidates": cands}
                ambiguous_customers.append({"legacy_id": lid, "name": name, "phone": phone, "candidates": cands, "reason": reason})
                warnings.append({"kind": "ambiguous_customer", "message": reason})
            else:
                customer_res[lid] = {"action": "create", "id": None, "ledger_id": None, "name": name, "payload": payload}
                new_customers.append({"legacy_id": lid, "name": name, "phone": phone})
                # Also resolve/create its ledger
                l_cands = ledgers_by_norm.get(_norm_text(name), [])
                if len(l_cands) == 1:
                    ledger_res[lid] = {"action": "reuse", "id": int(l_cands[0]["id"]), "name": name}
                elif len(l_cands) == 0:
                    ledger_res[lid] = {"action": "create", "id": None, "name": name, "payload": payload}
                    new_ledgers.append({"legacy_id": lid, "name": name, "group": payload["account_group"]})
                else:
                    ledger_res[lid] = {"action": "ambiguous", "id": None, "name": name}
                    ambiguous_ledgers.append({"legacy_id": lid, "name": name, "candidates": [c["id"] for c in l_cands]})
            continue

        if group == "SUNDRY CREDITORS":
            mapped_sup_id = lmap.get("supplier_by_ledger", {}).get(lid)
            if mapped_sup_id and mapped_sup_id in suppliers_by_id:
                sup = suppliers_by_id[mapped_sup_id]
                supplier_res[lid] = {"action": "mapped", "id": mapped_sup_id, "ledger_id": sup.get("ledger_id"), "name": name}
                mapped_lid = lmap.get("ledger", {}).get(lid) or sup.get("ledger_id")
                if mapped_lid:
                    ledger_res[lid] = {"action": "mapped", "id": mapped_lid, "name": name}
                continue

            action, eid, cands, reason = _match_party(
                legacy_id=lid, name=name, phone=phone, gstin=tax_no,
                existing_parties=existing_suppliers, name_col="supplier_name",
                gstin_fields=("gstin", "sales_tax_no", "vat_or_tin", "vat_tin", "ledger_tax_no"),
            )
            if action == "reuse" and eid is not None:
                sup = suppliers_by_id[eid]
                sid_ledger = sup.get("ledger_id")
                supplier_res[lid] = {"action": "reuse", "id": eid, "ledger_id": sid_ledger, "name": name, "reason": reason}
                reused_suppliers.append({"legacy_id": lid, "name": name, "existing_id": eid, "reason": reason})
                if sid_ledger:
                    ledger_res[lid] = {"action": "reuse", "id": int(sid_ledger), "name": name}
            elif action == "ambiguous":
                supplier_res[lid] = {"action": "ambiguous", "id": None, "ledger_id": None, "name": name, "candidates": cands, "reason": reason}
                ledger_res[lid] = {"action": "ambiguous", "id": None, "name": name, "candidates": cands}
                ambiguous_suppliers.append({"legacy_id": lid, "name": name, "phone": phone, "candidates": cands, "reason": reason})
                warnings.append({"kind": "ambiguous_supplier", "message": reason})
            else:
                supplier_res[lid] = {"action": "create", "id": None, "ledger_id": None, "name": name, "payload": payload}
                new_suppliers.append({"legacy_id": lid, "name": name, "phone": phone})
                l_cands = ledgers_by_norm.get(_norm_text(name), [])
                if len(l_cands) == 1:
                    ledger_res[lid] = {"action": "reuse", "id": int(l_cands[0]["id"]), "name": name}
                elif len(l_cands) == 0:
                    ledger_res[lid] = {"action": "create", "id": None, "name": name, "payload": payload}
                    new_ledgers.append({"legacy_id": lid, "name": name, "group": payload["account_group"]})
                else:
                    ledger_res[lid] = {"action": "ambiguous", "id": None, "name": name}
                    ambiguous_ledgers.append({"legacy_id": lid, "name": name, "candidates": [c["id"] for c in l_cands]})
            continue

        # General / system ledger
        if lid in lmap.get("ledger", {}) and lmap["ledger"][lid] in ledgers_by_id:
            ledger_res[lid] = {"action": "mapped", "id": lmap["ledger"][lid], "name": name}
            continue
        role = LEGACY_GROUP_TO_ROLE.get(group)
        if group in ("BANK ACCOUNTS", "HDFC") and account_roles.ROLE_BANK in ledgers_by_role:
            bank_cands = ledgers_by_norm.get(_norm_text(name), [])
            if len(bank_cands) == 1:
                eid = int(bank_cands[0]["id"])
                ledger_res[lid] = {"action": "reuse", "id": eid, "name": name}
                reused_ledgers.append({"legacy_id": lid, "name": name, "existing_id": eid})
                continue
            eid = ledgers_by_role[account_roles.ROLE_BANK]
            ledger_res[lid] = {"action": "reuse", "id": eid, "name": name}
            reused_ledgers.append({"legacy_id": lid, "name": name, "existing_id": eid})
            continue
        if role and role in ledgers_by_role:
            eid = ledgers_by_role[role]
            ledger_res[lid] = {"action": "reuse", "id": eid, "name": name}
            reused_ledgers.append({"legacy_id": lid, "name": name, "existing_id": eid})
            continue
        l_cands = ledgers_by_norm.get(_norm_text(name), [])
        if len(l_cands) == 1:
            eid = int(l_cands[0]["id"])
            ledger_res[lid] = {"action": "reuse", "id": eid, "name": name}
            reused_ledgers.append({"legacy_id": lid, "name": name, "existing_id": eid})
        elif len(l_cands) == 0:
            ledger_res[lid] = {"action": "create", "id": None, "name": name, "payload": payload}
            new_ledgers.append({"legacy_id": lid, "name": name, "group": payload["account_group"]})
        else:
            cand_list = [{"id": int(c["id"]), "name": c["ledger_name"]} for c in l_cands]
            ledger_res[lid] = {"action": "ambiguous", "id": None, "name": name, "candidates": cand_list}
            ambiguous_ledgers.append({"legacy_id": lid, "name": name, "candidates": cand_list})
            warnings.append({"kind": "ambiguous_ledger", "message": f"Ambiguous ledger '{name}' (legacy ID {lid})."})

    for kind, lst in (
        ("company", comp_amb), ("unit", unit_amb), ("drug", drug_amb), ("doctor", doc_amb)
    ):
        for a in lst:
            warnings.append({
                "kind": f"ambiguous_{kind}",
                "message": f"Ambiguous {kind} '{a['name']}' (legacy ID {a['legacy_id']}).",
            })

    reused_other = {
        "companies": len(comp_reused),
        "units": len(unit_reused),
        "drugs": len(drug_reused),
        "doctors": len(doc_reused),
    }
    new_other = {
        "companies": len(comp_new),
        "units": len(unit_new),
        "drugs": len(drug_new),
        "doctors": len(doc_new),
    }
    ambiguous_other = {
        "companies": comp_amb,
        "units": unit_amb,
        "drugs": drug_amb,
        "doctors": doc_amb,
    }

    new_total = (
        len(new_customers) + len(new_suppliers) + len(new_items) + len(new_ledgers)
        + sum(new_other.values())
    )
    reused_total = (
        len(reused_customers) + len(reused_suppliers) + len(reused_items) + len(reused_ledgers)
        + sum(reused_other.values())
    )
    ambiguous_total = (
        len(ambiguous_customers) + len(ambiguous_suppliers) + len(ambiguous_items)
        + len(ambiguous_ledgers) + sum(len(v) for v in ambiguous_other.values())
    )

    return {
        "company_res": comp_res,
        "unit_res": unit_res,
        "drug_res": drug_res,
        "doctor_res": doc_res,
        "item_res": item_res,
        "ledger_res": ledger_res,
        "customer_res": customer_res,
        "supplier_res": supplier_res,
        "master_matching": {
            "reused_customers": reused_customers,
            "new_customers": new_customers,
            "ambiguous_customers": ambiguous_customers,
            "reused_suppliers": reused_suppliers,
            "new_suppliers": new_suppliers,
            "ambiguous_suppliers": ambiguous_suppliers,
            "reused_items": reused_items,
            "new_items": new_items,
            "ambiguous_items": ambiguous_items,
            "reused_ledgers": reused_ledgers,
            "new_ledgers": new_ledgers,
            "ambiguous_ledgers": ambiguous_ledgers,
            "reused_other": reused_other,
            "new_other": new_other,
            "ambiguous_other": ambiguous_other,
            "counts": {
                "reused_total": reused_total,
                "new_total": new_total,
                "ambiguous_total": ambiguous_total,
            },
        },
        "warnings": warnings,
        "new_masters_count": new_total,
    }


# ── Delta Planning (Shared by analyze & apply) ───────────────────────────────

def _resolve_fy_name_for_row(
    ac_year_id: Any,
    tx_date: str,
    dump_fy_map: dict[int, str],
    db_fys: list[dict],
) -> str:
    if ac_year_id is not None and ac_year_id in dump_fy_map:
        return dump_fy_map[ac_year_id]
    if tx_date:
        for fy in db_fys:
            if fy["start_date"] <= tx_date <= fy["end_date"]:
                return fy["name"]
        try:
            return financial_year_for_date(tx_date)["name"]
        except Exception:
            pass
    for fy in db_fys:
        if fy.get("is_active"):
            return fy["name"]
    return ""


def _col_index_map(table_cols: dict[str, list[str]], table: str) -> dict[str, int]:
    cols = table_cols.get(table, [])
    return {c.lower(): idx for idx, c in enumerate(cols)}


def _extract_optional_gst_fields(
    row: list,
    col_idx: dict[str, int],
    *,
    is_purchase: bool = False,
) -> dict[str, float | None]:
    """Extract GST fields ONLY when real GST values exist in the dump row."""
    def _get(*names: str) -> Any:
        for nm in names:
            idx = col_idx.get(nm.lower())
            if idx is not None and idx < len(row):
                return row[idx]
        return None

    cgst_raw = _get("CGST", "CGSTAmt", "CGSTAmount", "cgst_amount")
    sgst_raw = _get("SGST", "SGSTAmt", "SGSTAmount", "sgst_amount")
    igst_raw = _get("IGST", "IGSTAmt", "IGSTAmount", "igst_amount")
    taxable_raw = _get("TaxableAmt", "TaxableAmount", "taxable_amount")
    tax_per_raw = _get("TaxPer", "GSTPer", "gst_percent")
    tax_amt_raw = _get("TaxAmt", "GSTAmt", "TotalGSTAmt", "gst_amount", "total_gst_amount")

    has_explicit_split = any(v is not None for v in (cgst_raw, sgst_raw, igst_raw))
    if has_explicit_split:
        cgst = round(_number(cgst_raw), 2)
        sgst = round(_number(sgst_raw), 2)
        igst = round(_number(igst_raw), 2)
        gst_total = round(cgst + sgst + igst, 2)
        return {
            "has_gst": True,
            "gst_percent": round(_number(tax_per_raw), 2) if tax_per_raw is not None else None,
            "taxable_amount": round(_number(taxable_raw), 2) if taxable_raw is not None else None,
            "cgst_amount": cgst,
            "sgst_amount": sgst,
            "igst_amount": igst,
            "gst_amount": gst_total,
        }

    if tax_per_raw is not None or tax_amt_raw is not None:
        pct = _number(tax_per_raw) if tax_per_raw is not None else None
        amt = _number(tax_amt_raw) if tax_amt_raw is not None else None
        if (pct is not None and pct > 0) or (amt is not None and amt > 0) or (is_purchase and tax_per_raw is not None and amt is not None):
            # In Pharma-WINNER invoiceitemdetail, TaxPer & TaxAmt are recorded even if 0 on zero-tax items,
            # but we only mark has_split=True when tax amount > 0 (or non-purchase explicit tax > 0).
            if amt is not None and amt > 0:
                return {
                    "has_gst": True,
                    "gst_percent": round(pct or 0.0, 2),
                    "taxable_amount": round(_number(taxable_raw), 2) if taxable_raw is not None else None,
                    "cgst_amount": None,
                    "sgst_amount": None,
                    "igst_amount": None,
                    "gst_amount": round(amt, 2),
                }
            if pct is not None and pct > 0:
                return {
                    "has_gst": True,
                    "gst_percent": round(pct, 2),
                    "taxable_amount": round(_number(taxable_raw), 2) if taxable_raw is not None else None,
                    "cgst_amount": None,
                    "sgst_amount": None,
                    "igst_amount": None,
                    "gst_amount": round(amt or 0.0, 2),
                }

    return {
        "has_gst": False,
        "gst_percent": None,
        "taxable_amount": None,
        "cgst_amount": None,
        "sgst_amount": None,
        "igst_amount": None,
        "gst_amount": None,
    }


def _classify_delta(
    tables: dict[str, list[list]],
    table_cols: dict[str, list[str]],
    snap: dict[str, Any],
    master_plan: dict[str, Any],
) -> dict[str, Any]:
    """Classify all dump transactions into to_import vs skipped_duplicates + simulate FEFO."""
    lmap = snap["legacy_map"]
    max_ids = snap["max_legacy_ids"]
    cutoff = snap["cutoff"]
    last_sale_date = cutoff["last_sale_date"]
    last_bill_num = cutoff["last_bill_numeric"]

    dump_fy_map: dict[int, str] = {}
    for row in tables["acyear"]:
        name = _text(row[3])
        if name:
            dump_fy_map[int(row[0])] = name

    item_res = master_plan["item_res"]
    customer_res = master_plan["customer_res"]
    supplier_res = master_plan["supplier_res"]
    ledger_res = master_plan["ledger_res"]

    # Index child item rows and *vhdetail rows by header VhID
    pur_items_by_vh: dict[int, list[list]] = defaultdict(list)
    for r in tables["invoiceitemdetail"]:
        pur_items_by_vh[int(r[1])].append(r)

    sale_items_by_vh: dict[int, list[list]] = defaultdict(list)
    for r in tables["salesitemdetail"]:
        sale_items_by_vh[int(r[1])].append(r)

    cn_items_by_vh: dict[int, list[list]] = defaultdict(list)
    for r in tables["creditnoteitemdetail"]:
        cn_items_by_vh[int(r[1])].append(r)

    dn_items_by_vh: dict[int, list[list]] = defaultdict(list)
    for r in tables["debitnoteitemdetail"]:
        dn_items_by_vh[int(r[1])].append(r)

    je_items_by_vh: dict[int, list[list]] = defaultdict(list)
    for r in tables["journalvhdetail"]:
        je_items_by_vh[int(r[3])].append(r)

    vhdetails: dict[str, dict[int, list[list]]] = {}
    for dtl_tbl in (
        "salesvhdetail",
        "invoicevhdetail",
        "creditnotevhdetail",
        "debitnotevhdetail",
        "receiptvhdetail",
        "paymentvhdetail",
    ):
        mp: dict[int, list[list]] = defaultdict(list)
        for r in tables[dtl_tbl]:
            mp[int(r[3])].append(r)
        vhdetails[dtl_tbl] = mp

    skipped_samples: list[dict] = []
    warnings: list[dict] = list(master_plan["warnings"])
    ambiguous_txns: list[dict] = []

    def _add_skip_sample(entity: str, lid: int, vno: str, dt: str, amt: float, reason: str) -> None:
        if len(skipped_samples) < 50:
            skipped_samples.append({
                "entity": entity,
                "legacy_id": lid,
                "voucher_no": vno,
                "date": dt,
                "amount": round(amt, 2),
                "reason": reason,
            })

    # 1. Purchases
    mapped_pur = lmap.get("purchase", {})
    max_pur_id = max_ids.get("purchase", 0)
    delta_purchases: list[dict] = []
    skip_pur_bills = 0
    skip_pur_lines = 0
    pur_vnos_seen = set(snap["pur_vnos"])

    for row in tables["invoicevhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vh_type = _text(row[2]) or "Credit"
        vno_base = f"{fy_name}-{vh_type}-{row[3]}" if fy_name else f"{vh_type}-{row[3]}"
        vdate = _date(row[4])
        net_amt = _number(row[7])
        lines = pur_items_by_vh.get(lid, [])

        sup_leg_id = int(row[8]) if row[8] is not None else None
        sup_info = supplier_res.get(sup_leg_id, {}) if sup_leg_id is not None else {}

        dup_reason = None
        if lid in mapped_pur:
            dup_reason = "Already in legacy_id_map"
        elif max_pur_id > 0 and lid <= max_pur_id:
            dup_reason = f"Legacy purchase ID <= cutoff max ({max_pur_id})"
        elif lid in snap["pur_rem_ids"]:
            dup_reason = "Matched in remarks"
        elif vno_base in snap["pur_vnos"] or f"{vno_base}#{lid}" in snap["pur_vnos"]:
            dup_reason = f"Voucher {vno_base} already exists"
        elif max_pur_id == 0 and sup_info.get("id") and _text(row[9]):
            if (sup_info["id"], _text(row[9]), _date(row[10])) in snap["pur_sigs"]:
                dup_reason = f"Supplier invoice {_text(row[9])} already exists"

        if dup_reason:
            skip_pur_bills += 1
            skip_pur_lines += len(lines)
            _add_skip_sample("purchase", lid, vno_base, vdate, net_amt, dup_reason)
            continue

        # Check ambiguous master
        amb_reasons = []
        if sup_info.get("action") == "ambiguous":
            amb_reasons.append(f"Ambiguous supplier '{sup_info.get('name')}'")
        elif not sup_info:
            amb_reasons.append(f"Missing supplier ledger {sup_leg_id}")
        for ln in lines:
            it_info = item_res.get(int(ln[2]), {})
            if it_info.get("action") == "ambiguous":
                amb_reasons.append(f"Ambiguous item '{it_info.get('name')}'")
            elif not it_info:
                amb_reasons.append(f"Missing item {ln[2]}")

        if amb_reasons:
            skip_pur_bills += 1
            skip_pur_lines += len(lines)
            ambiguous_txns.append({"entity": "purchase", "legacy_id": lid, "voucher_no": vno_base, "reasons": amb_reasons})
            warnings.append({"kind": "ambiguous_transaction_skipped", "message": f"Skipped purchase {vno_base} (ID {lid}): {'; '.join(amb_reasons)}"})
            continue

        vno = vno_base if vno_base not in pur_vnos_seen else f"{vno_base}#{lid}"
        pur_vnos_seen.add(vno)
        delta_purchases.append({
            "legacy_id": lid,
            "date": vdate,
            "voucher_no": vno,
            "row": row,
            "lines": lines,
            "vhdetails": vhdetails["invoicevhdetail"].get(lid, []),
        })

    # 2. Sales
    mapped_sales = lmap.get("sale", {})
    max_sale_id = max_ids.get("sale", 0)
    delta_sales: list[dict] = []
    skip_sale_bills = 0
    skip_sale_lines = 0
    sale_bnos_seen = set(snap["existing_bill_nos"].keys())
    walkin_fallback_id = lmap.get("customer_by_ledger", {}).get(7)

    for row in tables["salesvhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vh_type = _text(row[2]) or "Cash"
        vh_no = row[3]
        sdate = _date(row[4])
        stime = _text(row[5])
        net_amt = _number(row[7])
        bill_raw = row[8]
        bill_str = str(bill_raw).strip() if bill_raw not in (None, "", 0, "0", "0.0") else ""
        if bill_str.endswith(".0") and bill_str[:-2].isdigit():
            bill_str = bill_str[:-2]
        bill_num = int(bill_str) if bill_str.isdigit() else None
        lines = sale_items_by_vh.get(lid, [])

        pat_norm = _norm_text(row[10])
        is_walkin = (not bill_str) and pat_norm in ("", "WALKIN", "WALK-IN", "WALK IN")
        voucher_ref = f"{fy_name}-{vh_type}-{vh_no}-S{lid}" if fy_name else f"{vh_type}-{vh_no}-S{lid}"

        if bill_str:
            base_bno = f"{fy_name}-{bill_str}" if fy_name else bill_str
            coll_bno = f"{base_bno}#{lid}"
        elif is_walkin:
            # Walk-in bills without a BillNo (BillNo=0/blank) must remain unnumbered
            # (bill_no = ''), matching sales_invoices schema and earlier PMS walk-in bills.
            base_bno = ""
            coll_bno = ""
        else:
            base_bno = voucher_ref
            coll_bno = base_bno

        dup_reason = None
        if lid in mapped_sales:
            dup_reason = "Already in legacy_id_map"
        elif max_sale_id > 0 and lid <= max_sale_id:
            dup_reason = f"Legacy sale ID <= cutoff max ({max_sale_id})"
        elif lid in snap["existing_sale_remark_ids"]:
            dup_reason = "Matched in remarks"
        elif coll_bno and coll_bno in snap["existing_bill_nos"]:
            dup_reason = f"Bill {coll_bno} already exists"
        elif not bill_str and not is_walkin and base_bno in snap["existing_bill_nos"]:
            dup_reason = f"Counter bill {base_bno} already exists"
        elif not bill_str and voucher_ref in snap["existing_bill_nos"]:
            dup_reason = f"Counter bill {voucher_ref} already exists"
        elif bill_str and (base_bno in snap["existing_bill_nos"] or bill_str in snap["existing_bill_nos"]):
            existing_b = snap["existing_bill_nos"].get(base_bno) or snap["existing_bill_nos"].get(bill_str)
            if max_sale_id == 0:
                # Synthetic DB without legacy_id_map: skip <= cutoff bill numbers or matching date+amount
                if bill_num is not None and last_bill_num > 0 and bill_num <= last_bill_num and sdate <= last_sale_date:
                    dup_reason = f"Bill {base_bno} <= cutoff bill {last_bill_num}"
                elif existing_b and existing_b["sale_date"] == sdate and abs(existing_b["net_amount"] - net_amt) < 0.01:
                    dup_reason = f"Bill {base_bno} already exists"
        elif max_sale_id == 0:
            if bill_num is not None and last_bill_num > 0 and bill_num <= last_bill_num and sdate <= last_sale_date and vh_type.lower() == "cash":
                dup_reason = f"Bill {bill_str} <= cutoff bill {last_bill_num}"
            elif not bill_str and last_sale_date and (
                sdate < last_sale_date
                or (sdate == last_sale_date and (sdate, stime, round(net_amt, 2), pat_norm or "WALKIN") in snap["existing_sale_sigs"])
            ):
                dup_reason = "Pre-cutoff / existing counter sale"

        if dup_reason:
            skip_sale_bills += 1
            skip_sale_lines += len(lines)
            _add_skip_sample("sale", lid, base_bno or voucher_ref, sdate, net_amt, dup_reason)
            continue

        # Check ambiguous master
        cust_leg_id = int(row[9]) if row[9] is not None else None
        cust_info = customer_res.get(cust_leg_id, {}) if cust_leg_id is not None else {}
        amb_reasons = []
        if cust_info.get("action") == "ambiguous":
            amb_reasons.append(f"Ambiguous customer '{cust_info.get('name')}'")
        elif not cust_info and walkin_fallback_id is None and cust_leg_id != 7:
            amb_reasons.append(f"Missing customer ledger {cust_leg_id}")
        for ln in lines:
            it_info = item_res.get(int(ln[2]), {})
            if it_info.get("action") == "ambiguous":
                amb_reasons.append(f"Ambiguous item '{it_info.get('name')}'")
            elif not it_info:
                amb_reasons.append(f"Missing item {ln[2]}")

        if amb_reasons:
            skip_sale_bills += 1
            skip_sale_lines += len(lines)
            ambiguous_txns.append({"entity": "sale", "legacy_id": lid, "bill_no": base_bno or voucher_ref, "reasons": amb_reasons})
            warnings.append({"kind": "ambiguous_transaction_skipped", "message": f"Skipped sale {base_bno or voucher_ref} (ID {lid}): {'; '.join(amb_reasons)}"})
            continue

        if is_walkin:
            final_bno = ""
        else:
            final_bno = base_bno if base_bno not in sale_bnos_seen else f"{base_bno}#{lid}"
            sale_bnos_seen.add(final_bno)
        delta_sales.append({
            "legacy_id": lid,
            "date": sdate,
            "bill_no": final_bno,
            "voucher_ref": voucher_ref,
            "bill_num": bill_num,
            "is_walkin": is_walkin,
            "row": row,
            "lines": lines,
            "vhdetails": vhdetails["salesvhdetail"].get(lid, []),
        })

    # 3. Stock adjustments (strictly after cutoff date)
    mapped_adj = lmap.get("stock_adjustment", {})
    delta_adjustments: list[dict] = []
    skip_adj = 0
    for row in tables["stockadjusted"]:
        lid = int(row[0])
        adate = _date(row[2])
        qty = _number(row[6])
        dup_reason = None
        if lid in mapped_adj or lid in snap["adj_rem_ids"]:
            dup_reason = "Already imported"
        elif last_sale_date and adate <= last_sale_date:
            dup_reason = f"Adjustment date {adate} <= cutoff {last_sale_date}"
        elif not adate:
            dup_reason = "Empty adjustment date"
        if dup_reason:
            skip_adj += 1
            continue
        it_info = item_res.get(int(row[3]), {})
        if not it_info or it_info.get("action") == "ambiguous":
            skip_adj += 1
            ambiguous_txns.append({"entity": "stock_adjustment", "legacy_id": lid, "reasons": [f"Item {row[3]} ambiguous/missing"]})
            continue
        delta_adjustments.append({
            "legacy_id": lid,
            "date": adate,
            "qty": qty,
            "row": row,
        })

    # 4. Credit Notes
    mapped_cn = lmap.get("credit_note", {})
    max_cn_id = max_ids.get("credit_note", 0)
    delta_cns: list[dict] = []
    skip_cn = 0
    cn_vnos_seen = set(snap["cn_vnos"])
    for row in tables["creditnotevhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vno_base = f"{fy_name}-{_text(row[2]) or 'CreditNote'}-{row[3]}" if fy_name else f"{_text(row[2]) or 'CreditNote'}-{row[3]}"
        vdate = _date(row[4])
        lines = cn_items_by_vh.get(lid, [])
        dup_reason = None
        if lid in mapped_cn:
            dup_reason = "Already in legacy_id_map"
        elif max_cn_id > 0 and lid <= max_cn_id:
            dup_reason = f"Legacy ID <= cutoff max ({max_cn_id})"
        elif lid in snap["cn_rem_ids"]:
            dup_reason = "Matched in remarks"
        elif vno_base in snap["cn_vnos"] or f"{vno_base}#{lid}" in snap["cn_vnos"]:
            dup_reason = f"Voucher {vno_base} already exists"
        if dup_reason:
            skip_cn += 1
            _add_skip_sample("credit_note", lid, vno_base, vdate, _number(row[7]), dup_reason)
            continue

        cust_info = customer_res.get(int(row[8]), {}) if row[8] is not None else {}
        amb_reasons = []
        if cust_info.get("action") == "ambiguous":
            amb_reasons.append(f"Ambiguous customer '{cust_info.get('name')}'")
        elif not cust_info:
            amb_reasons.append(f"Missing customer {row[8]}")
        for ln in lines:
            it_info = item_res.get(int(ln[4]), {})
            if it_info.get("action") == "ambiguous":
                amb_reasons.append(f"Ambiguous item '{it_info.get('name')}'")
            elif not it_info:
                amb_reasons.append(f"Missing item {ln[4]}")
        if amb_reasons:
            skip_cn += 1
            ambiguous_txns.append({"entity": "credit_note", "legacy_id": lid, "voucher_no": vno_base, "reasons": amb_reasons})
            warnings.append({"kind": "ambiguous_transaction_skipped", "message": f"Skipped credit note {vno_base}: {'; '.join(amb_reasons)}"})
            continue
        vno = vno_base if vno_base not in cn_vnos_seen else f"{vno_base}#{lid}"
        cn_vnos_seen.add(vno)
        delta_cns.append({
            "legacy_id": lid, "date": vdate, "voucher_no": vno, "row": row,
            "lines": lines, "vhdetails": vhdetails["creditnotevhdetail"].get(lid, []),
        })

    # 5. Debit Notes
    mapped_dn = lmap.get("debit_note", {})
    max_dn_id = max_ids.get("debit_note", 0)
    delta_dns: list[dict] = []
    skip_dn = 0
    dn_vnos_seen = set(snap["dn_vnos"])
    for row in tables["debitnotevhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vno_base = f"{fy_name}-{_text(row[2]) or 'DebitNote'}-{row[3]}" if fy_name else f"{_text(row[2]) or 'DebitNote'}-{row[3]}"
        vdate = _date(row[4])
        lines = dn_items_by_vh.get(lid, [])
        dup_reason = None
        if lid in mapped_dn:
            dup_reason = "Already in legacy_id_map"
        elif max_dn_id > 0 and lid <= max_dn_id:
            dup_reason = f"Legacy ID <= cutoff max ({max_dn_id})"
        elif lid in snap["dn_rem_ids"]:
            dup_reason = "Matched in remarks"
        elif vno_base in snap["dn_vnos"] or f"{vno_base}#{lid}" in snap["dn_vnos"]:
            dup_reason = f"Voucher {vno_base} already exists"
        if dup_reason:
            skip_dn += 1
            _add_skip_sample("debit_note", lid, vno_base, vdate, _number(row[7]), dup_reason)
            continue

        sup_info = supplier_res.get(int(row[8]), {}) if row[8] is not None else {}
        amb_reasons = []
        if sup_info.get("action") == "ambiguous":
            amb_reasons.append(f"Ambiguous supplier '{sup_info.get('name')}'")
        elif not sup_info:
            amb_reasons.append(f"Missing supplier {row[8]}")
        for ln in lines:
            it_info = item_res.get(int(ln[4]), {})
            if it_info.get("action") == "ambiguous":
                amb_reasons.append(f"Ambiguous item '{it_info.get('name')}'")
            elif not it_info:
                amb_reasons.append(f"Missing item {ln[4]}")
        if amb_reasons:
            skip_dn += 1
            ambiguous_txns.append({"entity": "debit_note", "legacy_id": lid, "voucher_no": vno_base, "reasons": amb_reasons})
            warnings.append({"kind": "ambiguous_transaction_skipped", "message": f"Skipped debit note {vno_base}: {'; '.join(amb_reasons)}"})
            continue
        vno = vno_base if vno_base not in dn_vnos_seen else f"{vno_base}#{lid}"
        dn_vnos_seen.add(vno)
        delta_dns.append({
            "legacy_id": lid, "date": vdate, "voucher_no": vno, "row": row,
            "lines": lines, "vhdetails": vhdetails["debitnotevhdetail"].get(lid, []),
        })

    # 6. Receipts
    mapped_rec = lmap.get("receipt", {})
    max_rec_id = max_ids.get("receipt", 0)
    delta_receipts: list[dict] = []
    skip_rec = 0
    rec_vnos_seen = set(snap["rec_vnos"])
    for row in tables["receiptvhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vno_base = f"{fy_name}-{_text(row[2]) or 'Receipt'}-{row[3]}" if fy_name else f"{_text(row[2]) or 'Receipt'}-{row[3]}"
        rdate = _date(row[4])
        amt = _number(row[7])
        dup_reason = None
        if lid in mapped_rec:
            dup_reason = "Already in legacy_id_map"
        elif max_rec_id > 0 and lid <= max_rec_id:
            dup_reason = f"Legacy ID <= cutoff max ({max_rec_id})"
        elif lid in snap["rec_rem_ids"]:
            dup_reason = "Matched in remarks"
        elif vno_base in snap["rec_vnos"] or f"{vno_base}#{lid}" in snap["rec_vnos"]:
            dup_reason = f"Voucher {vno_base} already exists"
        if dup_reason:
            skip_rec += 1
            _add_skip_sample("receipt", lid, vno_base, rdate, amt, dup_reason)
            continue
        cust_info = customer_res.get(int(row[8]), {}) if row[8] is not None else {}
        if not cust_info or cust_info.get("action") == "ambiguous":
            skip_rec += 1
            ambiguous_txns.append({"entity": "receipt", "legacy_id": lid, "voucher_no": vno_base, "reasons": [f"Customer {row[8]} ambiguous/missing"]})
            warnings.append({"kind": "ambiguous_transaction_skipped", "message": f"Skipped receipt {vno_base}: customer {row[8]} ambiguous/missing"})
            continue
        if cust_info.get("id") and (cust_info["id"], rdate, round(amt, 2)) in snap["rec_sigs"]:
            warnings.append({
                "kind": "possible_manual_duplicate_receipt",
                "message": (
                    f"Receipt ID {lid} ({vno_base}, {rdate}, ₹{amt:.2f}) matches an existing "
                    f"PMS receipt by customer+date+amount — verify before/after apply."
                ),
            })
        vno = vno_base if vno_base not in rec_vnos_seen else f"{vno_base}#{lid}"
        rec_vnos_seen.add(vno)
        delta_receipts.append({
            "legacy_id": lid, "date": rdate, "voucher_no": vno, "row": row,
            "vhdetails": vhdetails["receiptvhdetail"].get(lid, []),
        })

    # 7. Payments
    mapped_pay = lmap.get("payment", {})
    max_pay_id = max_ids.get("payment", 0)
    delta_payments: list[dict] = []
    skip_pay = 0
    pay_vnos_seen = set(snap["pay_vnos"])
    for row in tables["paymentvhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vno_base = f"{fy_name}-{_text(row[2]) or 'Payment'}-{row[3]}" if fy_name else f"{_text(row[2]) or 'Payment'}-{row[3]}"
        pdate = _date(row[4])
        amt = _number(row[7])
        dup_reason = None
        if lid in mapped_pay:
            dup_reason = "Already in legacy_id_map"
        elif max_pay_id > 0 and lid <= max_pay_id:
            dup_reason = f"Legacy ID <= cutoff max ({max_pay_id})"
        elif lid in snap["pay_rem_ids"]:
            dup_reason = "Matched in remarks"
        elif vno_base in snap["pay_vnos"] or f"{vno_base}#{lid}" in snap["pay_vnos"]:
            dup_reason = f"Voucher {vno_base} already exists"
        if dup_reason:
            skip_pay += 1
            _add_skip_sample("payment", lid, vno_base, pdate, amt, dup_reason)
            continue
        sup_info = supplier_res.get(int(row[8]), {}) if row[8] is not None else {}
        if not sup_info or sup_info.get("action") == "ambiguous":
            skip_pay += 1
            ambiguous_txns.append({"entity": "payment", "legacy_id": lid, "voucher_no": vno_base, "reasons": [f"Supplier {row[8]} ambiguous/missing"]})
            warnings.append({"kind": "ambiguous_transaction_skipped", "message": f"Skipped payment {vno_base}: supplier {row[8]} ambiguous/missing"})
            continue
        vno = vno_base if vno_base not in pay_vnos_seen else f"{vno_base}#{lid}"
        pay_vnos_seen.add(vno)
        delta_payments.append({
            "legacy_id": lid, "date": pdate, "voucher_no": vno, "row": row,
            "vhdetails": vhdetails["paymentvhdetail"].get(lid, []),
        })

    # 8. Journals
    mapped_je = lmap.get("journal", {})
    delta_journals: list[dict] = []
    skip_je = 0
    je_vnos_seen = set(snap["je_vnos"])
    for row in tables["journalvhheader"]:
        lid = int(row[0])
        fy_name = _resolve_fy_name_for_row(row[1], _date(row[4]), dump_fy_map, snap["financial_years"])
        vno_base = f"{fy_name}-{_text(row[2]) or 'Journal'}-{row[3]}" if fy_name else f"{_text(row[2]) or 'Journal'}-{row[3]}"
        jdate = _date(row[4])
        lines = je_items_by_vh.get(lid, [])
        if lid in mapped_je or vno_base in snap["je_vnos"] or f"{vno_base}#{lid}" in snap["je_vnos"]:
            skip_je += 1
            _add_skip_sample("journal", lid, vno_base, jdate, _number(row[7]), "Already imported")
            continue
        amb_reasons = []
        for ln in lines:
            l_info = ledger_res.get(int(ln[5]), {})
            if not l_info or l_info.get("action") == "ambiguous":
                amb_reasons.append(f"Ambiguous/missing ledger {ln[5]}")
        if amb_reasons:
            skip_je += 1
            ambiguous_txns.append({"entity": "journal", "legacy_id": lid, "voucher_no": vno_base, "reasons": amb_reasons})
            continue
        vno = vno_base if vno_base not in je_vnos_seen else f"{vno_base}#{lid}"
        je_vnos_seen.add(vno)
        delta_journals.append({
            "legacy_id": lid, "date": jdate, "voucher_no": vno, "row": row, "lines": lines,
        })

    # ── Chronological FEFO Stock & Batch Simulation ──────────────────────────
    # Map existing DB batches by virtual item key ("id:<db_id>" or "new:<legacy_item_id>")
    def _virt_item_key(leg_item_id: int) -> str:
        info = item_res.get(leg_item_id, {})
        if info.get("id") is not None:
            return f"id:{info['id']}"
        return f"new:{leg_item_id}"

    sim_batches: dict[tuple[str, str], dict] = {}
    existing_batch_keys: set[tuple[str, str]] = set()
    for b in snap["batches"]:
        vkey = f"id:{b['item_id']}"
        bno = str(b["batch_no"] or "").strip()
        sim_batches[(vkey, bno)] = {
            "expiry": str(b.get("expiry") or ""),
            "qty": float(b.get("stock_qty") or 0.0),
        }
        existing_batch_keys.add((vkey, bno))

    events: list[tuple[str, int, int, str, dict]] = []
    for p in delta_purchases:
        events.append((p["date"], 0, p["legacy_id"], "purchase", p))
    for a in delta_adjustments:
        events.append((a["date"], 1, a["legacy_id"], "adj", a))
    for s in delta_sales:
        events.append((s["date"], 2, s["legacy_id"], "sale", s))
    for c in delta_cns:
        events.append((c["date"], 3, c["legacy_id"], "cn", c))
    for d in delta_dns:
        events.append((d["date"], 4, d["legacy_id"], "dn", d))
    events.sort(key=lambda x: (x[0], x[1], x[2]))

    new_batch_keys: set[tuple[str, str]] = set()
    missing_batches: list[dict] = []

    def _fefo_key(entry: tuple[tuple[str, str], dict], ref_date: date) -> tuple:
        (_vk, bno), data = entry
        exp = StockDAO.parse_expiry_date(data["expiry"])
        if exp is not None and exp >= ref_date:
            grp = 0
            exp_sort = exp
        elif exp is not None:
            grp = 1
            exp_sort = exp
        else:
            grp = 2
            exp_sort = date.max
        return (grp, exp_sort, bno.upper())

    for dt_str, _, _, kind, obj in events:
        if kind == "purchase":
            for ln in obj["lines"]:
                vkey = _virt_item_key(int(ln[2]))
                bno = _text(ln[3])
                qty = (_number(ln[6]) + _number(ln[7])) * pack_factor(_pack(ln[4]))
                if (vkey, bno) not in sim_batches:
                    sim_batches[(vkey, bno)] = {"expiry": _date(ln[5]), "qty": qty}
                    if (vkey, bno) not in existing_batch_keys:
                        new_batch_keys.add((vkey, bno))
                else:
                    sim_batches[(vkey, bno)]["qty"] += qty
        elif kind == "adj":
            r = obj["row"]
            vkey = _virt_item_key(int(r[3]))
            bno = _text(r[4])
            qty = _number(r[6])
            if (vkey, bno) not in sim_batches:
                sim_batches[(vkey, bno)] = {"expiry": _date(r[5]), "qty": max(0.0, qty)}
                if (vkey, bno) not in existing_batch_keys:
                    new_batch_keys.add((vkey, bno))
            else:
                sim_batches[(vkey, bno)]["qty"] = max(0.0, sim_batches[(vkey, bno)]["qty"] + qty)
        elif kind == "cn":
            for ln in obj["lines"]:
                vkey = _virt_item_key(int(ln[4]))
                bno = _text(ln[5])
                qty = _number(ln[8])
                if (vkey, bno) in sim_batches and qty > 0:
                    sim_batches[(vkey, bno)]["qty"] += qty
        elif kind == "dn":
            for ln in obj["lines"]:
                vkey = _virt_item_key(int(ln[4]))
                bno = _text(ln[5])
                qty = _number(ln[8])
                if (vkey, bno) in sim_batches and qty > 0:
                    sim_batches[(vkey, bno)]["qty"] = max(0.0, sim_batches[(vkey, bno)]["qty"] - qty)
        elif kind == "sale":
            try:
                ref_dt = datetime.strptime(dt_str, "%Y-%m-%d").date() if dt_str else date.today()
            except ValueError:
                ref_dt = date.today()
            for ln in obj["lines"]:
                leg_item_id = int(ln[2])
                vkey = _virt_item_key(leg_item_id)
                bno = _text(ln[4])
                need = _number(ln[7])
                it_info = item_res.get(leg_item_id, {})
                it_name = it_info.get("name", f"Item#{leg_item_id}")

                exact = sim_batches.get((vkey, bno))
                exact_avail = float(exact["qty"]) if exact else 0.0
                item_pos = [
                    (k, d) for k, d in sim_batches.items()
                    if k[0] == vkey and d["qty"] > 0.0001
                ]
                item_total = sum(d["qty"] for _, d in item_pos)

                rem = need
                used_batches: list[dict] = []
                if exact and exact_avail > 0.0001:
                    take = min(exact_avail, rem)
                    exact["qty"] = round(exact["qty"] - take, 4)
                    rem = round(rem - take, 4)
                    used_batches.append({"batch_no": bno, "qty": take})

                if rem > 0.0001:
                    # Exact batch missing or insufficient -> record honestly & check FEFO
                    fefo_cands = sorted(
                        [(k, d) for k, d in sim_batches.items() if k[0] == vkey and k[1] != bno and d["qty"] > 0.0001],
                        key=lambda e: _fefo_key(e, ref_dt),
                    )
                    for (_vk, cand_bno), cand_data in fefo_cands:
                        take = min(cand_data["qty"], rem)
                        cand_data["qty"] = round(cand_data["qty"] - take, 4)
                        rem = round(rem - take, 4)
                        used_batches.append({"batch_no": cand_bno, "qty": take})
                        if rem <= 0.0001:
                            break
                    fefo_covered = rem <= 0.0001
                    missing_batches.append({
                        "sale_legacy_id": obj["legacy_id"],
                        "bill_no": obj["bill_no"],
                        "sale_date": dt_str,
                        "item_id": it_info.get("id"),
                        "legacy_item_id": leg_item_id,
                        "item_name": it_name,
                        "requested_batch": bno,
                        "requested_qty": round(need, 4),
                        "exact_batch_available": round(exact_avail, 4),
                        "item_total_available": round(item_total, 4),
                        "shortage_qty": round(max(0.0, rem), 4),
                        "fefo_covered": fefo_covered,
                        "status": "fefo_fallback" if fefo_covered else "insufficient_stock",
                        "batches_used": used_batches,
                    })

    if missing_batches:
        shortage_count = sum(1 for m in missing_batches if not m["fefo_covered"])
        fefo_count = len(missing_batches) - shortage_count
        warnings.append({
            "kind": "stock_batch_warnings",
            "message": (
                f"{len(missing_batches)} sale line(s) had missing/insufficient exact batch "
                f"({fefo_count} covered via FEFO, {shortage_count} unfulfilled shortage)."
            ),
        })

    # Estimate planned ledger_transactions count
    planned_ledger_entries = 0
    for s in delta_sales:
        planned_ledger_entries += len(s["vhdetails"]) if s["vhdetails"] else (2 if _number(s["row"][21]) > 0 else 2)
    for p in delta_purchases:
        planned_ledger_entries += len(p["vhdetails"]) if p["vhdetails"] else 2
    for c in delta_cns:
        if c["vhdetails"]:
            planned_ledger_entries += len(c["vhdetails"])
        elif _text(c["row"][14]).upper() == "Y" and _number(c["row"][7]) > 0:
            planned_ledger_entries += 2
    for d in delta_dns:
        if d["vhdetails"]:
            planned_ledger_entries += len(d["vhdetails"])
        elif _text(d["row"][14]).upper() == "Y" and _number(d["row"][7]) > 0:
            planned_ledger_entries += 2
    for r in delta_receipts:
        planned_ledger_entries += len(r["vhdetails"]) if r["vhdetails"] else 2
    for p in delta_payments:
        planned_ledger_entries += len(p["vhdetails"]) if p["vhdetails"] else 2
    for j in delta_journals:
        planned_ledger_entries += len(j["lines"])

    sale_nums = [s["bill_num"] for s in delta_sales if s["bill_num"] is not None]
    sale_dates = [s["date"] for s in delta_sales if s["date"]]
    sales_bill_range = f"{min(sale_nums)} .. {max(sale_nums)}" if sale_nums else ""
    sales_date_range = f"{min(sale_dates)} .. {max(sale_dates)}" if sale_dates else ""
    walkin_bills_no_number = sum(1 for s in delta_sales if s.get("is_walkin"))
    if walkin_bills_no_number > 0:
        warnings.append({
            "kind": "walkin_bills_no_number",
            "message": f"walkin bills (no number): {walkin_bills_no_number}",
        })

    to_import = {
        "sales_bills": len(delta_sales),
        "sales_lines": sum(len(s["lines"]) for s in delta_sales),
        "walkin_bills_no_number": walkin_bills_no_number,
        "sales_bill_range": sales_bill_range,
        "sales_date_range": sales_date_range,
        "sales_total_amount": round(sum(_number(s["row"][7]) for s in delta_sales), 2),
        "purchase_bills": len(delta_purchases),
        "purchase_lines": sum(len(p["lines"]) for p in delta_purchases),
        "purchase_total_amount": round(sum(_number(p["row"][7]) for p in delta_purchases), 2),
        "credit_notes": len(delta_cns),
        "credit_note_lines": sum(len(c["lines"]) for c in delta_cns),
        "credit_notes_total_amount": round(sum(_number(c["row"][7]) for c in delta_cns), 2),
        "debit_notes": len(delta_dns),
        "debit_note_lines": sum(len(d["lines"]) for d in delta_dns),
        "debit_notes_total_amount": round(sum(_number(d["row"][7]) for d in delta_dns), 2),
        "stock_adjustments": len(delta_adjustments),
        "receipts": len(delta_receipts),
        "receipts_total_amount": round(sum(_number(r["row"][7]) for r in delta_receipts), 2),
        "payments": len(delta_payments),
        "payments_total_amount": round(sum(_number(p["row"][7]) for p in delta_payments), 2),
        "journals": len(delta_journals),
        "journal_lines": sum(len(j["lines"]) for j in delta_journals),
        "new_masters": master_plan["new_masters_count"],
        "new_batches": len(new_batch_keys),
        "ledger_entries": planned_ledger_entries,
        "ambiguous_skipped": len(ambiguous_txns),
    }

    skipped_duplicates = {
        "sales_bills": skip_sale_bills,
        "sales_lines": skip_sale_lines,
        "purchase_bills": skip_pur_bills,
        "purchase_lines": skip_pur_lines,
        "credit_notes": skip_cn,
        "debit_notes": skip_dn,
        "stock_adjustments": skip_adj,
        "receipts": skip_rec,
        "payments": skip_pay,
        "journals": skip_je,
        "total": skip_sale_bills + skip_pur_bills + skip_cn + skip_dn + skip_adj + skip_rec + skip_pay + skip_je,
        "samples": skipped_samples,
    }

    return {
        "to_import": to_import,
        "skipped_duplicates": skipped_duplicates,
        "missing_batches": missing_batches,
        "warnings": warnings,
        "ambiguous_txns": ambiguous_txns,
        "delta_purchases": delta_purchases,
        "delta_sales": delta_sales,
        "delta_adjustments": delta_adjustments,
        "delta_cns": delta_cns,
        "delta_dns": delta_dns,
        "delta_receipts": delta_receipts,
        "delta_payments": delta_payments,
        "delta_journals": delta_journals,
        "dump_fy_map": dump_fy_map,
        "new_batch_keys": new_batch_keys,
        "table_cols": table_cols,
    }


# ── Public Dry-Run API ───────────────────────────────────────────────────────

def analyze_incremental_sql(
    sql_path: str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str] | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Read-only dry-run analysis of an incremental Pharma-WINNER `.sql` dump.

    Never writes to the target SQLite database (uses ``?mode=ro`` +
    ``PRAGMA query_only = ON``).
    """
    started = time.time()
    resolved_db = _resolve_db_path(db_path)

    dump, tables, table_cols = _parse_dump(sql_path, progress_cb=progress_cb)
    _emit_progress(progress_cb, 52, "Reading PMS cutoff and existing records (read-only)...")

    conn = _open_readonly_conn(resolved_db)
    try:
        snap = _load_db_snapshot(conn)
        _emit_progress(progress_cb, 65, "Matching masters (customers, suppliers, items, ledgers)...")
        master_plan = _build_master_plan(tables, snap)

        _emit_progress(progress_cb, 78, "Computing delta and simulating FEFO stock availability...")
        delta = _classify_delta(tables, table_cols, snap, master_plan)

        _emit_progress(progress_cb, 92, "Computing Trial Balance before import...")
        tb_before = _compute_trial_balance_cur(conn)
    finally:
        conn.close()

    blocking_errors: list[str] = []
    ready_to_apply = len(blocking_errors) == 0

    _emit_progress(progress_cb, 100, "Dry-run analysis complete.")
    return {
        "sql_path": str(dump.path),
        "sql_bytes": dump.size_bytes,
        "cutoff": snap["cutoff"],
        "to_import": delta["to_import"],
        "skipped_duplicates": delta["skipped_duplicates"],
        "master_matching": master_plan["master_matching"],
        "warnings": delta["warnings"],
        "missing_batches": delta["missing_batches"],
        "trial_balance_before": tb_before,
        "ready_to_apply": ready_to_apply,
        "blocking_errors": blocking_errors,
        "elapsed_seconds": round(time.time() - started, 3),
    }


# ── Validated Backup Helper ──────────────────────────────────────────────────

def _create_validated_backup(
    db_path: str,
    backup_dir: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    """Checkpoint WAL if present, copy DB, verify SHA-256 == source and integrity_check == 'ok'."""
    if not os.path.isfile(db_path):
        raise IncrementalImportError(f"Target database not found: {db_path}")

    # Flush WAL into main DB file so byte-for-byte copy matches source SHA-256
    wal_path = f"{db_path}-wal"
    if os.path.isfile(wal_path) and os.path.getsize(wal_path) > 0:
        ck_conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            ck_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            ck_conn.commit()
        finally:
            ck_conn.close()

    dest_dir = os.path.abspath(str(backup_dir)) if backup_dir else os.path.join(
        os.path.dirname(os.path.abspath(db_path)), "backups"
    )
    os.makedirs(dest_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = os.path.join(dest_dir, f"pharmacy_pre_incremental_{stamp}.db")

    source_sha = compute_sha256(db_path)
    shutil.copy2(db_path, backup_path)
    backup_sha = compute_sha256(backup_path)
    if backup_sha != source_sha:
        raise IncrementalImportError(
            f"Backup SHA-256 mismatch (source={source_sha[:12]}, backup={backup_sha[:12]}). Aborting."
        )

    ro_conn = _open_readonly_conn(backup_path)
    try:
        integrity = ro_conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        ro_conn.close()

    if integrity != "ok":
        raise IncrementalImportError(f"Backup failed PRAGMA integrity_check: {integrity}")

    val = validate_backup(backup_path)
    if not val.get("valid"):
        raise IncrementalImportError(f"Backup failed schema validation: {val.get('reason')}")

    return {
        "path": backup_path,
        "sha256": backup_sha,
        "source_sha256": source_sha,
        "sha256_match": True,
        "size_bytes": os.path.getsize(backup_path),
        "integrity_check": integrity,
        "validated": True,
    }


# ── Transactional Apply Helpers ──────────────────────────────────────────────

def _ensure_infra_cur(cur: sqlite3.Cursor) -> dict[str, int]:
    """Ensure legacy_id_map, account_groups, and core system ledgers exist on open cursor."""
    cur.execute(
        """CREATE TABLE IF NOT EXISTS legacy_id_map (
               entity TEXT NOT NULL,
               legacy_id TEXT NOT NULL,
               new_id INTEGER NOT NULL,
               PRIMARY KEY (entity, legacy_id)
           )"""
    )
    account_roles.ensure_account_groups_cur(cur)
    from database.ledger_dao import LedgerDAO

    role_ledger: dict[str, int] = {}
    for role, cfg in account_roles.ACCOUNT_ROLES.items():
        lid, _ = LedgerDAO._ensure_system_ledger_cur(cur, role, cfg["name"], cfg["account_group"])
        role_ledger[role] = lid
    return role_ledger


def _ensure_financial_years_cur(cur: sqlite3.Cursor, tables: dict[str, list[list]]) -> dict[int, str]:
    fy_map: dict[int, str] = {}
    existing = {
        r["name"]: r["id"]
        for r in cur.execute("SELECT id, name FROM financial_years").fetchall()
    }
    has_active = cur.execute("SELECT 1 FROM financial_years WHERE is_active = 1").fetchone() is not None
    rows = []
    for r in tables["acyear"]:
        name = _text(r[3])
        sdate, edate = _date(r[1]), _date(r[2])
        if name and sdate and edate:
            rows.append((int(r[0]), name, sdate, edate))
            fy_map[int(r[0])] = name

    latest_name = sorted(rows, key=lambda x: x[2])[-1][1] if rows else None
    for lid, name, sdate, edate in rows:
        if name not in existing:
            activate = 1 if (not has_active and name == latest_name) else 0
            if activate:
                has_active = True
            cur.execute(
                "INSERT INTO financial_years (name, start_date, end_date, is_active, created_at) "
                "VALUES (?, ?, ?, ?, datetime('now'))",
                (name, sdate, edate, activate),
            )
            existing[name] = cur.lastrowid
        cur.execute(
            "INSERT OR IGNORE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('financial_year', ?, ?)",
            (str(lid), existing[name]),
        )
    return fy_map


def _apply_masters_cur(
    cur: sqlite3.Cursor,
    tables: dict[str, list[list]],
    master_plan: dict[str, Any],
    snap: dict[str, Any],
) -> tuple[dict[str, dict[int, int]], int]:
    """Create new non-ambiguous masters and record legacy_id_map entries."""
    maps: dict[str, dict[int, int]] = {
        "company": dict(snap["legacy_map"].get("company", {})),
        "unit": dict(snap["legacy_map"].get("unit", {})),
        "drug": dict(snap["legacy_map"].get("drug", {})),
        "doctor": dict(snap["legacy_map"].get("doctor", {})),
        "item": dict(snap["legacy_map"].get("item", {})),
        "ledger": dict(snap["legacy_map"].get("ledger", {})),
        "customer_by_ledger": dict(snap["legacy_map"].get("customer_by_ledger", {})),
        "supplier_by_ledger": dict(snap["legacy_map"].get("supplier_by_ledger", {})),
    }
    created_count = 0

    def _record_map(entity: str, lid: int, nid: int) -> None:
        maps[entity][lid] = nid
        cur.execute(
            "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES (?, ?, ?)",
            (entity, str(lid), int(nid)),
        )

    # Simple masters
    for lid, info in master_plan["company_res"].items():
        if info["action"] in ("mapped", "reuse"):
            _record_map("company", lid, int(info["id"]))
        elif info["action"] == "create":
            ex = cur.execute("SELECT id FROM companies WHERE company_name = ?", (info["name"],)).fetchone()
            if ex:
                _record_map("company", lid, ex["id"])
            else:
                cur.execute(
                    "INSERT INTO companies (company_name, short_name) VALUES (?, ?)",
                    (info["name"], info["payload"].get("short_name", "")),
                )
                _record_map("company", lid, cur.lastrowid)
                created_count += 1

    for lid, info in master_plan["unit_res"].items():
        if info["action"] in ("mapped", "reuse"):
            _record_map("unit", lid, int(info["id"]))
        elif info["action"] == "create":
            ex = cur.execute("SELECT id FROM units WHERE unit_name = ?", (info["name"],)).fetchone()
            if ex:
                _record_map("unit", lid, ex["id"])
            else:
                cur.execute("INSERT INTO units (unit_name) VALUES (?)", (info["name"],))
                _record_map("unit", lid, cur.lastrowid)
                created_count += 1

    for lid, info in master_plan["drug_res"].items():
        if info["action"] in ("mapped", "reuse"):
            _record_map("drug", lid, int(info["id"]))
        elif info["action"] == "create":
            ex = cur.execute("SELECT id FROM drugs WHERE drug_name = ?", (info["name"],)).fetchone()
            if ex:
                _record_map("drug", lid, ex["id"])
            else:
                cur.execute("INSERT INTO drugs (drug_name) VALUES (?)", (info["name"],))
                _record_map("drug", lid, cur.lastrowid)
                created_count += 1

    for lid, info in master_plan["doctor_res"].items():
        if info["action"] in ("mapped", "reuse"):
            _record_map("doctor", lid, int(info["id"]))
        elif info["action"] == "create":
            p = info["payload"]
            cur.execute(
                "INSERT INTO doctors (doctor_name, specialty, city, phone_no) VALUES (?, ?, ?, ?)",
                (info["name"], p.get("specialty", ""), p.get("city", ""), p.get("phone_no", "")),
            )
            _record_map("doctor", lid, cur.lastrowid)
            created_count += 1

    # Items
    for lid, info in master_plan["item_res"].items():
        if info["action"] in ("mapped", "reuse"):
            _record_map("item", lid, int(info["id"]))
        elif info["action"] == "create":
            p = info["payload"]
            unit_id = maps["unit"].get(p["legacy_unit_id"])
            comp_id = maps["company"].get(p["legacy_company_id"])
            ex = cur.execute(
                "SELECT id FROM items WHERE item_name = ? AND unit_id IS ?",
                (p["item_name"], unit_id),
            ).fetchone()
            if ex:
                _record_map("item", lid, ex["id"])
            else:
                cur.execute(
                    """INSERT INTO items (
                           item_name, unit_id, company_id, category_id, pack_size,
                           tax_structure, legacy_tax_id, discount, mrp, rate,
                           reorder_stock_level, scheduled, location, pathy, dpco
                       ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        p["item_name"], unit_id, comp_id, p["pack_size"],
                        p["tax_structure"], p["legacy_tax_id"], p["discount"],
                        p["mrp"], p["rate"], p["reorder_stock_level"],
                        p["scheduled"], p["location"], p["pathy"], p["dpco"],
                    ),
                )
                new_item_id = cur.lastrowid
                _record_map("item", lid, new_item_id)
                created_count += 1

    # Item ingredients for newly created items
    if _table_exists(cur, "item_ingredients"):
        existing_ing = {
            (r[0], r[1])
            for r in cur.execute("SELECT item_id, drug_id FROM item_ingredients").fetchall()
        }
        for row in tables["itemdrugs"]:
            iid = maps["item"].get(int(row[1]))
            did = maps["drug"].get(int(row[2]))
            if iid and did and (iid, did) not in existing_ing:
                cur.execute(
                    "INSERT INTO item_ingredients (item_id, drug_id, power) VALUES (?, ?, ?)",
                    (iid, did, _text(row[3])),
                )
                existing_ing.add((iid, did))

    # Account group name -> id map
    group_name_to_id = {
        r["group_name"]: r["id"]
        for r in cur.execute("SELECT id, group_name FROM account_groups").fetchall()
    }

    def _create_ledger(p: dict) -> int:
        ex = cur.execute(
            "SELECT id FROM account_ledgers WHERE ledger_name = ?", (p["ledger_name"],)
        ).fetchone()
        if ex:
            return int(ex["id"])
        gid = account_roles.resolve_account_group_id(cur, p["account_group"], group_name_to_id)
        cur.execute(
            """INSERT INTO account_ledgers (
                   ledger_name, account_group, account_group_id, opening_balance,
                   opening_balance_type, discount, credit_limit, credit_period,
                   address, city, state, contact_person, contact_no, tax_no
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                p["ledger_name"], p["account_group"], gid,
                p["opening_balance"], p["opening_balance_type"], p["discount"],
                p["credit_limit"], p["credit_period"], p["address"], p["city"],
                p["state"], p["contact_person"], p["contact_no"], p["tax_no"],
            ),
        )
        return cur.lastrowid

    # General ledgers first
    for lid, info in master_plan["ledger_res"].items():
        if lid in master_plan["customer_res"] or lid in master_plan["supplier_res"]:
            continue
        if info["action"] in ("mapped", "reuse"):
            _record_map("ledger", lid, int(info["id"]))
        elif info["action"] == "create":
            nid = _create_ledger(info["payload"])
            _record_map("ledger", lid, nid)
            created_count += 1

    # Customers
    for lid, info in master_plan["customer_res"].items():
        if info["action"] in ("mapped", "reuse"):
            cid = int(info["id"])
            _record_map("customer_by_ledger", lid, cid)
            cur.execute(
                "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('customer_ledger', ?, ?)",
                (str(lid), cid),
            )
            leg_id = info.get("ledger_id")
            if not leg_id:
                l_info = master_plan["ledger_res"].get(lid, {})
                if l_info.get("action") in ("mapped", "reuse") and l_info.get("id"):
                    leg_id = int(l_info["id"])
                else:
                    leg_id = _create_ledger({
                        "ledger_name": info["name"],
                        "account_group": "Sundry Debtors",
                        "opening_balance": 0.0,
                        "opening_balance_type": "Debit",
                        "discount": 0.0,
                        "credit_limit": 0.0,
                        "credit_period": 0,
                        "address": "",
                        "city": "",
                        "state": "",
                        "contact_person": "",
                        "contact_no": "",
                        "tax_no": "",
                    })
                    created_count += 1
                cur.execute("UPDATE customers SET ledger_id = ? WHERE id = ?", (leg_id, cid))
            _record_map("ledger", lid, int(leg_id))
        elif info["action"] == "create":
            p = info["payload"]
            l_info = master_plan["ledger_res"].get(lid, {})
            if l_info.get("action") in ("mapped", "reuse") and l_info.get("id"):
                new_ledger_id = int(l_info["id"])
            else:
                new_ledger_id = _create_ledger(p)
                created_count += 1
            _record_map("ledger", lid, new_ledger_id)
            cur.execute(
                """INSERT INTO customers (
                       customer_name, gstin, city, contact_person, contact_no,
                       address, state, discount, credit_limit, credit_period,
                       opening_balance, ledger_id
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    p["ledger_name"], normalize_gstin(p["tax_no"]), p["city"],
                    p["contact_person"], p["contact_no"], p["address"], p["state"],
                    p["discount"], p["credit_limit"], p["credit_period"],
                    p["raw_opening"], new_ledger_id,
                ),
            )
            cid = cur.lastrowid
            _record_map("customer_by_ledger", lid, cid)
            cur.execute(
                "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('customer_ledger', ?, ?)",
                (str(lid), cid),
            )
            created_count += 1

    # Suppliers
    for lid, info in master_plan["supplier_res"].items():
        if info["action"] in ("mapped", "reuse"):
            sid = int(info["id"])
            _record_map("supplier_by_ledger", lid, sid)
            leg_id = info.get("ledger_id")
            if not leg_id:
                l_info = master_plan["ledger_res"].get(lid, {})
                if l_info.get("action") in ("mapped", "reuse") and l_info.get("id"):
                    leg_id = int(l_info["id"])
                else:
                    leg_id = _create_ledger({
                        "ledger_name": info["name"],
                        "account_group": "Sundry Creditors",
                        "opening_balance": 0.0,
                        "opening_balance_type": "Credit",
                        "discount": 0.0,
                        "credit_limit": 0.0,
                        "credit_period": 0,
                        "address": "",
                        "city": "",
                        "state": "",
                        "contact_person": "",
                        "contact_no": "",
                        "tax_no": "",
                    })
                    created_count += 1
                cur.execute("UPDATE suppliers SET ledger_id = ? WHERE id = ?", (leg_id, sid))
            _record_map("ledger", lid, int(leg_id))
        elif info["action"] == "create":
            p = info["payload"]
            l_info = master_plan["ledger_res"].get(lid, {})
            if l_info.get("action") in ("mapped", "reuse") and l_info.get("id"):
                new_ledger_id = int(l_info["id"])
            else:
                new_ledger_id = _create_ledger(p)
                created_count += 1
            _record_map("ledger", lid, new_ledger_id)
            sup_opening = 0.0 if p["raw_opening"] == 0 else -p["raw_opening"]
            cur.execute(
                """INSERT INTO suppliers (
                       supplier_name, sales_tax_no, vat_or_tin, gstin, city,
                       contact_person, contact_no, address, state, discount,
                       credit_limit, credit_period, vat_tin, opening_balance, ledger_id
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    p["ledger_name"], p["sales_tax_no"], p["vat_or_tin"],
                    normalize_gstin(p["tax_no"]), p["city"], p["contact_person"],
                    p["contact_no"], p["address"], p["state"], p["discount"],
                    p["credit_limit"], p["credit_period"], p["vat_or_tin"],
                    sup_opening, new_ledger_id,
                ),
            )
            sid = cur.lastrowid
            _record_map("supplier_by_ledger", lid, sid)
            created_count += 1

    return maps, created_count


def _is_supplier_inter_state_cur(
    cur: sqlite3.Cursor,
    supplier_id: int,
    shop_state: str,
    shop_gstin: str,
) -> bool:
    row = cur.execute(
        """
        SELECT s.state, s.gstin, s.sales_tax_no, s.vat_tin, s.vat_or_tin,
               COALESCE(al.tax_no, '') AS ledger_tax_no
        FROM suppliers s
        LEFT JOIN account_ledgers al ON al.id = s.ledger_id
        WHERE s.id = ?
        """,
        (supplier_id,),
    ).fetchone()
    if not row:
        return False
    party_gstin = ""
    for cand in (row["gstin"], row["sales_tax_no"], row["vat_tin"], row["vat_or_tin"], row["ledger_tax_no"]):
        if extract_gstin_state_code(cand):
            party_gstin = str(cand).strip()
            break
    return is_inter_state(
        party_state=row["state"] or "",
        party_gstin=party_gstin,
        shop_state=shop_state,
        shop_gstin=shop_gstin,
    )


def _is_customer_inter_state_cur(
    cur: sqlite3.Cursor,
    customer_id: int | None,
    shop_state: str,
    shop_gstin: str,
) -> bool:
    if not customer_id:
        return False
    row = cur.execute(
        """
        SELECT c.state, c.gstin, c.customer_name,
               COALESCE(al.tax_no, '') AS ledger_tax_no
        FROM customers c
        LEFT JOIN account_ledgers al ON al.id = c.ledger_id
        WHERE c.id = ?
        """,
        (customer_id,),
    ).fetchone()
    if not row:
        return False
    party_gstin = ""
    for cand in (row["gstin"], row["ledger_tax_no"]):
        if extract_gstin_state_code(cand):
            party_gstin = str(cand).strip()
            break
    return is_inter_state(
        party_state=row["state"] or "",
        party_gstin=party_gstin,
        shop_state=shop_state,
        shop_gstin=shop_gstin,
    )


def _post_voucher_accounting_cur(
    cur: sqlite3.Cursor,
    *,
    source_table: str,
    vh_rows: list[list],
    reference_id: int,
    voucher_no: str,
    tx_date: str,
    tx_time: str,
    ledger_map: dict[int, int],
    posting_fallback_fn: Callable[[], list[int]] | None,
    warnings: list[dict],
) -> int:
    """Insert balanced legacy `*vhdetail` rows, or fall back to PostingEngine."""
    ref_type, v_type = ACCOUNTING_SOURCES[source_table]
    if vh_rows:
        dr = sum(_number(r[6]) for r in vh_rows if _text(r[4]).upper() == "DR")
        cr = sum(_number(r[6]) for r in vh_rows if _text(r[4]).upper() != "DR")
        resolved = []
        all_mapped = True
        for r in vh_rows:
            new_lid = ledger_map.get(int(r[5]))
            if new_lid is None:
                all_mapped = False
                break
            resolved.append((r, new_lid))
        if all_mapped and abs(dr - cr) <= 0.01:
            inserted = 0
            for r, new_lid in resolved:
                amt = _number(r[6])
                is_dr = _text(r[4]).upper() == "DR"
                cur.execute(
                    """INSERT INTO ledger_transactions (
                           ledger_id, transaction_date, transaction_time,
                           voucher_type, voucher_no, reference_type,
                           reference_id, description, debit, credit
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_lid, _date(r[2]) or tx_date, tx_time, v_type, voucher_no,
                        ref_type, reference_id, _text(r[7]),
                        amt if is_dr else 0.0, 0.0 if is_dr else amt,
                    ),
                )
                inserted += 1
            return inserted
        warnings.append({
            "kind": "vhdetail_fallback",
            "message": f"{source_table} VhID {vh_rows[0][3]} unbalanced or unmapped; used PostingEngine.",
        })

    if posting_fallback_fn is not None:
        return len(posting_fallback_fn())
    return 0


def _tender_mode_from_ledger(leg_cashbank_id: Any, ledger_map: dict[int, int], role_ledger: dict[str, int]) -> str:
    if leg_cashbank_id is None:
        return "Cash"
    new_id = ledger_map.get(int(leg_cashbank_id))
    if new_id is not None and new_id == role_ledger.get(account_roles.ROLE_BANK):
        return "Bank"
    return "Cash"


# ── Public Apply API ─────────────────────────────────────────────────────────

def apply_incremental_sql(
    sql_path: str | os.PathLike[str],
    *,
    db_path: str | os.PathLike[str] | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
    progress_cb: ProgressCallback | None = None,
    trigger_mobile_sync: bool = True,
    _inject_error_stage: str | None = None,
) -> dict[str, Any]:
    """Apply incremental data from ``sql_path`` after creating a validated backup.

    Runs inside ONE SQLite transaction (``BEGIN IMMEDIATE`` -> ``COMMIT``;
    full ``ROLLBACK`` on any exception).
    """
    started = time.time()
    resolved_db = _resolve_db_path(db_path)

    dump, tables, table_cols = _parse_dump(sql_path, progress_cb=progress_cb)

    _emit_progress(progress_cb, 48, "Creating validated pre-import backup...")
    if _inject_error_stage == "backup":
        raise IncrementalImportError("Injected failure at stage: backup")
    backup_info = _create_validated_backup(resolved_db, backup_dir)

    from database.accounting_posting import posting_engine

    conn = sqlite3.connect(resolved_db, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        _emit_progress(progress_cb, 55, "Loading PMS state and Trial Balance baseline...")
        tb_before = _compute_trial_balance_cur(cur)
        role_ledger = _ensure_infra_cur(cur)
        snap = _load_db_snapshot(cur)
        _ensure_financial_years_cur(cur, tables)
        master_plan = _build_master_plan(tables, snap)
        delta = _classify_delta(tables, table_cols, snap, master_plan)
        warnings: list[dict] = list(delta["warnings"])

        if _inject_error_stage == "masters":
            raise IncrementalImportError("Injected failure at stage: masters")
        _emit_progress(progress_cb, 62, "Applying new & matched masters...")
        maps, new_masters_count = _apply_masters_cur(cur, tables, master_plan, snap)

        # Pre-index column names for optional GST extraction
        pur_item_cols = _col_index_map(table_cols, "invoiceitemdetail")
        sale_hdr_cols = _col_index_map(table_cols, "salesvhheader")
        sale_item_cols = _col_index_map(table_cols, "salesitemdetail")
        cn_item_cols = _col_index_map(table_cols, "creditnoteitemdetail")
        dn_item_cols = _col_index_map(table_cols, "debitnoteitemdetail")

        # Chronological events for purchases, stock adjustments, sales, CN, DN
        events: list[tuple[str, int, int, str, dict]] = []
        for p in delta["delta_purchases"]:
            events.append((p["date"], 0, p["legacy_id"], "purchase", p))
        for a in delta["delta_adjustments"]:
            events.append((a["date"], 1, a["legacy_id"], "adj", a))
        for s in delta["delta_sales"]:
            events.append((s["date"], 2, s["legacy_id"], "sale", s))
        for c in delta["delta_cns"]:
            events.append((c["date"], 3, c["legacy_id"], "cn", c))
        for d in delta["delta_dns"]:
            events.append((d["date"], 4, d["legacy_id"], "dn", d))
        events.sort(key=lambda x: (x[0], x[1], x[2]))

        imported_counts = {
            "sales_bills": 0,
            "sales_lines": 0,
            "walkin_bills_no_number": 0,
            "sales_total_amount": 0.0,
            "purchase_bills": 0,
            "purchase_lines": 0,
            "purchase_total_amount": 0.0,
            "credit_notes": 0,
            "credit_note_lines": 0,
            "credit_notes_total_amount": 0.0,
            "debit_notes": 0,
            "debit_note_lines": 0,
            "debit_notes_total_amount": 0.0,
            "stock_adjustments": 0,
            "receipts": 0,
            "receipts_total_amount": 0.0,
            "payments": 0,
            "payments_total_amount": 0.0,
            "journals": 0,
            "journal_lines": 0,
            "new_masters": new_masters_count,
            "new_batches": 0,
            "ledger_entries": 0,
        }
        applied_missing_batches: list[dict] = []
        injected_stages_hit: set[str] = set()
        imported_sale_nums: list[int] = []
        imported_sale_dates: list[str] = []

        def _check_inject(stage_name: str) -> None:
            if _inject_error_stage == stage_name and stage_name not in injected_stages_hit:
                injected_stages_hit.add(stage_name)
                raise IncrementalImportError(f"Injected failure at stage: {stage_name}")

        def _get_or_create_batch(
            item_id: int,
            batch_no: str,
            *,
            expiry: str = "",
            pack_size: str = "",
            mrp: float = 0.0,
            purchase_rate: float = 0.0,
            net_rate: float = 0.0,
            add_qty: float = 0.0,
        ) -> int:
            row = cur.execute(
                "SELECT id, stock_qty FROM stock_batches WHERE item_id = ? AND batch_no = ?",
                (item_id, batch_no),
            ).fetchone()
            if row:
                if add_qty != 0.0:
                    new_qty = round(max(0.0, float(row["stock_qty"] or 0.0) + add_qty), 4)
                    cur.execute("UPDATE stock_batches SET stock_qty = ? WHERE id = ?", (new_qty, row["id"]))
                return int(row["id"])
            cur.execute(
                """INSERT INTO stock_batches (
                       item_id, batch_no, expiry, pack_size, mrp,
                       purchase_rate, net_rate, stock_qty
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, round(max(0.0, add_qty), 4)),
            )
            imported_counts["new_batches"] += 1
            return cur.lastrowid

        _emit_progress(progress_cb, 70, "Applying chronological purchases, adjustments, sales, and returns...")
        total_events = max(1, len(events))
        for idx, (ev_date, _, leg_id, kind, obj) in enumerate(events):
            if idx % 50 == 0:
                _emit_progress(progress_cb, 70 + int(18 * idx / total_events), f"Applying {kind} ({idx}/{total_events})...")

            if kind == "purchase":
                _check_inject("purchases")
                r = obj["row"]
                vno = obj["voucher_no"]
                sup_id = maps["supplier_by_ledger"][int(r[8])]
                inter_state = _is_supplier_inter_state_cur(cur, sup_id, snap["shop_state"], snap["shop_gstin"])
                lines = obj["lines"]

                prepared_lines: list[dict] = []
                hdr_taxable = 0.0
                hdr_cgst = 0.0
                hdr_sgst = 0.0
                hdr_igst = 0.0
                hdr_gst = 0.0
                any_line_gst = False

                for ln in lines:
                    item_id = maps["item"][int(ln[2])]
                    bno = _text(ln[3])
                    exp = _date(ln[5])
                    psize = _pack(ln[4])
                    pay_q = _number(ln[6])
                    free_q = _number(ln[7])
                    amt = _number(ln[15])
                    gst_info = _extract_optional_gst_fields(ln, pur_item_cols, is_purchase=True)
                    if gst_info["has_gst"]:
                        any_line_gst = True
                        l_taxable = gst_info["taxable_amount"] if gst_info["taxable_amount"] is not None else round(amt, 2)
                        if gst_info["cgst_amount"] is not None or gst_info["sgst_amount"] is not None or gst_info["igst_amount"] is not None:
                            l_cgst = gst_info["cgst_amount"] or 0.0
                            l_sgst = gst_info["sgst_amount"] or 0.0
                            l_igst = gst_info["igst_amount"] or 0.0
                        else:
                            l_cgst, l_sgst, l_igst = _split_purchase_gst(gst_info["gst_amount"] or 0.0, inter_state)
                        hdr_taxable += l_taxable
                        hdr_cgst += l_cgst
                        hdr_sgst += l_sgst
                        hdr_igst += l_igst
                        hdr_gst += (gst_info["gst_amount"] or 0.0)
                    else:
                        l_taxable = None
                        l_cgst = l_sgst = l_igst = None

                    prepared_lines.append({
                        "row": ln, "item_id": item_id, "bno": bno, "exp": exp, "psize": psize,
                        "pay_q": pay_q, "free_q": free_q,
                        "taxable": l_taxable, "cgst": l_cgst, "sgst": l_sgst, "igst": l_igst,
                    })

                rem_text = _text(r[6])
                remarks = f"Legacy invoicevhheader ID {leg_id}" + (f"; {rem_text}" if rem_text else "")
                hdr_gst_stored = round(hdr_gst, 2) if any_line_gst else _number(r[19])
                cur.execute(
                    """INSERT INTO purchase_invoices (
                           voucher_no, voucher_date, voucher_time, purchase_type,
                           supplier_id, invoice_no, invoice_date, invoice_net_amount,
                           bill_discount, due_date, total_amount,
                           taxable_amount, cgst_amount, sgst_amount, igst_amount,
                           gst_amount, debit_note_amount, other_amount, paid_amount,
                           round_off, net_amount, remarks
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        vno, ev_date, _text(r[5]), _text(r[2]) or "Credit",
                        sup_id, _text(r[9]), _date(r[10]), _number(r[12]),
                        _number(r[15]), _date(r[11]), _number(r[12]),
                        round(hdr_taxable, 2) if any_line_gst else None,
                        round(hdr_cgst, 2) if any_line_gst else None,
                        round(hdr_sgst, 2) if any_line_gst else None,
                        round(hdr_igst, 2) if any_line_gst else None,
                        hdr_gst_stored, _number(r[17]), _number(r[18]),
                        _number(r[20]), _number(r[16]), _number(r[7]), remarks,
                    ),
                )
                new_pur_id = cur.lastrowid
                cur.execute(
                    "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('purchase', ?, ?)",
                    (str(leg_id), new_pur_id),
                )

                for pl in prepared_lines:
                    ln = pl["row"]
                    loose_qty = (pl["pay_q"] + pl["free_q"]) * pack_factor(pl["psize"])
                    _get_or_create_batch(
                        pl["item_id"], pl["bno"], expiry=pl["exp"], pack_size=pl["psize"],
                        mrp=_number(ln[11]), purchase_rate=_number(ln[18]), net_rate=_number(ln[19]),
                        add_qty=loose_qty,
                    )
                    cur.execute(
                        """INSERT INTO purchase_invoice_items (
                               purchase_invoice_id, item_id, pack_size, pay_qty,
                               free_qty, batch_no, expiry, rate, mrp, discount,
                               gst_percent, taxable_amount, cgst_amount, sgst_amount,
                               igst_amount, gst_amount, amount, purchase_rate, net_rate, pp
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                        (
                            new_pur_id, pl["item_id"], pl["psize"], pl["pay_q"],
                            pl["free_q"], pl["bno"], pl["exp"], _number(ln[10]),
                            _number(ln[11]), _number(ln[14]), _number(ln[16]),
                            pl["taxable"], pl["cgst"], pl["sgst"], pl["igst"],
                            _number(ln[17]), _number(ln[15]), _number(ln[18]), _number(ln[19]),
                        ),
                    )
                    imported_counts["purchase_lines"] += 1

                _check_inject("accounting")
                imported_counts["ledger_entries"] += _post_voucher_accounting_cur(
                    cur, source_table="invoicevhdetail", vh_rows=obj["vhdetails"],
                    reference_id=new_pur_id, voucher_no=vno, tx_date=ev_date, tx_time=_text(r[5]),
                    ledger_map=maps["ledger"],
                    posting_fallback_fn=(lambda pid=new_pur_id: posting_engine.post_purchase_invoice(pid, cur=cur)) if _number(r[7]) > 0 else None,
                    warnings=warnings,
                )
                imported_counts["purchase_bills"] += 1
                imported_counts["purchase_total_amount"] += _number(r[7])

            elif kind == "adj":
                _check_inject("stock_adjustments")
                r = obj["row"]
                item_id = maps["item"][int(r[3])]
                bno = _text(r[4])
                exp = _date(r[5])
                adj_qty = _number(r[6])
                existing_b = cur.execute(
                    "SELECT id, stock_qty FROM stock_batches WHERE item_id = ? AND batch_no = ?",
                    (item_id, bno),
                ).fetchone()
                prev_qty = float(existing_b["stock_qty"] or 0.0) if existing_b else 0.0
                res_qty = round(max(0.0, prev_qty + adj_qty), 4)
                batch_id = _get_or_create_batch(
                    item_id, bno, expiry=exp, pack_size=_pack(r[9]),
                    mrp=_number(r[7]), purchase_rate=_number(r[8]), net_rate=_number(r[12]),
                    add_qty=adj_qty,
                )
                cur.execute(
                    """INSERT INTO stock_adjustments (
                           adjustment_date, adjustment_time, item_id, stock_batch_id,
                           batch_no, expiry, pack_size, previous_qty, adjusted_qty,
                           resulting_qty, mrp, rate, tax_percent, net_rate,
                           reason, user_name
                       ) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'incremental_sql_import')""",
                    (
                        ev_date, item_id, batch_id, bno, exp, _pack(r[9]),
                        prev_qty, adj_qty, res_qty, _number(r[7]), _number(r[8]),
                        _number(r[10]), _number(r[12]), f"Legacy stockadjusted ID {leg_id}",
                    ),
                )
                sa_id = cur.lastrowid
                cur.execute(
                    "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('stock_adjustment', ?, ?)",
                    (str(leg_id), sa_id),
                )
                imported_counts["stock_adjustments"] += 1

            elif kind == "sale":
                _check_inject("sales")
                r = obj["row"]
                bno = obj["bill_no"]
                acct_voucher_no = bno or obj.get("voucher_ref") or f"SALE-{leg_id}"
                cust_leg = int(r[9]) if r[9] is not None else 7
                cust_id = maps["customer_by_ledger"].get(cust_leg) or maps["customer_by_ledger"].get(7)
                doc_id = maps["doctor"].get(r[13]) if r[13] is not None else None
                bill_raw = r[8]
                bill_str = str(bill_raw).strip() if bill_raw not in (None, "") else "(missing)"
                prov = f"Legacy salesvhheader ID {leg_id}; Vh {_text(r[2])} {r[3]}; BillNo {bill_str}"
                narr = _text(r[6])
                remarks = prov + (f"; {narr}" if narr else "")
                inter_state = _is_customer_inter_state_cur(cur, cust_id, snap["shop_state"], snap["shop_gstin"])
                lines = obj["lines"]

                # Extract optional GST only if present in dump
                hdr_gst_info = _extract_optional_gst_fields(r, sale_hdr_cols, is_purchase=False)
                line_gst_infos = [_extract_optional_gst_fields(ln, sale_item_cols, is_purchase=False) for ln in lines]
                any_sale_gst = hdr_gst_info["has_gst"] or any(g["has_gst"] for g in line_gst_infos)

                hdr_taxable = hdr_cgst = hdr_sgst = hdr_igst = hdr_total_gst = None
                if any_sale_gst:
                    sum_t = sum_c = sum_s = sum_i = 0.0
                    for ln, gi in zip(lines, line_gst_infos):
                        if gi["has_gst"]:
                            amt = _number(ln[13])
                            if gi["cgst_amount"] is not None or gi["sgst_amount"] is not None or gi["igst_amount"] is not None:
                                lc = gi["cgst_amount"] or 0.0
                                ls = gi["sgst_amount"] or 0.0
                                li = gi["igst_amount"] or 0.0
                                lt = gi["taxable_amount"] if gi["taxable_amount"] is not None else round(amt - (lc + ls + li), 2)
                            else:
                                g_amt = gi["gst_amount"] or 0.0
                                lc, ls, li = _split_purchase_gst(g_amt, inter_state)
                                lt = gi["taxable_amount"] if gi["taxable_amount"] is not None else round(amt - g_amt, 2)
                            gi["_resolved"] = (gi["gst_percent"], lt, lc, ls, li)
                            sum_t += lt
                            sum_c += lc
                            sum_s += ls
                            sum_i += li
                    hdr_taxable = hdr_gst_info["taxable_amount"] if hdr_gst_info["taxable_amount"] is not None else round(sum_t, 2)
                    hdr_cgst = hdr_gst_info["cgst_amount"] if hdr_gst_info["cgst_amount"] is not None else round(sum_c, 2)
                    hdr_sgst = hdr_gst_info["sgst_amount"] if hdr_gst_info["sgst_amount"] is not None else round(sum_s, 2)
                    hdr_igst = hdr_gst_info["igst_amount"] if hdr_gst_info["igst_amount"] is not None else round(sum_i, 2)
                    hdr_total_gst = round((hdr_cgst or 0.0) + (hdr_sgst or 0.0) + (hdr_igst or 0.0), 2)

                cur.execute(
                    """INSERT INTO sales_invoices (
                           bill_no, sale_date, sale_time, sale_type, customer_id,
                           patient_name, doctor_id, discount, paid_amount,
                           total_amount, round_off, cn_amount, dr_amount,
                           taxable_amount, cgst_amount, sgst_amount, igst_amount,
                           total_gst_amount, net_amount, remarks
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        bno, ev_date, _text(r[5]), _text(r[2]) or "Cash", cust_id,
                        _text(r[10]) or "WALKIN", doc_id, _number(r[16]), _number(r[21]),
                        _number(r[14]), _number(r[18]), _number(r[20]), _number(r[19]),
                        hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_total_gst,
                        _number(r[7]), remarks,
                    ),
                )
                new_sale_id = cur.lastrowid
                cur.execute(
                    "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('sale', ?, ?)",
                    (str(leg_id), new_sale_id),
                )
                if obj["bill_num"] is not None:
                    imported_sale_nums.append(obj["bill_num"])
                if ev_date:
                    imported_sale_dates.append(ev_date)

                try:
                    ref_dt = datetime.strptime(ev_date, "%Y-%m-%d").date() if ev_date else date.today()
                except ValueError:
                    ref_dt = date.today()

                for ln, gi in zip(lines, line_gst_infos):
                    item_id = maps["item"][int(ln[2])]
                    req_batch = _text(ln[4])
                    need = _number(ln[7])

                    # FEFO deduction: prefer exact batch if positive, then earliest unexpired active batches
                    all_item_batches = cur.execute(
                        "SELECT id, batch_no, expiry, stock_qty FROM stock_batches WHERE item_id = ?",
                        (item_id,),
                    ).fetchall()
                    exact_row = next((b for b in all_item_batches if b["batch_no"].strip() == req_batch), None)
                    exact_avail = float(exact_row["stock_qty"] or 0.0) if exact_row else 0.0
                    item_total = sum(float(b["stock_qty"] or 0.0) for b in all_item_batches if float(b["stock_qty"] or 0.0) > 0.0001)

                    rem = need
                    deducted: list[tuple[int, str, float]] = []
                    if exact_row and exact_avail > 0.0001:
                        take = min(exact_avail, rem)
                        cur.execute(
                            "UPDATE stock_batches SET stock_qty = ROUND(stock_qty - ?, 4) WHERE id = ?",
                            (take, exact_row["id"]),
                        )
                        deducted.append((int(exact_row["id"]), exact_row["batch_no"], take))
                        rem = round(rem - take, 4)

                    if rem > 0.0001:
                        other_pos = [
                            dict(b) for b in all_item_batches
                            if (not exact_row or b["id"] != exact_row["id"]) and float(b["stock_qty"] or 0.0) > 0.0001
                        ]

                        def _bkey(b: dict) -> tuple:
                            exp_d = StockDAO.parse_expiry_date(b.get("expiry"))
                            if exp_d is not None and exp_d >= ref_dt:
                                return (0, exp_d, b["batch_no"].upper(), b["id"])
                            if exp_d is not None:
                                return (1, exp_d, b["batch_no"].upper(), b["id"])
                            return (2, date.max, b["batch_no"].upper(), b["id"])

                        other_pos.sort(key=_bkey)
                        for b in other_pos:
                            avail = float(b["stock_qty"] or 0.0)
                            take = min(avail, rem)
                            cur.execute(
                                "UPDATE stock_batches SET stock_qty = ROUND(stock_qty - ?, 4) WHERE id = ?",
                                (take, b["id"]),
                            )
                            deducted.append((int(b["id"]), b["batch_no"], take))
                            rem = round(rem - take, 4)
                            if rem <= 0.0001:
                                break

                        fefo_covered = rem <= 0.0001
                        it_name_row = cur.execute("SELECT item_name FROM items WHERE id = ?", (item_id,)).fetchone()
                        applied_missing_batches.append({
                            "sale_legacy_id": leg_id,
                            "bill_no": bno,
                            "sale_date": ev_date,
                            "item_id": item_id,
                            "legacy_item_id": int(ln[2]),
                            "item_name": it_name_row["item_name"] if it_name_row else "",
                            "requested_batch": req_batch,
                            "requested_qty": round(need, 4),
                            "exact_batch_available": round(exact_avail, 4),
                            "item_total_available": round(item_total, 4),
                            "shortage_qty": round(max(0.0, rem), 4),
                            "fefo_covered": fefo_covered,
                            "status": "fefo_fallback" if fefo_covered else "insufficient_stock",
                            "batches_used": [{"batch_no": dbn, "qty": dtake} for _, dbn, dtake in deducted],
                        })

                    if deducted:
                        fk_batch_id = deducted[0][0]
                    elif exact_row:
                        fk_batch_id = int(exact_row["id"])
                    else:
                        # History-only 0-stock batch anchor; NEVER invent positive stock
                        fk_batch_id = _get_or_create_batch(
                            item_id, req_batch, expiry=_date(ln[5]), pack_size=_pack(ln[3]),
                            mrp=_number(ln[6]), purchase_rate=_number(ln[8]), add_qty=0.0,
                        )

                    res_gst = gi.get("_resolved") if gi.get("has_gst") else None
                    cur.execute(
                        """INSERT INTO sales_invoice_items (
                               sales_invoice_id, item_id, stock_batch_id, pack_size,
                               location, batch_no, expiry, mrp, sale_qty,
                               discount_amount, gst_percent, taxable_amount,
                               cgst_amount, sgst_amount, igst_amount, amount
                           ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            new_sale_id, item_id, fk_batch_id, _pack(ln[3]),
                            req_batch, _date(ln[5]), _number(ln[6]), need,
                            _number(ln[12]),
                            res_gst[0] if res_gst else None,
                            res_gst[1] if res_gst else None,
                            res_gst[2] if res_gst else None,
                            res_gst[3] if res_gst else None,
                            res_gst[4] if res_gst else None,
                            _number(ln[13]),
                        ),
                    )
                    imported_counts["sales_lines"] += 1

                _check_inject("accounting")
                imported_counts["ledger_entries"] += _post_voucher_accounting_cur(
                    cur, source_table="salesvhdetail", vh_rows=obj["vhdetails"],
                    reference_id=new_sale_id, voucher_no=acct_voucher_no, tx_date=ev_date, tx_time=_text(r[5]),
                    ledger_map=maps["ledger"],
                    posting_fallback_fn=(lambda sid=new_sale_id: posting_engine.post_counter_sale(sid, cur=cur)) if _number(r[7]) > 0 else None,
                    warnings=warnings,
                )
                imported_counts["sales_bills"] += 1
                if obj.get("is_walkin"):
                    imported_counts["walkin_bills_no_number"] += 1
                imported_counts["sales_total_amount"] += _number(r[7])

            elif kind == "cn":
                _check_inject("credit_notes")
                r = obj["row"]
                vno = obj["voucher_no"]
                cust_id = maps["customer_by_ledger"][int(r[8])]
                added_to_ledger = _text(r[14]).upper() == "Y"
                rem_txt = _text(r[6])
                remarks = f"Legacy creditnotevhheader ID {leg_id}" + (f"; {rem_txt}" if rem_txt else "")
                cur.execute(
                    """INSERT INTO credit_notes (
                           voucher_no, voucher_date, voucher_time, cn_date, cn_type,
                           customer_id, total_amount, ledger_amount, remarks,
                           added_to_ledger, discount_pct, less_amount
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        vno, ev_date, _text(r[5]), _date(r[12]) or ev_date,
                        _text(r[13]) or "Customer", cust_id, _number(r[7]),
                        _number(r[7]) if added_to_ledger else 0.0, remarks,
                        "Y" if added_to_ledger else "N", _number(r[10]), _number(r[11]),
                    ),
                )
                new_cn_id = cur.lastrowid
                cur.execute(
                    "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('credit_note', ?, ?)",
                    (str(leg_id), new_cn_id),
                )
                for ln in obj["lines"]:
                    item_id = maps["item"][int(ln[4])]
                    bno = _text(ln[5])
                    ret_qty = _number(ln[8])
                    batch_id = _get_or_create_batch(
                        item_id, bno, expiry=_date(ln[7]), pack_size=_pack(ln[6]),
                        mrp=_number(ln[11]), purchase_rate=_number(ln[12]), net_rate=_number(ln[14]),
                        add_qty=ret_qty,
                    )
                    gi = _extract_optional_gst_fields(ln, cn_item_cols, is_purchase=False)
                    cur.execute(
                        """INSERT INTO credit_note_items (
                               credit_note_id, item_id, stock_batch_id, batch_no,
                               expiry, pack_size, rate, mrp, return_qty,
                               less_amount, gst_percent, taxable_amount,
                               cgst_amount, sgst_amount, igst_amount,
                               amount, return_reason, price_factor
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0)""",
                        (
                            new_cn_id, item_id, batch_id, bno, _date(ln[7]),
                            _pack(ln[6]), _number(ln[12]), _number(ln[11]), ret_qty,
                            _number(ln[17]),
                            gi["gst_percent"] if gi["has_gst"] else None,
                            gi["taxable_amount"] if gi["has_gst"] else None,
                            gi["cgst_amount"] if gi["has_gst"] else None,
                            gi["sgst_amount"] if gi["has_gst"] else None,
                            gi["igst_amount"] if gi["has_gst"] else None,
                            _number(ln[18]), _text(ln[3]),
                        ),
                    )
                    imported_counts["credit_note_lines"] += 1

                if obj["vhdetails"] or (added_to_ledger and _number(r[7]) > 0):
                    imported_counts["ledger_entries"] += _post_voucher_accounting_cur(
                        cur, source_table="creditnotevhdetail", vh_rows=obj["vhdetails"],
                        reference_id=new_cn_id, voucher_no=vno, tx_date=ev_date, tx_time=_text(r[5]),
                        ledger_map=maps["ledger"],
                        posting_fallback_fn=(lambda cid=new_cn_id: posting_engine.post_credit_note(cid, cur=cur)) if added_to_ledger and _number(r[7]) > 0 else None,
                        warnings=warnings,
                    )
                imported_counts["credit_notes"] += 1
                imported_counts["credit_notes_total_amount"] += _number(r[7])

            elif kind == "dn":
                _check_inject("debit_notes")
                r = obj["row"]
                vno = obj["voucher_no"]
                sup_id = maps["supplier_by_ledger"][int(r[8])]
                added_to_ledger = _text(r[14]).upper() == "Y"
                rem_txt = _text(r[6])
                remarks = f"Legacy debitnotevhheader ID {leg_id}" + (f"; {rem_txt}" if rem_txt else "")
                cur.execute(
                    """INSERT INTO debit_notes (
                           voucher_no, voucher_date, voucher_time, dn_date, dn_type,
                           supplier_id, total_amount, ledger_amount, remarks,
                           added_to_ledger, discount_pct, less_amount
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        vno, ev_date, _text(r[5]), _date(r[12]) or ev_date,
                        _text(r[13]) or "Supplier", sup_id, _number(r[7]),
                        _number(r[7]) if added_to_ledger else 0.0, remarks,
                        "Y" if added_to_ledger else "N", _number(r[10]), _number(r[11]),
                    ),
                )
                new_dn_id = cur.lastrowid
                cur.execute(
                    "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('debit_note', ?, ?)",
                    (str(leg_id), new_dn_id),
                )
                for ln in obj["lines"]:
                    item_id = maps["item"][int(ln[4])]
                    bno = _text(ln[5])
                    ret_qty = _number(ln[8])
                    batch_id = _get_or_create_batch(
                        item_id, bno, expiry=_date(ln[7]), pack_size=_pack(ln[6]),
                        mrp=_number(ln[11]), purchase_rate=_number(ln[12]), net_rate=_number(ln[14]),
                        add_qty=-ret_qty,
                    )
                    gi = _extract_optional_gst_fields(ln, dn_item_cols, is_purchase=False)
                    cur.execute(
                        """INSERT INTO debit_note_items (
                               debit_note_id, item_id, stock_batch_id, batch_no,
                               expiry, pack_size, rate, mrp, return_qty,
                               less_amount, gst_percent, taxable_amount,
                               cgst_amount, sgst_amount, igst_amount,
                               amount, return_reason, price_factor
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0)""",
                        (
                            new_dn_id, item_id, batch_id, bno, _date(ln[7]),
                            _pack(ln[6]), _number(ln[12]), _number(ln[11]), ret_qty,
                            _number(ln[16]),
                            gi["gst_percent"] if gi["has_gst"] else None,
                            gi["taxable_amount"] if gi["has_gst"] else None,
                            gi["cgst_amount"] if gi["has_gst"] else None,
                            gi["sgst_amount"] if gi["has_gst"] else None,
                            gi["igst_amount"] if gi["has_gst"] else None,
                            _number(ln[18]), _text(ln[3]),
                        ),
                    )
                    imported_counts["debit_note_lines"] += 1

                if obj["vhdetails"] or (added_to_ledger and _number(r[7]) > 0):
                    imported_counts["ledger_entries"] += _post_voucher_accounting_cur(
                        cur, source_table="debitnotevhdetail", vh_rows=obj["vhdetails"],
                        reference_id=new_dn_id, voucher_no=vno, tx_date=ev_date, tx_time=_text(r[5]),
                        ledger_map=maps["ledger"],
                        posting_fallback_fn=(lambda did=new_dn_id: posting_engine.post_debit_note(did, cur=cur)) if added_to_ledger and _number(r[7]) > 0 else None,
                        warnings=warnings,
                    )
                imported_counts["debit_notes"] += 1
                imported_counts["debit_notes_total_amount"] += _number(r[7])

        # Receipts
        _emit_progress(progress_cb, 90, "Applying customer receipts, supplier payments, and journals...")
        for obj in delta["delta_receipts"]:
            _check_inject("receipts")
            leg_id = obj["legacy_id"]
            r = obj["row"]
            vno = obj["voucher_no"]
            cust_id = maps["customer_by_ledger"][int(r[8])]
            mode = _tender_mode_from_ledger(r[9], maps["ledger"], role_ledger)
            rem_txt = _text(r[6])
            remarks = f"Legacy receiptvhheader ID {leg_id}" + (f"; {rem_txt}" if rem_txt else "")
            cur.execute(
                """INSERT INTO customer_receipts (
                       voucher_no, receipt_date, receipt_time, customer_id,
                       receipt_mode, amount, reference_no, remarks
                   ) VALUES (?, ?, ?, ?, ?, ?, '', ?)""",
                (vno, obj["date"], _text(r[5]), cust_id, mode, _number(r[7]), remarks),
            )
            new_rec_id = cur.lastrowid
            cur.execute(
                "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('receipt', ?, ?)",
                (str(leg_id), new_rec_id),
            )
            imported_counts["ledger_entries"] += _post_voucher_accounting_cur(
                cur, source_table="receiptvhdetail", vh_rows=obj["vhdetails"],
                reference_id=new_rec_id, voucher_no=vno, tx_date=obj["date"], tx_time=_text(r[5]),
                ledger_map=maps["ledger"],
                posting_fallback_fn=(lambda rid=new_rec_id: posting_engine.post_customer_receipt(rid, cur=cur)) if _number(r[7]) > 0 else None,
                warnings=warnings,
            )
            imported_counts["receipts"] += 1
            imported_counts["receipts_total_amount"] += _number(r[7])

        # Payments
        for obj in delta["delta_payments"]:
            _check_inject("payments")
            leg_id = obj["legacy_id"]
            r = obj["row"]
            vno = obj["voucher_no"]
            sup_id = maps["supplier_by_ledger"][int(r[8])]
            mode = _tender_mode_from_ledger(r[9], maps["ledger"], role_ledger)
            rem_txt = _text(r[6])
            remarks = f"Legacy paymentvhheader ID {leg_id}" + (f"; {rem_txt}" if rem_txt else "")
            cur.execute(
                """INSERT INTO supplier_payments (
                       voucher_no, payment_date, payment_time, supplier_id,
                       payment_mode, amount, reference_no, remarks
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (vno, obj["date"], _text(r[5]), sup_id, mode, _number(r[7]), _text(r[10]), remarks),
            )
            new_pay_id = cur.lastrowid
            cur.execute(
                "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('payment', ?, ?)",
                (str(leg_id), new_pay_id),
            )
            imported_counts["ledger_entries"] += _post_voucher_accounting_cur(
                cur, source_table="paymentvhdetail", vh_rows=obj["vhdetails"],
                reference_id=new_pay_id, voucher_no=vno, tx_date=obj["date"], tx_time=_text(r[5]),
                ledger_map=maps["ledger"],
                posting_fallback_fn=(lambda pid=new_pay_id: posting_engine.post_supplier_payment(pid, cur=cur)) if _number(r[7]) > 0 else None,
                warnings=warnings,
            )
            imported_counts["payments"] += 1
            imported_counts["payments_total_amount"] += _number(r[7])

        # Journals
        for obj in delta["delta_journals"]:
            _check_inject("journals")
            leg_id = obj["legacy_id"]
            r = obj["row"]
            vno = obj["voucher_no"]
            narr = _text(r[6])
            cur.execute(
                "INSERT INTO journal_entries (voucher_no, entry_date, entry_time, narration) VALUES (?, ?, ?, ?)",
                (vno, obj["date"], _text(r[5]), narr),
            )
            new_je_id = cur.lastrowid
            cur.execute(
                "INSERT OR REPLACE INTO legacy_id_map (entity, legacy_id, new_id) VALUES ('journal', ?, ?)",
                (str(leg_id), new_je_id),
            )
            for ln in obj["lines"]:
                lid = maps["ledger"][int(ln[5])]
                amt = _number(ln[6])
                is_dr = _text(ln[4]).upper() == "DR"
                cur.execute(
                    "INSERT INTO journal_entry_items (journal_entry_id, ledger_id, description, debit, credit) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (new_je_id, lid, _text(ln[7]), amt if is_dr else 0.0, 0.0 if is_dr else amt),
                )
                imported_counts["journal_lines"] += 1
            posted_je = posting_engine.post_journal_entry(new_je_id, cur=cur)
            imported_counts["ledger_entries"] += len(posted_je)
            imported_counts["journals"] += 1

        _check_inject("before_commit")

        # Verify Trial Balance invariance & SQLite integrity before COMMIT
        _emit_progress(progress_cb, 95, "Verifying Trial Balance and database integrity...")
        tb_after = _compute_trial_balance_cur(cur)
        tb_diff_delta = round(
            tb_after["totals"]["difference"] - tb_before["totals"]["difference"],
            2,
        )
        if abs(tb_diff_delta) > 0.01:
            raise IncrementalImportError(
                f"Trial Balance difference changed by {tb_diff_delta:+.2f} "
                f"(before={tb_before['totals']['difference']:.2f}, "
                f"after={tb_after['totals']['difference']:.2f}). Rolling back."
            )

        integrity = cur.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise IncrementalImportError(
                f"Database failed PRAGMA integrity_check before commit: {integrity}"
            )

        # Compute highest numeric bill_no in active FY (or latest non-empty) + next_bill_no
        from database import financial_year as _fy
        active_fy = _fy.resolve_fy_name(cur)
        prefix = f"{active_fy}-" if active_fy else ""
        best_num = -1
        last_bill_no = ""
        if prefix:
            for brow in cur.execute(
                "SELECT bill_no FROM sales_invoices WHERE bill_no LIKE ?",
                (f"{prefix}%",),
            ).fetchall():
                bval = str(brow[0] or "").strip()
                suffix = bval[len(prefix):]
                if "#" in suffix:
                    suffix = suffix.split("#", 1)[0].strip()
                if suffix.isdigit():
                    num = int(suffix)
                    if num > best_num:
                        best_num = num
                        last_bill_no = bval
        if not last_bill_no:
            last_bill_row = cur.execute(
                "SELECT bill_no FROM sales_invoices WHERE TRIM(COALESCE(bill_no, '')) != '' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_bill_no = last_bill_row["bill_no"] if last_bill_row else ""
        next_bill_no = SalesDAO.generate_next_bill_no(cur=cur)

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if trigger_mobile_sync:
        threading.Thread(
            target=notify_data_changed,
            args=("incremental_sql_import",),
            daemon=True,
        ).start()

    imported_counts["sales_total_amount"] = round(imported_counts["sales_total_amount"], 2)
    imported_counts["purchase_total_amount"] = round(imported_counts["purchase_total_amount"], 2)
    imported_counts["credit_notes_total_amount"] = round(imported_counts["credit_notes_total_amount"], 2)
    imported_counts["debit_notes_total_amount"] = round(imported_counts["debit_notes_total_amount"], 2)
    imported_counts["receipts_total_amount"] = round(imported_counts["receipts_total_amount"], 2)
    imported_counts["payments_total_amount"] = round(imported_counts["payments_total_amount"], 2)
    imported_counts["sales_bill_range"] = (
        f"{min(imported_sale_nums)} .. {max(imported_sale_nums)}" if imported_sale_nums else ""
    )
    imported_counts["sales_date_range"] = (
        f"{min(imported_sale_dates)} .. {max(imported_sale_dates)}" if imported_sale_dates else ""
    )

    skipped_out = dict(delta["skipped_duplicates"])
    skipped_out["ambiguous_transactions"] = len(delta["ambiguous_txns"])

    ambiguous_out = {
        "customers": master_plan["master_matching"]["ambiguous_customers"],
        "suppliers": master_plan["master_matching"]["ambiguous_suppliers"],
        "items": master_plan["master_matching"]["ambiguous_items"],
        "ledgers": master_plan["master_matching"]["ambiguous_ledgers"],
        "other": master_plan["master_matching"]["ambiguous_other"],
        "skipped_transactions": delta["ambiguous_txns"],
    }

    _emit_progress(progress_cb, 100, "Incremental import completed successfully.")
    return {
        "backup": backup_info,
        "imported": imported_counts,
        "skipped": skipped_out,
        "missing_batches": applied_missing_batches,
        "ambiguous_matches": ambiguous_out,
        "trial_balance_before": tb_before,
        "trial_balance_after": tb_after,
        "tb_diff_delta": tb_diff_delta,
        "last_bill_no": last_bill_no,
        "next_bill_no": next_bill_no,
        "integrity_check": integrity,
        "elapsed_seconds": round(time.time() - started, 3),
        "warnings": warnings,
    }


# ── Cleanup Helper for Incrementally Imported Walk-In Bill Numbers ───────────

_WALKIN_FIX_WHERE = """
    UPPER(TRIM(COALESCE(patient_name, ''))) IN ('WALKIN', 'WALK-IN', 'WALK IN')
    AND TRIM(COALESCE(bill_no, '')) != ''
    AND bill_no LIKE '%-%-S%'
    AND remarks LIKE 'Legacy salesvhheader ID %; Vh %; BillNo 0%'
"""


def _collect_wrong_walkin_rows_cur(
    cur: sqlite3.Cursor,
) -> list[dict[str, Any]]:
    """Return incrementally imported walk-in bills that wrongly received a bill_no."""
    rows = cur.execute(
        f"""
        SELECT id, bill_no, sale_date, sale_time, patient_name, net_amount, remarks
        FROM sales_invoices
        WHERE {_WALKIN_FIX_WHERE}
        ORDER BY id
        """
    ).fetchall()

    existing_lmap: dict[int, str] = {}
    if _table_exists(cur, "legacy_id_map"):
        for mr in cur.execute(
            "SELECT new_id, legacy_id FROM legacy_id_map WHERE entity = 'sale'"
        ).fetchall():
            existing_lmap[int(mr["new_id"])] = str(mr["legacy_id"])

    affected: list[dict[str, Any]] = []
    for r in rows:
        bno = str(r["bill_no"] or "").strip()
        if not re.search(r"-S\d+$", bno):
            continue
        rem = str(r["remarks"] or "")
        leg_id: int | None = None
        for m in _REMARK_ID_RE.finditer(rem):
            if m.group(1).lower() in ("salesvhheader", "sale"):
                leg_id = int(m.group(2))
                break
        affected.append({
            "id": int(r["id"]),
            "legacy_id": leg_id,
            "old_bill_no": bno,
            "new_bill_no": "",
            "sale_date": str(r["sale_date"] or ""),
            "sale_time": str(r["sale_time"] or ""),
            "patient_name": str(r["patient_name"] or ""),
            "net_amount": float(r["net_amount"] or 0.0),
            "remarks": rem,
            "in_legacy_id_map": int(r["id"]) in existing_lmap,
        })
    return affected


def fix_imported_walkin_bill_numbers(
    *,
    db_path: str | os.PathLike[str] | None = None,
    backup_dir: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
    trigger_mobile_sync: bool = True,
) -> dict[str, Any]:
    """Clear erroneously assigned bill numbers on incrementally imported walk-in bills.

    Targets exclusively incrementally imported walk-in bills (``BillNo 0`` in
    ``remarks`` with ``; Vh ...;``, ``WALKIN`` patient name, and synthetic
    ``*-S<legacy_id>`` ``bill_no``), leaving named bills, ledger transactions,
    stock batches, amounts, dates, and earlier pre-cutoff legacy rows untouched.
    """
    resolved_db = _resolve_db_path(db_path)

    if dry_run:
        ro_conn = _open_readonly_conn(resolved_db)
        try:
            cur = ro_conn.cursor()
            affected = _collect_wrong_walkin_rows_cur(cur)
            tb_before = _compute_trial_balance_cur(cur)
            next_bill_no = SalesDAO.generate_next_bill_no(cur=cur)
        finally:
            ro_conn.close()
        return {
            "dry_run": True,
            "db_path": resolved_db,
            "before_count": len(affected),
            "after_count": len(affected),
            "updated_count": 0,
            "affected_rows": affected,
            "tb_before": tb_before,
            "trial_balance_before": tb_before,
            "next_bill_no": next_bill_no,
        }

    backup_info = _create_validated_backup(resolved_db, backup_dir)

    conn = sqlite3.connect(resolved_db, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")

    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        tb_before = _compute_trial_balance_cur(cur)
        affected = _collect_wrong_walkin_rows_cur(cur)

        cur.execute(
            """CREATE TABLE IF NOT EXISTS legacy_id_map (
                   entity TEXT NOT NULL,
                   legacy_id TEXT NOT NULL,
                   new_id INTEGER NOT NULL,
                   PRIMARY KEY (entity, legacy_id)
               )"""
        )

        legacy_id_map_inserted = 0
        updated_count = 0
        for item in affected:
            if not item["in_legacy_id_map"] and item["legacy_id"] is not None:
                cur.execute(
                    "INSERT OR IGNORE INTO legacy_id_map (entity, legacy_id, new_id) "
                    "VALUES ('sale', ?, ?)",
                    (str(item["legacy_id"]), item["id"]),
                )
                if cur.rowcount > 0:
                    legacy_id_map_inserted += 1
                    item["in_legacy_id_map"] = True

            cur.execute(
                "UPDATE sales_invoices SET bill_no = '' WHERE id = ?",
                (item["id"],),
            )
            updated_count += cur.rowcount

        after_rows = _collect_wrong_walkin_rows_cur(cur)
        after_count = len(after_rows)
        if after_count != 0:
            raise IncrementalImportError(
                f"Expected 0 remaining wrong walk-in bill numbers after fix, found {after_count}."
            )

        tb_after = _compute_trial_balance_cur(cur)
        tb_diff_delta = round(
            tb_after["totals"]["difference"] - tb_before["totals"]["difference"],
            2,
        )
        if abs(tb_diff_delta) > 0.01:
            raise IncrementalImportError(
                f"Trial Balance difference changed by {tb_diff_delta:+.2f} during walk-in fix. Rolling back."
            )

        integrity = cur.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise IncrementalImportError(
                f"Database failed PRAGMA integrity_check after walk-in fix: {integrity}"
            )

        next_bill_no = SalesDAO.generate_next_bill_no(cur=cur)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if trigger_mobile_sync and updated_count > 0:
        threading.Thread(
            target=notify_data_changed,
            args=("fix_imported_walkin_bill_numbers",),
            daemon=True,
        ).start()

    return {
        "dry_run": False,
        "db_path": resolved_db,
        "backup": backup_info,
        "before_count": len(affected),
        "after_count": after_count,
        "updated_count": updated_count,
        "legacy_id_map_inserted": legacy_id_map_inserted,
        "affected_rows": affected,
        "tb_before": tb_before,
        "tb_after": tb_after,
        "trial_balance_before": tb_before,
        "trial_balance_after": tb_after,
        "tb_diff_delta": tb_diff_delta,
        "integrity_check": integrity,
        "next_bill_no": next_bill_no,
    }
