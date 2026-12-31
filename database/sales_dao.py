from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from database.connection import get_connection
from database.accounting_posting import SOURCE_COUNTER_SALE, posting_engine
from database.discount_distribution import distribute_header_discount_decimal
from database.payment_split import (
    is_named_customer,
    is_walkin_customer_name,
    resolve_invoice_split,
)
from database.settings_dao import SettingsDAO
from database.tax_structures import (
    compute_gst_split,
    extract_gstin_state_code,
    is_inter_state,
    normalize_hsn_code,
    parse_gst_percent,
    validate_hsn_code,
)


def _r2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


_SEQ_HWM_PREFIX = "sales_bill_seq_hwm:"
_FY_BILL_RE = re.compile(r"^(\d{4}-\d{4}-)(\d+)(?:#.*)?$")
_CS_BILL_RE = re.compile(r"^(CS-)(\d+)$")


def is_walkin_name(name: object) -> bool:
    """Return True if the name is empty or represents WALKIN / walk-in customer."""
    return is_walkin_customer_name(name)


def is_schedule_h1(scheduled_val: object) -> bool:
    """Return True if classification represents Schedule H1 (e.g. '2' or 'H1')."""
    if not scheduled_val:
        return False
    s = str(scheduled_val).strip().upper()
    return s in ("2", "H1", "H-1") or "H1" in s or "H-1" in s


def is_schedule_nrx(scheduled_val: object) -> bool:
    """Return True if classification represents NRX (e.g. '4' or 'NRX')."""
    if not scheduled_val:
        return False
    s = str(scheduled_val).strip().upper()
    return s in ("4", "NRX", "N-RX") or "NRX" in s or "N-RX" in s


def is_schedule_h1_or_nrx(scheduled_val: object) -> bool:
    """Return True if classification represents Schedule H1 or NRX."""
    return is_schedule_h1(scheduled_val) or is_schedule_nrx(scheduled_val)


class ConcurrentEditError(RuntimeError):
    """Raised when an optimistic version check detects a concurrent edit."""


class H1NrxValidationError(ValueError):
    """Raised when a Schedule H1/NRX sale lacks a valid patient name or doctor."""

    def __init__(
        self,
        message: str,
        *,
        field: str,
        drug_names: list[str] | None = None,
        schedule_types: list[str] | None = None,
    ):
        super().__init__(message)
        self.field = field
        self.drug_names = list(drug_names or [])
        self.schedule_types = list(schedule_types or [])


class RecalledBatchError(ValueError):
    """Raised when attempting to sell a stock batch that has been marked recalled."""

    def __init__(
        self,
        message: str,
        *,
        item_name: str = "",
        batch_no: str = "",
        batch_id: int | None = None,
        reason: str = "",
        recalled_at: str = "",
        recalled_by: str = "",
    ):
        super().__init__(message)
        self.item_name = item_name
        self.batch_no = batch_no
        self.batch_id = batch_id
        self.reason = reason
        self.recalled_at = recalled_at
        self.recalled_by = recalled_by


