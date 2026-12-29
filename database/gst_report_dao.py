"""GST Report DAO — Complete Input/Output/Returns/GSTR-1 GST Reporting.

Read-only report aggregating REAL stored GST values across:
- Purchase GST (Input): ``purchase_invoices`` + ``purchase_invoice_items``
- Sales GST (Output): ``sales_invoices`` + ``sales_invoice_items``
- Credit Notes (Output Return): ``credit_notes`` + ``credit_note_items``
- Debit Notes (Input Return): ``debit_notes`` + ``debit_note_items``

Legacy handling guarantees (never invent GST numbers):
- Sales / Credit Note / Debit Note rows where ``taxable_amount IS NULL``
  are NEVER mixed into GST totals; they are counted separately in
  ``legacy_unrecorded`` ("GST not recorded (old bills)").
- Purchase rows where ``cgst_amount``, ``sgst_amount``, and ``igst_amount``
  are all ``NULL`` keep ``gst_split_recorded = False`` and ``None`` splits
  ("Not recorded"), rather than fabricating a 50/50 CGST/SGST split.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Optional

from database.connection import get_connection
from database.settings_dao import SettingsDAO
from database.tax_structures import (
    extract_gstin_state_code,
    normalize_gstin,
    normalize_hsn_code,
)

STANDARD_GST_SLABS: tuple[float, ...] = (0.0, 5.0, 12.0, 18.0, 28.0)


def _r2(value: object) -> float:
    return round(float(value or 0.0), 2)


def _resolve_gstin(raw_primary: object, *fallbacks: object) -> str:
    for cand in (raw_primary, *fallbacks):
        if cand and extract_gstin_state_code(cand):
            return normalize_gstin(cand)
    return normalize_gstin(raw_primary)


class GSTReportDAO:
    """Read-only GST Report over Purchase, Sales, Credit Note, and Debit Note data."""

    # ── Purchase GST (Input) ────────────────────────────────────────
    @staticmethod
    def get_purchase_gst_report(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
        customer_id: Optional[int] = None,
    ) -> dict:
        """Purchase GST (Input) detail rows + summary for the given filters."""
        if customer_id is not None and supplier_id is None:
            return {"rows": [], "summary": GSTReportDAO._summarize([])}

        clauses: list[str] = []
        params: list = []

        if from_date:
            clauses.append("pi.voucher_date >= ?")
            params.append(from_date)
        if to_date:
            clauses.append("pi.voucher_date <= ?")
            params.append(to_date)
        if supplier_id is not None:
            clauses.append("pi.supplier_id = ?")
            params.append(supplier_id)
        if item_id is not None:
            clauses.append("pii.item_id = ?")
            params.append(item_id)
        if company_id is not None:
            clauses.append("i.company_id = ?")
            params.append(company_id)
        if gst_percent is not None:
            clauses.append("pii.gst_percent = ?")
            params.append(gst_percent)
        if invoice_no:
            clauses.append("pi.invoice_no LIKE ?")
            params.append(f"%{invoice_no}%")
        if voucher_no:
            clauses.append("pi.voucher_no LIKE ?")
            params.append(f"%{voucher_no}%")

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

        conn = get_connection()
        try:
            raw_rows = conn.execute(
                f"""
                SELECT
                    pi.id                                  AS purchase_id,
                    pi.voucher_no                          AS voucher_no,
                    pi.voucher_date                        AS voucher_date,
                    pi.invoice_no                          AS invoice_no,
                    pi.invoice_date                        AS invoice_date,
                    s.supplier_name                        AS supplier_name,
                    COALESCE(s.gstin, '')                  AS raw_sup_gstin,
                    COALESCE(s.sales_tax_no, '')           AS raw_sup_st_no,
                    COALESCE(al.tax_no, '')                AS raw_sup_ledger_tax_no,
                    COALESCE(s.state, '')                  AS supplier_state,
                    i.item_name                            AS item_name,
                    co.company_name                        AS company_name,
                    u.unit_name                            AS unit_name,
                    COALESCE(NULLIF(TRIM(pii.hsn_code), ''), NULLIF(TRIM(i.hsn_code), ''), '') AS hsn_code,
                    pii.batch_no                           AS batch_no,
                    pii.pay_qty                            AS pay_qty,
                    pii.free_qty                           AS free_qty,
                    pii.gst_percent                        AS gst_percent,
                    COALESCE(pii.header_discount_share, 0.0) AS header_discount_share,
                    COALESCE(pii.taxable_amount, pii.amount) AS taxable_amount,
                    pii.cgst_amount                        AS cgst_amount,
                    pii.sgst_amount                        AS sgst_amount,
                    pii.igst_amount                        AS igst_amount,
                    pii.gst_amount                         AS gst_amount,
                    pii.amount                             AS amount,
                    COALESCE(pi.is_composition, 0)         AS is_composition,
                    pi.bill_discount                       AS bill_discount,
                    pi.gst_amount                          AS bill_gst_amount,
                    pi.net_amount                          AS bill_net_amount
                FROM purchase_invoices pi
                JOIN purchase_invoice_items pii
                     ON pii.purchase_invoice_id = pi.id
                LEFT JOIN items i
                       ON i.id = pii.item_id
                LEFT JOIN units u
                       ON u.id = i.unit_id
                LEFT JOIN companies co
                       ON co.id = i.company_id
                LEFT JOIN suppliers s
                       ON s.id = pi.supplier_id
                LEFT JOIN account_ledgers al
                       ON al.id = s.ledger_id
                {where}
                ORDER BY pi.voucher_date, pi.id, pii.id
                """,
                params,
            ).fetchall()
        finally:
            conn.close()

        rows: list[dict] = []
        for raw in raw_rows:
            r = dict(raw)
            sup_gstin = _resolve_gstin(
                r.pop("raw_sup_gstin", ""),
                r.pop("raw_sup_st_no", ""),
                r.pop("raw_sup_ledger_tax_no", ""),
            )
            r["supplier_gstin"] = sup_gstin
            split_recorded = (
                r["cgst_amount"] is not None
                or r["sgst_amount"] is not None
                or r["igst_amount"] is not None
            )
            r["gst_split_recorded"] = split_recorded
            if split_recorded:
                r["cgst_amount"] = _r2(r["cgst_amount"])
                r["sgst_amount"] = _r2(r["sgst_amount"])
                r["igst_amount"] = _r2(r["igst_amount"])
            else:
                r["cgst_amount"] = None
                r["sgst_amount"] = None
                r["igst_amount"] = None
            r["taxable_amount"] = _r2(r["taxable_amount"])
            r["gst_amount"] = _r2(r["gst_amount"])
            r["amount"] = _r2(r["amount"])
            r["hsn_code"] = normalize_hsn_code(r.get("hsn_code", ""))
            r["is_composition"] = bool(r.get("is_composition"))
            r["itc_eligible"] = not r["is_composition"]
            rows.append(r)

        return {"rows": rows, "summary": GSTReportDAO._summarize(rows)}

    # ── Purchase GST Rate Summary (grouped by gst_percent) ──────────
    @staticmethod
    def get_gst_rate_summary(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
        customer_id: Optional[int] = None,
        include_standard_slabs: bool = False,
    ) -> list[dict]:
        """Purchase GST rate-wise summary; optionally padded with 0/5/12/18/28."""
        report = GSTReportDAO.get_purchase_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=None,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
            customer_id=customer_id,
        )
        return GSTReportDAO._build_rate_summary(
            report["rows"],
            include_standard_slabs=include_standard_slabs,
            purchase_mode=True,
        )

    # ── Summary only (Purchase backward-compatible) ─────────────────
    @staticmethod
    def get_summary(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
        customer_id: Optional[int] = None,
    ) -> dict:
        """Purchase GST summary only (same filters as get_purchase_gst_report)."""
        return GSTReportDAO.get_purchase_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=gst_percent,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
            customer_id=customer_id,
        )["summary"]

    # ── Sales GST (Output) ──────────────────────────────────────────
    @staticmethod
    def get_sales_gst_report(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
    ) -> dict:
        """Sales GST (Output) detail rows, summary, and legacy unrecorded count."""
        empty_legacy = {
            "bill_count": 0,
            "total_amount": 0.0,
            "unclassified_bill_count": 0,
            "unclassified_total_amount": 0.0,
        }
        if supplier_id is not None and customer_id is None:
            return {
                "rows": [],
                "summary": GSTReportDAO._summarize_sales([], line_filtered=False),
                "legacy_unrecorded": empty_legacy,
            }

        clauses: list[str] = [
            "si.taxable_amount IS NOT NULL",
            "sii.taxable_amount IS NOT NULL",
        ]
        params: list = []

        if from_date:
            clauses.append("si.sale_date >= ?")
            params.append(from_date)
        if to_date:
            clauses.append("si.sale_date <= ?")
            params.append(to_date)
        if customer_id is not None:
            clauses.append("si.customer_id = ?")
            params.append(customer_id)
        if item_id is not None:
            clauses.append("sii.item_id = ?")
            params.append(item_id)
        if company_id is not None:
            clauses.append("i.company_id = ?")
            params.append(company_id)
        if gst_percent is not None:
            clauses.append("sii.gst_percent = ?")
            params.append(gst_percent)
        if invoice_no:
            clauses.append("si.bill_no LIKE ?")
            params.append(f"%{invoice_no}%")
        if voucher_no:
            clauses.append("si.bill_no LIKE ?")
            params.append(f"%{voucher_no}%")

        where = " WHERE " + " AND ".join(clauses)

        # Legacy unrecorded sales query (never mixed into GST totals)
        leg_clauses: list[str] = ["si.taxable_amount IS NULL"]
        leg_params: list = []
        if from_date:
            leg_clauses.append("si.sale_date >= ?")
            leg_params.append(from_date)
        if to_date:
            leg_clauses.append("si.sale_date <= ?")
            leg_params.append(to_date)
        if customer_id is not None:
            leg_clauses.append("si.customer_id = ?")
            leg_params.append(customer_id)
        if invoice_no:
            leg_clauses.append("si.bill_no LIKE ?")
            leg_params.append(f"%{invoice_no}%")
        if voucher_no:
            leg_clauses.append("si.bill_no LIKE ?")
            leg_params.append(f"%{voucher_no}%")
        if item_id is not None or company_id is not None:
            sub_clauses: list[str] = ["sii2.sales_invoice_id = si.id"]
            if item_id is not None:
                sub_clauses.append("sii2.item_id = ?")
                leg_params.append(item_id)
            if company_id is not None:
                sub_clauses.append("i2.company_id = ?")
                leg_params.append(company_id)
            leg_clauses.append(
                "EXISTS (SELECT 1 FROM sales_invoice_items sii2 "
                "LEFT JOIN items i2 ON i2.id = sii2.item_id "
                f"WHERE {' AND '.join(sub_clauses)})"
            )
        leg_where = " WHERE " + " AND ".join(leg_clauses)

        conn = get_connection()
        try:
            raw_rows = conn.execute(
                f"""
                SELECT
                    si.id                          AS sale_id,
                    si.bill_no                     AS bill_no,
                    si.sale_date                   AS sale_date,
                    si.sale_type                   AS sale_type,
                    si.customer_id                 AS customer_id,
                    COALESCE(c.customer_name, '')  AS customer_name,
                    COALESCE(c.gstin, '')          AS raw_cust_gstin,
                    COALESCE(al.tax_no, '')        AS raw_cust_ledger_tax_no,
                    COALESCE(c.state, '')          AS customer_state,
                    COALESCE(si.patient_name, '')  AS patient_name,
                    sii.item_id                    AS item_id,
                    COALESCE(i.item_name, '')      AS item_name,
                    COALESCE(co.company_name, '')  AS company_name,
                    COALESCE(u.unit_name, '')      AS unit_name,
                    COALESCE(NULLIF(TRIM(sii.hsn_code), ''), NULLIF(TRIM(i.hsn_code), ''), '') AS hsn_code,
                    sii.batch_no                   AS batch_no,
                    sii.sale_qty                   AS sale_qty,
                    COALESCE(sii.gst_percent, 0.0) AS gst_percent,
                    COALESCE(sii.header_discount_share, 0.0) AS header_discount_share,
                    sii.taxable_amount             AS taxable_amount,
                    COALESCE(sii.cgst_amount, 0.0) AS cgst_amount,
                    COALESCE(sii.sgst_amount, 0.0) AS sgst_amount,
                    COALESCE(sii.igst_amount, 0.0) AS igst_amount,
                    (sii.amount - COALESCE(sii.header_discount_share, 0.0)) AS net_line_amount,
                    sii.amount                     AS amount,
                    si.discount                    AS bill_discount,
                    si.taxable_amount              AS bill_taxable_amount,
                    COALESCE(si.cgst_amount, 0.0)  AS bill_cgst_amount,
                    COALESCE(si.sgst_amount, 0.0)  AS bill_sgst_amount,
                    COALESCE(si.igst_amount, 0.0)  AS bill_igst_amount,
                    COALESCE(si.total_gst_amount, 0.0) AS bill_total_gst_amount,
                    si.net_amount                  AS bill_net_amount
                FROM sales_invoices si
                JOIN sales_invoice_items sii
                     ON sii.sales_invoice_id = si.id
                LEFT JOIN items i
                       ON i.id = sii.item_id
                LEFT JOIN units u
                       ON u.id = i.unit_id
                LEFT JOIN companies co
                       ON co.id = i.company_id
                LEFT JOIN customers c
                       ON c.id = si.customer_id
                LEFT JOIN account_ledgers al
                       ON al.id = c.ledger_id
                {where}
                ORDER BY si.sale_date, si.id, sii.id
                """,
                params,
            ).fetchall()

            leg_row = conn.execute(
                f"""
                SELECT COUNT(*) AS cnt, COALESCE(SUM(si.net_amount), 0.0) AS tot
                FROM sales_invoices si
                {leg_where}
                """,
                leg_params,
            ).fetchone()
        finally:
            conn.close()

        rows: list[dict] = []
        for raw in raw_rows:
            r = dict(raw)
            cust_gstin = _resolve_gstin(
                r.pop("raw_cust_gstin", ""),
                r.pop("raw_cust_ledger_tax_no", ""),
            )
            r["customer_gstin"] = cust_gstin
            r["b2b_or_b2c"] = "B2B" if extract_gstin_state_code(cust_gstin) else "B2C"
            r["gst_percent"] = float(r["gst_percent"] or 0.0)
            r["taxable_amount"] = _r2(r["taxable_amount"])
            r["cgst_amount"] = _r2(r["cgst_amount"])
            r["sgst_amount"] = _r2(r["sgst_amount"])
            r["igst_amount"] = _r2(r["igst_amount"])
            r["total_gst_amount"] = _r2(
                r["cgst_amount"] + r["sgst_amount"] + r["igst_amount"]
            )
            r["header_discount_share"] = _r2(r.get("header_discount_share"))
            r["net_line_amount"] = _r2(r.get("net_line_amount"))
            r["amount"] = _r2(r["amount"])
            r["hsn_code"] = normalize_hsn_code(r.get("hsn_code", ""))
            rows.append(r)

        line_filtered = (
            item_id is not None or company_id is not None or gst_percent is not None
        )
        leg_cnt = int(leg_row["cnt"] or 0) if leg_row else 0
        leg_tot = _r2(leg_row["tot"]) if leg_row else 0.0
        legacy_unrecorded = {
            "bill_count": leg_cnt if gst_percent is None else 0,
            "total_amount": leg_tot if gst_percent is None else 0.0,
            "unclassified_bill_count": leg_cnt,
            "unclassified_total_amount": leg_tot,
        }
        return {
            "rows": rows,
            "summary": GSTReportDAO._summarize_sales(rows, line_filtered=line_filtered),
            "legacy_unrecorded": legacy_unrecorded,
        }

    # ── Credit Note GST (Output Reversal) ───────────────────────────
    @staticmethod
    def get_credit_note_gst_report(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
    ) -> dict:
        if supplier_id is not None and customer_id is None:
            return {
                "rows": [],
                "summary": GSTReportDAO._summarize_notes([], doc_id_key="credit_note_id", line_filtered=False),
                "legacy_unrecorded": {"note_count": 0, "total_amount": 0.0},
            }

        clauses: list[str] = [
            "cn.taxable_amount IS NOT NULL",
            "cni.taxable_amount IS NOT NULL",
        ]
        params: list = []
        if from_date:
            clauses.append("cn.voucher_date >= ?")
            params.append(from_date)
        if to_date:
            clauses.append("cn.voucher_date <= ?")
            params.append(to_date)
        if customer_id is not None:
            clauses.append("cn.customer_id = ?")
            params.append(customer_id)
        if item_id is not None:
            clauses.append("cni.item_id = ?")
            params.append(item_id)
        if company_id is not None:
            clauses.append("i.company_id = ?")
            params.append(company_id)
        if gst_percent is not None:
            clauses.append("cni.gst_percent = ?")
            params.append(gst_percent)
        if voucher_no:
            clauses.append("cn.voucher_no LIKE ?")
            params.append(f"%{voucher_no}%")
        elif invoice_no:
            clauses.append("cn.voucher_no LIKE ?")
            params.append(f"%{invoice_no}%")
        where = " WHERE " + " AND ".join(clauses)

        leg_clauses: list[str] = ["cn.taxable_amount IS NULL"]
        leg_params: list = []
        if from_date:
            leg_clauses.append("cn.voucher_date >= ?")
            leg_params.append(from_date)
        if to_date:
            leg_clauses.append("cn.voucher_date <= ?")
            leg_params.append(to_date)
        if customer_id is not None:
            leg_clauses.append("cn.customer_id = ?")
            leg_params.append(customer_id)
        if voucher_no:
            leg_clauses.append("cn.voucher_no LIKE ?")
            leg_params.append(f"%{voucher_no}%")
        elif invoice_no:
            leg_clauses.append("cn.voucher_no LIKE ?")
            leg_params.append(f"%{invoice_no}%")
        leg_where = " WHERE " + " AND ".join(leg_clauses)

        conn = get_connection()
        try:
            raw_rows = conn.execute(
                f"""
                SELECT
                    cn.id                         AS credit_note_id,
                    'Credit Note'                 AS note_type,
                    cn.voucher_no                 AS voucher_no,
                    cn.voucher_date               AS voucher_date,
                    cn.customer_id                AS party_id,
                    COALESCE(c.customer_name, '') AS party_name,
                    COALESCE(c.gstin, '')         AS raw_party_gstin,
                    COALESCE(al.tax_no, '')       AS raw_party_ledger_tax_no,
                    cni.item_id                   AS item_id,
                    COALESCE(i.item_name, '')     AS item_name,
                    COALESCE(co.company_name, '') AS company_name,
                    COALESCE(u.unit_name, '')     AS unit_name,
                    COALESCE(i.hsn_code, '')      AS hsn_code,
                    cni.batch_no                  AS batch_no,
                    cni.return_qty                AS qty,
                    COALESCE(cni.gst_percent, 0.0) AS gst_percent,
                    cni.taxable_amount            AS taxable_amount,
                    COALESCE(cni.cgst_amount, 0.0) AS cgst_amount,
                    COALESCE(cni.sgst_amount, 0.0) AS sgst_amount,
                    COALESCE(cni.igst_amount, 0.0) AS igst_amount,
                    cni.amount                    AS amount,
                    cn.taxable_amount             AS hdr_taxable_amount,
                    COALESCE(cn.cgst_amount, 0.0) AS hdr_cgst_amount,
                    COALESCE(cn.sgst_amount, 0.0) AS hdr_sgst_amount,
                    COALESCE(cn.igst_amount, 0.0) AS hdr_igst_amount,
                    COALESCE(cn.total_gst_amount, 0.0) AS hdr_total_gst_amount,
                    cn.total_amount               AS hdr_total_amount
                FROM credit_notes cn
                JOIN credit_note_items cni
                     ON cni.credit_note_id = cn.id
                LEFT JOIN items i ON i.id = cni.item_id
                LEFT JOIN units u ON u.id = i.unit_id
                LEFT JOIN companies co ON co.id = i.company_id
                LEFT JOIN customers c ON c.id = cn.customer_id
                LEFT JOIN account_ledgers al ON al.id = c.ledger_id
                {where}
                ORDER BY cn.voucher_date, cn.id, cni.id
                """,
                params,
            ).fetchall()
            leg_row = conn.execute(
                f"SELECT COUNT(*) AS cnt, COALESCE(SUM(cn.total_amount), 0.0) AS tot FROM credit_notes cn {leg_where}",
                leg_params,
            ).fetchone()
        finally:
            conn.close()

        rows: list[dict] = []
        for raw in raw_rows:
            r = dict(raw)
            r["party_gstin"] = _resolve_gstin(
                r.pop("raw_party_gstin", ""),
                r.pop("raw_party_ledger_tax_no", ""),
            )
            r["gst_percent"] = float(r["gst_percent"] or 0.0)
            r["taxable_amount"] = _r2(r["taxable_amount"])
            r["cgst_amount"] = _r2(r["cgst_amount"])
            r["sgst_amount"] = _r2(r["sgst_amount"])
            r["igst_amount"] = _r2(r["igst_amount"])
            r["total_gst_amount"] = _r2(
                r["cgst_amount"] + r["sgst_amount"] + r["igst_amount"]
            )
            r["header_discount_share"] = _r2(r.get("header_discount_share"))
            r["net_line_amount"] = _r2(r.get("net_line_amount"))
            r["amount"] = _r2(r["amount"])
            r["hsn_code"] = normalize_hsn_code(r.get("hsn_code", ""))
            rows.append(r)

        line_filtered = (
            item_id is not None or company_id is not None or gst_percent is not None
        )
        return {
            "rows": rows,
            "summary": GSTReportDAO._summarize_notes(
                rows, doc_id_key="credit_note_id", line_filtered=line_filtered
            ),
            "legacy_unrecorded": {
                "note_count": int(leg_row["cnt"] or 0) if (leg_row and gst_percent is None) else 0,
                "total_amount": _r2(leg_row["tot"]) if (leg_row and gst_percent is None) else 0.0,
            },
        }

    # ── Debit Note GST (Input Reversal) ─────────────────────────────
    @staticmethod
    def get_debit_note_gst_report(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
    ) -> dict:
        if customer_id is not None and supplier_id is None:
            return {
                "rows": [],
                "summary": GSTReportDAO._summarize_notes([], doc_id_key="debit_note_id", line_filtered=False),
                "legacy_unrecorded": {"note_count": 0, "total_amount": 0.0},
            }

        clauses: list[str] = [
            "dn.taxable_amount IS NOT NULL",
            "dni.taxable_amount IS NOT NULL",
        ]
        params: list = []
        if from_date:
            clauses.append("dn.voucher_date >= ?")
            params.append(from_date)
        if to_date:
            clauses.append("dn.voucher_date <= ?")
            params.append(to_date)
        if supplier_id is not None:
            clauses.append("dn.supplier_id = ?")
            params.append(supplier_id)
        if item_id is not None:
            clauses.append("dni.item_id = ?")
            params.append(item_id)
        if company_id is not None:
            clauses.append("i.company_id = ?")
            params.append(company_id)
        if gst_percent is not None:
            clauses.append("dni.gst_percent = ?")
            params.append(gst_percent)
        if voucher_no:
            clauses.append("dn.voucher_no LIKE ?")
            params.append(f"%{voucher_no}%")
        elif invoice_no:
            clauses.append("dn.voucher_no LIKE ?")
            params.append(f"%{invoice_no}%")
        where = " WHERE " + " AND ".join(clauses)

        leg_clauses: list[str] = ["dn.taxable_amount IS NULL"]
        leg_params: list = []
        if from_date:
            leg_clauses.append("dn.voucher_date >= ?")
            leg_params.append(from_date)
        if to_date:
            leg_clauses.append("dn.voucher_date <= ?")
            leg_params.append(to_date)
        if supplier_id is not None:
            leg_clauses.append("dn.supplier_id = ?")
            leg_params.append(supplier_id)
        if voucher_no:
            leg_clauses.append("dn.voucher_no LIKE ?")
            leg_params.append(f"%{voucher_no}%")
        elif invoice_no:
            leg_clauses.append("dn.voucher_no LIKE ?")
            leg_params.append(f"%{invoice_no}%")
        leg_where = " WHERE " + " AND ".join(leg_clauses)

        conn = get_connection()
        try:
            raw_rows = conn.execute(
                f"""
                SELECT
                    dn.id                         AS debit_note_id,
                    'Debit Note'                  AS note_type,
                    dn.voucher_no                 AS voucher_no,
                    dn.voucher_date               AS voucher_date,
                    dn.supplier_id                AS party_id,
                    COALESCE(s.supplier_name, '') AS party_name,
                    COALESCE(s.gstin, '')         AS raw_party_gstin,
                    COALESCE(s.sales_tax_no, '')  AS raw_party_st_no,
                    COALESCE(al.tax_no, '')       AS raw_party_ledger_tax_no,
                    dni.item_id                   AS item_id,
                    COALESCE(i.item_name, '')     AS item_name,
                    COALESCE(co.company_name, '') AS company_name,
                    COALESCE(u.unit_name, '')     AS unit_name,
                    COALESCE(i.hsn_code, '')      AS hsn_code,
                    dni.batch_no                  AS batch_no,
                    dni.return_qty                AS qty,
                    COALESCE(dni.gst_percent, 0.0) AS gst_percent,
                    dni.taxable_amount            AS taxable_amount,
                    COALESCE(dni.cgst_amount, 0.0) AS cgst_amount,
                    COALESCE(dni.sgst_amount, 0.0) AS sgst_amount,
                    COALESCE(dni.igst_amount, 0.0) AS igst_amount,
                    dni.amount                    AS amount,
                    dn.taxable_amount             AS hdr_taxable_amount,
                    COALESCE(dn.cgst_amount, 0.0) AS hdr_cgst_amount,
                    COALESCE(dn.sgst_amount, 0.0) AS hdr_sgst_amount,
                    COALESCE(dn.igst_amount, 0.0) AS hdr_igst_amount,
                    COALESCE(dn.total_gst_amount, 0.0) AS hdr_total_gst_amount,
                    dn.total_amount               AS hdr_total_amount
                FROM debit_notes dn
                JOIN debit_note_items dni
                     ON dni.debit_note_id = dn.id
                LEFT JOIN items i ON i.id = dni.item_id
                LEFT JOIN units u ON u.id = i.unit_id
                LEFT JOIN companies co ON co.id = i.company_id
                LEFT JOIN suppliers s ON s.id = dn.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                {where}
                ORDER BY dn.voucher_date, dn.id, dni.id
                """,
                params,
            ).fetchall()
            leg_row = conn.execute(
                f"SELECT COUNT(*) AS cnt, COALESCE(SUM(dn.total_amount), 0.0) AS tot FROM debit_notes dn {leg_where}",
                leg_params,
            ).fetchone()
        finally:
            conn.close()

        rows: list[dict] = []
        for raw in raw_rows:
            r = dict(raw)
            r["party_gstin"] = _resolve_gstin(
                r.pop("raw_party_gstin", ""),
                r.pop("raw_party_st_no", ""),
                r.pop("raw_party_ledger_tax_no", ""),
            )
            r["gst_percent"] = float(r["gst_percent"] or 0.0)
            r["taxable_amount"] = _r2(r["taxable_amount"])
            r["cgst_amount"] = _r2(r["cgst_amount"])
            r["sgst_amount"] = _r2(r["sgst_amount"])
            r["igst_amount"] = _r2(r["igst_amount"])
            r["total_gst_amount"] = _r2(
                r["cgst_amount"] + r["sgst_amount"] + r["igst_amount"]
            )
            r["header_discount_share"] = _r2(r.get("header_discount_share"))
            r["net_line_amount"] = _r2(r.get("net_line_amount"))
            r["amount"] = _r2(r["amount"])
            r["hsn_code"] = normalize_hsn_code(r.get("hsn_code", ""))
            rows.append(r)

        line_filtered = (
            item_id is not None or company_id is not None or gst_percent is not None
        )
        return {
            "rows": rows,
            "summary": GSTReportDAO._summarize_notes(
                rows, doc_id_key="debit_note_id", line_filtered=line_filtered
            ),
            "legacy_unrecorded": {
                "note_count": int(leg_row["cnt"] or 0) if (leg_row and gst_percent is None) else 0,
                "total_amount": _r2(leg_row["tot"]) if (leg_row and gst_percent is None) else 0.0,
            },
        }

    # ── GSTR-1 Style B2B / B2C Summary ──────────────────────────────
    @staticmethod
    def build_gstr1_summary(sales_rows: list[dict]) -> dict:
        """Build GSTR-1 rate-wise B2B (with customer GSTIN) & B2C totals from recorded sales."""
        b2b_bills: set[int] = set()
        b2c_bills: set[int] = set()
        b2b_by_rate: dict[float, dict] = {
            r: {"gst_percent": r, "bills": set(), "taxable_amount": 0.0,
                "cgst_amount": 0.0, "sgst_amount": 0.0, "igst_amount": 0.0,
                "total_gst": 0.0, "amount": 0.0}
            for r in STANDARD_GST_SLABS
        }
        b2c_by_rate: dict[float, dict] = {
            r: {"gst_percent": r, "bills": set(), "taxable_amount": 0.0,
                "cgst_amount": 0.0, "sgst_amount": 0.0, "igst_amount": 0.0,
                "total_gst": 0.0, "amount": 0.0}
            for r in STANDARD_GST_SLABS
        }
        b2b_party_map: dict[tuple[str, str, float], dict] = {}

        for row in sales_rows:
            rate = round(float(row.get("gst_percent") or 0.0), 4)
            sid = int(row["sale_id"])
            is_b2b = row.get("b2b_or_b2c") == "B2B"
            bucket_map = b2b_by_rate if is_b2b else b2c_by_rate
            if is_b2b:
                b2b_bills.add(sid)
            else:
                b2c_bills.add(sid)

            entry = bucket_map.setdefault(
                rate,
                {"gst_percent": rate, "bills": set(), "taxable_amount": 0.0,
                 "cgst_amount": 0.0, "sgst_amount": 0.0, "igst_amount": 0.0,
                 "total_gst": 0.0, "amount": 0.0},
            )
            entry["bills"].add(sid)
            entry["taxable_amount"] += float(row.get("taxable_amount") or 0.0)
            entry["cgst_amount"] += float(row.get("cgst_amount") or 0.0)
            entry["sgst_amount"] += float(row.get("sgst_amount") or 0.0)
            entry["igst_amount"] += float(row.get("igst_amount") or 0.0)
            entry["total_gst"] += float(row.get("total_gst_amount") or 0.0)
            line_net_amt = float(
                row.get("net_line_amount")
                if row.get("net_line_amount") is not None
                else (row.get("amount") or 0.0)
            )
            entry["amount"] += line_net_amt

            if is_b2b:
                gstin = str(row.get("customer_gstin") or "")
                cname = str(row.get("customer_name") or "")
                pkey = (gstin, cname, rate)
                p_entry = b2b_party_map.setdefault(
                    pkey,
                    {"customer_gstin": gstin, "customer_name": cname,
                     "gst_percent": rate, "bills": set(), "taxable_amount": 0.0,
                     "cgst_amount": 0.0, "sgst_amount": 0.0, "igst_amount": 0.0,
                     "total_gst": 0.0, "amount": 0.0},
                )
                p_entry["bills"].add(sid)
                p_entry["taxable_amount"] += float(row.get("taxable_amount") or 0.0)
                p_entry["cgst_amount"] += float(row.get("cgst_amount") or 0.0)
                p_entry["sgst_amount"] += float(row.get("sgst_amount") or 0.0)
                p_entry["igst_amount"] += float(row.get("igst_amount") or 0.0)
                p_entry["total_gst"] += float(row.get("total_gst_amount") or 0.0)
                p_entry["amount"] += line_net_amt

        def _finalize(bucket_map: dict[float, dict]) -> tuple[list[dict], dict]:
            out: list[dict] = []
            tot_tax = 0.0
            tot_c = 0.0
            tot_s = 0.0
            tot_i = 0.0
            tot_g = 0.0
            tot_amt = 0.0
            for rate in sorted(bucket_map):
                b = bucket_map[rate]
                row_d = {
                    "gst_percent": rate,
                    "bill_count": len(b["bills"]),
                    "taxable_amount": _r2(b["taxable_amount"]),
                    "cgst_amount": _r2(b["cgst_amount"]),
                    "sgst_amount": _r2(b["sgst_amount"]),
                    "igst_amount": _r2(b["igst_amount"]),
                    "total_gst": _r2(b["total_gst"]),
                    "amount": _r2(b["amount"]),
                }
                out.append(row_d)
                tot_tax += row_d["taxable_amount"]
                tot_c += row_d["cgst_amount"]
                tot_s += row_d["sgst_amount"]
                tot_i += row_d["igst_amount"]
                tot_g += row_d["total_gst"]
                tot_amt += row_d["amount"]
            totals = {
                "bill_count": 0,
                "taxable_amount": _r2(tot_tax),
                "cgst_amount": _r2(tot_c),
                "sgst_amount": _r2(tot_s),
                "igst_amount": _r2(tot_i),
                "total_gst": _r2(tot_g),
                "amount": _r2(tot_amt),
            }
            return out, totals

        has_b2b = len(b2b_bills) > 0
        b2b_rows, b2b_totals = _finalize(b2b_by_rate) if has_b2b else ([], {
            "bill_count": 0, "taxable_amount": 0.0, "cgst_amount": 0.0,
            "sgst_amount": 0.0, "igst_amount": 0.0, "total_gst": 0.0, "amount": 0.0,
        })
        b2b_totals["bill_count"] = len(b2b_bills)

        b2c_rows, b2c_totals = _finalize(b2c_by_rate)
        b2c_totals["bill_count"] = len(b2c_bills)

        b2b_party_rows = [
            {
                "customer_gstin": v["customer_gstin"],
                "customer_name": v["customer_name"],
                "gst_percent": v["gst_percent"],
                "bill_count": len(v["bills"]),
                "taxable_amount": _r2(v["taxable_amount"]),
                "cgst_amount": _r2(v["cgst_amount"]),
                "sgst_amount": _r2(v["sgst_amount"]),
                "igst_amount": _r2(v["igst_amount"]),
                "total_gst": _r2(v["total_gst"]),
                "amount": _r2(v["amount"]),
            }
            for v in sorted(
                b2b_party_map.values(),
                key=lambda x: (x["customer_name"], x["customer_gstin"], x["gst_percent"]),
            )
        ]

        if has_b2b:
            notice = (
                f"GSTR-1 Summary: {len(b2b_bills)} B2B bill(s) with customer GSTIN "
                f"and {len(b2c_bills)} B2C bill(s)."
            )
        else:
            notice = (
                "No customer GSTIN (B2B) data found for the selected filters — "
                "showing B2C totals only."
            )

        return {
            "has_b2b": has_b2b,
            "notice": notice,
            "b2b_rows": b2b_rows,
            "b2b_party_rows": b2b_party_rows,
            "b2b_totals": b2b_totals,
            "b2c_rows": b2c_rows,
            "b2c_totals": b2c_totals,
        }

    # ── Full Combined Report (Input + Output + Notes + Rate + GSTR-1 + Net) ─
    @staticmethod
    def get_full_gst_report(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
    ) -> dict:
        """Unified GST Report across Purchase Input, Sales Output, CN/DN, Rate Summary, GSTR-1, and Net Payable."""
        filters = {
            "from_date": from_date,
            "to_date": to_date,
            "supplier_id": supplier_id,
            "customer_id": customer_id,
            "item_id": item_id,
            "company_id": company_id,
            "gst_percent": gst_percent,
            "invoice_no": invoice_no,
            "voucher_no": voucher_no,
        }

        purchase = GSTReportDAO.get_purchase_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=gst_percent,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
            customer_id=customer_id,
        )
        purchase["rate_summary"] = GSTReportDAO._build_rate_summary(
            purchase["rows"], include_standard_slabs=True, purchase_mode=True
        )

        sales = GSTReportDAO.get_sales_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            customer_id=customer_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=gst_percent,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
        )
        sales["rate_summary"] = GSTReportDAO._build_rate_summary(
            sales["rows"], include_standard_slabs=True, purchase_mode=False
        )

        credit_notes = GSTReportDAO.get_credit_note_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            customer_id=customer_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=gst_percent,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
        )
        credit_notes["rate_summary"] = GSTReportDAO._build_rate_summary(
            credit_notes["rows"], include_standard_slabs=True, purchase_mode=False
        )

        debit_notes = GSTReportDAO.get_debit_note_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            customer_id=customer_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=gst_percent,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
        )
        debit_notes["rate_summary"] = GSTReportDAO._build_rate_summary(
            debit_notes["rows"], include_standard_slabs=True, purchase_mode=False
        )

        gstr1_summary = GSTReportDAO.build_gstr1_summary(sales["rows"])
        hsn_summary = GSTReportDAO.build_hsn_summary(
            purchase_rows=purchase["rows"],
            sales_rows=sales["rows"],
            credit_note_rows=credit_notes["rows"],
            debit_note_rows=debit_notes["rows"],
        )

        p_sum = purchase["summary"]
        s_sum = sales["summary"]
        cn_sum = credit_notes["summary"]
        dn_sum = debit_notes["summary"]

        net_output = {
            "taxable": _r2(s_sum["total_taxable"] - cn_sum["total_taxable"]),
            "cgst": _r2(s_sum["total_cgst"] - cn_sum["total_cgst"]),
            "sgst": _r2(s_sum["total_sgst"] - cn_sum["total_sgst"]),
            "igst": _r2(s_sum["total_igst"] - cn_sum["total_igst"]),
            "total_gst": _r2(s_sum["total_gst"] - cn_sum["total_gst"]),
        }
        eligible_p_taxable = p_sum.get("eligible_taxable", p_sum["total_taxable"])
        eligible_p_cgst = p_sum.get("eligible_cgst", p_sum["total_cgst"])
        eligible_p_sgst = p_sum.get("eligible_sgst", p_sum["total_sgst"])
        eligible_p_igst = p_sum.get("eligible_igst", p_sum["total_igst"])
        eligible_p_gst = p_sum.get("eligible_gst", p_sum["total_gst"])
        net_input = {
            "taxable": _r2(eligible_p_taxable - dn_sum["total_taxable"]),
            "cgst": _r2(eligible_p_cgst - dn_sum["total_cgst"]),
            "sgst": _r2(eligible_p_sgst - dn_sum["total_sgst"]),
            "igst": _r2(eligible_p_igst - dn_sum["total_igst"]),
            "total_gst": _r2(eligible_p_gst - dn_sum["total_gst"]),
            "unsplit_gst_amount": _r2(p_sum["unsplit_gst_amount"]),
        }

        net_payable = {
            "gross_output": {
                "taxable": s_sum["total_taxable"],
                "cgst": s_sum["total_cgst"],
                "sgst": s_sum["total_sgst"],
                "igst": s_sum["total_igst"],
                "total_gst": s_sum["total_gst"],
            },
            "less_credit_notes": {
                "taxable": cn_sum["total_taxable"],
                "cgst": cn_sum["total_cgst"],
                "sgst": cn_sum["total_sgst"],
                "igst": cn_sum["total_igst"],
                "total_gst": cn_sum["total_gst"],
            },
            "net_output": net_output,
            "gross_input": {
                "taxable": eligible_p_taxable,
                "cgst": eligible_p_cgst,
                "sgst": eligible_p_sgst,
                "igst": eligible_p_igst,
                "total_gst": eligible_p_gst,
                "unsplit_gst_amount": p_sum["unsplit_gst_amount"],
            },
            "less_debit_notes": {
                "taxable": dn_sum["total_taxable"],
                "cgst": dn_sum["total_cgst"],
                "sgst": dn_sum["total_sgst"],
                "igst": dn_sum["total_igst"],
                "total_gst": dn_sum["total_gst"],
            },
            "net_input": net_input,
            "cgst": _r2(net_output["cgst"] - net_input["cgst"]),
            "sgst": _r2(net_output["sgst"] - net_input["sgst"]),
            "igst": _r2(net_output["igst"] - net_input["igst"]),
            "total": _r2(net_output["total_gst"] - net_input["total_gst"]),
            "unsplit_input_gst": _r2(p_sum["unsplit_gst_amount"]),
        }

        # Combined side-by-side rate summary (0/5/12/18/28 + any non-standard rate)
        all_rates = sorted(
            {
                r["gst_percent"]
                for r in (
                    purchase["rate_summary"]
                    + sales["rate_summary"]
                    + credit_notes["rate_summary"]
                    + debit_notes["rate_summary"]
                )
            }
        )
        p_map = {r["gst_percent"]: r for r in purchase["rate_summary"]}
        s_map = {r["gst_percent"]: r for r in sales["rate_summary"]}
        cn_map = {r["gst_percent"]: r for r in credit_notes["rate_summary"]}
        dn_map = {r["gst_percent"]: r for r in debit_notes["rate_summary"]}

        combined_rates: list[dict] = []
        for rate in all_rates:
            pr = p_map.get(rate, {})
            sr = s_map.get(rate, {})
            cnr = cn_map.get(rate, {})
            dnr = dn_map.get(rate, {})

            in_tax = _r2((pr.get("eligible_taxable_amount") if "eligible_taxable_amount" in pr else pr.get("taxable_amount") or 0.0) - (dnr.get("taxable_amount") or 0.0))
            in_c = _r2((pr.get("eligible_cgst_amount") if "eligible_cgst_amount" in pr else pr.get("cgst_amount") or 0.0) - (dnr.get("cgst_amount") or 0.0))
            in_s = _r2((pr.get("eligible_sgst_amount") if "eligible_sgst_amount" in pr else pr.get("sgst_amount") or 0.0) - (dnr.get("sgst_amount") or 0.0))
            in_i = _r2((pr.get("eligible_igst_amount") if "eligible_igst_amount" in pr else pr.get("igst_amount") or 0.0) - (dnr.get("igst_amount") or 0.0))
            in_tot = _r2((pr.get("eligible_total_gst") if "eligible_total_gst" in pr else pr.get("total_gst") or 0.0) - (dnr.get("total_gst") or 0.0))

            out_tax = _r2((sr.get("taxable_amount") or 0.0) - (cnr.get("taxable_amount") or 0.0))
            out_c = _r2((sr.get("cgst_amount") or 0.0) - (cnr.get("cgst_amount") or 0.0))
            out_s = _r2((sr.get("sgst_amount") or 0.0) - (cnr.get("sgst_amount") or 0.0))
            out_i = _r2((sr.get("igst_amount") or 0.0) - (cnr.get("igst_amount") or 0.0))
            out_tot = _r2((sr.get("total_gst") or 0.0) - (cnr.get("total_gst") or 0.0))

            combined_rates.append({
                "gst_percent": rate,
                "input_taxable": in_tax,
                "input_cgst": in_c,
                "input_sgst": in_s,
                "input_igst": in_i,
                "input_total_gst": in_tot,
                "input_has_unrecorded_split": bool(pr.get("has_unrecorded_split", False)),
                "output_taxable": out_tax,
                "output_cgst": out_c,
                "output_sgst": out_s,
                "output_igst": out_i,
                "output_total_gst": out_tot,
                "net_cgst": _r2(out_c - in_c),
                "net_sgst": _r2(out_s - in_s),
                "net_igst": _r2(out_i - in_i),
                "net_gst": _r2(out_tot - in_tot),
            })

        return {
            "filters": filters,
            "shop_profile": SettingsDAO.get_shop_profile(),
            "purchase": purchase,
            "sales": sales,
            "credit_notes": credit_notes,
            "debit_notes": debit_notes,
            "rate_summary_combined": combined_rates,
            "gstr1_summary": gstr1_summary,
            "hsn_summary": hsn_summary,
            "net_payable": net_payable,
        }

    # ── HSN-wise Summary (Sales & Purchase) ─────────────────────────
    @staticmethod
    def build_hsn_summary(
        *,
        purchase_rows: list[dict] | None = None,
        sales_rows: list[dict] | None = None,
        credit_note_rows: list[dict] | None = None,
        debit_note_rows: list[dict] | None = None,
    ) -> dict:
        """Build HSN-wise GST summary across Sales and Purchase (including blank/'Unassigned')."""
        buckets: dict[tuple[str, str, str], dict] = {}

        def _accumulate(
            rows: list[dict],
            *,
            txn_type: str,
            qty_fn,
            gst_fn,
            sign: float = 1.0,
        ) -> None:
            for r in rows:
                hsn_raw = normalize_hsn_code(r.get("hsn_code", ""))
                hsn_display = hsn_raw or "Unassigned"
                uqc = str(r.get("unit_name") or "").strip() or "NOS"
                key = (txn_type, hsn_raw, uqc)
                entry = buckets.setdefault(
                    key,
                    {
                        "hsn_code": hsn_raw,
                        "hsn_display": hsn_display,
                        "type": txn_type,
                        "uqc": uqc,
                        "total_qty": 0.0,
                        "taxable_amount": 0.0,
                        "cgst_amount": 0.0,
                        "sgst_amount": 0.0,
                        "igst_amount": 0.0,
                        "total_gst": 0.0,
                        "total_value": 0.0,
                        "has_unrecorded_split": False,
                    },
                )
                entry["total_qty"] += sign * float(qty_fn(r) or 0.0)
                entry["taxable_amount"] += sign * float(r.get("taxable_amount") or 0.0)
                if txn_type == "Purchase" and r.get("gst_split_recorded") is False:
                    entry["has_unrecorded_split"] = True
                else:
                    entry["cgst_amount"] += sign * float(r.get("cgst_amount") or 0.0)
                    entry["sgst_amount"] += sign * float(r.get("sgst_amount") or 0.0)
                    entry["igst_amount"] += sign * float(r.get("igst_amount") or 0.0)
                line_gst = float(gst_fn(r) or 0.0)
                entry["total_gst"] += sign * line_gst
                entry["total_value"] += sign * (float(r.get("taxable_amount") or 0.0) + line_gst)

        _accumulate(
            sales_rows or [],
            txn_type="Sales",
            qty_fn=lambda r: r.get("sale_qty") or 0.0,
            gst_fn=lambda r: r.get("total_gst_amount") or 0.0,
            sign=1.0,
        )
        _accumulate(
            credit_note_rows or [],
            txn_type="Sales",
            qty_fn=lambda r: r.get("qty") or 0.0,
            gst_fn=lambda r: r.get("total_gst_amount") or 0.0,
            sign=-1.0,
        )
        _accumulate(
            purchase_rows or [],
            txn_type="Purchase",
            qty_fn=lambda r: float(r.get("pay_qty") or 0.0) + float(r.get("free_qty") or 0.0),
            gst_fn=lambda r: r.get("gst_amount") or 0.0,
            sign=1.0,
        )
        _accumulate(
            debit_note_rows or [],
            txn_type="Purchase",
            qty_fn=lambda r: r.get("qty") or 0.0,
            gst_fn=lambda r: r.get("total_gst_amount") or 0.0,
            sign=-1.0,
        )

        rows: list[dict] = []
        tot_qty = 0.0
        tot_tax = 0.0
        tot_c = 0.0
        tot_s = 0.0
        tot_i = 0.0
        tot_g = 0.0
        tot_val = 0.0

        sorted_keys = sorted(
            buckets.keys(),
            key=lambda k: (0 if k[0] == "Sales" else 1, 1 if k[1] == "" else 0, k[1], k[2]),
        )
        for k in sorted_keys:
            b = buckets[k]
            row_d = {
                "hsn_code": b["hsn_code"],
                "hsn_display": b["hsn_display"],
                "type": b["type"],
                "uqc": b["uqc"],
                "total_qty": _r2(b["total_qty"]),
                "taxable_amount": _r2(b["taxable_amount"]),
                "cgst_amount": _r2(b["cgst_amount"]),
                "sgst_amount": _r2(b["sgst_amount"]),
                "igst_amount": _r2(b["igst_amount"]),
                "total_gst": _r2(b["total_gst"]),
                "total_value": _r2(b["total_value"]),
                "has_unrecorded_split": bool(b["has_unrecorded_split"]),
            }
            rows.append(row_d)
            tot_qty += row_d["total_qty"]
            tot_tax += row_d["taxable_amount"]
            tot_c += row_d["cgst_amount"]
            tot_s += row_d["sgst_amount"]
            tot_i += row_d["igst_amount"]
            tot_g += row_d["total_gst"]
            tot_val += row_d["total_value"]

        return {
            "rows": rows,
            "totals": {
                "total_qty": _r2(tot_qty),
                "taxable_amount": _r2(tot_tax),
                "cgst_amount": _r2(tot_c),
                "sgst_amount": _r2(tot_s),
                "igst_amount": _r2(tot_i),
                "total_gst": _r2(tot_g),
                "total_value": _r2(tot_val),
            },
        }

    @staticmethod
    def get_hsn_summary(
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        supplier_id: Optional[int] = None,
        customer_id: Optional[int] = None,
        item_id: Optional[int] = None,
        company_id: Optional[int] = None,
        gst_percent: Optional[float] = None,
        invoice_no: Optional[str] = None,
        voucher_no: Optional[str] = None,
    ) -> dict:
        """Return HSN-wise Summary respecting all active GST Report filters."""
        return GSTReportDAO.get_full_gst_report(
            from_date=from_date,
            to_date=to_date,
            supplier_id=supplier_id,
            customer_id=customer_id,
            item_id=item_id,
            company_id=company_id,
            gst_percent=gst_percent,
            invoice_no=invoice_no,
            voucher_no=voucher_no,
        )["hsn_summary"]

    # ── Filter option data (UI combos) ──────────────────────────────
    @staticmethod
    def get_filter_options() -> dict:
        """Master lookups + distinct GST % values for report filter combos."""
        conn = get_connection()
        try:
            suppliers = [
                dict(r) for r in conn.execute(
                    "SELECT id, supplier_name FROM suppliers "
                    "ORDER BY supplier_name COLLATE NOCASE"
                ).fetchall()
            ]
            customers = [
                dict(r) for r in conn.execute(
                    "SELECT id, customer_name, COALESCE(gstin, '') AS gstin "
                    "FROM customers ORDER BY customer_name COLLATE NOCASE"
                ).fetchall()
            ]
            items = [
                dict(r) for r in conn.execute(
                    "SELECT i.id, i.item_name, COALESCE(u.unit_name, '') AS unit_name "
                    "FROM items i LEFT JOIN units u ON u.id = i.unit_id "
                    "ORDER BY i.item_name COLLATE NOCASE"
                ).fetchall()
            ]
            companies = [
                dict(r) for r in conn.execute(
                    "SELECT id, company_name FROM companies "
                    "ORDER BY company_name COLLATE NOCASE"
                ).fetchall()
            ]
            gst_percents = [
                dict(r) for r in conn.execute(
                    """
                    SELECT DISTINCT gst_percent FROM (
                        SELECT gst_percent FROM purchase_invoice_items WHERE gst_percent IS NOT NULL
                        UNION
                        SELECT gst_percent FROM sales_invoice_items WHERE gst_percent IS NOT NULL AND taxable_amount IS NOT NULL
                        UNION
                        SELECT gst_percent FROM credit_note_items WHERE gst_percent IS NOT NULL AND taxable_amount IS NOT NULL
                        UNION
                        SELECT gst_percent FROM debit_note_items WHERE gst_percent IS NOT NULL AND taxable_amount IS NOT NULL
                    ) ORDER BY gst_percent
                    """
                ).fetchall()
            ]
        finally:
            conn.close()
        return {
            "suppliers": suppliers,
            "customers": customers,
            "items": items,
            "companies": companies,
            "gst_percents": gst_percents,
        }

    # ── Excel & CSV Exports (CA-ready) ──────────────────────────────
    @staticmethod
    def export_gst_report_excel(report: dict, file_path: str | Path) -> str:
        """Write multi-sheet CA-ready GST report to Excel (.xlsx)."""
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        target = str(file_path)
        wb = Workbook()

        bold = Font(name="Calibri", size=11, bold=True)
        title_font = Font(name="Calibri", size=13, bold=True)
        header_font = Font(name="Calibri", size=10, bold=True, color="000000")
        header_fill = PatternFill(start_color="DCE9F6", end_color="DCE9F6", fill_type="solid")
        total_fill = PatternFill(start_color="EEF4FA", end_color="EEF4FA", fill_type="solid")
        num_fmt = "#,##0.00"

        def _style_header(ws, row_idx: int, col_count: int) -> None:
            for col in range(1, col_count + 1):
                c = ws.cell(row=row_idx, column=col)
                c.font = header_font
                c.fill = header_fill
                c.alignment = Alignment(horizontal="center" if col > 1 else "left", vertical="center")

        def _style_total(ws, row_idx: int, col_count: int) -> None:
            for col in range(1, col_count + 1):
                c = ws.cell(row=row_idx, column=col)
                c.font = bold
                c.fill = total_fill

        def _autofit(ws, max_width: int = 40) -> None:
            for col_cells in ws.columns:
                max_len = 0
                col_letter = col_cells[0].column_letter
                for cell in col_cells:
                    val = str(cell.value or "")
                    if len(val) > max_len:
                        max_len = len(val)
                ws.column_dimensions[col_letter].width = min(max(max_len + 3, 10), max_width)

        shop = report.get("shop_profile") or {}
        np_d = report["net_payable"]
        pur = report["purchase"]
        sal = report["sales"]
        cn = report["credit_notes"]
        dn = report["debit_notes"]
        g1 = report["gstr1_summary"]

        # Sheet 1: Summary & Net Payable
        ws1 = wb.active
        ws1.title = "Summary & Net Payable"
        ws1.append([f"{shop.get('shop_name', '')} — GST Summary & Net Payable"])
        ws1["A1"].font = title_font
        ws1.append([
            "Shop GSTIN", shop.get("shop_gstin") or "Not set",
            "State", f"{shop.get('shop_state', '')} ({shop.get('shop_state_code', '')})",
        ])
        flt = report.get("filters") or {}
        ws1.append([
            "Period From", flt.get("from_date") or "All Dates",
            "Period To", flt.get("to_date") or "All Dates",
        ])
        ws1.append([])

        ws1.append(["Particulars", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST"])
        _style_header(ws1, ws1.max_row, 6)
        summary_rows = [
            ("Gross Sales GST (Output)", np_d["gross_output"]),
            ("Less: Credit Notes (Output Return)", np_d["less_credit_notes"]),
            ("Net Output GST (Sales - Credit Notes)", np_d["net_output"]),
            ("Gross Purchase GST (Input)", np_d["gross_input"]),
            ("Less: Debit Notes (Input Return)", np_d["less_debit_notes"]),
            ("Net Input GST (Purchase - Debit Notes)", np_d["net_input"]),
        ]
        for label, d in summary_rows:
            ws1.append([label, d["taxable"], d["cgst"], d["sgst"], d["igst"], d["total_gst"]])
            for c_idx in range(2, 7):
                ws1.cell(row=ws1.max_row, column=c_idx).number_format = num_fmt
            if label.startswith("Net "):
                _style_total(ws1, ws1.max_row, 6)

        ws1.append([
            "Net GST Payable (Output - Input)",
            "",
            np_d["cgst"],
            np_d["sgst"],
            np_d["igst"],
            np_d["total"],
        ])
        for c_idx in range(3, 7):
            ws1.cell(row=ws1.max_row, column=c_idx).number_format = num_fmt
        _style_total(ws1, ws1.max_row, 6)

        ws1.append([])
        leg = sal["legacy_unrecorded"]
        ws1.append([
            "GST not recorded (old sales bills)",
            leg["bill_count"],
            f"Bill Total: {leg['total_amount']:.2f}",
        ])
        ws1.append([
            "Purchase rows without CGST/SGST/IGST split",
            pur["summary"]["unsplit_lines_count"],
            f"Unsplit Input GST: {pur['summary']['unsplit_gst_amount']:.2f}",
        ])
        ws1.append(["GSTR-1 Status", g1["notice"]])
        _autofit(ws1, max_width=48)

        # Sheet 2: Purchase GST (Input)
        ws2 = wb.create_sheet("Purchase GST (Input)")
        p_hdrs = [
            "Voucher No", "Voucher Date", "Invoice No", "Invoice Date",
            "Supplier", "Supplier GSTIN", "Item Name", "Company", "Batch No",
            "Pay Qty", "Free Qty", "GST %", "Taxable Amt",
            "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount",
        ]
        ws2.append(p_hdrs)
        _style_header(ws2, 1, len(p_hdrs))
        for r in pur["rows"]:
            split_ok = r["gst_split_recorded"]
            ws2.append([
                r["voucher_no"], r["voucher_date"], r["invoice_no"] or "",
                r["invoice_date"] or "", r["supplier_name"] or "",
                r.get("supplier_gstin") or "", r["item_name"] or "",
                r["company_name"] or "", r["batch_no"] or "",
                r["pay_qty"], r["free_qty"], r["gst_percent"],
                r["taxable_amount"],
                r["cgst_amount"] if split_ok else "Not recorded",
                r["sgst_amount"] if split_ok else "Not recorded",
                r["igst_amount"] if split_ok else "Not recorded",
                r["gst_amount"], r["amount"],
            ])
        ps = pur["summary"]
        ws2.append([
            "TOTAL", "", f"Bills: {ps['total_bills']}", "", "", "",
            f"Items: {ps['total_lines']}", "", "", "", "", "",
            ps["total_taxable"], ps["total_cgst"], ps["total_sgst"],
            ps["total_igst"], ps["total_gst"], "",
        ])
        _style_total(ws2, ws2.max_row, len(p_hdrs))
        _autofit(ws2)

        # Sheet 3: Sales GST (Output)
        ws3 = wb.create_sheet("Sales GST (Output)")
        s_hdrs = [
            "Bill No", "Sale Date", "Sale Type", "Supply Class",
            "Customer", "Customer GSTIN", "Patient Name", "Item Name",
            "Company", "Batch No", "Qty", "GST %", "Taxable Amt",
            "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount",
        ]
        ws3.append(s_hdrs)
        _style_header(ws3, 1, len(s_hdrs))
        for r in sal["rows"]:
            ws3.append([
                r["bill_no"] or "(No Bill No)", r["sale_date"], r["sale_type"] or "",
                r["b2b_or_b2c"], r["customer_name"] or "", r["customer_gstin"] or "",
                r["patient_name"] or "", r["item_name"] or "", r["company_name"] or "",
                r["batch_no"] or "", r["sale_qty"], r["gst_percent"],
                r["taxable_amount"], r["cgst_amount"], r["sgst_amount"],
                r["igst_amount"], r["total_gst_amount"], r["amount"],
            ])
        ss = sal["summary"]
        ws3.append([
            "TOTAL", "", f"Bills: {ss['total_bills']}", "", "", "",
            f"Items: {ss['total_lines']}", "", "", "", "", "",
            ss["total_taxable"], ss["total_cgst"], ss["total_sgst"],
            ss["total_igst"], ss["total_gst"], ss["total_net"],
        ])
        _style_total(ws3, ws3.max_row, len(s_hdrs))
        if leg["bill_count"] > 0:
            ws3.append([
                f"GST not recorded (old bills): {leg['bill_count']} bill(s)",
                f"Total Amt: {leg['total_amount']:.2f}",
            ])
        _autofit(ws3)

        # Sheet 4: Rate-wise Summary
        ws4 = wb.create_sheet("Rate Summary")
        r_hdrs = [
            "GST %",
            "Input Taxable", "Input CGST", "Input SGST", "Input IGST", "Input Total GST",
            "Output Taxable", "Output CGST", "Output SGST", "Output IGST", "Output Total GST",
            "Net CGST", "Net SGST", "Net IGST", "Net GST Payable",
        ]
        ws4.append(r_hdrs)
        _style_header(ws4, 1, len(r_hdrs))
        for r in report["rate_summary_combined"]:
            ws4.append([
                f"{r['gst_percent']:g}%",
                r["input_taxable"], r["input_cgst"], r["input_sgst"],
                r["input_igst"], r["input_total_gst"],
                r["output_taxable"], r["output_cgst"], r["output_sgst"],
                r["output_igst"], r["output_total_gst"],
                r["net_cgst"], r["net_sgst"], r["net_igst"], r["net_gst"],
            ])
        _autofit(ws4)

        # Sheet 5: GSTR-1 B2B & B2C Summary
        ws5 = wb.create_sheet("GSTR-1 B2B & B2C")
        ws5.append([g1["notice"]])
        ws5["A1"].font = bold
        ws5.append([])
        if g1["has_b2b"]:
            ws5.append(["B2B (Customer GSTIN Present) — Rate Totals"])
            ws5.cell(row=ws5.max_row, column=1).font = bold
            g_hdrs = ["GST %", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount"]
            ws5.append(g_hdrs)
            _style_header(ws5, ws5.max_row, len(g_hdrs))
            for r in g1["b2b_rows"]:
                ws5.append([
                    f"{r['gst_percent']:g}%", r["bill_count"], r["taxable_amount"],
                    r["cgst_amount"], r["sgst_amount"], r["igst_amount"],
                    r["total_gst"], r["amount"],
                ])
            bt = g1["b2b_totals"]
            ws5.append([
                "B2B TOTAL", bt["bill_count"], bt["taxable_amount"],
                bt["cgst_amount"], bt["sgst_amount"], bt["igst_amount"],
                bt["total_gst"], bt["amount"],
            ])
            _style_total(ws5, ws5.max_row, len(g_hdrs))
            ws5.append([])

            ws5.append(["B2B Party-wise Breakup (CA Ready)"])
            ws5.cell(row=ws5.max_row, column=1).font = bold
            bp_hdrs = ["Customer GSTIN", "Customer Name", "GST %", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST"]
            ws5.append(bp_hdrs)
            _style_header(ws5, ws5.max_row, len(bp_hdrs))
            for r in g1["b2b_party_rows"]:
                ws5.append([
                    r["customer_gstin"], r["customer_name"], f"{r['gst_percent']:g}%",
                    r["bill_count"], r["taxable_amount"], r["cgst_amount"],
                    r["sgst_amount"], r["igst_amount"], r["total_gst"],
                ])
            ws5.append([])

        ws5.append(["B2C (Without Customer GSTIN) — Rate Totals"])
        ws5.cell(row=ws5.max_row, column=1).font = bold
        b2c_hdrs = ["GST %", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount"]
        ws5.append(b2c_hdrs)
        _style_header(ws5, ws5.max_row, len(b2c_hdrs))
        for r in g1["b2c_rows"]:
            ws5.append([
                f"{r['gst_percent']:g}%", r["bill_count"], r["taxable_amount"],
                r["cgst_amount"], r["sgst_amount"], r["igst_amount"],
                r["total_gst"], r["amount"],
            ])
        ct = g1["b2c_totals"]
        ws5.append([
            "B2C TOTAL", ct["bill_count"], ct["taxable_amount"],
            ct["cgst_amount"], ct["sgst_amount"], ct["igst_amount"],
            ct["total_gst"], ct["amount"],
        ])
        _style_total(ws5, ws5.max_row, len(b2c_hdrs))
        _autofit(ws5)

        # Sheet 6: Credit & Debit Notes
        ws6 = wb.create_sheet("Credit & Debit Notes")
        n_hdrs = [
            "Note Type", "Voucher No", "Date", "Party Name", "Party GSTIN",
            "Item Name", "Batch No", "Return Qty", "GST %",
            "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Line Amt",
        ]
        ws6.append(n_hdrs)
        _style_header(ws6, 1, len(n_hdrs))
        for r in cn["rows"] + dn["rows"]:
            ws6.append([
                r["note_type"], r["voucher_no"], r["voucher_date"],
                r["party_name"] or "", r.get("party_gstin") or "",
                r["item_name"] or "", r["batch_no"] or "", r["qty"],
                r["gst_percent"], r["taxable_amount"], r["cgst_amount"],
                r["sgst_amount"], r["igst_amount"], r["total_gst_amount"],
                r["amount"],
            ])
        _autofit(ws6)

        # Sheet 7: HSN Summary
        hsn_data = report.get("hsn_summary") or GSTReportDAO.build_hsn_summary(
            purchase_rows=pur["rows"],
            sales_rows=sal["rows"],
            credit_note_rows=cn["rows"],
            debit_note_rows=dn["rows"],
        )
        ws7 = wb.create_sheet("HSN Summary")
        h_hdrs = [
            "HSN Code", "Type", "UQC", "Total Qty",
            "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Total Value",
        ]
        ws7.append(h_hdrs)
        _style_header(ws7, 1, len(h_hdrs))
        for r in hsn_data["rows"]:
            ws7.append([
                r["hsn_display"], r["type"], r["uqc"], r["total_qty"],
                r["taxable_amount"], r["cgst_amount"], r["sgst_amount"],
                r["igst_amount"], r["total_gst"], r["total_value"],
            ])
        ht = hsn_data["totals"]
        ws7.append([
            "TOTAL", "", "", ht["total_qty"],
            ht["taxable_amount"], ht["cgst_amount"], ht["sgst_amount"],
            ht["igst_amount"], ht["total_gst"], ht["total_value"],
        ])
        _style_total(ws7, ws7.max_row, len(h_hdrs))
        _autofit(ws7)

        wb.save(target)
        return target

    @staticmethod
    def export_gst_report_csv(report: dict, file_path: str | Path) -> str:
        """Write CA-ready GST report sections to CSV."""
        target = str(file_path)
        shop = report.get("shop_profile") or {}
        np_d = report["net_payable"]
        pur = report["purchase"]
        sal = report["sales"]
        cn = report["credit_notes"]
        dn = report["debit_notes"]
        g1 = report["gstr1_summary"]

        with open(target, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["GST REPORT", shop.get("shop_name", ""), f"GSTIN: {shop.get('shop_gstin') or 'Not set'}"])
            w.writerow([])

            w.writerow(["NET GST PAYABLE SUMMARY"])
            w.writerow(["Particulars", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST"])
            for label, d in (
                ("Gross Sales GST (Output)", np_d["gross_output"]),
                ("Less Credit Notes (Output Return)", np_d["less_credit_notes"]),
                ("Net Output GST", np_d["net_output"]),
                ("Gross Purchase GST (Input)", np_d["gross_input"]),
                ("Less Debit Notes (Input Return)", np_d["less_debit_notes"]),
                ("Net Input GST", np_d["net_input"]),
            ):
                w.writerow([label, f"{d['taxable']:.2f}", f"{d['cgst']:.2f}", f"{d['sgst']:.2f}", f"{d['igst']:.2f}", f"{d['total_gst']:.2f}"])
            w.writerow([
                "Net GST Payable (Output - Input)", "",
                f"{np_d['cgst']:.2f}", f"{np_d['sgst']:.2f}",
                f"{np_d['igst']:.2f}", f"{np_d['total']:.2f}",
            ])
            w.writerow(["GST not recorded (old sales bills)", sal["legacy_unrecorded"]["bill_count"], f"{sal['legacy_unrecorded']['total_amount']:.2f}"])
            w.writerow(["Purchase lines without split (Not recorded)", pur["summary"]["unsplit_lines_count"], f"{pur['summary']['unsplit_gst_amount']:.2f}"])
            w.writerow([])

            w.writerow(["PURCHASE GST (INPUT)"])
            w.writerow([
                "Voucher No", "Voucher Date", "Invoice No", "Invoice Date",
                "Supplier", "Supplier GSTIN", "Item Name", "Company", "Batch No",
                "Pay Qty", "Free Qty", "GST %", "Taxable Amt",
                "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount",
            ])
            for r in pur["rows"]:
                ok = r["gst_split_recorded"]
                w.writerow([
                    r["voucher_no"], r["voucher_date"], r["invoice_no"] or "",
                    r["invoice_date"] or "", r["supplier_name"] or "",
                    r.get("supplier_gstin") or "", r["item_name"] or "",
                    r["company_name"] or "", r["batch_no"] or "",
                    f"{r['pay_qty']:g}", f"{r['free_qty']:g}", f"{r['gst_percent']:g}",
                    f"{r['taxable_amount']:.2f}",
                    f"{r['cgst_amount']:.2f}" if ok else "Not recorded",
                    f"{r['sgst_amount']:.2f}" if ok else "Not recorded",
                    f"{r['igst_amount']:.2f}" if ok else "Not recorded",
                    f"{r['gst_amount']:.2f}", f"{r['amount']:.2f}",
                ])
            w.writerow([])

            w.writerow(["SALES GST (OUTPUT)"])
            w.writerow([
                "Bill No", "Sale Date", "Sale Type", "B2B/B2C", "Customer",
                "Customer GSTIN", "Patient Name", "Item Name", "Company", "Batch No",
                "Qty", "GST %", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt",
                "Total GST", "Amount",
            ])
            for r in sal["rows"]:
                w.writerow([
                    r["bill_no"] or "", r["sale_date"], r["sale_type"] or "",
                    r["b2b_or_b2c"], r["customer_name"] or "",
                    r["customer_gstin"] or "", r["patient_name"] or "",
                    r["item_name"] or "", r["company_name"] or "",
                    r["batch_no"] or "", f"{r['sale_qty']:g}", f"{r['gst_percent']:g}",
                    f"{r['taxable_amount']:.2f}", f"{r['cgst_amount']:.2f}",
                    f"{r['sgst_amount']:.2f}", f"{r['igst_amount']:.2f}",
                    f"{r['total_gst_amount']:.2f}", f"{r['amount']:.2f}",
                ])
            w.writerow([])

            w.writerow(["RATE-WISE SUMMARY (0/5/12/18/28)"])
            w.writerow([
                "GST %",
                "Input Taxable", "Input CGST", "Input SGST", "Input IGST", "Input Total GST",
                "Output Taxable", "Output CGST", "Output SGST", "Output IGST", "Output Total GST",
                "Net CGST", "Net SGST", "Net IGST", "Net GST Payable",
            ])
            for r in report["rate_summary_combined"]:
                w.writerow([
                    f"{r['gst_percent']:g}%",
                    f"{r['input_taxable']:.2f}", f"{r['input_cgst']:.2f}",
                    f"{r['input_sgst']:.2f}", f"{r['input_igst']:.2f}", f"{r['input_total_gst']:.2f}",
                    f"{r['output_taxable']:.2f}", f"{r['output_cgst']:.2f}",
                    f"{r['output_sgst']:.2f}", f"{r['output_igst']:.2f}", f"{r['output_total_gst']:.2f}",
                    f"{r['net_cgst']:.2f}", f"{r['net_sgst']:.2f}",
                    f"{r['net_igst']:.2f}", f"{r['net_gst']:.2f}",
                ])
            w.writerow([])

            w.writerow(["GSTR-1 SUMMARY", g1["notice"]])
            if g1["has_b2b"]:
                w.writerow(["B2B Rate", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount"])
                for r in g1["b2b_rows"]:
                    w.writerow([
                        f"{r['gst_percent']:g}%", r["bill_count"], f"{r['taxable_amount']:.2f}",
                        f"{r['cgst_amount']:.2f}", f"{r['sgst_amount']:.2f}", f"{r['igst_amount']:.2f}",
                        f"{r['total_gst']:.2f}", f"{r['amount']:.2f}",
                    ])
            w.writerow(["B2C Rate", "Bills", "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Amount"])
            for r in g1["b2c_rows"]:
                w.writerow([
                    f"{r['gst_percent']:g}%", r["bill_count"], f"{r['taxable_amount']:.2f}",
                    f"{r['cgst_amount']:.2f}", f"{r['sgst_amount']:.2f}", f"{r['igst_amount']:.2f}",
                    f"{r['total_gst']:.2f}", f"{r['amount']:.2f}",
                ])
            w.writerow([])

            if cn["rows"] or dn["rows"]:
                w.writerow(["CREDIT & DEBIT NOTES (ADJUSTMENTS)"])
                w.writerow([
                    "Note Type", "Voucher No", "Date", "Party Name", "Party GSTIN",
                    "Item Name", "Batch No", "Return Qty", "GST %",
                    "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Line Amt",
                ])
                for r in cn["rows"] + dn["rows"]:
                    w.writerow([
                        r["note_type"], r["voucher_no"], r["voucher_date"],
                        r["party_name"] or "", r.get("party_gstin") or "",
                        r["item_name"] or "", r["batch_no"] or "", f"{r['qty']:g}",
                        f"{r['gst_percent']:g}", f"{r['taxable_amount']:.2f}",
                        f"{r['cgst_amount']:.2f}", f"{r['sgst_amount']:.2f}",
                        f"{r['igst_amount']:.2f}", f"{r['total_gst_amount']:.2f}",
                        f"{r['amount']:.2f}",
                    ])
                w.writerow([])

            hsn_data = report.get("hsn_summary") or GSTReportDAO.build_hsn_summary(
                purchase_rows=pur["rows"],
                sales_rows=sal["rows"],
                credit_note_rows=cn["rows"],
                debit_note_rows=dn["rows"],
            )
            w.writerow(["HSN SUMMARY"])
            w.writerow([
                "HSN Code", "Type", "UQC", "Total Qty",
                "Taxable Amt", "CGST Amt", "SGST Amt", "IGST Amt", "Total GST", "Total Value",
            ])
            for r in hsn_data["rows"]:
                w.writerow([
                    r["hsn_display"], r["type"], r["uqc"], f"{r['total_qty']:g}",
                    f"{r['taxable_amount']:.2f}", f"{r['cgst_amount']:.2f}",
                    f"{r['sgst_amount']:.2f}", f"{r['igst_amount']:.2f}",
                    f"{r['total_gst']:.2f}", f"{r['total_value']:.2f}",
                ])
            ht = hsn_data["totals"]
            w.writerow([
                "TOTAL", "", "", f"{ht['total_qty']:g}",
                f"{ht['taxable_amount']:.2f}", f"{ht['cgst_amount']:.2f}",
                f"{ht['sgst_amount']:.2f}", f"{ht['igst_amount']:.2f}",
                f"{ht['total_gst']:.2f}", f"{ht['total_value']:.2f}",
            ])

        return target

    # ── Helpers ─────────────────────────────────────────────────────
    @staticmethod
    def _build_rate_summary(
        rows: list[dict],
        *,
        include_standard_slabs: bool = False,
        purchase_mode: bool = False,
    ) -> list[dict]:
        def _empty_bucket(rate_val: Any) -> dict[str, Any]:
            return {
                "gst_percent": rate_val,
                "taxable_amount": 0.0,
                "cgst_amount": 0.0,
                "sgst_amount": 0.0,
                "igst_amount": 0.0,
                "gst_amount": 0.0,
                "total_gst": 0.0,
                "eligible_taxable_amount": 0.0,
                "eligible_cgst_amount": 0.0,
                "eligible_sgst_amount": 0.0,
                "eligible_igst_amount": 0.0,
                "eligible_total_gst": 0.0,
                "unsplit_gst_amount": 0.0,
                "has_unrecorded_split": False,
            }

        buckets: dict[float, dict] = {}
        if include_standard_slabs:
            for rate in STANDARD_GST_SLABS:
                buckets[rate] = _empty_bucket(rate)

        for r in rows:
            rate = r.get("gst_percent")
            if rate is None:
                continue
            rate_f = float(rate)
            key = rate_f if rate_f in buckets else round(rate_f, 4)
            entry = buckets.setdefault(key, _empty_bucket(rate))
            entry["taxable_amount"] += float(r.get("taxable_amount") or 0.0)
            if purchase_mode:
                line_gst = float(r.get("gst_amount") or 0.0)
                entry["gst_amount"] += line_gst
                entry["total_gst"] += line_gst
                itc_ok = bool(r.get("itc_eligible", True))
                if itc_ok:
                    entry["eligible_taxable_amount"] += float(r.get("taxable_amount") or 0.0)
                    entry["eligible_total_gst"] += line_gst
                if r.get("gst_split_recorded"):
                    entry["cgst_amount"] += float(r.get("cgst_amount") or 0.0)
                    entry["sgst_amount"] += float(r.get("sgst_amount") or 0.0)
                    entry["igst_amount"] += float(r.get("igst_amount") or 0.0)
                    if itc_ok:
                        entry["eligible_cgst_amount"] += float(r.get("cgst_amount") or 0.0)
                        entry["eligible_sgst_amount"] += float(r.get("sgst_amount") or 0.0)
                        entry["eligible_igst_amount"] += float(r.get("igst_amount") or 0.0)
                else:
                    entry["has_unrecorded_split"] = True
                    entry["unsplit_gst_amount"] += line_gst
            else:
                line_gst = float(r.get("total_gst_amount") or 0.0)
                entry["gst_amount"] += line_gst
                entry["total_gst"] += line_gst
                entry["cgst_amount"] += float(r.get("cgst_amount") or 0.0)
                entry["sgst_amount"] += float(r.get("sgst_amount") or 0.0)
                entry["igst_amount"] += float(r.get("igst_amount") or 0.0)

        out: list[dict] = []
        for rate in sorted(buckets):
            b = buckets[rate]
            out.append({
                "gst_percent": b["gst_percent"],
                "taxable_amount": _r2(b["taxable_amount"]),
                "cgst_amount": _r2(b["cgst_amount"]),
                "sgst_amount": _r2(b["sgst_amount"]),
                "igst_amount": _r2(b["igst_amount"]),
                "gst_amount": _r2(b["gst_amount"]),
                "total_gst": _r2(b["total_gst"]),
                "eligible_taxable_amount": _r2(b["eligible_taxable_amount"] if purchase_mode else b["taxable_amount"]),
                "eligible_cgst_amount": _r2(b["eligible_cgst_amount"] if purchase_mode else b["cgst_amount"]),
                "eligible_sgst_amount": _r2(b["eligible_sgst_amount"] if purchase_mode else b["sgst_amount"]),
                "eligible_igst_amount": _r2(b["eligible_igst_amount"] if purchase_mode else b["igst_amount"]),
                "eligible_total_gst": _r2(b["eligible_total_gst"] if purchase_mode else b["total_gst"]),
                "unsplit_gst_amount": _r2(b["unsplit_gst_amount"]),
                "has_unrecorded_split": bool(b["has_unrecorded_split"]),
            })
        return out

    @staticmethod
    def _summarize(rows: list[dict]) -> dict:
        """Aggregate stored Purchase GST values; bill-level amounts once per invoice."""
        seen_invoices: dict[int, dict] = {}
        unsplit_bills: set[int] = set()
        total_lines = 0
        total_taxable = 0.0
        total_cgst = 0.0
        total_sgst = 0.0
        total_igst = 0.0
        total_gst = 0.0
        eligible_taxable = 0.0
        eligible_cgst = 0.0
        eligible_sgst = 0.0
        eligible_igst = 0.0
        eligible_gst = 0.0
        composition_gst_amount = 0.0
        unsplit_lines_count = 0
        unsplit_gst_amount = 0.0

        for r in rows:
            total_lines += 1
            total_taxable += r["taxable_amount"] or 0.0
            line_gst = r["gst_amount"] or 0.0
            total_gst += line_gst
            pid = r["purchase_id"]
            itc_ok = bool(r.get("itc_eligible", True))
            if itc_ok:
                eligible_taxable += r["taxable_amount"] or 0.0
                eligible_gst += line_gst
            else:
                composition_gst_amount += line_gst
            if r.get("gst_split_recorded"):
                total_cgst += r.get("cgst_amount") or 0.0
                total_sgst += r.get("sgst_amount") or 0.0
                total_igst += r.get("igst_amount") or 0.0
                if itc_ok:
                    eligible_cgst += r.get("cgst_amount") or 0.0
                    eligible_sgst += r.get("sgst_amount") or 0.0
                    eligible_igst += r.get("igst_amount") or 0.0
            else:
                unsplit_lines_count += 1
                unsplit_bills.add(pid)
                unsplit_gst_amount += line_gst
            if pid not in seen_invoices:
                seen_invoices[pid] = {
                    "bill_discount": r["bill_discount"] or 0.0,
                    "bill_net_amount": r["bill_net_amount"] or 0.0,
                }

        total_bill_discount = sum(
            v["bill_discount"] for v in seen_invoices.values()
        )
        total_net = sum(v["bill_net_amount"] for v in seen_invoices.values())

        return {
            "total_bills": len(seen_invoices),
            "total_lines": total_lines,
            "total_taxable": _r2(total_taxable),
            "total_cgst": _r2(total_cgst),
            "total_sgst": _r2(total_sgst),
            "total_igst": _r2(total_igst),
            "total_gst": _r2(total_gst),
            "eligible_taxable": _r2(eligible_taxable),
            "eligible_cgst": _r2(eligible_cgst),
            "eligible_sgst": _r2(eligible_sgst),
            "eligible_igst": _r2(eligible_igst),
            "eligible_gst": _r2(eligible_gst),
            "composition_gst_amount": _r2(composition_gst_amount),
            "total_bill_discount": _r2(total_bill_discount),
            "total_net": _r2(total_net),
            "unsplit_lines_count": unsplit_lines_count,
            "unsplit_bills_count": len(unsplit_bills),
            "unsplit_gst_amount": _r2(unsplit_gst_amount),
        }

    @staticmethod
    def _summarize_sales(rows: list[dict], *, line_filtered: bool) -> dict:
        seen_invoices: dict[int, dict] = {}
        line_taxable = 0.0
        line_cgst = 0.0
        line_sgst = 0.0
        line_igst = 0.0
        line_gst = 0.0
        line_amt = 0.0

        for r in rows:
            sid = r["sale_id"]
            line_taxable += r["taxable_amount"] or 0.0
            line_cgst += r["cgst_amount"] or 0.0
            line_sgst += r["sgst_amount"] or 0.0
            line_igst += r["igst_amount"] or 0.0
            line_gst += r["total_gst_amount"] or 0.0
            line_amt += r.get("net_line_amount") if r.get("net_line_amount") is not None else (r["amount"] or 0.0)
            if sid not in seen_invoices:
                seen_invoices[sid] = {
                    "discount": r["bill_discount"] or 0.0,
                    "taxable": r["bill_taxable_amount"] or 0.0,
                    "cgst": r["bill_cgst_amount"] or 0.0,
                    "sgst": r["bill_sgst_amount"] or 0.0,
                    "igst": r["bill_igst_amount"] or 0.0,
                    "total_gst": r["bill_total_gst_amount"] or 0.0,
                    "net_amount": r["bill_net_amount"] or 0.0,
                }

        if line_filtered:
            tot_tax = line_taxable
            tot_c = line_cgst
            tot_s = line_sgst
            tot_i = line_igst
            tot_g = line_gst
            tot_net = line_amt
        else:
            tot_tax = sum(v["taxable"] for v in seen_invoices.values())
            tot_c = sum(v["cgst"] for v in seen_invoices.values())
            tot_s = sum(v["sgst"] for v in seen_invoices.values())
            tot_i = sum(v["igst"] for v in seen_invoices.values())
            tot_g = sum(v["total_gst"] for v in seen_invoices.values())
            tot_net = sum(v["net_amount"] for v in seen_invoices.values())

        return {
            "total_bills": len(seen_invoices),
            "total_lines": len(rows),
            "total_taxable": _r2(tot_tax),
            "total_cgst": _r2(tot_c),
            "total_sgst": _r2(tot_s),
            "total_igst": _r2(tot_i),
            "total_gst": _r2(tot_g),
            "total_discount": _r2(sum(v["discount"] for v in seen_invoices.values())),
            "total_net": _r2(tot_net),
        }

    @staticmethod
    def _summarize_notes(
        rows: list[dict], *, doc_id_key: str, line_filtered: bool
    ) -> dict:
        seen_docs: dict[int, dict] = {}
        line_tax = 0.0
        line_c = 0.0
        line_s = 0.0
        line_i = 0.0
        line_g = 0.0
        line_amt = 0.0

        for r in rows:
            did = r[doc_id_key]
            line_tax += r["taxable_amount"] or 0.0
            line_c += r["cgst_amount"] or 0.0
            line_s += r["sgst_amount"] or 0.0
            line_i += r["igst_amount"] or 0.0
            line_g += r["total_gst_amount"] or 0.0
            line_amt += r.get("net_line_amount") if r.get("net_line_amount") is not None else (r["amount"] or 0.0)
            if did not in seen_docs:
                seen_docs[did] = {
                    "taxable": r["hdr_taxable_amount"] or 0.0,
                    "cgst": r["hdr_cgst_amount"] or 0.0,
                    "sgst": r["hdr_sgst_amount"] or 0.0,
                    "igst": r["hdr_igst_amount"] or 0.0,
                    "total_gst": r["hdr_total_gst_amount"] or 0.0,
                    "total_amount": r["hdr_total_amount"] or 0.0,
                }

        if line_filtered:
            tot_tax, tot_c, tot_s, tot_i, tot_g, tot_amt = (
                line_tax, line_c, line_s, line_i, line_g, line_amt
            )
        else:
            tot_tax = sum(v["taxable"] for v in seen_docs.values())
            tot_c = sum(v["cgst"] for v in seen_docs.values())
            tot_s = sum(v["sgst"] for v in seen_docs.values())
            tot_i = sum(v["igst"] for v in seen_docs.values())
            tot_g = sum(v["total_gst"] for v in seen_docs.values())
            tot_amt = sum(v["total_amount"] for v in seen_docs.values())

        return {
            "total_notes": len(seen_docs),
            "total_lines": len(rows),
            "total_taxable": _r2(tot_tax),
            "total_cgst": _r2(tot_c),
            "total_sgst": _r2(tot_s),
            "total_igst": _r2(tot_i),
            "total_gst": _r2(tot_g),
            "total_amount": _r2(tot_amt),
        }
