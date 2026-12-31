from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, List

from database.connection import get_connection
from database.accounting_posting import (
    SOURCE_CREDIT_NOTE,
    posting_engine,
)
from database.expiry_report_dao import parse_expiry
from database.sales_dao import (
    SalesDAO,
    _resolve_item_gst_percent,
    _resolve_sale_inter_state,
)
from database.settings_dao import SettingsDAO
from database.tax_structures import compute_gst_split

DEFAULT_NEAR_EXPIRY_QUARANTINE_DAYS = 30
SETTING_NEAR_EXPIRY_QUARANTINE_DAYS = "near_expiry_quarantine_days"
REFUND_BASIS_BILL_RATE = "BILL_RATE"
REFUND_BASIS_NET_RATE = "NET_RATE"
VALID_EXCHANGE_DIFF_MODES = ("Cash", "UPI", "Card", "Credit")
_EXCHANGE_MODE_MAP = {m.lower(): m for m in VALID_EXCHANGE_DIFF_MODES}
_RETURN_RULE_HEADER_KEYS = (
    "original_bill_id",
    "original_bill_no",
    "no_bill_reason",
    "is_no_bill_return",
    "enforce_no_bill_rules",
)
_UNSELLABLE_REASONS = ("Breakage/Damage", "Expiry Return", "Quarantine")
_UNSELLABLE_KEYWORDS = ("damage", "breakage", "defect", "expired", "waste", "quarantine")


def _r2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def normalize_price_factor(value: object, fallback_mode: str = "MRP") -> tuple[str, float]:
    """Normalize a Credit Note line price factor to ``(mode, numeric_flag)``.

    Mapping:
      - ``'RATE'`` / ``0`` / ``0.0`` -> ``('RATE', 0.0)``
      - ``'MRP'``  / ``1`` / ``1.0`` / blank -> ``('MRP', 1.0)``
      - Any other positive number (legacy callers) -> ``(fallback_mode, float(value))``
    """
    if value is None or str(value).strip() == "":
        mode = "RATE" if str(fallback_mode).strip().upper() == "RATE" else "MRP"
        return mode, (0.0 if mode == "RATE" else 1.0)
    raw = str(value).strip().upper()
    if raw == "RATE":
        return "RATE", 0.0
    if raw == "MRP":
        return "MRP", 1.0
    if raw == "NET_RATE":
        return "NET_RATE", 0.0
    try:
        num = float(raw)
    except (TypeError, ValueError):
        mode = "RATE" if str(fallback_mode).strip().upper() == "RATE" else "MRP"
        return mode, (0.0 if mode == "RATE" else 1.0)
    if abs(num) < 1e-9:
        return "RATE", 0.0
    if abs(num - 1.0) < 1e-9:
        return "MRP", 1.0
    return (fallback_mode if fallback_mode in ("RATE", "MRP") else "MRP"), num


def get_near_expiry_quarantine_days() -> int:
    """Return configured near-expiry quarantine threshold in days (default 30)."""
    try:
        raw = SettingsDAO.get(
            SETTING_NEAR_EXPIRY_QUARANTINE_DAYS,
            str(DEFAULT_NEAR_EXPIRY_QUARANTINE_DAYS),
        )
        val = int(str(raw).strip())
        return max(0, val)
    except (TypeError, ValueError):
        return DEFAULT_NEAR_EXPIRY_QUARANTINE_DAYS


