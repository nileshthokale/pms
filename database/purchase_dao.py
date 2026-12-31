from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from database.connection import get_connection
from database.accounting_posting import (
    PostingError,
    SOURCE_PURCHASE_INVOICE,
    posting_engine,
)
from database import auth
from database.discount_distribution import distribute_header_discount_decimal
from database.sales_dao import ConcurrentEditError
from database.settings_dao import SettingsDAO
import sqlite3
from database.tax_structures import (
    extract_gstin_state_code,
    is_inter_state,
    parse_gst_percent,
    resolve_line_hsn_code,
)


def _resolve_purchase_inter_state(cur, supplier_id: int | None) -> bool:
    """Determine if a purchase from *supplier_id* is inter-state (IGST)."""
    if not supplier_id:
        return False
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
    for cand in (
        row["gstin"],
        row["sales_tax_no"],
        row["vat_tin"],
        row["vat_or_tin"],
        row["ledger_tax_no"],
    ):
        if extract_gstin_state_code(cand):
            party_gstin = str(cand).strip()
            break
    shop = SettingsDAO.get_shop_profile()
    return is_inter_state(
        party_state=row["state"] or "",
        party_gstin=party_gstin,
        shop_state=shop.get("shop_state", "MAHARASHTRA"),
        shop_gstin=shop.get("shop_gstin", ""),
    )


