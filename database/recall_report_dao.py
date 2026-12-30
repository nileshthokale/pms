"""Medicine Recall Report & Batch Recall Management DAO."""

from __future__ import annotations

import csv
import math
import sqlite3
from datetime import datetime
from typing import Any

from database import auth
from database.audit_log_dao import AuditLogDAO
from database.connection import _ensure_columns, get_connection
from database.purchase_dao import pack_factor

_RECALL_BATCH_COLUMNS: tuple[tuple[str, str], ...] = (
    ("is_recalled", "INTEGER DEFAULT 0"),
    ("recalled_at", "TEXT DEFAULT ''"),
    ("recalled_reason", "TEXT DEFAULT ''"),
    ("recalled_by", "TEXT DEFAULT ''"),
)


def ensure_recall_schema(conn_or_cur: sqlite3.Connection | sqlite3.Cursor | None = None) -> None:
    """Idempotently ensure recall columns exist on ``stock_batches``."""
    own = conn_or_cur is None
    conn = get_connection() if own else conn_or_cur
    try:
        cur = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn
        _ensure_columns(cur, "stock_batches", _RECALL_BATCH_COLUMNS)
        if own and isinstance(conn, sqlite3.Connection):
            conn.commit()
    finally:
        if own and isinstance(conn, sqlite3.Connection):
            conn.close()


def _fmt_qty(val: float) -> str:
    v = float(val or 0.0)
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return f"{v:.2f}".rstrip("0").rstrip(".")


def format_stock_display(
    stock_qty: float,
    pack_size: str | None = "",
    unit_name: str | None = "",
) -> dict[str, Any]:
    """Compute structured loose and pack display for a batch's stock quantity."""
    qty = float(stock_qty or 0.0)
    pf = float(pack_factor(pack_size))
    if pf <= 0:
        pf = 1.0
    unit_label = str(unit_name or "").strip() or "Loose"
    qty_text = _fmt_qty(qty)

    if pf <= 1.0:
        return {
            "stock_qty": qty,
            "pack_factor": pf,
            "full_packs": int(math.floor(qty)) if qty >= 0 else int(math.ceil(qty)),
            "remainder_loose": 0.0,
            "pack_qty_decimal": qty,
            "display": f"{qty_text} {unit_label}",
        }

    sign = -1 if qty < 0 else 1
    abs_qty = abs(qty)
    full_packs = int(math.floor((abs_qty + 1e-9) / pf)) * sign
    rem = round(qty - full_packs * pf, 4)
    if abs(rem) < 1e-9:
        rem = 0.0
    pack_dec = round(qty / pf, 2)

    pack_word = "Pack" if abs(full_packs) == 1 else "Packs"
    if rem == 0:
        pack_part = f"{full_packs} {pack_word}"
    else:
        pack_part = f"{full_packs} {pack_word} + {_fmt_qty(rem)} Loose"

    return {
        "stock_qty": qty,
        "pack_factor": pf,
        "full_packs": full_packs,
        "remainder_loose": rem,
        "pack_qty_decimal": pack_dec,
        "display": f"{qty_text} loose ({pack_part})",
    }


def _table_has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        cols = {
            row[1]
            for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        }
        return column in cols
    except sqlite3.Error:
        return False


def _require_mark_permission(actor: dict[str, Any] | None = None) -> None:
    """Allow ADMIN or authorized staff (reports or stock_adjustment) to mark a recall."""
    effective = actor if actor is not None else getattr(auth.session, "user", None)
    if effective is None:
        return
    if not isinstance(effective, dict) or not effective.get("is_active"):
        raise auth.PermissionDenied("Active user required to mark a batch as recalled.")
    if (
        effective.get("role") == auth.ROLE_ADMIN
        or auth.has_permission(effective, auth.PERM_REPORTS)
        or auth.has_permission(effective, auth.PERM_STOCK_ADJUSTMENT)
    ):
        return
    raise auth.PermissionDenied(
        "Reports or Stock Adjustment permission required to mark a batch as recalled."
    )


def _require_unmark_permission(actor: dict[str, Any] | None = None) -> None:
    """Strictly require Owner/ADMIN to clear a batch recall flag."""
    effective = actor if actor is not None else getattr(auth.session, "user", None)
    if effective is None:
        return
    if (
        not isinstance(effective, dict)
        or not effective.get("is_active")
        or effective.get("role") != auth.ROLE_ADMIN
    ):
        raise auth.PermissionDenied(
            "Owner (ADMIN) permission required to clear a batch recall."
        )


