"""Shared backdated / future bill lock, day-end close lock, and clock-drift helpers."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any

from database import auth
from database.audit_log_dao import AuditLogDAO
from database.connection import get_connection


class DateLockError(ValueError):
    """Base error raised when a transaction violates date or day-end locking rules."""


class FutureDateError(DateLockError):
    """Raised when a bill date is in the future (blocked for ALL users including Admin)."""


class BackdatedPermissionError(DateLockError, auth.PermissionDenied):
    """Raised when a non-admin user tries to save/edit a backdated bill."""


class DayEndClosedError(DateLockError):
    """Raised when attempting to create, edit, or delete on a closed Day End date."""


def today_iso() -> str:
    """Return the system's current local date as ``YYYY-MM-DD``."""
    return date.today().isoformat()


def normalize_iso_date(value: str | date | datetime | None) -> str:
    """Normalize a date string/object to ``YYYY-MM-DD`` or raise :class:`DateLockError`."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value or "").strip()
    if not raw:
        raise DateLockError("Transaction date is required (YYYY-MM-DD).")
    date_part = raw.split("T", 1)[0].split(" ", 1)[0].strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(date_part, fmt).date().isoformat()
        except ValueError:
            continue
    raise DateLockError(f"Invalid date format '{raw}'. Expected YYYY-MM-DD.")


def _safe_parse_iso_date(value: object) -> date | None:
    """Best-effort date parser for drift checks; returns None on blank/invalid input."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if not raw:
        return None
    date_part = raw.split("T", 1)[0].split(" ", 1)[0].strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return None


def _table_exists(conn_or_cur: sqlite3.Connection | sqlite3.Cursor, table: str) -> bool:
    row = conn_or_cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table,),
    ).fetchone()
    return row is not None


