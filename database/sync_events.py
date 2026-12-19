"""Lightweight in-process data-change event dispatcher for instant mobile sync."""
from __future__ import annotations

import threading
from typing import Callable

_LOCK = threading.RLock()
_LISTENERS: list[Callable[[str], None]] = []


def register_sync_listener(callback: Callable[[str], None]) -> None:
    """Register a callback invoked when business/master database writes commit."""
    with _LOCK:
        if callback not in _LISTENERS:
            _LISTENERS.append(callback)


def unregister_sync_listener(callback: Callable[[str], None]) -> None:
    """Remove a previously registered data-change listener."""
    with _LOCK:
        try:
            _LISTENERS.remove(callback)
        except ValueError:
            pass


def notify_data_changed(reason: str = "db_commit") -> None:
    """Notify registered listeners after a database transaction commits."""
    with _LOCK:
        listeners = list(_LISTENERS)
    for callback in listeners:
        try:
            callback(reason)
        except Exception:
            # Never allow sync notification errors to affect billing/accounting callers.
            pass