class RecallReportDAO:
    """DAO for medicine recall tracing, recall status flags, and exports."""

    @staticmethod
    def ensure_schema(conn_or_cur: sqlite3.Connection | sqlite3.Cursor | None = None) -> None:
        ensure_recall_schema(conn_or_cur)

    @staticmethod
    def list_items_with_batches(search: str = "") -> list[dict[str, Any]]:
        """Return items that have at least one stock batch (including recalled/zero-stock)."""
        conn = get_connection()
        try:
            ensure_recall_schema(conn)
            params: list[Any] = []
            where = ""
            q = str(search or "").strip()
            if q:
                where = "WHERE i.item_name LIKE ? OR COALESCE(c.company_name, '') LIKE ?"
                like = f"%{q}%"
                params.extend([like, like])
            rows = conn.execute(
                f"""
                SELECT
                    i.id,
                    i.item_name,
                    COALESCE(c.company_name, '') AS company_name,
                    COALESCE(u.unit_name, '') AS unit_name,
                    COALESCE(i.pack_size, '') AS pack_size,
                    COUNT(sb.id) AS batch_count,
                    SUM(CASE WHEN COALESCE(sb.is_recalled, 0) = 1 THEN 1 ELSE 0 END) AS recalled_count,
                    COALESCE(SUM(sb.stock_qty), 0.0) AS total_stock_qty
                FROM items i
                INNER JOIN stock_batches sb ON sb.item_id = i.id
                LEFT JOIN companies c ON c.id = i.company_id
                LEFT JOIN units u ON u.id = i.unit_id
                {where}
                GROUP BY i.id
                ORDER BY i.item_name COLLATE NOCASE, i.id
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def list_batches_for_item(item_id: int) -> list[dict[str, Any]]:
        """Return ALL batches for an item (active, zero-stock, expired, recalled)."""
        conn = get_connection()
        try:
            ensure_recall_schema(conn)
            rows = conn.execute(
                """
                SELECT
                    sb.id,
                    sb.item_id,
                    sb.batch_no,
                    COALESCE(sb.expiry, '') AS expiry,
                    COALESCE(NULLIF(sb.pack_size, ''), i.pack_size, '') AS pack_size,
                    COALESCE(sb.mrp, 0.0) AS mrp,
                    COALESCE(sb.purchase_rate, 0.0) AS purchase_rate,
                    COALESCE(sb.net_rate, 0.0) AS net_rate,
                    COALESCE(sb.stock_qty, 0.0) AS stock_qty,
                    COALESCE(sb.is_recalled, 0) AS is_recalled,
                    COALESCE(sb.recalled_at, '') AS recalled_at,
                    COALESCE(sb.recalled_reason, '') AS recalled_reason,
                    COALESCE(sb.recalled_by, '') AS recalled_by,
                    COALESCE(u.unit_name, '') AS unit_name
                FROM stock_batches sb
                LEFT JOIN items i ON i.id = sb.item_id
                LEFT JOIN units u ON u.id = i.unit_id
                WHERE sb.item_id = ?
                ORDER BY COALESCE(sb.is_recalled, 0) DESC, sb.batch_no COLLATE NOCASE, sb.id
                """,
                (int(item_id),),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                fmt = format_stock_display(d["stock_qty"], d["pack_size"], d["unit_name"])
                d["stock_display"] = fmt["display"]
                d["pack_factor"] = fmt["pack_factor"]
                d["full_packs"] = fmt["full_packs"]
                d["remainder_loose"] = fmt["remainder_loose"]
                d["is_recalled"] = bool(d["is_recalled"])
                result.append(d)
            return result
        finally:
            conn.close()

    @staticmethod
    def _resolve_batch(
        conn: sqlite3.Connection,
        item_id: int | None,
        batch_no_or_batch_id: int | str,
    ) -> dict[str, Any]:
        """Resolve a ``stock_batches`` row by batch ID or batch number."""
        row = None
        if isinstance(batch_no_or_batch_id, int) and not isinstance(batch_no_or_batch_id, bool):
            if item_id is not None:
                row = conn.execute(
                    "SELECT * FROM stock_batches WHERE id = ? AND item_id = ?",
                    (int(batch_no_or_batch_id), int(item_id)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM stock_batches WHERE id = ?",
                    (int(batch_no_or_batch_id),),
                ).fetchone()
        else:
            needle = str(batch_no_or_batch_id or "").strip()
            if not needle:
                raise ValueError("Batch number or batch ID is required.")
            if item_id is not None:
                row = conn.execute(
                    """
                    SELECT * FROM stock_batches
                    WHERE item_id = ? AND UPPER(TRIM(batch_no)) = UPPER(TRIM(?))
                    ORDER BY id DESC LIMIT 1
                    """,
                    (int(item_id), needle),
                ).fetchone()
                if row is None and needle.isdigit():
                    row = conn.execute(
                        "SELECT * FROM stock_batches WHERE id = ? AND item_id = ?",
                        (int(needle), int(item_id)),
                    ).fetchone()
            else:
                if needle.isdigit():
                    row = conn.execute(
                        "SELECT * FROM stock_batches WHERE id = ?",
                        (int(needle),),
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        """
                        SELECT * FROM stock_batches
                        WHERE UPPER(TRIM(batch_no)) = UPPER(TRIM(?))
                        ORDER BY id DESC LIMIT 1
                        """,
                        (needle,),
                    ).fetchone()
        if row is None:
            raise ValueError(
                f"Stock batch {batch_no_or_batch_id!r} not found"
                + (f" for item_id={item_id}." if item_id is not None else ".")
            )
        return dict(row)

    @staticmethod
    def get_batch_recall_report(
        item_id: int | None,
        batch_no_or_batch_id: int | str,
    ) -> dict[str, Any]:
        """Return full recall report for an item + batch.

        Includes:
        - ``item`` metadata
        - ``batch`` metadata, current stock qty (loose & pack display), recall status
        - ``purchase_sources``: every purchase line that brought this batch in
        - ``sales_bills``: every sales invoice line sold from this batch
        - ``summary`` aggregates
        - ``audit_history`` recall/unrecall audit log entries
        """
        conn = get_connection()
        try:
            ensure_recall_schema(conn)
            AuditLogDAO.ensure_schema(conn)

            batch_raw = RecallReportDAO._resolve_batch(conn, item_id, batch_no_or_batch_id)
            eff_item_id = int(batch_raw["item_id"])
            batch_id = int(batch_raw["id"])
            batch_no = str(batch_raw.get("batch_no") or "")

            item_row = conn.execute(
                """
                SELECT
                    i.id,
                    i.item_name,
                    COALESCE(c.company_name, '') AS company_name,
                    COALESCE(u.unit_name, '') AS unit_name,
                    COALESCE(i.pack_size, '') AS pack_size,
                    COALESCE(i.hsn_code, '') AS hsn_code,
                    COALESCE(i.scheduled, '') AS scheduled,
                    COALESCE(i.location, '') AS location
                FROM items i
                LEFT JOIN companies c ON c.id = i.company_id
                LEFT JOIN units u ON u.id = i.unit_id
                WHERE i.id = ?
                """,
                (eff_item_id,),
            ).fetchone()
            item_info = dict(item_row) if item_row else {
                "id": eff_item_id,
                "item_name": "",
                "company_name": "",
                "unit_name": "",
                "pack_size": "",
                "hsn_code": "",
                "scheduled": "",
                "location": "",
            }

            eff_pack = str(batch_raw.get("pack_size") or "").strip() or str(item_info.get("pack_size") or "").strip()
            fmt = format_stock_display(
                float(batch_raw.get("stock_qty") or 0.0),
                eff_pack,
                item_info.get("unit_name", ""),
            )
            batch_info: dict[str, Any] = {
                "id": batch_id,
                "item_id": eff_item_id,
                "batch_no": batch_no,
                "expiry": str(batch_raw.get("expiry") or ""),
                "pack_size": eff_pack,
                "mrp": float(batch_raw.get("mrp") or 0.0),
                "purchase_rate": float(batch_raw.get("purchase_rate") or 0.0),
                "net_rate": float(batch_raw.get("net_rate") or 0.0),
                "stock_qty": fmt["stock_qty"],
                "pack_factor": fmt["pack_factor"],
                "full_packs": fmt["full_packs"],
                "remainder_loose": fmt["remainder_loose"],
                "pack_qty_decimal": fmt["pack_qty_decimal"],
                "stock_display": fmt["display"],
                "is_recalled": bool(batch_raw.get("is_recalled") or 0),
                "recalled_at": str(batch_raw.get("recalled_at") or ""),
                "recalled_reason": str(batch_raw.get("recalled_reason") or ""),
                "recalled_by": str(batch_raw.get("recalled_by") or ""),
            }

            # Purchase sources
            pur_rows = conn.execute(
                """
                SELECT
                    pi.id AS purchase_invoice_id,
                    pi.supplier_id,
                    COALESCE(s.supplier_name, '') AS supplier_name,
                    COALESCE(s.contact_no, '') AS supplier_contact_no,
                    COALESCE(pi.invoice_no, '') AS invoice_no,
                    COALESCE(pi.voucher_no, '') AS voucher_no,
                    COALESCE(NULLIF(TRIM(pi.invoice_date), ''), pi.voucher_date, '') AS invoice_date,
                    COALESCE(pi.voucher_date, '') AS voucher_date,
                    COALESCE(pii.batch_no, '') AS batch_no,
                    COALESCE(pii.expiry, '') AS expiry,
                    COALESCE(NULLIF(TRIM(pii.pack_size), ''), ?) AS pack_size,
                    COALESCE(pii.pay_qty, 0.0) AS pay_qty,
                    COALESCE(pii.free_qty, 0.0) AS free_qty,
                    COALESCE(pii.rate, 0.0) AS rate,
                    COALESCE(pii.mrp, 0.0) AS mrp,
                    COALESCE(pii.discount, 0.0) AS discount,
                    COALESCE(pii.net_rate, 0.0) AS net_rate,
                    COALESCE(pii.purchase_rate, 0.0) AS purchase_rate,
                    COALESCE(pii.amount, 0.0) AS amount
                FROM purchase_invoice_items pii
                INNER JOIN purchase_invoices pi ON pi.id = pii.purchase_invoice_id
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                WHERE pii.item_id = ?
                  AND UPPER(TRIM(pii.batch_no)) = UPPER(TRIM(?))
                ORDER BY COALESCE(NULLIF(TRIM(pi.invoice_date), ''), pi.voucher_date) ASC,
                         pi.id ASC, pii.id ASC
                """,
                (eff_pack, eff_item_id, batch_no),
            ).fetchall()

            purchase_sources: list[dict[str, Any]] = []
            tot_pay = 0.0
            tot_free = 0.0
            tot_pur_loose = 0.0
            for pr in pur_rows:
                pd = dict(pr)
                pf = float(pack_factor(pd.get("pack_size") or eff_pack))
                pay_q = float(pd["pay_qty"] or 0.0)
                free_q = float(pd["free_qty"] or 0.0)
                total_packs = pay_q + free_q
                loose_q = round(total_packs * pf, 4)
                pd["total_pack_qty"] = total_packs
                pd["total_loose_qty"] = loose_q
                pd["pack_factor"] = pf
                tot_pay += pay_q
                tot_free += free_q
                tot_pur_loose += loose_q
                purchase_sources.append(pd)

            # Check whether patient_addresses has contact_no column for walk-in mobile lookup
            has_pa_contact = _table_has_column(conn, "patient_addresses", "contact_no")
            if has_pa_contact:
                phone_sql = """
                    COALESCE(
                        NULLIF(TRIM(c.contact_no), ''),
                        (
                            SELECT TRIM(pa.contact_no)
                            FROM patient_addresses pa
                            WHERE UPPER(TRIM(pa.patient_name)) = UPPER(TRIM(si.patient_name))
                              AND pa.contact_no IS NOT NULL
                              AND TRIM(pa.contact_no) <> ''
                            ORDER BY pa.updated_at DESC, pa.id DESC
                            LIMIT 1
                        ),
                        ''
                    )
                """
            else:
                phone_sql = "COALESCE(TRIM(c.contact_no), '')"

            sale_rows = conn.execute(
                f"""
                SELECT
                    si.id AS sales_invoice_id,
                    COALESCE(si.bill_no, '') AS bill_no,
                    COALESCE(si.sale_date, '') AS sale_date,
                    COALESCE(si.sale_time, '') AS sale_time,
                    COALESCE(si.sale_type, '') AS sale_type,
                    COALESCE(si.patient_name, '') AS patient_name,
                    COALESCE(c.customer_name, '') AS customer_name,
                    {phone_sql} AS phone,
                    COALESCE(d.doctor_name, '') AS doctor_name,
                    COALESCE(sii.batch_no, '') AS batch_no,
                    COALESCE(sii.sale_qty, 0.0) AS sale_qty,
                    COALESCE(NULLIF(TRIM(sii.pack_size), ''), ?) AS pack_size,
                    COALESCE(sii.mrp, 0.0) AS mrp,
                    COALESCE(sii.discount_amount, 0.0) AS discount_amount,
                    COALESCE(sii.header_discount_share, 0.0) AS header_discount_share,
                    COALESCE(sii.amount, 0.0) AS line_amount,
                    COALESCE(si.net_amount, 0.0) AS invoice_net_amount
                FROM sales_invoice_items sii
                INNER JOIN sales_invoices si ON si.id = sii.sales_invoice_id
                LEFT JOIN customers c ON c.id = si.customer_id
                LEFT JOIN doctors d ON d.id = si.doctor_id
                WHERE sii.item_id = ?
                  AND (
                      sii.stock_batch_id = ?
                      OR UPPER(TRIM(sii.batch_no)) = UPPER(TRIM(?))
                  )
                ORDER BY si.sale_date DESC, si.sale_time DESC, si.id DESC, sii.id DESC
                """,
                (eff_pack, eff_item_id, batch_id, batch_no),
            ).fetchall()

            sales_bills: list[dict[str, Any]] = []
            tot_sold = 0.0
            tot_sale_amt = 0.0
            bill_ids: set[int] = set()
            patients: set[str] = set()
            unit_name = str(item_info.get("unit_name") or "").strip()

            for sr in sale_rows:
                sd = dict(sr)
                bill_no_val = str(sd.get("bill_no") or "").strip()
                sd["display_bill_no"] = bill_no_val if bill_no_val else "(Blank)"
                sd["mobile"] = sd["phone"]
                qty_val = float(sd["sale_qty"] or 0.0)
                line_net = round(
                    float(sd["line_amount"] or 0.0) - float(sd["header_discount_share"] or 0.0),
                    2,
                )
                sd["net_amount"] = line_net
                sd["unit_name"] = unit_name
                sd["qty_display"] = (
                    f"{_fmt_qty(qty_val)} {unit_name}".strip()
                    if unit_name
                    else _fmt_qty(qty_val)
                )
                tot_sold += qty_val
                tot_sale_amt += line_net
                bill_ids.add(int(sd["sales_invoice_id"]))
                pat_key = (
                    str(sd.get("patient_name") or "").strip().upper()
                    or str(sd.get("customer_name") or "").strip().upper()
                )
                if pat_key:
                    patients.add(pat_key)
                sales_bills.append(sd)

            audit_rows = conn.execute(
                """
                SELECT id, user_name, user_role, event_time, module,
                       doc_id, doc_no, action, old_amount, new_amount, reason
                FROM bill_audit_log
                WHERE UPPER(module) = 'STOCK_BATCH' AND doc_id = ?
                ORDER BY event_time DESC, id DESC
                """,
                (batch_id,),
            ).fetchall()

            return {
                "item": item_info,
                "batch": batch_info,
                "purchase_sources": purchase_sources,
                "sales_bills": sales_bills,
                "summary": {
                    "current_stock_qty": batch_info["stock_qty"],
                    "current_stock_display": batch_info["stock_display"],
                    "total_purchased_pay_qty": round(tot_pay, 4),
                    "total_purchased_free_qty": round(tot_free, 4),
                    "total_purchased_loose_qty": round(tot_pur_loose, 4),
                    "purchase_source_count": len(purchase_sources),
                    "total_sold_qty": round(tot_sold, 4),
                    "total_sales_amount": round(tot_sale_amt, 2),
                    "bill_count": len(bill_ids),
                    "sale_row_count": len(sales_bills),
                    "unique_patient_count": len(patients),
                },
                "audit_history": [dict(r) for r in audit_rows],
            }
        finally:
            conn.close()

    @staticmethod
    def mark_batch_recalled(
        batch_id: int,
        reason: str,
        actor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Mark a stock batch as recalled and write an immutable audit log entry."""
        _require_mark_permission(actor)
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise ValueError("Recall reason is required.")

        user_name, _user_role = AuditLogDAO.resolve_actor(actor)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            ensure_recall_schema(cur)
            AuditLogDAO.ensure_schema(cur)

            row = cur.execute(
                """
                SELECT sb.id, sb.item_id, sb.batch_no, sb.stock_qty,
                       COALESCE(i.item_name, '') AS item_name
                FROM stock_batches sb
                LEFT JOIN items i ON i.id = sb.item_id
                WHERE sb.id = ?
                """,
                (int(batch_id),),
            ).fetchone()
            if row is None:
                raise ValueError(f"Stock batch id {batch_id} not found.")

            cur.execute(
                """
                UPDATE stock_batches
                SET is_recalled = 1,
                    recalled_at = ?,
                    recalled_reason = ?,
                    recalled_by = ?
                WHERE id = ?
                """,
                (now_str, clean_reason, user_name, int(batch_id)),
            )

            item_name = str(row["item_name"] or "").strip()
            batch_no = str(row["batch_no"] or "").strip()
            stock_qty = float(row["stock_qty"] or 0.0)
            audit_reason = f"[{item_name}] {clean_reason}" if item_name else clean_reason
            AuditLogDAO.record(
                module="STOCK_BATCH",
                doc_id=int(batch_id),
                doc_no=batch_no,
                action="RECALL",
                old_amount=stock_qty,
                new_amount=stock_qty,
                reason=audit_reason,
                actor=actor,
                event_time=now_str,
                cur=cur,
            )

            updated = dict(
                cur.execute("SELECT * FROM stock_batches WHERE id = ?", (int(batch_id),)).fetchone()
            )
            conn.commit()
            updated["is_recalled"] = bool(updated.get("is_recalled"))
            return updated
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def unmark_batch_recalled(
        batch_id: int,
        reason: str,
        actor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Clear recall flag on a batch (Owner/ADMIN only + reason + audit log)."""
        _require_unmark_permission(actor)
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise ValueError("Reason is required to clear a batch recall.")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            ensure_recall_schema(cur)
            AuditLogDAO.ensure_schema(cur)

            row = cur.execute(
                """
                SELECT sb.id, sb.item_id, sb.batch_no, sb.stock_qty,
                       COALESCE(sb.recalled_reason, '') AS prev_reason,
                       COALESCE(i.item_name, '') AS item_name
                FROM stock_batches sb
                LEFT JOIN items i ON i.id = sb.item_id
                WHERE sb.id = ?
                """,
                (int(batch_id),),
            ).fetchone()
            if row is None:
                raise ValueError(f"Stock batch id {batch_id} not found.")

            cur.execute(
                """
                UPDATE stock_batches
                SET is_recalled = 0,
                    recalled_at = '',
                    recalled_reason = '',
                    recalled_by = ''
                WHERE id = ?
                """,
                (int(batch_id),),
            )

            item_name = str(row["item_name"] or "").strip()
            batch_no = str(row["batch_no"] or "").strip()
            stock_qty = float(row["stock_qty"] or 0.0)
            audit_reason = f"[{item_name}] Cleared recall: {clean_reason}" if item_name else f"Cleared recall: {clean_reason}"
            AuditLogDAO.record(
                module="STOCK_BATCH",
                doc_id=int(batch_id),
                doc_no=batch_no,
                action="UNRECALL",
                old_amount=stock_qty,
                new_amount=stock_qty,
                reason=audit_reason,
                actor=actor,
                event_time=now_str,
                cur=cur,
            )

            updated = dict(
                cur.execute("SELECT * FROM stock_batches WHERE id = ?", (int(batch_id),)).fetchone()
            )
            conn.commit()
            updated["is_recalled"] = bool(updated.get("is_recalled"))
            return updated
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def export_to_csv(report: dict[str, Any], file_path: str) -> str:
        """Export a batch recall report to UTF-8 CSV (with BOM for Excel)."""
        item = report.get("item", {})
        batch = report.get("batch", {})
        summary = report.get("summary", {})
        purchases = report.get("purchase_sources", [])
        sales = report.get("sales_bills", [])

        status = "RECALLED" if batch.get("is_recalled") else "ACTIVE"
        with open(file_path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["MEDICINE RECALL REPORT"])
            w.writerow(["Generated At", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
            w.writerow([])

            w.writerow(["BATCH SUMMARY"])
            w.writerow(["Field", "Value"])
            w.writerow(["Item Name", item.get("item_name", "")])
            w.writerow(["Company", item.get("company_name", "")])
            w.writerow(["Batch No", batch.get("batch_no", "")])
            w.writerow(["Expiry", batch.get("expiry", "")])
            w.writerow(["Pack Size", batch.get("pack_size", "")])
            w.writerow(["MRP", f"{float(batch.get('mrp') or 0.0):.2f}"])
            w.writerow(["Current Stock Qty (Loose)", _fmt_qty(batch.get("stock_qty", 0.0))])
            w.writerow(["Current Stock Display", batch.get("stock_display", "")])
            w.writerow(["Recall Status", status])
            if batch.get("is_recalled"):
                w.writerow(["Recalled At", batch.get("recalled_at", "")])
                w.writerow(["Recalled By", batch.get("recalled_by", "")])
                w.writerow(["Recall Reason", batch.get("recalled_reason", "")])
            w.writerow(["Total Purchased (Pay Packs)", _fmt_qty(summary.get("total_purchased_pay_qty", 0.0))])
            w.writerow(["Total Purchased (Free Packs)", _fmt_qty(summary.get("total_purchased_free_qty", 0.0))])
            w.writerow(["Total Purchased (Loose)", _fmt_qty(summary.get("total_purchased_loose_qty", 0.0))])
            w.writerow(["Total Sold Qty (Loose)", _fmt_qty(summary.get("total_sold_qty", 0.0))])
            w.writerow(["Total Sales Amount", f"{float(summary.get('total_sales_amount') or 0.0):.2f}"])
            w.writerow(["Bills Affected", summary.get("bill_count", 0)])
            w.writerow(["Unique Patients", summary.get("unique_patient_count", 0)])
            w.writerow([])

            w.writerow(["PURCHASE SOURCES"])
            w.writerow([
                "Supplier", "Supplier Phone", "Invoice No", "Voucher No",
                "Invoice Date", "Batch No", "Pay Qty (Packs)", "Free Qty (Packs)",
                "Loose Qty", "Rate", "Net Rate", "Amount",
            ])
            for p in purchases:
                w.writerow([
                    p.get("supplier_name", ""),
                    p.get("supplier_contact_no", ""),
                    p.get("invoice_no", ""),
                    p.get("voucher_no", ""),
                    p.get("invoice_date", ""),
                    p.get("batch_no", ""),
                    _fmt_qty(p.get("pay_qty", 0.0)),
                    _fmt_qty(p.get("free_qty", 0.0)),
                    _fmt_qty(p.get("total_loose_qty", 0.0)),
                    f"{float(p.get('rate') or 0.0):.2f}",
                    f"{float(p.get('net_rate') or 0.0):.2f}",
                    f"{float(p.get('amount') or 0.0):.2f}",
                ])
            if not purchases:
                w.writerow(["No purchase records found for this batch."])
            w.writerow([])

            w.writerow(["SALES / PATIENT BILLS"])
            w.writerow([
                "Sale Date", "Sale Time", "Bill No", "Patient Name",
                "Customer Name", "Phone / Mobile", "Doctor", "Qty Sold",
                "Unit / Pack", "MRP", "Net Amount",
            ])
            for s in sales:
                w.writerow([
                    s.get("sale_date", ""),
                    s.get("sale_time", ""),
                    s.get("display_bill_no", s.get("bill_no", "")),
                    s.get("patient_name", ""),
                    s.get("customer_name", ""),
                    s.get("phone", ""),
                    s.get("doctor_name", ""),
                    _fmt_qty(s.get("sale_qty", 0.0)),
                    s.get("pack_size", "") or s.get("unit_name", ""),
                    f"{float(s.get('mrp') or 0.0):.2f}",
                    f"{float(s.get('net_amount') or 0.0):.2f}",
                ])
            if not sales:
                w.writerow(["No sales bills found for this batch."])
        return file_path

    @staticmethod
    def export_to_excel(report: dict[str, Any], file_path: str) -> str:
        """Export a batch recall report to ``.xlsx`` via ``openpyxl``."""
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill

        item = report.get("item", {})
        batch = report.get("batch", {})
        summary = report.get("summary", {})
        purchases = report.get("purchase_sources", [])
        sales = report.get("sales_bills", [])

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Recall Report"

        title_font = Font(bold=True, size=14, color="FFFFFF")
        section_font = Font(bold=True, size=11, color="FFFFFF")
        header_font = Font(bold=True, size=10)
        bold_font = Font(bold=True, size=10)
        recalled = bool(batch.get("is_recalled"))

        title_fill = PatternFill("solid", fgColor="B91C1C" if recalled else "1D4ED8")
        section_fill = PatternFill("solid", fgColor="334155")
        header_fill = PatternFill("solid", fgColor="E2E8F0")
        recall_fill = PatternFill("solid", fgColor="FEE2E2")

        status = "RECALLED" if recalled else "ACTIVE"
        ws.merge_cells("A1:K1")
        title_cell = ws["A1"]
        title_cell.value = (
            f"MEDICINE RECALL REPORT — {item.get('item_name', '')} | "
            f"Batch: {batch.get('batch_no', '')} [{status}]"
        )
        title_cell.font = title_font
        title_cell.fill = title_fill
        title_cell.alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[1].height = 24

        row_idx = 3
        ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=4)
        sc = ws.cell(row=row_idx, column=1, value="BATCH SUMMARY")
        sc.font = section_font
        sc.fill = section_fill
        row_idx += 1

        summary_rows = [
            ("Item Name", item.get("item_name", "")),
            ("Company", item.get("company_name", "")),
            ("Batch No", batch.get("batch_no", "")),
            ("Expiry", batch.get("expiry", "")),
            ("Pack Size", batch.get("pack_size", "")),
            ("MRP", round(float(batch.get("mrp") or 0.0), 2)),
            ("Current Stock Qty (Loose)", float(batch.get("stock_qty") or 0.0)),
            ("Current Stock Display", batch.get("stock_display", "")),
            ("Recall Status", status),
        ]
        if recalled:
            summary_rows.extend([
                ("Recalled At", batch.get("recalled_at", "")),
                ("Recalled By", batch.get("recalled_by", "")),
                ("Recall Reason", batch.get("recalled_reason", "")),
            ])
        summary_rows.extend([
            ("Total Purchased (Pay Packs)", float(summary.get("total_purchased_pay_qty") or 0.0)),
            ("Total Purchased (Free Packs)", float(summary.get("total_purchased_free_qty") or 0.0)),
            ("Total Purchased (Loose)", float(summary.get("total_purchased_loose_qty") or 0.0)),
            ("Total Sold Qty (Loose)", float(summary.get("total_sold_qty") or 0.0)),
            ("Total Sales Amount", round(float(summary.get("total_sales_amount") or 0.0), 2)),
            ("Bills Affected", int(summary.get("bill_count") or 0)),
            ("Unique Patients", int(summary.get("unique_patient_count") or 0)),
        ])

        for label, value in summary_rows:
            c1 = ws.cell(row=row_idx, column=1, value=label)
            c2 = ws.cell(row=row_idx, column=2, value=value)
            c1.font = bold_font
            if recalled and label in ("Recall Status", "Recall Reason"):
                c1.fill = recall_fill
                c2.fill = recall_fill
                c2.font = bold_font
            row_idx += 1

        row_idx += 1
        pur_headers = [
            "Supplier", "Supplier Phone", "Invoice No", "Voucher No",
            "Invoice Date", "Batch No", "Pay Qty (Packs)", "Free Qty (Packs)",
            "Loose Qty", "Rate", "Net Rate", "Amount",
        ]
        ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=len(pur_headers))
        pc = ws.cell(row=row_idx, column=1, value="PURCHASE SOURCES")
        pc.font = section_font
        pc.fill = section_fill
        row_idx += 1

        for col, h in enumerate(pur_headers, start=1):
            cell = ws.cell(row=row_idx, column=col, value=h)
            cell.font = header_font
            cell.fill = header_fill
        row_idx += 1

        for p in purchases:
            vals = [
                p.get("supplier_name", ""),
                p.get("supplier_contact_no", ""),
                p.get("invoice_no", ""),
                p.get("voucher_no", ""),
                p.get("invoice_date", ""),
                p.get("batch_no", ""),
                float(p.get("pay_qty") or 0.0),
                float(p.get("free_qty") or 0.0),
                float(p.get("total_loose_qty") or 0.0),
                round(float(p.get("rate") or 0.0), 2),
                round(float(p.get("net_rate") or 0.0), 2),
                round(float(p.get("amount") or 0.0), 2),
            ]
            for col, val in enumerate(vals, start=1):
                ws.cell(row=row_idx, column=col, value=val)
            row_idx += 1
        if not purchases:
            ws.cell(row=row_idx, column=1, value="No purchase records found for this batch.")
            row_idx += 1

        row_idx += 1
        sale_headers = [
            "Sale Date", "Sale Time", "Bill No", "Patient Name",
            "Customer Name", "Phone / Mobile", "Doctor", "Qty Sold",
            "Unit / Pack", "MRP", "Net Amount",
        ]
        ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=len(sale_headers))
        slc = ws.cell(row=row_idx, column=1, value="SALES / PATIENT BILLS")
        slc.font = section_font
        slc.fill = section_fill
        row_idx += 1

        for col, h in enumerate(sale_headers, start=1):
            cell = ws.cell(row=row_idx, column=col, value=h)
            cell.font = header_font
            cell.fill = header_fill
        row_idx += 1

        for s in sales:
            vals = [
                s.get("sale_date", ""),
                s.get("sale_time", ""),
                s.get("display_bill_no", s.get("bill_no", "")),
                s.get("patient_name", ""),
                s.get("customer_name", ""),
                s.get("phone", ""),
                s.get("doctor_name", ""),
                float(s.get("sale_qty") or 0.0),
                s.get("pack_size", "") or s.get("unit_name", ""),
                round(float(s.get("mrp") or 0.0), 2),
                round(float(s.get("net_amount") or 0.0), 2),
            ]
            for col, val in enumerate(vals, start=1):
                ws.cell(row=row_idx, column=col, value=val)
            row_idx += 1
        if not sales:
            ws.cell(row=row_idx, column=1, value="No sales bills found for this batch.")
            row_idx += 1

        # Tabular helper sheets for quick filtering
        ws_pur = wb.create_sheet("Purchase Sources")
        ws_pur.append(pur_headers)
        for col in range(1, len(pur_headers) + 1):
            c = ws_pur.cell(row=1, column=col)
            c.font = header_font
            c.fill = header_fill
        for p in purchases:
            ws_pur.append([
                p.get("supplier_name", ""),
                p.get("supplier_contact_no", ""),
                p.get("invoice_no", ""),
                p.get("voucher_no", ""),
                p.get("invoice_date", ""),
                p.get("batch_no", ""),
                float(p.get("pay_qty") or 0.0),
                float(p.get("free_qty") or 0.0),
                float(p.get("total_loose_qty") or 0.0),
                round(float(p.get("rate") or 0.0), 2),
                round(float(p.get("net_rate") or 0.0), 2),
                round(float(p.get("amount") or 0.0), 2),
            ])

        ws_sales = wb.create_sheet("Sold Bills")
        ws_sales.append(sale_headers)
        for col in range(1, len(sale_headers) + 1):
            c = ws_sales.cell(row=1, column=col)
            c.font = header_font
            c.fill = header_fill
        for s in sales:
            ws_sales.append([
                s.get("sale_date", ""),
                s.get("sale_time", ""),
                s.get("display_bill_no", s.get("bill_no", "")),
                s.get("patient_name", ""),
                s.get("customer_name", ""),
                s.get("phone", ""),
                s.get("doctor_name", ""),
                float(s.get("sale_qty") or 0.0),
                s.get("pack_size", "") or s.get("unit_name", ""),
                round(float(s.get("mrp") or 0.0), 2),
                round(float(s.get("net_amount") or 0.0), 2),
            ])

        # Auto-fit column widths conservatively across sheets
        for sheet in (ws, ws_pur, ws_sales):
            for col_cells in sheet.columns:
                max_len = 10
                col_letter = openpyxl.utils.get_column_letter(col_cells[0].column)
                for cell in col_cells:
                    if cell.value is not None and not isinstance(cell, openpyxl.cell.cell.MergedCell):
                        max_len = max(max_len, len(str(cell.value)))
                sheet.column_dimensions[col_letter].width = min(max_len + 3, 42)

        wb.save(file_path)
        return file_path


def get_batch_recall_report(
    item_id: int | None,
    batch_no_or_batch_id: int | str,
) -> dict[str, Any]:
    return RecallReportDAO.get_batch_recall_report(item_id, batch_no_or_batch_id)


def mark_batch_recalled(
    batch_id: int,
    reason: str,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return RecallReportDAO.mark_batch_recalled(batch_id, reason, actor=actor)


def unmark_batch_recalled(
    batch_id: int,
    reason: str,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return RecallReportDAO.unmark_batch_recalled(batch_id, reason, actor=actor)


__all__ = [
    "RecallReportDAO",
    "ensure_recall_schema",
    "format_stock_display",
    "get_batch_recall_report",
    "mark_batch_recalled",
    "unmark_batch_recalled",
]
