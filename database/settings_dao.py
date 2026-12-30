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

from datetime import date, datetime
import re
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

GST_MODE_REGULAR = "REGULAR"
GST_MODE_COMPOSITION = "COMPOSITION"
VALID_GST_MODES = (GST_MODE_REGULAR, GST_MODE_COMPOSITION)

_DEFAULTS: dict[str, str] = {
    "shop_name": "",
    "shop_address": "",
    "shop_phone": "",
    "shop_gstin": "",
    "shop_state": "MAHARASHTRA",
    "shop_state_code": "27",
    "shop_licence": "",
    "dl_20_expiry": "",
    "dl_21_expiry": "",
    "dl_20c_expiry": "",
    "shop_jurisdiction": "",
    # Keep "0" (Paid Qty only) as default so existing shop purchase GST behavior
    # does not change silently unless the owner explicitly switches to "1".
    "gst_on_free_qty": "0",
    "gst_mode": GST_MODE_REGULAR,
    "near_expiry_quarantine_days": "30",
}

DRUG_LICENCE_ALERT_DAYS: tuple[int, ...] = (90, 30, 7)

DRUG_LICENCE_FORMS: tuple[tuple[str, str, str], ...] = (
    ("dl_20_expiry", "Form 20", "Drug Licence (Form 20)"),
    ("dl_21_expiry", "Form 21", "Drug Licence (Form 21)"),
    ("dl_20c_expiry", "Form 20C", "Drug Licence (Form 20C)"),
)

_DL_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
    "%d.%m.%Y",
    "%d-%m-%y",
    "%d/%m/%y",
    "%d.%m.%y",
)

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
    "dl_20_expiry": "dl_20_expiry",
    "form_20_expiry": "dl_20_expiry",
    "shop_licence_expiry": "dl_20_expiry",
    "licence_expiry": "dl_20_expiry",
    "dl_expiry": "dl_20_expiry",
    "dl_21_expiry": "dl_21_expiry",
    "form_21_expiry": "dl_21_expiry",
    "dl_20c_expiry": "dl_20c_expiry",
    "form_20c_expiry": "dl_20c_expiry",
    "shop_jurisdiction": "shop_jurisdiction",
    "jurisdiction": "shop_jurisdiction",
}


