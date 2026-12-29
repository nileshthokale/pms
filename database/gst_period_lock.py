"""GST Filed Period Lock — prevents edits/deletes/backdated entries in filed months.

Each month is tracked by ``period_ym`` (``YYYY-MM``) in ``gst_filed_periods``
with status ``FILED`` or ``UNFILED``. Only Owner/ADMIN users may mark a period
Filed or Unfile it (with a mandatory non-empty reason); every transition is
appended to the immutable ``bill_audit_log`` table.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from typing import Any

from database import auth
from database.audit_log_dao import AuditLogDAO
from database.connection import get_connection

STATUS_FILED = "FILED"
STATUS_UNFILED = "UNFILED"
VALID_STATUSES = (STATUS_FILED, STATUS_UNFILED)

_PERIOD_YM_RE = re.compile(r"^(\d{4})-(\d{2})$")
_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_DMY_DATE_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})")


class GstPeriodLockedError(ValueError):
    """Raised when an operation targets a GST period marked as Filed."""

    def __init__(
        self,
        message: str,
        *,
        period_ym: str = "",
        action: str = "",
    ):
        super().__init__(message)
        self.period_ym = period_ym
        self.action = action


def _locked_message(period_ym: str) -> str:
    return (
        f"GST period {period_ym} is marked Filed. Edit/delete is locked — "
        "record adjustments via Credit/Debit Note in the current open month."
    )


def ensure_schema(conn_or_cur: sqlite3.Connection | sqlite3.Cursor | None = None) -> None:
    """Idempotently create ``gst_filed_periods`` table and index."""
    own = conn_or_cur is None
    conn = get_connection() if own else conn_or_cur
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gst_filed_periods (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                period_ym     TEXT    NOT NULL UNIQUE,
                status        TEXT    NOT NULL DEFAULT 'UNFILED'
                              CHECK(status IN ('FILED', 'UNFILED')),
                filed_by      TEXT    NOT NULL DEFAULT '',
                filed_at      TEXT    NOT NULL DEFAULT '',
                unfiled_by    TEXT    NOT NULL DEFAULT '',
                unfiled_at    TEXT    NOT NULL DEFAULT '',
                unfile_reason TEXT    NOT NULL DEFAULT '',
                notes         TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gst_filed_periods_status "
            "ON gst_filed_periods(status)"
        )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def normalize_period_ym(period_ym: str | None) -> str:
    """Validate and normalize a ``YYYY-MM`` GST period key."""
    raw = str(period_ym or "").strip()
    m = _PERIOD_YM_RE.match(raw)
    if not m:
        raise ValueError(f"Invalid GST period {period_ym!r}. Expected format YYYY-MM.")
    year = int(m.group(1))
    month = int(m.group(2))
    if year < 1900 or year > 9999 or month < 1 or month > 12:
        raise ValueError(f"Invalid GST period {period_ym!r}. Month must be 01-12.")
    return f"{year:04d}-{month:02d}"


def extract_period_ym(date_value: str | None) -> str:
    """Extract ``YYYY-MM`` from an ISO/DMY date string or ``YYYY-MM`` value."""
    raw = str(date_value or "").strip()
    if not raw:
        return ""
    date_part = raw.split("T", 1)[0].split(" ", 1)[0].strip()

    m = _PERIOD_YM_RE.match(date_part)
    if m:
        month = int(m.group(2))
        return f"{m.group(1)}-{m.group(2)}" if 1 <= month <= 12 else ""

    m = _ISO_DATE_RE.match(date_part)
    if m:
        year = int(m.group(1))
        month = int(m.group(2))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
        return ""

    m = _DMY_DATE_RE.match(date_part)
    if m:
        month = int(m.group(2))
        year = int(m.group(3))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}"
        return ""

    return ""


def _require_admin(
    actor: dict[str, Any] | None = None,
    *,
    action: str = "manage GST filed periods",
) -> tuple[dict[str, Any], str]:
    effective = actor if actor is not None else getattr(auth.session, "user", None)
    if (
        not isinstance(effective, dict)
        or not effective.get("is_active")
        or effective.get("role") != auth.ROLE_ADMIN
    ):
        raise auth.PermissionDenied(f"Owner (ADMIN) permission required to {action}.")
    username = str(effective.get("username") or "").strip() or auth.ROLE_ADMIN
    return effective, username


def _empty_period(period_ym: str) -> dict[str, Any]:
    return {
        "id": None,
        "period_ym": period_ym,
        "status": STATUS_UNFILED,
        "filed_by": "",
        "filed_at": "",
        "unfiled_by": "",
        "unfiled_at": "",
        "unfile_reason": "",
        "notes": "",
    }


def get_period_status(
    period_ym: str,
    *,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Return the persisted row for *period_ym* or an ``UNFILED`` default dict."""
    ym = normalize_period_ym(period_ym)
    own = cur is None
    conn = get_connection() if own else cur
    try:
        try:
            row = conn.execute(
                """
                SELECT id, period_ym, status, filed_by, filed_at,
                       unfiled_by, unfiled_at, unfile_reason, notes
                FROM gst_filed_periods
                WHERE period_ym = ?
                """,
                (ym,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return _empty_period(ym)
            raise
        return dict(row) if row is not None else _empty_period(ym)
    finally:
        if own:
            conn.close()


def list_periods(*, filed_only: bool = False) -> list[dict[str, Any]]:
    """Return all tracked GST periods ordered newest first."""
    conn = get_connection()
    try:
        ensure_schema(conn)
        if filed_only:
            rows = conn.execute(
                """
                SELECT id, period_ym, status, filed_by, filed_at,
                       unfiled_by, unfiled_at, unfile_reason, notes
                FROM gst_filed_periods
                WHERE status = ?
                ORDER BY period_ym DESC
                """,
                (STATUS_FILED,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, period_ym, status, filed_by, filed_at,
                       unfiled_by, unfiled_at, unfile_reason, notes
                FROM gst_filed_periods
                ORDER BY period_ym DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def is_period_filed(
    period_ym: str,
    *,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
) -> bool:
    """Return True if *period_ym* (``YYYY-MM``) is currently marked ``FILED``."""
    ym = extract_period_ym(period_ym)
    if not ym:
        return False
    status = get_period_status(ym, cur=cur)
    return str(status.get("status") or "").upper() == STATUS_FILED


def is_date_in_filed_period(
    iso_date: str | None,
    *,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
) -> bool:
    """Return True if *iso_date* falls inside a GST period marked ``FILED``."""
    ym = extract_period_ym(iso_date)
    if not ym:
        return False
    return is_period_filed(ym, cur=cur)


def assert_period_not_filed(
    iso_date: str | None,
    action: str = "modify",
    *,
    cur: sqlite3.Cursor | sqlite3.Connection | None = None,
) -> None:
    """Raise :class:`GstPeriodLockedError` if *iso_date* is inside a ``FILED`` month."""
    ym = extract_period_ym(iso_date)
    if not ym:
        return
    if is_period_filed(ym, cur=cur):
        raise GstPeriodLockedError(
            _locked_message(ym),
            period_ym=ym,
            action=action,
        )


def mark_period_filed(
    period_ym: str,
    actor: dict[str, Any] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Mark ``period_ym`` (``YYYY-MM``) as ``FILED``. ADMIN only.

    Persists ``filed_by`` / ``filed_at`` / ``notes`` and writes an immutable
    entry in ``bill_audit_log``.
    """
    effective_actor, username = _require_admin(
        actor, action="mark a GST period as Filed"
    )
    ym = normalize_period_ym(period_ym)
    clean_notes = str(notes or "").strip()
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_connection()
    try:
        ensure_schema(conn)
        AuditLogDAO.ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        existing = cur.execute(
            "SELECT id, status FROM gst_filed_periods WHERE period_ym = ?",
            (ym,),
        ).fetchone()
        if existing is not None:
            row_id = int(existing["id"])
            cur.execute(
                """
                UPDATE gst_filed_periods
                SET status = ?, filed_by = ?, filed_at = ?, notes = ?
                WHERE id = ?
                """,
                (STATUS_FILED, username, now_ts, clean_notes, row_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO gst_filed_periods (
                    period_ym, status, filed_by, filed_at, notes
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (ym, STATUS_FILED, username, now_ts, clean_notes),
            )
            row_id = int(cur.lastrowid or 0)

        audit_reason = clean_notes or f"GST period {ym} marked Filed"
        AuditLogDAO.record(
            module="GST_PERIOD",
            doc_id=row_id,
            doc_no=ym,
            action="FILE",
            old_amount=0.0,
            new_amount=0.0,
            reason=audit_reason,
            actor=effective_actor,
            event_time=now_ts,
            cur=cur,
        )

        row = cur.execute(
            """
            SELECT id, period_ym, status, filed_by, filed_at,
                   unfiled_by, unfiled_at, unfile_reason, notes
            FROM gst_filed_periods
            WHERE id = ?
            """,
            (row_id,),
        ).fetchone()
        conn.commit()
        return dict(row) if row is not None else _empty_period(ym)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def unfile_period(
    period_ym: str,
    reason: str,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Re-open a ``FILED`` GST period with a mandatory reason. ADMIN only.

    Persists ``unfiled_by`` / ``unfiled_at`` / ``unfile_reason`` and writes an
    immutable entry in ``bill_audit_log``.
    """
    effective_actor, username = _require_admin(
        actor, action="unfile a GST period"
    )
    ym = normalize_period_ym(period_ym)
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise ValueError("A non-empty reason is mandatory to unfile a GST period.")
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_connection()
    try:
        ensure_schema(conn)
        AuditLogDAO.ensure_schema(conn)
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        existing = cur.execute(
            "SELECT id, status FROM gst_filed_periods WHERE period_ym = ?",
            (ym,),
        ).fetchone()
        if existing is None or str(existing["status"] or "").upper() != STATUS_FILED:
            raise ValueError(f"GST period {ym} is not currently marked Filed.")

        row_id = int(existing["id"])
        cur.execute(
            """
            UPDATE gst_filed_periods
            SET status = ?, unfiled_by = ?, unfiled_at = ?, unfile_reason = ?
            WHERE id = ?
            """,
            (STATUS_UNFILED, username, now_ts, clean_reason, row_id),
        )

        AuditLogDAO.record(
            module="GST_PERIOD",
            doc_id=row_id,
            doc_no=ym,
            action="UNFILE",
            old_amount=0.0,
            new_amount=0.0,
            reason=clean_reason,
            actor=effective_actor,
            event_time=now_ts,
            cur=cur,
        )

        row = cur.execute(
            """
            SELECT id, period_ym, status, filed_by, filed_at,
                   unfiled_by, unfiled_at, unfile_reason, notes
            FROM gst_filed_periods
            WHERE id = ?
            """,
            (row_id,),
        ).fetchone()
        conn.commit()
        return dict(row) if row is not None else _empty_period(ym)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


__all__ = [
    "STATUS_FILED",
    "STATUS_UNFILED",
    "VALID_STATUSES",
    "GstPeriodLockedError",
    "ensure_schema",
    "normalize_period_ym",
    "extract_period_ym",
    "get_period_status",
    "list_periods",
    "is_period_filed",
    "is_date_in_filed_period",
    "assert_period_not_filed",
    "mark_period_filed",
    "unfile_period",
]