def _raise_if_batch_recalled(batch: sqlite3.Row | dict, fallback_batch_no: str = "") -> None:
    """Raise :class:`RecalledBatchError` if *batch* is flagged as recalled."""
    try:
        is_recalled = int(batch["is_recalled"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        is_recalled = 0
    if not is_recalled:
        return
    item_name = str(batch["item_name"] or "").strip() if "item_name" in batch.keys() else ""
    batch_no = str(batch["batch_no"] or fallback_batch_no or "").strip() if "batch_no" in batch.keys() else str(fallback_batch_no or "").strip()
    reason = str(batch["recalled_reason"] or "").strip() if "recalled_reason" in batch.keys() else ""
    recalled_at = str(batch["recalled_at"] or "").strip() if "recalled_at" in batch.keys() else ""
    recalled_by = str(batch["recalled_by"] or "").strip() if "recalled_by" in batch.keys() else ""
    batch_id = int(batch["id"]) if "id" in batch.keys() and batch["id"] is not None else None
    item_label = item_name or "Unknown Item"
    reason_label = reason or "No reason specified"
    msg = (
        f"Cannot sell recalled batch {batch_no} of {item_label}. "
        f"Reason: {reason_label}."
    )
    raise RecalledBatchError(
        msg,
        item_name=item_name,
        batch_no=batch_no,
        batch_id=batch_id,
        reason=reason,
        recalled_at=recalled_at,
        recalled_by=recalled_by,
    )


def _is_empty_doctor(doctor_id: object) -> bool:
    if doctor_id is None or isinstance(doctor_id, bool):
        return True
    if isinstance(doctor_id, (int, float)):
        return int(doctor_id) <= 0
    s = str(doctor_id).strip()
    if not s:
        return True
    if s.isdigit():
        return int(s) <= 0
    return False


def _extract_item_field(item: object, key: str, default: object = None) -> object:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _schedule_label(scheduled_val: object) -> str:
    h1 = is_schedule_h1(scheduled_val)
    nrx = is_schedule_nrx(scheduled_val)
    if h1 and nrx:
        return "H1/NRX"
    if h1:
        return "H1"
    if nrx:
        return "NRX"
    return ""


def validate_h1_nrx_sale_requirements(
    items: list[dict] | list[object] | None,
    customer_id: int | None,
    patient_name: object,
    doctor_id: int | None,
    *,
    cur: sqlite3.Cursor | None = None,
) -> None:
    """Validate statutory patient & doctor rules for Schedule H1/NRX sales.

    If ANY bill item has Schedule H1 or NRX:
    - Patient Name must not be empty, whitespace, or WALKIN (via ``is_walkin_name``).
    - Doctor selection must not be empty (``None`` / unselected).

    Raises :class:`H1NrxValidationError` (a ``ValueError`` subclass with
    ``field='patient'`` or ``field='doctor'``) when a requirement is missing.
    """
    del customer_id  # Patient Name itself is mandatory regardless of customer account
    if not items:
        return

    item_ids: list[int] = []
    seen_ids: set[int] = set()
    for itm in items:
        raw_id = _extract_item_field(itm, "item_id")
        if raw_id is not None:
            try:
                iid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if iid > 0 and iid not in seen_ids:
                seen_ids.add(iid)
                item_ids.append(iid)

    db_items: dict[int, dict] = {}
    if item_ids:
        own_conn = None
        cursor = cur
        if cursor is None:
            own_conn = get_connection()
            cursor = own_conn.cursor()
        try:
            for start in range(0, len(item_ids), 500):
                chunk = item_ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = cursor.execute(
                    f"SELECT id, item_name, scheduled FROM items WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    db_items[int(row["id"])] = {
                        "item_name": row["item_name"],
                        "scheduled": row["scheduled"],
                    }
        finally:
            if own_conn is not None:
                own_conn.close()

    flagged_drugs: list[tuple[str, str]] = []
    seen_drugs: set[tuple[str, str]] = set()
    for itm in items:
        raw_id = _extract_item_field(itm, "item_id")
        try:
            iid = int(raw_id) if raw_id is not None else None
        except (TypeError, ValueError):
            iid = None
        db_row = db_items.get(iid) if iid is not None else None

        raw_sched = _extract_item_field(itm, "scheduled", "")
        raw_name = str(_extract_item_field(itm, "item_name", "") or "").strip()

        if db_row is not None:
            sched = db_row.get("scheduled", "")
            name = raw_name or str(db_row.get("item_name") or "").strip() or f"Item #{iid}"
        else:
            sched = raw_sched
            name = raw_name or (f"Item #{iid}" if iid is not None else "Unknown Drug")

        label = _schedule_label(sched)
        if label:
            key = (name.upper(), label)
            if key not in seen_drugs:
                seen_drugs.add(key)
                flagged_drugs.append((name, label))

    if not flagged_drugs:
        return

    drug_names = [nm for nm, _lbl in flagged_drugs]
    schedule_types = list(dict.fromkeys(lbl for _nm, lbl in flagged_drugs))
    drugs_desc = ", ".join(f"{nm} ({lbl})" for nm, lbl in flagged_drugs)

    pat_text = "" if patient_name is None else str(patient_name)
    pat_stripped = pat_text.strip()
    if not pat_stripped:
        raise H1NrxValidationError(
            f"Patient name is required before saving. "
            f"Patient Name cannot be empty or WALKIN for Schedule H1/NRX drug(s): {drugs_desc}.",
            field="patient",
            drug_names=drug_names,
            schedule_types=schedule_types,
        )
    if is_walkin_name(pat_stripped):
        raise H1NrxValidationError(
            f"Patient name cannot be WALKIN. Name is required. "
            f"Patient Name cannot be empty or WALKIN for Schedule H1/NRX drug(s): {drugs_desc}.",
            field="patient",
            drug_names=drug_names,
            schedule_types=schedule_types,
        )
    if _is_empty_doctor(doctor_id):
        raise H1NrxValidationError(
            f"Doctor selection is compulsory for Schedule H1/NRX drug(s): {drugs_desc}. "
            f"Please select a Doctor before saving.",
            field="doctor",
            drug_names=drug_names,
            schedule_types=schedule_types,
        )


def _extract_bill_seq(
    cur: sqlite3.Cursor, bill_no: str, transaction_date: str | None = None
) -> tuple[str, int, int] | None:
    """Return ``(prefix, seq_num, width)`` for a sequential bill number, or None."""
    val = str(bill_no or "").strip()
    if not val:
        return None
    try:
        from database import financial_year

        fy_name = financial_year.resolve_fy_name(cur, transaction_date=transaction_date)
    except Exception:
        fy_name = ""
    if fy_name:
        prefix = f"{fy_name}-"
        if val.startswith(prefix):
            suffix = val[len(prefix) :]
            if "#" in suffix:
                suffix = suffix.split("#", 1)[0].strip()
            if suffix.isdigit():
                return prefix, int(suffix), 3
    m = _FY_BILL_RE.match(val)
    if m:
        return m.group(1), int(m.group(2)), 3
    m = _CS_BILL_RE.match(val)
    if m:
        return m.group(1), int(m.group(2)), 4
    return None


def _get_seq_hwm(cur: sqlite3.Cursor, prefix: str) -> int:
    """Return the highest previously issued (and cleared) sequence number for *prefix*."""
    try:
        row = cur.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (f"{_SEQ_HWM_PREFIX}{prefix}",),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise
    if not row:
        return 0
    raw = str(row[0] or "").strip()
    return int(raw) if raw.isdigit() else 0


def _record_seq_hwm(
    cur: sqlite3.Cursor, bill_no: str, transaction_date: str | None = None
) -> None:
    """Persist a high-water mark so a cleared bill number is never reused."""
    parsed = _extract_bill_seq(cur, bill_no, transaction_date=transaction_date)
    if parsed is None:
        return
    prefix, seq_num, _width = parsed
    if seq_num <= _get_seq_hwm(cur, prefix):
        return
    key = f"{_SEQ_HWM_PREFIX}{prefix}"
    sql = """
        INSERT INTO app_settings (key, value, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = CURRENT_TIMESTAMP
    """
    try:
        cur.execute(sql, (key, str(seq_num)))
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key         TEXT PRIMARY KEY,
                value       TEXT DEFAULT '',
                updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute(sql, (key, str(seq_num)))


def _resolve_sale_inter_state(cur: sqlite3.Cursor, customer_id: int | None) -> bool:
    """Return True when the billed sale is inter-state (IGST), False for CGST+SGST."""
    if not customer_id:
        return False
    row = cur.execute(
        """
        SELECT c.state, c.gstin, c.customer_name,
               COALESCE(al.tax_no, '') AS ledger_tax_no
        FROM customers c
        LEFT JOIN account_ledgers al ON al.id = c.ledger_id
        WHERE c.id = ?
        """,
        (customer_id,),
    ).fetchone()
    if not row:
        return False
    party_gstin = ""
    for cand in (row["gstin"], row["ledger_tax_no"]):
        if extract_gstin_state_code(cand):
            party_gstin = str(cand).strip()
            break
    cust_name = (row["customer_name"] or "").strip().upper()
    if cust_name in ("WALKIN", "WALKIN CUSTOMER") and not (row["state"] or "").strip() and not party_gstin:
        return False
    shop = SettingsDAO.get_shop_profile()
    return is_inter_state(
        party_state=row["state"] or "",
        party_gstin=party_gstin,
        shop_state=shop.get("shop_state", "MAHARASHTRA"),
        shop_gstin=shop.get("shop_gstin", ""),
    )


def _resolve_item_gst_percent(item_arg: object, master_row: sqlite3.Row | None) -> float:
    """Resolve GST% from explicit caller override or Item Master tax_structure."""
    if item_arg is not None and str(item_arg).strip() != "":
        if isinstance(item_arg, (int, float)):
            return max(0.0, float(item_arg))
        parsed = parse_gst_percent(item_arg)
        if parsed is not None:
            return max(0.0, float(parsed))
        return 0.0
    if master_row is not None:
        parsed_master = parse_gst_percent(
            master_row["tax_structure"], master_row["legacy_tax_id"]
        )
        if parsed_master is not None:
            return max(0.0, float(parsed_master))
    return 0.0


def _prepare_sale_items_and_gst(
    cur: sqlite3.Cursor,
    items: list[dict],
    *,
    inter_state: bool,
    discount: float,
    total_amount: float,
    net_amount: float,
    taxable_amount: float | None = None,
    cgst_amount: float | None = None,
    sgst_amount: float | None = None,
    igst_amount: float | None = None,
    total_gst_amount: float | None = None,
    is_composition: bool = False,
) -> tuple[list[dict], tuple[float, float, float, float, float]]:
    """Validate items and compute MRP-inclusive line + header GST breakup.

    When bill-level header *discount* > 0, it is distributed proportionally
    across lines (by pre-header-discount line ``amount``) using largest-
    remainder rounding before extracting inclusive taxable, CGST, SGST, and
    IGST per line, and header GST totals equal the exact sum of the
    discounted lines.
    """
    if not items:
        raise ValueError("Please select a medicine name before saving.")

    validated_rows: list[tuple[dict, str, float, Decimal]] = []
    sum_line_amt = Decimal("0.00")

    for itm in items:
        i_id = itm.get("item_id")
        if not i_id:
            raise ValueError("Please select a medicine name before saving.")
        row_check = cur.execute(
            "SELECT id, item_name, tax_structure, legacy_tax_id, COALESCE(hsn_code, '') AS hsn_code "
            "FROM items WHERE id = ?",
            (i_id,),
        ).fetchone()
        if not row_check or not (row_check["item_name"] or "").strip():
            raise ValueError("Please select a medicine name before saving.")

        has_line_hsn = "hsn_code" in itm and itm.get("hsn_code") is not None
        l_hsn = (
            validate_hsn_code(itm["hsn_code"])
            if has_line_hsn
            else normalize_hsn_code(row_check["hsn_code"])
        )
        gst_pct = 0.0 if is_composition else _resolve_item_gst_percent(itm.get("gst_percent"), row_check)
        amt = float(itm.get("amount") or 0.0)
        amt_dec = _r2(Decimal(str(amt)))
        sum_line_amt += amt_dec
        validated_rows.append((itm, l_hsn, float(gst_pct), amt_dec))

    bill_disc_dec = _r2(Decimal(str(max(0.0, float(discount or 0.0)))))
    if bill_disc_dec > Decimal("0.00") and sum_line_amt > Decimal("0.00"):
        shares = distribute_header_discount_decimal(
            [amt_dec for _, _, _, amt_dec in validated_rows],
            bill_disc_dec,
            cap_to_total=True,
        )
    else:
        shares = [Decimal("0.00")] * len(validated_rows)

    prepared_items: list[dict] = []
    sum_taxable = Decimal("0.00")
    sum_cgst = Decimal("0.00")
    sum_sgst = Decimal("0.00")
    sum_igst = Decimal("0.00")

    for (itm, l_hsn, gst_pct, amt_dec), share in zip(validated_rows, shares):
        if is_composition:
            discounted_net = max(Decimal("0.00"), _r2(amt_dec - share))
            l_taxable = float(discounted_net)
            l_cgst = 0.0
            l_sgst = 0.0
            l_igst = 0.0
        else:
            has_explicit_split = (
                itm.get("taxable_amount") is not None
                and (
                    itm.get("cgst_amount") is not None
                    or itm.get("sgst_amount") is not None
                    or itm.get("igst_amount") is not None
                )
            )
            if share > Decimal("0.00"):
                discounted_net = max(Decimal("0.00"), _r2(amt_dec - share))
                split = compute_gst_split(
                    float(discounted_net), gst_pct, inclusive=True, inter_state=inter_state
                )
                l_taxable = split["taxable_amount"]
                l_cgst = split["cgst_amount"]
                l_sgst = split["sgst_amount"]
                l_igst = split["igst_amount"]
            elif has_explicit_split:
                l_taxable = float(_r2(Decimal(str(float(itm.get("taxable_amount") or 0.0)))))
                l_cgst = float(_r2(Decimal(str(float(itm.get("cgst_amount") or 0.0)))))
                l_sgst = float(_r2(Decimal(str(float(itm.get("sgst_amount") or 0.0)))))
                l_igst = float(_r2(Decimal(str(float(itm.get("igst_amount") or 0.0)))))
            else:
                split = compute_gst_split(
                    float(amt_dec), gst_pct, inclusive=True, inter_state=inter_state
                )
                l_taxable = split["taxable_amount"]
                l_cgst = split["cgst_amount"]
                l_sgst = split["sgst_amount"]
                l_igst = split["igst_amount"]

        enriched = dict(itm)
        enriched["hsn_code"] = l_hsn
        enriched["header_discount_share"] = float(share)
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

    if is_composition:
        bill_disc_dec = _r2(Decimal(str(max(0.0, float(discount or 0.0)))))
        gross_dec = _r2(Decimal(str(float(total_amount or 0.0))))
        if gross_dec <= Decimal("0.00"):
            gross_dec = sum_line_amt
        if bill_disc_dec > Decimal("0.00") and gross_dec > Decimal("0.00"):
            hdr_taxable = max(Decimal("0.00"), _r2(gross_dec - bill_disc_dec))
        else:
            hdr_taxable = sum_taxable
        return prepared_items, (float(hdr_taxable), 0.0, 0.0, 0.0, 0.0)

    if (
        taxable_amount is not None
        and (
            cgst_amount is not None
            or sgst_amount is not None
            or igst_amount is not None
        )
    ):
        hdr_taxable = _r2(Decimal(str(float(taxable_amount))))
        hdr_cgst = _r2(Decimal(str(float(cgst_amount or 0.0))))
        hdr_sgst = _r2(Decimal(str(float(sgst_amount or 0.0))))
        hdr_igst = _r2(Decimal(str(float(igst_amount or 0.0))))
        hdr_total_gst = (
            _r2(Decimal(str(float(total_gst_amount))))
            if total_gst_amount is not None
            else _r2(hdr_cgst + hdr_sgst + hdr_igst)
        )
    else:
        hdr_taxable = sum_taxable
        hdr_cgst = sum_cgst
        hdr_sgst = sum_sgst
        hdr_igst = sum_igst
        hdr_total_gst = _r2(sum_cgst + sum_sgst + sum_igst)

    # PostingEngine safety invariant: when net_amount > 0, GST total must not exceed net_amount
    net_dec = max(Decimal("0.00"), _r2(Decimal(str(float(net_amount or 0.0)))))
    if net_dec > Decimal("0.00") and hdr_total_gst > net_dec:
        if inter_state or hdr_igst > Decimal("0.00"):
            hdr_cgst = Decimal("0.00")
            hdr_sgst = Decimal("0.00")
            hdr_igst = net_dec
        else:
            hdr_cgst = _r2(net_dec / Decimal("2"))
            hdr_sgst = _r2(net_dec - hdr_cgst)
            hdr_igst = Decimal("0.00")
        hdr_total_gst = net_dec
        hdr_taxable = Decimal("0.00")

    return prepared_items, (
        float(hdr_taxable),
        float(hdr_cgst),
        float(hdr_sgst),
        float(hdr_igst),
        float(hdr_total_gst),
    )


class SalesDAO:
    """Data access for sales invoices, invoice items, and stock deduction."""

    # ------------------------------------------------------------------
    # Bill number generation
    # ------------------------------------------------------------------

    @staticmethod
    def display_bill_no(
        bill_no: str,
        active_fy_name: str | None = None,
        patient_name: str | None = None,
    ) -> str:
        """Display form for a stored bill number.

        Returns only the numeric / sequence component (e.g. '1905', '0251',
        '1', '187').  A blank stored bill number stays blank.  When the
        caller supplies the *original* patient name and it is empty or
        whitespace, the historical bill number is hidden as well: those
        records were created without a patient name.
        """
        if patient_name is not None and not str(patient_name).strip():
            return ""
        from core.doc_formatter import format_document_number
        return format_document_number(bill_no)

    @staticmethod
    def generate_next_bill_no(
        cur: sqlite3.Cursor | None = None,
        transaction_date: str | None = None,
    ) -> str:
        should_close = False
        if cur is None:
            conn = get_connection()
            cur = conn.cursor()
            should_close = True
        try:
            from database import financial_year

            fy_name = financial_year.resolve_fy_name(cur, transaction_date=transaction_date)
            if fy_name:
                prefix = f"{fy_name}-"
                width = 3
                candidate = financial_year.next_fy_sequence_number(
                    cur,
                    "sales_invoices",
                    "bill_no",
                    prefix,
                    width=width,
                    allow_collision_suffix=True,
                )
            else:
                # Isolated fallback only when no active financial year is configured
                prefix = "CS-"
                width = 4
                candidate = financial_year.next_fy_sequence_number(
                    cur,
                    "sales_invoices",
                    "bill_no",
                    prefix,
                    width=width,
                )

            hwm = _get_seq_hwm(cur, prefix)
            if hwm > 0:
                suffix = candidate[len(prefix) :] if candidate.startswith(prefix) else ""
                cand_num = int(suffix) if suffix.isdigit() else 0
                if hwm >= cand_num:
                    next_num = hwm + 1
                    candidate = f"{prefix}{next_num:0{width}d}"
                    guard = 0
                    while guard < 10000:
                        exists = cur.execute(
                            "SELECT 1 FROM sales_invoices WHERE bill_no = ? LIMIT 1",
                            (candidate,),
                        ).fetchone()
                        if exists is None:
                            break
                        next_num += 1
                        candidate = f"{prefix}{next_num:0{width}d}"
                        guard += 1
            return candidate
        finally:
            if should_close:
                cur.connection.close()

    @staticmethod
    def bill_no_exists(bill_no: str, cur: sqlite3.Cursor | None = None) -> bool:
        """True when *bill_no* is already used by a saved invoice.

        Read-only helper for the Counter Sale multi-bill flow: an in-memory
        provisional preview is validated against this before commit, so a
        stale preview can never collide with a permanent number.
        """
        if not (bill_no or "").strip():
            return False
        should_close = False
        if cur is None:
            conn = get_connection()
            cur = conn.cursor()
            should_close = True
        try:
            cur.execute(
                "SELECT 1 FROM sales_invoices WHERE bill_no = ? LIMIT 1",
                ((bill_no or "").strip(),),
            )
            return cur.fetchone() is not None
        finally:
            if should_close:
                cur.connection.close()

    # ------------------------------------------------------------------
    # Invoice CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def get_all() -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT si.*, c.customer_name, c.address, d.doctor_name
                FROM sales_invoices si
                LEFT JOIN customers c ON c.id = si.customer_id
                LEFT JOIN doctors d ON d.id = si.doctor_id
                ORDER BY si.id DESC
                """
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def _history_date_clause(start_date: str = "", end_date: str = "",
                             prefix: str = "") -> tuple[str, list]:
        """Build the inclusive sale_date range used by the history queries.

        ``prefix`` is the table alias to qualify the column with.  An empty
        bound is ignored, so empty dates simply mean "no date filter".
        """
        column = f"{prefix}sale_date" if prefix else "sale_date"
        clauses: list[str] = []
        params: list = []
        if start_date:
            clauses.append(f"{column} >= ?")
            params.append(start_date)
        if end_date:
            clauses.append(f"{column} <= ?")
            params.append(end_date)
        if not clauses:
            return "", []
        return " AND ".join(clauses), params

    @staticmethod
    def get_history_page(*, limit: int, offset: int = 0,
                         start_date: str = "", end_date: str = "") -> list[dict]:
        """Return item-wise bill-history rows for a page of invoices.

        One row per sale item, with the parent bill's number repeated on
        every item row.  ``start_date``/``end_date`` (YYYY-MM-DD, inclusive)
        optionally restrict the invoices; empty values mean no date filter.
        """
        conn = get_connection()
        try:
            date_clause, date_params = SalesDAO._history_date_clause(
                start_date, end_date
            )
            inner_where = f"WHERE {date_clause}" if date_clause else ""
            rows = conn.execute(
                f"""
                SELECT
                    si.id AS invoice_id,
                    si.bill_no,
                    si.sale_type,
                    si.patient_name,
                    si.sale_date,
                    si.sale_time,
                    si.net_amount,
                    sii.item_id,
                    i.item_name,
                    sii.mrp,
                    sii.sale_qty,
                    sii.amount,
                    sii.pack_size,
                    sii.batch_no,
                    sii.expiry,
                    sii.discount_amount
                FROM sales_invoices si
                LEFT JOIN sales_invoice_items sii
                    ON sii.sales_invoice_id = si.id
                LEFT JOIN items i ON i.id = sii.item_id
                WHERE si.id IN (
                    SELECT id FROM sales_invoices
                    {inner_where}
                    ORDER BY id DESC LIMIT ? OFFSET ?
                )
                ORDER BY si.id DESC, sii.id
                """,
                (*date_params, limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_bill_history_page(*, limit: int, offset: int = 0,
                              start_date: str = "", end_date: str = "") -> list[dict]:
        """Return bill-wise bill-history rows: exactly one row per invoice.

        Only bill-level columns are selected (no item join), so a bill can
        never be duplicated in the grid.  The item count comes from a
        correlated sub-select, not a per-bill round trip.
        """
        conn = get_connection()
        try:
            date_clause, date_params = SalesDAO._history_date_clause(
                start_date, end_date, "si."
            )
            where = f"WHERE {date_clause}" if date_clause else ""
            rows = conn.execute(
                f"""
                SELECT
                    si.id AS invoice_id,
                    si.bill_no,
                    si.sale_type,
                    si.patient_name,
                    si.sale_date,
                    si.sale_time,
                    si.total_amount,
                    si.discount,
                    si.paid_amount,
                    si.round_off,
                    si.net_amount,
                    (
                        SELECT COUNT(*)
                        FROM sales_invoice_items sii
                        WHERE sii.sales_invoice_id = si.id
                    ) AS item_count
                FROM sales_invoices si
                {where}
                ORDER BY si.id DESC
                LIMIT ? OFFSET ?
                """,
                (*date_params, limit, offset),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(invoice_id: int) -> dict | None:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT si.*, c.customer_name, c.address,
                       COALESCE(c.gstin, '') AS customer_gstin,
                       COALESCE(c.state, '') AS customer_state,
                       COALESCE(al.tax_no, '') AS customer_ledger_tax_no,
                       d.doctor_name
                FROM sales_invoices si
                LEFT JOIN customers c ON c.id = si.customer_id
                LEFT JOIN account_ledgers al ON al.id = c.ledger_id
                LEFT JOIN doctors d ON d.id = si.doctor_id
                WHERE si.id = ?
                """,
                (invoice_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_invoice_items(invoice_id: int) -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT sii.*, i.item_name,
                       COALESCE(sii.cost_net_rate, sb.net_rate) AS net_rate,
                       COALESCE(sii.cost_purchase_rate, sb.purchase_rate) AS purchase_rate
                FROM sales_invoice_items sii
                LEFT JOIN items i ON i.id = sii.item_id
                LEFT JOIN stock_batches sb ON sb.id = sii.stock_batch_id
                WHERE sii.sales_invoice_id = ?
                ORDER BY sii.id
                """,
                (invoice_id,),
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def get_all_filtered(start_date: str = "", end_date: str = "",
                         customer_id: int | None = None) -> list[dict]:
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []
            if start_date:
                clauses.append("si.sale_date >= ?")
                params.append(start_date)
            if end_date:
                clauses.append("si.sale_date <= ?")
                params.append(end_date)
            if customer_id is not None:
                clauses.append("si.customer_id = ?")
                params.append(customer_id)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            cur = conn.execute(
                f"""
                SELECT si.*, c.customer_name, c.address, d.doctor_name
                FROM sales_invoices si
                LEFT JOIN customers c ON c.id = si.customer_id
                LEFT JOIN doctors d ON d.id = si.doctor_id
                {where}
                ORDER BY si.id DESC
                """,
                params,
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    @staticmethod
    def insert_invoice(*, bill_no: str | None, sale_date: str, sale_time: str,
                       sale_type: str, customer_id: int | None,
                       patient_name: str, doctor_id: int | None,
                       discount: float, paid_amount: float,
                       total_amount: float, round_off: float,
                       net_amount: float, remarks: str,
                       items: list[dict],
                       cn_amount: float = 0.0,
                       dr_amount: float = 0.0,
                       settlements: list[dict] | None = None,
                       taxable_amount: float | None = None,
                       cgst_amount: float | None = None,
                       sgst_amount: float | None = None,
                       igst_amount: float | None = None,
                       total_gst_amount: float | None = None,
                       cash_amount: float | None = None,
                       upi_amount: float | None = None,
                       card_amount: float | None = None,
                       credit_amount: float | None = None,
                       enforce_schedule_rules: bool = True,
                       is_composition: bool | None = None,
                       actor: dict | None = None,
                       reason: str = "",
                       allow_future_date: bool = False) -> int:
        """Insert sales invoice + items + stock deduction in a single transaction.

        Each dict in *items* must contain:
        item_id, stock_batch_id, pack_size, location, batch_no, expiry,
        mrp, sale_qty, discount_amount, amount.
        Returns the new invoice id.
        """
        raw_patient_name = patient_name
        patient_was_walkin = is_walkin_name(patient_name)
        pat = (patient_name or "").strip()
        patient_name = pat if pat else "WALKIN"

        if customer_id is None:
            from database.customer_dao import CustomerDAO
            customer_id = CustomerDAO.get_or_create_walkin()

        from database import financial_year as _fy

        raw_bno = None if bill_no is None else str(bill_no).strip()
        explicit_blank = (raw_bno == "") or (bill_no is None and patient_was_walkin)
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
                sale_date,
                module="SALES",
                action="NEW",
                actor=actor,
                cur=cur,
                allow_future_date=allow_future_date,
            )
            from database.gst_period_lock import assert_period_not_filed
            assert_period_not_filed(sale_date, action="create", cur=cur)

            inter_state = (
                False if eff_comp else _resolve_sale_inter_state(cur, customer_id)
            )
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_sale_items_and_gst(
                cur,
                items,
                inter_state=inter_state,
                discount=discount,
                total_amount=total_amount,
                net_amount=net_amount,
                taxable_amount=taxable_amount,
                cgst_amount=cgst_amount,
                sgst_amount=sgst_amount,
                igst_amount=igst_amount,
                total_gst_amount=total_gst_amount,
                is_composition=eff_comp,
            )

            if enforce_schedule_rules:
                validate_h1_nrx_sale_requirements(
                    items, customer_id, raw_patient_name, doctor_id, cur=cur
                )

            if any(v is not None for v in (cash_amount, upi_amount, card_amount, credit_amount)):
                split_amounts, resolved_paid, resolved_sale_type = resolve_invoice_split(
                    sale_type=sale_type,
                    net_amount=net_amount,
                    paid_amount=paid_amount,
                    has_named_customer=is_named_customer(cur, customer_id),
                    cash_amount=cash_amount,
                    upi_amount=upi_amount,
                    card_amount=card_amount,
                    credit_amount=credit_amount,
                )
            else:
                split_amounts = {
                    "cash_amount": None,
                    "upi_amount": None,
                    "card_amount": None,
                    "credit_amount": None,
                }
                resolved_paid = round(float(paid_amount or 0.0), 2)
                resolved_sale_type = str(sale_type or "Cash").strip() or "Cash"

            initial_bno = "" if explicit_blank else raw_bno
            if initial_bno and initial_bno.isdigit():
                fy_name = _fy.resolve_fy_name(cur, transaction_date=sale_date)
                if fy_name:
                    initial_bno = f"{fy_name}-{initial_bno}"

            def _do_insert(cand_bno: str) -> int:
                cur.execute(
                    """
                    INSERT INTO sales_invoices (
                        bill_no, sale_date, sale_time, sale_type,
                        customer_id, patient_name, doctor_id,
                        discount, paid_amount, total_amount, round_off,
                        cn_amount, dr_amount,
                        net_amount, is_composition, remarks,
                        taxable_amount, cgst_amount, sgst_amount,
                        igst_amount, total_gst_amount,
                        cash_amount, upi_amount, card_amount, credit_amount
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand_bno, sale_date, sale_time, resolved_sale_type,
                        customer_id, patient_name, doctor_id,
                        discount, resolved_paid, total_amount, round_off,
                        cn_amount, dr_amount,
                        net_amount, 1 if eff_comp else 0, remarks,
                        hdr_taxable, hdr_cgst, hdr_sgst,
                        hdr_igst, hdr_total_gst,
                        split_amounts["cash_amount"],
                        split_amounts["upi_amount"],
                        split_amounts["card_amount"],
                        split_amounts["credit_amount"],
                    ),
                )
                return cur.lastrowid

            bill_no, invoice_id = _fy.insert_with_number_retry(
                initial_number=initial_bno,
                generate_fn=lambda: SalesDAO.generate_next_bill_no(
                    cur=cur, transaction_date=sale_date
                ),
                insert_fn=_do_insert,
                column_name="bill_no",
                index_name="ux_sales_invoices_bill_no_nonblank",
                allow_blank=explicit_blank,
            )

            # Validate batch, snapshot cost, insert items, and deduct stock
            for item in prepared_items:
                cur.execute(
                    """
                    SELECT sb.id, sb.stock_qty, sb.expiry, sb.batch_no,
                           sb.net_rate, sb.purchase_rate,
                           COALESCE(sb.is_recalled, 0) AS is_recalled,
                           COALESCE(sb.recalled_reason, '') AS recalled_reason,
                           COALESCE(sb.recalled_at, '') AS recalled_at,
                           COALESCE(sb.recalled_by, '') AS recalled_by,
                           COALESCE(sb.is_quarantined, 0) AS is_quarantined,
                           COALESCE(i.item_name, '') AS item_name
                    FROM stock_batches sb
                    LEFT JOIN items i ON i.id = sb.item_id
                    WHERE sb.id = ?
                    """,
                    (item["stock_batch_id"],),
                )
                batch = cur.fetchone()
                if not batch:
                    raise ValueError(
                        f"Stock batch id {item['stock_batch_id']} not found."
                    )
                _raise_if_batch_recalled(batch, item.get("batch_no", ""))
                if batch["is_quarantined"]:
                    raise ValueError(
                        f"Batch {item['batch_no']} is quarantined and cannot be sold."
                    )
                if SalesDAO.is_expired(batch["expiry"] or ""):
                    raise ValueError(
                        f"Batch {item['batch_no']} expired on "
                        f"{batch['expiry']}; expired stock cannot be sold."
                    )
                if batch["stock_qty"] < item["sale_qty"]:
                    raise ValueError(
                        f"Insufficient stock for batch {item['batch_no']}. "
                        f"Available: {batch['stock_qty']}, Requested: {item['sale_qty']}"
                    )

                snap_net = float(batch["net_rate"]) if batch["net_rate"] is not None else None
                snap_purch = float(batch["purchase_rate"]) if batch["purchase_rate"] is not None else None

                cur.execute(
                    """
                    INSERT INTO sales_invoice_items (
                        sales_invoice_id, item_id, stock_batch_id,
                        pack_size, location, batch_no, expiry,
                        mrp, sale_qty, discount_amount, header_discount_share,
                        amount, hsn_code, gst_percent, taxable_amount, cgst_amount,
                        sgst_amount, igst_amount, cost_net_rate, cost_purchase_rate
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id, item["item_id"], item["stock_batch_id"],
                        item.get("pack_size", ""), item.get("location", ""),
                        item["batch_no"], item.get("expiry", ""),
                        item["mrp"], item["sale_qty"],
                        item.get("discount_amount", 0.0),
                        item.get("header_discount_share", 0.0),
                        item["amount"],
                        item.get("hsn_code", ""),
                        item["gst_percent"], item["taxable_amount"],
                        item["cgst_amount"], item["sgst_amount"],
                        item["igst_amount"], snap_net, snap_purch,
                    ),
                )
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty - ? WHERE id = ?",
                    (item["sale_qty"], item["stock_batch_id"]),
                )

            # Apply any credit note adjustments inside this transaction
            if settlements:
                from database.credit_note_dao import CreditNoteDAO
                CreditNoteDAO.settle_credit_notes(
                    settlements, invoice_id, cur=cur,
                    settlement_date=sale_date, settlement_time=sale_time
                )

            # Accounting posting joins THIS transaction (atomic with save).
            posting_engine.post_counter_sale(invoice_id, cur=cur)

            if date_check["is_backdated"] and date_check["effective_user"] is not None:
                record_backdated_audit(
                    module="SALES",
                    doc_id=invoice_id,
                    doc_no=bill_no,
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
    def update_invoice(*, invoice_id: int, bill_no: str, sale_date: str,
                       sale_time: str, sale_type: str,
                       customer_id: int | None, patient_name: str,
                       doctor_id: int | None, discount: float,
                       paid_amount: float, total_amount: float,
                       round_off: float, net_amount: float, remarks: str,
                       items: list[dict],
                       cn_amount: float = 0.0,
                       dr_amount: float = 0.0,
                       settlements: list[dict] | None = None,
                       taxable_amount: float | None = None,
                       cgst_amount: float | None = None,
                       sgst_amount: float | None = None,
                       igst_amount: float | None = None,
                       total_gst_amount: float | None = None,
                       cash_amount: float | None = None,
                       upi_amount: float | None = None,
                       card_amount: float | None = None,
                       credit_amount: float | None = None,
                       reason: str = "",
                       actor: dict | None = None,
                       enforce_schedule_rules: bool = True,
                       is_composition: bool | None = None,
                       allow_future_date: bool = False,
                       expected_version: int | None = None) -> str:
        """Update sale header/items, adjust stock, and repost accounting.

        Bill-number transitions:
            * Walk-in (blank bill_no) edited to a named patient -> assigns the
              next sequential bill number atomically inside the transaction.
            * Named bill edited back to walk-in (empty / WALKIN) -> clears
              ``bill_no`` to ``""`` and records a sequence high-water mark so
              the cleared number is never reused.
            * Named bill edited to the same or another real name -> keeps its
              existing ``bill_no`` unchanged.

        Runs in ONE transaction:
            1. Reverse the previous accounting posting (no-op if the
               sale was never posted).
            2. Reverse the previous stock deduction.
            3. Replace the item rows.
            4. Update the header (including any bill_no transition).
            5. Insert new items and deduct stock (same checks as
               insert_invoice).
            6. Post the updated accounting effect.
        Any failure rolls back everything (sale, stock, accounting).
        Returns the final stored ``bill_no``.
        """
        from database import financial_year as _fy

        raw_patient_name = patient_name
        pat = (patient_name or "").strip()
        new_is_walkin = is_walkin_name(pat)
        patient_name = pat if pat else "WALKIN"
        passed_bno = (bill_no or "").strip()

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")

            old_row = cur.execute(
                "SELECT bill_no, sale_date, net_amount, "
                "COALESCE(is_composition, 0) AS is_composition, "
                "COALESCE(version, 1) AS version "
                "FROM sales_invoices WHERE id = ?",
                (invoice_id,),
            ).fetchone()
            if expected_version is not None:
                if old_row is None or int(old_row["version"]) != int(expected_version):
                    raise ConcurrentEditError("Bill changed by another user, reopen bill")
            old_bill_no = str(old_row["bill_no"] or "").strip() if old_row else ""
            old_sale_date = str(old_row["sale_date"] or "").strip() if old_row else sale_date
            old_net_amount = float(old_row["net_amount"] or 0.0) if old_row else 0.0

            from database.date_lock import (
                record_backdated_audit,
                validate_transaction_date,
            )
            date_check = validate_transaction_date(
                sale_date,
                module="SALES",
                action="EDIT",
                old_date=old_sale_date if old_row is not None else None,
                actor=actor,
                cur=cur,
                allow_future_date=allow_future_date,
            )
            from database.gst_period_lock import assert_period_not_filed
            if old_row is not None:
                assert_period_not_filed(old_sale_date, action="edit", cur=cur)
            assert_period_not_filed(sale_date, action="edit", cur=cur)

            eff_comp = False

            needs_generate = False
            if new_is_walkin:
                final_bill_no = ""
                if old_bill_no:
                    _record_seq_hwm(cur, old_bill_no, transaction_date=old_sale_date)
            elif not old_bill_no:
                if passed_bno:
                    final_bill_no = passed_bno
                else:
                    final_bill_no = SalesDAO.generate_next_bill_no(
                        cur=cur, transaction_date=sale_date
                    )
                    needs_generate = True
            else:
                final_bill_no = passed_bno or old_bill_no

            inter_state = (
                False if eff_comp else _resolve_sale_inter_state(cur, customer_id)
            )
            prepared_items, (
                hdr_taxable,
                hdr_cgst,
                hdr_sgst,
                hdr_igst,
                hdr_total_gst,
            ) = _prepare_sale_items_and_gst(
                cur,
                items,
                inter_state=inter_state,
                discount=discount,
                total_amount=total_amount,
                net_amount=net_amount,
                taxable_amount=taxable_amount,
                cgst_amount=cgst_amount,
                sgst_amount=sgst_amount,
                igst_amount=igst_amount,
                total_gst_amount=total_gst_amount,
                is_composition=eff_comp,
            )

            if enforce_schedule_rules:
                validate_h1_nrx_sale_requirements(
                    items, customer_id, raw_patient_name, doctor_id, cur=cur
                )

            if any(v is not None for v in (cash_amount, upi_amount, card_amount, credit_amount)):
                split_amounts, resolved_paid, resolved_sale_type = resolve_invoice_split(
                    sale_type=sale_type,
                    net_amount=net_amount,
                    paid_amount=paid_amount,
                    has_named_customer=is_named_customer(cur, customer_id),
                    cash_amount=cash_amount,
                    upi_amount=upi_amount,
                    card_amount=card_amount,
                    credit_amount=credit_amount,
                )
            else:
                split_amounts = {
                    "cash_amount": None,
                    "upi_amount": None,
                    "card_amount": None,
                    "credit_amount": None,
                }
                resolved_paid = round(float(paid_amount or 0.0), 2)
                resolved_sale_type = str(sale_type or "Cash").strip() or "Cash"

            # Reverse previous accounting posting inside THIS transaction
            posting_engine.reverse(SOURCE_COUNTER_SALE, invoice_id, cur=cur)

            # Capture existing cost snapshots and reverse previous stock deduction
            cur.execute(
                "SELECT stock_batch_id, sale_qty, cost_net_rate, cost_purchase_rate "
                "FROM sales_invoice_items WHERE sales_invoice_id = ? ORDER BY id",
                (invoice_id,),
            )
            existing_snapshots: dict[int, list[tuple[float | None, float | None]]] = {}
            for old in cur.fetchall():
                bid = int(old["stock_batch_id"])
                existing_snapshots.setdefault(bid, []).append(
                    (old["cost_net_rate"], old["cost_purchase_rate"])
                )
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty + ? "
                    "WHERE id = ?",
                    (old["sale_qty"], old["stock_batch_id"]),
                )

            # Replace item rows
            cur.execute(
                "DELETE FROM sales_invoice_items WHERE sales_invoice_id = ?",
                (invoice_id,),
            )

            # Update header (retry with regenerated number if concurrently claimed)
            max_attempts = 5 if needs_generate else 1
            for attempt in range(max_attempts):
                if attempt > 0:
                    final_bill_no = SalesDAO.generate_next_bill_no(
                        cur=cur, transaction_date=sale_date
                    )
                try:
                    cur.execute(
                        """
                        UPDATE sales_invoices SET
                            bill_no = ?, sale_date = ?, sale_time = ?, sale_type = ?,
                            customer_id = ?, patient_name = ?, doctor_id = ?,
                            discount = ?, paid_amount = ?, total_amount = ?,
                            round_off = ?, cn_amount = ?, dr_amount = ?,
                            net_amount = ?, is_composition = ?, remarks = ?,
                            taxable_amount = ?, cgst_amount = ?, sgst_amount = ?,
                            igst_amount = ?, total_gst_amount = ?,
                            cash_amount = ?, upi_amount = ?,
                            card_amount = ?, credit_amount = ?,
                            version = COALESCE(version, 1) + 1
                        WHERE id = ?
                        """,
                        (
                            final_bill_no, sale_date, sale_time, resolved_sale_type,
                            customer_id, patient_name, doctor_id,
                            discount, resolved_paid, total_amount, round_off,
                            cn_amount, dr_amount,
                            net_amount, 1 if eff_comp else 0, remarks,
                            hdr_taxable, hdr_cgst, hdr_sgst,
                            hdr_igst, hdr_total_gst,
                            split_amounts["cash_amount"],
                            split_amounts["upi_amount"],
                            split_amounts["card_amount"],
                            split_amounts["credit_amount"],
                            invoice_id,
                        ),
                    )
                    break
                except sqlite3.IntegrityError as exc:
                    if (
                        needs_generate
                        and _fy.is_number_column_integrity_error(
                            exc, "bill_no", index_name="ux_sales_invoices_bill_no_nonblank"
                        )
                        and attempt + 1 < max_attempts
                    ):
                        continue
                    raise

            # Reverse and re-apply credit note settlements
            from database.credit_note_dao import CreditNoteDAO
            CreditNoteDAO.reverse_settlements_for_invoice(invoice_id, cur=cur)
            if settlements:
                CreditNoteDAO.settle_credit_notes(
                    settlements, invoice_id, cur=cur,
                    settlement_date=sale_date, settlement_time=sale_time
                )

            # Insert new items and deduct stock (same checks as insert)
            for item in prepared_items:
                cur.execute(
                    """
                    SELECT sb.id, sb.stock_qty, sb.expiry, sb.batch_no,
                           sb.net_rate, sb.purchase_rate,
                           COALESCE(sb.is_recalled, 0) AS is_recalled,
                           COALESCE(sb.recalled_reason, '') AS recalled_reason,
                           COALESCE(sb.recalled_at, '') AS recalled_at,
                           COALESCE(sb.recalled_by, '') AS recalled_by,
                           COALESCE(sb.is_quarantined, 0) AS is_quarantined,
                           COALESCE(i.item_name, '') AS item_name
                    FROM stock_batches sb
                    LEFT JOIN items i ON i.id = sb.item_id
                    WHERE sb.id = ?
                    """,
                    (item["stock_batch_id"],),
                )
                batch = cur.fetchone()
                if not batch:
                    raise ValueError(
                        f"Stock batch id {item['stock_batch_id']} not found."
                    )
                _raise_if_batch_recalled(batch, item.get("batch_no", ""))
                if batch["is_quarantined"]:
                    raise ValueError(
                        f"Batch {item['batch_no']} is quarantined and cannot be sold."
                    )
                if SalesDAO.is_expired(batch["expiry"] or ""):
                    raise ValueError(
                        f"Batch {item['batch_no']} expired on "
                        f"{batch['expiry']}; expired stock cannot be sold."
                    )
                if batch["stock_qty"] < item["sale_qty"]:
                    raise ValueError(
                        f"Insufficient stock for batch {item['batch_no']}. "
                        f"Available: {batch['stock_qty']}, Requested: {item['sale_qty']}"
                    )

                bid = int(item["stock_batch_id"])
                old_snaps = existing_snapshots.get(bid)
                if old_snaps:
                    prev_net, prev_purch = old_snaps.pop(0)
                    if item.get("cost_net_rate") is not None:
                        snap_net = float(item["cost_net_rate"])
                    elif prev_net is not None:
                        snap_net = float(prev_net)
                    else:
                        snap_net = float(batch["net_rate"]) if batch["net_rate"] is not None else None

                    if item.get("cost_purchase_rate") is not None:
                        snap_purch = float(item["cost_purchase_rate"])
                    elif prev_purch is not None:
                        snap_purch = float(prev_purch)
                    else:
                        snap_purch = float(batch["purchase_rate"]) if batch["purchase_rate"] is not None else None
                else:
                    snap_net = float(batch["net_rate"]) if batch["net_rate"] is not None else None
                    snap_purch = float(batch["purchase_rate"]) if batch["purchase_rate"] is not None else None

                cur.execute(
                    """
                    INSERT INTO sales_invoice_items (
                        sales_invoice_id, item_id, stock_batch_id,
                        pack_size, location, batch_no, expiry,
                        mrp, sale_qty, discount_amount, header_discount_share,
                        amount, hsn_code, gst_percent, taxable_amount, cgst_amount,
                        sgst_amount, igst_amount, cost_net_rate, cost_purchase_rate
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invoice_id, item["item_id"], item["stock_batch_id"],
                        item.get("pack_size", ""), item.get("location", ""),
                        item["batch_no"], item.get("expiry", ""),
                        item["mrp"], item["sale_qty"],
                        item.get("discount_amount", 0.0),
                        item.get("header_discount_share", 0.0),
                        item["amount"],
                        item.get("hsn_code", ""),
                        item["gst_percent"], item["taxable_amount"],
                        item["cgst_amount"], item["sgst_amount"],
                        item["igst_amount"], snap_net, snap_purch,
                    ),
                )
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty - ? WHERE id = ?",
                    (item["sale_qty"], item["stock_batch_id"]),
                )

            # Post the updated accounting effect inside THIS transaction
            posting_engine.post_counter_sale(invoice_id, cur=cur)

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="SALES",
                    doc_id=invoice_id,
                    doc_no=final_bill_no or old_bill_no,
                    action="EDIT",
                    old_amount=old_net_amount,
                    new_amount=float(net_amount or 0.0),
                    reason=reason,
                    actor=actor,
                    cur=cur,
                )
                if date_check["is_backdated"] and date_check["effective_user"] is not None:
                    record_backdated_audit(
                        module="SALES",
                        doc_id=invoice_id,
                        doc_no=final_bill_no or old_bill_no,
                        doc_date=date_check["date"],
                        action="EDIT",
                        amount=float(net_amount or 0.0),
                        old_amount=old_net_amount,
                        reason=reason,
                        actor=actor,
                        cur=cur,
                    )

            conn.commit()
            return final_bill_no
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def delete_invoice(
        invoice_id: int,
        *,
        reason: str = "",
        actor: dict | None = None,
    ) -> None:
        """Delete sales invoice, restore stock, and clean up empty batches."""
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
                "SELECT id, bill_no, sale_date, net_amount FROM sales_invoices WHERE id = ?",
                (invoice_id,),
            ).fetchone()

            if old_row is not None and old_row["sale_date"]:
                from database.date_lock import validate_transaction_date
                validate_transaction_date(
                    old_row["sale_date"],
                    module="SALES",
                    action="DELETE",
                    actor=actor,
                    cur=cur,
                )
            if old_row is not None:
                from database.gst_period_lock import assert_period_not_filed
                assert_period_not_filed(old_row["sale_date"], action="delete", cur=cur)

            # Restore stock for each item
            cur.execute(
                "SELECT stock_batch_id, sale_qty FROM sales_invoice_items WHERE sales_invoice_id = ?",
                (invoice_id,),
            )
            for old in cur.fetchall():
                cur.execute(
                    "UPDATE stock_batches SET stock_qty = stock_qty + ? WHERE id = ?",
                    (old["sale_qty"], old["stock_batch_id"]),
                )

            # Reverse credit note settlements linked to this invoice
            from database.credit_note_dao import CreditNoteDAO
            CreditNoteDAO.reverse_settlements_for_invoice(invoice_id, cur=cur)

            # Reverse the accounting posting inside THIS transaction so no
            # active accounting effect survives the deletion (no-op for
            # sales that were never posted).
            posting_engine.reverse(SOURCE_COUNTER_SALE, invoice_id, cur=cur)

            # Delete items
            cur.execute(
                "DELETE FROM sales_invoice_items WHERE sales_invoice_id = ?",
                (invoice_id,),
            )
            # Delete invoice
            cur.execute("DELETE FROM sales_invoices WHERE id = ?", (invoice_id,))

            if old_row is not None:
                from database.audit_log_dao import AuditLogDAO
                AuditLogDAO.record(
                    module="SALES",
                    doc_id=invoice_id,
                    doc_no=str(old_row["bill_no"] or ""),
                    action="DELETE",
                    old_amount=float(old_row["net_amount"] or 0.0),
                    new_amount=0.0,
                    reason=reason,
                    actor=actor,
                    cur=cur,
                )

            # NOTE: zero/negative stock batches are intentionally preserved:
            # historical sales/return rows reference them, negative balances
            # are legitimate exceptions, and depleted batches remain visible
            # in the Expiry Report / stock master for write-off.

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Stock batch helpers (for item selection in counter sale)
    # ------------------------------------------------------------------

    @staticmethod
    def get_stock_batches_for_item(item_id: int) -> list[dict]:
        """Return the batches an item can actually be sold from.

        A batch is offerable only when it holds stock **and** has not
        expired.  Expired stock is never offered for a new sale: it stays
        visible in the Expiry Report and the stock master so it can be
        written off, but it never reaches the Counter Sale batch list.

        Batches come back in expiry order (first-expiry-first-out), so
        keyboard selection (Down, Enter) and the batch popup always reach
        a batch that can actually be sold.
        """
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT sb.*, i.item_name, i.location
                FROM stock_batches sb
                LEFT JOIN items i ON i.id = sb.item_id
                WHERE sb.item_id = ? AND sb.stock_qty > 0 AND COALESCE(sb.is_quarantined, 0) = 0
                ORDER BY sb.expiry, sb.batch_no
                """,
                (item_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
        batches = [
            b for b in rows
            if not SalesDAO.is_expired(b.get("expiry") or "")
        ]
        batches.sort(
            key=lambda b: (b.get("expiry") or "", b.get("batch_no") or "")
        )
        return batches

    @staticmethod
    def get_all_stock_batches() -> list[dict]:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT sb.*, i.item_name, i.location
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
    def is_expired(expiry: str) -> bool:
        """Check migrated YYYY-MM-DD and legacy MM/YY expiry values."""
        if not expiry:
            return False
        value = expiry.strip()
        try:
            expiry_date = datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            try:
                month_text, year_text = value.split("/", 1)
                expiry_date = datetime(
                    2000 + int(year_text), int(month_text), 1
                ).date()
            except (ValueError, IndexError):
                return False
        return expiry_date < datetime.now().date()

    @staticmethod
    def get_total_stock_for_item(item_id: int) -> float:
        """Return total stock across all batches for an item."""
        conn = get_connection()
        try:
            cur = conn.execute(
                "SELECT COALESCE(SUM(stock_qty), 0) as total FROM stock_batches WHERE item_id = ?",
                (item_id,),
            )
            row = cur.fetchone()
            return float(row["total"]) if row else 0.0
        finally:
            conn.close()

    @staticmethod
    def get_batch_by_id(batch_id: int) -> dict | None:
        conn = get_connection()
        try:
            cur = conn.execute(
                "SELECT * FROM stock_batches WHERE id = ?", (batch_id,)
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_batch_by_item_and_batch_no(item_id: int, batch_no: str) -> dict | None:
        """Find a stock batch by item_id and batch_no."""
        conn = get_connection()
        try:
            cur = conn.execute(
                "SELECT * FROM stock_batches WHERE item_id = ? AND batch_no = ?",
                (item_id, batch_no),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    _SALE_DATE_ISO_SQL = (
        "CASE "
        "WHEN trim(si.sale_date) GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9][0-9][0-9]*' "
        "THEN substr(trim(si.sale_date), 7, 4) || '-' || substr(trim(si.sale_date), 4, 2) || '-' || substr(trim(si.sale_date), 1, 2) "
        "WHEN trim(si.sale_date) GLOB '[0-9][0-9]-[0-9][0-9]-[0-9][0-9][0-9][0-9]*' "
        "THEN substr(trim(si.sale_date), 7, 4) || '-' || substr(trim(si.sale_date), 4, 2) || '-' || substr(trim(si.sale_date), 1, 2) "
        "WHEN trim(si.sale_date) GLOB '[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]*' "
        "THEN substr(trim(si.sale_date), 1, 4) || '-' || substr(trim(si.sale_date), 6, 2) || '-' || substr(trim(si.sale_date), 9, 2) "
        "ELSE substr(trim(si.sale_date), 1, 10) "
        "END"
    )

    @staticmethod
    def _normalize_date_to_iso(value: str | None) -> str:
        """Normalize ISO (YYYY-MM-DD / datetime) or legacy (DD/MM/YYYY, DD-MM-YYYY) dates to YYYY-MM-DD."""
        raw = str(value or "").strip()
        if not raw:
            return ""
        date_part = raw.split("T", 1)[0].split(" ", 1)[0].strip()
        if len(date_part) == 10 and date_part[4] == "-" and date_part[7] == "-":
            return date_part
        for sep in ("/", "-"):
            parts = date_part.split(sep)
            if (
                len(parts) == 3
                and len(parts[2]) == 4
                and parts[0].isdigit()
                and parts[1].isdigit()
                and parts[2].isdigit()
            ):
                dd, mm, yyyy = parts
                return f"{yyyy}-{mm.zfill(2)}-{dd.zfill(2)}"
            if (
                len(parts) == 3
                and len(parts[0]) == 4
                and parts[0].isdigit()
                and parts[1].isdigit()
                and parts[2].isdigit()
            ):
                yyyy, mm, dd = parts
                return f"{yyyy}-{mm.zfill(2)}-{dd.zfill(2)}"
        return date_part[:10]

    @staticmethod
    def search_sales_history(
        *,
        patient_name: str = "",
        customer_name: str = "",
        customer_id: int | None = None,
        bill_no: str = "",
        start_date: str = "",
        end_date: str = "",
        doctor_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """Search sales history across financial years with pagination.

        The patient-name filter matches every word the operator types,
        anywhere in the stored name and in any order, so a full name works
        even when entered last-name-first (e.g. "GHADGE MIRA" finds
        "MRS MIRA GHADGE").

        Returns (rows, total_count).
        """
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []
            if patient_name and patient_name.strip():
                # One LIKE per typed word (AND): each word must appear in
                # the patient name, but the words need not be adjacent or
                # in the stored order. A single word behaves exactly as
                # the whole-string match.
                for word in patient_name.split():
                    clauses.append("si.patient_name LIKE ?")
                    params.append(f"%{word}%")
            if customer_id is not None:
                clauses.append("si.customer_id = ?")
                params.append(customer_id)
            elif customer_name and customer_name.strip():
                clauses.append("c.customer_name LIKE ?")
                params.append(f"{customer_name.strip()}%")
            if bill_no and bill_no.strip():
                clean_bno = bill_no.strip()
                if clean_bno.isdigit():
                    num_val = str(int(clean_bno))
                    numeric_patterns = [clean_bno, num_val]
                    like_patterns = [
                        f"%-{clean_bno}",
                        f"%-{clean_bno}#%",
                        f"%-{clean_bno}-S%",
                        f"%-{num_val}",
                        f"%-{num_val}#%",
                        f"%-{num_val}-S%",
                    ]
                    if len(num_val) < 4:
                        for pad_len in range(len(num_val) + 1, 5):
                            padded = num_val.zfill(pad_len)
                            like_patterns.extend([
                                f"%-{padded}",
                                f"%-{padded}#%",
                                f"%-{padded}-S%",
                            ])
                    exact_conds = []
                    seen_exact = set()
                    for p in numeric_patterns:
                        if p not in seen_exact:
                            seen_exact.add(p)
                            exact_conds.append("si.bill_no = ?")
                            params.append(p)
                    like_conds = []
                    seen_like = set()
                    for p in like_patterns:
                        if p not in seen_like:
                            seen_like.add(p)
                            like_conds.append("si.bill_no LIKE ?")
                            params.append(p)
                    clauses.append(f"({' OR '.join(exact_conds + like_conds)})")
                else:
                    clauses.append("si.bill_no LIKE ?")
                    params.append(f"{clean_bno}%")
            date_expr = SalesDAO._SALE_DATE_ISO_SQL
            start_iso = SalesDAO._normalize_date_to_iso(start_date)
            end_iso = SalesDAO._normalize_date_to_iso(end_date)
            if start_iso:
                clauses.append(f"{date_expr} >= ?")
                params.append(start_iso)
            if end_iso:
                clauses.append(f"{date_expr} <= ?")
                params.append(end_iso)
            if doctor_id is not None:
                clauses.append("si.doctor_id = ?")
                params.append(doctor_id)

            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

            count_cur = conn.execute(
                f"""
                SELECT COUNT(*)
                FROM sales_invoices si
                LEFT JOIN customers c ON c.id = si.customer_id
                {where}
                """,
                params,
            )
            total_count = count_cur.fetchone()[0]

            cur = conn.execute(
                f"""
                SELECT si.id, si.bill_no, si.sale_date, si.sale_time, si.sale_type,
                       si.customer_id, c.customer_name, si.patient_name,
                       si.doctor_id, d.doctor_name,
                       si.total_amount, si.discount, si.paid_amount,
                       si.round_off, si.net_amount, si.remarks
                FROM sales_invoices si
                LEFT JOIN customers c ON c.id = si.customer_id
                LEFT JOIN doctors d ON d.id = si.doctor_id
                {where}
                ORDER BY {date_expr} DESC, si.id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            )
            rows = [dict(r) for r in cur.fetchall()]
            return rows, total_count
        finally:
            conn.close()

    @staticmethod
    def get_matching_patient_names(search: str, limit: int = 25) -> list[str]:
        """Return distinct patient names matching the search text for autocomplete."""
        if not search or not search.strip():
            return []
        conn = get_connection()
        try:
            clean = search.strip()
            words = clean.split()
            clauses = ["patient_name IS NOT NULL", "patient_name != ''"]
            params = []
            for word in words:
                clauses.append("patient_name LIKE ?")
                params.append(f"%{word}%")
            where_sql = " AND ".join(clauses)
            sql = f"""
                SELECT DISTINCT patient_name
                FROM sales_invoices
                WHERE {where_sql}
                ORDER BY
                    CASE WHEN patient_name LIKE ? THEN 1
                         WHEN patient_name LIKE ? THEN 2
                         ELSE 3 END,
                    patient_name ASC
                LIMIT ?
            """
            params.extend([f"{clean}%", f"%{clean}%", limit])
            cur = conn.execute(sql, params)
            return [r[0] for r in cur.fetchall() if r[0]]
        finally:
            conn.close()

    @staticmethod
    def get_distinct_patient_names(search: str = "", limit: int = 50) -> list[str]:
        """Return distinct non-empty patient names for compact autocomplete."""
        if search and search.strip():
            return SalesDAO.get_matching_patient_names(search, limit=limit)
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                SELECT DISTINCT patient_name FROM sales_invoices
                WHERE patient_name IS NOT NULL AND patient_name != ''
                ORDER BY patient_name LIMIT ?
                """,
                (limit,),
            )
            return [r[0] for r in cur.fetchall() if r[0]]
        finally:
            conn.close()


    @staticmethod
    def search_patient_bill_history(
        *,
        bill_no: str = "",
        patient_name: str = "",
        start_date: str = "",
        end_date: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """Search patient bill history with item counts, doctors, and amounts.

        Allows finding previous sales bills by bill number (exact, prefixed,
        padded) and/or patient name (word-by-word matching in any order),
        with optional date range filtering.

        Returns (rows, total_count).
        """
        conn = get_connection()
        try:
            clauses: list[str] = []
            params: list = []

            if bill_no and bill_no.strip():
                clean_bno = bill_no.strip()
                if clean_bno.isdigit():
                    num_val = str(int(clean_bno))
                    numeric_patterns = [clean_bno, num_val]
                    like_patterns = [
                        f"%-{clean_bno}",
                        f"%-{clean_bno}#%",
                        f"%-{clean_bno}-S%",
                        f"%-{num_val}",
                        f"%-{num_val}#%",
                        f"%-{num_val}-S%",
                    ]
                    if len(num_val) < 4:
                        for pad_len in range(len(num_val) + 1, 5):
                            padded = num_val.zfill(pad_len)
                            like_patterns.extend([
                                f"%-{padded}",
                                f"%-{padded}#%",
                                f"%-{padded}-S%",
                            ])
                    exact_conds = []
                    seen_exact = set()
                    for p in numeric_patterns:
                        if p not in seen_exact:
                            seen_exact.add(p)
                            exact_conds.append("si.bill_no = ?")
                            params.append(p)
                    like_conds = []
                    seen_like = set()
                    for p in like_patterns:
                        if p not in seen_like:
                            seen_like.add(p)
                            like_conds.append("si.bill_no LIKE ?")
                            params.append(p)
                    clauses.append(f"({' OR '.join(exact_conds + like_conds)})")
                else:
                    clauses.append("si.bill_no LIKE ?")
                    params.append(f"{clean_bno}%")

            if patient_name and patient_name.strip():
                # One LIKE per typed word (AND): each word must appear in
                # the patient name, but the words need not be adjacent or
                # in the stored order. A single word behaves exactly as
                # the whole-string match.
                for word in patient_name.split():
                    clauses.append("si.patient_name LIKE ?")
                    params.append(f"%{word}%")

            date_expr = SalesDAO._SALE_DATE_ISO_SQL
            start_iso = SalesDAO._normalize_date_to_iso(start_date)
            end_iso = SalesDAO._normalize_date_to_iso(end_date)
            if start_iso:
                clauses.append(f"{date_expr} >= ?")
                params.append(start_iso)

            if end_iso:
                clauses.append(f"{date_expr} <= ?")
                params.append(end_iso)

            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

            count_cur = conn.execute(
                f"SELECT COUNT(*) FROM sales_invoices si {where}",
                params,
            )
            total_count = count_cur.fetchone()[0]

            cur = conn.execute(
                f"""
                SELECT si.id, si.bill_no, si.sale_date, si.sale_time,
                       COALESCE(NULLIF(TRIM(si.patient_name), ''), 'WALKIN') AS patient_name,
                       COALESCE(d.doctor_name, '') AS doctor_name,
                       COALESCE(si.total_amount, 0.0) AS total_amount,
                       COALESCE(si.discount, 0.0) AS discount,
                       COALESCE(si.paid_amount, 0.0) AS paid_amount,
                       COALESCE(si.round_off, 0.0) AS round_off,
                       COALESCE(si.net_amount, 0.0) AS net_amount,
                       COALESCE(si.remarks, '') AS remarks
                FROM sales_invoices si
                LEFT JOIN doctors d ON d.id = si.doctor_id
                {where}
                ORDER BY {date_expr} DESC, si.id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            )
            rows = [dict(r) for r in cur.fetchall()]

            if rows:
                ids = [r["id"] for r in rows]
                placeholders = ",".join("?" * len(ids))
                item_counts = dict(
                    conn.execute(
                        f"""
                        SELECT sales_invoice_id, COUNT(*)
                        FROM sales_invoice_items
                        WHERE sales_invoice_id IN ({placeholders})
                        GROUP BY sales_invoice_id
                        """,
                        ids,
                    ).fetchall()
                )
                for r in rows:
                    r["total_items"] = item_counts.get(r["id"], 0)
                    r["raw_bill_no"] = r.get("bill_no", "")
                    r["display_bill_no"] = SalesDAO.display_bill_no(
                        r.get("bill_no", ""),
                        patient_name=r.get("patient_name", ""),
                    )
            return rows, total_count
        finally:
            conn.close()

    @staticmethod
    def search_sales(*args, **kwargs):
        """Unified sales search alias for search_sales_history.
        Supports calling with positional argument or keyword arguments.
        """
        if args and "patient_name" not in kwargs:
            kwargs["patient_name"] = str(args[0])
        return SalesDAO.search_sales_history(**kwargs)

    @staticmethod
    def record_bill_printed(invoice_id: int) -> dict:
        """Increment print_count and stamp last_printed_at for a saved bill.

        Metadata-only update: never modifies amounts, stock, or accounting.
        """
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = get_connection()
        try:
            conn.execute(
                """
                UPDATE sales_invoices
                SET print_count = COALESCE(print_count, 0) + 1,
                    last_printed_at = ?
                WHERE id = ?
                """,
                (stamp, int(invoice_id)),
            )
            conn.commit()
            row = conn.execute(
                "SELECT id, bill_no, COALESCE(print_count, 0) AS print_count, "
                "COALESCE(last_printed_at, '') AS last_printed_at "
                "FROM sales_invoices WHERE id = ?",
                (int(invoice_id),),
            ).fetchone()
            return dict(row) if row else {}
        finally:
            conn.close()

    @staticmethod
    def is_bill_reprint(invoice_id: int) -> bool:
        """Return True when the saved invoice has already been printed at least once."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT COALESCE(print_count, 0) AS print_count "
                "FROM sales_invoices WHERE id = ?",
                (int(invoice_id),),
            ).fetchone()
            return bool(row and int(row["print_count"] or 0) >= 1)
        finally:
            conn.close()

    @staticmethod
    def search_patient_names(search: str, limit: int = 25) -> list[str]:
        """Alias for get_matching_patient_names."""
        return SalesDAO.get_matching_patient_names(search, limit=limit)


def record_bill_printed(invoice_id: int) -> dict:
    """Module-level helper to record a successful print of *invoice_id*."""
    return SalesDAO.record_bill_printed(invoice_id)


def is_bill_reprint(invoice_id: int) -> bool:
    """Module-level helper returning True if *invoice_id* has been printed before."""
    return SalesDAO.is_bill_reprint(invoice_id)

