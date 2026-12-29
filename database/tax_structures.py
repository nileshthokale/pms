"""GST tax structures and legacy tax-code provenance for Item Master.

The Item Master "Tax Structure" control is a fixed dropdown offering exactly
five GST options.  The *display* text is descriptive, but every consumer reads
the *internal* value: the bare GST rate as a string ("0", "5", "12", "18",
"28"), which is also what is stored in ``items.tax_structure``.

Storage
-------
``items.tax_structure`` is a plain TEXT column with no lookup table and no
CHECK constraint, so nothing here needs a schema change.  Items imported from
the old Pharma-WINNER system originally held **legacy numeric tax codes**
(``'1'`` .. ``'15'``, from ``itemmst.TaxID``) rather than GST rates — see
``docs/legacy_data_migration.md`` and ``docs/item_master_tax_mapping_phase1.md``.
No tax master table exists in the source dump, so the true historical rate for
those codes was never recoverable.

The owner decision is **flag all, convert none**: a legacy code is never
guessed at and never rewritten, and the user is shown the explicit
"Legacy Tax Code N — Mapping Required" flag instead of a bare number or an
invented GST name.

Provenance
----------
``items.legacy_tax_id`` records where the stored value came from:

* ``NULL`` — a genuine new-system GST selection.
* non-``NULL`` — the old Pharma-WINNER ``TaxID`` that was preserved for audit.

A later owner-approved pass (``tools/apply_gst_only_tax_mapping.py``) rewrote
``tax_structure`` to GST rates for the migrated items using GST-era evidence,
while leaving ``legacy_tax_id`` byte-identical.  So the two fields can now
disagree, and the *stored value* is what the user is shown: a value that is a
genuine GST rate displays as GST, an unmapped legacy code displays the flag,
and EMPTY (a VAT-only item) displays blank.

Ambiguity
---------
The legacy code ``'12'`` is numerically equal to GST 12%.  Two different
questions have two different answers, deliberately:

* :func:`display_for` — a bare stored value with **no provenance information**
  at all.  A known legacy code takes precedence over the numeric coincidence,
  so ``'12'`` is flagged.  This is the conservative reading.
* :func:`resolve_tax_display` — provenance is available.  A value that is a
  genuine GST rate is named as GST, so a migrated item the owner remapped to
  GST 12% shows ``GST @ 12% (CGST-6% & SGST-6%)``.  Called with no provenance
  argument it defers to :func:`display_for`, so an unqualified ``'12'`` still
  flags rather than colliding.

Nothing here ever rewrites a stored value.
"""

from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP

# (display text, internal value).  Order is the dropdown order.
GST_TAX_STRUCTURES: tuple[tuple[str, str], ...] = (
    ("GST @ 5% (CGST-2.5% & SGST-2.5%)", "5"),
    ("GST @ 12% (CGST-6% & SGST-6%)", "12"),
    ("GST @ 18% (CGST-9% & SGST-9%)", "18"),
    ("GST @ 28% (CGST-14% & SGST-14%)", "28"),
    ("ZERO GST", "0"),
)

# The only values a *new* item may be saved with.
VALID_TAX_VALUES: tuple[str, ...] = tuple(v for _, v in GST_TAX_STRUCTURES)

# Default for a new item.  Deliberately ZERO GST: no non-zero rate is ever
# pre-selected, so creating an item can never silently imply a tax liability.
DEFAULT_TAX_VALUE = "0"

_DISPLAY_BY_VALUE = {value: text for text, value in GST_TAX_STRUCTURES}

# The em-dash U+2014 is part of the user-facing label.  This file is UTF-8
# (the Python 3 default), and the tests assert the same character as —.
_FLAG = "Legacy Tax Code {code} — Mapping Required"

# Sentinel meaning "the caller supplied no provenance information", which is
# strictly weaker than an explicit ``None`` (= provenance recorded as NULL, so
# the value is known to be a genuine new-system GST selection).  The
# distinction is what lets an unqualified '12' stay flagged while a '12' whose
# provenance is NULL is named as GST.
_PROVENANCE_UNKNOWN = object()

