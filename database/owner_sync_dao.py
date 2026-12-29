"""Read-only Owner Mobile Snapshot Builder.

Builds the Phase 1 read-only operational snapshot payload for the owner mobile
app without ever mutating the SQLite database or touching billing/accounting
postings.

All database reads run over a single connection configured with
``PRAGMA query_only = ON``.  When ``db_path`` is omitted, connections are
acquired through ``database.connection.get_connection()`` so ``PHARMACY_DB``,
test-protection guards, and ``OperationGate`` work identically to the rest of
the application.
"""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from database.connection import get_connection
from database.expiry_report_dao import parse_expiry
from database.pharmacy_a6_receipt import store_profile
from database.purchase_dao import pack_factor
from database.settings_dao import (
    PLACEHOLDER_SHOP_NAME,
    evaluate_drug_licence_alerts,
    summarize_drug_licence_alerts,
)
from database.stock_dao import StockDAO

EPSILON = 0.005
MAX_PARTY_LEDGER_ROWS = 30
BILLS_LOOKBACK_DAYS = 90


def _resolve_today(today: date | datetime | str | None) -> date:
    if today is None:
        return date.today()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    return datetime.strptime(str(today).strip(), "%Y-%m-%d").date()


def _open_readonly_connection(
    db_path: str | os.PathLike[str] | None = None,
) -> sqlite3.Connection:
    """Open a read-only SQLite connection for snapshot queries."""
    if db_path is not None:
        path_str = os.fspath(db_path)
        if not os.path.isfile(path_str):
            raise FileNotFoundError(f"Database file not found: {path_str}")
        conn = sqlite3.connect(path_str)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            return conn
        except BaseException:
            conn.close()
            raise

    conn = get_connection()
    try:
        conn.execute("PRAGMA query_only = ON")
        return conn
    except BaseException:
        conn.close()
        raise


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(r["name"]) for r in rows}


def _active_financial_year_name(
    conn: sqlite3.Connection, tables: set[str]
) -> str:
    if "financial_years" not in tables:
        return ""
    row = conn.execute(
        "SELECT name FROM financial_years WHERE is_active = 1 LIMIT 1"
    ).fetchone()
    return str(row["name"] or "") if row else ""


def _read_app_settings_map(
    conn: sqlite3.Connection, tables: set[str]
) -> dict[str, str]:
    if "app_settings" not in tables:
        return {}
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    return {
        str(r["key"]): ("" if r["value"] is None else str(r["value"]))
        for r in rows
    }


def _build_shop_info(conn: sqlite3.Connection, tables: set[str]) -> dict[str, str]:
    if "app_settings" in tables:
        stored = _read_app_settings_map(conn, tables)
        name = (stored.get("shop_name") or "").strip() or PLACEHOLDER_SHOP_NAME
        address = (stored.get("shop_address") or "").strip()
        phone = (stored.get("shop_phone") or "").strip()
        gstin = (stored.get("shop_gstin") or "").strip()
        licence = (stored.get("shop_licence") or "").strip()
        dl_20_expiry = (
            stored.get("dl_20_expiry") or stored.get("shop_licence_expiry") or ""
        ).strip()
        dl_21_expiry = (stored.get("dl_21_expiry") or "").strip()
        dl_20c_expiry = (stored.get("dl_20c_expiry") or "").strip()
    else:
        profile = dict(store_profile())
        name = str(profile.get("name") or PLACEHOLDER_SHOP_NAME)
        address = str(profile.get("address") or "")
        phone = str(profile.get("phone") or profile.get("contact_no") or "")
        gstin = str(profile.get("gstin") or "")
        licence = str(profile.get("licence") or "")
        dl_20_expiry = str(profile.get("dl_20_expiry") or "")
        dl_21_expiry = str(profile.get("dl_21_expiry") or "")
        dl_20c_expiry = str(profile.get("dl_20c_expiry") or "")

    return {
        "name": name,
        "address": address,
        "phone": phone,
        "gstin": gstin,
        "licence": licence,
        "dl_20_expiry": dl_20_expiry,
        "dl_21_expiry": dl_21_expiry,
        "dl_20c_expiry": dl_20c_expiry,
        "financial_year": _active_financial_year_name(conn, tables),
    }


def _system_ledger_closing_balance(
    conn: sqlite3.Connection, tables: set[str], role: str, as_of_date: str
) -> float:
    """Match CashBookDAO / BankBookDAO closing balance as of ``as_of_date``."""
    if "account_ledgers" not in tables:
        return 0.0
    ledger = conn.execute(
        "SELECT id, opening_balance, opening_balance_type "
        "FROM account_ledgers WHERE system_role = ?",
        (role,),
    ).fetchone()
    if not ledger:
        return 0.0
    opening = float(ledger["opening_balance"] or 0.0)
    if (ledger["opening_balance_type"] or "Debit") == "Credit":
        opening = -opening
    if "ledger_transactions" not in tables:
        return round(opening, 2)
    agg = conn.execute(
        """
        SELECT COALESCE(SUM(debit), 0.0) AS debit,
               COALESCE(SUM(credit), 0.0) AS credit
        FROM ledger_transactions
        WHERE ledger_id = ? AND transaction_date <= ?
        """,
        (ledger["id"], as_of_date),
    ).fetchone()
    return round(
        opening + float(agg["debit"] or 0.0) - float(agg["credit"] or 0.0), 2
    )


