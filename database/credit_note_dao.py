from __future__ import annotations

import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, List

from database.connection import get_connection
from database.accounting_posting import (
    SOURCE_CREDIT_NOTE,
    posting_engine,
)
from database.sales_dao import (
    SalesDAO,
    _resolve_item_gst_percent,
    _resolve_sale_inter_state,
)
from database.tax_structures import compute_gst_split


def _r2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _prepare_credit_note_items_and_gst(
    cur: sqlite3.Cursor,
    items: list[dict],
    *,
    inter_state: bool,
    total_amount: float,
    header: dict,
) -> tuple[list[dict], tuple[float, float, float, float, float]]:
    """Compute MRP/return-inclusive GST splits for Credit Note lines and header."""
    hdr_total_dec = _r2(Decimal(str(float(total_amount or 0.0))))

    prepared_items: list[dict] = []
    sum_line_amt = Decimal("0.00")
    sum_taxable = Decimal("0.00")
    sum_cgst = Decimal("0.00")
    sum_sgst = Decimal("0.00")
    sum_igst = Decimal("0.00")

    for itm in items:
        i_id = itm.get("item_id")
        master_row = None
        if i_id:
            master_row = cur.execute(
                "SELECT id, item_name, tax_structure, legacy_tax_id FROM items WHERE id = ?",
                (i_id,),
            ).fetchone()
        gst_pct = _resolve_item_gst_percent(itm.get("gst_percent"), master_row)
        amt = float(itm.get("amount") or 0.0)
        amt_dec = _r2(Decimal(str(amt)))
        sum_line_amt += amt_dec

        has_explicit = (
            itm.get("taxable_amount") is not None
            and (
                itm.get("cgst_amount") is not None
                or itm.get("sgst_amount") is not None
                or itm.get("igst_amount") is not None
            )
        )
        if has_explicit:
            l_taxable = float(_r2(Decimal(str(float(itm.get("taxable_amount") or 0.0)))))
            l_cgst = float(_r2(Decimal(str(float(itm.get("cgst_amount") or 0.0)))))
            l_sgst = float(_r2(Decimal(str(float(itm.get("sgst_amount") or 0.0)))))
            l_igst = float(_r2(Decimal(str(float(itm.get("igst_amount") or 0.0)))))
        else:
            split = compute_gst_split(
                amt, gst_pct, inclusive=True, inter_state=inter_state
            )
            l_taxable = split["taxable_amount"]
            l_cgst = split["cgst_amount"]
            l_sgst = split["sgst_amount"]
            l_igst = split["igst_amount"]

        enriched = dict(itm)
        enriched["gst_percent"] = float(gst_pct)
        enriched["taxable_amount"] = l_taxable
        enriched["cgst_amount"] = l_cgst
        enriched["sgst_amount"] = l_sgst
        enriched["igst_amount"] = l_igst
        prepared_items.append(enriched)

        sum_taxable += _r2(Decimal(str(l_taxable)))
        sum_cgst += _r2(Decimal(str(l_cgst)))
        sum_sgst += _r2(Decimal(str(l_sgst)))
        sum_igst += _r2(Decimal(str(l_igst)))

    if hdr_total_dec <= Decimal("0.00"):
        return prepared_items, (0.0, 0.0, 0.0, 0.0, 0.0)

    has_hdr_explicit = (
        header.get("taxable_amount") is not None
        and (
            header.get("cgst_amount") is not None
            or header.get("sgst_amount") is not None
            or header.get("igst_amount") is not None
        )
    )
    if has_hdr_explicit:
        hdr_taxable = _r2(Decimal(str(float(header.get("taxable_amount") or 0.0))))
        hdr_cgst = _r2(Decimal(str(float(header.get("cgst_amount") or 0.0))))
        hdr_sgst = _r2(Decimal(str(float(header.get("sgst_amount") or 0.0))))
        hdr_igst = _r2(Decimal(str(float(header.get("igst_amount") or 0.0))))
        hdr_total_gst = (
            _r2(Decimal(str(float(header["total_gst_amount"]))))
            if header.get("total_gst_amount") is not None
            else _r2(hdr_cgst + hdr_sgst + hdr_igst)
        )
    elif not prepared_items:
        hdr_taxable = hdr_total_dec
        hdr_cgst = Decimal("0.00")
        hdr_sgst = Decimal("0.00")
        hdr_igst = Decimal("0.00")
        hdr_total_gst = Decimal("0.00")
    else:
        orig_gst = _r2(sum_cgst + sum_sgst + sum_igst)
        if sum_line_amt > Decimal("0.00") and abs(hdr_total_dec - sum_line_amt) > Decimal("0.00"):
            if orig_gst > Decimal("0.00"):
                scaled_gst = _r2(orig_gst * hdr_total_dec / sum_line_amt)
                if inter_state:
                    hdr_cgst = Decimal("0.00")
                    hdr_sgst = Decimal("0.00")
                    hdr_igst = scaled_gst
                else:
                    hdr_cgst = _r2(scaled_gst / Decimal("2"))
                    hdr_sgst = _r2(scaled_gst - hdr_cgst)
                    hdr_igst = Decimal("0.00")
                hdr_total_gst = scaled_gst
                hdr_taxable = max(Decimal("0.00"), _r2(hdr_total_dec - scaled_gst))
            else:
                hdr_cgst = Decimal("0.00")
                hdr_sgst = Decimal("0.00")
                hdr_igst = Decimal("0.00")
                hdr_total_gst = Decimal("0.00")
                hdr_taxable = hdr_total_dec
        else:
            hdr_taxable = sum_taxable
            hdr_cgst = sum_cgst
            hdr_sgst = sum_sgst
            hdr_igst = sum_igst
            hdr_total_gst = orig_gst

    if hdr_total_gst > hdr_total_dec:
        if inter_state or hdr_igst > Decimal("0.00"):
            hdr_cgst = Decimal("0.00")
            hdr_sgst = Decimal("0.00")
            hdr_igst = hdr_total_dec
        else:
            hdr_cgst = _r2(hdr_total_dec / Decimal("2"))
            hdr_sgst = _r2(hdr_total_dec - hdr_cgst)
            hdr_igst = Decimal("0.00")
        hdr_total_gst = hdr_total_dec
        hdr_taxable = Decimal("0.00")

    return prepared_items, (
        float(hdr_taxable),
        float(hdr_cgst),
        float(hdr_sgst),
        float(hdr_igst),
        float(hdr_total_gst),
    )