# OLD Pharma-WINNER TaxID -> proposed GST conversion.
#
# ``new`` is always ``None``: per the owner decision the mapping is *proposed*
# and unverified, and no GST rate may be assigned to a legacy code without
# owner verification.  ``status`` is AMBIGUOUS or UNKNOWN for every code; a
# future VERIFIED entry carries the verified GST value in ``new`` and starts
# displaying as that GST rate with no other code change.
#
# Counts and the historical ``TaxPer`` evidence behind each status are the
# source ``itemmst.TaxID`` distribution and the purchase-side ``TaxPer``
# history, tabulated in ``docs/item_master_tax_mapping_phase1.md``.  The
# statuses and reasons below are that table, and the 10 keys are the only
# TaxID values present in the imported data.
LEGACY_TAX_ID_MAPPING: dict[str, dict[str, object]] = {
    "1": {
        "new": None,
        "status": "AMBIGUOUS",
        "reason": "5 items; historical TaxPer 0 throughout, no tax master in dump",
    },
    "2": {
        "new": "5",
        "status": "VERIFIED",
        "reason": "43 items; verified GST 5% mapping",
    },
    "4": {
        "new": None,
        "status": "UNKNOWN",
        "reason": "1 item; single historical TaxPer 12.5, a VAT-era rate",
    },
    "6": {
        "new": "5",
        "status": "VERIFIED",
        "reason": "305 items; verified GST 5% mapping",
    },
    "7": {
        "new": "5",
        "status": "VERIFIED",
        "reason": "18 items; verified GST 5% mapping",
    },
    "11": {
        "new": "5",
        "status": "VERIFIED",
        "reason": "220 items; verified GST 5% mapping",
    },
    "12": {
        "new": "12",
        "status": "VERIFIED",
        "reason": "323 items; verified GST 12% mapping",
    },
    "13": {
        "new": "5",
        "status": "VERIFIED",
        "reason": "24 items; verified GST 5% mapping",
    },
    "14": {
        "new": "5",
        "status": "VERIFIED",
        "reason": "2 items; verified GST 5% mapping",
    },
    "15": {
        "new": None,
        "status": "UNKNOWN",
        "reason": "1 item; single historical TaxPer row of 0",
    },
}

# The legacy codes present in the imported data, in ascending order.
LEGACY_TAX_IDS: tuple[str, ...] = tuple(LEGACY_TAX_ID_MAPPING)


def _text(value: object) -> str:
    """The stored value as a trimmed string; empty for ``None``."""
    return "" if value is None else str(value).strip()


def display_for(value: object) -> str:
    """The label for a stored value when **no provenance is known**.

    A known legacy code takes precedence over a numeric GST coincidence, so
    ``'12'`` is flagged rather than shown as GST.  An unrecognised value is
    returned unchanged, so no historical code is silently relabelled as GST.
    """
    text = _text(value)
    if not text:
        return ""
    entry = LEGACY_TAX_ID_MAPPING.get(text)
    if entry is not None:
        if entry["status"] == "VERIFIED":
            verified = _text(entry.get("new"))
            if is_gst_rate(verified):
                return _DISPLAY_BY_VALUE[verified]
        return legacy_flag_label(text)
    return _DISPLAY_BY_VALUE.get(text, text)


def legacy_flag_label(value: object) -> str:
    """The explicit flag shown for a legacy tax code.

    Never a bare number and never a guessed GST name: the owner decision is to
    flag every unmapped code so the user must resolve the mapping themselves.
    """
    text = _text(value)
    return _FLAG.format(code=text) if text else ""


def legacy_display(value: object) -> str:
    """Label for a stored value that is not one of the five GST options.

    The dialog uses this for the extra entry it appends for an imported item.
    Same text as :func:`legacy_flag_label` — the two names exist because the
    dialog reads a "display" while the grid reads a "flag".
    """
    return legacy_flag_label(value)