def _today_sales_and_top_items(
    conn: sqlite3.Connection, tables: set[str], business_date: str
) -> tuple[float, int, list[dict[str, Any]]]:
    if "sales_invoices" not in tables:
        return 0.0, 0, []
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt, COALESCE(SUM(net_amount), 0.0) AS net
        FROM sales_invoices
        WHERE sale_date = ?
        """,
        (business_date,),
    ).fetchone()
    today_sales = round(float(row["net"] or 0.0), 2)
    today_sales_count = int(row["cnt"] or 0)

    if today_sales_count == 0 or "sales_invoice_items" not in tables:
        return today_sales, today_sales_count, []

    item_join = (
        "LEFT JOIN items i ON i.id = sii.item_id"
        if "items" in tables
        else ""
    )
    item_name_expr = (
        "COALESCE(i.item_name, 'Unknown Item')"
        if "items" in tables
        else "'Unknown Item'"
    )
    top_rows = conn.execute(
        f"""
        SELECT
            COALESCE(sii.item_id, 0) AS item_id,
            {item_name_expr} AS item_name,
            COALESCE(SUM(sii.sale_qty), 0.0) AS qty,
            COALESCE(SUM(sii.amount), 0.0) AS amount
        FROM sales_invoice_items sii
        JOIN sales_invoices si ON si.id = sii.sales_invoice_id
        {item_join}
        WHERE si.sale_date = ?
        GROUP BY COALESCE(sii.item_id, 0), {item_name_expr}
        ORDER BY amount DESC, qty DESC, item_name COLLATE NOCASE ASC
        LIMIT 5
        """,
        (business_date,),
    ).fetchall()
    top_items = [
        {
            "item_id": int(r["item_id"] or 0),
            "item_name": str(r["item_name"] or ""),
            "qty": round(float(r["qty"] or 0.0), 2),
            "amount": round(float(r["amount"] or 0.0), 2),
        }
        for r in top_rows
    ]
    return today_sales, today_sales_count, top_items


def _today_purchases(
    conn: sqlite3.Connection, tables: set[str], business_date: str
) -> tuple[float, int]:
    if "purchase_invoices" not in tables:
        return 0.0, 0
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt, COALESCE(SUM(net_amount), 0.0) AS net
        FROM purchase_invoices
        WHERE voucher_date = ?
        """,
        (business_date,),
    ).fetchone()
    return round(float(row["net"] or 0.0), 2), int(row["cnt"] or 0)


def _parse_batch_expiry(raw_expiry: Any) -> date | None:
    parsed = parse_expiry(raw_expiry)
    if parsed is not None:
        return parsed
    return StockDAO.parse_expiry_date(raw_expiry)


def _classify_expiry(
    parsed: date | None, today_date: date
) -> tuple[str | None, int | None, str]:
    if parsed is None:
        return None, None, "unknown"
    days = (parsed - today_date).days
    if days < 0:
        bucket = "expired"
    elif days <= 30:
        bucket = "30"
    elif days <= 60:
        bucket = "60"
    elif days <= 90:
        bucket = "90"
    else:
        bucket = "ok"
    return parsed.isoformat(), days, bucket


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _zero_gst_split() -> dict[str, float]:
    return {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0}


def _empty_gst_period(label: str) -> dict[str, Any]:
    return {
        "label": label,
        "output_gst": _zero_gst_split(),
        "input_gst": _zero_gst_split(),
        "net_payable": _zero_gst_split(),
        "sales_bill_count": 0,
        "purchase_bill_count": 0,
        "sales_gst_not_recorded_count": 0,
        "purchase_gst_not_recorded_count": 0,
    }


def _previous_month_bounds(today_date: date) -> tuple[date, date, date, date]:
    """Return (current_start, current_end, last_start, last_end)."""
    curr_start = today_date.replace(day=1)
    curr_end = today_date
    last_end = curr_start - timedelta(days=1)
    last_start = last_end.replace(day=1)
    return curr_start, curr_end, last_start, last_end