def parse_return_date(value: object) -> Optional[date]:
    """Parse an ISO / DD-MM-YYYY / DD/MM/YYYY return date, falling back to today."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_return_expiry(expiry: object) -> Optional[date]:
    """Reuse ``expiry_report_dao.parse_expiry`` and also handle DD-MM-YYYY / DD/MM/YYYY."""
    parsed = parse_expiry(expiry)
    if parsed is not None:
        return parsed
    text = str(expiry or "").strip()
    if not text:
        return None
    for fmt in ("%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def classify_return_expiry(
    expiry: object,
    *,
    return_date: date | datetime | str | None = None,
    near_expiry_days: int | None = None,
) -> tuple[bool, str]:
    """Return ``(should_quarantine, reason)`` for a returned item expiry.

    Reuses ``expiry_report_dao.parse_expiry`` semantics:
      - ``expiry_date < ref_date`` => ``(True, 'EXPIRED')``
      - ``ref_date <= expiry_date <= ref_date + threshold`` => ``(True, 'NEAR_EXPIRY')``
      - otherwise / blank / unparseable => ``(False, '')``
    """
    exp_date = parse_return_expiry(expiry)
    if exp_date is None:
        return False, ""
    ref_date = parse_return_date(return_date) or date.today()
    threshold = (
        get_near_expiry_quarantine_days()
        if near_expiry_days is None
        else max(0, int(near_expiry_days))
    )
    if exp_date < ref_date:
        return True, "EXPIRED"
    if threshold > 0 and exp_date <= ref_date + timedelta(days=threshold):
        return True, "NEAR_EXPIRY"
    return False, ""


def _is_unsellable_reason(reason: object) -> bool:
    raw = str(reason or "").strip()
    if not raw:
        return False
    if raw in _UNSELLABLE_REASONS:
        return True
    low = raw.lower()
    return any(w in low for w in _UNSELLABLE_KEYWORDS)


def normalize_exchange_diff_mode(mode: object, *, required: bool = False) -> str:
    """Validate and normalize exchange price difference mode (Cash/UPI/Card/Credit)."""
    raw = str(mode or "").strip()
    if not raw:
        if required:
            raise ValueError(
                "Exchange difference mode is required (Cash, UPI, Card, or Credit)."
            )
        return ""
    canonical = _EXCHANGE_MODE_MAP.get(raw.lower())
    if canonical is None:
        raise ValueError(
            f"Invalid exchange difference mode {raw!r}. "
            f"Expected one of: {', '.join(VALID_EXCHANGE_DIFF_MODES)}."
        )
    return canonical


def compute_exchange_difference(
    exchange_sale_amount: float, return_total_amount: float
) -> float:
    """Return ``exchange_sale_amount - return_total_amount`` rounded to 2 decimals.

    Positive => customer pays extra; negative => shop refunds balance; 0 => even.
    """
    return round(
        float(exchange_sale_amount or 0.0) - float(return_total_amount or 0.0), 2
    )


def _resolve_item_pack_net_rate(
    cur: sqlite3.Cursor,
    item_id: int | None,
    stock_batch_id: int | None,
) -> float:
    """Resolve per-pack NetRate for a no-bill return (never falls back to MRP).

    Priority: ``stock_batches.net_rate`` -> ``stock_batches.purchase_rate``
    -> ``items.rate`` -> ``0.0``.
    """
    if stock_batch_id:
        b = cur.execute(
            "SELECT net_rate, purchase_rate FROM stock_batches WHERE id = ?",
            (stock_batch_id,),
        ).fetchone()
        if b is not None:
            nr = float(b["net_rate"] or 0.0)
            if nr > 0:
                return nr
            pr = float(b["purchase_rate"] or 0.0)
            if pr > 0:
                return pr
    if item_id:
        it = cur.execute(
            "SELECT rate FROM items WHERE id = ?",
            (item_id,),
        ).fetchone()
        if it is not None:
            ir = float(it["rate"] or 0.0)
            if ir > 0:
                return ir
    return 0.0


def _validate_credit_note_bill_cap(
    cur: sqlite3.Cursor,
    original_bill_id: int | None,
    new_amount: float,
    *,
    exclude_cn_id: int | None = None,
) -> None:
    """Block credit notes linked to an original bill from exceeding its net_amount."""
    if not original_bill_id:
        return
    bill_row = cur.execute(
        "SELECT bill_no, net_amount FROM sales_invoices WHERE id = ?",
        (int(original_bill_id),),
    ).fetchone()
    if bill_row is None:
        return
    bill_no = str(bill_row["bill_no"] or "").strip() or f"ID {original_bill_id}"
    orig_net = round(float(bill_row["net_amount"] or 0.0), 2)
    if exclude_cn_id is not None:
        sum_row = cur.execute(
            "SELECT COALESCE(SUM(total_amount), 0.0) AS returned "
            "FROM credit_notes WHERE original_bill_id = ? AND id != ?",
            (int(original_bill_id), int(exclude_cn_id)),
        ).fetchone()
    else:
        sum_row = cur.execute(
            "SELECT COALESCE(SUM(total_amount), 0.0) AS returned "
            "FROM credit_notes WHERE original_bill_id = ?",
            (int(original_bill_id),),
        ).fetchone()
    already = round(float(sum_row["returned"] or 0.0), 2) if sum_row else 0.0
    remaining = round(max(0.0, orig_net - already), 2)
    new_amt = round(float(new_amount or 0.0), 2)
    if round(already + new_amt, 2) > round(orig_net + 0.009, 2):
        raise ValueError(
            f"Credit note amount (₹{new_amt:,.2f}) exceeds remaining returnable "
            f"amount for bill {bill_no}. Bill Amount: ₹{orig_net:,.2f}, "
            f"Already Returned: ₹{already:,.2f}, Remaining Allowed: ₹{remaining:,.2f}."
        )


def _resolve_return_rule_metadata(
    cur: sqlite3.Cursor,
    header: dict,
    *,
    actor: dict | None = None,
    existing_cn: sqlite3.Row | None = None,
) -> dict:
    """Validate original-bill / no-bill return rules and exchange fields."""
    from database import auth

    has_explicit_keys = any(k in header for k in _RETURN_RULE_HEADER_KEYS)
    effective_user = actor if actor is not None else getattr(auth.session, "user", None)
    is_signed_in_non_admin = (
        effective_user is not None
        and (
            not isinstance(effective_user, dict)
            or not effective_user.get("is_active")
            or effective_user.get("role") != auth.ROLE_ADMIN
        )
    )

    if "original_bill_id" in header:
        raw_bid = header.get("original_bill_id")
        original_bill_id = int(raw_bid) if raw_bid not in (None, "", 0, "0") else None
    elif existing_cn is not None:
        original_bill_id = existing_cn["original_bill_id"]
    else:
        original_bill_id = None

    if "original_bill_no" in header:
        original_bill_no = str(header.get("original_bill_no") or "").strip()
    elif existing_cn is not None:
        original_bill_no = str(existing_cn["original_bill_no"] or "").strip()
    else:
        original_bill_no = ""

    # If bill id given without bill no (or vice versa), resolve from sales_invoices when found
    if original_bill_id and not original_bill_no:
        srow = cur.execute(
            "SELECT bill_no FROM sales_invoices WHERE id = ?",
            (original_bill_id,),
        ).fetchone()
        if srow:
            original_bill_no = str(srow["bill_no"] or "").strip()
    elif original_bill_no and not original_bill_id:
        srow = cur.execute(
            "SELECT id FROM sales_invoices WHERE bill_no = ? LIMIT 1",
            (original_bill_no,),
        ).fetchone()
        if srow:
            original_bill_id = int(srow["id"])

    if "no_bill_reason" in header:
        no_bill_reason = str(header.get("no_bill_reason") or "").strip()
    elif existing_cn is not None:
        no_bill_reason = str(existing_cn["no_bill_reason"] or "").strip()
    else:
        no_bill_reason = ""

    has_original_bill = bool(original_bill_id) or bool(original_bill_no)
    explicit_no_bill_flag = bool(header.get("is_no_bill_return"))
    existing_was_no_bill = bool(
        existing_cn is not None and existing_cn["is_no_bill_return"]
    )

    enforce_no_bill = (not has_original_bill) and (
        explicit_no_bill_flag
        or has_explicit_keys
        or existing_was_no_bill
        or is_signed_in_non_admin
    )

    if has_original_bill:
        is_no_bill_return = 0
        no_bill_reason = ""
    elif enforce_no_bill:
        if is_signed_in_non_admin:
            raise auth.PermissionDenied(
                "ADMIN permission is required to process a return without an original bill."
            )
        if not no_bill_reason:
            raise ValueError(
                "A mandatory non-empty reason is required for returns without an original bill."
            )
        is_no_bill_return = 1
    else:
        is_no_bill_return = 0

    # Exchange metadata
    raw_ex_id = header.get("exchange_sale_id") if "exchange_sale_id" in header else (
        existing_cn["exchange_sale_id"] if existing_cn is not None else None
    )
    exchange_sale_id = int(raw_ex_id) if raw_ex_id not in (None, "", 0, "0") else None

    if "exchange_sale_amount" in header and header.get("exchange_sale_amount") is not None:
        exchange_sale_amount = round(float(header.get("exchange_sale_amount") or 0.0), 2)
    elif exchange_sale_id and existing_cn is None:
        srow = cur.execute(
            "SELECT net_amount FROM sales_invoices WHERE id = ?",
            (exchange_sale_id,),
        ).fetchone()
        exchange_sale_amount = round(float(srow["net_amount"] or 0.0), 2) if srow else 0.0
    elif existing_cn is not None and "exchange_sale_amount" not in header:
        exchange_sale_amount = round(float(existing_cn["exchange_sale_amount"] or 0.0), 2)
    else:
        exchange_sale_amount = 0.0

    if exchange_sale_amount < 0:
        raise ValueError("Exchange sale amount cannot be negative.")

    if exchange_sale_id and exchange_sale_amount <= 0:
        srow = cur.execute(
            "SELECT net_amount FROM sales_invoices WHERE id = ?",
            (exchange_sale_id,),
        ).fetchone()
        if srow:
            exchange_sale_amount = round(float(srow["net_amount"] or 0.0), 2)

    raw_ex_mode = header.get("exchange_diff_mode") if "exchange_diff_mode" in header else (
        existing_cn["exchange_diff_mode"] if existing_cn is not None else ""
    )
    has_exchange = bool(exchange_sale_id) or exchange_sale_amount > 0
    exchange_diff_mode = normalize_exchange_diff_mode(
        raw_ex_mode, required=False
    )

    return {
        "original_bill_id": original_bill_id,
        "original_bill_no": original_bill_no,
        "no_bill_reason": no_bill_reason,
        "is_no_bill_return": is_no_bill_return,
        "enforce_no_bill": enforce_no_bill,
        "exchange_sale_id": exchange_sale_id,
        "exchange_sale_amount": exchange_sale_amount,
        "exchange_diff_mode": exchange_diff_mode,
        "has_exchange": has_exchange,
    }


def _apply_no_bill_net_rate_pricing(
    cur: sqlite3.Cursor,
    items: list[dict],
    *,
    discount_pct: float,
    less_amount: float,
) -> tuple[list[dict], float, float]:
    """Re-price all return lines on ``NET_RATE`` basis (never MRP) for no-bill returns."""
    from database.purchase_dao import pack_factor

    repriced: list[dict] = []
    subtotal = 0.0
    for itm in items:
        item_copy = dict(itm)
        ret_qty = float(item_copy.get("return_qty", 0.0) or 0.0)
        if ret_qty < 0:
            raise ValueError("Return quantity cannot be negative")
        pack_net_rate = _resolve_item_pack_net_rate(
            cur,
            item_copy.get("item_id"),
            item_copy.get("stock_batch_id"),
        )
        pf = pack_factor(item_copy.get("pack_size") or "1")
        is_pack_qty = bool(item_copy.get("is_pack_qty"))
        unit_rate = pack_net_rate if is_pack_qty else (pack_net_rate / pf if pf else pack_net_rate)
        gross = round(ret_qty * unit_rate, 2)
        line_less = round(max(0.0, float(item_copy.get("less_amount") or 0.0)), 2)
        if line_less > gross:
            line_less = gross
        line_amt = max(0.0, round(gross - line_less, 2))
        item_copy["rate"] = round(pack_net_rate, 2)
        item_copy["less_amount"] = line_less
        item_copy["amount"] = line_amt
        item_copy["refund_basis"] = REFUND_BASIS_NET_RATE
        # Clear any pre-supplied GST split so it recomputes from the NetRate amount
        for k in ("taxable_amount", "cgst_amount", "sgst_amount", "igst_amount"):
            item_copy.pop(k, None)
        subtotal = round(subtotal + line_amt, 2)
        repriced.append(item_copy)

    if discount_pct > 0:
        hdr_less = round(subtotal * (min(100.0, max(0.0, discount_pct)) / 100.0), 2)
    else:
        hdr_less = min(max(0.0, round(float(less_amount or 0.0), 2)), subtotal)
    new_total = max(0.0, round(subtotal - hdr_less, 2))
    return repriced, new_total, hdr_less


def _reconcile_batch_quarantine_flag(
    cur: sqlite3.Cursor, stock_batch_id: int, ref_date: date | None = None
) -> None:
    """Clear batch quarantine flag only when quarantine_qty hits 0 and no active reason remains."""
    row = cur.execute(
        "SELECT expiry, COALESCE(quarantine_qty, 0.0) AS quarantine_qty "
        "FROM stock_batches WHERE id = ?",
        (stock_batch_id,),
    ).fetchone()
    if row is None:
        return
    if float(row["quarantine_qty"] or 0.0) > 0.0001:
        return
    other = cur.execute(
        "SELECT 1 FROM credit_note_items "
        "WHERE stock_batch_id = ? AND COALESCE(is_quarantined, 0) = 1 LIMIT 1",
        (stock_batch_id,),
    ).fetchone()
    if other is not None:
        return
    exp_q, _ = classify_return_expiry(row["expiry"] or "", return_date=ref_date)
    if not exp_q:
        cur.execute(
            "UPDATE stock_batches SET is_quarantined = 0, quarantine_qty = 0.0, "
            "quarantine_reason = '' WHERE id = ?",
            (stock_batch_id,),
        )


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
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status,
                       c.original_bill_id,
                       COALESCE(c.original_bill_no, '') AS original_bill_no,
                       COALESCE(c.no_bill_reason, '') AS no_bill_reason,
                       COALESCE(c.is_no_bill_return, 0) AS is_no_bill_return,
                       c.exchange_sale_id,
                       COALESCE(c.exchange_sale_amount, 0.0) AS exchange_sale_amount,
                       COALESCE(c.exchange_diff_amount, 0.0) AS exchange_diff_amount,
                       COALESCE(c.exchange_diff_mode, '') AS exchange_diff_mode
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
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status,
                       c.original_bill_id,
                       COALESCE(c.original_bill_no, '') AS original_bill_no,
                       COALESCE(c.no_bill_reason, '') AS no_bill_reason,
                       COALESCE(c.is_no_bill_return, 0) AS is_no_bill_return,
                       c.exchange_sale_id,
                       COALESCE(c.exchange_sale_amount, 0.0) AS exchange_sale_amount,
                       COALESCE(c.exchange_diff_amount, 0.0) AS exchange_diff_amount,
                       COALESCE(c.exchange_diff_mode, '') AS exchange_diff_mode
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
                       COALESCE(NULLIF(ci.price_factor_mode, ''),
                                CASE WHEN COALESCE(ci.price_factor, 1.0) = 0.0 THEN 'RATE' ELSE 'MRP' END
                       ) AS price_factor_mode,
                       COALESCE(ci.is_quarantined, 0) AS is_quarantined,
                       COALESCE(ci.refund_basis, '') AS refund_basis,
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
                       COALESCE(c.settlement_status, 'UNSETTLED') AS settlement_status,
                       c.original_bill_id,
                       COALESCE(c.original_bill_no, '') AS original_bill_no,
                       COALESCE(c.no_bill_reason, '') AS no_bill_reason,
                       COALESCE(c.is_no_bill_return, 0) AS is_no_bill_return,
                       c.exchange_sale_id,
                       COALESCE(c.exchange_sale_amount, 0.0) AS exchange_sale_amount,
                       COALESCE(c.exchange_diff_amount, 0.0) AS exchange_diff_amount,
                       COALESCE(c.exchange_diff_mode, '') AS exchange_diff_mode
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
                       sb.stock_qty,
                       COALESCE(sb.is_quarantined, 0) AS is_quarantined,
                       COALESCE(sb.quarantine_qty, 0.0) AS quarantine_qty,
                       COALESCE(sb.quarantine_reason, '') AS quarantine_reason
                FROM stock_batches sb
                WHERE sb.item_id = ?
                ORDER BY sb.expiry ASC, sb.id ASC
                """,
                (item_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
            for b in rows:
                b["is_expired"] = SalesDAO.is_expired(b.get("expiry") or "")
                exp_q, exp_reason = classify_return_expiry(b.get("expiry") or "")
                b["is_near_expiry"] = exp_reason == "NEAR_EXPIRY"
                b["quarantine_check_reason"] = exp_reason if exp_q else ""
            return rows
        finally:
            conn.close()

    @staticmethod
    def get_quarantined_batches() -> list[dict]:
        """Return stock batches currently holding quarantined quantity or flagged quarantined."""
        conn = get_connection()
        try:
            rows = conn.execute(
                """
                SELECT sb.id, sb.item_id, i.item_name, sb.batch_no, sb.expiry,
                       sb.pack_size, sb.mrp, sb.purchase_rate, sb.net_rate,
                       sb.stock_qty,
                       COALESCE(sb.is_quarantined, 0) AS is_quarantined,
                       COALESCE(sb.quarantine_qty, 0.0) AS quarantine_qty,
                       COALESCE(sb.quarantine_reason, '') AS quarantine_reason
                FROM stock_batches sb
                LEFT JOIN items i ON i.id = sb.item_id
                WHERE COALESCE(sb.is_quarantined, 0) = 1
                   OR COALESCE(sb.quarantine_qty, 0.0) > 0
                ORDER BY sb.expiry ASC, sb.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # Expose module-level helpers as staticmethods for convenient caller discovery
    get_near_expiry_quarantine_days = staticmethod(get_near_expiry_quarantine_days)
    classify_return_expiry = staticmethod(classify_return_expiry)
    compute_exchange_difference = staticmethod(compute_exchange_difference)
    normalize_exchange_diff_mode = staticmethod(normalize_exchange_diff_mode)

    # ── write (single transaction) ─────────────────────────────────────
    @staticmethod
    def insert_credit_note(
        header: dict,
        items: list[dict],
        *,
        actor: dict | None = None,
    ) -> int:
        from database import financial_year

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            rr = _resolve_return_rule_metadata(cur, header, actor=actor)

            if "add_to_ledger" in header:
                add_to_ledger = bool(header["add_to_ledger"])
            elif "added_to_ledger" in header:
                add_to_ledger = header["added_to_ledger"] in ("Y", True, 1)
            else:
                add_to_ledger = float(header.get("ledger_amount", 0.0)) > 0

            added_to_ledger = "Y" if add_to_ledger else "N"
            discount_pct = float(header.get("discount_pct", 0.0))
            less_amount = round(float(header.get("less_amount", 0.0)), 2)

            effective_items = items
            gst_header = header
            if rr["is_no_bill_return"]:
                effective_items, total_amount, less_amount = _apply_no_bill_net_rate_pricing(
                    cur,
                    items,
                    discount_pct=discount_pct,
                    less_amount=less_amount,
                )
                # Clear explicit header GST overrides so GST recomputes from NetRate total
                gst_header = {
                    k: v for k, v in header.items()
                    if k not in ("taxable_amount", "cgst_amount", "sgst_amount", "igst_amount", "total_gst_amount")
                }
            else:
                total_amount = round(float(header.get("total_amount", 0.0)), 2)

            _validate_credit_note_bill_cap(
                cur,
                rr["original_bill_id"],
                total_amount,
            )

            ledger_amount = total_amount if add_to_ledger else 0.0
            exchange_diff_amount = (
                compute_exchange_difference(rr["exchange_sale_amount"], total_amount)
                if rr["has_exchange"]
                else 0.0
            )
            ref_return_date = (
                parse_return_date(header.get("cn_date") or header.get("voucher_date"))
                or date.today()
            )

            inter_state = _resolve_sale_inter_state(cur, header.get("customer_id"))
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_credit_note_items_and_gst(
                cur,
                effective_items,
                inter_state=inter_state,
                total_amount=total_amount,
                header=gst_header,
            )

            def _do_insert(cand_vno: str) -> int:
                cur.execute(
                    """
                    INSERT INTO credit_notes
                        (voucher_no, voucher_date, voucher_time, cn_date, cn_type,
                         customer_id, total_amount, ledger_amount, remarks, added_to_ledger,
                         discount_pct, less_amount,
                         taxable_amount, cgst_amount, sgst_amount, igst_amount, total_gst_amount,
                         original_bill_id, original_bill_no, no_bill_reason, is_no_bill_return,
                         exchange_sale_id, exchange_sale_amount, exchange_diff_amount, exchange_diff_mode)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        rr["original_bill_id"],
                        rr["original_bill_no"],
                        rr["no_bill_reason"],
                        rr["is_no_bill_return"],
                        rr["exchange_sale_id"],
                        rr["exchange_sale_amount"],
                        exchange_diff_amount,
                        rr["exchange_diff_mode"],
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

            default_basis = (
                REFUND_BASIS_NET_RATE if rr["is_no_bill_return"] else REFUND_BASIS_BILL_RATE
            )

            for item in prepared_items:
                stock_batch_id = item["stock_batch_id"]
                ret_qty = float(item.get("return_qty", 0.0))
                if ret_qty < 0:
                    raise ValueError("Return quantity cannot be negative")

                # Determine quarantine status from expiry (expired or near-expiry <= threshold)
                # or explicit unsellable/damaged return reason.
                item_expiry = item.get("expiry") or ""
                if not item_expiry:
                    brow = cur.execute(
                        "SELECT expiry FROM stock_batches WHERE id = ?",
                        (stock_batch_id,),
                    ).fetchone()
                    if brow:
                        item_expiry = brow["expiry"] or ""

                exp_quarantine, exp_reason = classify_return_expiry(
                    item_expiry,
                    return_date=ref_return_date,
                )
                is_expired_legacy = SalesDAO.is_expired(item_expiry)
                reason = (item.get("return_reason") or "").strip()
                is_damaged = bool(item.get("unsellable")) or _is_unsellable_reason(reason)
                is_quarantined = 1 if (exp_quarantine or is_expired_legacy or is_damaged) else 0
                q_reason = (
                    exp_reason
                    if exp_quarantine
                    else ("EXPIRED" if is_expired_legacy else (reason or "UNSELLABLE"))
                )
                refund_basis = (
                    REFUND_BASIS_NET_RATE
                    if rr["is_no_bill_return"]
                    else (str(item.get("refund_basis") or "").strip() or default_basis)
                )

                pf_input = (
                    item.get("price_factor_mode")
                    if item.get("price_factor_mode") not in (None, "")
                    else item.get("price_factor")
                )
                pf_mode, pf_num = normalize_price_factor(pf_input)
                if "price_factor_num" in item and item.get("price_factor_num") not in (None, ""):
                    try:
                        pf_num = float(item["price_factor_num"])
                    except (TypeError, ValueError):
                        pass

                cur.execute(
                    """
                    INSERT INTO credit_note_items
                        (credit_note_id, item_id, stock_batch_id, batch_no,
                         expiry, pack_size, rate, mrp, return_qty,
                         less_amount, amount, return_reason, price_factor, price_factor_mode,
                         is_quarantined, refund_basis,
                         gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        pf_num,
                        pf_mode,
                        is_quarantined,
                        refund_basis,
                        float(item.get("gst_percent", 0.0)),
                        float(item.get("taxable_amount", 0.0)),
                        float(item.get("cgst_amount", 0.0)),
                        float(item.get("sgst_amount", 0.0)),
                        float(item.get("igst_amount", 0.0)),
                    ),
                )

                if ret_qty > 0:
                    if is_quarantined:
                        # Quarantined expired/near-expiry/damaged stock NEVER enters sellable stock_qty.
                        # For expired/near-expiry batches, flag the batch itself so Counter Sale excludes it.
                        flag_batch = 1 if (exp_quarantine or is_expired_legacy) else 0
                        cur.execute(
                            """
                            UPDATE stock_batches
                            SET quarantine_qty = COALESCE(quarantine_qty, 0.0) + ?,
                                is_quarantined = CASE WHEN ? = 1 THEN 1 ELSE COALESCE(is_quarantined, 0) END,
                                quarantine_reason = ?
                            WHERE id = ?
                            """,
                            (ret_qty, flag_batch, q_reason, stock_batch_id),
                        )
                    else:
                        # Healthy non-expired return RESTORES sellable stock in loose units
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

            if rr["is_no_bill_return"]:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="CREDIT_NOTE",
                    doc_id=cn_id,
                    doc_no=voucher_no,
                    action="NO_BILL_RETURN",
                    old_amount=0.0,
                    new_amount=total_amount,
                    reason=rr["no_bill_reason"],
                    actor=actor,
                    cur=cur,
                )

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
                """
                SELECT id, voucher_no, voucher_date, cn_date, total_amount,
                       original_bill_id, original_bill_no, no_bill_reason,
                       is_no_bill_return, exchange_sale_id,
                       exchange_sale_amount, exchange_diff_amount, exchange_diff_mode
                FROM credit_notes WHERE id = ?
                """,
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

            rr = _resolve_return_rule_metadata(
                cur, header, actor=actor, existing_cn=old_row
            )

            # Validate credit note cap against original bill BEFORE reversing anything
            if rr["original_bill_id"]:
                cand_total = round(float(header.get("total_amount", 0.0)), 2)
                _validate_credit_note_bill_cap(
                    cur,
                    rr["original_bill_id"],
                    cand_total,
                    exclude_cn_id=cn_id,
                )

            # Reverse previous accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_CREDIT_NOTE, cn_id, cur=cur)

            # Reverse old stock / quarantine increases
            old_items = cur.execute(
                """
                SELECT stock_batch_id, return_qty, expiry, return_reason,
                       COALESCE(is_quarantined, 0) AS is_quarantined
                FROM credit_note_items WHERE credit_note_id = ?
                """,
                (cn_id,),
            ).fetchall()
            ref_return_date = (
                parse_return_date(header.get("cn_date") or header.get("voucher_date"))
                or date.today()
            )
            affected_q_batches: set[int] = set()
            for oi in old_items:
                if oi["is_quarantined"]:
                    cur.execute(
                        "UPDATE stock_batches "
                        "SET quarantine_qty = MAX(0.0, COALESCE(quarantine_qty, 0.0) - ?) "
                        "WHERE id = ?",
                        (oi["return_qty"], oi["stock_batch_id"]),
                    )
                    affected_q_batches.add(int(oi["stock_batch_id"]))
                else:
                    is_exp = SalesDAO.is_expired(oi["expiry"] or "")
                    is_dmg = _is_unsellable_reason(oi["return_reason"] or "")
                    if not (is_exp or is_dmg):
                        cur.execute(
                            "UPDATE stock_batches SET stock_qty = stock_qty - ? WHERE id = ?",
                            (oi["return_qty"], oi["stock_batch_id"]),
                        )

            cur.execute(
                "DELETE FROM credit_note_items WHERE credit_note_id = ?",
                (cn_id,),
            )
            for q_bid in affected_q_batches:
                _reconcile_batch_quarantine_flag(cur, q_bid, ref_date=ref_return_date)

            if "add_to_ledger" in header:
                add_to_ledger = bool(header["add_to_ledger"])
            elif "added_to_ledger" in header:
                add_to_ledger = header["added_to_ledger"] in ("Y", True, 1)
            else:
                add_to_ledger = float(header.get("ledger_amount", 0.0)) > 0

            added_to_ledger = "Y" if add_to_ledger else "N"
            discount_pct = float(header.get("discount_pct", 0.0))
            less_amount = round(float(header.get("less_amount", 0.0)), 2)

            effective_items = items
            gst_header = header
            if rr["is_no_bill_return"]:
                effective_items, total_amount, less_amount = _apply_no_bill_net_rate_pricing(
                    cur,
                    items,
                    discount_pct=discount_pct,
                    less_amount=less_amount,
                )
                gst_header = {
                    k: v for k, v in header.items()
                    if k not in ("taxable_amount", "cgst_amount", "sgst_amount", "igst_amount", "total_gst_amount")
                }
            else:
                total_amount = round(float(header.get("total_amount", 0.0)), 2)

            ledger_amount = total_amount if add_to_ledger else 0.0
            exchange_diff_amount = (
                compute_exchange_difference(rr["exchange_sale_amount"], total_amount)
                if rr["has_exchange"]
                else 0.0
            )

            inter_state = _resolve_sale_inter_state(cur, header.get("customer_id"))
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_credit_note_items_and_gst(
                cur,
                effective_items,
                inter_state=inter_state,
                total_amount=total_amount,
                header=gst_header,
            )

            cur.execute(
                """
                UPDATE credit_notes SET
                    voucher_date = ?, voucher_time = ?, cn_date = ?,
                    cn_type = ?, customer_id = ?, total_amount = ?,
                    ledger_amount = ?, remarks = ?, added_to_ledger = ?,
                    discount_pct = ?, less_amount = ?,
                    taxable_amount = ?, cgst_amount = ?, sgst_amount = ?,
                    igst_amount = ?, total_gst_amount = ?,
                    original_bill_id = ?, original_bill_no = ?,
                    no_bill_reason = ?, is_no_bill_return = ?,
                    exchange_sale_id = ?, exchange_sale_amount = ?,
                    exchange_diff_amount = ?, exchange_diff_mode = ?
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
                    rr["original_bill_id"],
                    rr["original_bill_no"],
                    rr["no_bill_reason"],
                    rr["is_no_bill_return"],
                    rr["exchange_sale_id"],
                    rr["exchange_sale_amount"],
                    exchange_diff_amount,
                    rr["exchange_diff_mode"],
                    cn_id,
                ),
            )

            default_basis = (
                REFUND_BASIS_NET_RATE if rr["is_no_bill_return"] else REFUND_BASIS_BILL_RATE
            )

            for item in prepared_items:
                stock_batch_id = item["stock_batch_id"]
                ret_qty = float(item.get("return_qty", 0.0))
                if ret_qty < 0:
                    raise ValueError("Return quantity cannot be negative")

                item_expiry = item.get("expiry") or ""
                if not item_expiry:
                    brow = cur.execute(
                        "SELECT expiry FROM stock_batches WHERE id = ?",
                        (stock_batch_id,),
                    ).fetchone()
                    if brow:
                        item_expiry = brow["expiry"] or ""

                exp_quarantine, exp_reason = classify_return_expiry(
                    item_expiry,
                    return_date=ref_return_date,
                )
                is_expired_legacy = SalesDAO.is_expired(item_expiry)
                reason_txt = (item.get("return_reason") or "").strip()
                is_damaged = bool(item.get("unsellable")) or _is_unsellable_reason(reason_txt)
                is_quarantined = 1 if (exp_quarantine or is_expired_legacy or is_damaged) else 0
                q_reason = (
                    exp_reason
                    if exp_quarantine
                    else ("EXPIRED" if is_expired_legacy else (reason_txt or "UNSELLABLE"))
                )
                refund_basis = (
                    REFUND_BASIS_NET_RATE
                    if rr["is_no_bill_return"]
                    else (str(item.get("refund_basis") or "").strip() or default_basis)
                )

                pf_input = (
                    item.get("price_factor_mode")
                    if item.get("price_factor_mode") not in (None, "")
                    else item.get("price_factor")
                )
                pf_mode, pf_num = normalize_price_factor(pf_input)
                if "price_factor_num" in item and item.get("price_factor_num") not in (None, ""):
                    try:
                        pf_num = float(item["price_factor_num"])
                    except (TypeError, ValueError):
                        pass

                cur.execute(
                    """
                    INSERT INTO credit_note_items
                        (credit_note_id, item_id, stock_batch_id, batch_no,
                         expiry, pack_size, rate, mrp, return_qty,
                         less_amount, amount, return_reason, price_factor, price_factor_mode,
                         is_quarantined, refund_basis,
                         gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        pf_num,
                        pf_mode,
                        is_quarantined,
                        refund_basis,
                        float(item.get("gst_percent", 0.0)),
                        float(item.get("taxable_amount", 0.0)),
                        float(item.get("cgst_amount", 0.0)),
                        float(item.get("sgst_amount", 0.0)),
                        float(item.get("igst_amount", 0.0)),
                    ),
                )

                if ret_qty > 0:
                    if is_quarantined:
                        flag_batch = 1 if (exp_quarantine or is_expired_legacy) else 0
                        cur.execute(
                            """
                            UPDATE stock_batches
                            SET quarantine_qty = COALESCE(quarantine_qty, 0.0) + ?,
                                is_quarantined = CASE WHEN ? = 1 THEN 1 ELSE COALESCE(is_quarantined, 0) END,
                                quarantine_reason = ?
                            WHERE id = ?
                            """,
                            (ret_qty, flag_batch, q_reason, stock_batch_id),
                        )
                    else:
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

            # Reverse stock / quarantine increases
            items = cur.execute(
                """
                SELECT stock_batch_id, return_qty, expiry, return_reason,
                       COALESCE(is_quarantined, 0) AS is_quarantined
                FROM credit_note_items WHERE credit_note_id = ?
                """,
                (cn_id,),
            ).fetchall()
            affected_q_batches: set[int] = set()
            for it in items:
                if it["is_quarantined"]:
                    cur.execute(
                        "UPDATE stock_batches "
                        "SET quarantine_qty = MAX(0.0, COALESCE(quarantine_qty, 0.0) - ?) "
                        "WHERE id = ?",
                        (it["return_qty"], it["stock_batch_id"]),
                    )
                    affected_q_batches.add(int(it["stock_batch_id"]))
                else:
                    is_exp = SalesDAO.is_expired(it["expiry"] or "")
                    reason_txt = (it["return_reason"] or "").strip()
                    is_unsellable = (
                        reason_txt in _UNSELLABLE_REASONS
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
            for q_bid in affected_q_batches:
                _reconcile_batch_quarantine_flag(cur, q_bid)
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