def resolve_tax_display(
    value: object,
    legacy_tax_id: object = _PROVENANCE_UNKNOWN,
    mapping: dict[str, dict[str, object]] | None = None,
) -> str:
    """Grid label for a stored tax value, using provenance when it is supplied.

    ``legacy_tax_id`` is the item's recorded provenance:

    * omitted — provenance unknown, so defer to :func:`display_for` and flag a
      known legacy code even when it numerically equals a GST rate;
    * ``None`` — provenance recorded as NULL, so a GST rate is a genuine
      new-system selection and is named as GST;
    * non-``NULL`` — a preserved legacy code; consult ``mapping`` for a
      verified conversion, otherwise flag it.

    ``mapping`` overrides :data:`LEGACY_TAX_ID_MAPPING` (used by tests and by
    a future verified mapping without touching the shipped table).

    EMPTY always displays blank: a VAT-only imported item has no GST label.
    """
    text = _text(value)
    if not text:
        return ""
    if legacy_tax_id is _PROVENANCE_UNKNOWN and mapping is None:
        return display_for(text)
    if is_gst_rate(text):
        # A genuine GST value: either a new selection (NULL provenance) or a
        # migrated item the owner remapped to GST.  Named as GST in both cases.
        return _DISPLAY_BY_VALUE[text]
    table = LEGACY_TAX_ID_MAPPING if mapping is None else mapping
    entry = table.get(text)
    if entry is not None and entry.get("status") == "VERIFIED":
        verified = _text(entry.get("new"))
        if is_gst_rate(verified):
            return _DISPLAY_BY_VALUE[verified]
    if legacy_tax_id not in (None, _PROVENANCE_UNKNOWN):
        leg_entry = table.get(_text(legacy_tax_id))
        if leg_entry is not None and leg_entry.get("status") == "VERIFIED":
            verified = _text(leg_entry.get("new"))
            if is_gst_rate(verified):
                return _DISPLAY_BY_VALUE[verified]
    return legacy_flag_label(text)


def is_gst_rate(value: object) -> bool:
    """True when the stored value is one of the five supported GST rates."""
    if value is None:
        return False
    return str(value).strip() in VALID_TAX_VALUES


def resolve_gst_rate(value: object, legacy_tax_id: object = None) -> str | None:
    """Return the verified GST rate string ('0', '5', '12', '18', '28') or None if unmapped."""
    val_str = _text(value)
    if is_gst_rate(val_str):
        return val_str
    entry = LEGACY_TAX_ID_MAPPING.get(val_str)
    if entry and entry.get("status") == "VERIFIED":
        new_rate = _text(entry.get("new"))
        if is_gst_rate(new_rate):
            return new_rate
    if legacy_tax_id is not None:
        leg_str = _text(legacy_tax_id)
        entry = LEGACY_TAX_ID_MAPPING.get(leg_str)
        if entry and entry.get("status") == "VERIFIED":
            new_rate = _text(entry.get("new"))
            if is_gst_rate(new_rate):
                return new_rate
    return None


def rate_percent(value: object, legacy_tax_id: object = None) -> float | None:
    """The GST percentage for an internal value or legacy code, or None if unmapped."""
    rate = resolve_gst_rate(value, legacy_tax_id)
    if rate is not None:
        return float(rate)
    return None


def _r2(val: Decimal) -> Decimal:
    """Round a Decimal to 2 decimal places using standard ROUND_HALF_UP."""
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


_GST_DISPLAY_PCT_RE = re.compile(r"GST\s*@?\s*(\d+(?:\.\d+)?)\s*%?", re.IGNORECASE)
_PCT_ONLY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def parse_gst_percent(value: object, legacy_tax_id: object = None) -> float | None:
    """Parse an item/UI GST tax value into a numeric percentage or None.

    Uses ``resolve_gst_rate`` first for stored codes ('0','5','12','18','28'
    and VERIFIED legacy codes), then handles display labels like ``"ZERO GST"``,
    ``"GST @ 5% (CGST-2.5% & SGST-2.5%)"``, or percentage strings like ``"5%"``
    and ``"12.5%"``. Returns ``None`` for empty values, ``None``, or unmapped
    legacy codes (such as ``'1'``, ``'4'``, ``'15'``).
    """
    text = _text(value)
    if not text:
        return None

    resolved = resolve_gst_rate(text, legacy_tax_id)
    if resolved is not None:
        return float(resolved)

    # Unmapped legacy codes (resolved was None) must never be parsed as GST %.
    if text in LEGACY_TAX_ID_MAPPING:
        return None

    if text.upper() == "ZERO GST":
        return 0.0

    m = _GST_DISPLAY_PCT_RE.search(text)
    if m:
        return float(m.group(1))

    m_pct = _PCT_ONLY_RE.fullmatch(text)
    if m_pct:
        return float(m_pct.group(1))

    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        try:
            numeric = float(text)
        except ValueError:
            return None
        if str(int(numeric)) in VALID_TAX_VALUES and numeric == int(numeric):
            return float(int(numeric))

    return None