def _build_stock(
    conn: sqlite3.Connection, tables: set[str], today_date: date
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    counts = {
        "expired_count": 0,
        "expiring_30_count": 0,
        "expiring_60_count": 0,
        "expiring_90_count": 0,
        "low_stock_count": 0,
        "total_stock_items": 0,
        "total_stock_value_mrp": 0.0,
    }
    empty_alerts: dict[str, Any] = {
        "expired": [],
        "expiring_30": [],
        "expiring_60": [],
        "expiring_90": [],
        "low_stock": [],
        "counts": {
            "expired": 0,
            "expiring_30": 0,
            "expiring_60": 0,
            "expiring_90": 0,
            "expiring_60_cum": 0,
            "expiring_90_cum": 0,
            "low_stock": 0,
        },
        "values": {
            "expired_mrp": 0.0,
            "expiring_30_mrp": 0.0,
            "expiring_60_mrp": 0.0,
            "expiring_90_mrp": 0.0,
        },
    }
    if "stock_batches" not in tables or "items" not in tables:
        return [], counts, empty_alerts

    company_join = (
        "LEFT JOIN companies c ON c.id = i.company_id"
        if "companies" in tables
        else ""
    )
    company_col = (
        "COALESCE(c.company_name, '')" if "companies" in tables else "''"
    )
    unit_join = (
        "LEFT JOIN units u ON u.id = i.unit_id" if "units" in tables else ""
    )
    unit_col = "COALESCE(u.unit_name, '')" if "units" in tables else "''"

    raw_rows = conn.execute(
        f"""
        SELECT
            sb.id AS batch_id,
            sb.item_id AS item_id,
            COALESCE(i.item_name, '') AS item_name,
            {company_col} AS company_name,
            {unit_col} AS unit_name,
            COALESCE(NULLIF(sb.pack_size, ''), i.pack_size, '') AS pack_size,
            COALESCE(sb.batch_no, '') AS batch_no,
            COALESCE(sb.expiry, '') AS expiry,
            COALESCE(sb.stock_qty, 0.0) AS qty,
            COALESCE(i.reorder_stock_level, 0) AS reorder_level,
            COALESCE(sb.mrp, i.mrp, 0.0) AS mrp
        FROM stock_batches sb
        LEFT JOIN items i ON i.id = sb.item_id
        {company_join}
        {unit_join}
        WHERE sb.stock_qty > 0
        ORDER BY i.item_name COLLATE NOCASE ASC, sb.batch_no ASC, sb.id ASC
        """
    ).fetchall()

    stock_items: list[dict[str, Any]] = []
    expired_alerts: list[dict[str, Any]] = []
    expiring_30_alerts: list[dict[str, Any]] = []
    expiring_60_alerts: list[dict[str, Any]] = []
    expiring_90_alerts: list[dict[str, Any]] = []

    # Per-item aggregation across NON-EXPIRED active batches for low-stock rule.
    # Rule: sum(qty) across non-expired active batches (stock_qty > 0 and NOT expired)
    # compared against item.reorder_stock_level (when reorder_stock_level > 0).
    active_by_item: dict[int, dict[str, Any]] = {}
    total_mrp_value = 0.0
    expired_mrp_total = 0.0
    exp30_mrp_total = 0.0
    exp60_mrp_total = 0.0
    exp90_mrp_total = 0.0

    for r in raw_rows:
        item_id = int(r["item_id"])
        item_name = str(r["item_name"] or "")
        company_name = str(r["company_name"] or "")
        qty = float(r["qty"] or 0.0)
        reorder_level = int(r["reorder_level"] or 0)
        mrp = float(r["mrp"] or 0.0)
        pack_size = str(r["pack_size"] or "")
        expiry_raw = str(r["expiry"] or "")
        batch_no = str(r["batch_no"] or "")

        parsed_exp = _parse_batch_expiry(expiry_raw)
        expiry_iso, days_to_expiry, expiry_bucket = _classify_expiry(
            parsed_exp, today_date
        )
        is_expired = bool(
            (days_to_expiry is not None and days_to_expiry < 0)
            or expiry_bucket == "expired"
        )

        # Pharmacy DB stores stock_qty in loose units and mrp per pack, matching
        # total_stock_value_mrp and ExpiryReportDAO._summarize.
        factor = pack_factor(pack_size)
        mrp_value_raw = (max(qty, 0.0) * mrp) / factor
        mrp_value = round(mrp_value_raw, 2)
        total_mrp_value += mrp_value_raw

        alert_batch = {
            "batch_id": int(r["batch_id"]),
            "item_id": item_id,
            "item_name": item_name,
            "company_name": company_name,
            "batch_no": batch_no,
            "expiry": expiry_raw,
            "expiry_iso": expiry_iso,
            "days_to_expiry": days_to_expiry,
            "qty": round(qty, 2),
            "reorder_level": reorder_level,
            "mrp": round(mrp, 2),
            "mrp_value": mrp_value,
        }

        if days_to_expiry is not None:
            if days_to_expiry < 0:
                counts["expired_count"] += 1
                expired_alerts.append(alert_batch)
                expired_mrp_total += mrp_value_raw
            else:
                if days_to_expiry <= 30:
                    counts["expiring_30_count"] += 1
                    expiring_30_alerts.append(alert_batch)
                    exp30_mrp_total += mrp_value_raw
                elif days_to_expiry <= 60:
                    expiring_60_alerts.append(alert_batch)
                    exp60_mrp_total += mrp_value_raw
                elif days_to_expiry <= 90:
                    expiring_90_alerts.append(alert_batch)
                    exp90_mrp_total += mrp_value_raw
                if days_to_expiry <= 60:
                    counts["expiring_60_count"] += 1
                if days_to_expiry <= 90:
                    counts["expiring_90_count"] += 1

        if not is_expired and qty > 0:
            agg = active_by_item.get(item_id)
            sort_key = (expiry_iso is None, expiry_iso or "", batch_no)
            if agg is None:
                active_by_item[item_id] = {
                    "item_id": item_id,
                    "item_name": item_name,
                    "company_name": company_name,
                    "batch_no": batch_no,
                    "expiry": expiry_raw,
                    "qty": qty,
                    "reorder_level": reorder_level,
                    "mrp": round(mrp, 2),
                    "mrp_value_raw": mrp_value_raw,
                    "active_batches": 1,
                    "_sort_key": sort_key,
                }
            else:
                agg["qty"] += qty
                agg["mrp_value_raw"] += mrp_value_raw
                agg["active_batches"] += 1
                if sort_key < agg["_sort_key"]:
                    agg["batch_no"] = batch_no
                    agg["expiry"] = expiry_raw
                    agg["mrp"] = round(mrp, 2)
                    agg["_sort_key"] = sort_key

        stock_items.append(
            {
                "batch_id": int(r["batch_id"]),
                "item_id": item_id,
                "item_name": item_name,
                "company_name": company_name,
                "unit_name": str(r["unit_name"] or ""),
                "pack_size": pack_size,
                "batch_no": batch_no,
                "expiry": expiry_raw,
                "expiry_iso": expiry_iso,
                "days_to_expiry": days_to_expiry,
                "expiry_bucket": expiry_bucket,
                "qty": round(qty, 2),
                "reorder_level": reorder_level,
                "is_expired": is_expired,
                "is_low_stock": False,
                "mrp": round(mrp, 2),
                "mrp_value": mrp_value,
            }
        )

    low_stock_alerts: list[dict[str, Any]] = []
    low_stock_item_ids: set[int] = set()
    for agg in active_by_item.values():
        reorder_level = int(agg["reorder_level"] or 0)
        total_qty = float(agg["qty"] or 0.0)
        if reorder_level > 0 and total_qty > 0 and total_qty <= reorder_level:
            low_stock_item_ids.add(agg["item_id"])
            low_stock_alerts.append(
                {
                    "item_id": agg["item_id"],
                    "item_name": agg["item_name"],
                    "company_name": agg["company_name"],
                    "batch_no": agg["batch_no"],
                    "expiry": agg["expiry"],
                    "qty": round(total_qty, 2),
                    "reorder_level": reorder_level,
                    "mrp": agg["mrp"],
                    "mrp_value": round(agg["mrp_value_raw"], 2),
                    "active_batches": int(agg["active_batches"]),
                }
            )

    for item in stock_items:
        # Expired batches are ALWAYS excluded from low-stock flags.
        item["is_low_stock"] = bool(
            not item["is_expired"] and item["item_id"] in low_stock_item_ids
        )

    expired_alerts.sort(
        key=lambda a: (
            a["days_to_expiry"] if a["days_to_expiry"] is not None else 0,
            a["item_name"].lower(),
            a["batch_no"],
        )
    )
    for bucket in (expiring_30_alerts, expiring_60_alerts, expiring_90_alerts):
        bucket.sort(
            key=lambda a: (
                a["days_to_expiry"] if a["days_to_expiry"] is not None else 999999,
                a["item_name"].lower(),
                a["batch_no"],
            )
        )
    low_stock_alerts.sort(
        key=lambda a: (
            a["qty"] / a["reorder_level"] if a["reorder_level"] > 0 else 1.0,
            a["item_name"].lower(),
        )
    )

    counts["low_stock_count"] = len(low_stock_alerts)
    counts["total_stock_items"] = len(stock_items)
    counts["total_stock_value_mrp"] = round(total_mrp_value, 2)

    alerts = {
        "expired": expired_alerts,
        "expiring_30": expiring_30_alerts,
        "expiring_60": expiring_60_alerts,
        "expiring_90": expiring_90_alerts,
        "low_stock": low_stock_alerts,
        "counts": {
            "expired": len(expired_alerts),
            "expiring_30": len(expiring_30_alerts),
            "expiring_60": len(expiring_60_alerts),
            "expiring_90": len(expiring_90_alerts),
            "expiring_60_cum": len(expiring_30_alerts) + len(expiring_60_alerts),
            "expiring_90_cum": (
                len(expiring_30_alerts)
                + len(expiring_60_alerts)
                + len(expiring_90_alerts)
            ),
            "low_stock": len(low_stock_alerts),
        },
        "values": {
            "expired_mrp": round(expired_mrp_total, 2),
            "expiring_30_mrp": round(exp30_mrp_total, 2),
            "expiring_60_mrp": round(exp60_mrp_total, 2),
            "expiring_90_mrp": round(exp90_mrp_total, 2),
        },
    }
    return stock_items, counts, alerts


def _enrich_particulars(
    conn: sqlite3.Connection, tables: set[str], row: sqlite3.Row
) -> str:
    desc = str(row["description"] or "").strip()
    if desc:
        return desc

    vtype = str(row["voucher_type"] or "Transaction")
    vno = str(row["voucher_no"] or "")
    ref_type = str(row["reference_type"] or "")
    ref_id = row["reference_id"]

    if ref_type == "PURCHASE_INVOICE" and ref_id and "purchase_invoices" in tables:
        inv = conn.execute(
            "SELECT invoice_no FROM purchase_invoices WHERE id = ?", (ref_id,)
        ).fetchone()
        if inv and inv["invoice_no"]:
            return f"Purchase Inv #{inv['invoice_no']}"
        return f"Purchase Invoice {vno}".strip()

    if ref_type == "COUNTER_SALE" and ref_id and "sales_invoices" in tables:
        sale = conn.execute(
            "SELECT patient_name FROM sales_invoices WHERE id = ?", (ref_id,)
        ).fetchone()
        if sale and sale["patient_name"]:
            return f"Sale - {sale['patient_name']}"
        return f"Counter Sale {vno}".strip()

    if ref_type == "SUPPLIER_PAYMENT" and ref_id and "supplier_payments" in tables:
        sp = conn.execute(
            "SELECT payment_mode, reference_no FROM supplier_payments WHERE id = ?",
            (ref_id,),
        ).fetchone()
        if sp:
            parts = ["Payment", f"({sp['payment_mode']})"]
            if sp["reference_no"]:
                parts.append(str(sp["reference_no"]))
            return " ".join(parts)
        return f"Supplier Payment {vno}".strip()

    if ref_type == "CUSTOMER_RECEIPT" and ref_id and "customer_receipts" in tables:
        cr = conn.execute(
            "SELECT receipt_mode, reference_no FROM customer_receipts WHERE id = ?",
            (ref_id,),
        ).fetchone()
        if cr:
            parts = ["Receipt", f"({cr['receipt_mode']})"]
            if cr["reference_no"]:
                parts.append(str(cr["reference_no"]))
            return " ".join(parts)
        return f"Customer Receipt {vno}".strip()

    if ref_type == "CREDIT_NOTE" and ref_id and "credit_notes" in tables:
        cn = conn.execute(
            "SELECT remarks FROM credit_notes WHERE id = ?", (ref_id,)
        ).fetchone()
        if cn and cn["remarks"]:
            return f"Credit Note - {cn['remarks']}"
        return f"Credit Note {vno}".strip()

    if ref_type == "DEBIT_NOTE" and ref_id and "debit_notes" in tables:
        dn = conn.execute(
            "SELECT remarks FROM debit_notes WHERE id = ?", (ref_id,)
        ).fetchone()
        if dn and dn["remarks"]:
            return f"Debit Note - {dn['remarks']}"
        return f"Debit Note {vno}".strip()

    if ref_type == "JOURNAL_ENTRY" and ref_id and "journal_entries" in tables:
        je = conn.execute(
            "SELECT narration FROM journal_entries WHERE id = ?", (ref_id,)
        ).fetchone()
        if je and je["narration"]:
            return f"Journal - {je['narration']}"
        return f"Journal Entry {vno}".strip()

    return f"{vtype} {vno}".strip()


def _build_outstanding_for_party_type(
    conn: sqlite3.Connection,
    tables: set[str],
    party_type: str,
) -> tuple[list[dict[str, Any]], float]:
    table_name = "customers" if party_type == "customer" else "suppliers"
    name_col = "customer_name" if party_type == "customer" else "supplier_name"
    if table_name not in tables or "account_ledgers" not in tables:
        return [], 0.0

    party_cols = {
        r["name"]
        for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    if "ledger_id" not in party_cols:
        return [], 0.0

    txn_subquery = (
        """
        LEFT JOIN (
            SELECT ledger_id,
                   COALESCE(SUM(debit), 0.0) AS txn_debit,
                   COALESCE(SUM(credit), 0.0) AS txn_credit
            FROM ledger_transactions
            GROUP BY ledger_id
        ) lt ON lt.ledger_id = al.id
        """
        if "ledger_transactions" in tables
        else ""
    )
    txn_d_col = "COALESCE(lt.txn_debit, 0.0)" if txn_subquery else "0.0"
    txn_c_col = "COALESCE(lt.txn_credit, 0.0)" if txn_subquery else "0.0"

    rows = conn.execute(
        f"""
        SELECT
            p.id AS party_id,
            p.{name_col} AS name,
            COALESCE(p.contact_no, '') AS phone,
            COALESCE(p.city, '') AS city,
            p.ledger_id AS ledger_id,
            COALESCE(al.opening_balance, 0.0) AS opening_balance,
            COALESCE(al.opening_balance_type, 'Debit') AS opening_balance_type,
            {txn_d_col} AS txn_debit,
            {txn_c_col} AS txn_credit
        FROM {table_name} p
        JOIN account_ledgers al ON al.id = p.ledger_id
        {txn_subquery}
        """
    ).fetchall()

    active_parties: list[dict[str, Any]] = []
    ledger_ids: list[int] = []
    total_outstanding = 0.0

    for r in rows:
        opening = float(r["opening_balance"] or 0.0)
        ob_type = str(r["opening_balance_type"] or "Debit")
        total_debit = float(r["txn_debit"] or 0.0) + (
            opening if ob_type == "Debit" else 0.0
        )
        total_credit = float(r["txn_credit"] or 0.0) + (
            opening if ob_type == "Credit" else 0.0
        )
        net = total_debit - total_credit
        if abs(net) <= EPSILON:
            continue

        if net > 0:
            balance = round(net, 2)
            balance_type = "Dr"
        else:
            balance = round(-net, 2)
            balance_type = "Cr"

        if party_type == "customer":
            sign = 1.0 if balance_type == "Dr" else -1.0
        else:
            sign = 1.0 if balance_type == "Cr" else -1.0
        total_outstanding += balance * sign

        signed_opening = opening if ob_type == "Debit" else -opening
        lid = int(r["ledger_id"])
        ledger_ids.append(lid)
        active_parties.append(
            {
                "party_id": int(r["party_id"]),
                "party_type": party_type,
                "name": str(r["name"] or ""),
                "phone": str(r["phone"] or "").strip(),
                "city": str(r["city"] or ""),
                "balance": balance,
                "balance_type": balance_type,
                "_ledger_id": lid,
                "_signed_opening": signed_opening,
            }
        )

    txns_by_ledger: dict[int, list[sqlite3.Row]] = defaultdict(list)
    if ledger_ids and "ledger_transactions" in tables:
        placeholders = ",".join("?" for _ in ledger_ids)
        txn_rows = conn.execute(
            f"""
            SELECT id, ledger_id, transaction_date, transaction_time,
                   voucher_type, voucher_no, reference_type, reference_id,
                   description, debit, credit
            FROM ledger_transactions
            WHERE ledger_id IN ({placeholders})
            ORDER BY ledger_id ASC, transaction_date ASC, transaction_time ASC, id ASC
            """,
            ledger_ids,
        ).fetchall()
        for tr in txn_rows:
            txns_by_ledger[int(tr["ledger_id"])].append(tr)

    result: list[dict[str, Any]] = []
    for party in active_parties:
        lid = party.pop("_ledger_id")
        net_running = float(party.pop("_signed_opening"))
        ledger_entries: list[dict[str, Any]] = []
        for tr in txns_by_ledger.get(lid, []):
            debit = float(tr["debit"] or 0.0)
            credit = float(tr["credit"] or 0.0)
            net_running += debit - credit
            # Express running balance in party's normal sign (Customer: +Dr, Supplier: +Cr)
            display_bal = net_running if party_type == "customer" else -net_running
            ledger_entries.append(
                {
                    "date": str(tr["transaction_date"] or ""),
                    "voucher_no": str(tr["voucher_no"] or ""),
                    "voucher_type": str(tr["voucher_type"] or ""),
                    "description": _enrich_particulars(conn, tables, tr),
                    "debit": round(debit, 2),
                    "credit": round(credit, 2),
                    "balance": round(display_bal, 2),
                }
            )
        party["ledger"] = ledger_entries[-MAX_PARTY_LEDGER_ROWS:]
        result.append(party)

    result.sort(key=lambda item: (-item["balance"], item["name"].lower()))
    return result, round(total_outstanding, 2)


def _build_bills(
    conn: sqlite3.Connection, tables: set[str], today_date: date
) -> list[dict[str, Any]]:
    if "sales_invoices" not in tables:
        return []
    cutoff_date = (today_date - timedelta(days=BILLS_LOOKBACK_DAYS)).isoformat()
    business_date = today_date.isoformat()

    cust_join = (
        "LEFT JOIN customers c ON c.id = si.customer_id"
        if "customers" in tables
        else ""
    )
    cust_col = (
        "COALESCE(c.customer_name, '')" if "customers" in tables else "''"
    )
    doc_join = (
        "LEFT JOIN doctors d ON d.id = si.doctor_id"
        if "doctors" in tables
        else ""
    )
    doc_col = "COALESCE(d.doctor_name, '')" if "doctors" in tables else "''"

    inv_rows = conn.execute(
        f"""
        SELECT
            si.id,
            COALESCE(si.bill_no, '') AS bill_no,
            COALESCE(si.sale_date, '') AS sale_date,
            COALESCE(si.sale_time, '') AS sale_time,
            COALESCE(si.sale_type, 'Cash') AS sale_type,
            {cust_col} AS customer_name,
            COALESCE(si.patient_name, '') AS patient_name,
            {doc_col} AS doctor_name,
            COALESCE(si.total_amount, 0.0) AS total_amount,
            COALESCE(si.discount, 0.0) AS discount,
            COALESCE(si.round_off, 0.0) AS round_off,
            COALESCE(si.net_amount, 0.0) AS net_amount,
            COALESCE(si.paid_amount, 0.0) AS paid_amount
        FROM sales_invoices si
        {cust_join}
        {doc_join}
        WHERE si.sale_date >= ? AND si.sale_date <= ?
        ORDER BY si.sale_date DESC, si.sale_time DESC, si.id DESC
        """,
        (cutoff_date, business_date),
    ).fetchall()

    if not inv_rows:
        return []

    items_by_invoice: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if "sales_invoice_items" in tables:
        item_join = (
            "LEFT JOIN items i ON i.id = sii.item_id"
            if "items" in tables
            else ""
        )
        item_name_col = (
            "COALESCE(i.item_name, 'Unknown Item')"
            if "items" in tables
            else "'Unknown Item'"
        )
        item_rows = conn.execute(
            f"""
            SELECT
                sii.sales_invoice_id,
                {item_name_col} AS item_name,
                COALESCE(sii.batch_no, '') AS batch_no,
                COALESCE(sii.expiry, '') AS expiry,
                COALESCE(sii.sale_qty, 0.0) AS qty,
                COALESCE(sii.mrp, 0.0) AS mrp,
                COALESCE(sii.discount_amount, 0.0) AS discount,
                COALESCE(sii.amount, 0.0) AS amount
            FROM sales_invoice_items sii
            JOIN sales_invoices si ON si.id = sii.sales_invoice_id
            {item_join}
            WHERE si.sale_date >= ? AND si.sale_date <= ?
            ORDER BY sii.sales_invoice_id DESC, sii.id ASC
            """,
            (cutoff_date, business_date),
        ).fetchall()
        for ir in item_rows:
            items_by_invoice[int(ir["sales_invoice_id"])].append(
                {
                    "item_name": str(ir["item_name"] or ""),
                    "batch_no": str(ir["batch_no"] or ""),
                    "expiry": str(ir["expiry"] or ""),
                    "qty": round(float(ir["qty"] or 0.0), 2),
                    "mrp": round(float(ir["mrp"] or 0.0), 2),
                    "discount": round(float(ir["discount"] or 0.0), 2),
                    "amount": round(float(ir["amount"] or 0.0), 2),
                }
            )

    bills: list[dict[str, Any]] = []
    for inv in inv_rows:
        inv_id = int(inv["id"])
        bill_items = items_by_invoice.get(inv_id, [])
        bills.append(
            {
                "id": inv_id,
                "bill_no": str(inv["bill_no"] or ""),
                "sale_date": str(inv["sale_date"] or ""),
                "sale_time": str(inv["sale_time"] or ""),
                "sale_type": str(inv["sale_type"] or "Cash"),
                "customer_name": str(inv["customer_name"] or ""),
                "patient_name": str(inv["patient_name"] or ""),
                "doctor_name": str(inv["doctor_name"] or ""),
                "total_amount": round(float(inv["total_amount"] or 0.0), 2),
                "discount": round(float(inv["discount"] or 0.0), 2),
                "round_off": round(float(inv["round_off"] or 0.0), 2),
                "net_amount": round(float(inv["net_amount"] or 0.0), 2),
                "paid_amount": round(float(inv["paid_amount"] or 0.0), 2),
                "items_count": len(bill_items),
                "items": bill_items,
            }
        )
    return bills


def _build_gst_period(
    conn: sqlite3.Connection,
    tables: set[str],
    start_iso: str,
    end_iso: str,
    label: str,
) -> dict[str, Any]:
    """Compute GST summary matching GSTReportDAO semantics (never invent splits).

    - Output GST = recorded sales (``si.taxable_amount IS NOT NULL``)
      minus recorded credit notes (``cn.taxable_amount IS NOT NULL``).
    - Input GST = recorded-split purchase lines
      (``cgst_amount/sgst_amount/igst_amount`` not all NULL)
      minus recorded debit notes (``dn.taxable_amount IS NOT NULL``).
    - Legacy bills without recorded GST are counted strictly in
      ``*_gst_not_recorded_count`` and NEVER mixed into tax totals.
    """
    period = _empty_gst_period(label)

    s_cgst = s_sgst = s_igst = 0.0
    cn_cgst = cn_sgst = cn_igst = 0.0
    p_cgst = p_sgst = p_igst = 0.0
    dn_cgst = dn_sgst = dn_igst = 0.0

    # Sales (Output GST)
    if "sales_invoices" in tables:
        si_cols = _table_columns(conn, "sales_invoices")
        has_si_gst = (
            "taxable_amount" in si_cols
            and "cgst_amount" in si_cols
            and "sgst_amount" in si_cols
            and "igst_amount" in si_cols
        )
        if has_si_gst:
            s_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(cgst_amount), 0.0) AS cgst,
                    COALESCE(SUM(sgst_amount), 0.0) AS sgst,
                    COALESCE(SUM(igst_amount), 0.0) AS igst
                FROM sales_invoices
                WHERE sale_date >= ? AND sale_date <= ?
                  AND taxable_amount IS NOT NULL
                """,
                (start_iso, end_iso),
            ).fetchone()
            period["sales_bill_count"] = int(s_row["cnt"] or 0)
            s_cgst = float(s_row["cgst"] or 0.0)
            s_sgst = float(s_row["sgst"] or 0.0)
            s_igst = float(s_row["igst"] or 0.0)

            leg_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM sales_invoices
                WHERE sale_date >= ? AND sale_date <= ?
                  AND taxable_amount IS NULL
                """,
                (start_iso, end_iso),
            ).fetchone()
            period["sales_gst_not_recorded_count"] = int(leg_row["cnt"] or 0)
        else:
            leg_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM sales_invoices
                WHERE sale_date >= ? AND sale_date <= ?
                """,
                (start_iso, end_iso),
            ).fetchone()
            period["sales_gst_not_recorded_count"] = int(leg_row["cnt"] or 0)

    # Credit Notes (Output GST reversal)
    if "credit_notes" in tables:
        cn_cols = _table_columns(conn, "credit_notes")
        if (
            "taxable_amount" in cn_cols
            and "cgst_amount" in cn_cols
            and "sgst_amount" in cn_cols
            and "igst_amount" in cn_cols
        ):
            cn_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(cgst_amount), 0.0) AS cgst,
                    COALESCE(SUM(sgst_amount), 0.0) AS sgst,
                    COALESCE(SUM(igst_amount), 0.0) AS igst
                FROM credit_notes
                WHERE voucher_date >= ? AND voucher_date <= ?
                  AND taxable_amount IS NOT NULL
                """,
                (start_iso, end_iso),
            ).fetchone()
            cn_cgst = float(cn_row["cgst"] or 0.0)
            cn_sgst = float(cn_row["sgst"] or 0.0)
            cn_igst = float(cn_row["igst"] or 0.0)

    # Purchases (Input GST) — matches GSTReportDAO.get_purchase_gst_report
    if "purchase_invoices" in tables:
        if "purchase_invoice_items" in tables:
            pii_cols = _table_columns(conn, "purchase_invoice_items")
            has_pii_split = (
                "cgst_amount" in pii_cols
                and "sgst_amount" in pii_cols
                and "igst_amount" in pii_cols
            )
            if has_pii_split:
                p_row = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(pii.cgst_amount), 0.0) AS cgst,
                        COALESCE(SUM(pii.sgst_amount), 0.0) AS sgst,
                        COALESCE(SUM(pii.igst_amount), 0.0) AS igst,
                        COUNT(DISTINCT pi.id) AS cnt
                    FROM purchase_invoices pi
                    JOIN purchase_invoice_items pii
                         ON pii.purchase_invoice_id = pi.id
                    WHERE pi.voucher_date >= ? AND pi.voucher_date <= ?
                      AND (
                          pii.cgst_amount IS NOT NULL
                          OR pii.sgst_amount IS NOT NULL
                          OR pii.igst_amount IS NOT NULL
                      )
                    """,
                    (start_iso, end_iso),
                ).fetchone()
                period["purchase_bill_count"] = int(p_row["cnt"] or 0)
                p_cgst = float(p_row["cgst"] or 0.0)
                p_sgst = float(p_row["sgst"] or 0.0)
                p_igst = float(p_row["igst"] or 0.0)

                leg_p_row = conn.execute(
                    """
                    SELECT COUNT(DISTINCT pi.id) AS cnt
                    FROM purchase_invoices pi
                    JOIN purchase_invoice_items pii
                         ON pii.purchase_invoice_id = pi.id
                    WHERE pi.voucher_date >= ? AND pi.voucher_date <= ?
                      AND pii.cgst_amount IS NULL
                      AND pii.sgst_amount IS NULL
                      AND pii.igst_amount IS NULL
                    """,
                    (start_iso, end_iso),
                ).fetchone()
                period["purchase_gst_not_recorded_count"] = int(
                    leg_p_row["cnt"] or 0
                )
            else:
                leg_p_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM purchase_invoices
                    WHERE voucher_date >= ? AND voucher_date <= ?
                    """,
                    (start_iso, end_iso),
                ).fetchone()
                period["purchase_gst_not_recorded_count"] = int(
                    leg_p_row["cnt"] or 0
                )
        else:
            leg_p_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM purchase_invoices
                WHERE voucher_date >= ? AND voucher_date <= ?
                """,
                (start_iso, end_iso),
            ).fetchone()
            period["purchase_gst_not_recorded_count"] = int(
                leg_p_row["cnt"] or 0
            )

    # Debit Notes (Input GST reversal)
    if "debit_notes" in tables:
        dn_cols = _table_columns(conn, "debit_notes")
        if (
            "taxable_amount" in dn_cols
            and "cgst_amount" in dn_cols
            and "sgst_amount" in dn_cols
            and "igst_amount" in dn_cols
        ):
            dn_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(cgst_amount), 0.0) AS cgst,
                    COALESCE(SUM(sgst_amount), 0.0) AS sgst,
                    COALESCE(SUM(igst_amount), 0.0) AS igst
                FROM debit_notes
                WHERE voucher_date >= ? AND voucher_date <= ?
                  AND taxable_amount IS NOT NULL
                """,
                (start_iso, end_iso),
            ).fetchone()
            dn_cgst = float(dn_row["cgst"] or 0.0)
            dn_sgst = float(dn_row["sgst"] or 0.0)
            dn_igst = float(dn_row["igst"] or 0.0)

    out_cgst = round(s_cgst - cn_cgst, 2)
    out_sgst = round(s_sgst - cn_sgst, 2)
    out_igst = round(s_igst - cn_igst, 2)
    out_total = round(out_cgst + out_sgst + out_igst, 2)

    in_cgst = round(p_cgst - dn_cgst, 2)
    in_sgst = round(p_sgst - dn_sgst, 2)
    in_igst = round(p_igst - dn_igst, 2)
    in_total = round(in_cgst + in_sgst + in_igst, 2)

    period["output_gst"] = {
        "cgst": out_cgst,
        "sgst": out_sgst,
        "igst": out_igst,
        "total": out_total,
    }
    period["input_gst"] = {
        "cgst": in_cgst,
        "sgst": in_sgst,
        "igst": in_igst,
        "total": in_total,
    }
    period["net_payable"] = {
        "cgst": round(out_cgst - in_cgst, 2),
        "sgst": round(out_sgst - in_sgst, 2),
        "igst": round(out_igst - in_igst, 2),
        "total": round(out_total - in_total, 2),
    }
    return period


