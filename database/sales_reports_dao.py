"""Sales Reports DAO — Phase 6.

Read-only data access for all 6 Pharma-WINNER Sales Reports:
1. Daily Billwise Sales
2. Daily Itemwise Sales
3. Companywise Sales
4. Itemwise Sales
5. Daily Profit Calculation
6. Daily Profit Itemwise

Strictly read-only; aggregates stored source transactions without modifying
or recalculating ledger postings or stock.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from database.connection import get_connection
from database.payment_split import (
    sql_card_expr,
    sql_cash_expr,
    sql_credit_expr,
    sql_upi_expr,
)
from database.purchase_dao import pack_factor
from database.tax_structures import rate_percent


class SalesReportsDAO:
    """Read-only DAO for the 6 sales report types."""

    # ── Master filter lookups ──────────────────────────────────────────
    @staticmethod
    def get_filter_companies() -> List[Dict[str, Any]]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT id, company_name, COALESCE(short_name, '') AS short_name
                FROM companies
                ORDER BY company_name COLLATE NOCASE ASC
                """
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def get_filter_items() -> List[Dict[str, Any]]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT
                    i.id,
                    i.item_name,
                    COALESCE(u.unit_name, '') AS unit_name,
                    COALESCE(c.short_name, '') AS company_code,
                    COALESCE(c.company_name, '') AS company_name
                FROM items i
                LEFT JOIN units u ON u.id = i.unit_id
                LEFT JOIN companies c ON c.id = i.company_id
                ORDER BY i.item_name COLLATE NOCASE ASC
                """
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    # ── 1. Daily Billwise Sales ────────────────────────────────────────
    @staticmethod
    def get_daily_billwise_sales(sale_date: str) -> Dict[str, Any]:
        """Unique bills for a single date with bill-level totals.
        
        Returns:
            {"rows": [...], "summary": {total_bills, total_discount, total_bill_amount}}
        """
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT
                    si.id AS invoice_id,
                    si.bill_no,
                    si.patient_name AS original_patient_name,
                    si.sale_date,
                    COALESCE(si.sale_time, '') AS sale_time,
                    COALESCE(si.sale_type, 'Cash') AS voucher_type,
                    COALESCE(NULLIF(si.patient_name, ''), c.customer_name, 'WALKIN') AS patient_name,
                    si.bill_no AS voucher_no,
                    COALESCE(si.discount, 0.0) AS discount,
                    COALESCE(si.net_amount, 0.0) AS bill_amount
                FROM sales_invoices si
                LEFT JOIN customers c ON c.id = si.customer_id
                WHERE si.sale_date = ?
                ORDER BY si.id ASC
                """,
                (sale_date,),
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        total_discount = sum(float(r.get("discount") or 0.0) for r in rows)
        total_bill_amount = sum(float(r.get("bill_amount") or 0.0) for r in rows)

        summary = {
            "total_bills": len(rows),
            "total_discount": round(total_discount, 2),
            "total_bill_amount": round(total_bill_amount, 2),
        }
        return {"rows": rows, "summary": summary}

    # ── 2. Daily Itemwise Sales ────────────────────────────────────────
    @staticmethod
    def get_daily_itemwise_sales(sale_date: str) -> Dict[str, Any]:
        """All item lines for a single date.
        
        Note:
            Bill amount belongs to the parent invoice and may repeat across lines.
            Line amount is the actual sold item amount.
        """
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT
                    si.id AS invoice_id,
                    si.bill_no,
                    si.patient_name AS patient_name,
                    COALESCE(si.sale_type, 'Cash') AS voucher_type,
                    COALESCE(sii.item_id, 0) AS item_id,
                    COALESCE(i.item_name, 'Unknown Item') AS item_name,
                    COALESCE(u.unit_name, '') AS unit_name,
                    COALESCE(sii.mrp, 0.0) AS mrp,
                    COALESCE(sii.sale_qty, 0.0) AS quantity,
                    COALESCE(sii.amount, 0.0) AS amount,
                    COALESCE(sii.batch_no, '') AS batch_no,
                    COALESCE(sii.expiry, '') AS expiry,
                    COALESCE(sii.discount_amount, 0.0) AS discount,
                    COALESCE(si.net_amount, 0.0) AS bill_amount
                FROM sales_invoices si
                JOIN sales_invoice_items sii ON sii.sales_invoice_id = si.id
                LEFT JOIN items i ON i.id = sii.item_id
                LEFT JOIN units u ON u.id = i.unit_id
                WHERE si.sale_date = ?
                ORDER BY si.id ASC, sii.id ASC
                """,
                (sale_date,),
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        total_qty = sum(float(r.get("quantity") or 0.0) for r in rows)
        total_amount = sum(float(r.get("amount") or 0.0) for r in rows)
        total_discount = sum(float(r.get("discount") or 0.0) for r in rows)

        # Unique bills for bill_amount calculation
        unique_bills: Dict[int, float] = {}
        for r in rows:
            inv_id = r["invoice_id"]
            if inv_id not in unique_bills:
                unique_bills[inv_id] = float(r.get("bill_amount") or 0.0)

        total_bill_amount = sum(unique_bills.values())

        summary = {
            "total_lines": len(rows),
            "total_qty": round(total_qty, 2),
            "total_amount": round(total_amount, 2),
            "total_discount": round(total_discount, 2),
            "total_bills": len(unique_bills),
            "total_bill_amount": round(total_bill_amount, 2),
        }
        return {"rows": rows, "summary": summary}

    # ── 3. Companywise Sales ───────────────────────────────────────────
    @staticmethod
    def get_companywise_sales(
        from_date: str, to_date: str, company_id: int
    ) -> Dict[str, Any]:
        """Item & batch sales for a company in date range."""
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT
                    i.id AS item_id,
                    i.item_name,
                    COALESCE(u.unit_name, '') AS unit_name,
                    COALESCE(NULLIF(sii.pack_size, ''), i.pack_size, '') AS pack_size,
                    COALESCE(sii.batch_no, '') AS batch_no,
                    COALESCE(sii.mrp, 0.0) AS mrp,
                    SUM(COALESCE(sii.sale_qty, 0.0)) AS sales_qty,
                    SUM(COALESCE(sii.amount, 0.0)) AS amount
                FROM sales_invoice_items sii
                JOIN sales_invoices si ON si.id = sii.sales_invoice_id
                JOIN items i ON i.id = sii.item_id
                LEFT JOIN units u ON u.id = i.unit_id
                WHERE i.company_id = ?
                  AND si.sale_date >= ?
                  AND si.sale_date <= ?
                GROUP BY i.id, i.item_name, u.unit_name, sii.batch_no, sii.mrp, COALESCE(NULLIF(sii.pack_size, ''), i.pack_size, '')
                ORDER BY i.item_name COLLATE NOCASE ASC, sii.batch_no ASC
                """,
                (company_id, from_date, to_date),
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        total_qty = sum(float(r.get("sales_qty") or 0.0) for r in rows)
        total_amount = sum(float(r.get("amount") or 0.0) for r in rows)
        distinct_items = len({r["item_id"] for r in rows})

        summary = {
            "total_records": len(rows),
            "distinct_items": distinct_items,
            "total_qty": round(total_qty, 2),
            "total_amount": round(total_amount, 2),
        }
        return {"rows": rows, "summary": summary}

    # ── 4. Itemwise Sales ──────────────────────────────────────────────
    @staticmethod
    def get_itemwise_sales(
        from_date: str, to_date: str, item_id: int
    ) -> Dict[str, Any]:
        """Chronological sales transactions for a single item in date range."""
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT
                    si.sale_date,
                    COALESCE(si.sale_type, 'Cash') AS voucher_type,
                    si.bill_no,
                    si.patient_name AS original_patient_name,
                    COALESCE(NULLIF(si.patient_name, ''), c.customer_name, 'WALKIN') AS patient_name,
                    COALESCE(sii.batch_no, '') AS batch_no,
                    COALESCE(sii.mrp, 0.0) AS mrp,
                    COALESCE(sii.sale_qty, 0.0) AS quantity,
                    COALESCE(sii.amount, 0.0) AS amount
                FROM sales_invoice_items sii
                JOIN sales_invoices si ON si.id = sii.sales_invoice_id
                LEFT JOIN customers c ON c.id = si.customer_id
                WHERE sii.item_id = ?
                  AND si.sale_date >= ?
                  AND si.sale_date <= ?
                ORDER BY si.sale_date ASC, si.id ASC, sii.id ASC
                """,
                (item_id, from_date, to_date),
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        total_qty = sum(float(r.get("quantity") or 0.0) for r in rows)
        total_amount = sum(float(r.get("amount") or 0.0) for r in rows)

        summary = {
            "total_records": len(rows),
            "total_qty": round(total_qty, 2),
            "total_amount": round(total_amount, 2),
        }
        return {"rows": rows, "summary": summary}

    # ── 5. Daily Profit Calculation ────────────────────────────────────
    @staticmethod
    def get_daily_profit_calculation(
        from_date: str, to_date: str
    ) -> Dict[str, Any]:
        """Daily cash and trading profit calculation across the given date range.
        
        Columns:
            Voucher Date, Cash Receipt, Cash Sales, Total Cash Received,
            Cash Payment, Cash Sales Return, Net Cash Received,
            Bank Payment, Credit Sales, Net Sales, Net Purchase, Net Profit
        """
        conn = get_connection()
        try:
            # Collect all relevant dates in the range
            dates_query = """
                SELECT DISTINCT d FROM (
                    SELECT sale_date AS d FROM sales_invoices WHERE sale_date >= ? AND sale_date <= ?
                    UNION
                    SELECT voucher_date AS d FROM purchase_invoices WHERE voucher_date >= ? AND voucher_date <= ?
                    UNION
                    SELECT receipt_date AS d FROM customer_receipts WHERE receipt_date >= ? AND receipt_date <= ?
                    UNION
                    SELECT payment_date AS d FROM supplier_payments WHERE payment_date >= ? AND payment_date <= ?
                    UNION
                    SELECT voucher_date AS d FROM credit_notes WHERE voucher_date >= ? AND voucher_date <= ?
                ) ORDER BY d ASC
            """
            cur = conn.execute(
                dates_query,
                (from_date, to_date, from_date, to_date, from_date, to_date, from_date, to_date, from_date, to_date),
            )
            distinct_dates = [r[0] for r in cur.fetchall() if r[0]]

            # If no transaction dates found and from_date == to_date, include the single date with 0s
            if not distinct_dates and from_date == to_date:
                distinct_dates = [from_date]

            cash_expr = sql_cash_expr()
            upi_expr = sql_upi_expr()
            card_expr = sql_card_expr()
            credit_expr = sql_credit_expr()

            rows: List[Dict[str, Any]] = []
            for d in distinct_dates:
                # 1. Cash Receipt: customer receipts in Cash mode
                cr = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0.0) FROM customer_receipts WHERE receipt_date = ? AND receipt_mode = 'Cash'",
                    (d,),
                ).fetchone()[0]

                # 2. Sales by payment leg (day-end cash drawer counts ONLY cash part;
                # legacy NULL-split rows preserve legacy sale_type='Cash' fallback).
                sales_split_row = conn.execute(
                    f"""
                    SELECT
                        COALESCE(SUM({cash_expr}), 0.0) AS cash_sales,
                        COALESCE(SUM({upi_expr}), 0.0) AS upi_sales,
                        COALESCE(SUM({card_expr}), 0.0) AS card_sales,
                        COALESCE(SUM({credit_expr}), 0.0) AS credit_sales,
                        COALESCE(SUM(net_amount), 0.0) AS net_sales
                    FROM sales_invoices
                    WHERE sale_date = ?
                    """,
                    (d,),
                ).fetchone()
                cs = float(sales_split_row[0] or 0.0)
                upi_s = float(sales_split_row[1] or 0.0)
                card_s = float(sales_split_row[2] or 0.0)
                crs = float(sales_split_row[3] or 0.0)
                ns = float(sales_split_row[4] or 0.0)

                # 3. Total Cash Received: Cash Receipt + Cash Sales
                tot_cr = cr + cs

                # 4. Cash Payment: supplier payments in Cash mode
                cp = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0.0) FROM supplier_payments WHERE payment_date = ? AND payment_mode = 'Cash'",
                    (d,),
                ).fetchone()[0]

                # 5. Cash Sales Return: credit notes on that date
                csr = conn.execute(
                    "SELECT COALESCE(SUM(total_amount), 0.0) FROM credit_notes WHERE voucher_date = ?",
                    (d,),
                ).fetchone()[0]

                # 6. Net Cash Received: Total Cash Received - Cash Payment - Cash Sales Return
                net_cr = tot_cr - cp - csr

                # 7. Bank Payment: supplier payments in non-Cash mode (Bank/Cheque)
                bp = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0.0) FROM supplier_payments WHERE payment_date = ? AND payment_mode != 'Cash'",
                    (d,),
                ).fetchone()[0]

                # 8. Credit Sales: already extracted cleanly via sql_credit_expr()
                # 9. Net Sales: all sales invoices on that date (ns)

                # 10. Net Purchase: purchase invoices on that date
                np = conn.execute(
                    "SELECT COALESCE(SUM(net_amount), 0.0) FROM purchase_invoices WHERE voucher_date = ?",
                    (d,),
                ).fetchone()[0]

                # 11. Net Profit: Net Sales - Net Purchase
                nprof = ns - np

                rows.append({
                    "voucher_date": d,
                    "cash_receipt": round(cr, 2),
                    "cash_sales": round(cs, 2),
                    "upi_sales": round(upi_s, 2),
                    "card_sales": round(card_s, 2),
                    "total_cash_received": round(tot_cr, 2),
                    "cash_payment": round(cp, 2),
                    "cash_sales_return": round(csr, 2),
                    "net_cash_received": round(net_cr, 2),
                    "bank_payment": round(bp, 2),
                    "credit_sales": round(crs, 2),
                    "net_sales": round(ns, 2),
                    "net_purchase": round(np, 2),
                    "net_profit": round(nprof, 2),
                })
        finally:
            conn.close()

        totals = {
            "cash_receipt": round(sum(r["cash_receipt"] for r in rows), 2),
            "cash_sales": round(sum(r["cash_sales"] for r in rows), 2),
            "upi_sales": round(sum(r["upi_sales"] for r in rows), 2),
            "card_sales": round(sum(r["card_sales"] for r in rows), 2),
            "total_cash_received": round(sum(r["total_cash_received"] for r in rows), 2),
            "cash_payment": round(sum(r["cash_payment"] for r in rows), 2),
            "cash_sales_return": round(sum(r["cash_sales_return"] for r in rows), 2),
            "net_cash_received": round(sum(r["net_cash_received"] for r in rows), 2),
            "bank_payment": round(sum(r["bank_payment"] for r in rows), 2),
            "credit_sales": round(sum(r["credit_sales"] for r in rows), 2),
            "net_sales": round(sum(r["net_sales"] for r in rows), 2),
            "net_purchase": round(sum(r["net_purchase"] for r in rows), 2),
            "net_profit": round(sum(r["net_profit"] for r in rows), 2),
        }
        return {"rows": rows, "summary": totals}

    # ── 6. Daily Profit Itemwise ───────────────────────────────────────
    @staticmethod
    def get_daily_profit_itemwise(
        from_date: str, to_date: str
    ) -> Dict[str, Any]:
        """Itemwise sales margin (Sales Amount vs Purchase Cost).
        
        Calculates item sales value and cost of goods sold based on the batch
        purchase rate normalized by pack factor:
            unit_cost = purchase_rate / pack_factor(pack_size)
            purchase_cost = sale_qty * unit_cost
            net_profit = sales_amount - purchase_cost
        """
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT
                    i.id AS item_id,
                    i.item_name,
                    COALESCE(u.unit_name, '') AS unit_name,
                    COALESCE(NULLIF(sii.pack_size, ''), i.pack_size, '1') AS pack_size,
                    sii.sale_qty,
                    sii.amount,
                    COALESCE(NULLIF(sb.purchase_rate, 0), NULLIF(sb.net_rate, 0), i.rate, 0.0) AS purchase_rate
                FROM sales_invoice_items sii
                JOIN sales_invoices si ON si.id = sii.sales_invoice_id
                JOIN items i ON i.id = sii.item_id
                LEFT JOIN units u ON u.id = i.unit_id
                LEFT JOIN stock_batches sb ON sb.id = sii.stock_batch_id
                WHERE si.sale_date >= ? AND si.sale_date <= ?
                ORDER BY i.item_name COLLATE NOCASE ASC
                """,
                (from_date, to_date),
            )
            raw_rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        # Group and compute by item
        grouped: Dict[int, Dict[str, Any]] = {}
        for r in raw_rows:
            item_id = r["item_id"]
            qty = float(r.get("sale_qty") or 0.0)
            amt = float(r.get("amount") or 0.0)
            rate = float(r.get("purchase_rate") or 0.0)
            cost_unknown = rate <= 0.0
            if cost_unknown:
                cost = 0.0
            else:
                factor = pack_factor(r.get("pack_size", "1"))
                unit_cost = (rate / factor) if factor > 0 else rate
                cost = qty * unit_cost

            if item_id not in grouped:
                grouped[item_id] = {
                    "item_id": item_id,
                    "item_name": r["item_name"],
                    "unit_name": r["unit_name"],
                    "sales_qty": 0.0,
                    "sales_amount": 0.0,
                    "known_cost_sales": 0.0,
                    "purchase_cost": 0.0,
                    "cost_not_recorded_count": 0,
                }
            grouped[item_id]["sales_qty"] += qty
            grouped[item_id]["sales_amount"] += amt
            if cost_unknown:
                grouped[item_id]["cost_not_recorded_count"] += 1
            else:
                grouped[item_id]["known_cost_sales"] += amt
                grouped[item_id]["purchase_cost"] += cost

        rows: List[Dict[str, Any]] = []
        for g in sorted(grouped.values(), key=lambda x: str(x["item_name"]).upper()):
            sales_amt = round(g["sales_amount"], 2)
            purch_cost = round(g["purchase_cost"], 2)
            profit = round(g["known_cost_sales"] - purch_cost, 2)
            cnr_count = int(g["cost_not_recorded_count"])
            rows.append({
                "item_id": g["item_id"],
                "item_name": g["item_name"],
                "unit_name": g["unit_name"],
                "sales_qty": round(g["sales_qty"], 2),
                "sales": sales_amt,
                "purchase": purch_cost,
                "net_profit": profit,
                "cost_not_recorded": cnr_count > 0,
                "cost_not_recorded_count": cnr_count,
            })

        total_cnr_lines = sum(r["cost_not_recorded_count"] for r in rows)
        total_cnr_items = sum(1 for r in rows if r["cost_not_recorded"])
        total_cnr_sales = round(
            sum(g["sales_amount"] - g["known_cost_sales"] for g in grouped.values()), 2
        )
        summary = {
            "total_items": len(rows),
            "total_qty": round(sum(r["sales_qty"] for r in rows), 2),
            "total_sales": round(sum(r["sales"] for r in rows), 2),
            "total_purchase": round(sum(r["purchase"] for r in rows), 2),
            "total_net_profit": round(sum(r["net_profit"] for r in rows), 2),
            "cost_not_recorded_count": total_cnr_lines,
            "cost_not_recorded_items": total_cnr_items,
            "cost_not_recorded_sales": total_cnr_sales,
        }
        return {"rows": rows, "summary": summary}

    # ── 7. Daily Profit Calculation (Unit Cost with Free Qty & Discount) ─
    @staticmethod
    def get_daily_profit_cost_calculation(
        from_date: str,
        to_date: str,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Calculates actual medicine purchase cost per tablet/unit accounting for
        free quantities and purchase discounts, then computes profit on quantities sold.

        Columns:
            1. Sr. No.
            2. Medicine Name
            3. Company Name
            4. Batch Number
            5. Total Quantity Sold
            6. Actual Selling Rate
            7. Purchase Rate
            8. Free Quantity
            9. Purchase Discount
            10. Actual Net Purchase Cost Per Tablet
            11. Total Net Sales
            12. Total Purchase Cost of Sold Quantity
            13. Total Profit
        """
        conn = get_connection()
        try:
            query = """
                SELECT
                    si.sale_date,
                    sii.item_id,
                    i.item_name,
                    COALESCE(c.company_name, '') AS company_name,
                    COALESCE(sii.batch_no, sb.batch_no, '') AS batch_no,
                    COALESCE(NULLIF(sii.pack_size, ''), sb.pack_size, i.pack_size, '1') AS pack_size,
                    sii.sale_qty,
                    sii.amount AS sales_amount,
                    COALESCE(sb.purchase_rate, 0.0) AS sb_purchase_rate,
                    COALESCE(sb.net_rate, 0.0) AS sb_net_rate,
                    COALESCE(i.rate, 0.0) AS item_rate,
                    i.tax_structure,
                    i.legacy_tax_id
                FROM sales_invoice_items sii
                JOIN sales_invoices si ON si.id = sii.sales_invoice_id
                JOIN items i ON i.id = sii.item_id
                LEFT JOIN companies c ON c.id = i.company_id
                LEFT JOIN stock_batches sb ON sb.id = sii.stock_batch_id
                WHERE si.sale_date >= ? AND si.sale_date <= ?
            """
            params: List[Any] = [from_date, to_date]
            if item_id:
                query += " AND sii.item_id = ?"
                params.append(item_id)
            if company_id:
                query += " AND i.company_id = ?"
                params.append(company_id)

            query += " ORDER BY i.item_name COLLATE NOCASE ASC, sii.batch_no ASC"
            cur = conn.execute(query, tuple(params))
            sales_rows = [dict(r) for r in cur.fetchall()]

            # Also check sales returns (credit notes) in this date range
            cn_query = """
                SELECT
                    cn.voucher_date,
                    cni.item_id,
                    COALESCE(cni.batch_no, '') AS batch_no,
                    SUM(COALESCE(cni.return_qty, 0.0)) AS return_qty,
                    SUM(COALESCE(cni.amount, 0.0)) AS return_amount
                FROM credit_note_items cni
                JOIN credit_notes cn ON cn.id = cni.credit_note_id
                WHERE cn.voucher_date >= ? AND cn.voucher_date <= ?
            """
            cn_params: List[Any] = [from_date, to_date]
            if item_id:
                cn_query += " AND cni.item_id = ?"
                cn_params.append(item_id)
            cn_query += " GROUP BY cn.voucher_date, cni.item_id, cni.batch_no"
            cn_cur = conn.execute(cn_query, tuple(cn_params))
            returns_map: Dict[Tuple[int, str], Dict[str, float]] = {}
            returns_by_date_map: Dict[Tuple[str, int, str], Dict[str, float]] = {}
            for r in cn_cur.fetchall():
                key = (r["item_id"], r["batch_no"])
                r_qty = float(r["return_qty"] or 0.0)
                r_amt = float(r["return_amount"] or 0.0)
                if key not in returns_map:
                    returns_map[key] = {"return_qty": 0.0, "return_amount": 0.0}
                returns_map[key]["return_qty"] += r_qty
                returns_map[key]["return_amount"] += r_amt

                d_key = (str(r["voucher_date"]), r["item_id"], r["batch_no"])
                returns_by_date_map[d_key] = {"return_qty": r_qty, "return_amount": r_amt}

            # Group sales by (item_id, batch_no) and by (sale_date, item_id, batch_no)
            grouped: Dict[Tuple[int, str], Dict[str, Any]] = {}
            day_grouped: Dict[str, Dict[Tuple[int, str], Dict[str, float]]] = {}
            for r in sales_rows:
                key = (r["item_id"], r["batch_no"])
                s_date = str(r["sale_date"])
                if key not in grouped:
                    grouped[key] = {
                        "item_id": r["item_id"],
                        "item_name": r["item_name"],
                        "company_name": r["company_name"],
                        "batch_no": r["batch_no"],
                        "pack_size": r["pack_size"],
                        "sb_purchase_rate": r["sb_purchase_rate"],
                        "sb_net_rate": r["sb_net_rate"],
                        "item_rate": r["item_rate"],
                        "tax_structure": r.get("tax_structure", ""),
                        "legacy_tax_id": r.get("legacy_tax_id"),
                        "sale_qty": 0.0,
                        "sales_amount": 0.0,
                    }
                s_qty = float(r.get("sale_qty") or 0.0)
                s_amt = float(r.get("sales_amount") or 0.0)
                grouped[key]["sale_qty"] += s_qty
                grouped[key]["sales_amount"] += s_amt

                if s_date not in day_grouped:
                    day_grouped[s_date] = {}
                if key not in day_grouped[s_date]:
                    day_grouped[s_date][key] = {"sale_qty": 0.0, "sales_amount": 0.0}
                day_grouped[s_date][key]["sale_qty"] += s_qty
                day_grouped[s_date][key]["sales_amount"] += s_amt

            # Deduct returns from grouped and day_grouped
            for key, ret in returns_map.items():
                if key in grouped:
                    grouped[key]["sale_qty"] = max(0.0, grouped[key]["sale_qty"] - ret["return_qty"])
                    grouped[key]["sales_amount"] = max(0.0, grouped[key]["sales_amount"] - ret["return_amount"])

            for (d, item_id_val, batch_no_val), ret in returns_by_date_map.items():
                key = (item_id_val, batch_no_val)
                if d in day_grouped and key in day_grouped[d]:
                    day_grouped[d][key]["sale_qty"] = max(0.0, day_grouped[d][key]["sale_qty"] - ret["return_qty"])
                    day_grouped[d][key]["sales_amount"] = max(0.0, day_grouped[d][key]["sales_amount"] - ret["return_amount"])

            # Compute purchase cost and profit for each group
            rows: List[Dict[str, Any]] = []
            cost_map: Dict[Tuple[int, str], float] = {}
            cost_unknown_map: Dict[Tuple[int, str], bool] = {}
            sr_no = 1
            for key in sorted(grouped.keys(), key=lambda k: (grouped[k]["item_name"].upper(), grouped[k]["batch_no"].upper())):
                g = grouped[key]
                sold_qty = round(g["sale_qty"], 2)
                net_sales = round(g["sales_amount"], 2)
                if sold_qty <= 0:
                    continue

                actual_selling_rate = round(net_sales / sold_qty, 2) if sold_qty > 0 else 0.0

                # Look up purchase invoice items for this batch
                p_cur = conn.execute(
                    """
                    SELECT
                        pii.pay_qty,
                        pii.free_qty,
                        pii.rate,
                        pii.discount,
                        pii.gst_percent,
                        pii.purchase_rate,
                        pii.net_rate,
                        COALESCE(NULLIF(pii.pack_size, ''), ?) AS pack_size
                    FROM purchase_invoice_items pii
                    JOIN purchase_invoices pi ON pi.id = pii.purchase_invoice_id
                    WHERE pii.item_id = ? AND pii.batch_no = ?
                    ORDER BY pi.voucher_date DESC, pii.id DESC
                    """,
                    (g["pack_size"], g["item_id"], g["batch_no"]),
                )
                p_records = [dict(pr) for pr in p_cur.fetchall()]

                factor = pack_factor(g.get("pack_size") or "1")

                # Resolve GST percentage for this item from Item Master
                item_gst_val = rate_percent(g.get("tax_structure"), g.get("legacy_tax_id"))
                applied_gst_pct = 0.0

                if p_records:
                    total_gross = 0.0
                    total_discount_amt = 0.0
                    total_gst_amt = 0.0
                    total_received_units = 0.0
                    total_pay_units = 0.0
                    total_free_units = 0.0

                    for pr in p_records:
                        p_factor = pack_factor(pr.get("pack_size") or g.get("pack_size") or "1")
                        pay_q = float(pr.get("pay_qty") or 0.0)
                        free_q = float(pr.get("free_qty") or 0.0)
                        pr_rate = float(pr.get("rate") or 0.0)
                        if pr_rate == 0.0:
                            pr_rate = float(pr.get("purchase_rate") or 0.0)
                        disc_pct = float(pr.get("discount") or 0.0)

                        gross = pay_q * pr_rate
                        disc_val = gross * (disc_pct / 100.0)
                        taxable = gross - disc_val

                        # Prioritize GST % from Item Master as requested
                        if item_gst_val is not None:
                            gst_pct = float(item_gst_val)
                        elif pr.get("gst_percent") is not None:
                            gst_pct = float(pr.get("gst_percent") or 0.0)
                        else:
                            gst_pct = 0.0
                        applied_gst_pct = gst_pct

                        gst_val = taxable * (gst_pct / 100.0)

                        total_gross += gross
                        total_discount_amt += disc_val
                        total_gst_amt += gst_val
                        total_received_units += (pay_q + free_q) * p_factor
                        total_pay_units += pay_q * p_factor
                        total_free_units += free_q * p_factor

                    if total_received_units > 0:
                        net_purchase = total_gross - total_discount_amt + total_gst_amt
                        cost_unknown = net_purchase <= 0.0
                        actual_cost_per_tablet = 0.0 if cost_unknown else round(net_purchase / total_received_units, 2)
                        purch_rate = round(total_gross / total_pay_units, 2) if total_pay_units > 0 else round(pr_rate / p_factor, 2)
                        purch_discount = round((total_discount_amt / total_gross) * 100.0, 2) if total_gross > 0 else 0.0
                        free_quantity = round(total_free_units, 2)
                    else:
                        pr_rate = float(p_records[0].get("rate") or p_records[0].get("purchase_rate") or 0.0)
                        cost_unknown = pr_rate <= 0.0
                        purch_rate = round(pr_rate / factor, 2) if factor > 0 else round(pr_rate, 2)
                        actual_cost_per_tablet = 0.0 if cost_unknown else round(purch_rate * (1.0 + applied_gst_pct / 100.0), 2)
                        purch_discount = 0.0
                        free_quantity = 0.0
                else:
                    # Fallback to stock_batch / item rate
                    gst_pct = float(item_gst_val) if item_gst_val is not None else 0.0
                    applied_gst_pct = gst_pct
                    sb_net = float(g.get("sb_net_rate") or 0.0)
                    sb_purch = float(g.get("sb_purchase_rate") or 0.0)
                    base_rate = float(g.get("item_rate") or 0.0)
                    if sb_net > 0.0:
                        # sb_net_rate already includes GST and free qty
                        cost_unknown = False
                        actual_cost_per_tablet = round(sb_net / factor, 2)
                        purch_rate = actual_cost_per_tablet
                    elif sb_purch > 0.0:
                        # sb_purchase_rate already includes GST per paid pack
                        cost_unknown = False
                        actual_cost_per_tablet = round(sb_purch / factor, 2)
                        purch_rate = actual_cost_per_tablet
                    elif base_rate > 0.0:
                        cost_unknown = False
                        actual_cost_per_tablet = round((base_rate * (1.0 + gst_pct / 100.0)) / factor, 2) if factor > 0 else round(base_rate * (1.0 + gst_pct / 100.0), 2)
                        purch_rate = round(base_rate / factor, 2) if factor > 0 else round(base_rate, 2)
                    else:
                        cost_unknown = True
                        actual_cost_per_tablet = 0.0
                        purch_rate = 0.0
                    purch_discount = 0.0
                    free_quantity = 0.0

                cost_unknown_map[key] = cost_unknown
                if cost_unknown:
                    cost_map[key] = 0.0
                    total_purch_cost = 0.0
                    profit = 0.0
                else:
                    cost_map[key] = actual_cost_per_tablet
                    total_purch_cost = round(sold_qty * actual_cost_per_tablet, 2)
                    profit = round(net_sales - total_purch_cost, 2)

                rows.append({
                    "sr_no": sr_no,
                    "item_id": g["item_id"],
                    "item_name": g["item_name"],
                    "company_name": g["company_name"],
                    "batch_no": g["batch_no"],
                    "total_sold_qty": sold_qty,
                    "actual_selling_rate": actual_selling_rate,
                    "purchase_rate": purch_rate,
                    "free_qty": free_quantity,
                    "purchase_discount": purch_discount,
                    "gst_percent": applied_gst_pct,
                    "actual_cost_per_tablet": actual_cost_per_tablet,
                    "total_net_sales": net_sales,
                    "total_purchase_cost": total_purch_cost,
                    "total_profit": profit,
                    "cost_not_recorded": cost_unknown,
                })
                sr_no += 1

            # Build day-wise breakdown for multi-day queries
            daily_rows: List[Dict[str, Any]] = []
            for d in sorted(day_grouped.keys()):
                d_net_sales = 0.0
                d_purchase_cost = 0.0
                d_profit = 0.0
                d_cost_not_recorded = 0
                for d_key, d_vals in day_grouped[d].items():
                    s_qty = d_vals["sale_qty"]
                    s_amt = d_vals["sales_amount"]
                    d_net_sales += s_amt
                    if cost_unknown_map.get(d_key, False):
                        if s_qty > 0:
                            d_cost_not_recorded += 1
                    else:
                        c_tab = cost_map.get(d_key, 0.0)
                        p_cost = s_qty * c_tab
                        d_purchase_cost += p_cost
                        d_profit += (s_amt - p_cost)
                if d_net_sales > 0 or d_purchase_cost > 0:
                    daily_rows.append({
                        "date": d,
                        "total_net_sales": round(d_net_sales, 2),
                        "total_purchase_cost": round(d_purchase_cost, 2),
                        "total_profit": round(d_profit, 2),
                        "cost_not_recorded_count": d_cost_not_recorded,
                    })

            cnr_count = sum(1 for r in rows if r["cost_not_recorded"])
            cnr_sales = round(sum(r["total_net_sales"] for r in rows if r["cost_not_recorded"]), 2)
            summary = {
                "total_records": len(rows),
                "total_sold_qty": round(sum(r["total_sold_qty"] for r in rows), 2),
                "total_net_sales": round(sum(r["total_net_sales"] for r in rows), 2),
                "total_purchase_cost": round(sum(r["total_purchase_cost"] for r in rows), 2),
                "total_profit": round(sum(r["total_profit"] for r in rows), 2),
                "cost_not_recorded_count": cnr_count,
                "cost_not_recorded_sales": cnr_sales,
            }
            return {"rows": rows, "summary": summary, "daily_rows": daily_rows}
        finally:
            conn.close()