def ensure_day_end_schema(
    conn_or_cur: sqlite3.Connection | sqlite3.Cursor | None = None,
) -> None:
    """Idempotently create the ``day_end_closings`` table."""
    own = conn_or_cur is None
    conn = get_connection() if own else conn_or_cur
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS day_end_closings (
                business_date TEXT PRIMARY KEY,
                is_closed     INTEGER NOT NULL DEFAULT 1,
                closed_by     TEXT NOT NULL DEFAULT '',
                closed_at     TEXT NOT NULL DEFAULT '',
                close_note    TEXT NOT NULL DEFAULT '',
                unlocked_by   TEXT NOT NULL DEFAULT '',
                unlocked_at   TEXT NOT NULL DEFAULT '',
                unlock_reason TEXT NOT NULL DEFAULT ''
            )
            """
        )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def _effective_user(actor: dict[str, Any] | None = None) -> dict[str, Any] | None:
    return actor if actor is not None else getattr(auth.session, "user", None)


def _is_active_admin(user: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(user, dict)
        and user.get("is_active")
        and user.get("role") == auth.ROLE_ADMIN
    )


def _date_doc_id(iso_day: str) -> int:
    digits = iso_day.replace("-", "")
    return int(digits) if digits.isdigit() else 0


# ---------------------------------------------------------------------------
# Day-end closing / unlocking
# ---------------------------------------------------------------------------


def get_day_end_status(
    day: str | date | datetime,
    *,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Return closing record for *day*, or ``None`` if never closed (read-only)."""
    norm_day = normalize_iso_date(day)
    own = cur is None
    conn_or_cur = get_connection() if own else cur
    try:
        if not _table_exists(conn_or_cur, "day_end_closings"):
            return None
        row = conn_or_cur.execute(
            """
            SELECT business_date, is_closed, closed_by, closed_at, close_note,
                   unlocked_by, unlocked_at, unlock_reason
            FROM day_end_closings
            WHERE business_date = ?
            """,
            (norm_day,),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["is_closed"] = bool(data.get("is_closed"))
        return data
    finally:
        if own:
            conn_or_cur.close()


def is_date_closed(
    day: str | date | datetime | None,
    *,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
) -> bool:
    """Return True when *day* is currently marked closed in Day End (read-only)."""
    if not day:
        return False
    try:
        norm_day = normalize_iso_date(day)
    except DateLockError:
        return False
    status = get_day_end_status(norm_day, cur=cur)
    return bool(status and status["is_closed"])


def list_closed_dates() -> list[dict[str, Any]]:
    """Return all currently closed Day End dates (newest first)."""
    conn = get_connection()
    try:
        if not _table_exists(conn, "day_end_closings"):
            return []
        rows = conn.execute(
            """
            SELECT business_date, is_closed, closed_by, closed_at, close_note,
                   unlocked_by, unlocked_at, unlock_reason
            FROM day_end_closings
            WHERE is_closed = 1
            ORDER BY business_date DESC
            """
        ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["is_closed"] = bool(d.get("is_closed"))
            result.append(d)
        return result
    finally:
        conn.close()


def close_day_end(
    day: str | date | datetime,
    *,
    note: str = "",
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mark *day* closed in Day End and record the event in ``bill_audit_log``."""
    norm_day = normalize_iso_date(day)
    effective = _effective_user(actor)
    if effective is not None and not (isinstance(effective, dict) and effective.get("is_active")):
        raise auth.PermissionDenied("Active user required to close Day End.")
    user_name, _user_role = AuditLogDAO.resolve_actor(effective)
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean_note = str(note or "").strip()

    conn = get_connection()
    try:
        ensure_day_end_schema(conn)
        AuditLogDAO.ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute(
            """
            INSERT INTO day_end_closings (
                business_date, is_closed, closed_by, closed_at, close_note,
                unlocked_by, unlocked_at, unlock_reason
            ) VALUES (?, 1, ?, ?, ?, '', '', '')
            ON CONFLICT(business_date) DO UPDATE SET
                is_closed = 1,
                closed_by = excluded.closed_by,
                closed_at = excluded.closed_at,
                close_note = excluded.close_note
            """,
            (norm_day, user_name, now_ts, clean_note),
        )
        AuditLogDAO.record(
            module="DAY_END",
            doc_id=_date_doc_id(norm_day),
            doc_no=norm_day,
            action="DAY_END_CLOSE",
            old_amount=0.0,
            new_amount=0.0,
            reason=clean_note or f"Day End closed for {norm_day}",
            actor=effective,
            event_time=now_ts,
            cur=cur,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return get_day_end_status(norm_day) or {"business_date": norm_day, "is_closed": True}


def unlock_day_end(
    day: str | date | datetime,
    *,
    reason: str,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Admin-only unlock of a closed Day End date with mandatory reason and audit log."""
    norm_day = normalize_iso_date(day)
    effective = _effective_user(actor)
    if not _is_active_admin(effective):
        raise auth.PermissionDenied(
            "Owner (ADMIN) permission required to unlock a closed Day End date."
        )

    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise DateLockError(
            "A non-empty reason is mandatory to unlock a closed Day End date."
        )

    user_name, _user_role = AuditLogDAO.resolve_actor(effective)
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_connection()
    try:
        ensure_day_end_schema(conn)
        AuditLogDAO.ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        row = cur.execute(
            "SELECT is_closed FROM day_end_closings WHERE business_date = ?",
            (norm_day,),
        ).fetchone()
        if row is None or not bool(row["is_closed"]):
            raise DateLockError(f"Day End for {norm_day} is not closed.")

        cur.execute(
            """
            UPDATE day_end_closings
            SET is_closed = 0,
                unlocked_by = ?,
                unlocked_at = ?,
                unlock_reason = ?
            WHERE business_date = ?
            """,
            (user_name, now_ts, clean_reason, norm_day),
        )
        AuditLogDAO.record(
            module="DAY_END",
            doc_id=_date_doc_id(norm_day),
            doc_no=norm_day,
            action="DAY_END_UNLOCK",
            old_amount=0.0,
            new_amount=0.0,
            reason=clean_reason,
            actor=effective,
            event_time=now_ts,
            cur=cur,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return get_day_end_status(norm_day) or {"business_date": norm_day, "is_closed": False}


# ---------------------------------------------------------------------------
# Transaction date validation & backdated audit logging
# ---------------------------------------------------------------------------


def validate_transaction_date(
    doc_date: str | date | datetime,
    *,
    module: str,
    action: str = "NEW",
    old_date: str | date | datetime | None = None,
    actor: dict[str, Any] | None = None,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
    allow_future_date: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """Enforce day-end closed lock, future-date lock, and backdated admin lock.

    Returns ``{"date", "is_backdated", "is_future", "effective_user", "today"}``.
    """
    mod = str(module or "BILL").strip().upper()
    mod_label = "Sale" if mod == "SALES" else ("Purchase" if mod == "PURCHASE" else mod.title())
    act = str(action or "NEW").strip().upper()
    norm_date = normalize_iso_date(doc_date)
    norm_old = normalize_iso_date(old_date) if old_date else None
    ref_today = (today or date.today()).isoformat()
    effective = _effective_user(actor)

    # 1. Day-end closed date lock (blocks NEW, EDIT, and DELETE for ALL users)
    if is_date_closed(norm_date, cur=cur):
        raise DayEndClosedError(
            f"Day End is closed for {norm_date}. {mod_label} {act.lower()} is blocked. "
            f"An Admin must unlock {norm_date} in Day End first."
        )
    if norm_old and norm_old != norm_date and is_date_closed(norm_old, cur=cur):
        raise DayEndClosedError(
            f"Day End is closed for {norm_old}. {mod_label} {act.lower()} on a closed date "
            f"is blocked. An Admin must unlock {norm_old} in Day End first."
        )

    is_future = norm_date > ref_today
    is_backdated = norm_date < ref_today

    if act in ("NEW", "EDIT", "SAVE"):
        # 2. Future date lock (blocked for ALL users, including Admin!)
        if is_future and not allow_future_date:
            raise FutureDateError(
                f"Future date {norm_date} is not allowed for {mod_label} "
                f"(today is {ref_today}). Future-dated bills are blocked for all users."
            )

        # 3. Backdated bill lock (requires Admin when signed in; unauthenticated legacy tests allowed)
        if is_backdated and effective is not None and not _is_active_admin(effective):
            raise BackdatedPermissionError(
                f"Backdated {mod_label} ({norm_date} is before today {ref_today}) "
                f"requires Owner (ADMIN) permission."
            )

    return {
        "date": norm_date,
        "today": ref_today,
        "is_backdated": is_backdated,
        "is_future": is_future,
        "effective_user": effective,
    }


def record_backdated_audit(
    *,
    module: str,
    doc_id: int,
    doc_no: str,
    doc_date: str,
    action: str,
    amount: float,
    old_amount: float | None = None,
    reason: str = "",
    actor: dict[str, Any] | None = None,
    cur: sqlite3.Cursor | None = None,
    today: date | None = None,
) -> int:
    """Append an immutable ``BACKDATED_SAVE`` or ``BACKDATED_EDIT`` entry."""
    act_norm = str(action or "NEW").strip().upper()
    audit_action = "BACKDATED_EDIT" if act_norm in ("EDIT", "UPDATE") else "BACKDATED_SAVE"
    ref_today = (today or date.today()).isoformat()
    note = f"Backdated {audit_action.replace('BACKDATED_', '').lower()} for {doc_date} (today {ref_today})"
    clean_reason = str(reason or "").strip()
    if clean_reason:
        note = f"{note} — {clean_reason}"
    old_val = float(old_amount or 0.0) if audit_action == "BACKDATED_EDIT" else 0.0
    if cur is None:
        AuditLogDAO.ensure_schema()
    else:
        AuditLogDAO.ensure_schema(cur)
    return AuditLogDAO.record(
        module=module,
        doc_id=int(doc_id),
        doc_no=str(doc_no or ""),
        action=audit_action,
        old_amount=old_val,
        new_amount=float(amount or 0.0),
        reason=note,
        actor=actor,
        cur=cur,
    )


# ---------------------------------------------------------------------------
# System clock drift check (non-blocking warning)
# ---------------------------------------------------------------------------


def _latest_date_in_column(conn: sqlite3.Connection, table: str, column: str) -> date | None:
    if not _table_exists(conn, table):
        return None
    rows = conn.execute(
        f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL AND TRIM({column}) != ''"
    ).fetchall()
    latest: date | None = None
    for row in rows:
        parsed = _safe_parse_iso_date(row[0])
        if parsed is not None and (latest is None or parsed > latest):
            latest = parsed
    return latest


def check_system_date_drift(
    *,
    today: date | None = None,
    threshold_days: int = 1,
) -> dict[str, Any]:
    """Compare system date with the latest bill date (sale/purchase) in DB.

    Returns a non-blocking warning payload. Drift is flagged when
    ``abs((sys_date - latest_bill_date).days) > threshold_days``.
    """
    sys_date = today or date.today()
    conn = get_connection()
    try:
        latest_sale = _latest_date_in_column(conn, "sales_invoices", "sale_date")
        latest_purchase = _latest_date_in_column(conn, "purchase_invoices", "voucher_date")
    finally:
        conn.close()

    candidates = [d for d in (latest_sale, latest_purchase) if d is not None]
    if not candidates:
        return {
            "has_drift": False,
            "system_date": sys_date.isoformat(),
            "latest_sale_date": None,
            "latest_purchase_date": None,
            "latest_bill_date": None,
            "diff_days": 0,
            "abs_diff_days": 0,
            "message": "",
        }

    latest_bill = max(candidates)
    diff_days = (sys_date - latest_bill).days
    abs_diff = abs(diff_days)
    has_drift = abs_diff > int(threshold_days)

    message = ""
    if has_drift:
        direction = "ahead of" if diff_days > 0 else "behind"
        unit = "day" if abs_diff == 1 else "days"
        message = (
            f"System date check: PC date {sys_date.isoformat()} differs from "
            f"last bill date {latest_bill.isoformat()} by {abs_diff} {unit} "
            f"({direction} last bill). Please verify PC date/time. "
            f"(Non-blocking warning — billing remains active)"
        )

    return {
        "has_drift": has_drift,
        "system_date": sys_date.isoformat(),
        "latest_sale_date": latest_sale.isoformat() if latest_sale else None,
        "latest_purchase_date": latest_purchase.isoformat() if latest_purchase else None,
        "latest_bill_date": latest_bill.isoformat(),
        "diff_days": diff_days,
        "abs_diff_days": abs_diff,
        "message": message,
    }


__all__ = [
    "DateLockError",
    "FutureDateError",
    "BackdatedPermissionError",
    "DayEndClosedError",
    "today_iso",
    "normalize_iso_date",
    "ensure_day_end_schema",
    "get_day_end_status",
    "is_date_closed",
    "list_closed_dates",
    "close_day_end",
    "unlock_day_end",
    "validate_transaction_date",
    "record_backdated_audit",
    "check_system_date_drift",
]
