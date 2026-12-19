"""Desktop Owner Mobile Sync & Approval client.

Manages the owner's opt-in mobile sync preference and communicates with the
licensing server's ``/owner/desktop/*`` endpoints using existing desktop
device credentials (``X-Device-Id`` and ``X-Device-Secret``).

Security & Reliability guarantees:
- Opt-in only: ``enabled`` defaults to ``False``.
- License keys, activation keys, device secrets, and mobile tokens are NEVER
  written to ``mobile_sync_settings.json`` or log output.
- Network/server/DB errors are caught and recorded cleanly; sync failures never
  raise into billing or block desktop operations.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from database.owner_sync_dao import build_owner_snapshot

log = logging.getLogger("pharmacy.licensing.mobile_sync")

SETTINGS_FILENAME = "mobile_sync_settings.json"
MAX_SNAPSHOT_BYTES = 5_000_000
SYNC_INTERVAL_SECONDS = 900
POLL_INTERVAL_SECONDS = 25

_VALID_STATUSES = {"never", "ok", "error"}
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def default_licensing_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
    app_dir = (
        "PharmacyManagementSystem-Test"
        if os.environ.get("PHARMACY_TEST_RELEASE") == "1"
        else "PharmacyManagementSystem"
    )
    return base / app_dir / "licensing"


def format_sync_timestamp(iso_value: str | None) -> str:
    """Format an ISO-8601 timestamp into local ``DD-Mon HH:MM AM/PM`` text."""
    if not iso_value:
        return "Never"
    try:
        text = str(iso_value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%d-%b %I:%M %p")
    except (ValueError, TypeError, OSError):
        return str(iso_value)[:19]


def _default_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "last_sync_at": None,
        "last_sync_status": "never",
        "last_sync_message": "",
    }


def _sanitize_message(
    message: str,
    *,
    secrets: tuple[str, ...] = (),
    max_len: int = 200,
) -> str:
    text = " ".join(str(message or "").split()).strip()
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[redacted]")
    text = re.sub(r"Bearer\s+[A-Za-z0-9._-]+", "Bearer [redacted]", text, flags=re.IGNORECASE)
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _safe_error_detail(response: httpx.Response, *, secrets: tuple[str, ...] = ()) -> str:
    detail = ""
    try:
        data = response.json()
        if isinstance(data, dict):
            detail = str(data.get("detail") or data.get("message") or "")
    except Exception:
        detail = ""
    clean = _sanitize_message(detail, secrets=secrets)
    if clean:
        return f"Server error ({response.status_code}): {clean}"
    return f"Server returned HTTP {response.status_code}."


class MobileSyncClient:
    """Client for desktop-initiated mobile snapshot pushes and device approvals."""

    def __init__(
        self,
        client: Any,
        *,
        settings_path: Path | str | None = None,
        transport: httpx.BaseTransport | None = None,
        snapshot_builder: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.client = client
        self._transport = transport
        self._snapshot_builder = snapshot_builder or build_owner_snapshot
        self._lock = threading.RLock()

        if settings_path is not None:
            self.settings_path = Path(settings_path)
        else:
            store_dir = getattr(getattr(client, "store", None), "directory", None)
            base_dir = Path(store_dir) if store_dir else default_licensing_dir()
            self.settings_path = base_dir / SETTINGS_FILENAME

    # ── settings persistence ───────────────────────────────────────────

    def _read_settings(self) -> dict[str, Any]:
        with self._lock:
            defaults = _default_settings()
            if not self.settings_path.exists():
                return defaults
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return defaults
            if not isinstance(raw, dict):
                return defaults
            status = str(raw.get("last_sync_status") or "never")
            if status not in _VALID_STATUSES:
                status = "never"
            last_sync_at = raw.get("last_sync_at")
            if last_sync_at is not None:
                last_sync_at = str(last_sync_at).strip() or None
            return {
                "enabled": bool(raw.get("enabled", False)),
                "last_sync_at": last_sync_at,
                "last_sync_status": status,
                "last_sync_message": _sanitize_message(raw.get("last_sync_message") or ""),
            }

    def _write_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            status = str(data.get("last_sync_status") or "never")
            if status not in _VALID_STATUSES:
                status = "never"
            last_sync_at = data.get("last_sync_at")
            if last_sync_at is not None:
                last_sync_at = str(last_sync_at).strip() or None
            clean = {
                "enabled": bool(data.get("enabled", False)),
                "last_sync_at": last_sync_at,
                "last_sync_status": status,
                "last_sync_message": _sanitize_message(
                    data.get("last_sync_message") or "",
                    secrets=self._known_secrets(),
                ),
            }
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix="mobile-sync-",
                suffix=".tmp",
                dir=self.settings_path.parent,
            )
            try:
                payload = json.dumps(clean, indent=2, allow_nan=False).encode("utf-8")
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_name, self.settings_path)
            finally:
                if os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
            return dict(clean)

    def get_settings(self) -> dict[str, Any]:
        return dict(self._read_settings())

    def is_enabled(self) -> bool:
        return bool(self._read_settings()["enabled"])

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            current = self._read_settings()
            current["enabled"] = bool(enabled)
            return self._write_settings(current)

    # ── HTTP / credential helpers ──────────────────────────────────────

    def _get_transport(self) -> httpx.BaseTransport | None:
        if self._transport is not None:
            return self._transport
        return getattr(self.client, "transport", None)

    def _known_secrets(self) -> tuple[str, ...]:
        state = getattr(self.client, "state", None) or {}
        secrets: list[str] = []
        for key in ("device_secret", "activation_key"):
            val = state.get(key)
            if val:
                secrets.append(str(val))
        return tuple(secrets)

    def _credentials(self) -> tuple[str, str]:
        lock = getattr(self.client, "_lock", None)
        if lock is not None:
            with lock:
                state = dict(getattr(self.client, "state", None) or {})
        else:
            state = dict(getattr(self.client, "state", None) or {})
        device_id = str(state.get("device_id") or "").strip()
        device_secret = str(state.get("device_secret") or "").strip()
        if not device_id or not device_secret:
            raise ValueError("Desktop device credentials are not initialized.")
        return device_id, device_secret

    def _server_url(self) -> str:
        config = getattr(self.client, "config", None) or {}
        url = str(config.get("server_url") or "").strip().rstrip("/")
        parsed = urlsplit(url)
        is_loopback = parsed.hostname in ("127.0.0.1", "localhost")
        allowed_schemes = ("https", "http") if is_loopback else ("https",)
        if (
            parsed.scheme not in allowed_schemes
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Licensing server URL is not configured securely.")
        return url

    def _headers(self, device_id: str, device_secret: str) -> dict[str, str]:
        return {
            "X-Device-Id": device_id,
            "X-Device-Secret": device_secret,
            "Content-Type": "application/json",
        }

    def _record_sync_result(
        self,
        *,
        status: str,
        message: str,
        synced_at: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            current = self._read_settings()
            current["last_sync_status"] = status
            current["last_sync_message"] = _sanitize_message(
                message, secrets=self._known_secrets()
            )
            if synced_at is not None:
                current["last_sync_at"] = synced_at
            return self._write_settings(current)

    # ── sync & device approval API ─────────────────────────────────────

    def push_snapshot(
        self,
        today: Any = None,
        *,
        force: bool = False,
        db_path: str | os.PathLike[str] | None = None,
    ) -> dict[str, Any]:
        """Build read-only snapshot and upload to ``/owner/desktop/sync``."""
        current = self._read_settings()
        if not current["enabled"] and not force:
            return {
                "ok": False,
                "skipped": True,
                "reason": "disabled",
                "status": current["last_sync_status"],
                "last_sync_at": current["last_sync_at"],
                "message": "Mobile app sync is disabled.",
            }

        secrets = self._known_secrets()
        try:
            url = self._server_url()
            device_id, device_secret = self._credentials()
            payload = self._snapshot_builder(db_path=db_path, today=today)
            body_bytes = json.dumps(payload, allow_nan=False).encode("utf-8")
            if len(body_bytes) > MAX_SNAPSHOT_BYTES:
                msg = "Snapshot payload exceeds 5 MB limit."
                self._record_sync_result(status="error", message=msg)
                return {
                    "ok": False,
                    "skipped": False,
                    "status": "error",
                    "status_code": None,
                    "message": msg,
                }

            with httpx.Client(
                timeout=httpx.Timeout(12.0, connect=5.0),
                verify=True,
                follow_redirects=False,
                transport=self._get_transport(),
            ) as http:
                response = http.post(
                    f"{url}/owner/desktop/sync",
                    content=body_bytes,
                    headers=self._headers(device_id, device_secret),
                )

            if response.status_code == 200:
                resp_data = response.json() if response.content else {}
                synced_at = str(
                    resp_data.get("synced_at")
                    or datetime.now(timezone.utc).isoformat()
                )
                bills_n = len(payload.get("bills") or [])
                stock_n = len(payload.get("stock") or [])
                msg = f"Synced {bills_n} bills, {stock_n} stock batches"
                self._record_sync_result(
                    status="ok",
                    message=msg,
                    synced_at=synced_at,
                )
                log.info("mobile_sync outcome=OK bills=%d stock=%d", bills_n, stock_n)
                return {
                    "ok": True,
                    "skipped": False,
                    "status": "ok",
                    "status_code": 200,
                    "synced_at": synced_at,
                    "message": msg,
                    "data": resp_data,
                }

            msg = _safe_error_detail(response, secrets=secrets)
            self._record_sync_result(status="error", message=msg)
            log.warning("mobile_sync outcome=HTTP_%s", response.status_code)
            return {
                "ok": False,
                "skipped": False,
                "status": "error",
                "status_code": response.status_code,
                "message": msg,
            }
        except httpx.TimeoutException:
            msg = "Sync timed out contacting server."
        except httpx.ConnectError:
            msg = "Server unreachable (offline)."
        except httpx.HTTPError as exc:
            msg = f"Network error: {_sanitize_message(str(exc), secrets=secrets)}"
        except Exception as exc:
            msg = _sanitize_message(str(exc) or exc.__class__.__name__, secrets=secrets)

        self._record_sync_result(status="error", message=msg)
        log.warning("mobile_sync outcome=ERROR reason=%s", msg)
        return {
            "ok": False,
            "skipped": False,
            "status": "error",
            "status_code": None,
            "message": msg,
        }

    def fetch_pending_mobiles(self) -> dict[str, Any]:
        """Fetch pending & approved mobile devices for this shop's license."""
        secrets = self._known_secrets()
        try:
            url = self._server_url()
            device_id, device_secret = self._credentials()
            with httpx.Client(
                timeout=httpx.Timeout(8.0, connect=4.0),
                verify=True,
                follow_redirects=False,
                transport=self._get_transport(),
            ) as http:
                response = http.get(
                    f"{url}/owner/desktop/pending",
                    headers=self._headers(device_id, device_secret),
                )
            if response.status_code == 200:
                data = response.json() if response.content else {}
                return {
                    "ok": True,
                    "status_code": 200,
                    "license_id": data.get("license_id"),
                    "mobile_limit": int(data.get("mobile_limit") or 0),
                    "approved_count": int(data.get("approved_count") or 0),
                    "pending": list(data.get("pending") or []),
                    "approved": list(data.get("approved") or []),
                }
            return {
                "ok": False,
                "status_code": response.status_code,
                "error": _safe_error_detail(response, secrets=secrets),
                "pending": [],
                "approved": [],
                "mobile_limit": 0,
                "approved_count": 0,
            }
        except httpx.TimeoutException:
            err = "Request timed out."
        except httpx.ConnectError:
            err = "Server unreachable."
        except Exception as exc:
            err = _sanitize_message(str(exc) or exc.__class__.__name__, secrets=secrets)
        return {
            "ok": False,
            "status_code": None,
            "error": err,
            "pending": [],
            "approved": [],
            "mobile_limit": 0,
            "approved_count": 0,
        }

    def _post_device_action(self, mobile_id: str, action: str) -> dict[str, Any]:
        clean_id = str(mobile_id or "").strip()
        if not _SAFE_ID_RE.fullmatch(clean_id):
            return {
                "ok": False,
                "action": action,
                "mobile_id": clean_id,
                "status_code": None,
                "error": "Invalid mobile device ID.",
            }
        secrets = self._known_secrets()
        try:
            url = self._server_url()
            device_id, device_secret = self._credentials()
            with httpx.Client(
                timeout=httpx.Timeout(8.0, connect=4.0),
                verify=True,
                follow_redirects=False,
                transport=self._get_transport(),
            ) as http:
                response = http.post(
                    f"{url}/owner/desktop/devices/{clean_id}/{action}",
                    json={},
                    headers=self._headers(device_id, device_secret),
                )
            if response.status_code == 200:
                data = response.json() if response.content else {}
                log.info("mobile_device_action action=%s mobile_id=%s outcome=OK", action, clean_id)
                return {
                    "ok": True,
                    "action": action,
                    "mobile_id": clean_id,
                    "status_code": 200,
                    "data": data,
                }
            return {
                "ok": False,
                "action": action,
                "mobile_id": clean_id,
                "status_code": response.status_code,
                "error": _safe_error_detail(response, secrets=secrets),
            }
        except httpx.TimeoutException:
            err = "Request timed out."
        except httpx.ConnectError:
            err = "Server unreachable."
        except Exception as exc:
            err = _sanitize_message(str(exc) or exc.__class__.__name__, secrets=secrets)
        return {
            "ok": False,
            "action": action,
            "mobile_id": clean_id,
            "status_code": None,
            "error": err,
        }

    def allow_mobile(self, mobile_id: str) -> dict[str, Any]:
        return self._post_device_action(mobile_id, "allow")

    def deny_mobile(self, mobile_id: str) -> dict[str, Any]:
        return self._post_device_action(mobile_id, "deny")

    def revoke_mobile(self, mobile_id: str) -> dict[str, Any]:
        return self._post_device_action(mobile_id, "revoke")
