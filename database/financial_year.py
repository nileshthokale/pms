"""Centralized financial-year configuration for the SQLite application."""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from database.connection import get_connection


class FinancialYearError(ValueError):
    """Raised when a financial-year operation is invalid."""


_ACTIVE_FY_LISTENERS: list[Callable[[dict[str, Any]], None]] = []
_PENDING_ROLLOVER_NOTIFICATIONS: list[str] = []
_PENDING_ROLLOVER_ERRORS: list[str] = []


def financial_year_for_date(d: date | datetime | str | None = None) -> dict[str, str]:
    """Return the Indian financial year (Apr 1 - Mar 31) containing date ``d``."""
    if d is None:
        point = date.today()
    elif isinstance(d, datetime):
        point = d.date()
    elif isinstance(d, str):
        point = _parse(d)
    elif isinstance(d, date):
        point = d
    else:
        raise FinancialYearError("Dates must use YYYY-MM-DD format.")
    start_year = point.year if point.month >= 4 else point.year - 1
    end_year = start_year + 1
    return {
        "name": f"{start_year}-{end_year}",
        "start_date": f"{start_year}-04-01",
        "end_date": f"{end_year}-03-31",
    }


def register_active_fy_listener(callback: Callable[[dict[str, Any]], None]) -> None:
    """Register a callback invoked whenever the active financial year changes."""
    if callback not in _ACTIVE_FY_LISTENERS:
        _ACTIVE_FY_LISTENERS.append(callback)


def unregister_active_fy_listener(callback: Callable[[dict[str, Any]], None]) -> None:
    """Unregister an active financial year listener."""
    if callback in _ACTIVE_FY_LISTENERS:
        _ACTIVE_FY_LISTENERS.remove(callback)


def _notify_active_fy_changed(fy: dict[str, Any] | None) -> None:
    if not fy:
        return
    for callback in list(_ACTIVE_FY_LISTENERS):
        try:
            callback(dict(fy))
        except Exception:
            pass


def consume_rollover_notifications() -> list[str]:
    """Return and clear pending one-time FY rollover notifications."""
    items = list(_PENDING_ROLLOVER_NOTIFICATIONS)
    _PENDING_ROLLOVER_NOTIFICATIONS.clear()
    return items


def consume_rollover_errors() -> list[str]:
    """Return and clear pending FY rollover backup error messages."""
    items = list(_PENDING_ROLLOVER_ERRORS)
    _PENDING_ROLLOVER_ERRORS.clear()
    return items