def _build_reports(
    conn: sqlite3.Connection, tables: set[str], today_date: date
) -> dict[str, Any]:
    curr_start, curr_end, last_start, last_end = _previous_month_bounds(
        today_date
    )
    curr_label = curr_start.strftime("%b %Y")
    last_label = last_start.strftime("%b %Y")
    curr_start_iso = curr_start.isoformat()
    curr_end_iso = curr_end.isoformat()
    last_start_iso = last_start.isoformat()
    last_end_iso = last_end.isoformat()

    # 1. Daily sales for the 30 days ending on today_date
    start_30 = today_date - timedelta(days=29)
    daily_map: dict[str, tuple[float, int]] = {}
    if "sales_invoices" in tables:
        daily_rows = conn.execute(
            """
            SELECT
                sale_date,
                COALESCE(SUM(net_amount), 0.0) AS sales_total,
                COUNT(*) AS bills_count
            FROM sales_invoices
            WHERE sale_date >= ? AND sale_date <= ?
            GROUP BY sale_date
            """,
            (start_30.isoformat(), today_date.isoformat()),
        ).fetchall()
        for r in daily_rows:
            daily_map[str(r["sale_date"])] = (
                round(float(r["sales_total"] or 0.0), 2),
                int(r["bills_count"] or 0),
            )

    daily_sales_30d: list[dict[str, Any]] = []
    for offset in range(30):
        day_iso = (start_30 + timedelta(days=offset)).isoformat()
        total, cnt = daily_map.get(day_iso, (0.0, 0))
        daily_sales_30d.append(
            {
                "date": day_iso,
                "sales_total": total,
                "bills_count": cnt,
            }
        )

    # 2. Month comparison (current month up to today vs full previous month)
    curr_sales = 0.0
    curr_bills = 0
    last_sales = 0.0
    last_bills = 0
    if "sales_invoices" in tables:
        curr_row = conn.execute(
            """
            SELECT COALESCE(SUM(net_amount), 0.0) AS sales_total,
                   COUNT(*) AS bills_count
            FROM sales_invoices
            WHERE sale_date >= ? AND sale_date <= ?
            """,
            (curr_start_iso, curr_end_iso),
        ).fetchone()
        curr_sales = round(float(curr_row["sales_total"] or 0.0), 2)
        curr_bills = int(curr_row["bills_count"] or 0)

        last_row = conn.execute(
            """
            SELECT COALESCE(SUM(net_amount), 0.0) AS sales_total,
                   COUNT(*) AS bills_count
            FROM sales_invoices
            WHERE sale_date >= ? AND sale_date <= ?
            """,
            (last_start_iso, last_end_iso),
        ).fetchone()
        last_sales = round(float(last_row["sales_total"] or 0.0), 2)
        last_bills = int(last_row["bills_count"] or 0)

    if last_sales == 0.0:
        pct_change: float | None = None
    else:
        pct_change = round(((curr_sales - last_sales) / last_sales) * 100.0, 2)

    month_comparison = {
        "current_month_label": curr_label,
        "last_month_label": last_label,
        "current_month_sales": curr_sales,
        "last_month_sales": last_sales,
        "current_month_bills": curr_bills,
        "last_month_bills": last_bills,
        "pct_change": pct_change,
    }

    # 3. Top 10 selling items in current month
    top_items_month: list[dict[str, Any]] = []
    if (
        curr_bills > 0
        and "sales_invoices" in tables
        and "sales_invoice_items" in tables
    ):
        item_join = (
            "LEFT JOIN items i ON i.id = sii.item_id"
            if "items" in tables
            else ""
        )
        item_name_expr = (
            "COALESCE(i.item_name, 'Unknown Item')"
            if "items" in tables
            else "'Unknown Item'"
        )
        top_rows = conn.execute(
            f"""
            SELECT
                COALESCE(sii.item_id, 0) AS item_id,
                {item_name_expr} AS item_name,
                COALESCE(SUM(sii.sale_qty), 0.0) AS qty,
                COALESCE(SUM(sii.amount), 0.0) AS amount
            FROM sales_invoice_items sii
            JOIN sales_invoices si ON si.id = sii.sales_invoice_id
            {item_join}
            WHERE si.sale_date >= ? AND si.sale_date <= ?
            GROUP BY COALESCE(sii.item_id, 0), {item_name_expr}
            ORDER BY amount DESC, qty DESC, item_name COLLATE NOCASE ASC
            LIMIT 10
            """,
            (curr_start_iso, curr_end_iso),
        ).fetchall()
        top_items_month = [
            {
                "item_id": int(r["item_id"] or 0),
                "item_name": str(r["item_name"] or ""),
                "qty": round(float(r["qty"] or 0.0), 2),
                "amount": round(float(r["amount"] or 0.0), 2),
            }
            for r in top_rows
        ]

    # 4. GST summary (current month & last month)
    gst_summary = {
        "current_month": _build_gst_period(
            conn, tables, curr_start_iso, curr_end_iso, curr_label
        ),
        "last_month": _build_gst_period(
            conn, tables, last_start_iso, last_end_iso, last_label
        ),
    }

    return {
        "daily_sales_30d": daily_sales_30d,
        "month_comparison": month_comparison,
        "top_items_month": top_items_month,
        "gst_summary": gst_summary,
    }