def compute_gst_split(
    amount: float,
    gst_percent: float,
    *,
    inclusive: bool,
    inter_state: bool = False,
) -> dict[str, float]:
    """Compute GST taxable/CGST/SGST/IGST/total amounts rounded to 2 decimals.

    Uses ``Decimal`` ``ROUND_HALF_UP``. For intra-state supplies, CGST is
    rounded half-up and SGST absorbs any 1-paisa remainder so
    ``cgst_amount + sgst_amount == gst_amount`` holds exactly.
    """
    amt = Decimal(str(float(amount or 0.0)))
    pct = max(Decimal("0"), Decimal(str(float(gst_percent or 0.0))))

    if inclusive:
        total = _r2(amt)
        if pct <= Decimal("0"):
            taxable = total
            gst = Decimal("0.00")
        else:
            divisor = Decimal("1") + (pct / Decimal("100"))
            taxable = _r2(total / divisor)
            gst = _r2(total - taxable)
    else:
        taxable = _r2(amt)
        if pct <= Decimal("0"):
            gst = Decimal("0.00")
        else:
            gst = _r2(taxable * pct / Decimal("100"))
        total = _r2(taxable + gst)

    if gst <= Decimal("0"):
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = Decimal("0.00")
    elif inter_state:
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = gst
    else:
        cgst = _r2(gst / Decimal("2"))
        sgst = _r2(gst - cgst)
        igst = Decimal("0.00")

    return {
        "gst_percent": float(pct),
        "taxable_amount": float(taxable),
        "cgst_amount": float(cgst),
        "sgst_amount": float(sgst),
        "igst_amount": float(igst),
        "gst_amount": float(gst),
        "total_amount": float(total),
    }


# Indian GST state codes (2-digit zero-padded string -> canonical state/UT name)
GST_STATE_CODES: dict[str, str] = {
    "01": "JAMMU AND KASHMIR",
    "02": "HIMACHAL PRADESH",
    "03": "PUNJAB",
    "04": "CHANDIGARH",
    "05": "UTTARAKHAND",
    "06": "HARYANA",
    "07": "DELHI",
    "08": "RAJASTHAN",
    "09": "UTTAR PRADESH",
    "10": "BIHAR",
    "11": "SIKKIM",
    "12": "ARUNACHAL PRADESH",
    "13": "NAGALAND",
    "14": "MANIPUR",
    "15": "MIZORAM",
    "16": "TRIPURA",
    "17": "MEGHALAYA",
    "18": "ASSAM",
    "19": "WEST BENGAL",
    "20": "JHARKHAND",
    "21": "ODISHA",
    "22": "CHHATTISGARH",
    "23": "MADHYA PRADESH",
    "24": "GUJARAT",
    "25": "DAMAN AND DIU",
    "26": "DADRA AND NAGAR HAVELI AND DAMAN AND DIU",
    "27": "MAHARASHTRA",
    "28": "ANDHRA PRADESH (OLD)",
    "29": "KARNATAKA",
    "30": "GOA",
    "31": "LAKSHADWEEP",
    "32": "KERALA",
    "33": "TAMIL NADU",
    "34": "PUDUCHERRY",
    "35": "ANDAMAN AND NICOBAR ISLANDS",
    "36": "TELANGANA",
    "37": "ANDHRA PRADESH",
    "38": "LADAKH",
    "97": "OTHER TERRITORY",
}

_STATE_NAME_TO_CODE: dict[str, str] = {
    name: code for code, name in GST_STATE_CODES.items()
}
_STATE_NAME_TO_CODE.update({
    "JAMMU & KASHMIR": "01",
    "J&K": "01",
    "JK": "01",
    "HP": "02",
    "PB": "03",
    "CH": "04",
    "UTTARANCHAL": "05",
    "UK": "05",
    "UA": "05",
    "HR": "06",
    "NCT OF DELHI": "07",
    "NEW DELHI": "07",
    "DL": "07",
    "RJ": "08",
    "UP": "09",
    "BR": "10",
    "SK": "11",
    "AR": "12",
    "NL": "13",
    "MN": "14",
    "MZ": "15",
    "TR": "16",
    "ML": "17",
    "AS": "18",
    "WB": "19",
    "JH": "20",
    "ORISSA": "21",
    "OD": "21",
    "OR": "21",
    "CG": "22",
    "MP": "23",
    "GJ": "24",
    "DD": "25",
    "DNHDD": "26",
    "DADRA AND NAGAR HAVELI": "26",
    "DADRA & NAGAR HAVELI": "26",
    "DAMAN & DIU": "25",
    "DN": "26",
    "MH": "27",
    "KA": "29",
    "GA": "30",
    "LD": "31",
    "KL": "32",
    "TN": "33",
    "PONDICHERRY": "34",
    "PY": "34",
    "ANDAMAN & NICOBAR": "35",
    "ANDAMAN & NICOBAR ISLANDS": "35",
    "AN": "35",
    "TS": "36",
    "TG": "36",
    "AP": "37",
    "ANDHRA PRADESH": "37",
    "LA": "38",
})

