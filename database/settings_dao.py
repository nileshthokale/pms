"""Application and shop profile settings stored in ``app_settings``.

Provides key/value persistence inside the SQLite database so shop identity,
GSTIN, state/code, and GST behavior flags travel atomically with backups and
respect ``PHARMACY_DB`` test isolation. All reads degrade safely to defaults
when called before ``init_database()`` or against a legacy database that lacks
the ``app_settings`` table.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from database.connection import get_connection
from database.tax_structures import (
    extract_gstin_state_code,
    normalize_gstin,
    state_to_code,
)

_MISSING = object()

_DEFAULT_SHOP_NAME = "SHREE SAMARTH MEDICAL AND GEN STORE"
_DEFAULT_SHOP_ADDRESS = "GHORPADE HOSPITAL, RAHURI"
_DEFAULT_SHOP_JURISDICTION = "AHMEDNAGAR"
_DEFAULT_SHOP_LICENCE = "20-MH-AHM-61069,21-MH-AHM-61070,20C-MH-AHM-61071"

_DEFAULTS: dict[str, str] = {
    "shop_name": _DEFAULT_SHOP_NAME,
    "shop_address": _DEFAULT_SHOP_ADDRESS,
    "shop_phone": "",
    "shop_gstin": "",
    "shop_state": "MAHARASHTRA",
    "shop_state_code": "27",
    "shop_licence": _DEFAULT_SHOP_LICENCE,
    "shop_jurisdiction": _DEFAULT_SHOP_JURISDICTION,
    "gst_on_free_qty": "1",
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


class SettingsDAO:
    """Data access for ``app_settings`` key/value pairs and shop profile."""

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
            try:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (clean_key, clean_val),
                )
            except sqlite3.OperationalError as exc:
                if not _is_missing_table_error(exc):
                    raise
                _ensure_table(conn)
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (clean_key, clean_val),
                )
            conn.commit()
        finally:
            conn.close()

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

    @staticmethod
    def get_shop_profile() -> dict[str, str]:
        stored = SettingsDAO.get_all()
        name = (stored.get("shop_name") or "").strip() or _DEFAULTS["shop_name"]
        address = (stored.get("shop_address") or "").strip() or _DEFAULTS["shop_address"]
        phone = (stored.get("shop_phone") or "").strip()
        gstin = normalize_gstin(stored.get("shop_gstin") or "")
        state = (
            stored["shop_state"].strip().upper()
            if "shop_state" in stored
            else _DEFAULTS["shop_state"]
        )
        explicit_code = (stored.get("shop_state_code") or "").strip()
        state_code = (
            extract_gstin_state_code(gstin)
            or explicit_code
            or state_to_code(state)
            or (_DEFAULTS["shop_state_code"] if state == _DEFAULTS["shop_state"] else "")
        )
        licence = (
            stored["shop_licence"].strip()
            if "shop_licence" in stored
            else _DEFAULTS["shop_licence"]
        )
        jurisdiction = (
            stored["shop_jurisdiction"].strip()
            if "shop_jurisdiction" in stored
            else _DEFAULTS["shop_jurisdiction"]
        )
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
        val = SettingsDAO.get("gst_on_free_qty", "1").strip().lower()
        return val not in ("0", "false", "no", "off")

    @staticmethod
    def set_gst_on_free_qty(enabled: bool) -> None:
        SettingsDAO.set("gst_on_free_qty", "1" if enabled else "0")