def _split_purchase_gst(gst_amount: float, inter_state: bool) -> tuple[float, float, float]:
    """Split line or header GST amount into (cgst, sgst, igst), adjusting 1 paisa in SGST."""
    gst_dec = Decimal(str(float(gst_amount or 0.0))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if gst_dec <= Decimal("0"):
        return (0.0, 0.0, 0.0)
    if inter_state:
        return (0.0, 0.0, float(gst_dec))
    cgst = (gst_dec / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sgst = (gst_dec - cgst).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return (float(cgst), float(sgst), 0.0)


def _require_delete_permission(actor: dict | None) -> None:
    if not auth.has_permission(actor, auth.PERM_DELETE_TRANSACTIONS):
        raise auth.PermissionDenied("Permission required: delete_transactions")


def pack_factor(pack_size) -> float:
    """Units per pack for stock conversion (stock is loose units/tablets).

    Purchase ``pay_qty``/``free_qty`` are recorded in packs while
    ``stock_batches.stock_qty`` holds individual loose units, so postings
    multiply by this factor. Robustly parses:
      - Plain numbers: "10" -> 10.0, "15" -> 15.0
      - Text suffixes: "10'S" -> 10.0, "10TAB" -> 10.0, "100ML" -> 100.0
      - Multiplications: "1*10" -> 10.0, "10*10" -> 100.0, "1X10" -> 10.0
    Non-numeric or missing pack sizes fall back to 1.0.
    """
    if pack_size is None:
        return 1.0
    text = str(pack_size).strip()
    if not text:
        return 1.0
    try:
        factor = float(text)
        return factor if factor > 0 else 1.0
    except (ValueError, TypeError):
        pass

    import re
    # Check for expressions like 10*10 or 1*10 or 1X10
    mult = re.match(r'^(\d+(?:\.\d+)?)\s*[*xX]\s*(\d+(?:\.\d+)?)$', text)
    if mult:
        try:
            val = float(mult.group(1)) * float(mult.group(2))
            return val if val > 0 else 1.0
        except (ValueError, TypeError):
            pass

    # Extract leading or embedded number (e.g., 10's, 10TAB, 10 CAP, 100ML)
    m = re.search(r'(\d+(?:\.\d+)?)', text)
    if m:
        try:
            val = float(m.group(1))
            return val if val > 0 else 1.0
        except (ValueError, TypeError):
            pass

    return 1.0


def _round2_rate(val: float) -> float:
    """Round a rate to 2 decimal places using ROUND_HALF_UP."""
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _d2(val: object) -> Decimal:
    return Decimal(str(float(val or 0.0))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _prepare_purchase_lines_and_totals(
    cur: sqlite3.Cursor,
    items: list[dict],
    *,
    bill_discount: float,
    inter_state: bool,
    record_gst_split: bool,
    taxable_amount: float | None,
    cgst_amount: float | None,
    sgst_amount: float | None,
    igst_amount: float | None,
    total_amount: float,
    gst_amount: float,
    is_composition: bool = False,
) -> tuple[
    list[dict],
    tuple[float | None, float | None, float | None, float | None],
    float,
]:
    """Prepare purchase lines and header totals, distributing *bill_discount* if > 0.

    When ``bill_discount <= 0``, every existing line value (``amount``,
    ``taxable_amount``, ``cgst_amount``, ``sgst_amount``, ``igst_amount``,
    ``gst_amount``, ``purchase_rate``, ``net_rate``, ``pp``) and header total is
    preserved untouched so all zero-discount flows stay byte-identical.
    """
    bill_disc_dec = _d2(max(0.0, float(bill_discount or 0.0)))
    line_amounts = [max(Decimal("0.00"), _d2(it.get("amount", 0.0))) for it in items]

    if bill_disc_dec > Decimal("0.00") and items and sum(line_amounts, Decimal("0.00")) > Decimal("0.00"):
        shares = distribute_header_discount_decimal(
            line_amounts, bill_disc_dec, cap_to_total=True
        )
    else:
        shares = [Decimal("0.00")] * len(items)

    gst_on_free = False
    if bill_disc_dec > Decimal("0.00"):
        try:
            gst_on_free = bool(SettingsDAO.is_gst_on_free_qty())
        except Exception:
            gst_on_free = False

    prepared_items: list[dict] = []
    sum_cgst = Decimal("0.00")
    sum_sgst = Decimal("0.00")
    sum_igst = Decimal("0.00")
    sum_gst = Decimal("0.00")
    sum_line_taxable = Decimal("0.00")

    for item, share in zip(items, shares):
        enriched = dict(item)
        share_f = float(share)
        enriched["header_discount_share"] = share_f

        if share > Decimal("0.00"):
            orig_amt = _d2(item.get("amount", 0.0))
            eff_amt = max(Decimal("0.00"), (orig_amt - share).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            pay_qty = float(item.get("pay_qty") or 0.0)
            free_qty = float(item.get("free_qty") or 0.0)
            rate = float(item.get("rate") or 0.0)
            disc_pct = float(item.get("discount") or 0.0)

            gst_pct = float(item.get("gst_percent") or 0.0)
            if gst_pct <= 0.0 and item.get("item_id"):
                master = cur.execute(
                    "SELECT tax_structure, legacy_tax_id FROM items WHERE id = ?",
                    (item["item_id"],),
                ).fetchone()
                if master is not None:
                    parsed = parse_gst_percent(master["tax_structure"], master["legacy_tax_id"])
                    if parsed is not None:
                        gst_pct = float(parsed)

            if gst_on_free and free_qty > 0.0 and rate > 0.0:
                full_gross = Decimal(str(pay_qty + free_qty)) * Decimal(str(rate))
                full_disc = (
                    full_gross * Decimal(str(disc_pct)) / Decimal("100")
                    if disc_pct
                    else Decimal("0")
                )
                base_taxable = full_gross - full_disc
                eff_taxable = max(
                    Decimal("0.00"),
                    (base_taxable - share).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                )
            else:
                eff_taxable = eff_amt

            eff_gst = (
                eff_taxable * Decimal(str(gst_pct)) / Decimal("100")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

            if record_gst_split:
                l_cgst_f, l_sgst_f, l_igst_f = _split_purchase_gst(
                    float(eff_gst), inter_state
                )
                l_cgst = _d2(l_cgst_f)
                l_sgst = _d2(l_sgst_f)
                l_igst = _d2(l_igst_f)
            else:
                l_cgst = None
                l_sgst = None
                l_igst = None

            line_total = eff_amt + eff_gst
            qty_total = pay_qty + free_qty
            eff_pur_rate = (
                float((line_total / Decimal(str(pay_qty))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                if pay_qty > 0.0
                else float(item.get("purchase_rate") or 0.0)
            )
            eff_net_rate = (
                float((line_total / Decimal(str(qty_total))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                if qty_total > 0.0
                else float(item.get("net_rate") or 0.0)
            )
            mrp_val = float(item.get("mrp") or 0.0)
            eff_pp = (
                float(
                    ((Decimal(str(mrp_val)) - Decimal(str(eff_pur_rate)))
                     / Decimal(str(eff_pur_rate))
                     * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                )
                if eff_pur_rate > 0.0
                else 0.0
            )

            enriched["taxable_amount"] = float(eff_taxable) if record_gst_split else None
            enriched["gst_amount"] = float(eff_gst)
            enriched["cgst_amount"] = float(l_cgst) if l_cgst is not None else None
            enriched["sgst_amount"] = float(l_sgst) if l_sgst is not None else None
            enriched["igst_amount"] = float(l_igst) if l_igst is not None else None
            enriched["purchase_rate"] = eff_pur_rate
            enriched["net_rate"] = eff_net_rate
            enriched["pp"] = eff_pp

            sum_line_taxable += eff_taxable
            sum_gst += eff_gst
            if record_gst_split and l_cgst is not None:
                sum_cgst += l_cgst
                sum_sgst += l_sgst
                sum_igst += l_igst
        else:
            line_amt_f = float(item.get("amount", 0.0) or 0.0)
            line_gst_f = float(item.get("gst_amount") or 0.0)
            if is_composition:
                qty_total = float(item.get("pay_qty") or 0.0) + float(item.get("free_qty") or 0.0)
                enriched["net_rate"] = (
                    _round2_rate((line_amt_f + line_gst_f) / qty_total)
                    if qty_total > 0
                    else float(item.get("net_rate") or 0.0)
                )
            line_tax_base = float(
                item.get("taxable_amount")
                if item.get("taxable_amount") is not None
                else line_amt_f
            )
            l_taxable_dec = _d2(line_tax_base)
            l_gst_dec = _d2(line_gst_f)
            sum_line_taxable += l_taxable_dec
            sum_gst += l_gst_dec

            if record_gst_split:
                if (
                    item.get("cgst_amount") is not None
                    or item.get("sgst_amount") is not None
                    or item.get("igst_amount") is not None
                ):
                    l_cgst_f = round(float(item.get("cgst_amount") or 0.0), 2)
                    l_sgst_f = round(float(item.get("sgst_amount") or 0.0), 2)
                    l_igst_f = round(float(item.get("igst_amount") or 0.0), 2)
                else:
                    l_cgst_f, l_sgst_f, l_igst_f = _split_purchase_gst(
                        float(item.get("gst_amount") or 0.0),
                        inter_state,
                    )
                enriched["taxable_amount"] = float(l_taxable_dec)
                enriched["cgst_amount"] = l_cgst_f
                enriched["sgst_amount"] = l_sgst_f
                enriched["igst_amount"] = l_igst_f
                sum_cgst += _d2(l_cgst_f)
                sum_sgst += _d2(l_sgst_f)
                sum_igst += _d2(l_igst_f)
            else:
                enriched["taxable_amount"] = None
                enriched["cgst_amount"] = None
                enriched["sgst_amount"] = None
                enriched["igst_amount"] = None

        prepared_items.append(enriched)

    if bill_disc_dec > Decimal("0.00") and items:
        hdr_gst_amount = float(sum_gst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if record_gst_split:
            hdr_taxable = float(sum_line_taxable.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            hdr_cgst = float(sum_cgst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            hdr_sgst = float(sum_sgst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            hdr_igst = float(sum_igst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        else:
            hdr_taxable = taxable_amount
            hdr_cgst = cgst_amount
            hdr_sgst = sgst_amount
            hdr_igst = igst_amount
    elif record_gst_split:
        hdr_gst_amount = float(gst_amount)
        if taxable_amount is not None:
            hdr_taxable = round(float(taxable_amount), 2)
        elif items:
            hdr_taxable = round(float(sum_line_taxable), 2)
        else:
            hdr_taxable = round(float(total_amount or 0.0), 2)
        if (
            cgst_amount is not None
            or sgst_amount is not None
            or igst_amount is not None
        ):
            hdr_cgst = round(float(cgst_amount or 0.0), 2)
            hdr_sgst = round(float(sgst_amount or 0.0), 2)
            hdr_igst = round(float(igst_amount or 0.0), 2)
        elif items:
            hdr_cgst = round(float(sum_cgst), 2)
            hdr_sgst = round(float(sum_sgst), 2)
            hdr_igst = round(float(sum_igst), 2)
        else:
            hdr_cgst, hdr_sgst, hdr_igst = _split_purchase_gst(
                float(gst_amount or 0.0), inter_state
            )
    else:
        hdr_gst_amount = float(gst_amount)
        hdr_taxable = taxable_amount
        hdr_cgst = cgst_amount
        hdr_sgst = sgst_amount
        hdr_igst = igst_amount

    return prepared_items, (hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst), hdr_gst_amount


def _blend_batch_net_rate(
    old_stock_qty: float,
    old_net_rate: float,
    old_pack_size,
    incoming_qty: float,
    incoming_net_rate: float,
    incoming_pack_size,
) -> float:
    """Compute quantity-weighted average net_rate for a stock batch.

    Both ``old_stock_qty`` and ``incoming_qty`` MUST be in loose units
    (matching ``stock_batches.stock_qty``). Rates are stored per pack, so
    when pack sizes match this reduces directly to:
        (old_stock_qty * old_net_rate + incoming_qty * incoming_net_rate)
        / (old_stock_qty + incoming_qty)
    When pack sizes differ, each layer is converted via ``pack_factor`` to
    loose-unit cost and expressed in ``old_pack_size`` (the batch's unit).
    """
    old_qty = float(old_stock_qty or 0.0)
    in_qty = float(incoming_qty or 0.0)
    old_rate = float(old_net_rate or 0.0)
    in_rate = float(incoming_net_rate or 0.0)
    old_factor = pack_factor(old_pack_size)
    in_factor = pack_factor(incoming_pack_size)

    if in_qty <= 0.0:
        return _round2_rate(old_rate) if old_qty > 0.0 else _round2_rate(in_rate)
    if old_qty <= 0.0:
        if in_factor == old_factor:
            return _round2_rate(in_rate)
        return _round2_rate((in_rate / in_factor) * old_factor)

    total_qty = old_qty + in_qty
    if total_qty <= 0.0:
        return _round2_rate(in_rate)

    if in_factor == old_factor:
        blended = (old_qty * old_rate + in_qty * in_rate) / total_qty
    else:
        old_cost = old_qty * (old_rate / old_factor)
        in_cost = in_qty * (in_rate / in_factor)
        blended = ((old_cost + in_cost) / total_qty) * old_factor
    return _round2_rate(max(0.0, blended))


def _unblend_batch_net_rate(
    current_stock_qty: float,
    current_net_rate: float,
    batch_pack_size,
    removed_qty: float,
    removed_net_rate: float,
    removed_pack_size,
) -> tuple[float, float]:
    """Reverse one purchase line's qty and net_rate from a stock batch safely.

    Returns ``(remaining_stock_qty, remaining_net_rate)`` clamped to
    non-negative values, avoiding divide-by-zero and inflation on zero-rate
    legacy rows.
    """
    cur_qty = float(current_stock_qty or 0.0)
    cur_rate = float(current_net_rate or 0.0)
    rem_in_qty = float(removed_qty or 0.0)
    rem_in_rate = float(removed_net_rate or 0.0)
    batch_factor = pack_factor(batch_pack_size)
    rem_factor = pack_factor(removed_pack_size)

    remaining_qty = max(cur_qty - rem_in_qty, 0.0)
    if remaining_qty <= 0.0 or rem_in_qty <= 0.0 or rem_in_rate <= 0.0 or cur_rate <= 0.0:
        return (remaining_qty, cur_rate)

    if rem_factor == batch_factor:
        remaining_cost = cur_qty * cur_rate - rem_in_qty * rem_in_rate
        remaining_rate = remaining_cost / remaining_qty
    else:
        remaining_cost = (
            cur_qty * (cur_rate / batch_factor) - rem_in_qty * (rem_in_rate / rem_factor)
        )
        remaining_rate = (remaining_cost / remaining_qty) * batch_factor

    return (remaining_qty, _round2_rate(max(0.0, remaining_rate)))


class PurchaseDAO:
    """Data access for purchase invoices, invoice items, and stock batches."""

    # ------------------------------------------------------------------
    # Voucher number
    # ------------------------------------------------------------------

    @staticmethod
    def generate_next_voucher_no(
        purchase_type: str = "Credit",
        cur: sqlite3.Cursor | sqlite3.Connection | None = None,
        transaction_date: str | None = None,
    ) -> str:
        should_close = False
        if cur is None:
            conn = get_connection()
            should_close = True
            cur_or_conn = conn
        else:
            cur_or_conn = cur
        try:
            ptype = (purchase_type or "Credit").strip()
            from database import financial_year

            fy_name = financial_year.resolve_fy_name(
                cur_or_conn, transaction_date=transaction_date
            )
            if fy_name:
                return financial_year.next_fy_sequence_number(
                    cur_or_conn,
                    "purchase_invoices",
                    "voucher_no",
                    f"{fy_name}-{ptype}-",
                    width=3,
                    allow_collision_suffix=True,
                )

            # Fallback when no active financial year is configured
            return financial_year.next_fy_sequence_number(
                cur_or_conn,
                "purchase_invoices",
                "voucher_no",
                "PV-",
                width=1,
            )
        finally:
            if should_close:
                conn.close()

    # ------------------------------------------------------------------
    # Invoice CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def get_all() -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT pi.*, s.supplier_name
                FROM purchase_invoices pi
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                ORDER BY pi.id DESC
                """
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(invoice_id: int) -> dict | None:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT pi.*, s.supplier_name,
                       COALESCE(s.gstin, '') AS supplier_gstin,
                       COALESCE(s.state, '') AS supplier_state,
                       COALESCE(s.sales_tax_no, '') AS supplier_sales_tax_no,
                       COALESCE(al.tax_no, '') AS supplier_ledger_tax_no
                FROM purchase_invoices pi
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                WHERE pi.id = ?
                """,
                (invoice_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_all_filtered(start_date: str = "", end_date: str = "",
                         supplier_id: int | None = None) -> list[dict]:
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []
            if start_date:
                clauses.append("pi.voucher_date >= ?")
                params.append(start_date)
            if end_date:
                clauses.append("pi.voucher_date <= ?")
                params.append(end_date)
            if supplier_id is not None:
                clauses.append("pi.supplier_id = ?")
                params.append(supplier_id)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            cur = conn.execute(
                f"""
                SELECT pi.*, s.supplier_name
                FROM purchase_invoices pi
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                {where}
                ORDER BY pi.id DESC
                """,
                params,
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def insert_invoice(*, voucher_no: str, voucher_date: str, voucher_time: str,
                       purchase_type: str, supplier_id: int | None,
                       invoice_no: str, invoice_date: str,
                       invoice_net_amount: float, bill_discount: float,
                       due_date: str, total_amount: float, gst_amount: float,
                       debit_note_amount: float, other_amount: float,
                       paid_amount: float, round_off: float, net_amount: float,
                       remarks: str, items: list[dict],
                       settlements: list[dict] | None = None,
                       taxable_amount: float | None = None,
                       cgst_amount: float | None = None,
                       sgst_amount: float | None = None,
                       igst_amount: float | None = None,
                       record_gst_split: bool = True,
                       is_composition: bool | None = None,
                       actor: dict | None = None,
                       reason: str = "",
                       allow_future_date: bool = False) -> int:
        """Insert invoice + items + stock in a single transaction.

        Each dict in *items* must contain at least: item_id, batch_no,
        pay_qty, free_qty, rate, mrp, discount, gst_percent, amount,
        purchase_rate, net_rate, pp, pack_size, expiry, gst_amount.
        Returns the new invoice id.
        """
        from database import financial_year

        eff_comp = False

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            from database.date_lock import (
                record_backdated_audit,
                validate_transaction_date,
            )
            date_check = validate_transaction_date(
                voucher_date,
                module="PURCHASE",
                action="NEW",
                actor=actor,
                cur=cur,
                allow_future_date=allow_future_date,
            )
            from database.gst_period_lock import assert_period_not_filed
            assert_period_not_filed(voucher_date, action="create", cur=cur)

            inter_state = _resolve_purchase_inter_state(cur, supplier_id) if record_gst_split else False

            prepared_items, (hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst), hdr_gst_amount = (
                _prepare_purchase_lines_and_totals(
                    cur,
                    items,
                    bill_discount=bill_discount,
                    inter_state=inter_state,
                    record_gst_split=record_gst_split,
                    taxable_amount=taxable_amount,
                    cgst_amount=cgst_amount,
                    sgst_amount=sgst_amount,
                    igst_amount=igst_amount,
                    total_amount=total_amount,
                    gst_amount=gst_amount,
                    is_composition=eff_comp,
                )
            )

            def _do_insert(cand_vno: str) -> int:
                cur.execute(
                    """
                    INSERT INTO purchase_invoices (
                        voucher_no, voucher_date, voucher_time, purchase_type,
                        supplier_id, invoice_no, invoice_date, invoice_net_amount,
                        bill_discount, due_date, total_amount, taxable_amount,
                        cgst_amount, sgst_amount, igst_amount, gst_amount,
                        debit_note_amount, other_amount, paid_amount, round_off,
                        net_amount, is_composition, remarks
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand_vno, voucher_date, voucher_time, purchase_type,
                        supplier_id, invoice_no, invoice_date, invoice_net_amount,
                        bill_discount, due_date, total_amount, hdr_taxable,
                        hdr_cgst, hdr_sgst, hdr_igst, hdr_gst_amount,
                        debit_note_amount, other_amount, paid_amount, round_off,
                        net_amount, 1 if eff_comp else 0, remarks,
                    ),
                )
                return cur.lastrowid

            voucher_no, invoice_id = financial_year.insert_with_number_retry(
                initial_number=voucher_no,
                generate_fn=lambda: PurchaseDAO.generate_next_voucher_no(
                    purchase_type=purchase_type, cur=cur, transaction_date=voucher_date
                ),
                insert_fn=_do_insert,
                column_name="voucher_no",
            )

            item_hsn_cache: dict[int, str] = {}
            for item in prepared_items:
                eff_net_rate = float(item.get("net_rate") or 0.0)
                l_hsn = resolve_line_hsn_code(
                    cur,
                    item.get("item_id"),
                    item.get("hsn_code"),
                    has_line_hsn=("hsn_code" in item),
                    item_hsn_cache=item_hsn_cache,
                )
                cur.execute(
                    """
                    INSERT INTO purchase_invoice_items (
                        purchase_invoice_id, item_id, pack_size, pay_qty,
                        free_qty, batch_no, expiry, rate, mrp, discount,
                        header_discount_share,
                        gst_percent, hsn_code, taxable_amount, cgst_amount, sgst_amount,
                        igst_amount, gst_amount, amount, purchase_rate, net_rate, pp
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id, item["item_id"], item.get("pack_size", ""),
                        item["pay_qty"], item["free_qty"], item["batch_no"],
                        item["expiry"], item["rate"], item["mrp"],
                        item["discount"], item["header_discount_share"],
                        item["gst_percent"], l_hsn,
                        item["taxable_amount"], item["cgst_amount"],
                        item["sgst_amount"], item["igst_amount"],
                        item["gst_amount"],
                        item["amount"], item["purchase_rate"], eff_net_rate,
                        item["pp"],
                    ),
                )

                # Stock batch: find existing or create new
                cur.execute(
                    """
                    SELECT id, stock_qty, net_rate, purchase_rate, pack_size
                    FROM stock_batches
                    WHERE item_id = ? AND batch_no = ?
                    """,
                    (item["item_id"], item["batch_no"]),
                )
                batch = cur.fetchone()
                # pay/free are packs; stock is loose units.
                qty_to_add = (item["pay_qty"] + item["free_qty"]) * pack_factor(
                    item.get("pack_size", ""))
                if batch:
                    old_net = float(batch["net_rate"] or 0.0)
                    if old_net <= 0.0:
                        old_net = float(batch["purchase_rate"] or 0.0)
                    new_net_rate = _blend_batch_net_rate(
                        old_stock_qty=batch["stock_qty"],
                        old_net_rate=old_net,
                        old_pack_size=batch["pack_size"],
                        incoming_qty=qty_to_add,
                        incoming_net_rate=eff_net_rate,
                        incoming_pack_size=item.get("pack_size", ""),
                    )
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = stock_qty + ?, net_rate = ? WHERE id = ?",
                        (qty_to_add, new_net_rate, batch["id"]),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO stock_batches (
                            item_id, batch_no, expiry, pack_size, mrp,
                            purchase_rate, net_rate, stock_qty
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["item_id"], item["batch_no"], item["expiry"],
                            item.get("pack_size", ""), item["mrp"],
                            item["purchase_rate"], eff_net_rate, qty_to_add,
                        ),
                    )

            # Apply any debit note adjustments inside this transaction
            if settlements:
                from database.debit_note_dao import DebitNoteDAO
                DebitNoteDAO.settle_debit_notes(
                    settlements, invoice_id, cur=cur,
                    settlement_date=voucher_date, settlement_time=voucher_time
                )

            # Accounting posting joins THIS transaction (atomic with save).
            posting_engine.post_purchase_invoice(invoice_id, cur=cur)

            if date_check["is_backdated"] and date_check["effective_user"] is not None:
                record_backdated_audit(
                    module="PURCHASE",
                    doc_id=invoice_id,
                    doc_no=voucher_no,
                    doc_date=date_check["date"],
                    action="NEW",
                    amount=float(net_amount or 0.0),
                    reason=reason,
                    actor=actor,
                    cur=cur,
                )

            conn.commit()
            return invoice_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def update_invoice(*, invoice_id: int, voucher_no: str, voucher_date: str,
                       voucher_time: str, purchase_type: str,
                       supplier_id: int | None, invoice_no: str,
                       invoice_date: str, invoice_net_amount: float,
                       bill_discount: float, due_date: str,
                       total_amount: float, gst_amount: float,
                       debit_note_amount: float, other_amount: float,
                       paid_amount: float, round_off: float,
                       net_amount: float, remarks: str,
                       items: list[dict],
                       settlements: list[dict] | None = None,
                       taxable_amount: float | None = None,
                       cgst_amount: float | None = None,
                       sgst_amount: float | None = None,
                       igst_amount: float | None = None,
                       record_gst_split: bool = True,
                       reason: str = "",
                       actor: dict | None = None,
                       is_composition: bool | None = None,
                       allow_future_date: bool = False,
                       expected_version: int | None = None) -> None:
        """Update invoice + replace items + adjust stock in a single transaction.

        Stock from old items is reversed; stock from new items is applied.
        """
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            old_row = cur.execute(
                "SELECT id, voucher_no, voucher_date, net_amount, "
                "COALESCE(is_composition, 0) AS is_composition, "
                "COALESCE(version, 1) AS version "
                "FROM purchase_invoices WHERE id = ?",
                (invoice_id,),
            ).fetchone()
            if expected_version is not None:
                if old_row is None or int(old_row["version"]) != int(expected_version):
                    raise ConcurrentEditError("Bill changed by another user, reopen bill")
            old_vno = str(old_row["voucher_no"] or "") if old_row else ""
            old_voucher_date = str(old_row["voucher_date"] or "") if old_row else ""
            old_net_amount = float(old_row["net_amount"] or 0.0) if old_row else 0.0

            from database.date_lock import (
                record_backdated_audit,
                validate_transaction_date,
            )
            date_check = validate_transaction_date(
                voucher_date,
                module="PURCHASE",
                action="EDIT",
                old_date=old_voucher_date or None,
                actor=actor,
                cur=cur,
                allow_future_date=allow_future_date,
            )
            from database.gst_period_lock import assert_period_not_filed
            if old_row is not None:
                assert_period_not_filed(old_row["voucher_date"], action="edit", cur=cur)
            assert_period_not_filed(voucher_date, action="edit", cur=cur)

            eff_comp = False

            # Reverse previous accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_PURCHASE_INVOICE, invoice_id, cur=cur)

            # Reverse and re-apply debit note settlements
            from database.debit_note_dao import DebitNoteDAO
            DebitNoteDAO.reverse_settlements_for_invoice(invoice_id, cur=cur)
            if settlements:
                DebitNoteDAO.settle_debit_notes(
                    settlements, invoice_id, cur=cur,
                    settlement_date=voucher_date, settlement_time=voucher_time
                )

            # Reverse old stock & net_rate contribution (pay/free are packs;
            # stock is loose units; the line's own pack_size is authoritative).
            cur.execute(
                """
                SELECT item_id, batch_no, pay_qty, free_qty, pack_size,
                       net_rate, purchase_rate
                FROM purchase_invoice_items
                WHERE purchase_invoice_id = ?
                """,
                (invoice_id,),
            )
            for old in cur.fetchall():
                qty_to_sub = (old["pay_qty"] + old["free_qty"]) * pack_factor(
                    old["pack_size"])
                batch = cur.execute(
                    """
                    SELECT id, stock_qty, net_rate, purchase_rate, pack_size
                    FROM stock_batches
                    WHERE item_id = ? AND batch_no = ?
                    """,
                    (old["item_id"], old["batch_no"]),
                ).fetchone()
                if batch is None:
                    continue
                old_line_net = float(old["net_rate"] or 0.0)
                if old_line_net <= 0.0:
                    old_line_net = float(old["purchase_rate"] or 0.0)
                cur_batch_net = float(batch["net_rate"] or 0.0)
                if cur_batch_net <= 0.0:
                    cur_batch_net = float(batch["purchase_rate"] or 0.0)
                rem_qty, rem_net_rate = _unblend_batch_net_rate(
                    current_stock_qty=batch["stock_qty"],
                    current_net_rate=cur_batch_net,
                    batch_pack_size=batch["pack_size"],
                    removed_qty=qty_to_sub,
                    removed_net_rate=old_line_net,
                    removed_pack_size=old["pack_size"],
                )
                if rem_qty > 0.0 and old_line_net > 0.0:
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = ?, net_rate = ? WHERE id = ?",
                        (rem_qty, rem_net_rate, batch["id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = ? WHERE id = ?",
                        (rem_qty, batch["id"]),
                    )

            # Delete old items
            cur.execute(
                "DELETE FROM purchase_invoice_items WHERE purchase_invoice_id = ?",
                (invoice_id,),
            )

            inter_state = _resolve_purchase_inter_state(cur, supplier_id) if record_gst_split else False

            prepared_items, (hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst), hdr_gst_amount = (
                _prepare_purchase_lines_and_totals(
                    cur,
                    items,
                    bill_discount=bill_discount,
                    inter_state=inter_state,
                    record_gst_split=record_gst_split,
                    taxable_amount=taxable_amount,
                    cgst_amount=cgst_amount,
                    sgst_amount=sgst_amount,
                    igst_amount=igst_amount,
                    total_amount=total_amount,
                    gst_amount=gst_amount,
                    is_composition=eff_comp,
                )
            )

            # Update invoice header
            cur.execute(
                """
                UPDATE purchase_invoices SET
                    voucher_no = ?, voucher_date = ?, voucher_time = ?,
                    purchase_type = ?, supplier_id = ?, invoice_no = ?,
                    invoice_date = ?, invoice_net_amount = ?,
                    bill_discount = ?, due_date = ?, total_amount = ?,
                    taxable_amount = ?, cgst_amount = ?, sgst_amount = ?, igst_amount = ?,
                    gst_amount = ?, debit_note_amount = ?, other_amount = ?,
                    paid_amount = ?, round_off = ?, net_amount = ?, is_composition = ?, remarks = ?,
                    version = COALESCE(version, 1) + 1
                WHERE id = ?
                """,
                (
                    voucher_no, voucher_date, voucher_time, purchase_type,
                    supplier_id, invoice_no, invoice_date, invoice_net_amount,
                    bill_discount, due_date, total_amount, hdr_taxable,
                    hdr_cgst, hdr_sgst, hdr_igst,
                    hdr_gst_amount, debit_note_amount, other_amount, paid_amount,
                    round_off, net_amount, 1 if eff_comp else 0, remarks, invoice_id,
                ),
            )

            # Insert new items + apply stock
            item_hsn_cache: dict[int, str] = {}
            for item in prepared_items:
                eff_net_rate = float(item.get("net_rate") or 0.0)
                l_hsn = resolve_line_hsn_code(
                    cur,
                    item.get("item_id"),
                    item.get("hsn_code"),
                    has_line_hsn=("hsn_code" in item),
                    item_hsn_cache=item_hsn_cache,
                )
                cur.execute(
                    """
                    INSERT INTO purchase_invoice_items (
                        purchase_invoice_id, item_id, pack_size, pay_qty,
                        free_qty, batch_no, expiry, rate, mrp, discount,
                        header_discount_share,
                        gst_percent, hsn_code, taxable_amount, cgst_amount, sgst_amount,
                        igst_amount, gst_amount, amount, purchase_rate, net_rate, pp
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id, item["item_id"], item.get("pack_size", ""),
                        item["pay_qty"], item["free_qty"], item["batch_no"],
                        item["expiry"], item["rate"], item["mrp"],
                        item["discount"], item["header_discount_share"],
                        item["gst_percent"], l_hsn,
                        item["taxable_amount"], item["cgst_amount"],
                        item["sgst_amount"], item["igst_amount"],
                        item["gst_amount"],
                        item["amount"], item["purchase_rate"], eff_net_rate,
                        item["pp"],
                    ),
                )

                cur.execute(
                    """
                    SELECT id, stock_qty, net_rate, purchase_rate, pack_size
                    FROM stock_batches
                    WHERE item_id = ? AND batch_no = ?
                    """,
                    (item["item_id"], item["batch_no"]),
                )
                batch = cur.fetchone()
                # pay/free are packs; stock is loose units.
                qty_to_add = (item["pay_qty"] + item["free_qty"]) * pack_factor(
                    item.get("pack_size", ""))
                if batch:
                    old_net = float(batch["net_rate"] or 0.0)
                    if old_net <= 0.0:
                        old_net = float(batch["purchase_rate"] or 0.0)
                    new_net_rate = _blend_batch_net_rate(
                        old_stock_qty=batch["stock_qty"],
                        old_net_rate=old_net,
                        old_pack_size=batch["pack_size"],
                        incoming_qty=qty_to_add,
                        incoming_net_rate=eff_net_rate,
                        incoming_pack_size=item.get("pack_size", ""),
                    )
                    cur.execute(
                        "UPDATE stock_batches SET stock_qty = stock_qty + ?, net_rate = ? WHERE id = ?",
                        (qty_to_add, new_net_rate, batch["id"]),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO stock_batches (
                            item_id, batch_no, expiry, pack_size, mrp,
                            purchase_rate, net_rate, stock_qty
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["item_id"], item["batch_no"], item["expiry"],
                            item.get("pack_size", ""), item["mrp"],
                            item["purchase_rate"], eff_net_rate, qty_to_add,
                        ),
                    )

            # Post new accounting effect inside THIS transaction
            posting_engine.post_purchase_invoice(invoice_id, cur=cur)

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="PURCHASE",
                    doc_id=invoice_id,
                    doc_no=str(voucher_no or old_vno),
                    action="EDIT",
                    old_amount=old_net_amount,
                    new_amount=float(net_amount or 0.0),
                    reason=reason,
                    actor=actor,
                    cur=cur,
                )
                if date_check["is_backdated"] and date_check["effective_user"] is not None:
                    record_backdated_audit(
                        module="PURCHASE",
                        doc_id=invoice_id,
                        doc_no=str(voucher_no or old_vno),
                        doc_date=date_check["date"],
                        action="EDIT",
                        amount=float(net_amount or 0.0),
                        old_amount=old_net_amount,
                        reason=reason,
                        actor=actor,
                        cur=cur,
                    )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def get_invoice_items(invoice_id: int) -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT pii.*, i.item_name
                FROM purchase_invoice_items pii
                LEFT JOIN items i ON i.id = pii.item_id
                WHERE pii.purchase_invoice_id = ?
                ORDER BY pii.id
                """,
                (invoice_id,),
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def delete_invoice(
        invoice_id: int,
        *,
        actor: dict | None = None,
        reason: str = "",
    ) -> None:
        """Delete one purchase atomically after reversing its stored effects.

        The purchase lines are authoritative for the quantity to reverse.
        Stock batches are never globally cleaned up here because historical
        sales/return rows may still reference a zero-stock batch.
        """
        if actor is not None:
            _require_delete_permission(actor)
        elif auth.session.user is not None:
            auth.session.require(auth.PERM_DELETE_TRANSACTIONS)
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            invoice = cur.execute(
                "SELECT id, voucher_no, voucher_date, net_amount FROM purchase_invoices WHERE id = ?",
                (invoice_id,),
            ).fetchone()
            if invoice is None:
                raise PostingError(f"Purchase invoice {invoice_id} was not found or is already deleted.")

            if invoice["voucher_date"]:
                from database.date_lock import validate_transaction_date
                validate_transaction_date(
                    invoice["voucher_date"],
                    module="PURCHASE",
                    action="DELETE",
                    actor=actor,
                    cur=cur,
                )
            from database.gst_period_lock import assert_period_not_filed
            assert_period_not_filed(invoice["voucher_date"], action="delete", cur=cur)

            # Reverse the accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_PURCHASE_INVOICE, invoice_id, cur=cur)

            # Reverse debit note settlements linked to this invoice
            from database.debit_note_dao import DebitNoteDAO
            DebitNoteDAO.reverse_settlements_for_invoice(invoice_id, cur=cur)

            # Reverse stock & net_rate contribution (pay/free are packs; stock is loose units).
            cur.execute(
                """
                SELECT item_id, batch_no, pay_qty, free_qty, pack_size,
                       net_rate, purchase_rate
                FROM purchase_invoice_items
                WHERE purchase_invoice_id = ?
                """,
                (invoice_id,),
            )
            for old in cur.fetchall():
                qty_to_sub = (old["pay_qty"] + old["free_qty"]) * pack_factor(
                    old["pack_size"])
                batch = cur.execute(
                    """
                    SELECT id, stock_qty, net_rate, purchase_rate, pack_size
                    FROM stock_batches
                    WHERE item_id = ? AND batch_no = ?
                    """,
                    (old["item_id"], old["batch_no"]),
                ).fetchone()
                if batch is None:
                    raise PostingError(
                        f"Cannot reverse purchase {invoice_id}: stock batch "
                        f"{old['batch_no']} is missing."
                    )
                if batch["stock_qty"] < qty_to_sub:
                    raise PostingError(
                        f"Cannot reverse purchase {invoice_id}: batch "
                        f"{old['batch_no']} has insufficient stock for exact reversal."
                    )
                old_line_net = float(old["net_rate"] or 0.0)
                if old_line_net <= 0.0:
                    old_line_net = float(old["purchase_rate"] or 0.0)
                cur_batch_net = float(batch["net_rate"] or 0.0)
                if cur_batch_net <= 0.0:
                    cur_batch_net = float(batch["purchase_rate"] or 0.0)
                rem_qty, rem_net_rate = _unblend_batch_net_rate(
                    current_stock_qty=batch["stock_qty"],
                    current_net_rate=cur_batch_net,
                    batch_pack_size=batch["pack_size"],
                    removed_qty=qty_to_sub,
                    removed_net_rate=old_line_net,
                    removed_pack_size=old["pack_size"],
                )
                if rem_qty > 0.0 and old_line_net > 0.0:
                    cur.execute(
                        """
                        UPDATE stock_batches
                        SET stock_qty = ?, net_rate = ?
                        WHERE id = ?
                        """,
                        (rem_qty, rem_net_rate, batch["id"]),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE stock_batches
                        SET stock_qty = ?
                        WHERE id = ?
                        """,
                        (rem_qty, batch["id"]),
                    )

            # Delete items (CASCADE should handle, but explicit is safer)
            cur.execute(
                "DELETE FROM purchase_invoice_items WHERE purchase_invoice_id = ?",
                (invoice_id,),
            )
            # Delete invoice
            deleted = cur.execute("DELETE FROM purchase_invoices WHERE id = ?", (invoice_id,))
            if deleted.rowcount != 1:
                raise PostingError(f"Purchase invoice {invoice_id} could not be deleted.")

            from database.audit_log_dao import AuditLogDAO
            AuditLogDAO.record(
                module="PURCHASE",
                doc_id=invoice_id,
                doc_no=str(invoice["voucher_no"] or ""),
                action="DELETE",
                old_amount=float(invoice["net_amount"] or 0.0),
                new_amount=0.0,
                reason=reason,
                actor=actor,
                cur=cur,
            )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    # ------------------------------------------------------------------
    # Stock / Batch helpers
    # ------------------------------------------------------------------

    @staticmethod
    def get_stock_batches_for_item(item_id: int) -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT * FROM stock_batches
                WHERE item_id = ? AND stock_qty > 0
                ORDER BY batch_no
                """,
                (item_id,),
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def get_all_stock_batches() -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT sb.*, i.item_name
                FROM stock_batches sb
                LEFT JOIN items i ON i.id = sb.item_id
                WHERE sb.stock_qty > 0
                ORDER BY i.item_name, sb.batch_no
                """
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def get_saved_batches_for_item(item_id: int, supplier_id: int | None = None) -> list[dict]:
        """Return distinct saved batches for an item from purchase items and stock batches.

        Includes batch_no, expiry, rate, purchase_rate, mrp, pack_size, gst_percent,
        and current available balance (stock_qty) from stock_batches.
        If supplier_id is provided, batches previously purchased from that supplier
        are prioritized first and marked with is_supplier_batch=True.
        """
        conn = get_connection()
        try:
            batches: dict[str, dict] = {}
            # 1. Purchase invoice items (gives exact purchase rate, mrp, expiry, supplier info)
            query = """
                SELECT 
                    pii.id AS pii_id,
                    pii.batch_no,
                    pii.expiry,
                    pii.rate,
                    pii.mrp,
                    pii.pack_size,
                    pii.gst_percent,
                    pi.supplier_id,
                    COALESCE(s.supplier_name, '') AS supplier_name
                FROM purchase_invoice_items pii
                JOIN purchase_invoices pi ON pi.id = pii.purchase_invoice_id
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                WHERE pii.item_id = ? AND pii.batch_no IS NOT NULL AND TRIM(pii.batch_no) != ''
                ORDER BY (CASE WHEN ? IS NOT NULL AND pi.supplier_id = ? THEN 0 ELSE 1 END), pii.id DESC
            """
            cur = conn.execute(query, (item_id, supplier_id, supplier_id))
            for r in cur.fetchall():
                b = dict(r)
                bno = (b.get("batch_no") or "").strip()
                if not bno:
                    continue
                key = bno.upper()
                is_sup = bool(supplier_id is not None and b.get("supplier_id") == supplier_id)
                if key not in batches:
                    batches[key] = {
                        "batch_no": bno,
                        "expiry": (b.get("expiry") or "").strip(),
                        "rate": float(b.get("rate") or 0.0),
                        "purchase_rate": float(b.get("rate") or 0.0),
                        "mrp": float(b.get("mrp") or 0.0),
                        "pack_size": str(b.get("pack_size") or ""),
                        "gst_percent": float(b.get("gst_percent") or 0.0) if b.get("gst_percent") is not None else None,
                        "stock_qty": 0.0,
                        "available": 0.0,
                        "balance": 0.0,
                        "supplier_id": b.get("supplier_id"),
                        "supplier_name": b.get("supplier_name", ""),
                        "is_supplier_batch": is_sup,
                    }
                else:
                    if is_sup and not batches[key].get("is_supplier_batch"):
                        batches[key]["is_supplier_batch"] = True
                        if b.get("supplier_id"):
                            batches[key]["supplier_id"] = b.get("supplier_id")
                            batches[key]["supplier_name"] = b.get("supplier_name", "")
                    if not batches[key]["expiry"] and b.get("expiry"):
                        batches[key]["expiry"] = str(b.get("expiry")).strip()
                    if batches[key]["rate"] <= 0 and float(b.get("rate") or 0.0) > 0:
                        batches[key]["rate"] = float(b.get("rate") or 0.0)
                        batches[key]["purchase_rate"] = float(b.get("rate") or 0.0)
                    if batches[key]["mrp"] <= 0 and float(b.get("mrp") or 0.0) > 0:
                        batches[key]["mrp"] = float(b.get("mrp") or 0.0)
                    if not batches[key]["pack_size"] and b.get("pack_size"):
                        batches[key]["pack_size"] = str(b.get("pack_size") or "")
                    if batches[key].get("gst_percent") is None and b.get("gst_percent") is not None:
                        batches[key]["gst_percent"] = float(b.get("gst_percent") or 0.0)

            # 2. Stock batches (for batches that may not be in purchase_invoice_items, and to get real stock_qty)
            cur = conn.execute(
                """
                SELECT id, batch_no, expiry, purchase_rate AS rate, mrp, pack_size, stock_qty
                FROM stock_batches
                WHERE item_id = ? AND batch_no IS NOT NULL AND TRIM(batch_no) != ''
                ORDER BY id DESC
                """,
                (item_id,),
            )
            for r in cur.fetchall():
                b = dict(r)
                bno = (b.get("batch_no") or "").strip()
                if not bno:
                    continue
                key = bno.upper()
                sq = float(b.get("stock_qty") or 0.0)
                if key not in batches:
                    batches[key] = {
                        "id": b.get("id"),
                        "batch_id": b.get("id"),
                        "batch_no": bno,
                        "expiry": (b.get("expiry") or "").strip(),
                        "rate": float(b.get("rate") or 0.0),
                        "purchase_rate": float(b.get("rate") or 0.0),
                        "mrp": float(b.get("mrp") or 0.0),
                        "pack_size": str(b.get("pack_size") or ""),
                        "gst_percent": None,
                        "stock_qty": sq,
                        "available": sq,
                        "balance": sq,
                        "supplier_id": None,
                        "supplier_name": "",
                        "is_supplier_batch": False,
                    }
                else:
                    if not batches[key].get("id") and b.get("id"):
                        batches[key]["id"] = b.get("id")
                        batches[key]["batch_id"] = b.get("id")
                    batches[key]["stock_qty"] = sq
                    batches[key]["available"] = sq
                    batches[key]["balance"] = sq
                    if not batches[key]["expiry"] and b.get("expiry"):
                        batches[key]["expiry"] = str(b.get("expiry")).strip()
                    if batches[key]["rate"] <= 0 and float(b.get("rate") or 0.0) > 0:
                        batches[key]["rate"] = float(b.get("rate") or 0.0)
                        batches[key]["purchase_rate"] = float(b.get("rate") or 0.0)
                    if batches[key]["mrp"] <= 0 and float(b.get("mrp") or 0.0) > 0:
                        batches[key]["mrp"] = float(b.get("mrp") or 0.0)
                    if not batches[key]["pack_size"] and b.get("pack_size"):
                        batches[key]["pack_size"] = str(b.get("pack_size") or "")

            batch_list = list(batches.values())
            if supplier_id is not None:
                batch_list.sort(key=lambda x: (0 if x.get("is_supplier_batch") else 1, -(x.get("id") or 0)))
            else:
                batch_list.sort(key=lambda x: -(x.get("id") or 0))

            return batch_list
        finally:
            conn.close()

    @staticmethod
    def get_item_purchase_history(item_id: int) -> list[dict]:
        """Return purchase transactions for an item ordered by date descending."""
        conn = get_connection()
        try:
            query = """
                SELECT 
                    pi.id AS invoice_id,
                    pi.voucher_no,
                    pi.invoice_no,
                    pi.voucher_date,
                    pi.invoice_date,
                    pi.purchase_type,
                    pii.batch_no,
                    pii.expiry,
                    pii.pay_qty,
                    pii.free_qty,
                    pii.mrp,
                    pii.rate,
                    pii.discount,
                    COALESCE(s.supplier_name, '') AS supplier_name
                FROM purchase_invoice_items pii
                JOIN purchase_invoices pi ON pi.id = pii.purchase_invoice_id
                LEFT JOIN suppliers s ON s.id = pi.supplier_id
                WHERE pii.item_id = ?
                ORDER BY COALESCE(NULLIF(pi.invoice_date, ''), pi.voucher_date) DESC, pi.id DESC, pii.batch_no ASC
            """
            cur = conn.execute(query, (item_id,))
            rows = [dict(r) for r in cur.fetchall()]
            if not rows:
                fallback_cur = conn.execute(
                    """
                    SELECT 
                        sb.id AS invoice_id,
                        '' AS voucher_no,
                        '' AS invoice_no,
                        '' AS voucher_date,
                        '' AS invoice_date,
                        'Opening/Stock' AS purchase_type,
                        sb.batch_no,
                        sb.expiry,
                        sb.stock_qty AS pay_qty,
                        0.0 AS free_qty,
                        sb.mrp,
                        sb.purchase_rate AS rate,
                        0.0 AS discount,
                        '' AS supplier_name
                    FROM stock_batches sb
                    WHERE sb.item_id = ?
                    ORDER BY sb.id DESC
                    """,
                    (item_id,),
                )
                rows = [dict(r) for r in fallback_cur.fetchall()]
            return rows
        finally:
            conn.close()

