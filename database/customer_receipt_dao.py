from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import sqlite3
from typing import Optional, List

from database.connection import get_connection
from database.accounting_posting import (
    SOURCE_CUSTOMER_RECEIPT,
    posting_engine,
)
from database.payment_split import has_recorded_split

_EPS = 0.0001
_ZERO = Decimal("0.00")


def _r2(val: float | int | str | Decimal | None) -> float:
    """Round a monetary amount half-up to 2 decimal places."""
    if val is None or val == "":
        return 0.0
    return float(Decimal(str(float(val))).quantize(_ZERO, rounding=ROUND_HALF_UP))


def _bill_credit_due(row: sqlite3.Row | dict) -> float:
    """Return the credit portion due on a sales invoice row.

    Respects Item 5 multi-payment split columns: when any split column is
    non-NULL, uses ``credit_amount`` (NOT full ``net_amount``). Falls back to
    legacy ``net_amount - paid_amount`` when all split columns are NULL.
    """
    if has_recorded_split(row):
        return max(0.0, _r2(row["credit_amount"] or 0.0))
    net = float(row["net_amount"] or 0.0)
    paid = float(row["paid_amount"] or 0.0)
    return max(0.0, _r2(net - paid))


class CustomerReceiptDAO:

    # ── helpers ────────────────────────────────────────────────────────
    @staticmethod
    def generate_next_voucher_no(
        conn: sqlite3.Connection | sqlite3.Cursor | None = None,
        transaction_date: str | None = None,
    ) -> str:
        should_close = False
        if conn is None:
            conn = get_connection()
            should_close = True
        try:
            from database import financial_year

            fy_name = financial_year.resolve_fy_name(
                conn, transaction_date=transaction_date
            )
            prefix = f"{fy_name}-CR-" if fy_name else "CR-"
            return financial_year.next_fy_sequence_number(
                conn,
                "customer_receipts",
                "voucher_no",
                prefix,
                width=4,
            )
        finally:
            if should_close:
                conn.close()

    # ── read ───────────────────────────────────────────────────────────
    @staticmethod
    def get_all() -> List[dict]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT cr.id, cr.voucher_no, cr.receipt_date, cr.receipt_time,
                       cr.customer_id, c.customer_name,
                       cr.receipt_mode, cr.amount, cr.advance_amount,
                       cr.reference_no, cr.remarks
                FROM customer_receipts cr
                LEFT JOIN customers c ON c.id = cr.customer_id
                ORDER BY cr.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(receipt_id: int) -> Optional[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT cr.id, cr.voucher_no, cr.receipt_date, cr.receipt_time,
                       cr.customer_id, c.customer_name,
                       cr.receipt_mode, cr.amount, cr.advance_amount,
                       cr.reference_no, cr.remarks
                FROM customer_receipts cr
                LEFT JOIN customers c ON c.id = cr.customer_id
                WHERE cr.id = ?
                """,
                (receipt_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_all_filtered(
        date_from: str = "",
        date_to: str = "",
        customer_id: Optional[int] = None,
    ) -> List[dict]:
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []
            if date_from:
                clauses.append("cr.receipt_date >= ?")
                params.append(date_from)
            if date_to:
                clauses.append("cr.receipt_date <= ?")
                params.append(date_to)
            if customer_id is not None:
                clauses.append("cr.customer_id = ?")
                params.append(customer_id)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            sql = f"""
                SELECT cr.id, cr.voucher_no, cr.receipt_date, cr.receipt_time,
                       cr.customer_id, c.customer_name,
                       cr.receipt_mode, cr.amount, cr.advance_amount,
                       cr.reference_no, cr.remarks
                FROM customer_receipts cr
                LEFT JOIN customers c ON c.id = cr.customer_id
                {where}
                ORDER BY cr.id DESC
            """
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_customer_balance(customer_id: int) -> float:
        """Calculate outstanding balance for a customer.

        Reads from linked ledger (authoritative accounting balance) when available.
        Falls back to transaction calculation if unlinked.
        """
        conn = get_connection()
        try:
            cust = conn.execute(
                "SELECT ledger_id FROM customers WHERE id = ?",
                (customer_id,),
            ).fetchone()
            if cust and cust["ledger_id"]:
                from database.ledger_dao import LedgerDAO
                bal_dict = LedgerDAO.get_balance(cust["ledger_id"])
                cb = round(bal_dict.get("closing_balance", 0.0), 2)
                return -cb if bal_dict.get("closing_balance_type") == "Credit" else cb

            cur = conn.execute(
                "SELECT COALESCE(SUM(net_amount), 0) FROM sales_invoices WHERE customer_id = ?",
                (customer_id,),
            )
            total_sales = cur.fetchone()[0]

            cur = conn.execute(
                "SELECT COALESCE(SUM(total_amount), 0) FROM credit_notes WHERE customer_id = ?",
                (customer_id,),
            )
            total_credit_notes = cur.fetchone()[0]

            cur = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM customer_receipts WHERE customer_id = ?",
                (customer_id,),
            )
            total_receipts = cur.fetchone()[0]

            balance = total_sales - total_credit_notes - total_receipts
            return round(balance, 2)
        finally:
            conn.close()

    # ── sales bill allocations & outstanding balance ──────────────────
    @staticmethod
    def _get_outstanding_bills_cur(
        cur: sqlite3.Connection | sqlite3.Cursor,
        customer_id: int,
        exclude_receipt_id: Optional[int] = None,
    ) -> List[dict]:
        """Compute outstanding credit bills for a customer using an open cursor.

        Ordered by sale_date ASC, id ASC (FIFO order).
        - Uses ``credit_amount`` for Item 5 multi-payment split bills (when any
          split column is non-NULL), falling back to ``net_amount - paid_amount``
          for legacy rows where all split columns are NULL.
        - Subtracts both ``customer_receipt_allocations`` and explicit
          ``customer_advance_applications`` applied to each bill.
        - Legacy unallocated pool applies ONLY to legacy receipts where
          ``advance_amount IS NULL``, so tracked Customer Advances are never
          silently swallowed against future bills.
        """
        sql = """
            SELECT si.id, si.bill_no, si.sale_date, si.sale_time,
                   si.sale_type, si.net_amount, si.paid_amount,
                   si.cash_amount, si.upi_amount, si.card_amount, si.credit_amount,
                   COALESCE((
                       SELECT SUM(cra.allocated_amount)
                       FROM customer_receipt_allocations cra
                       WHERE cra.sales_invoice_id = si.id
                         AND (cra.customer_receipt_id != ? OR ? IS NULL)
                   ), 0.0) AS prior_allocated,
                   COALESCE((
                       SELECT SUM(caa.applied_amount)
                       FROM customer_advance_applications caa
                       WHERE caa.sales_invoice_id = si.id
                   ), 0.0) AS advance_applied
            FROM sales_invoices si
            WHERE si.customer_id = ?
            ORDER BY si.sale_date ASC, si.id ASC
        """
        rows = cur.execute(
            sql, (exclude_receipt_id, exclude_receipt_id, customer_id)
        ).fetchall()

        # Only legacy receipts (advance_amount IS NULL) feed the implicit pool.
        if exclude_receipt_id is not None:
            legacy_receipts = float(cur.execute(
                "SELECT COALESCE(SUM(amount), 0.0) FROM customer_receipts "
                "WHERE customer_id = ? AND advance_amount IS NULL AND id != ?",
                (customer_id, exclude_receipt_id),
            ).fetchone()[0] or 0.0)
            legacy_allocated = float(cur.execute(
                """SELECT COALESCE(SUM(cra.allocated_amount), 0.0)
                   FROM customer_receipt_allocations cra
                   JOIN customer_receipts cr ON cr.id = cra.customer_receipt_id
                   WHERE cr.customer_id = ? AND cr.advance_amount IS NULL AND cr.id != ?""",
                (customer_id, exclude_receipt_id),
            ).fetchone()[0] or 0.0)
        else:
            legacy_receipts = float(cur.execute(
                "SELECT COALESCE(SUM(amount), 0.0) FROM customer_receipts "
                "WHERE customer_id = ? AND advance_amount IS NULL",
                (customer_id,),
            ).fetchone()[0] or 0.0)
            legacy_allocated = float(cur.execute(
                """SELECT COALESCE(SUM(cra.allocated_amount), 0.0)
                   FROM customer_receipt_allocations cra
                   JOIN customer_receipts cr ON cr.id = cra.customer_receipt_id
                   WHERE cr.customer_id = ? AND cr.advance_amount IS NULL""",
                (customer_id,),
            ).fetchone()[0] or 0.0)

        legacy_pool = _r2(max(0.0, legacy_receipts - legacy_allocated))

        results: List[dict] = []
        for r in rows:
            net = float(r["net_amount"] or 0.0)
            init_paid = float(r["paid_amount"] or 0.0)
            credit_due = _bill_credit_due(r)
            prior = _r2(r["prior_allocated"] or 0.0)
            adv_applied = _r2(r["advance_applied"] or 0.0)
            outstanding = _r2(credit_due - prior - adv_applied)

            # Distribute unallocated legacy receipts FIFO
            if outstanding > _EPS and legacy_pool > _EPS:
                reduction = _r2(min(outstanding, legacy_pool))
                outstanding = _r2(outstanding - reduction)
                legacy_pool = _r2(legacy_pool - reduction)

            current_alloc = 0.0
            if exclude_receipt_id is not None:
                row_alloc = cur.execute(
                    "SELECT allocated_amount FROM customer_receipt_allocations "
                    "WHERE customer_receipt_id = ? AND sales_invoice_id = ?",
                    (exclude_receipt_id, r["id"]),
                ).fetchone()
                if row_alloc:
                    current_alloc = _r2(row_alloc[0] or 0.0)

            if outstanding > _EPS or current_alloc > _EPS:
                results.append({
                    "id": r["id"],
                    "bill_no": r["bill_no"],
                    "sale_date": r["sale_date"],
                    "sale_time": r["sale_time"] or "",
                    "sale_type": r["sale_type"] or "Credit",
                    "bill_amount": _r2(net),
                    "credit_amount": credit_due,
                    "is_split": bool(has_recorded_split(r)),
                    "paid_initial": _r2(init_paid),
                    "prior_allocated": prior,
                    "advance_applied": adv_applied,
                    "outstanding_balance": max(0.0, outstanding),
                    "current_allocated": current_alloc,
                })
        return results

    @staticmethod
    def get_outstanding_bills(
        customer_id: int,
        exclude_receipt_id: Optional[int] = None,
    ) -> List[dict]:
        """Fetch all sales bills for customer with remaining unpaid credit balance.

        Ordered by sale_date ASC, id ASC (FIFO order).
        """
        conn = get_connection()
        try:
            return CustomerReceiptDAO._get_outstanding_bills_cur(
                conn, customer_id, exclude_receipt_id=exclude_receipt_id
            )
        finally:
            conn.close()

    @staticmethod
    def calculate_fifo_allocation(
        bills: List[dict],
        receipt_amount: float,
    ) -> List[dict]:
        """Allocate receipt_amount across bills in FIFO order."""
        rem = _r2(max(0.0, float(receipt_amount or 0.0)))
        allocations: List[dict] = []
        for bill in bills:
            out = _r2(max(0.0, float(bill["outstanding_balance"])))
            alloc = _r2(min(out, rem))
            rem = _r2(rem - alloc)
            remaining_bal = _r2(max(0.0, out - alloc))
            allocations.append({
                "sales_invoice_id": bill["id"],
                "allocated_amount": alloc,
                "remaining_balance": remaining_bal,
            })
        return allocations

    @staticmethod
    def _validate_and_normalize_allocations(
        cur: sqlite3.Connection | sqlite3.Cursor,
        customer_id: int,
        receipt_amount: float,
        allocations: List[dict],
        exclude_receipt_id: Optional[int] = None,
    ) -> tuple[List[dict], float]:
        """Validate manual allocations against bill dues and receipt amount.

        Returns ``(normalized_allocations, advance_amount)``.
        Raises ``ValueError`` on negative amounts, foreign bills, duplicate
        over-allocation, per-bill over-allocation, or sum exceeding receipt amount.
        """
        outstanding_bills = CustomerReceiptDAO._get_outstanding_bills_cur(
            cur, customer_id, exclude_receipt_id=exclude_receipt_id
        )
        bill_map = {b["id"]: b for b in outstanding_bills}

        aggregated: dict[int, float] = {}
        discounts: dict[int, float] = {}
        order: list[int] = []

        for alloc in allocations:
            raw_amt = float(alloc.get("allocated_amount", 0.0) or 0.0)
            raw_disc = float(alloc.get("discount_amount", 0.0) or 0.0)
            if raw_amt < -_EPS:
                raise ValueError("Allocated amount cannot be negative.")
            if raw_disc < -_EPS:
                raise ValueError("Discount amount cannot be negative.")
            amt = _r2(max(0.0, raw_amt))
            disc = _r2(max(0.0, raw_disc))
            if amt <= _EPS:
                continue
            sid = int(alloc["sales_invoice_id"])
            if sid not in aggregated:
                order.append(sid)
                aggregated[sid] = 0.0
                discounts[sid] = 0.0
            aggregated[sid] = _r2(aggregated[sid] + amt)
            discounts[sid] = _r2(discounts[sid] + disc)

        total_allocated = 0.0
        normalized: List[dict] = []
        for sid in order:
            alloc_amt = aggregated[sid]
            bill = bill_map.get(sid)
            if bill is None:
                inv = cur.execute(
                    "SELECT id, bill_no, customer_id FROM sales_invoices WHERE id = ?",
                    (sid,),
                ).fetchone()
                if inv is None:
                    raise ValueError(f"Sales bill ID {sid} does not exist.")
                if inv["customer_id"] != customer_id:
                    raise ValueError(
                        f"Sales bill '{inv['bill_no']}' does not belong to this customer."
                    )
                raise ValueError(
                    f"Sales bill '{inv['bill_no']}' has no remaining unpaid credit balance "
                    f"(cannot allocate ₹{alloc_amt:,.2f})."
                )
            due = _r2(bill["outstanding_balance"])
            if alloc_amt > due + _EPS:
                raise ValueError(
                    f"Allocation ₹{alloc_amt:,.2f} for bill '{bill['bill_no']}' exceeds "
                    f"remaining due ₹{due:,.2f}."
                )
            total_allocated = _r2(total_allocated + alloc_amt)
            normalized.append({
                "sales_invoice_id": sid,
                "allocated_amount": alloc_amt,
                "discount_amount": discounts[sid],
            })

        receipt_amt_r = _r2(receipt_amount)
        if total_allocated > receipt_amt_r + _EPS:
            raise ValueError(
                f"Total allocated (₹{total_allocated:,.2f}) exceeds receipt amount "
                f"(₹{receipt_amt_r:,.2f})."
            )

        advance_amount = _r2(max(0.0, receipt_amt_r - total_allocated))
        return normalized, advance_amount

    @staticmethod
    def get_receipt_allocations(receipt_id: int) -> List[dict]:
        """Fetch allocations for a receipt enriched with historical bill_due & balance_left."""
        conn = get_connection()
        try:
            rc = conn.execute(
                "SELECT id, receipt_date FROM customer_receipts WHERE id = ?",
                (receipt_id,),
            ).fetchone()
            if not rc:
                return []
            rc_date = rc["receipt_date"] or ""

            sql = """
                SELECT cra.id, cra.customer_receipt_id, cra.sales_invoice_id,
                       cra.allocated_amount, cra.discount_amount,
                       si.bill_no, si.sale_date, si.net_amount, si.paid_amount,
                       si.cash_amount, si.upi_amount, si.card_amount, si.credit_amount,
                       COALESCE((
                           SELECT SUM(cra2.allocated_amount)
                           FROM customer_receipt_allocations cra2
                           JOIN customer_receipts cr2 ON cr2.id = cra2.customer_receipt_id
                           WHERE cra2.sales_invoice_id = si.id
                             AND (
                                 cr2.receipt_date < ?
                                 OR (cr2.receipt_date = ? AND cr2.id < ?)
                             )
                       ), 0.0) AS prior_before,
                       COALESCE((
                           SELECT SUM(caa.applied_amount)
                           FROM customer_advance_applications caa
                           WHERE caa.sales_invoice_id = si.id
                             AND (
                                 caa.applied_date < ?
                                 OR (caa.applied_date = ? AND caa.customer_receipt_id < ?)
                             )
                       ), 0.0) AS adv_before
                FROM customer_receipt_allocations cra
                JOIN sales_invoices si ON si.id = cra.sales_invoice_id
                WHERE cra.customer_receipt_id = ?
                ORDER BY cra.id ASC
            """
            rows = conn.execute(
                sql,
                (rc_date, rc_date, receipt_id, rc_date, rc_date, receipt_id, receipt_id),
            ).fetchall()

            results: List[dict] = []
            for r in rows:
                credit_due = _bill_credit_due(r)
                bill_due = _r2(
                    max(0.0, credit_due - float(r["prior_before"] or 0.0) - float(r["adv_before"] or 0.0))
                )
                alloc_amt = _r2(r["allocated_amount"] or 0.0)
                balance_left = _r2(max(0.0, bill_due - alloc_amt))
                d = {
                    "id": r["id"],
                    "customer_receipt_id": r["customer_receipt_id"],
                    "sales_invoice_id": r["sales_invoice_id"],
                    "allocated_amount": alloc_amt,
                    "discount_amount": _r2(r["discount_amount"] or 0.0),
                    "bill_no": r["bill_no"],
                    "sale_date": r["sale_date"],
                    "net_amount": _r2(r["net_amount"] or 0.0),
                    "credit_amount": credit_due,
                    "bill_due": bill_due,
                    "balance_left": balance_left,
                }
                results.append(d)
            return results
        finally:
            conn.close()

    # ── customer advance tracking & application ───────────────────────
    @staticmethod
    def _get_customer_advance_entries_cur(
        cur: sqlite3.Connection | sqlite3.Cursor,
        customer_id: int,
        *,
        only_available: bool = True,
    ) -> List[dict]:
        rows = cur.execute(
            """
            SELECT cr.id AS receipt_id,
                   cr.voucher_no,
                   cr.receipt_date,
                   cr.receipt_mode,
                   COALESCE(cr.advance_amount, 0.0) AS advance_created,
                   COALESCE((
                       SELECT SUM(caa.applied_amount)
                       FROM customer_advance_applications caa
                       WHERE caa.customer_receipt_id = cr.id
                   ), 0.0) AS advance_applied
            FROM customer_receipts cr
            WHERE cr.customer_id = ?
              AND cr.advance_amount IS NOT NULL
              AND cr.advance_amount > 0
            ORDER BY cr.receipt_date ASC, cr.id ASC
            """,
            (customer_id,),
        ).fetchall()
        entries: List[dict] = []
        for r in rows:
            created = _r2(r["advance_created"] or 0.0)
            applied = _r2(r["advance_applied"] or 0.0)
            remaining = _r2(max(0.0, created - applied))
            if only_available and remaining <= _EPS:
                continue
            entries.append({
                "receipt_id": r["receipt_id"],
                "voucher_no": r["voucher_no"],
                "receipt_date": r["receipt_date"],
                "receipt_mode": r["receipt_mode"],
                "advance_created": created,
                "advance_applied": applied,
                "advance_remaining": remaining,
            })
        return entries

    @staticmethod
    def get_customer_advance_entries(
        customer_id: int,
        *,
        only_available: bool = True,
    ) -> List[dict]:
        """List customer receipt advance entries ordered FIFO."""
        conn = get_connection()
        try:
            return CustomerReceiptDAO._get_customer_advance_entries_cur(
                conn, customer_id, only_available=only_available
            )
        finally:
            conn.close()

    @staticmethod
    def get_customer_available_advance(customer_id: int) -> float:
        """Return total unapplied customer advance available for future bills."""
        entries = CustomerReceiptDAO.get_customer_advance_entries(
            customer_id, only_available=True
        )
        return _r2(sum(e["advance_remaining"] for e in entries))

    @staticmethod
    def get_advance_applications_for_receipt(receipt_id: int) -> List[dict]:
        """List all advance applications drawn from a specific customer receipt."""
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT caa.id, caa.customer_receipt_id, caa.customer_id,
                       caa.sales_invoice_id, caa.applied_amount,
                       caa.applied_date, caa.applied_time, caa.remarks,
                       si.bill_no, si.sale_date, si.net_amount
                FROM customer_advance_applications caa
                JOIN sales_invoices si ON si.id = caa.sales_invoice_id
                WHERE caa.customer_receipt_id = ?
                ORDER BY caa.applied_date ASC, caa.id ASC
                """,
                (receipt_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_advance_applications_for_customer(customer_id: int) -> List[dict]:
        """List all advance applications for a customer."""
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT caa.id, caa.customer_receipt_id, caa.customer_id,
                       caa.sales_invoice_id, caa.applied_amount,
                       caa.applied_date, caa.applied_time, caa.remarks,
                       cr.voucher_no, si.bill_no, si.sale_date, si.net_amount
                FROM customer_advance_applications caa
                JOIN customer_receipts cr ON cr.id = caa.customer_receipt_id
                JOIN sales_invoices si ON si.id = caa.sales_invoice_id
                WHERE caa.customer_id = ?
                ORDER BY caa.applied_date ASC, caa.id ASC
                """,
                (customer_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_receipt_advance_summary(receipt_id: int) -> dict:
        """Return advance created, applied out, remaining, and target bill list for a receipt."""
        conn = get_connection()
        try:
            rc = conn.execute(
                "SELECT advance_amount FROM customer_receipts WHERE id = ?",
                (receipt_id,),
            ).fetchone()
            if not rc:
                return {
                    "advance_created": 0.0,
                    "advance_applied_out": 0.0,
                    "advance_remaining": 0.0,
                    "applications": [],
                }
            adv_created = _r2(max(0.0, float(rc["advance_amount"] or 0.0)))
            rows = conn.execute(
                """
                SELECT caa.id, caa.sales_invoice_id, caa.applied_amount,
                       caa.applied_date, caa.applied_time, caa.remarks,
                       si.bill_no, si.sale_date
                FROM customer_advance_applications caa
                JOIN sales_invoices si ON si.id = caa.sales_invoice_id
                WHERE caa.customer_receipt_id = ?
                ORDER BY caa.applied_date ASC, caa.id ASC
                """,
                (receipt_id,),
            ).fetchall()
            apps = [dict(r) for r in rows]
            adv_applied_out = _r2(sum(float(a["applied_amount"] or 0.0) for a in apps))
            adv_remaining = _r2(max(0.0, adv_created - adv_applied_out))
            return {
                "advance_created": adv_created,
                "advance_applied_out": adv_applied_out,
                "advance_remaining": adv_remaining,
                "applications": apps,
            }
        finally:
            conn.close()

    @staticmethod
    def apply_customer_advance(
        customer_id: int,
        sales_invoice_id: int,
        amount: float,
        *,
        applied_date: str = "",
        applied_time: str = "",
        remarks: str = "",
        source_receipt_id: Optional[int] = None,
    ) -> List[int]:
        """Atomically apply available Customer Advance to an unpaid credit bill.

        Guarantees:
        - Runs inside ``BEGIN IMMEDIATE`` with row-level balance verification so
          an advance can only be used ONCE and NEVER double-applied or over-applied.
        - Never posts duplicate ledger entries: the full receipt amount (including
          advance) was already credited to the customer ledger when the original
          receipt was posted, keeping Trial Balance strictly balanced (Dr == Cr).
        """
        req_amt = _r2(amount)
        if req_amt <= _EPS:
            raise ValueError("Advance amount to apply must be greater than 0.")

        now = datetime.now()
        eff_date = applied_date.strip() if applied_date else now.strftime("%Y-%m-%d")
        eff_time = applied_time.strip() if applied_time else now.strftime("%H:%M")

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            # Verify target bill belongs to customer and check remaining due.
            inv = cur.execute(
                "SELECT id, bill_no, customer_id FROM sales_invoices WHERE id = ?",
                (sales_invoice_id,),
            ).fetchone()
            if inv is None:
                raise ValueError(f"Sales bill ID {sales_invoice_id} does not exist.")
            if inv["customer_id"] != customer_id:
                raise ValueError(
                    f"Sales bill '{inv['bill_no']}' does not belong to this customer."
                )

            bills = CustomerReceiptDAO._get_outstanding_bills_cur(cur, customer_id)
            target_bill = next((b for b in bills if b["id"] == sales_invoice_id), None)
            if target_bill is None or target_bill["outstanding_balance"] <= _EPS:
                raise ValueError(
                    f"Sales bill '{inv['bill_no']}' has no remaining unpaid credit balance."
                )
            bill_due = _r2(target_bill["outstanding_balance"])
            if req_amt > bill_due + _EPS:
                raise ValueError(
                    f"Advance application ₹{req_amt:,.2f} exceeds remaining due "
                    f"₹{bill_due:,.2f} on bill '{inv['bill_no']}'."
                )

            # Check available advance at receipt-row level inside the write lock.
            adv_entries = CustomerReceiptDAO._get_customer_advance_entries_cur(
                cur, customer_id, only_available=True
            )
            if source_receipt_id is not None:
                src_rc = cur.execute(
                    "SELECT id, voucher_no, customer_id, advance_amount "
                    "FROM customer_receipts WHERE id = ?",
                    (source_receipt_id,),
                ).fetchone()
                if src_rc is None:
                    raise ValueError(f"Source receipt ID {source_receipt_id} not found.")
                if src_rc["customer_id"] != customer_id:
                    raise ValueError(
                        f"Source receipt '{src_rc['voucher_no']}' does not belong to this customer."
                    )
                adv_entries = [e for e in adv_entries if e["receipt_id"] == source_receipt_id]

            total_available = _r2(sum(e["advance_remaining"] for e in adv_entries))
            if req_amt > total_available + _EPS:
                raise ValueError(
                    f"Insufficient customer advance available: requested ₹{req_amt:,.2f}, "
                    f"available ₹{total_available:,.2f}."
                )

            remaining_to_apply = req_amt
            inserted_ids: List[int] = []
            for entry in adv_entries:
                if remaining_to_apply <= _EPS:
                    break
                take = _r2(min(entry["advance_remaining"], remaining_to_apply))
                if take <= _EPS:
                    continue
                cur.execute(
                    """
                    INSERT INTO customer_advance_applications
                        (customer_receipt_id, customer_id, sales_invoice_id,
                         applied_amount, applied_date, applied_time, remarks)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry["receipt_id"],
                        customer_id,
                        sales_invoice_id,
                        take,
                        eff_date,
                        eff_time,
                        remarks.strip(),
                    ),
                )
                inserted_ids.append(cur.lastrowid)
                remaining_to_apply = _r2(remaining_to_apply - take)

            conn.commit()
            return inserted_ids
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def reverse_advance_application(application_id: int) -> bool:
        """Remove an advance application, restoring both the bill due and advance balance."""
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT id FROM customer_advance_applications WHERE id = ?",
                (application_id,),
            ).fetchone()
            if not row:
                raise ValueError(f"Advance application ID {application_id} not found.")
            cur.execute(
                "DELETE FROM customer_advance_applications WHERE id = ?",
                (application_id,),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── write (single transaction: source + accounting posting + allocations) ────────
    @staticmethod
    def insert_receipt(header: dict, allocations: Optional[List[dict]] = None) -> int:
        from database import financial_year

        amount = _r2(float(header.get("amount", 0.0) or 0.0))
        if amount <= 0:
            raise ValueError("Amount must be greater than 0.")
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            if allocations is None:
                # Default FIFO allocation (oldest unpaid credit bill first).
                outstanding_bills = CustomerReceiptDAO._get_outstanding_bills_cur(
                    cur, header["customer_id"]
                )
                fifo_allocs = (
                    CustomerReceiptDAO.calculate_fifo_allocation(outstanding_bills, amount)
                    if outstanding_bills
                    else []
                )
                effective_allocs = [
                    {
                        "sales_invoice_id": a["sales_invoice_id"],
                        "allocated_amount": a["allocated_amount"],
                        "discount_amount": 0.0,
                    }
                    for a in fifo_allocs
                    if a["allocated_amount"] > _EPS
                ]
                total_allocated = _r2(sum(a["allocated_amount"] for a in effective_allocs))
                advance_amount = _r2(max(0.0, amount - total_allocated))
            else:
                effective_allocs, advance_amount = (
                    CustomerReceiptDAO._validate_and_normalize_allocations(
                        cur, header["customer_id"], amount, allocations
                    )
                )

            def _do_insert(cand_vno: str) -> int:
                cur.execute(
                    """
                    INSERT INTO customer_receipts
                        (voucher_no, receipt_date, receipt_time, customer_id,
                         receipt_mode, amount, reference_no, remarks, advance_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand_vno,
                        header["receipt_date"],
                        header.get("receipt_time", ""),
                        header["customer_id"],
                        header.get("receipt_mode", "Cash"),
                        amount,
                        header.get("reference_no", ""),
                        header.get("remarks", ""),
                        advance_amount,
                    ),
                )
                return cur.lastrowid

            _voucher_no, receipt_id = financial_year.insert_with_number_retry(
                initial_number=header.get("voucher_no"),
                generate_fn=lambda: CustomerReceiptDAO.generate_next_voucher_no(
                    cur, transaction_date=header.get("receipt_date")
                ),
                insert_fn=_do_insert,
                column_name="voucher_no",
            )

            for alloc in effective_allocs:
                cur.execute(
                    """
                    INSERT INTO customer_receipt_allocations
                        (customer_receipt_id, sales_invoice_id, allocated_amount, discount_amount)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        alloc["sales_invoice_id"],
                        alloc["allocated_amount"],
                        alloc.get("discount_amount", 0.0),
                    ),
                )

            # Accounting posting joins THIS transaction (atomic with save).
            posting_engine.post_customer_receipt(receipt_id, cur=cur)

            conn.commit()
            return receipt_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def update_receipt(
        receipt_id: int, header: dict, allocations: Optional[List[dict]] = None
    ) -> bool:
        amount = _r2(float(header.get("amount", 0.0) or 0.0))
        if amount <= 0:
            raise ValueError("Amount must be greater than 0.")
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            existing = cur.execute(
                "SELECT id, customer_id FROM customer_receipts WHERE id = ?",
                (receipt_id,),
            ).fetchone()
            if not existing:
                raise ValueError(f"Customer receipt ID {receipt_id} not found.")

            applied_out = _r2(
                cur.execute(
                    "SELECT COALESCE(SUM(applied_amount), 0.0) "
                    "FROM customer_advance_applications WHERE customer_receipt_id = ?",
                    (receipt_id,),
                ).fetchone()[0]
                or 0.0
            )
            if applied_out > _EPS and header["customer_id"] != existing["customer_id"]:
                raise ValueError(
                    "Cannot change customer on a receipt whose advance has already been applied."
                )

            if allocations is None:
                outstanding_bills = CustomerReceiptDAO._get_outstanding_bills_cur(
                    cur, header["customer_id"], exclude_receipt_id=receipt_id
                )
                fifo_allocs = (
                    CustomerReceiptDAO.calculate_fifo_allocation(outstanding_bills, amount)
                    if outstanding_bills
                    else []
                )
                effective_allocs = [
                    {
                        "sales_invoice_id": a["sales_invoice_id"],
                        "allocated_amount": a["allocated_amount"],
                        "discount_amount": 0.0,
                    }
                    for a in fifo_allocs
                    if a["allocated_amount"] > _EPS
                ]
                total_allocated = _r2(sum(a["allocated_amount"] for a in effective_allocs))
                advance_amount = _r2(max(0.0, amount - total_allocated))
            else:
                effective_allocs, advance_amount = (
                    CustomerReceiptDAO._validate_and_normalize_allocations(
                        cur,
                        header["customer_id"],
                        amount,
                        allocations,
                        exclude_receipt_id=receipt_id,
                    )
                )

            if advance_amount + _EPS < applied_out:
                raise ValueError(
                    f"Cannot reduce advance created (₹{advance_amount:,.2f}) below "
                    f"advance already applied to future bills (₹{applied_out:,.2f})."
                )

            cur.execute(
                """
                UPDATE customer_receipts SET
                    receipt_date = ?, receipt_time = ?, customer_id = ?,
                    receipt_mode = ?, amount = ?, reference_no = ?, remarks = ?,
                    advance_amount = ?
                WHERE id = ?
                """,
                (
                    header["receipt_date"],
                    header.get("receipt_time", ""),
                    header["customer_id"],
                    header.get("receipt_mode", "Cash"),
                    amount,
                    header.get("reference_no", ""),
                    header.get("remarks", ""),
                    advance_amount,
                    receipt_id,
                ),
            )

            # Re-post inside THIS transaction: reverse previous posting,
            # post the updated receipt. Atomic with the edit.
            posting_engine.repost_customer_receipt(receipt_id, cur=cur)

            cur.execute(
                "DELETE FROM customer_receipt_allocations WHERE customer_receipt_id = ?",
                (receipt_id,),
            )

            for alloc in effective_allocs:
                cur.execute(
                    """
                    INSERT INTO customer_receipt_allocations
                        (customer_receipt_id, sales_invoice_id, allocated_amount, discount_amount)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        alloc["sales_invoice_id"],
                        alloc["allocated_amount"],
                        alloc.get("discount_amount", 0.0),
                    ),
                )

            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def delete_receipt(receipt_id: int) -> bool:
        from database import auth
        if auth.session.user is not None:
            auth.session.require(auth.PERM_DELETE_TRANSACTIONS)
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            applied_cnt = cur.execute(
                "SELECT COUNT(*) FROM customer_advance_applications WHERE customer_receipt_id = ?",
                (receipt_id,),
            ).fetchone()[0]
            if applied_cnt > 0:
                raise ValueError(
                    "Cannot delete receipt: customer advance from this receipt has "
                    "already been applied to bill(s). Reverse the advance application first."
                )

            # Reverse the accounting posting inside THIS transaction, so
            # no active accounting effect survives the deletion.
            posting_engine.reverse(SOURCE_CUSTOMER_RECEIPT, receipt_id, cur=cur)

            cur.execute(
                "DELETE FROM customer_receipt_allocations WHERE customer_receipt_id = ?",
                (receipt_id,),
            )
            cur.execute("DELETE FROM customer_receipts WHERE id = ?", (receipt_id,))

            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
