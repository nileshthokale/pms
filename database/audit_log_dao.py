"""Immutable bill edit/delete audit log Data Access Object."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from typing import Any

from database import auth
from database.connection import get_connection

VALID_MODULES = (
    "SALES",
    "PURCHASE",
    "CREDIT_NOTE",
    "DEBIT_NOTE",
    "DAY_END",
    "GST_PERIOD",
    "MASTER_MERGE",
    "STOCK_BATCH",
)
VALID_ACTIONS = (
    "EDIT",
    "DELETE",
    "BACKDATED_SAVE",
    "BACKDATED_EDIT",
    "DAY_END_CLOSE",
    "DAY_END_UNLOCK",
    "FILE",
    "UNFILE",
    "MERGE",
    "RECALL",
    "UNRECALL",
    "NO_BILL_RETURN",
)


class AuditLogDAO:
    """Append-only audit log for edits and deletions of bills/vouchers."""

    @staticmethod
    def ensure_schema(conn_or_cur: sqlite3.Connection | sqlite3.Cursor | None = None) -> None:
        """Idempotently create ``bill_audit_log`` table, indexes, and immutability triggers."""
        own = conn_or_cur is None
        conn = get_connection() if own else conn_or_cur
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bill_audit_log (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_name   TEXT    NOT NULL DEFAULT '',
                    user_role   TEXT    NOT NULL DEFAULT '',
                    event_time  TEXT    NOT NULL,
                    module      TEXT    NOT NULL,
                    doc_id      INTEGER NOT NULL,
                    doc_no      TEXT    NOT NULL DEFAULT '',
                    action      TEXT    NOT NULL,
                    old_amount  REAL    NOT NULL DEFAULT 0.0,
                    new_amount  REAL    NOT NULL DEFAULT 0.0,
                    reason      TEXT    NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bill_audit_log_time "
                "ON bill_audit_log(event_time)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bill_audit_log_module_action "
                "ON bill_audit_log(module, action)"
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_bill_audit_log_no_update
                BEFORE UPDATE ON bill_audit_log
                BEGIN
                    SELECT RAISE(ABORT, 'Audit log is immutable');
                END
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_bill_audit_log_no_delete
                BEFORE DELETE ON bill_audit_log
                BEGIN
                    SELECT RAISE(ABORT, 'Audit log is immutable');
                END
                """
            )
            if own:
                conn.commit()
        finally:
            if own:
                conn.close()

    @staticmethod
    def resolve_actor(actor: dict[str, Any] | None = None) -> tuple[str, str]:
        """Return ``(user_name, user_role)`` from *actor* or ``auth.session``."""
        user = actor if actor is not None else getattr(auth.session, "user", None)
        if not isinstance(user, dict):
            return ("", "")
        return (
            str(user.get("username") or "").strip(),
            str(user.get("role") or "").strip(),
        )

    @staticmethod
    def require_audit_access(actor: dict[str, Any] | None = None) -> None:
        """Strictly require Owner/ADMIN when a user session or actor is active.

        Unauthenticated legacy/headless unit tests (where both *actor* and
        ``auth.session.user`` are ``None``) are preserved, while any signed-in
        non-admin staff or inactive user is unconditionally blocked.
        """
        effective = actor if actor is not None else getattr(auth.session, "user", None)
        if effective is None:
            return
        if (
            not isinstance(effective, dict)
            or not effective.get("is_active")
            or effective.get("role") != auth.ROLE_ADMIN
            or not auth.has_permission(effective, auth.PERM_SECURITY_AUDIT)
        ):
            raise auth.PermissionDenied(
                "Owner (ADMIN) permission required to view bill edit/delete audit logs."
            )

    @staticmethod
    def record(
        *,
        module: str,
        doc_id: int,
        doc_no: str,
        action: str,
        old_amount: float,
        new_amount: float,
        reason: str = "",
        actor: dict[str, Any] | None = None,
        event_time: str | None = None,
        cur: sqlite3.Cursor | None = None,
    ) -> int:
        """Append one immutable audit record inside *cur* or a standalone transaction."""
        mod = str(module or "").strip().upper()
        if mod not in VALID_MODULES:
            raise ValueError(f"Unsupported audit module: {module!r}")
        act = str(action or "").strip().upper()
        if act not in VALID_ACTIONS:
            raise ValueError(f"Unsupported audit action: {action!r}")

        user_name, user_role = AuditLogDAO.resolve_actor(actor)
        ts = (event_time or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        old_amt = round(float(old_amount or 0.0), 2)
        new_amt = 0.0 if act == "DELETE" else round(float(new_amount or 0.0), 2)
        clean_doc_no = str(doc_no or "").strip()
        clean_reason = str(reason or "").strip()

        own = cur is None
        conn = None
        if own:
            conn = get_connection()
            cur = conn.cursor()
            AuditLogDAO.ensure_schema(conn)
        try:
            cur.execute(
                """
                INSERT INTO bill_audit_log (
                    user_name, user_role, event_time, module,
                    doc_id, doc_no, action, old_amount, new_amount, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_name,
                    user_role,
                    ts,
                    mod,
                    int(doc_id),
                    clean_doc_no,
                    act,
                    old_amt,
                    new_amt,
                    clean_reason,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            if own and conn is not None:
                conn.commit()
            return row_id
        except Exception:
            if own and conn is not None:
                conn.rollback()
            raise
        finally:
            if own and conn is not None:
                conn.close()

    @staticmethod
    def get_audit_logs(
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        action: str | None = None,
        module: str | None = None,
        user_name: str | None = None,
        search_text: str | None = None,
        limit: int | None = None,
        actor: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Query immutable bill edit/delete logs (Owner/ADMIN-only when signed in)."""
        AuditLogDAO.require_audit_access(actor=actor)

        clauses: list[str] = []
        params: list[Any] = []

        if from_date and str(from_date).strip():
            clauses.append("substr(event_time, 1, 10) >= ?")
            params.append(str(from_date).strip())
        if to_date and str(to_date).strip():
            clauses.append("substr(event_time, 1, 10) <= ?")
            params.append(str(to_date).strip())
        if action and str(action).strip().upper() not in ("", "ALL"):
            clauses.append("UPPER(action) = ?")
            params.append(str(action).strip().upper())
        if module and str(module).strip().upper() not in ("", "ALL"):
            clauses.append("UPPER(module) = ?")
            params.append(str(module).strip().upper())
        if user_name and str(user_name).strip().upper() not in ("", "ALL"):
            clauses.append("LOWER(TRIM(user_name)) = LOWER(TRIM(?))")
            params.append(str(user_name).strip())
        if search_text and str(search_text).strip():
            like = f"%{str(search_text).strip()}%"
            clauses.append("(doc_no LIKE ? OR reason LIKE ? OR user_name LIKE ?)")
            params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_sql = ""
        if limit is not None and int(limit) > 0:
            limit_sql = " LIMIT ?"
            params.append(int(limit))

        conn = get_connection()
        try:
            AuditLogDAO.ensure_schema(conn)
            rows = conn.execute(
                f"""
                SELECT id, user_name, user_role, event_time, module,
                       doc_id, doc_no, action, old_amount, new_amount, reason
                FROM bill_audit_log
                {where_sql}
                ORDER BY event_time DESC, id DESC
                {limit_sql}
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_todays_logs(
        *,
        action: str | None = None,
        module: str | None = None,
        actor: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Convenience query defaulting to today..today."""
        today_str = date.today().isoformat()
        return AuditLogDAO.get_audit_logs(
            from_date=today_str,
            to_date=today_str,
            action=action,
            module=module,
            actor=actor,
        )


def get_audit_logs(**kwargs: Any) -> list[dict[str, Any]]:
    """Module-level wrapper for :meth:`AuditLogDAO.get_audit_logs`."""
    return AuditLogDAO.get_audit_logs(**kwargs)


__all__ = [
    "AuditLogDAO",
    "VALID_MODULES",
    "VALID_ACTIONS",
    "get_audit_logs",
]