def parse_drug_licence_date(value: Any) -> date | None:
    """Parse an optional Drug Licence expiry date safely (returns None if blank/invalid)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.upper() in ("NONE", "NULL", "DD-MM-YYYY", "YYYY-MM-DD", "-", "--"):
        return None
    for fmt in _DL_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _resolve_reference_date(reference_date: date | datetime | str | None) -> date:
    if reference_date is None:
        return date.today()
    if isinstance(reference_date, datetime):
        return reference_date.date()
    if isinstance(reference_date, date):
        return reference_date
    parsed = parse_drug_licence_date(reference_date)
    if parsed is None:
        raise ValueError(f"Invalid reference_date: {reference_date!r}")
    return parsed


def _match_form_licence_no(shop_licence: str, form: str) -> str:
    tokens = [t.strip() for t in re.split(r"[,;\n]+", str(shop_licence or "")) if t.strip()]
    if not tokens:
        return ""
    form_upper = form.strip().upper()
    if form_upper == "FORM 20C":
        for tok in tokens:
            if tok.upper().startswith("20C"):
                return tok
    elif form_upper == "FORM 21":
        for tok in tokens:
            if tok.upper().startswith("21"):
                return tok
    elif form_upper == "FORM 20":
        for tok in tokens:
            up = tok.upper()
            if up.startswith("20") and not up.startswith("20C"):
                return tok
    return ""


def classify_drug_licence_expiry(
    expiry_value: Any,
    *,
    reference_date: date | datetime | str | None = None,
    key: str = "",
    form: str = "",
    label: str = "",
    licence_no: str = "",
) -> dict[str, Any] | None:
    """Classify one Drug Licence expiry date into expired/7d/30d/90d/ok thresholds.

    Returns ``None`` when ``expiry_value`` is blank or unparseable so unconfigured
    or malformed values are safely ignored without raising.
    """
    parsed = parse_drug_licence_date(expiry_value)
    if parsed is None:
        return None
    ref_date = _resolve_reference_date(reference_date)
    days_left = (parsed - ref_date).days
    expiry_iso = parsed.isoformat()

    if days_left <= 0:
        bucket = "expired"
        window_days: int | None = 0
        severity = "CRITICAL"
        is_alert = True
        is_expired = True
    elif days_left <= 7:
        bucket = "7d"
        window_days = 7
        severity = "URGENT"
        is_alert = True
        is_expired = False
    elif days_left <= 30:
        bucket = "30d"
        window_days = 30
        severity = "WARNING"
        is_alert = True
        is_expired = False
    elif days_left <= 90:
        bucket = "90d"
        window_days = 90
        severity = "NOTICE"
        is_alert = True
        is_expired = False
    else:
        bucket = "ok"
        window_days = None
        severity = "OK"
        is_alert = False
        is_expired = False

    disp_label = (label or form or "Drug Licence").strip()
    clean_lic_no = str(licence_no or "").strip()
    subject = f"{disp_label} [{clean_lic_no}]" if clean_lic_no else disp_label

    if days_left < 0:
        ago = -days_left
        message = f"{subject} expired {ago} day{'s' if ago != 1 else ''} ago ({expiry_iso})"
    elif days_left == 0:
        message = f"{subject} expires today ({expiry_iso})"
    elif days_left == 1:
        message = f"{subject} expires in 1 day ({expiry_iso})"
    else:
        message = f"{subject} expires in {days_left} days ({expiry_iso})"

    return {
        "key": key,
        "form": form,
        "label": disp_label,
        "licence_no": clean_lic_no,
        "expiry_raw": str(expiry_value).strip(),
        "expiry_iso": expiry_iso,
        "days_left": days_left,
        "bucket": bucket,
        "window_days": window_days,
        "severity": severity,
        "is_alert": is_alert,
        "is_expired": is_expired,
        "message": message,
    }


def evaluate_drug_licence_alerts(
    profile: dict[str, Any] | None,
    *,
    reference_date: date | datetime | str | None = None,
    include_ok: bool = False,
) -> list[dict[str, Any]]:
    """Classify all configured Drug Licence expiry dates in *profile*.

    Blank or invalid dates are ignored safely. Alerts are ordered by urgency
    (lowest ``days_left`` first).
    """
    src = profile or {}
    shop_licence = str(src.get("shop_licence") or src.get("licence") or "").strip()
    results: list[tuple[int, int, dict[str, Any]]] = []
    for idx, (key, form, label) in enumerate(DRUG_LICENCE_FORMS):
        raw_val = src.get(key)
        if key == "dl_20_expiry" and not str(raw_val or "").strip():
            raw_val = src.get("shop_licence_expiry") or ""
        entry = classify_drug_licence_expiry(
            raw_val,
            reference_date=reference_date,
            key=key,
            form=form,
            label=label,
            licence_no=_match_form_licence_no(shop_licence, form),
        )
        if entry is None:
            continue
        if not include_ok and not entry["is_alert"]:
            continue
        results.append((int(entry["days_left"]), idx, entry))
    results.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in results]


def summarize_drug_licence_alerts(alerts: list[dict[str, Any]]) -> dict[str, int]:
    """Return non-overlapping bucket counts for active DL expiry alerts."""
    counts = {
        "total": 0,
        "expired": 0,
        "expiring_7": 0,
        "expiring_30": 0,
        "expiring_90": 0,
    }
    for alert in alerts:
        bucket = str(alert.get("bucket") or "")
        if bucket == "expired":
            counts["expired"] += 1
            counts["total"] += 1
        elif bucket == "7d":
            counts["expiring_7"] += 1
            counts["total"] += 1
        elif bucket == "30d":
            counts["expiring_30"] += 1
            counts["total"] += 1
        elif bucket == "90d":
            counts["expiring_90"] += 1
            counts["total"] += 1
    return counts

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


def _ensure_mode_logs_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gst_mode_logs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_name   TEXT    NOT NULL DEFAULT '',
            switched_at TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
            old_mode    TEXT    NOT NULL,
            new_mode    TEXT    NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_gst_mode_logs_no_update
        BEFORE UPDATE ON gst_mode_logs
        BEGIN
            SELECT RAISE(ABORT, 'gst_mode_logs is immutable and append-only');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_gst_mode_logs_no_delete
        BEFORE DELETE ON gst_mode_logs
        BEGIN
            SELECT RAISE(ABORT, 'gst_mode_logs is immutable and append-only');
        END
        """
    )


