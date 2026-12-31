"""Friendly SQLite locked/busy retry dialog and concurrent-edit helpers."""
from __future__ import annotations

import inspect
import sqlite3
from typing import Any, Callable

from PySide6.QtWidgets import QMessageBox, QWidget

DB_LOCKED_MESSAGE = "Database busy, wait 5 second and try again"
CONCURRENT_EDIT_MESSAGE = "Bill changed by another user, reopen bill"


def is_db_locked_error(exc: BaseException | None) -> bool:
    """Return True for sqlite3.OperationalError indicating a locked/busy DB."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return (
        "database is locked" in msg
        or "database table is locked" in msg
        or "busy" in msg
    )


def is_concurrent_edit_error(exc: BaseException | None) -> bool:
    """Return True when *exc* signals an optimistic-locking version mismatch."""
    if exc is None:
        return False
    if type(exc).__name__ == "ConcurrentEditError":
        return True
    return "bill changed by another user" in str(exc).lower()


def accepts_keyword_arg(fn: Callable[..., Any], arg_name: str) -> bool:
    """Return True if *fn* accepts keyword argument *arg_name* (or ``**kwargs``)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if (
            param.name == arg_name
            and param.kind
            in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        ):
            return True
    return False


def call_with_db_lock_retry(
    parent: QWidget | None,
    fn: Callable[[], Any],
    *,
    action_label: str = "save",
) -> tuple[bool, Any]:
    """Execute *fn* with a friendly Retry/Cancel dialog on SQLite lock errors.

    Returns
    -------
    (True, result)
        When *fn* completes without raising.
    (False, None)
        When *fn* raises a locked/busy ``sqlite3.OperationalError`` and the user
        clicks **Cancel** (or closes the dialog).

    Any non-lock exception (validation, permission, concurrent edit, etc.) is
    propagated directly to the caller unchanged.
    """
    while True:
        try:
            return (True, fn())
        except sqlite3.OperationalError as exc:
            if not is_db_locked_error(exc):
                raise
            box = QMessageBox(parent)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Database Busy")
            box.setText(DB_LOCKED_MESSAGE)
            retry_btn = box.addButton("Retry", QMessageBox.AcceptRole)
            cancel_btn = box.addButton("Cancel", QMessageBox.RejectRole)
            box.setDefaultButton(retry_btn)
            box.setEscapeButton(cancel_btn)
            box.exec()
            if box.clickedButton() is not retry_btn:
                return (False, None)