def build_owner_snapshot(
    *,
    db_path: str | os.PathLike[str] | None = None,
    today: date | datetime | str | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only Phase 1 owner snapshot payload."""
    today_date = _resolve_today(today)
    business_date = today_date.isoformat()
    generated_at = datetime.now(timezone.utc).isoformat()

    conn = _open_readonly_connection(db_path)
    try:
        tables = _existing_tables(conn)
        shop = _build_shop_info(conn, tables)
        today_sales, today_sales_count, top_items = _today_sales_and_top_items(
            conn, tables, business_date
        )
        today_purchase, today_purchase_count = _today_purchases(
            conn, tables, business_date
        )
        cash_balance = _system_ledger_closing_balance(
            conn, tables, "CASH", business_date
        )
        bank_balance = _system_ledger_closing_balance(
            conn, tables, "BANK", business_date
        )
        cash_plus_bank = round(cash_balance + bank_balance, 2)

        stock_items, stock_counts, alerts = _build_stock(conn, tables, today_date)
        dl_alerts = evaluate_drug_licence_alerts(shop, reference_date=today_date)
        dl_counts = summarize_drug_licence_alerts(dl_alerts)
        alerts["drug_licence_alerts"] = dl_alerts
        alerts["drug_licence_counts"] = dl_counts

        customers, customer_outstanding_total = _build_outstanding_for_party_type(
            conn, tables, "customer"
        )
        suppliers, supplier_outstanding_total = _build_outstanding_for_party_type(
            conn, tables, "supplier"
        )
        bills = _build_bills(conn, tables, today_date)
        reports = _build_reports(conn, tables, today_date)

        return {
            "schema_version": 1,
            "generated_at": generated_at,
            "business_date": business_date,
            "shop": shop,
            "summary": {
                "today_sales": today_sales,
                "today_sales_count": today_sales_count,
                "today_purchase": today_purchase,
                "today_purchase_count": today_purchase_count,
                "cash_balance": cash_balance,
                "bank_balance": bank_balance,
                "cash_plus_bank": cash_plus_bank,
                "customer_outstanding_total": customer_outstanding_total,
                "supplier_outstanding_total": supplier_outstanding_total,
                "expired_count": stock_counts["expired_count"],
                "expiring_30_count": stock_counts["expiring_30_count"],
                "expiring_60_count": stock_counts["expiring_60_count"],
                "expiring_90_count": stock_counts["expiring_90_count"],
                "low_stock_count": stock_counts["low_stock_count"],
                "drug_licence_alert_count": dl_counts["total"],
                "total_stock_items": stock_counts["total_stock_items"],
                "total_stock_value_mrp": stock_counts["total_stock_value_mrp"],
                "top_items": top_items,
            },
            "stock": stock_items,
            "alerts": alerts,
            "outstanding": {
                "customers": customers,
                "suppliers": suppliers,
            },
            "bills": bills,
            "reports": reports,
        }
    finally:
        conn.close()


class OwnerSyncDAO:
    """Namespace wrapper around the read-only owner snapshot builder."""

    @staticmethod
    def build_owner_snapshot(
        *,
        db_path: str | os.PathLike[str] | None = None,
        today: date | datetime | str | None = None,
    ) -> dict[str, Any]:
        return build_owner_snapshot(db_path=db_path, today=today)