def create_pre_fy_switch_backup(
    target_name: str, *, from_name: str | None = None
) -> dict[str, Any]:
    """Create and verify an online database backup before switching the active FY."""
    from database.connection import get_db_path
    from database import backup_restore

    db_path = get_db_path()
    backup_dir = os.path.join(os.path.dirname(os.path.abspath(db_path)), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    safe_target = "".join(
        ch if ch.isalnum() or ch in "-_" else "_"
        for ch in str(target_name or "fy")
    )
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_path = os.path.join(backup_dir, f"pharmacy_pre_fy_{safe_target}_{stamp}.db")
    info = backup_restore.create_backup(dest_path, record_last=False)
    if isinstance(info, dict) and info.get("path"):
        validation = backup_restore.validate_backup(info["path"])
        if not validation.get("valid"):
            raise FinancialYearError(
                f"Pre-switch backup verification failed: {validation.get('reason') or 'invalid backup'}"
            )
    return info


def _parse(value: str) -> date:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise FinancialYearError("Dates must use YYYY-MM-DD format.") from exc


def validate_financial_year(name: str, start_date: str, end_date: str, *, conn=None, exclude_id: int | None = None) -> dict[str, str]:
    name = str(name or "").strip()
    start = _parse(start_date)
    end = _parse(end_date)
    if not name:
        raise FinancialYearError("Financial year name is required.")
    if start >= end:
        raise FinancialYearError("Financial year start date must be before end date.")
    own = conn is None
    conn = conn or get_connection()
    try:
        clauses = ["NOT (end_date < ? OR start_date > ?)"]
        params: list[Any] = [start.isoformat(), end.isoformat()]
        if exclude_id is not None:
            clauses.append("id != ?"); params.append(exclude_id)
        overlap = conn.execute(f"SELECT name FROM financial_years WHERE {' AND '.join(clauses)}", params).fetchone()
        if overlap:
            raise FinancialYearError(f"Financial year overlaps existing year: {overlap['name']}.")
        duplicate = conn.execute("SELECT 1 FROM financial_years WHERE name = ?", (name,)).fetchone()
        if duplicate and exclude_id is None:
            raise FinancialYearError("Financial year name already exists.")
        return {"name": name, "start_date": start.isoformat(), "end_date": end.isoformat()}
    finally:
        if own:
            conn.close()


def ensure_financial_year_schema() -> None:
    conn = get_connection()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS financial_years (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_financial_year_active ON financial_years(is_active) WHERE is_active = 1")
        je_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_entries'"
        ).fetchone()
        if je_tbl:
            je_cols = {r[1] for r in conn.execute("PRAGMA table_info(journal_entries)").fetchall()}
            if "is_closing" not in je_cols:
                conn.execute(
                    "ALTER TABLE journal_entries ADD COLUMN is_closing INTEGER NOT NULL DEFAULT 0"
                )
            if "closing_fy_id" not in je_cols:
                conn.execute(
                    "ALTER TABLE journal_entries ADD COLUMN closing_fy_id INTEGER"
                )
        conn.commit()
    finally:
        conn.close()


def create_financial_year(name: str, start_date: str, end_date: str, *, activate: bool = False, actor=None) -> dict[str, Any]:
    ensure_financial_year_schema()
    if actor is not None:
        from database.auth import PERM_FINANCIAL_YEAR_MANAGEMENT, PermissionDenied, has_permission
        if not has_permission(actor, PERM_FINANCIAL_YEAR_MANAGEMENT):
            raise PermissionDenied("Permission required: financial_year_management")
    conn = get_connection()
    try:
        values = validate_financial_year(name, start_date, end_date, conn=conn)
        prior_active = (
            conn.execute("SELECT * FROM financial_years WHERE is_active = 1").fetchone()
            if activate
            else None
        )
        if activate and prior_active is not None:
            try:
                create_pre_fy_switch_backup(
                    values["name"], from_name=prior_active["name"]
                )
            except Exception as exc:
                raise FinancialYearError(
                    f"Pre-switch backup failed; financial year switch aborted: {exc}"
                ) from exc
        if activate:
            conn.execute("UPDATE financial_years SET is_active = 0")
        cursor = conn.execute("INSERT INTO financial_years (name, start_date, end_date, is_active, created_at) VALUES (?, ?, ?, ?, ?)", (values["name"], values["start_date"], values["end_date"], int(activate), datetime.now(timezone.utc).isoformat()))
        conn.commit()
        created = get_financial_year_by_id(cursor.lastrowid)
        if activate and created:
            _notify_active_fy_changed(created)
        return created
    except Exception:
        conn.rollback(); raise
    finally:
        conn.close()


def get_financial_years() -> list[dict[str, Any]]:
    ensure_financial_year_schema()
    conn = get_connection()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM financial_years ORDER BY start_date").fetchall()]
    finally:
        conn.close()


def get_financial_year_by_id(year_id: int) -> dict[str, Any] | None:
    ensure_financial_year_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM financial_years WHERE id = ?", (year_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_active_financial_year() -> dict[str, Any] | None:
    ensure_financial_year_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM financial_years WHERE is_active = 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def ensure_default_financial_year(
    today: date | datetime | str | None = None,
    *,
    auto_rollover: bool = True,
) -> dict[str, Any]:
    ensure_financial_year_schema()
    if today is None:
        today_date = date.today()
    elif isinstance(today, datetime):
        today_date = today.date()
    elif isinstance(today, str):
        today_date = _parse(today)
    elif isinstance(today, date):
        today_date = today
    else:
        raise FinancialYearError("Dates must use YYYY-MM-DD format.")

    active = get_active_financial_year()
    if not active:
        years = get_financial_years()
        if years:
            if not auto_rollover:
                return set_active_financial_year(years[0]["id"], verify_backup=False)
            matching = next(
                (
                    y
                    for y in years
                    if _parse(y["start_date"]) <= today_date <= _parse(y["end_date"])
                ),
                None,
            )
            if matching is not None:
                return set_active_financial_year(matching["id"], verify_backup=False)
            active = set_active_financial_year(years[-1]["id"], verify_backup=False)
        else:
            spec = financial_year_for_date(today_date)
            return create_financial_year(
                spec["name"], spec["start_date"], spec["end_date"], activate=True
            )

    if not auto_rollover:
        return active

    active_end = _parse(active["end_date"])
    if active_end >= today_date:
        return active

    target_spec = financial_year_for_date(today_date)
    try:
        create_pre_fy_switch_backup(target_spec["name"], from_name=active["name"])
    except Exception as exc:
        err = (
            f"Automatic Financial Year rollover to {target_spec['name']} was aborted "
            f"because the pre-switch backup failed: {exc}. Staying on FY {active['name']}."
        )
        if err not in _PENDING_ROLLOVER_ERRORS:
            _PENDING_ROLLOVER_ERRORS.append(err)
        return active

    cursor_end = active_end
    target_row = active
    steps = 0
    while cursor_end < today_date and steps < 100:
        steps += 1
        next_start = cursor_end + timedelta(days=1)
        next_spec = financial_year_for_date(next_start)
        existing = get_financial_year_for_date(next_start.isoformat())
        if existing is None:
            existing = next(
                (y for y in get_financial_years() if y["name"] == next_spec["name"]),
                None,
            )
        if existing is None:
            existing = create_financial_year(
                next_spec["name"],
                next_spec["start_date"],
                next_spec["end_date"],
                activate=False,
            )
        target_row = existing
        next_end = _parse(existing["end_date"])
        if next_end <= cursor_end:
            break
        cursor_end = next_end

    if target_row["id"] == active["id"]:
        return active

    activated = set_active_financial_year(target_row["id"], verify_backup=False)
    notice = (
        f"New Financial Year {activated['name']} started. "
        f"Previous year data is safe and accessible under Viewing FY."
    )
    if notice not in _PENDING_ROLLOVER_NOTIFICATIONS:
        _PENDING_ROLLOVER_NOTIFICATIONS.append(notice)
    return activated


def set_active_financial_year(
    year_id: int,
    *,
    actor=None,
    verify_backup: bool = True,
) -> dict[str, Any]:
    ensure_financial_year_schema()
    if actor is not None:
        from database.auth import PERM_FINANCIAL_YEAR_MANAGEMENT, PermissionDenied, has_permission
        if not has_permission(actor, PERM_FINANCIAL_YEAR_MANAGEMENT):
            raise PermissionDenied("Permission required: financial_year_management")
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM financial_years WHERE id = ?", (year_id,)).fetchone()
        if not row:
            raise FinancialYearError("Financial year was not found.")
        prior = conn.execute("SELECT * FROM financial_years WHERE is_active = 1").fetchone()
        if verify_backup and prior is not None and prior["id"] != row["id"]:
            try:
                create_pre_fy_switch_backup(row["name"], from_name=prior["name"])
            except Exception as exc:
                raise FinancialYearError(
                    f"Pre-switch backup failed; financial year switch aborted: {exc}"
                ) from exc
        conn.execute("UPDATE financial_years SET is_active = 0")
        conn.execute("UPDATE financial_years SET is_active = 1 WHERE id = ?", (year_id,))
        conn.commit()
        updated = conn.execute("SELECT * FROM financial_years WHERE id = ?", (year_id,)).fetchone()
        activated = dict(updated) if updated else dict(row)
        if prior is None or prior["id"] != activated["id"]:
            _notify_active_fy_changed(activated)
        return activated
    except Exception:
        conn.rollback(); raise
    finally:
        conn.close()


def get_financial_year_for_date(value: str) -> dict[str, Any] | None:
    point = _parse(value)
    ensure_financial_year_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM financial_years WHERE start_date <= ? AND end_date >= ?", (point.isoformat(), point.isoformat())).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def validate_transaction_date(value: str) -> None:
    active = ensure_default_financial_year(auto_rollover=False)
    point = _parse(value)
    if not (_parse(active["start_date"]) <= point <= _parse(active["end_date"])):
        raise FinancialYearError(f"Transaction date {value} is outside active financial year {active['name']}.")


def active_date_range() -> tuple[str, str]:
    active = ensure_default_financial_year(auto_rollover=False)
    return active["start_date"], active["end_date"]


def resolve_fy_name(
    cur_or_conn: sqlite3.Cursor | sqlite3.Connection,
    transaction_date: str | None = None,
) -> str:
    """Resolve the FY name for ``transaction_date`` (if in an existing FY) or active FY.

    Uses the caller's cursor/connection so numbering inside ``BEGIN IMMEDIATE``
    sees uncommitted state without opening a separate connection. Returns ``""``
    when no financial year is configured.
    """
    if transaction_date:
        tdate = str(transaction_date).strip()
        if tdate:
            try:
                row = cur_or_conn.execute(
                    "SELECT name FROM financial_years WHERE start_date <= ? AND end_date >= ? LIMIT 1",
                    (tdate, tdate),
                ).fetchone()
                if row:
                    val = row[0] if isinstance(row, (tuple, list)) else row["name"]
                    if val and str(val).strip():
                        return str(val).strip()
            except Exception:
                pass
    try:
        row = cur_or_conn.execute(
            "SELECT name FROM financial_years WHERE is_active = 1 LIMIT 1"
        ).fetchone()
        if row:
            val = row[0] if isinstance(row, (tuple, list)) else row["name"]
            if val and str(val).strip():
                return str(val).strip()
    except Exception:
        pass
    return ""


def next_fy_sequence_number(
    cur_or_conn: sqlite3.Cursor | sqlite3.Connection,
    table: str,
    column: str,
    prefix: str,
    *,
    width: int = 3,
    allow_collision_suffix: bool = False,
) -> str:
    """Compute the next sequential document number strictly scoped to ``prefix``.

    Only rows starting with ``prefix`` whose remaining suffix (optionally before
    a ``#id`` collision tag) is purely numeric contribute to the sequence.
    """
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1) if prefix else "\uffff"
    cur = cur_or_conn.execute(
        f"SELECT {column} FROM {table} WHERE {column} >= ? AND {column} < ?",
        (prefix, upper),
    )
    max_num = 0
    for row in cur.fetchall():
        raw = row[0] if isinstance(row, (tuple, list)) else row[column]
        val = str(raw or "").strip()
        if not val.startswith(prefix):
            continue
        suffix = val[len(prefix) :]
        if allow_collision_suffix and "#" in suffix:
            suffix = suffix.split("#", 1)[0].strip()
        if suffix.isdigit():
            num = int(suffix)
            if num > max_num:
                max_num = num

    next_num = max_num + 1
    candidate = f"{prefix}{next_num:0{width}d}"
    guard = 0
    while guard < 10000:
        exists = cur_or_conn.execute(
            f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1",
            (candidate,),
        ).fetchone()
        if exists is None:
            return candidate
        next_num += 1
        candidate = f"{prefix}{next_num:0{width}d}"
        guard += 1
    return candidate


