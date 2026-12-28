"""Application and shop profile settings stored in ``app_settings``.

Provides key/value persistence inside the SQLite database so shop identity,
GSTIN, state/code, and GST behavior flags travel atomically with backups and
respect ``PHARMACY_DB`` test isolation. All reads degrade safely to defaults
when called before ``init_database()`` or against a legacy database that lacks
the ``app_settings`` table.

Fresh databases start with blank shop identity fields and show
``PLACEHOLDER_SHOP_NAME`` ("YOUR MEDICAL NAME") in runtime footers/prints/reports
until configured. Pre-existing databases that already have sales records are
seeded with their shop profile during ``init_database()``.

``gst_on_free_qty`` defaults to ``"0"`` (GST calculated on Paid Qty only) to
preserve existing shop billing history and baseline purchase GST behavior
(4,550 of 4,570 free-qty purchase rows in historical records and commit
006d95b calculate GST on Paid Qty only).
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Any, Callable

from database.connection import get_connection
from database.tax_structures import (
    extract_gstin_state_code,
    normalize_gstin,
    state_to_code,
)

_MISSING = object()

PLACEHOLDER_SHOP_NAME = "YOUR MEDICAL NAME"

_DEFAULTS: dict[str, str] = {
    "shop_name": "",
    "shop_address": "",
    "shop_phone": "",
    "shop_gstin": "",
    "shop_state": "MAHARASHTRA",
    "shop_state_code": "27",
    "shop_licence": "",
    "shop_jurisdiction": "",
    # Keep "0" (Paid Qty only) as default so existing shop purchase GST behavior
    # does not change silently unless the owner explicitly switches to "1".
    "gst_on_free_qty": "0",
}

_SHOP_KEY_ALIASES: dict[str, str] = {
    "shop_name": "shop_name",
    "name": "shop_name",
    "shop_address": "shop_address",
    "address": "shop_address",
    "shop_phone": "shop_phone",
    "phone": "shop_phone",
    "contact_no": "shop_phone",
    "shop_gstin": "shop_gstin",
    "gstin": "shop_gstin",
    "shop_state": "shop_state",
    "state": "shop_state",
    "shop_state_code": "shop_state_code",
    "state_code": "shop_state_code",
    "shop_licence": "shop_licence",
    "licence": "shop_licence",
    "dl_no": "shop_licence",
    "shop_jurisdiction": "shop_jurisdiction",
    "jurisdiction": "shop_jurisdiction",
}

_LISTENER_LOCK = threading.RLock()
_SHOP_PROFILE_LISTENERS: list[Callable[[], None]] = []


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key         TEXT PRIMARY KEY,
            value       TEXT DEFAULT '',
            updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _is_missing_table_error(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc).lower()


def _notify_shop_profile_listeners() -> None:
    with _LISTENER_LOCK:
        listeners = list(_SHOP_PROFILE_LISTENERS)
    for cb in listeners:
        try:
            cb()
        except Exception:
            pass


class SettingsDAO:
    """Data access for ``app_settings`` key/value pairs and shop profile."""

    @staticmethod
    def register_shop_profile_listener(callback: Callable[[], None]) -> None:
        """Register an in-process callback invoked when shop settings change."""
        with _LISTENER_LOCK:
            if callback not in _SHOP_PROFILE_LISTENERS:
                _SHOP_PROFILE_LISTENERS.append(callback)

    @staticmethod
    def unregister_shop_profile_listener(callback: Callable[[], None]) -> None:
        """Remove a previously registered shop settings change callback."""
        with _LISTENER_LOCK:
            try:
                _SHOP_PROFILE_LISTENERS.remove(callback)
            except ValueError:
                pass

    @staticmethod
    def get(key: str, default: object = _MISSING) -> str:
        clean_key = str(key or "").strip()
        if not clean_key:
            return "" if default is _MISSING or default is None else str(default)
        conn = get_connection()
        try:
            try:
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = ?",
                    (clean_key,),
                ).fetchone()
            except sqlite3.OperationalError as exc:
                if _is_missing_table_error(exc):
                    row = None
                else:
                    raise
            if row is not None:
                return "" if row["value"] is None else str(row["value"])
            if default is not _MISSING:
                return "" if default is None else str(default)
            return _DEFAULTS.get(clean_key, "")
        finally:
            conn.close()

    @staticmethod
    def set(key: str, value: object) -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            raise ValueError("Setting key cannot be empty.")
        clean_val = "" if value is None else str(value)
        conn = get_connection()
        try:
            sql = """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
            """
            try:
                conn.execute(sql, (clean_key, clean_val))
            except sqlite3.OperationalError as exc:
                if not _is_missing_table_error(exc):
                    raise
                _ensure_table(conn)
                conn.execute(sql, (clean_key, clean_val))
            conn.commit()
        finally:
            conn.close()
        _notify_shop_profile_listeners()

    @staticmethod
    def get_all() -> dict[str, str]:
        conn = get_connection()
        try:
            try:
                rows = conn.execute(
                    "SELECT key, value FROM app_settings ORDER BY key"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if _is_missing_table_error(exc):
                    return {}
                raise
            return {
                str(r["key"]): ("" if r["value"] is None else str(r["value"]))
                for r in rows
            }
        finally:
            conn.close()

    @staticmethod
    def update_many(data: dict[str, Any]) -> None:
        if not data:
            return
        pairs: list[tuple[str, str]] = []
        for raw_key, raw_val in data.items():
            clean_key = str(raw_key or "").strip()
            if not clean_key:
                raise ValueError("Setting key cannot be empty.")
            pairs.append((clean_key, "" if raw_val is None else str(raw_val)))

        conn = get_connection()
        try:
            sql = """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
            """
            try:
                conn.executemany(sql, pairs)
            except sqlite3.OperationalError as exc:
                if not _is_missing_table_error(exc):
                    raise
                _ensure_table(conn)
                conn.executemany(sql, pairs)
            conn.commit()
        finally:
            conn.close()
        _notify_shop_profile_listeners()

    @staticmethod
    def get_shop_profile() -> dict[str, str]:
        """Return stored shop profile (blank strings when unconfigured)."""
        stored = SettingsDAO.get_all()
        name = (stored.get("shop_name") or "").strip()
        address = (stored.get("shop_address") or "").strip()
        phone = (stored.get("shop_phone") or "").strip()
        gstin = normalize_gstin(stored.get("shop_gstin") or "")
        state = (
            stored["shop_state"].strip().upper()
            if "shop_state" in stored and stored["shop_state"].strip()
            else _DEFAULTS["shop_state"]
        )
        explicit_code = (stored.get("shop_state_code") or "").strip()
        state_code = (
            extract_gstin_state_code(gstin)
            or explicit_code
            or state_to_code(state)
            or (_DEFAULTS["shop_state_code"] if state == _DEFAULTS["shop_state"] else "")
        )
        licence = (stored.get("shop_licence") or "").strip()
        jurisdiction = (stored.get("shop_jurisdiction") or "").strip()
        return {
            "shop_name": name,
            "shop_address": address,
            "shop_phone": phone,
            "shop_gstin": gstin,
            "shop_state": state,
            "shop_state_code": state_code,
            "shop_licence": licence,
            "shop_jurisdiction": jurisdiction,
            # Aliases matching store_profile() consumers
            "name": name,
            "address": address,
            "phone": phone,
            "gstin": gstin,
            "state": state,
            "state_code": state_code,
            "licence": licence,
            "jurisdiction": jurisdiction,
        }

    @staticmethod
    def get_display_shop_profile() -> dict[str, str]:
        """Return display-ready shop profile using PLACEHOLDER_SHOP_NAME if blank."""
        prof = SettingsDAO.get_shop_profile()
        display_name = prof["shop_name"] or PLACEHOLDER_SHOP_NAME
        prof["shop_name"] = display_name
        prof["name"] = display_name
        return prof

    @staticmethod
    def needs_initial_shop_setup() -> bool:
        """True only on a fresh DB (no sales yet and no saved shop_name)."""
        conn = get_connection()
        try:
            try:
                name_row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = 'shop_name' LIMIT 1"
                ).fetchone()
                if name_row is not None and str(name_row["value"] or "").strip():
                    return False
                sales_row = conn.execute(
                    "SELECT 1 FROM sales_invoices LIMIT 1"
                ).fetchone()
                return sales_row is None
            except sqlite3.OperationalError:
                return False
        finally:
            conn.close()

    @staticmethod
    def save_shop_profile(
        profile: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, str]:
        merged: dict[str, Any] = {}
        if profile:
            merged.update(profile)
        if kwargs:
            merged.update(kwargs)

        updates: dict[str, str] = {}
        for raw_key, raw_val in merged.items():
            canonical = _SHOP_KEY_ALIASES.get(str(raw_key or "").strip().lower())
            if not canonical:
                continue
            val = "" if raw_val is None else str(raw_val).strip()
            if canonical == "shop_gstin":
                val = normalize_gstin(val)
            elif canonical == "shop_state":
                val = val.upper()
            updates[canonical] = val

        if "shop_state_code" not in updates and (
            "shop_gstin" in updates or "shop_state" in updates
        ):
            gstin_val = updates.get("shop_gstin", "")
            state_val = updates.get("shop_state", "")
            derived = extract_gstin_state_code(gstin_val) or state_to_code(state_val)
            if derived:
                updates["shop_state_code"] = derived

        if updates:
            SettingsDAO.update_many(updates)
        return SettingsDAO.get_shop_profile()

    @staticmethod
    def is_gst_on_free_qty() -> bool:
        val = SettingsDAO.get("gst_on_free_qty", _DEFAULTS["gst_on_free_qty"]).strip().lower()
        return val in ("1", "true", "yes", "on")

    @staticmethod
    def set_gst_on_free_qty(enabled: bool) -> None:
        SettingsDAO.set("gst_on_free_qty", "1" if enabled else "0")