def normalize_gst_mode(raw: object) -> str:
    """Normalize a GST registration mode string to 'REGULAR' or 'COMPOSITION'."""
    text = str(raw or "").strip().upper()
    if text in (GST_MODE_REGULAR, "REGULAR SCHEME", "REGULAR SCHEME (DEFAULT)"):
        return GST_MODE_REGULAR
    if text in (GST_MODE_COMPOSITION, "COMPOSITION SCHEME"):
        return GST_MODE_COMPOSITION
    raise ValueError(
        f"Unsupported GST mode: {raw!r}. Expected 'REGULAR' or 'COMPOSITION'."
    )


def _resolve_mode_actor(user_name: str | None = None) -> str:
    clean = str(user_name or "").strip()
    if clean:
        return clean
    try:
        from database import auth
        if auth.session.user:
            uname = str(auth.session.user.get("username") or "").strip()
            if uname:
                return uname
    except Exception:
        pass
    return "system"


def is_composition_sale_record(record: dict[str, Any] | None) -> bool:
    """True when a sale record should be treated/printed as Composition Bill of Supply.

    Respects the persisted ``is_composition`` flag on the invoice first; if
    unset/0, treats the bill as Composition when the shop is currently in
    Composition mode AND the bill has no positive recorded GST breakdown.
    """
    if record is not None:
        flag = record.get("is_composition")
        if flag in (1, True, "1", "true", "True"):
            return True
    try:
        if not SettingsDAO.is_composition_mode():
            return False
    except Exception:
        return False
    if record is not None:
        for k in ("cgst_amount", "sgst_amount", "igst_amount", "total_gst_amount"):
            val = record.get(k)
            if val is not None and float(val or 0.0) > 0.001:
                return False
    return True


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
        if clean_key == "gst_mode":
            SettingsDAO.set_gst_mode(value)
            return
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
        cleaned: dict[str, Any] = {}
        for raw_key, raw_val in data.items():
            clean_key = str(raw_key or "").strip()
            if not clean_key:
                raise ValueError("Setting key cannot be empty.")
            cleaned[clean_key] = raw_val

        if "gst_mode" in cleaned:
            gst_mode_val = cleaned.pop("gst_mode")
            if cleaned:
                SettingsDAO._write_many(cleaned)
            SettingsDAO.set_gst_mode(gst_mode_val)
            return

        SettingsDAO._write_many(cleaned)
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
        dl_20_expiry = (
            stored.get("dl_20_expiry") or stored.get("shop_licence_expiry") or ""
        ).strip()
        dl_21_expiry = (stored.get("dl_21_expiry") or "").strip()
        dl_20c_expiry = (stored.get("dl_20c_expiry") or "").strip()
        jurisdiction = (stored.get("shop_jurisdiction") or "").strip()
        raw_mode = (stored.get("gst_mode") or "").strip().upper()
        gst_mode = raw_mode if raw_mode in VALID_GST_MODES else GST_MODE_REGULAR
        return {
            "shop_name": name,
            "shop_address": address,
            "shop_phone": phone,
            "shop_gstin": gstin,
            "shop_state": state,
            "shop_state_code": state_code,
            "shop_licence": licence,
            "dl_20_expiry": dl_20_expiry,
            "dl_21_expiry": dl_21_expiry,
            "dl_20c_expiry": dl_20c_expiry,
            "shop_jurisdiction": jurisdiction,
            "gst_mode": gst_mode,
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
        *,
        user_name: str | None = None,
        **kwargs: Any,
    ) -> dict[str, str]:
        merged: dict[str, Any] = {}
        if profile:
            merged.update(profile)
        if kwargs:
            merged.update(kwargs)

        updates: dict[str, str] = {}
        requested_gst_mode: object = _MISSING
        for raw_key, raw_val in merged.items():
            key_lower = str(raw_key or "").strip().lower()
            if key_lower == "gst_mode":
                requested_gst_mode = raw_val
                continue
            canonical = _SHOP_KEY_ALIASES.get(key_lower)
            if not canonical:
                continue
            val = "" if raw_val is None else str(raw_val).strip()
            if canonical == "shop_gstin":
                val = normalize_gstin(val)
            elif canonical == "shop_state":
                val = val.upper()
            elif canonical in ("dl_20_expiry", "dl_21_expiry", "dl_20c_expiry"):
                parsed_dl = parse_drug_licence_date(val)
                if parsed_dl is not None:
                    val = parsed_dl.isoformat()
            updates[canonical] = val

        if "shop_state_code" not in updates and (
            "shop_gstin" in updates or "shop_state" in updates
        ):
            gstin_val = updates.get("shop_gstin", "")
            state_val = updates.get("shop_state", "")
            derived = extract_gstin_state_code(gstin_val) or state_to_code(state_val)
            if derived:
                updates["shop_state_code"] = derived

        if requested_gst_mode is not _MISSING:
            if updates:
                SettingsDAO._write_many(updates)
            SettingsDAO.set_gst_mode(requested_gst_mode, user_name=user_name)
        elif updates:
            SettingsDAO.update_many(updates)
        return SettingsDAO.get_shop_profile()

    @staticmethod
    def _write_many(data: dict[str, Any]) -> None:
        pairs = [
            (str(k or "").strip(), "" if v is None else str(v))
            for k, v in data.items()
        ]
        if not pairs:
            return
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
    def get_gst_mode() -> str:
        raw = SettingsDAO.get("gst_mode", GST_MODE_REGULAR).strip().upper()
        return raw if raw in VALID_GST_MODES else GST_MODE_REGULAR

    @staticmethod
    def is_composition_mode() -> bool:
        return SettingsDAO.get_gst_mode() == GST_MODE_COMPOSITION

    @staticmethod
    def set_gst_mode(new_mode: object, user_name: str | None = None) -> str:
        """Persist GST registration mode and append an immutable audit row on change."""
        target_mode = normalize_gst_mode(new_mode)
        actor = _resolve_mode_actor(user_name)
        switched_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            _ensure_table(conn)
            _ensure_mode_logs_table(conn)
            row = cur.execute(
                "SELECT value FROM app_settings WHERE key = 'gst_mode'"
            ).fetchone()
            raw_old = (str(row["value"] or "").strip().upper()) if row else GST_MODE_REGULAR
            old_mode = raw_old if raw_old in VALID_GST_MODES else GST_MODE_REGULAR

            cur.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES ('gst_mode', ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (target_mode,),
            )
            if old_mode != target_mode:
                cur.execute(
                    """
                    INSERT INTO gst_mode_logs (user_name, switched_at, old_mode, new_mode)
                    VALUES (?, ?, ?, ?)
                    """,
                    (actor, switched_at, old_mode, target_mode),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        _notify_shop_profile_listeners()
        return target_mode

    @staticmethod
    def get_gst_mode_logs(limit: int = 100) -> list[dict[str, Any]]:
        """Return past GST mode switch audit entries, newest first."""
        conn = get_connection()
        try:
            try:
                rows = conn.execute(
                    """
                    SELECT id, user_name, switched_at, old_mode, new_mode
                    FROM gst_mode_logs
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
                return [dict(r) for r in rows]
            except sqlite3.OperationalError as exc:
                if _is_missing_table_error(exc):
                    return []
                raise
        finally:
            conn.close()

    @staticmethod
    def is_gst_on_free_qty() -> bool:
        val = SettingsDAO.get("gst_on_free_qty", _DEFAULTS["gst_on_free_qty"]).strip().lower()
        return val in ("1", "true", "yes", "on")

    @staticmethod
    def set_gst_on_free_qty(enabled: bool) -> None:
        SettingsDAO.set("gst_on_free_qty", "1" if enabled else "0")

    @staticmethod
    def get_drug_licence_statuses(
        *,
        reference_date: date | datetime | str | None = None,
        profile: dict[str, Any] | None = None,
        include_ok: bool = True,
    ) -> list[dict[str, Any]]:
        """Return classified status dicts for all configured non-blank DL expiry dates."""
        prof = profile if profile is not None else SettingsDAO.get_shop_profile()
        return evaluate_drug_licence_alerts(
            prof,
            reference_date=reference_date,
            include_ok=include_ok,
        )

    @staticmethod
    def get_drug_licence_alerts(
        *,
        reference_date: date | datetime | str | None = None,
        profile: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Return active DL expiry alerts (<= 90 days left or already expired)."""
        prof = profile if profile is not None else SettingsDAO.get_shop_profile()
        return evaluate_drug_licence_alerts(
            prof,
            reference_date=reference_date,
            include_ok=False,
        )
