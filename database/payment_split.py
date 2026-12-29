"""Multi-payment split calculation, validation, and SQL aggregation helpers.

Supports four sales payment legs on ``sales_invoices``:
    - ``cash_amount``
    - ``upi_amount``
    - ``card_amount``
    - ``credit_amount``

Legacy rows stored before this feature have ``NULL`` in all four columns;
all accounting and report paths preserve legacy ``NULL`` behavior unchanged.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any, Mapping


SPLIT_TOLERANCE = 0.01
_ZERO = Decimal("0.00")


class PaymentSplitError(ValueError):
    """Raised when multi-payment split amounts fail validation."""


def round2(value: float | int | str | Decimal | None) -> float:
    """Round a numeric value half-up to 2 decimal places."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise PaymentSplitError("Payment amount must be finite.")
        return float(value.quantize(_ZERO, rounding=ROUND_HALF_UP))
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise PaymentSplitError(f"Invalid payment amount: {value!r}") from exc
    if not math.isfinite(num):
        raise PaymentSplitError("Payment amount must be finite.")
    try:
        dec = Decimal(str(num)).quantize(_ZERO, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise PaymentSplitError(f"Invalid payment amount: {value!r}") from exc
    return float(dec)


def parse_non_negative_amount(
    value: float | int | str | Decimal | None,
    *,
    label: str = "Amount",
    default: float = 0.0,
) -> float:
    """Parse a finite non-negative payment leg rounded to 2 decimal places."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return round2(default)
    amt = round2(value)
    if amt < 0:
        raise PaymentSplitError(f"{label} cannot be negative (got {amt:.2f}).")
    return amt


def is_walkin_customer_name(name: object) -> bool:
    """Return True if *name* is blank or represents WALKIN."""
    if not name:
        return True
    s = str(name).strip().upper()
    if not s:
        return True
    cleaned = s.replace("-", "").replace(" ", "").replace("_", "")
    return cleaned in ("WALKIN", "WALKINCUSTOMER") or s in (
        "WALKIN",
        "WALK-IN",
        "WALK IN",
        "WALKIN CUSTOMER",
    )


def is_named_customer(cur_or_conn: Any, customer_id: int | None) -> bool:
    """Return True when *customer_id* resolves to a non-walk-in Customer."""
    if customer_id is None:
        return False
    row = cur_or_conn.execute(
        "SELECT customer_name FROM customers WHERE id = ?",
        (customer_id,),
    ).fetchone()
    if row is None:
        return False
    name = row["customer_name"] if hasattr(row, "keys") else row[0]
    return not is_walkin_customer_name(name)


def has_recorded_split(row: Mapping[str, Any] | Any) -> bool:
    """Return True if any of the four split columns on *row* is non-NULL."""
    keys = ("cash_amount", "upi_amount", "card_amount", "credit_amount")
    if isinstance(row, Mapping):
        return any(row.get(k) is not None for k in keys)
    row_keys = row.keys() if hasattr(row, "keys") else ()
    return any((k in row_keys and row[k] is not None) for k in keys)


def derive_sale_type(split: Mapping[str, float], *, fallback: str = "Cash") -> str:
    """Return canonical ``sale_type`` string from normalized split amounts."""
    cash = round2(split.get("cash_amount") or 0.0)
    upi = round2(split.get("upi_amount") or 0.0)
    card = round2(split.get("card_amount") or 0.0)
    credit = round2(split.get("credit_amount") or 0.0)

    active = [
        name
        for name, amt in (
            ("Cash", cash),
            ("UPI", upi),
            ("Credit Card", card),
            ("Credit", credit),
        )
        if amt > 0.005
    ]
    if len(active) > 1:
        return "Split"
    if len(active) == 1:
        return active[0]
    fb = str(fallback or "Cash").strip()
    return fb or "Cash"


def default_split_for_mode(
    sale_type: str,
    net_amount: float,
    paid_amount: float | None = None,
) -> dict[str, float]:
    """Compute default single-mode or partial-pay split amounts.

    Rules:
    - When *paid_amount* is ``None``:
        * ``Credit`` -> ``credit_amount = net_amount``
        * ``UPI`` -> ``upi_amount = net_amount``
        * ``Credit Card`` / ``Card`` -> ``card_amount = net_amount``
        * ``Cash`` (default) -> ``cash_amount = net_amount``
    - When *paid_amount* is given:
        * Tender portion is ``min(max(paid_amount, 0), net_amount)`` assigned
          to the active tender leg (``card`` for Credit Card/Card, ``upi`` for
          UPI, ``cash`` for Cash or Credit partial payment).
        * Remainder ``net_amount - tender`` becomes ``credit_amount``.
    """
    net_r = round2(max(0.0, float(net_amount or 0.0)))
    st = str(sale_type or "Cash").strip()
    cash = 0.0
    upi = 0.0
    card = 0.0
    credit = 0.0

    if paid_amount is None:
        if st == "Credit":
            credit = net_r
        elif st == "UPI":
            upi = net_r
        elif st in ("Credit Card", "Card"):
            card = net_r
        else:
            cash = net_r
    else:
        paid_r = parse_non_negative_amount(paid_amount, label="Paid amount", default=0.0)
        tender = min(paid_r, net_r) if net_r > 0 else 0.0
        credit = round2(max(0.0, net_r - tender))
        if st == "UPI":
            upi = tender
        elif st in ("Credit Card", "Card"):
            card = tender
        else:
            cash = tender

    return {
        "cash_amount": round2(cash),
        "upi_amount": round2(upi),
        "card_amount": round2(card),
        "credit_amount": round2(credit),
    }


def validate_and_normalize_split(
    *,
    net_amount: float,
    cash_amount: float | int | str | Decimal | None,
    upi_amount: float | int | str | Decimal | None,
    card_amount: float | int | str | Decimal | None,
    credit_amount: float | int | str | Decimal | None,
    has_named_customer: bool,
    tolerance: float = SPLIT_TOLERANCE,
) -> dict[str, float]:
    """Validate explicit payment split and return normalized 2-decimal dict."""
    net_r = round2(net_amount)
    if net_r <= 0.0:
        raise PaymentSplitError("Net amount must be greater than 0.")

    cash = parse_non_negative_amount(cash_amount, label="Cash amount")
    upi = parse_non_negative_amount(upi_amount, label="UPI amount")
    card = parse_non_negative_amount(card_amount, label="Card amount")
    credit = parse_non_negative_amount(credit_amount, label="Credit amount")

    total_split = round2(cash + upi + card + credit)
    diff = round2(net_r - total_split)
    if abs(total_split - net_r) > tolerance + 1e-9:
        raise PaymentSplitError(
            f"Payment split total ({total_split:.2f}) must equal bill net "
            f"({net_r:.2f}). Difference: {diff:+.2f}."
        )

    if credit > 0.005 and not has_named_customer:
        raise PaymentSplitError(
            "A named Customer (non-WALKIN) is compulsory when Credit amount is greater than 0."
        )

    return {
        "cash_amount": cash,
        "upi_amount": upi,
        "card_amount": card,
        "credit_amount": credit,
    }


def resolve_invoice_split(
    *,
    sale_type: str,
    net_amount: float,
    paid_amount: float,
    has_named_customer: bool,
    cash_amount: float | int | str | Decimal | None = None,
    upi_amount: float | int | str | Decimal | None = None,
    card_amount: float | int | str | Decimal | None = None,
    credit_amount: float | int | str | Decimal | None = None,
) -> tuple[dict[str, float], float, str]:
    """Resolve persisted split columns, ``paid_amount``, and ``sale_type``.

    Returns ``(split_dict, resolved_paid_amount, resolved_sale_type)``.
    When all four explicit split arguments are ``None``, computes the smooth
    backward-compatible split from ``(sale_type, net_amount, paid_amount)``.
    """
    explicit = any(
        val is not None
        for val in (cash_amount, upi_amount, card_amount, credit_amount)
    )
    if explicit:
        split = validate_and_normalize_split(
            net_amount=net_amount,
            cash_amount=cash_amount,
            upi_amount=upi_amount,
            card_amount=card_amount,
            credit_amount=credit_amount,
            has_named_customer=has_named_customer,
        )
        paid_out = round2(
            split["cash_amount"] + split["upi_amount"] + split["card_amount"]
        )
        sale_type_out = derive_sale_type(split, fallback=sale_type)
        return split, paid_out, sale_type_out

    net_r = round2(net_amount)
    paid_r = parse_non_negative_amount(paid_amount, label="Paid amount", default=0.0)
    split = default_split_for_mode(sale_type, net_r, paid_amount=paid_r)
    if split["credit_amount"] > 0.005 and not has_named_customer:
        raise PaymentSplitError(
            "A named Customer (non-WALKIN) is compulsory when Credit amount is greater than 0."
        )
    sale_type_out = str(sale_type or "Cash").strip() or "Cash"
    if sale_type_out == "Split":
        sale_type_out = derive_sale_type(split, fallback="Cash")
    return split, paid_r, sale_type_out


def sql_has_split(alias: str = "") -> str:
    """SQL predicate matching rows with any non-NULL split column."""
    pfx = f"{alias}." if alias else ""
    return (
        f"({pfx}cash_amount IS NOT NULL "
        f"OR {pfx}upi_amount IS NOT NULL "
        f"OR {pfx}card_amount IS NOT NULL "
        f"OR {pfx}credit_amount IS NOT NULL)"
    )


def sql_cash_expr(alias: str = "") -> str:
    """SQL expression for Cash-in-drawer component of a sale row.

    Counts ONLY ``cash_amount`` on split bills; falls back to legacy
    ``sale_type = 'Cash'`` ONLY when all four split columns are ``NULL``.
    """
    pfx = f"{alias}." if alias else ""
    has_split = sql_has_split(alias)
    return (
        f"CASE WHEN {has_split} THEN COALESCE({pfx}cash_amount, 0.0) "
        f"WHEN {pfx}sale_type = 'Cash' THEN COALESCE({pfx}net_amount, 0.0) "
        f"ELSE 0.0 END"
    )


def sql_upi_expr(alias: str = "") -> str:
    """SQL expression for UPI component of a sale row."""
    pfx = f"{alias}." if alias else ""
    has_split = sql_has_split(alias)
    return (
        f"CASE WHEN {has_split} THEN COALESCE({pfx}upi_amount, 0.0) "
        f"WHEN {pfx}sale_type = 'UPI' THEN COALESCE({pfx}net_amount, 0.0) "
        f"ELSE 0.0 END"
    )


def sql_card_expr(alias: str = "") -> str:
    """SQL expression for Card component of a sale row."""
    pfx = f"{alias}." if alias else ""
    has_split = sql_has_split(alias)
    return (
        f"CASE WHEN {has_split} THEN COALESCE({pfx}card_amount, 0.0) "
        f"WHEN {pfx}sale_type IN ('Credit Card', 'Card') THEN COALESCE({pfx}net_amount, 0.0) "
        f"ELSE 0.0 END"
    )


def sql_credit_expr(alias: str = "") -> str:
    """SQL expression for Credit (AR) component of a sale row."""
    pfx = f"{alias}." if alias else ""
    has_split = sql_has_split(alias)
    return (
        f"CASE WHEN {has_split} THEN COALESCE({pfx}credit_amount, 0.0) "
        f"WHEN {pfx}sale_type != 'Cash' AND {pfx}sale_type NOT IN ('UPI', 'Credit Card', 'Card') "
        f"THEN COALESCE({pfx}net_amount, 0.0) "
        f"ELSE 0.0 END"
    )
