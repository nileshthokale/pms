"""Explicit one-time CLI tool to backfill CGST/SGST splits on old purchases.

Never runs automatically during startup or ``init_database()``. Only populates
purchase rows whose ``cgst_amount`` / ``sgst_amount`` / ``igst_amount`` are
all ``NULL`` using the already-stored ``gst_amount`` (50/50 intra-state or
full IGST if supplier state/GSTIN is inter-state against Shop Profile).

Usage:
    python tools/migrate_purchase_gst_split.py --db data\\pharmacy.db --dry-run
    python tools/migrate_purchase_gst_split.py --db path\\to\\copy.db --apply
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from decimal import Decimal, ROUND_HALF_UP

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.connection import init_database
from database.settings_dao import SettingsDAO
from database.tax_structures import extract_gstin_state_code, is_inter_state


def _split(gst_amt: float, inter_state: bool) -> tuple[float, float, float]:
    val = Decimal(str(float(gst_amt or 0.0))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if val <= Decimal("0"):
        return (0.0, 0.0, 0.0)
    if inter_state:
        return (0.0, 0.0, float(val))
    cgst = (val / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sgst = (val - cgst).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return (float(cgst), float(sgst), 0.0)


def migrate_purchase_splits(db_path: str, *, apply: bool = False) -> dict[str, int]:
    """Derive CGST/SGST/IGST splits for legacy purchase rows with NULL splits."""
    prev_db = os.environ.get("PHARMACY_DB")
    os.environ["PHARMACY_DB"] = os.path.abspath(db_path)
    try:
        if apply:
            init_database()
        conn = sqlite3.connect(os.path.abspath(db_path))
        conn.row_factory = sqlite3.Row
        try:
            inv_cols = {r[1] for r in conn.execute("PRAGMA table_info(purchase_invoices)")}
            item_cols = {r[1] for r in conn.execute("PRAGMA table_info(purchase_invoice_items)")}
            if not {"taxable_amount", "cgst_amount", "sgst_amount", "igst_amount"}.issubset(inv_cols):
                raise RuntimeError("Database missing purchase GST split columns; run with --apply or init_database() first.")
            if not {"cgst_amount", "sgst_amount", "igst_amount"}.issubset(item_cols):
                raise RuntimeError("Database missing purchase_invoice_items GST split columns.")

            shop = SettingsDAO.get_shop_profile()
            unsplit_headers = conn.execute(
                """
                SELECT pi.id, pi.supplier_id, pi.total_amount, pi.gst_amount,
                       COALESCE(s.state, '') AS sup_state,
                       COALESCE(s.gstin, '') AS sup_gstin,
                       COALESCE(s.sales_tax_no, '') AS sup_stno,
                       COALESCE(s.vat_tin, '') AS sup_vattin,
                       COALESCE(al.tax_no, '') AS sup_ledtax
                FROM purchase_invoices pi
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                WHERE pi.cgst_amount IS NULL
                  AND pi.sgst_amount IS NULL
                  AND pi.igst_amount IS NULL
                ORDER BY pi.id
                """
            ).fetchall()

            touched_invoices = 0
            touched_items = 0
            if apply:
                conn.execute("BEGIN")

            for hdr in unsplit_headers:
                party_gstin = ""
                for cand in (hdr["sup_gstin"], hdr["sup_stno"], hdr["sup_vattin"], hdr["sup_ledtax"]):
                    if extract_gstin_state_code(cand):
                        party_gstin = str(cand).strip()
                        break
                inter = is_inter_state(
                    party_state=hdr["sup_state"] or "",
                    party_gstin=party_gstin,
                    shop_state=shop.get("shop_state", "MAHARASHTRA"),
                    shop_gstin=shop.get("shop_gstin", ""),
                )

                items = conn.execute(
                    """
                    SELECT id, gst_amount, cgst_amount, sgst_amount, igst_amount
                    FROM purchase_invoice_items
                    WHERE purchase_invoice_id = ?
                    """,
                    (hdr["id"],),
                ).fetchall()

                sum_c, sum_s, sum_i = 0.0, 0.0, 0.0
                for it in items:
                    if it["cgst_amount"] is None and it["sgst_amount"] is None and it["igst_amount"] is None:
                        c, s, i = _split(float(it["gst_amount"] or 0.0), inter)
                        touched_items += 1
                        if apply:
                            conn.execute(
                                "UPDATE purchase_invoice_items SET cgst_amount = ?, sgst_amount = ?, igst_amount = ? WHERE id = ?",
                                (c, s, i, it["id"]),
                            )
                    else:
                        c = float(it["cgst_amount"] or 0.0)
                        s = float(it["sgst_amount"] or 0.0)
                        i = float(it["igst_amount"] or 0.0)
                    sum_c += c
                    sum_s += s
                    sum_i += i

                if not items:
                    sum_c, sum_s, sum_i = _split(float(hdr["gst_amount"] or 0.0), inter)

                touched_invoices += 1
                if apply:
                    conn.execute(
                        """
                        UPDATE purchase_invoices
                        SET taxable_amount = COALESCE(taxable_amount, ?),
                            cgst_amount = ?,
                            sgst_amount = ?,
                            igst_amount = ?
                        WHERE id = ?
                        """,
                        (
                            round(float(hdr["total_amount"] or 0.0), 2),
                            round(sum_c, 2),
                            round(sum_s, 2),
                            round(sum_i, 2),
                            hdr["id"],
                        ),
                    )

            # Also pick up any orphaned items whose header had non-NULL splits
            orphan_items = conn.execute(
                """
                SELECT pii.id, pii.gst_amount,
                       COALESCE(s.state, '') AS sup_state,
                       COALESCE(s.gstin, '') AS sup_gstin,
                       COALESCE(s.sales_tax_no, '') AS sup_stno,
                       COALESCE(s.vat_tin, '') AS sup_vattin,
                       COALESCE(al.tax_no, '') AS sup_ledtax
                FROM purchase_invoice_items pii
                JOIN purchase_invoices pi ON pi.id = pii.purchase_invoice_id
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                WHERE pii.cgst_amount IS NULL
                  AND pii.sgst_amount IS NULL
                  AND pii.igst_amount IS NULL
                  AND NOT (pi.cgst_amount IS NULL AND pi.sgst_amount IS NULL AND pi.igst_amount IS NULL)
                """
            ).fetchall()
            for it in orphan_items:
                party_gstin = ""
                for cand in (it["sup_gstin"], it["sup_stno"], it["sup_vattin"], it["sup_ledtax"]):
                    if extract_gstin_state_code(cand):
                        party_gstin = str(cand).strip()
                        break
                inter = is_inter_state(
                    party_state=it["sup_state"] or "",
                    party_gstin=party_gstin,
                    shop_state=shop.get("shop_state", "MAHARASHTRA"),
                    shop_gstin=shop.get("shop_gstin", ""),
                )
                c, s, i = _split(float(it["gst_amount"] or 0.0), inter)
                touched_items += 1
                if apply:
                    conn.execute(
                        "UPDATE purchase_invoice_items SET cgst_amount = ?, sgst_amount = ?, igst_amount = ? WHERE id = ?",
                        (c, s, i, it["id"]),
                    )

            if apply:
                conn.commit()
            return {
                "invoices_touched": touched_invoices,
                "items_touched": touched_items,
            }
        except Exception:
            if apply:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            conn.close()
    finally:
        if prev_db is None:
            os.environ.pop("PHARMACY_DB", None)
        else:
            os.environ["PHARMACY_DB"] = prev_db


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill legacy purchase CGST/SGST/IGST splits from stored gst_amount.")
    parser.add_argument("--db", required=True, help="Path to SQLite database file")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Report counts without modifying the database")
    mode.add_argument("--apply", action="store_true", help="Apply migration to the target database")
    args = parser.parse_args()

    res = migrate_purchase_splits(args.db, apply=bool(args.apply))
    label = "APPLIED" if args.apply else "DRY-RUN"
    print(f"[{label}] purchase_invoices touched: {res['invoices_touched']}, purchase_invoice_items touched: {res['items_touched']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