class CreditNoteDAO:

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
            if fy_name:
                return financial_year.next_fy_sequence_number(
                    conn,
                    "credit_notes",
                    "voucher_no",
                    f"{fy_name}-CreditNote-",
                    width=3,
                    allow_collision_suffix=True,
                )

            # Fallback when no active financial year is configured
            return financial_year.next_fy_sequence_number(
                conn,
                "credit_notes",
                "voucher_no",
                "CN-",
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
                SELECT c.id, c.voucher_no, c.voucher_date, c.voucher_time,
                       c.cn_date, c.cn_type, c.customer_id,
                       cu.customer_name AS customer_name,
                       COALESCE(cu.gstin, '') AS customer_gstin,
                       COALESCE(cu.state, '') AS customer_state,
                       COALESCE(al.tax_no, '') AS customer_ledger_tax_no,
                       c.total_amount, c.ledger_amount, c.remarks,
                       c.taxable_amount, c.cgst_amount, c.sgst_amount,
                       c.igst_amount, c.total_gst_amount,
                       COALESCE(c.discount_pct, 0.0) AS discount_pct,
                       COALESCE(c.less_amount, 0.0) AS less_amount,
                       COALESCE(c.added_to_ledger, 'N') AS added_to_ledger,
                       COALESCE(c.settled_amount, 0.0) AS settled_amount,
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status
                FROM credit_notes c
                LEFT JOIN customers cu ON cu.id = c.customer_id
                LEFT JOIN account_ledgers al ON al.id = cu.ledger_id
                ORDER BY c.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(cn_id: int) -> Optional[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT c.id, c.voucher_no, c.voucher_date, c.voucher_time,
                       c.cn_date, c.cn_type, c.customer_id,
                       cu.customer_name AS customer_name,
                       COALESCE(cu.gstin, '') AS customer_gstin,
                       COALESCE(cu.state, '') AS customer_state,
                       COALESCE(al.tax_no, '') AS customer_ledger_tax_no,
                       c.total_amount, c.ledger_amount, c.remarks,
                       c.taxable_amount, c.cgst_amount, c.sgst_amount,
                       c.igst_amount, c.total_gst_amount,
                       COALESCE(c.discount_pct, 0.0) AS discount_pct,
                       COALESCE(c.less_amount, 0.0) AS less_amount,
                       COALESCE(c.added_to_ledger, 'N') AS added_to_ledger,
                       COALESCE(c.settled_amount, 0.0) AS settled_amount,
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status
                FROM credit_notes c
                LEFT JOIN customers cu ON cu.id = c.customer_id
                LEFT JOIN account_ledgers al ON al.id = cu.ledger_id
                WHERE c.id = ?
                """,
                (cn_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_items(cn_id: int) -> List[dict]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT ci.id, ci.credit_note_id, ci.item_id,
                       i.item_name AS item_name,
                       ci.stock_batch_id, ci.batch_no, ci.expiry,
                       ci.pack_size, ci.rate, ci.mrp,
                       ci.return_qty, ci.less_amount, ci.amount,
                       ci.return_reason, ci.price_factor,
                       ci.gst_percent, ci.taxable_amount,
                       ci.cgst_amount, ci.sgst_amount, ci.igst_amount
                FROM credit_note_items ci
                LEFT JOIN items i ON i.id = ci.item_id
                WHERE ci.credit_note_id = ?
                ORDER BY ci.id ASC
                """,
                (cn_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    get_invoice_items = get_items

    @staticmethod
    def get_all_filtered(
        voucher_from: str = "",
        voucher_to: str = "",
        party: str = "",
        voucher_no: str = "",
        customer_id: int | None = None,
    ) -> List[dict]:
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []
            if voucher_from:
                clauses.append("c.voucher_date >= ?")
                params.append(voucher_from)
            if voucher_to:
                clauses.append("c.voucher_date <= ?")
                params.append(voucher_to)
            if party:
                clauses.append("cu.customer_name LIKE ?")
                params.append(f"{party.strip()}%")
            if voucher_no:
                clauses.append("c.voucher_no LIKE ?")
                params.append(f"{voucher_no.strip()}%")
            if customer_id:
                clauses.append("c.customer_id = ?")
                params.append(customer_id)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            sql = f"""
                SELECT c.id, c.voucher_no, c.voucher_date, c.voucher_time,
                       c.cn_date, c.cn_type, c.customer_id,
                       cu.customer_name AS customer_name,
                       COALESCE(cu.gstin, '') AS customer_gstin,
                       COALESCE(cu.state, '') AS customer_state,
                       COALESCE(al.tax_no, '') AS customer_ledger_tax_no,
                       c.total_amount, c.ledger_amount, c.remarks,
                       c.taxable_amount, c.cgst_amount, c.sgst_amount,
                       c.igst_amount, c.total_gst_amount,
                       COALESCE(c.discount_pct, 0.0) AS discount_pct,
                       COALESCE(c.less_amount, 0.0) AS less_amount,
                       COALESCE(c.added_to_ledger, 'N') AS added_to_ledger,
                       COALESCE(c.settled_amount, 0.0) AS settled_amount,
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status
                FROM credit_notes c
                LEFT JOIN customers cu ON cu.id = c.customer_id
                LEFT JOIN account_ledgers al ON al.id = cu.ledger_id
                {where}
                ORDER BY c.id DESC
            """
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_batches_for_customer_item(
        customer_id: int | None, item_id: int
    ) -> list[dict]:
        """Fetch stock batches for an item, annotated with whether purchased/sold."""
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT sb.id, sb.item_id, sb.batch_no, sb.expiry,
                       sb.pack_size, sb.mrp, sb.purchase_rate, sb.net_rate,
                       sb.stock_qty
                FROM stock_batches sb
                WHERE sb.item_id = ?
                ORDER BY sb.expiry ASC, sb.id ASC
                """,
                (item_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
            for b in rows:
                b["is_expired"] = SalesDAO.is_expired(b.get("expiry") or "")
            return rows
        finally:
            conn.close()

    # ── write (single transaction) ─────────────────────────────────────
    @staticmethod
    def insert_credit_note(header: dict, items: list[dict]) -> int:
        from database import financial_year

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            if "add_to_ledger" in header:
                add_to_ledger = bool(header["add_to_ledger"])
            elif "added_to_ledger" in header:
                add_to_ledger = header["added_to_ledger"] in ("Y", True, 1)
            else:
                add_to_ledger = float(header.get("ledger_amount", 0.0)) > 0

            added_to_ledger = "Y" if add_to_ledger else "N"
            total_amount = round(float(header.get("total_amount", 0.0)), 2)
            ledger_amount = total_amount if add_to_ledger else 0.0
            discount_pct = float(header.get("discount_pct", 0.0))
            less_amount = round(float(header.get("less_amount", 0.0)), 2)

            inter_state = _resolve_sale_inter_state(cur, header.get("customer_id"))
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_credit_note_items_and_gst(
                cur,
                items,
                inter_state=inter_state,
                total_amount=total_amount,
                header=header,
            )

            def _do_insert(cand_vno: str) -> int:
                cur.execute(
                    """
                    INSERT INTO credit_notes
                        (voucher_no, voucher_date, voucher_time, cn_date, cn_type,
                         customer_id, total_amount, ledger_amount, remarks, added_to_ledger,
                         discount_pct, less_amount,
                         taxable_amount, cgst_amount, sgst_amount, igst_amount, total_gst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand_vno,
                        header["voucher_date"],
                        header.get("voucher_time", ""),
                        header.get("cn_date", ""),
                        header.get("cn_type", "Customer"),
                        header["customer_id"],
                        total_amount,
                        ledger_amount,
                        header.get("remarks", ""),
                        added_to_ledger,
                        discount_pct,
                        less_amount,
                        hdr_taxable,
                        hdr_cgst,
                        hdr_sgst,
                        hdr_igst,
                        hdr_total_gst,
                    ),
                )
                return cur.lastrowid

            voucher_no, cn_id = financial_year.insert_with_number_retry(
                initial_number=header.get("voucher_no"),
                generate_fn=lambda: CreditNoteDAO.generate_next_voucher_no(
                    cur, transaction_date=header.get("voucher_date")
                ),
                insert_fn=_do_insert,
                column_name="voucher_no",
            )

            for item in prepared_items:
                stock_batch_id = item["stock_batch_id"]
                ret_qty = float(item.get("return_qty", 0.0))
                if ret_qty < 0:
                    raise ValueError("Return quantity cannot be negative")

                cur.execute(
                    """
                    INSERT INTO credit_note_items
                        (credit_note_id, item_id, stock_batch_id, batch_no,
                         expiry, pack_size, rate, mrp, return_qty,
                         less_amount, amount, return_reason, price_factor,
                         gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cn_id,
                        item["item_id"],
                        stock_batch_id,
                        item["batch_no"],
                        item.get("expiry", ""),
                        item.get("pack_size", ""),
                        float(item.get("rate", 0.0)),
                        float(item.get("mrp", 0.0)),
                        ret_qty,
                        float(item.get("less_amount", 0.0)),
                        round(float(item.get("amount", 0.0)), 2),
                        item.get("return_reason", "Sales Return"),
                        float(item["price_factor_num"]) if "price_factor_num" in item and str(item["price_factor_num"]).replace(".", "", 1).isdigit() else (float(item["price_factor"]) if str(item.get("price_factor", "")).replace(".", "", 1).isdigit() else 1.0),
                        float(item.get("gst_percent", 0.0)),
                        float(item.get("taxable_amount", 0.0)),
                        float(item.get("cgst_amount", 0.0)),
                        float(item.get("sgst_amount", 0.0)),
                        float(item.get("igst_amount", 0.0)),
                    ),
                )

                # Inventory safety: Do NOT restore expired or damaged items to saleable stock
                is_expired = SalesDAO.is_expired(item.get("expiry") or "")
                reason = (item.get("return_reason") or "").strip()
                is_unsellable = (
                    bool(item.get("unsellable"))
                    or reason in ("Breakage/Damage", "Expiry Return", "Quarantine")
                    or is_expired
                )

                if ret_qty > 0 and not is_unsellable:
                    # Credit note RESTORES stock (opposite of sale) in loose units
                    cur.execute(
                        """
                        UPDATE stock_batches
                        SET stock_qty = stock_qty + ?
                        WHERE id = ?
                        """,
                        (ret_qty, stock_batch_id),
                    )

            # Accounting posting joins THIS transaction only if requested
            if add_to_ledger:
                posting_engine.post_credit_note(cn_id, cur=cur)

            conn.commit()
            return cn_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def update_credit_note(
        cn_id: int,
        header: dict,
        items: list[dict],
        *,
        reason: str = "",
        actor: dict | None = None,
    ) -> bool:
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            old_row = cur.execute(
                "SELECT id, voucher_no, voucher_date, cn_date, total_amount FROM credit_notes WHERE id = ?",
                (cn_id,),
            ).fetchone()
            old_vno = str(old_row["voucher_no"] or "") if old_row else ""
            old_total_amount = float(old_row["total_amount"] or 0.0) if old_row else 0.0

            from database.gst_period_lock import assert_period_not_filed
            if old_row is not None:
                assert_period_not_filed(old_row["voucher_date"], action="edit", cur=cur)
                assert_period_not_filed(old_row["cn_date"], action="edit", cur=cur)
            assert_period_not_filed(header.get("voucher_date"), action="edit", cur=cur)
            assert_period_not_filed(header.get("cn_date"), action="edit", cur=cur)

            # Reverse previous accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_CREDIT_NOTE, cn_id, cur=cur)

            # Reverse old stock increases (only for lines that were actually restored)
            old_items = cur.execute(
                """
                SELECT stock_batch_id, return_qty, expiry, return_reason
                FROM credit_note_items WHERE credit_note_id = ?
                """,
                (cn_id,),
            ).fetchall()
            for oi in old_items:
                is_exp = SalesDAO.is_expired(oi["expiry"] or "")
                reason_lower = (oi["return_reason"] or "").lower()
                is_dmg = any(
                    w in reason_lower
                    for w in ["damage", "breakage", "defect", "expired", "waste"]
                )
                if not (is_exp or is_dmg):
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = stock_qty - ? WHERE id = ?",
                        (oi["return_qty"], oi["stock_batch_id"]),
                    )

            cur.execute(
                "DELETE FROM credit_note_items WHERE credit_note_id = ?",
                (cn_id,),
            )

            if "add_to_ledger" in header:
                add_to_ledger = bool(header["add_to_ledger"])
            elif "added_to_ledger" in header:
                add_to_ledger = header["added_to_ledger"] in ("Y", True, 1)
            else:
                add_to_ledger = float(header.get("ledger_amount", 0.0)) > 0

            added_to_ledger = "Y" if add_to_ledger else "N"
            total_amount = round(float(header.get("total_amount", 0.0)), 2)
            ledger_amount = total_amount if add_to_ledger else 0.0
            discount_pct = float(header.get("discount_pct", 0.0))
            less_amount = round(float(header.get("less_amount", 0.0)), 2)

            inter_state = _resolve_sale_inter_state(cur, header.get("customer_id"))
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_credit_note_items_and_gst(
                cur,
                items,
                inter_state=inter_state,
                total_amount=total_amount,
                header=header,
            )

            cur.execute(
                """
                UPDATE credit_notes SET
                    voucher_date = ?, voucher_time = ?, cn_date = ?,
                    cn_type = ?, customer_id = ?, total_amount = ?,
                    ledger_amount = ?, remarks = ?, added_to_ledger = ?,
                    discount_pct = ?, less_amount = ?,
                    taxable_amount = ?, cgst_amount = ?, sgst_amount = ?,
                    igst_amount = ?, total_gst_amount = ?
                WHERE id = ?
                """,
                (
                    header["voucher_date"],
                    header.get("voucher_time", ""),
                    header.get("cn_date", ""),
                    header.get("cn_type", "Customer"),
                    header["customer_id"],
                    total_amount,
                    ledger_amount,
                    header.get("remarks", ""),
                    added_to_ledger,
                    discount_pct,
                    less_amount,
                    hdr_taxable,
                    hdr_cgst,
                    hdr_sgst,
                    hdr_igst,
                    hdr_total_gst,
                    cn_id,
                ),
            )

            for item in prepared_items:
                stock_batch_id = item["stock_batch_id"]
                ret_qty = float(item.get("return_qty", 0.0))
                if ret_qty < 0:
                    raise ValueError("Return quantity cannot be negative")

                cur.execute(
                    """
                    INSERT INTO credit_note_items
                        (credit_note_id, item_id, stock_batch_id, batch_no,
                         expiry, pack_size, rate, mrp, return_qty,
                         less_amount, amount, return_reason, price_factor,
                         gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cn_id,
                        item["item_id"],
                        stock_batch_id,
                        item["batch_no"],
                        item.get("expiry", ""),
                        item.get("pack_size", ""),
                        float(item.get("rate", 0.0)),
                        float(item.get("mrp", 0.0)),
                        ret_qty,
                        float(item.get("less_amount", 0.0)),
                        round(float(item.get("amount", 0.0)), 2),
                        item.get("return_reason", "Sales Return"),
                        float(item["price_factor_num"]) if "price_factor_num" in item and str(item["price_factor_num"]).replace(".", "", 1).isdigit() else (float(item["price_factor"]) if str(item.get("price_factor", "")).replace(".", "", 1).isdigit() else 1.0),
                        float(item.get("gst_percent", 0.0)),
                        float(item.get("taxable_amount", 0.0)),
                        float(item.get("cgst_amount", 0.0)),
                        float(item.get("sgst_amount", 0.0)),
                        float(item.get("igst_amount", 0.0)),
                    ),
                )

                # Re-apply stock increase if not expired/damaged
                is_expired = SalesDAO.is_expired(item.get("expiry") or "")
                reason_lower = (item.get("return_reason") or "").lower()
                is_damaged = any(
                    w in reason_lower
                    for w in ["damage", "breakage", "defect", "expired", "waste"]
                )
                if ret_qty > 0 and not (is_expired or is_damaged):
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = stock_qty + ? WHERE id = ?",
                        (ret_qty, stock_batch_id),
                    )

            # Post new accounting effect only if requested
            if add_to_ledger:
                posting_engine.post_credit_note(cn_id, cur=cur)

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="CREDIT_NOTE",
                    doc_id=cn_id,
                    doc_no=old_vno or str(header.get("voucher_no") or ""),
                    action="EDIT",
                    old_amount=old_total_amount,
                    new_amount=total_amount,
                    reason=reason or str(header.get("audit_reason") or ""),
                    actor=actor,
                    cur=cur,
                )

            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def delete_credit_note(
        cn_id: int,
        *,
        reason: str = "",
        actor: dict | None = None,
    ) -> bool:
        from database import auth
        if actor is not None:
            if not auth.has_permission(actor, auth.PERM_DELETE_TRANSACTIONS):
                raise auth.PermissionDenied("Permission required: delete_transactions")
        elif auth.session.user is not None:
            auth.session.require(auth.PERM_DELETE_TRANSACTIONS)
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            old_row = cur.execute(
                "SELECT id, voucher_no, voucher_date, cn_date, total_amount FROM credit_notes WHERE id = ?",
                (cn_id,),
            ).fetchone()

            if old_row is not None:
                from database.gst_period_lock import assert_period_not_filed
                assert_period_not_filed(old_row["voucher_date"], action="delete", cur=cur)
                assert_period_not_filed(old_row["cn_date"], action="delete", cur=cur)

            # Reverse the accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_CREDIT_NOTE, cn_id, cur=cur)

            # Reverse stock increases (deduct stock) for saleable items
            items = cur.execute(
                """
                SELECT stock_batch_id, return_qty, expiry, return_reason
                FROM credit_note_items WHERE credit_note_id = ?
                """,
                (cn_id,),
            ).fetchall()
            for it in items:
                is_exp = SalesDAO.is_expired(it["expiry"] or "")
                reason_txt = (it["return_reason"] or "").strip()
                is_unsellable = (
                    reason_txt in ("Breakage/Damage", "Expiry Return", "Quarantine")
                    or is_exp
                )
                if not is_unsellable:
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = stock_qty - ? WHERE id = ?",
                        (it["return_qty"], it["stock_batch_id"]),
                    )

            cur.execute(
                "DELETE FROM credit_note_items WHERE credit_note_id = ?",
                (cn_id,),
            )
            cur.execute("DELETE FROM credit_notes WHERE id = ?", (cn_id,))

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="CREDIT_NOTE",
                    doc_id=cn_id,
                    doc_no=str(old_row["voucher_no"] or ""),
                    action="DELETE",
                    old_amount=float(old_row["total_amount"] or 0.0),
                    new_amount=0.0,
                    reason=reason,
                    actor=actor,
                    cur=cur,
                )

            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── settlements & adjustments ──────────────────────────────────────
    @staticmethod
    def get_unsettled_by_customer(
        customer_id: int | None = None,
        customer_name: str | None = None,
    ) -> list[dict]:
        """Fetch unsettled or partially settled credit notes for a customer.

        If customer is Walk-in (or customer_id is None/0), matches walk-in
        records. Excludes notes already posted to ledger, since those are
        already accounted for in the customer's ledger balance.
        """
        conn = get_connection()
        try:
            clauses = [
                "(c.total_amount - COALESCE(c.settled_amount, 0.0)) > 0.001",
                "COALESCE(c.added_to_ledger, 'N') != 'Y'",
            ]
            params: list = []

            is_walkin = False
            if customer_name and customer_name.strip().upper() in ("WALKIN", "WALK-IN", "WALK IN"):
                is_walkin = True

            if customer_id and not is_walkin:
                clauses.append("c.customer_id = ?")
                params.append(customer_id)
            else:
                # Walk-in: match by customer_id or customer name
                clauses.append(
                    "(cu.customer_name LIKE '%WALK%' OR c.customer_id IS NULL OR c.customer_id = 0)"
                )

            where_str = " AND ".join(clauses)
            sql = f"""
                SELECT c.id, c.voucher_no, c.voucher_date, c.voucher_time,
                       c.total_amount,
                       COALESCE(c.settled_amount, 0.0) AS settled_amount,
                       ROUND(c.total_amount - COALESCE(c.settled_amount, 0.0), 2) AS unsettled_amount,
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status,
                       cu.customer_name
                FROM credit_notes c
                LEFT JOIN customers cu ON cu.id = c.customer_id
                WHERE {where_str}
                ORDER BY c.voucher_date ASC, c.id ASC
            """
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def settle_credit_notes(
        settlements: list[dict],
        sales_invoice_id: int,
        cur: sqlite3.Cursor | None = None,
        settlement_date: str | None = None,
        settlement_time: str | None = None,
    ) -> None:
        """Apply credit note settlements against a sales invoice.

        Can run inside an existing cursor/transaction (from SalesDAO).
        """
        from datetime import datetime
        now = datetime.now()
        s_date = settlement_date or now.strftime("%Y-%m-%d")
        s_time = settlement_time or now.strftime("%H:%M:%S")

        should_commit = False
        conn = None
        if cur is None:
            conn = get_connection()
            cur = conn.cursor()
            cur.execute("BEGIN")
            should_commit = True

        try:
            for s in settlements:
                cn_id = int(s["credit_note_id"])
                credit_amt = round(float(s.get("credit_amount", 0.0)), 2)
                disc_amt = round(float(s.get("discount_amount", 0.0)), 2)

                if credit_amt <= 0:
                    continue

                # 1. Record settlement row
                cur.execute(
                    """
                    INSERT INTO credit_note_settlements
                        (credit_note_id, sales_invoice_id, settled_amount,
                         discount_amount, settlement_date, settlement_time)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cn_id, sales_invoice_id, credit_amt, disc_amt, s_date, s_time),
                )

                # 2. Update credit note settled balance and status
                cur.execute(
                    """
                    UPDATE credit_notes
                    SET settled_amount = ROUND(COALESCE(settled_amount, 0.0) + ?, 2),
                        settlement_status = CASE
                            WHEN ROUND(COALESCE(settled_amount, 0.0) + ?, 2) >= total_amount - 0.01
                            THEN 'SETTLED'
                            ELSE 'PARTIAL'
                        END
                    WHERE id = ?
                    """,
                    (credit_amt, credit_amt, cn_id),
                )

            if should_commit and conn:
                conn.commit()
        except Exception:
            if should_commit and conn:
                conn.rollback()
            raise
        finally:
            if should_commit and conn:
                conn.close()

    @staticmethod
    def reverse_settlements_for_invoice(
        sales_invoice_id: int,
        cur: sqlite3.Cursor | None = None,
    ) -> None:
        """Reverse all credit note settlements linked to a sales invoice."""
        should_commit = False
        conn = None
        if cur is None:
            conn = get_connection()
            cur = conn.cursor()
            cur.execute("BEGIN")
            should_commit = True

        try:
            rows = cur.execute(
                """
                SELECT credit_note_id, settled_amount
                FROM credit_note_settlements
                WHERE sales_invoice_id = ?
                """,
                (sales_invoice_id,),
            ).fetchall()

            for r in rows:
                cn_id = r["credit_note_id"]
                s_amt = r["settled_amount"]
                cur.execute(
                    """
                    UPDATE credit_notes
                    SET settled_amount = ROUND(MAX(0.0, COALESCE(settled_amount, 0.0) - ?), 2),
                        settlement_status = CASE
                            WHEN ROUND(MAX(0.0, COALESCE(settled_amount, 0.0) - ?), 2) <= 0.001
                            THEN 'UNSETTLED'
                            ELSE 'PARTIAL'
                        END
                    WHERE id = ?
                    """,
                    (s_amt, s_amt, cn_id),
                )

            cur.execute(
                "DELETE FROM credit_note_settlements WHERE sales_invoice_id = ?",
                (sales_invoice_id,),
            )

            if should_commit and conn:
                conn.commit()
        except Exception:
            if should_commit and conn:
                conn.rollback()
            raise
        finally:
            if should_commit and conn:
                conn.close()

    @staticmethod
    def get_settlements_for_invoice(sales_invoice_id: int) -> list[dict]:
        """Fetch all credit note settlements applied to a sales invoice."""
        conn = get_connection()
        try:
            sql = """
                SELECT cns.id, cns.credit_note_id, cns.sales_invoice_id,
                       cns.settled_amount, cns.discount_amount,
                       cns.settlement_date, cns.settlement_time,
                       cn.voucher_no, cn.total_amount
                FROM credit_note_settlements cns
                JOIN credit_notes cn ON cn.id = cns.credit_note_id
                WHERE cns.sales_invoice_id = ?
                ORDER BY cns.id ASC
            """
            rows = conn.execute(sql, (sales_invoice_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