def is_number_column_integrity_error(
    exc: sqlite3.IntegrityError,
    column_name: str,
    index_name: str | None = None,
) -> bool:
    """Return True when ``exc`` is a UNIQUE constraint error for ``column_name``."""
    msg = str(exc).lower()
    if "unique constraint failed" not in msg:
        return False
    if column_name.lower() in msg:
        return True
    if index_name and index_name.lower() in msg:
        return True
    return False


def insert_with_number_retry(
    *,
    initial_number: str | None,
    generate_fn: Callable[[], str],
    insert_fn: Callable[[str], int],
    column_name: str,
    index_name: str | None = None,
    max_attempts: int = 5,
    allow_blank: bool = False,
) -> tuple[str, int]:
    """Run ``insert_fn(doc_no)`` inside an active BEGIN IMMEDIATE transaction.

    Generates the number via ``generate_fn()`` when initially blank (unless
    ``allow_blank`` is True) and retries up to ``max_attempts`` times on a
    ``sqlite3.IntegrityError`` for the number column by regenerating the number.
    """
    current = "" if initial_number is None else str(initial_number).strip()
    if not current and not allow_blank:
        current = generate_fn()

    last_exc: sqlite3.IntegrityError | None = None
    for attempt in range(max_attempts):
        if attempt > 0:
            current = generate_fn()
        try:
            row_id = insert_fn(current)
            return current, row_id
        except sqlite3.IntegrityError as exc:
            if (
                not (allow_blank and not current)
                and is_number_column_integrity_error(
                    exc, column_name, index_name=index_name
                )
                and attempt + 1 < max_attempts
            ):
                last_exc = exc
                continue
            raise
    assert last_exc is not None
    raise last_exc


