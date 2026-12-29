"""Pure proportional header-discount distribution helper.

Distributes a bill-level (header) discount proportionally across invoice
line amounts using ``Decimal`` arithmetic and ``ROUND_HALF_UP`` to 2 decimal
places, adjusting any rounding residual in 1-paisa steps on eligible non-zero
lines so that the sum of line shares equals the rounded header discount
exact to the paisa.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Sequence

_TWO_DP = Decimal("0.01")
_ZERO = Decimal("0.00")


def _d(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value or 0))


def _r2(value: Decimal) -> Decimal:
    return value.quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def distribute_header_discount_decimal(
    line_amounts: Sequence[float | int | Decimal],
    header_discount: float | int | Decimal,
    *,
    cap_to_total: bool = False,
) -> list[Decimal]:
    """Distribute *header_discount* proportionally across *line_amounts*.

    Args:
        line_amounts: Sequence of pre-header-discount line amounts.
        header_discount: Bill-level discount amount to distribute.
        cap_to_total: When True, each line share is capped at its line amount
            and the total distributed discount is capped at the sum of positive
            line amounts (useful for invoices so line taxable values cannot go
            negative).

    Returns:
        List of ``Decimal`` discount shares quantized to 2 decimal places
        (``ROUND_HALF_UP``), one per input line, summing exactly to the
        effective rounded header discount.
    """
    n = len(line_amounts)
    if n == 0:
        return []

    hdr = _r2(_d(header_discount))
    if hdr <= _ZERO:
        return [_ZERO] * n

    weights = [max(Decimal("0"), _d(amt)) for amt in line_amounts]
    total_weight = sum(weights, Decimal("0"))
    if total_weight <= Decimal("0"):
        return [_ZERO] * n

    line_caps = [_r2(w) for w in weights]
    if cap_to_total:
        total_cap = sum(line_caps, _ZERO)
        if hdr > total_cap:
            hdr = total_cap
        if hdr <= _ZERO:
            return [_ZERO] * n

    raw_shares = [
        (hdr * w / total_weight) if w > Decimal("0") else Decimal("0")
        for w in weights
    ]
    shares = [
        _r2(raw) if w > Decimal("0") else _ZERO
        for raw, w in zip(raw_shares, weights)
    ]

    if cap_to_total:
        for i in range(n):
            if shares[i] > line_caps[i]:
                shares[i] = line_caps[i]

    residual = hdr - sum(shares, _ZERO)
    if residual == _ZERO:
        return shares

    step = _TWO_DP if residual > _ZERO else -_TWO_DP
    steps = int((abs(residual) / _TWO_DP).to_integral_value(rounding=ROUND_HALF_UP))
    nonzero_indices = [i for i, w in enumerate(weights) if w > Decimal("0")]

    for _ in range(steps):
        if step > _ZERO:
            candidates = [
                i
                for i in nonzero_indices
                if not cap_to_total or shares[i] + step <= line_caps[i]
            ]
        else:
            candidates = [i for i in nonzero_indices if shares[i] + step >= _ZERO]
        if not candidates:
            break
        if step > _ZERO:
            best_i = max(
                candidates,
                key=lambda i: (raw_shares[i] - shares[i], weights[i], i),
            )
        else:
            best_i = max(
                candidates,
                key=lambda i: (shares[i] - raw_shares[i], weights[i], i),
            )
        shares[best_i] = _r2(shares[best_i] + step)

    return shares


def distribute_header_discount(
    line_amounts: Sequence[float | int | Decimal],
    header_discount: float | int | Decimal,
    *,
    cap_to_total: bool = False,
) -> list[float]:
    """Float wrapper around :func:`distribute_header_discount_decimal`."""
    return [
        float(s)
        for s in distribute_header_discount_decimal(
            line_amounts, header_discount, cap_to_total=cap_to_total
        )
    ]
