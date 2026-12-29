from __future__ import annotations

import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, List

from database.connection import get_connection
from database.accounting_posting import (
    SOURCE_DEBIT_NOTE,
    posting_engine,
)
from database.purchase_dao import _resolve_purchase_inter_state, pack_factor
from database.sales_dao import SalesDAO, _resolve_item_gst_percent
from database.tax_structures import compute_gst_split


def _r2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _prepare_debit_note_items_and_gst(
    cur: sqlite3.Cursor,
    items: list[dict],
    *,
    inter_state: bool,
    total_amount: float,
    header: dict,
) -> tuple[list[dict], tuple[float, float, float, float, float]]:
    """Compute inclusive GST splits for Debit Note (purchase return) lines and header."""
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


class DebitNoteDAO:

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
                    "debit_notes",
                    "voucher_no",
                    f"{fy_name}-DebitNote-",
                    width=3,
                    allow_collision_suffix=True,
                )

            # Fallback when no active financial year is configured
            return financial_year.next_fy_sequence_number(
                conn,
                "debit_notes",
                "voucher_no",
                "DN-",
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
                SELECT d.id, d.voucher_no, d.voucher_date, d.voucher_time,
                       d.dn_date, d.dn_type, d.supplier_id,
                       s.supplier_name,
                       COALESCE(s.gstin, '') AS supplier_gstin,
                       COALESCE(s.sales_tax_no, '') AS supplier_sales_tax_no,
                       COALESCE(s.state, '') AS supplier_state,
                       COALESCE(al.tax_no, '') AS supplier_ledger_tax_no,
                       d.total_amount, d.ledger_amount, d.remarks,
                       d.taxable_amount, d.cgst_amount, d.sgst_amount,
                       d.igst_amount, d.total_gst_amount,
                       COALESCE(d.discount_pct, 0.0) AS discount_pct,
                       COALESCE(d.less_amount, 0.0) AS less_amount,
                       COALESCE(d.added_to_ledger, 'N') AS added_to_ledger,
                       COALESCE(d.settled_amount, 0.0) AS settled_amount,
                       COALESCE(d.settlement_status, 'UNSETTLED') AS settlement_status
                FROM debit_notes d
                LEFT JOIN suppliers s ON s.id = d.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                ORDER BY d.id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(dn_id: int) -> Optional[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT d.id, d.voucher_no, d.voucher_date, d.voucher_time,
                       d.dn_date, d.dn_type, d.supplier_id,
                       s.supplier_name,
                       COALESCE(s.gstin, '') AS supplier_gstin,
                       COALESCE(s.sales_tax_no, '') AS supplier_sales_tax_no,
                       COALESCE(s.state, '') AS supplier_state,
                       COALESCE(al.tax_no, '') AS supplier_ledger_tax_no,
                       d.total_amount, d.ledger_amount, d.remarks,
                       d.taxable_amount, d.cgst_amount, d.sgst_amount,
                       d.igst_amount, d.total_gst_amount,
                       COALESCE(d.discount_pct, 0.0) AS discount_pct,
                       COALESCE(d.less_amount, 0.0) AS less_amount,
                       COALESCE(d.added_to_ledger, 'N') AS added_to_ledger,
                       COALESCE(d.settled_amount, 0.0) AS settled_amount,
                       COALESCE(d.settlement_status, 'UNSETTLED') AS settlement_status
                FROM debit_notes d
                LEFT JOIN suppliers s ON s.id = d.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                WHERE d.id = ?
                """,
                (dn_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_items(dn_id: int) -> List[dict]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT di.id, di.debit_note_id, di.item_id,
                       i.item_name,
                       di.stock_batch_id, di.batch_no, di.expiry,
                       di.pack_size, di.rate, di.mrp,
                       di.return_qty, COALESCE(di.free_qty, 0.0) AS free_qty,
                       di.less_amount, di.amount,
                       di.return_reason, di.price_factor,
                       COALESCE(di.is_pack_qty, 0) AS is_pack_qty,
                       di.gst_percent, di.taxable_amount,
                       di.cgst_amount, di.sgst_amount, di.igst_amount
                FROM debit_note_items di
                LEFT JOIN items i ON i.id = di.item_id
                WHERE di.debit_note_id = ?
                ORDER BY di.id ASC
                """,
                (dn_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_all_filtered(
        voucher_from: str = "",
        voucher_to: str = "",
        party: str = "",
        voucher_no: str = "",
        supplier_id: int | None = None,
    ) -> List[dict]:
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []
            if voucher_from:
                clauses.append("d.voucher_date >= ?")
                params.append(voucher_from)
            if voucher_to:
                clauses.append("d.voucher_date <= ?")
                params.append(voucher_to)
            if party:
                clauses.append("s.supplier_name LIKE ?")
                params.append(f"{party.strip()}%")
            if voucher_no:
                clauses.append("d.voucher_no LIKE ?")
                params.append(f"{voucher_no.strip()}%")
            if supplier_id:
                clauses.append("d.supplier_id = ?")
                params.append(supplier_id)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            sql = f"""
                SELECT d.id, d.voucher_no, d.voucher_date, d.voucher_time,
                       d.dn_date, d.dn_type, d.supplier_id,
                       s.supplier_name,
                       COALESCE(s.gstin, '') AS supplier_gstin,
                       COALESCE(s.sales_tax_no, '') AS supplier_sales_tax_no,
                       COALESCE(s.state, '') AS supplier_state,
                       COALESCE(al.tax_no, '') AS supplier_ledger_tax_no,
                       d.total_amount, d.ledger_amount, d.remarks,
                       d.taxable_amount, d.cgst_amount, d.sgst_amount,
                       d.igst_amount, d.total_gst_amount,
                       COALESCE(d.discount_pct, 0.0) AS discount_pct,
                       COALESCE(d.less_amount, 0.0) AS less_amount,
                       COALESCE(d.added_to_ledger, 'N') AS added_to_ledger,
                       COALESCE(d.settled_amount, 0.0) AS settled_amount,
                       COALESCE(d.settlement_status, 'UNSETTLED') AS settlement_status
                FROM debit_notes d
                LEFT JOIN suppliers s ON s.id = d.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                {where}
                ORDER BY d.id DESC
            """
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_batches_for_supplier_item(
        supplier_id: int | None, item_id: int, expired_only: bool = False
    ) -> list[dict]:
        """Fetch stock batches for an item, optionally filtered by supplier and expiry."""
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

            # Determine which batches were purchased from this supplier
            supplier_batches = set()
            if supplier_id:
                sp_rows = conn.execute(
                    """
                    SELECT DISTINCT pii.batch_no
                    FROM purchase_invoice_items pii
                    JOIN purchase_invoices pi ON pi.id = pii.purchase_invoice_id
                    WHERE pi.supplier_id = ? AND pii.item_id = ?
                    """,
                    (supplier_id, item_id),
                ).fetchall()
                supplier_batches = {r["batch_no"].strip().upper() for r in sp_rows if r["batch_no"]}

            results = []
            for b in rows:
                b_no = (b.get("batch_no") or "").strip().upper()
                is_from_supplier = (b_no in supplier_batches) if supplier_id else True
                b["is_from_supplier"] = is_from_supplier
                b["is_expired"] = SalesDAO.is_expired(b.get("expiry") or "")

                if expired_only and not b["is_expired"]:
                    continue

                results.append(b)

            return results
        finally:
            conn.close()

    # ── write (single transaction) ─────────────────────────────────────
    @staticmethod
    def insert_debit_note(header: dict, items: list[dict]) -> int:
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

            inter_state = _resolve_purchase_inter_state(cur, header.get("supplier_id"))
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_debit_note_items_and_gst(
                cur,
                items,
                inter_state=inter_state,
                total_amount=total_amount,
                header=header,
            )

            def _do_insert(cand_vno: str) -> int:
                cur.execute(
                    """
                    INSERT INTO debit_notes
                        (voucher_no, voucher_date, voucher_time, dn_date, dn_type,
                         supplier_id, total_amount, ledger_amount, remarks, added_to_ledger,
                         discount_pct, less_amount,
                         taxable_amount, cgst_amount, sgst_amount, igst_amount, total_gst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand_vno,
                        header["voucher_date"],
                        header.get("voucher_time", ""),
                        header.get("dn_date", ""),
                        header.get("dn_type", "Supplier"),
                        header["supplier_id"],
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

            voucher_no, dn_id = financial_year.insert_with_number_retry(
                initial_number=header.get("voucher_no"),
                generate_fn=lambda: DebitNoteDAO.generate_next_voucher_no(
                    cur, transaction_date=header.get("voucher_date")
                ),
                insert_fn=_do_insert,
                column_name="voucher_no",
            )

            for item in prepared_items:
                stock_batch_id = item["stock_batch_id"]
                cur.execute(
                    "SELECT id, stock_qty, pack_size FROM stock_batches WHERE id = ?",
                    (stock_batch_id,),
                )
                batch = cur.fetchone()
                if batch is None:
                    raise ValueError(f"Stock batch {stock_batch_id} not found")

                pack_sz = item.get("pack_size") or batch["pack_size"] or "1"
                p_factor = pack_factor(pack_sz)
                is_pack = bool(item.get("is_pack_qty", False))
                ret_qty = float(item.get("return_qty", 0.0))
                free_qty = float(item.get("free_qty", 0.0))

                if ret_qty < 0 or free_qty < 0:
                    raise ValueError("Return quantity cannot be negative")
                if (ret_qty + free_qty) <= 0:
                    raise ValueError("Return quantity must be greater than 0")

                available = float(batch["stock_qty"])
                pack_loose = (ret_qty + free_qty) * p_factor
                direct_loose = (ret_qty + free_qty)
                loose_deduction = pack_loose if is_pack else direct_loose

                if loose_deduction > available:
                    raise ValueError(
                        f"Insufficient stock: batch has {available:.0f}, "
                        f"cannot return {loose_deduction:.0f}"
                    )

                cur.execute(
                    """
                    INSERT INTO debit_note_items
                        (debit_note_id, item_id, stock_batch_id, batch_no,
                         expiry, pack_size, rate, mrp, return_qty, free_qty,
                         less_amount, amount, return_reason, price_factor, is_pack_qty,
                         gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dn_id,
                        item["item_id"],
                        stock_batch_id,
                        item["batch_no"],
                        item.get("expiry", ""),
                        pack_sz,
                        float(item.get("rate", 0.0)),
                        float(item.get("mrp", 0.0)),
                        ret_qty,
                        free_qty,
                        float(item.get("less_amount", 0.0)),
                        round(float(item.get("amount", 0.0)), 2),
                        item.get("return_reason", "Purchase Return"),
                        float(item.get("price_factor", 1.0)),
                        1 if is_pack else 0,
                        float(item.get("gst_percent", 0.0)),
                        float(item.get("taxable_amount", 0.0)),
                        float(item.get("cgst_amount", 0.0)),
                        float(item.get("sgst_amount", 0.0)),
                        float(item.get("igst_amount", 0.0)),
                    ),
                )

                # Debit note DECREASES stock (goods returned to supplier)
                cur.execute(
                    """
                    UPDATE stock_batches
                    SET stock_qty = stock_qty - ?
                    WHERE id = ?
                    """,
                    (loose_deduction, stock_batch_id),
                )

            # Accounting posting joins THIS transaction only if requested
            if add_to_ledger:
                posting_engine.post_debit_note(dn_id, cur=cur)

            conn.commit()
            return dn_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    create_debit_note = insert_debit_note

    @staticmethod
    def update_debit_note(
        dn_id: int,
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
                "SELECT id, voucher_no, voucher_date, dn_date, total_amount FROM debit_notes WHERE id = ?",
                (dn_id,),
            ).fetchone()
            old_vno = str(old_row["voucher_no"] or "") if old_row else ""
            old_total_amount = float(old_row["total_amount"] or 0.0) if old_row else 0.0

            from database.gst_period_lock import assert_period_not_filed
            if old_row is not None:
                assert_period_not_filed(old_row["voucher_date"], action="edit", cur=cur)
                assert_period_not_filed(old_row["dn_date"], action="edit", cur=cur)
            assert_period_not_filed(header.get("voucher_date"), action="edit", cur=cur)
            assert_period_not_filed(header.get("dn_date"), action="edit", cur=cur)

            # Reverse previous accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_DEBIT_NOTE, dn_id, cur=cur)

            # Reverse old stock deductions
            old_items = cur.execute(
                """
                SELECT stock_batch_id, return_qty, COALESCE(free_qty, 0.0) AS free_qty,
                       pack_size, COALESCE(is_pack_qty, 0) AS is_pack_qty
                FROM debit_note_items WHERE debit_note_id = ?
                """,
                (dn_id,),
            ).fetchall()
            for oi in old_items:
                factor = pack_factor(oi["pack_size"]) if oi["is_pack_qty"] else 1.0
                restore_loose = (float(oi["return_qty"]) + float(oi["free_qty"])) * factor
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty + ? WHERE id = ?",
                    (restore_loose, oi["stock_batch_id"]),
                )

            cur.execute(
                "DELETE FROM debit_note_items WHERE debit_note_id = ?",
                (dn_id,),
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

            inter_state = _resolve_purchase_inter_state(cur, header.get("supplier_id"))
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_debit_note_items_and_gst(
                cur,
                items,
                inter_state=inter_state,
                total_amount=total_amount,
                header=header,
            )

            cur.execute(
                """
                UPDATE debit_notes SET
                    voucher_date = ?, voucher_time = ?, dn_date = ?,
                    dn_type = ?, supplier_id = ?, total_amount = ?,
                    ledger_amount = ?, remarks = ?, added_to_ledger = ?,
                    discount_pct = ?, less_amount = ?,
                    taxable_amount = ?, cgst_amount = ?, sgst_amount = ?,
                    igst_amount = ?, total_gst_amount = ?
                WHERE id = ?
                """,
                (
                    header["voucher_date"],
                    header.get("voucher_time", ""),
                    header.get("dn_date", ""),
                    header.get("dn_type", "Supplier"),
                    header["supplier_id"],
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
                    dn_id,
                ),
            )

            for item in prepared_items:
                stock_batch_id = item["stock_batch_id"]
                cur.execute(
                    "SELECT id, stock_qty, pack_size FROM stock_batches WHERE id = ?",
                    (stock_batch_id,),
                )
                batch = cur.fetchone()
                if batch is None:
                    raise ValueError(f"Stock batch {stock_batch_id} not found")

                pack_sz = item.get("pack_size") or batch["pack_size"] or "1"
                p_factor = pack_factor(pack_sz)
                is_pack = bool(item.get("is_pack_qty", False))
                ret_qty = float(item.get("return_qty", 0.0))
                free_qty = float(item.get("free_qty", 0.0))

                if ret_qty < 0 or free_qty < 0:
                    raise ValueError("Return quantity cannot be negative")
                if (ret_qty + free_qty) <= 0:
                    raise ValueError("Return quantity must be greater than 0")

                available = float(batch["stock_qty"])
                pack_loose = (ret_qty + free_qty) * p_factor
                direct_loose = (ret_qty + free_qty)
                loose_deduction = pack_loose if is_pack else direct_loose

                if loose_deduction > available:
                    raise ValueError(
                        f"Insufficient stock: batch has {available:.0f}, "
                        f"cannot return {loose_deduction:.0f}"
                    )

                cur.execute(
                    """
                    INSERT INTO debit_note_items
                        (debit_note_id, item_id, stock_batch_id, batch_no,
                         expiry, pack_size, rate, mrp, return_qty, free_qty,
                         less_amount, amount, return_reason, price_factor, is_pack_qty,
                         gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dn_id,
                        item["item_id"],
                        stock_batch_id,
                        item["batch_no"],
                        item.get("expiry", ""),
                        pack_sz,
                        float(item.get("rate", 0.0)),
                        float(item.get("mrp", 0.0)),
                        ret_qty,
                        free_qty,
                        float(item.get("less_amount", 0.0)),
                        round(float(item.get("amount", 0.0)), 2),
                        item.get("return_reason", "Purchase Return"),
                        float(item.get("price_factor", 1.0)),
                        1 if is_pack else 0,
                        float(item.get("gst_percent", 0.0)),
                        float(item.get("taxable_amount", 0.0)),
                        float(item.get("cgst_amount", 0.0)),
                        float(item.get("sgst_amount", 0.0)),
                        float(item.get("igst_amount", 0.0)),
                    ),
                )

                # Re-apply stock deduction
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty - ? WHERE id = ?",
                    (loose_deduction, stock_batch_id),
                )

            # Post new accounting effect only if requested
            if add_to_ledger:
                posting_engine.post_debit_note(dn_id, cur=cur)

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="DEBIT_NOTE",
                    doc_id=dn_id,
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
    def delete_debit_note(
        dn_id: int,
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
                "SELECT id, voucher_no, voucher_date, dn_date, total_amount FROM debit_notes WHERE id = ?",
                (dn_id,),
            ).fetchone()

            if old_row is not None:
                from database.gst_period_lock import assert_period_not_filed
                assert_period_not_filed(old_row["voucher_date"], action="delete", cur=cur)
                assert_period_not_filed(old_row["dn_date"], action="delete", cur=cur)

            # Reverse the accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_DEBIT_NOTE, dn_id, cur=cur)

            # Restore stock
            items = cur.execute(
                """
                SELECT stock_batch_id, return_qty, COALESCE(free_qty, 0.0) AS free_qty,
                       pack_size, COALESCE(is_pack_qty, 0) AS is_pack_qty
                FROM debit_note_items WHERE debit_note_id = ?
                """,
                (dn_id,),
            ).fetchall()
            for it in items:
                factor = pack_factor(it["pack_size"]) if it["is_pack_qty"] else 1.0
                restore_loose = (float(it["return_qty"]) + float(it["free_qty"])) * factor
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty + ? WHERE id = ?",
                    (restore_loose, it["stock_batch_id"]),
                )

            cur.execute(
                "DELETE FROM debit_note_items WHERE debit_note_id = ?",
                (dn_id,),
            )
            cur.execute("DELETE FROM debit_notes WHERE id = ?", (dn_id,))

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="DEBIT_NOTE",
                    doc_id=dn_id,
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
    def get_unsettled_by_supplier(
        supplier_id: int | None = None,
        supplier_name: str | None = None,
    ) -> list[dict]:
        """Fetch unsettled or partially settled debit notes for a supplier.

        Excludes notes already posted to ledger (added_to_ledger='Y'), since those
        are credited to the supplier's balance directly.
        """
        conn = get_connection()
        try:
            clauses = [
                "(d.total_amount - COALESCE(d.settled_amount, 0.0)) > 0.001",
                "COALESCE(d.added_to_ledger, 'N') != 'Y'",
            ]
            params: list = []
            if supplier_id:
                clauses.append("d.supplier_id = ?")
                params.append(supplier_id)
            elif supplier_name:
                clauses.append("s.supplier_name LIKE ?")
                params.append(f"{supplier_name.strip()}%")

            where = "WHERE " + " AND ".join(clauses)
            sql = f"""
                SELECT d.id, d.voucher_no, d.voucher_date, d.voucher_time,
                       d.total_amount,
                       COALESCE(d.settled_amount, 0.0) AS settled_amount,
                       ROUND(d.total_amount - COALESCE(d.settled_amount, 0.0), 2) AS unsettled_amount,
                       COALESCE(d.settlement_status, 'UNSETTLED') AS settlement_status,
                       s.supplier_name
                FROM debit_notes d
                LEFT JOIN suppliers s ON s.id = d.supplier_id
                {where}
                ORDER BY d.id ASC
            """
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def settle_debit_notes(
        settlements: list[dict],
        purchase_invoice_id: int,
        cur: sqlite3.Cursor | None = None,
        settlement_date: str = "",
        settlement_time: str = "",
    ) -> None:
        """Apply debit note settlements against a purchase invoice atomically."""
        should_commit = False
        conn = None
        if cur is None:
            conn = get_connection()
            cur = conn.cursor()
            cur.execute("BEGIN")
            should_commit = True

        try:
            for s in settlements:
                dn_id = s.get("debit_note_id") or s.get("id")
                debit_amt = round(float(s.get("debit_amount", 0.0) or s.get("settled_amount", 0.0)), 2)
                disc_amt = round(float(s.get("discount_amount", 0.0)), 2)
                if debit_amt <= 0:
                    continue

                # 1. Insert settlement row
                cur.execute(
                    """
                    INSERT INTO debit_note_settlements (
                        debit_note_id, purchase_invoice_id,
                        settled_amount, discount_amount,
                        settlement_date, settlement_time
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (dn_id, purchase_invoice_id, debit_amt, disc_amt, settlement_date, settlement_time),
                )

                # 2. Update debit note settled balance and status
                cur.execute(
                    """
                    UPDATE debit_notes
                    SET settled_amount = ROUND(COALESCE(settled_amount, 0.0) + ?, 2),
                        settlement_status = CASE
                            WHEN ROUND(COALESCE(settled_amount, 0.0) + ?, 2) >= total_amount - 0.01
                            THEN 'SETTLED'
                            ELSE 'PARTIAL'
                        END
                    WHERE id = ?
                    """,
                    (debit_amt, debit_amt, dn_id),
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
        purchase_invoice_id: int,
        cur: sqlite3.Cursor | None = None,
    ) -> None:
        """Reverse all debit note settlements linked to a purchase invoice."""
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
                SELECT debit_note_id, settled_amount
                FROM debit_note_settlements
                WHERE purchase_invoice_id = ?
                """,
                (purchase_invoice_id,),
            ).fetchall()

            for r in rows:
                dn_id = r["debit_note_id"]
                s_amt = r["settled_amount"]
                cur.execute(
                    """
                    UPDATE debit_notes
                    SET settled_amount = ROUND(MAX(0.0, COALESCE(settled_amount, 0.0) - ?), 2),
                        settlement_status = CASE
                            WHEN ROUND(MAX(0.0, COALESCE(settled_amount, 0.0) - ?), 2) <= 0.001
                            THEN 'UNSETTLED'
                            ELSE 'PARTIAL'
                        END
                    WHERE id = ?
                    """,
                    (s_amt, s_amt, dn_id),
                )

            cur.execute(
                "DELETE FROM debit_note_settlements WHERE purchase_invoice_id = ?",
                (purchase_invoice_id,),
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
    def get_settlements_for_invoice(purchase_invoice_id: int) -> list[dict]:
        """Fetch all debit note settlements applied to a purchase invoice."""
        conn = get_connection()
        try:
            sql = """
                SELECT dns.id, dns.debit_note_id, dns.purchase_invoice_id,
                       dns.settled_amount, dns.discount_amount,
                       dns.settlement_date, dns.settlement_time,
                       dn.voucher_no, dn.total_amount
                FROM debit_note_settlements dns
                JOIN debit_notes dn ON dn.id = dns.debit_note_id
                WHERE dns.purchase_invoice_id = ?
                ORDER BY dns.id ASC
            """
            rows = conn.execute(sql, (purchase_invoice_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