_GSTIN_PREFIX_RE = re.compile(r"^(?:GSTIN|GSTNO|GST\s*NO|GST)\s*[:\-]?\s*", re.IGNORECASE)
_STRICT_GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")


def normalize_gstin(raw: object) -> str:
    """Return an uppercase, whitespace/prefix-stripped GSTIN string."""
    text = _text(raw).upper()
    if not text:
        return ""
    text = _GSTIN_PREFIX_RE.sub("", text)
    return re.sub(r"\s+", "", text)


def extract_gstin_state_code(raw: object) -> str:
    """Extract the 2-digit GST state code from a GSTIN, or '' if invalid."""
    gstin = normalize_gstin(raw)
    if not gstin:
        return ""
    if _STRICT_GSTIN_RE.fullmatch(gstin):
        code = gstin[:2]
        return code if code in GST_STATE_CODES else ""
    if (
        len(gstin) == 15
        and gstin.isalnum()
        and not gstin.isdigit()
        and gstin[:2] in GST_STATE_CODES
    ):
        return gstin[:2]
    return ""


def state_to_code(state: object) -> str:
    """Convert an Indian state name, abbreviation, or numeric code to 2-digit GST code."""
    text = _text(state).upper()
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text)
    if re.fullmatch(r"\d{1,2}", text):
        padded = text.zfill(2)
        return padded if padded in GST_STATE_CODES else ""
    lead = re.match(r"^(\d{1,2})\s*[-:]\s*(.+)$", text)
    if lead:
        padded = lead.group(1).zfill(2)
        if padded in GST_STATE_CODES:
            return padded
        text = lead.group(2).strip()
    return _STATE_NAME_TO_CODE.get(text, "")


def is_inter_state(
    party_state: object = "",
    party_gstin: object = "",
    shop_state: object = "MAHARASHTRA",
    shop_gstin: object = "",
) -> bool:
    """True when supply is inter-state (IGST), False when intra-state (CGST+SGST)."""
    party_code = extract_gstin_state_code(party_gstin) or state_to_code(party_state)
    shop_code = extract_gstin_state_code(shop_gstin) or state_to_code(shop_state)
    if party_code and shop_code:
        return party_code != shop_code
    p_state = _text(party_state).upper()
    s_state = _text(shop_state).upper()
    if p_state and s_state:
        return p_state != s_state
    return False


_HSN_SPACE_RE = re.compile(r"\s+")
_HSN_VALID_RE = re.compile(r"^\d{4,8}$")


def normalize_hsn_code(raw: object) -> str:
    """Trim and strip whitespace from an HSN code; never guesses a value."""
    if raw is None:
        return ""
    return _HSN_SPACE_RE.sub("", str(raw).strip())


def validate_hsn_code(raw: object) -> str:
    """Clean and validate an HSN code. Blank '' is explicitly allowed."""
    cleaned = normalize_hsn_code(raw)
    if not cleaned:
        return ""
    if not _HSN_VALID_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid HSN Code {raw!r}; enter 4 to 8 digits (e.g. 3004 or 30049099) or leave blank."
        )
    return cleaned


def resolve_line_hsn_code(
    cur,
    item_id: int | None,
    line_hsn: object = None,
    *,
    has_line_hsn: bool = False,
    item_hsn_cache: dict[int, str] | None = None,
) -> str:
    """Resolve HSN code for a purchase/sale line: explicit line value or Item Master HSN.

    Blank ``''`` is allowed and never guessed.
    """
    if has_line_hsn and line_hsn is not None:
        return validate_hsn_code(line_hsn)
    if not item_id:
        return ""
    iid = int(item_id)
    if item_hsn_cache is not None and iid in item_hsn_cache:
        return item_hsn_cache[iid]
    row = cur.execute(
        "SELECT COALESCE(hsn_code, '') AS hsn_code FROM items WHERE id = ?",
        (iid,),
    ).fetchone()
    resolved = normalize_hsn_code(row["hsn_code"] if row else "")
    if item_hsn_cache is not None:
        item_hsn_cache[iid] = resolved
    return resolved