def get_closing_entries_by_fy() -> dict[int, dict[str, Any]]:
    """Return a map ``{fy_id: journal_entry_dict}`` for closed financial years."""
    ensure_financial_year_schema()
    conn = get_connection()
    try:
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_entries'"
        ).fetchone()
        if not tbl:
            return {}
        rows = conn.execute(
            "SELECT id, voucher_no, entry_date, closing_fy_id FROM journal_entries "
            "WHERE COALESCE(is_closing, 0) = 1 AND closing_fy_id IS NOT NULL"
        ).fetchall()
        return {int(r["closing_fy_id"]): dict(r) for r in rows}
    finally:
        conn.close()


def close_financial_year(year_id: int, *, actor=None) -> dict[str, Any]:
    """Post a balanced, reversible Year-End Closing Journal for ``year_id``.

    Closes cumulative unclosed INCOME and EXPENSE ledger balances up to the
    FY end date (typically 31 March) into an Equity Capital / Retained Earnings
    ledger so the Balance Sheet reaches ``BALANCED`` while ``ProfitLossDAO``
    continues to report the closed FY's operating result intact.
    """
    ensure_financial_year_schema()
    if actor is not None:
        from database.auth import (
            PERM_FINANCIAL_YEAR_MANAGEMENT,
            PermissionDenied,
            has_permission,
        )

        if not has_permission(actor, PERM_FINANCIAL_YEAR_MANAGEMENT):
            raise PermissionDenied("Permission required: financial_year_management")

    from database.account_roles import ensure_account_groups
    from database.accounting_posting import PostingEngine
    from database.journal_dao import JournalDAO

    ensure_account_groups()
    engine = PostingEngine()

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        fy = cur.execute(
            "SELECT * FROM financial_years WHERE id = ?",
            (year_id,),
        ).fetchone()
        if fy is None:
            raise FinancialYearError("Financial year was not found.")

        existing_je = cur.execute(
            "SELECT id, voucher_no FROM journal_entries "
            "WHERE COALESCE(is_closing, 0) = 1 AND (closing_fy_id = ? OR entry_date = ?) LIMIT 1",
            (year_id, fy["end_date"]),
        ).fetchone()
        if existing_je is not None:
            raise FinancialYearError(
                f"Financial year {fy['name']} already has a closing journal entry "
                f"({existing_je['voucher_no']})."
            )

        closing_date = fy["end_date"]

        # Resolve or create the target Equity ledger (Capital / Retained Earnings)
        eq_row = cur.execute(
            """
            SELECT l.id, l.ledger_name
            FROM account_ledgers l
            JOIN account_groups g ON l.account_group_id = g.id
            WHERE g.statement_type = 'EQUITY'
            ORDER BY
                CASE
                    WHEN LOWER(l.ledger_name) LIKE '%retained earnings%' THEN 0
                    WHEN LOWER(l.ledger_name) LIKE '%owner%capital%' THEN 1
                    WHEN LOWER(l.ledger_name) LIKE '%capital%' THEN 2
                    ELSE 3
                END,
                l.id ASC
            LIMIT 1
            """
        ).fetchone()
        if eq_row is not None:
            equity_ledger_id = eq_row["id"]
            equity_ledger_name = eq_row["ledger_name"]
        else:
            grp = cur.execute(
                "SELECT id, group_name FROM account_groups "
                "WHERE statement_type = 'EQUITY' "
                "ORDER BY CASE WHEN LOWER(group_name) = 'capital' THEN 0 ELSE 1 END, id ASC LIMIT 1"
            ).fetchone()
            if grp is None:
                raise FinancialYearError("No Equity / Capital account group is configured.")
            named_eq = cur.execute(
                "SELECT id, ledger_name FROM account_ledgers WHERE LOWER(ledger_name) = 'retained earnings' LIMIT 1"
            ).fetchone()
            if named_eq is not None:
                equity_ledger_id = named_eq["id"]
                equity_ledger_name = named_eq["ledger_name"]
                cur.execute(
                    "UPDATE account_ledgers SET account_group = ?, account_group_id = ? WHERE id = ?",
                    (grp["group_name"], grp["id"], equity_ledger_id),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO account_ledgers
                        (ledger_name, account_group, opening_balance,
                         opening_balance_type, account_group_id)
                    VALUES (?, ?, 0.0, 'Credit', ?)
                    """,
                    ("Retained Earnings", grp["group_name"], grp["id"]),
                )
                equity_ledger_id = cur.lastrowid
                equity_ledger_name = "Retained Earnings"

        # Compute unclosed P&L ledger balances up to closing_date
        pl_rows = cur.execute(
            """
            SELECT
                l.id AS ledger_id,
                l.ledger_name,
                l.opening_balance,
                l.opening_balance_type,
                g.statement_type,
                COALESCE(SUM(t.debit), 0.0)  AS txn_debit,
                COALESCE(SUM(t.credit), 0.0) AS txn_credit
            FROM account_ledgers l
            JOIN account_groups g ON l.account_group_id = g.id
            LEFT JOIN ledger_transactions t
                ON t.ledger_id = l.id
               AND t.transaction_date <= ?
            WHERE g.statement_type IN ('INCOME', 'EXPENSE')
            GROUP BY l.id, l.ledger_name, l.opening_balance, l.opening_balance_type, g.statement_type
            ORDER BY g.statement_type, l.id ASC
            """,
            (closing_date,),
        ).fetchall()

        lines: list[dict[str, Any]] = []
        total_closing_debit = 0.0
        total_closing_credit = 0.0

        for r in pl_rows:
            ob = r["opening_balance"] or 0.0
            ob_type = r["opening_balance_type"] or "Debit"
            debit_total = (r["txn_debit"] or 0.0) + (ob if ob_type == "Debit" else 0.0)
            credit_total = (r["txn_credit"] or 0.0) + (ob if ob_type == "Credit" else 0.0)
            net = round(debit_total - credit_total, 2)
            if abs(net) < 0.005:
                continue
            if net < 0:
                amt = round(-net, 2)
                lines.append(
                    {
                        "ledger_id": r["ledger_id"],
                        "description": f"Close {r['ledger_name']} ({fy['name']})",
                        "debit": amt,
                        "credit": 0.0,
                    }
                )
                total_closing_debit += amt
            else:
                amt = round(net, 2)
                lines.append(
                    {
                        "ledger_id": r["ledger_id"],
                        "description": f"Close {r['ledger_name']} ({fy['name']})",
                        "debit": 0.0,
                        "credit": amt,
                    }
                )
                total_closing_credit += amt

        if not lines:
            raise FinancialYearError(
                f"Financial year {fy['name']} has no unclosed Profit & Loss activity to transfer."
            )

        net_profit = round(total_closing_debit - total_closing_credit, 2)
        if net_profit >= 0.005:
            lines.append(
                {
                    "ledger_id": equity_ledger_id,
                    "description": f"Net Profit transferred for FY {fy['name']}",
                    "debit": 0.0,
                    "credit": net_profit,
                }
            )
        elif net_profit <= -0.005:
            lines.append(
                {
                    "ledger_id": equity_ledger_id,
                    "description": f"Net Loss transferred for FY {fy['name']}",
                    "debit": round(-net_profit, 2),
                    "credit": 0.0,
                }
            )

        if len(lines) < 2:
            raise FinancialYearError(
                f"Financial year {fy['name']} cannot form a balanced closing entry."
            )

        narration = f"Year-End Closing Entry for FY {fy['name']} -> {equity_ledger_name}"

        def _insert_je(cand_vno: str) -> int:
            cur.execute(
                """
                INSERT INTO journal_entries
                    (voucher_no, entry_date, entry_time, narration, is_closing, closing_fy_id)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (cand_vno, closing_date, "23:59", narration, year_id),
            )
            return cur.lastrowid

        voucher_no, entry_id = insert_with_number_retry(
            initial_number=None,
            generate_fn=lambda: JournalDAO.generate_next_voucher_no(
                cur, transaction_date=closing_date
            ),
            insert_fn=_insert_je,
            column_name="voucher_no",
        )

        for item in lines:
            cur.execute(
                """
                INSERT INTO journal_entry_items
                    (journal_entry_id, ledger_id, description, debit, credit)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    item["ledger_id"],
                    item["description"],
                    item["debit"],
                    item["credit"],
                ),
            )

        engine.post_journal_entry(entry_id, cur=cur)
        conn.commit()
        updated_fy = get_financial_year_by_id(year_id)
        return {
            "financial_year": updated_fy,
            "journal_entry_id": entry_id,
            "voucher_no": voucher_no,
            "entry_date": closing_date,
            "net_profit": net_profit,
            "equity_ledger_id": equity_ledger_id,
            "equity_ledger_name": equity_ledger_name,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reopen_financial_year(year_id: int, *, actor=None) -> dict[str, Any]:
    """Reverse and delete the Year-End Closing Journal for ``year_id``."""
    ensure_financial_year_schema()
    if actor is not None:
        from database.auth import (
            PERM_FINANCIAL_YEAR_MANAGEMENT,
            PermissionDenied,
            has_permission,
        )

        if not has_permission(actor, PERM_FINANCIAL_YEAR_MANAGEMENT):
            raise PermissionDenied("Permission required: financial_year_management")

    fy = get_financial_year_by_id(year_id)
    if fy is None:
        raise FinancialYearError("Financial year was not found.")

    closing = get_closing_entries_by_fy().get(year_id)
    if not closing:
        raise FinancialYearError(f"Financial year {fy['name']} is not closed.")

    from database.journal_dao import JournalDAO

    JournalDAO.delete_entry(int(closing["id"]))
    return get_financial_year_by_id(year_id) or fy
