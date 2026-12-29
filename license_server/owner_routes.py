"""Owner mobile app and desktop sync router; strictly tenant-isolated per license."""
from datetime import date, datetime
import hashlib
import hmac
import json
import logging
import re
import secrets
from typing import Literal
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from license_server.models import (
    BillShareLog,
    Customer,
    Device,
    DeviceLocationLog,
    License,
    MobileDevice,
    OwnerAuditLog,
    ShopSyncSnapshot,
)
from license_server.security import digest, utc

log = logging.getLogger("license_server.owner_routes")

MAX_SYNC_PAYLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_PENDING_PER_LICENSE = 5
MAX_LOCATION_HISTORY_PER_DEVICE = 50

OWNER_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
}


class OwnerConnectRequest(BaseModel):
    license_key: str | None = Field(default=None, max_length=200)
    activation_key: str | None = Field(default=None, max_length=200)
    device_name: str = Field(default="Owner Mobile", max_length=120)
    device_model: str = Field(default="", max_length=120)
    manufacturer: str = Field(default="", max_length=120)
    platform: str = Field(default="web", max_length=30)
    os_version: str = Field(default="", max_length=60)
    app_version: str = Field(default="", max_length=60)
    app_build: str = Field(default="", max_length=40)
    install_id: str = Field(default="", max_length=128)
    language: str = Field(default="", max_length=30)
    timezone: str = Field(default="", max_length=80)
    location_sharing: str = Field(default="unknown", max_length=40)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(default=None, ge=0.0, le=100000.0)

    @field_validator("device_name", mode="before")
    @classmethod
    def clean_device_name(cls, value):
        text = str(value or "").strip()
        return text[:120] if text else "Owner Mobile"

    @field_validator("device_model", "manufacturer", mode="before")
    @classmethod
    def clean_short_hw(cls, value):
        return str(value or "").strip()[:120]

    @field_validator("platform", mode="before")
    @classmethod
    def clean_platform(cls, value):
        text = str(value or "").strip()
        return text[:30] if text else "web"

    @field_validator("os_version", "app_version", mode="before")
    @classmethod
    def clean_version(cls, value):
        return str(value or "").strip()[:60]

    @field_validator("app_build", "location_sharing", mode="before")
    @classmethod
    def clean_small_str(cls, value):
        return str(value or "").strip()[:40]

    @field_validator("install_id", mode="before")
    @classmethod
    def clean_install_id(cls, value):
        return str(value or "").strip()[:128]

    @field_validator("language", mode="before")
    @classmethod
    def clean_language(cls, value):
        return str(value or "").strip()[:30]

    @field_validator("timezone", mode="before")
    @classmethod
    def clean_timezone(cls, value):
        return str(value or "").strip()[:80]

    @model_validator(mode="after")
    def require_key_and_coords(self):
        key = (self.license_key or self.activation_key or "").strip()
        if not key:
            raise ValueError("License key is required")
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both lat and lng are required when sending location")
        return self

    def resolved_key(self) -> str:
        return (self.license_key or self.activation_key or "").strip()


class MobileLocationUpdate(BaseModel):
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(default=None, ge=0.0, le=100000.0)
    source: str = Field(default="open", max_length=30)
    location_sharing: str = Field(default="granted", max_length=40)
    os_version: str | None = Field(default=None, max_length=60)
    app_version: str | None = Field(default=None, max_length=60)
    app_build: str | None = Field(default=None, max_length=40)
    language: str | None = Field(default=None, max_length=30)
    timezone: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def validate_pair(self):
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both lat and lng are required")
        return self


class BillShareLogRequest(BaseModel):
    bill_id: str | int = Field(default="")
    bill_no: str = Field(default="", max_length=80)
    amount: float = Field(default=0.0)
    share_type: Literal[
        "pdf_share",
        "pdf_download",
        "whatsapp_text",
        "text_share",
        "udhari_reminder",
        "expiry_share",
        "gst_summary_share",
    ] = "pdf_share"


class DesktopMobileRevokeBody(BaseModel):
    reason: str = Field(default="Revoked on desktop", max_length=500)


def compute_mobile_fingerprint(
    *,
    manufacturer: str = "",
    device_model: str = "",
    platform: str = "",
    os_version: str = "",
    install_id: str = "",
) -> str:
    """Deterministic SHA-256 device fingerprint from non-hardware-restricted app/device traits."""
    m = (manufacturer or "").strip().lower()
    d = (device_model or "").strip().lower()
    p = (platform or "").strip().lower()
    o = (os_version or "").strip().lower()
    iid = (install_id or "").strip()
    if not (m or d or iid):
        return ""
    raw = f"{m}|{d}|{p}|{o}|{iid}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mobile_location_status_label(mobile: MobileDevice) -> str:
    if mobile.last_lat is not None and mobile.last_lng is not None:
        return mobile.location_sharing or "granted"
    if not (mobile.app_version or "").strip():
        return "location not shared (old app version)"
    return mobile.location_sharing or "not_shared"


def _has_revoked_fingerprint(session: Session, mobile: MobileDevice) -> bool:
    if mobile.status == "revoked":
        return True
    if mobile.revoked_at is not None:
        return True
    fp = (mobile.fingerprint_hash or "").strip()
    if not fp:
        return False
    found = session.scalar(
        select(MobileDevice.id)
        .where(
            MobileDevice.fingerprint_hash == fp,
            or_(MobileDevice.status == "revoked", MobileDevice.revoked_at.is_not(None)),
        )
        .limit(1)
    )
    return found is not None


def _record_mobile_location(
    session: Session,
    mobile: MobileDevice,
    *,
    lat: float | None,
    lng: float | None,
    accuracy_m: float | None,
    location_sharing: str,
    source: str,
    client_ip: str | None,
    now: datetime,
) -> None:
    mobile.location_sharing = (location_sharing or ("granted" if lat is not None else "unknown"))[:40]
    mobile.last_seen = now
    if client_ip:
        mobile.ip_address = client_ip
        mobile.last_ip = client_ip
    if lat is not None and lng is not None:
        mobile.last_lat = float(lat)
        mobile.last_lng = float(lng)
        mobile.location_accuracy_m = float(accuracy_m) if accuracy_m is not None else None
        mobile.location_at = now
        session.add(
            DeviceLocationLog(
                id=str(uuid.uuid4()),
                mobile_device_id=mobile.id,
                license_id=mobile.license_id,
                lat=float(lat),
                lng=float(lng),
                accuracy_m=float(accuracy_m) if accuracy_m is not None else None,
                ip_address=client_ip,
                source=(source or "open")[:30],
                recorded_at=now,
            )
        )
        session.flush()
        stale_ids = list(
            session.scalars(
                select(DeviceLocationLog.id)
                .where(DeviceLocationLog.mobile_device_id == mobile.id)
                .order_by(DeviceLocationLog.recorded_at.desc(), DeviceLocationLog.id.desc())
                .offset(MAX_LOCATION_HISTORY_PER_DEVICE)
            )
        )
        if stale_ids:
            session.execute(delete(DeviceLocationLog).where(DeviceLocationLog.id.in_(stale_ids)))


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _days_to_expiry(item: dict) -> float | None:
    val = item.get("days_to_expiry")
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _is_low_stock(item: dict) -> bool:
    if "is_low_stock" in item and item["is_low_stock"] is not None:
        return bool(item["is_low_stock"])
    qty = float(item.get("qty") or 0)
    reorder = float(item.get("reorder_level") or 0)
    return reorder > 0 and qty <= reorder


def _matches_query(query_lower: str, *fields) -> bool:
    if not query_lower:
        return True
    return any(query_lower in str(f or "").lower() for f in fields)


def _serialize_mobile_for_desktop(mobile: MobileDevice, *, revoked_fingerprint: bool = False) -> dict:
    # Security: never expose exact GPS coordinates (last_lat/last_lng) on desktop routes.
    return {
        "device_id": mobile.id,
        "id": mobile.id,
        "device_name": mobile.device_name,
        "device_model": mobile.device_model,
        "manufacturer": getattr(mobile, "manufacturer", "") or "",
        "platform": mobile.platform,
        "os_version": getattr(mobile, "os_version", "") or "",
        "app_version": getattr(mobile, "app_version", "") or "",
        "status": mobile.status,
        "status_reason": mobile.status_reason,
        "connect_count": int(getattr(mobile, "connect_count", 1) or 1),
        "revoked_fingerprint": bool(revoked_fingerprint),
        "created_at": utc(mobile.created_at).isoformat(),
        "approved_at": utc(mobile.approved_at).isoformat() if mobile.approved_at else None,
        "last_seen": utc(mobile.last_seen).isoformat(),
        "ip_address": mobile.ip_address,
    }


def _serialize_party_summary(party: dict, default_type: str) -> dict:
    ledger = party.get("ledger") or []
    return {
        "party_id": party.get("party_id") if party.get("party_id") is not None else party.get("id"),
        "party_type": party.get("party_type") or default_type,
        "name": party.get("name", ""),
        "phone": str(party.get("phone") or "").strip(),
        "city": party.get("city", ""),
        "balance": float(party.get("balance") or 0.0),
        "balance_type": party.get("balance_type", ""),
        "ledger_count": len(ledger),
    }


def _empty_alerts() -> dict:
    return {
        "expired": [],
        "expiring_30": [],
        "expiring_60": [],
        "expiring_90": [],
        "low_stock": [],
        "drug_licence_alerts": [],
        "drug_licence_counts": {
            "total": 0,
            "expired": 0,
            "expiring_7": 0,
            "expiring_30": 0,
            "expiring_90": 0,
        },
        "counts": {
            "expired": 0,
            "expiring_30": 0,
            "expiring_60": 0,
            "expiring_90": 0,
            "expiring_60_cum": 0,
            "expiring_90_cum": 0,
            "low_stock": 0,
        },
        "values": {
            "expired_mrp": 0.0,
            "expiring_30_mrp": 0.0,
            "expiring_60_mrp": 0.0,
            "expiring_90_mrp": 0.0,
        },
    }


_DL_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%Y/%m/%d",
    "%d.%m.%Y",
)

_DL_FORMS = (
    ("dl_20_expiry", "Form 20", "Drug Licence (Form 20)"),
    ("dl_21_expiry", "Form 21", "Drug Licence (Form 21)"),
    ("dl_20c_expiry", "Form 20C", "Drug Licence (Form 20C)"),
)


def _parse_dl_date(raw_val) -> date | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, datetime):
        return raw_val.date()
    if isinstance(raw_val, date):
        return raw_val
    text = str(raw_val).strip()
    if not text:
        return None
    for fmt in _DL_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _summarize_dl_counts(dl_alerts: list[dict]) -> dict[str, int]:
    counts = {
        "total": 0,
        "expired": 0,
        "expiring_7": 0,
        "expiring_30": 0,
        "expiring_90": 0,
    }
    for entry in dl_alerts:
        if not isinstance(entry, dict):
            continue
        bucket = str(entry.get("bucket") or "")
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


def _evaluate_dl_alerts_from_shop(shop: dict | None, ref_date: date | None) -> tuple[list[dict], dict[str, int]]:
    if not isinstance(shop, dict) or ref_date is None:
        return [], _summarize_dl_counts([])
    tokens = [t.strip() for t in re.split(r"[,;\n]+", str(shop.get("licence") or "")) if t.strip()]
    alerts: list[tuple[int, int, dict]] = []
    for idx, (key, form, label) in enumerate(_DL_FORMS):
        raw_val = shop.get(key)
        if key == "dl_20_expiry" and not str(raw_val or "").strip():
            raw_val = shop.get("shop_licence_expiry") or ""
        parsed = _parse_dl_date(raw_val)
        if parsed is None:
            continue
        days_left = (parsed - ref_date).days
        if days_left > 90:
            continue
        if days_left <= 0:
            bucket, window_days, severity, is_expired = "expired", 0, "CRITICAL", True
        elif days_left <= 7:
            bucket, window_days, severity, is_expired = "7d", 7, "URGENT", False
        elif days_left <= 30:
            bucket, window_days, severity, is_expired = "30d", 30, "WARNING", False
        else:
            bucket, window_days, severity, is_expired = "90d", 90, "NOTICE", False

        lic_no = ""
        form_up = form.upper()
        for tok in tokens:
            up = tok.upper()
            if form_up == "FORM 20C" and up.startswith("20C"):
                lic_no = tok
                break
            if form_up == "FORM 21" and up.startswith("21"):
                lic_no = tok
                break
            if form_up == "FORM 20" and up.startswith("20") and not up.startswith("20C"):
                lic_no = tok
                break

        subject = f"{label} [{lic_no}]" if lic_no else label
        expiry_iso = parsed.isoformat()
        if days_left < 0:
            msg = f"{subject} expired {-days_left} day{'s' if abs(days_left) != 1 else ''} ago ({expiry_iso})"
        elif days_left == 0:
            msg = f"{subject} expires today ({expiry_iso})"
        elif days_left == 1:
            msg = f"{subject} expires in 1 day ({expiry_iso})"
        else:
            msg = f"{subject} expires in {days_left} days ({expiry_iso})"

        alerts.append((
            days_left,
            idx,
            {
                "key": key,
                "form": form,
                "label": label,
                "licence_no": lic_no,
                "expiry_raw": str(raw_val).strip(),
                "expiry_iso": expiry_iso,
                "days_left": days_left,
                "bucket": bucket,
                "window_days": window_days,
                "severity": severity,
                "is_alert": True,
                "is_expired": is_expired,
                "message": msg,
            },
        ))
    alerts.sort(key=lambda item: (item[0], item[1]))
    dl_list = [item[2] for item in alerts]
    return dl_list, _summarize_dl_counts(dl_list)


def _empty_gst_period() -> dict:
    zero_tax = {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0}
    return {
        "label": "",
        "output_gst": dict(zero_tax),
        "input_gst": dict(zero_tax),
        "net_payable": dict(zero_tax),
        "sales_bill_count": 0,
        "purchase_bill_count": 0,
        "sales_gst_not_recorded_count": 0,
        "purchase_gst_not_recorded_count": 0,
    }


def _empty_reports() -> dict:
    return {
        "has_data": False,
        "daily_sales_30d": [],
        "month_comparison": {
            "current_month_label": "",
            "last_month_label": "",
            "current_month_sales": 0.0,
            "last_month_sales": 0.0,
            "current_month_bills": 0,
            "last_month_bills": 0,
            "pct_change": None,
        },
        "top_items_month": [],
        "gst_summary": {
            "current_month": _empty_gst_period(),
            "last_month": _empty_gst_period(),
        },
    }


def _compute_legacy_alerts(stock_items: list) -> dict:
    """Compute fallback alerts from a legacy snapshot's stock list (excluding expired from low_stock)."""
    alerts = _empty_alerts()
    expired: list[dict] = []
    expiring_30: list[dict] = []
    expiring_60: list[dict] = []
    expiring_90: list[dict] = []
    active_by_item: dict[object, dict] = {}

    for item in stock_items:
        if not isinstance(item, dict):
            continue
        qty = float(item.get("qty") or 0.0)
        reorder = float(item.get("reorder_level") or 0.0)
        mrp = float(item.get("mrp") or 0.0)
        raw_mrp_value = item.get("mrp_value")
        mrp_value = round(float(raw_mrp_value) if raw_mrp_value is not None else max(qty, 0.0) * mrp, 2)
        days = _days_to_expiry(item)
        expiry_bucket = str(item.get("expiry_bucket") or "").strip().lower()
        is_expired = bool(item.get("is_expired")) or (days is not None and days < 0) or expiry_bucket == "expired"

        batch_row = {
            "batch_id": item.get("batch_id"),
            "item_id": item.get("item_id"),
            "item_name": item.get("item_name", ""),
            "company_name": item.get("company_name", ""),
            "batch_no": item.get("batch_no", ""),
            "expiry": item.get("expiry", ""),
            "expiry_iso": item.get("expiry_iso"),
            "days_to_expiry": days,
            "qty": qty,
            "reorder_level": reorder,
            "mrp": mrp,
            "mrp_value": mrp_value,
        }

        if qty > 0 and days is not None:
            if days < 0:
                expired.append(batch_row)
            elif days <= 30:
                expiring_30.append(batch_row)
            elif days <= 60:
                expiring_60.append(batch_row)
            elif days <= 90:
                expiring_90.append(batch_row)

        if not is_expired:
            item_key = item.get("item_id")
            if item_key is None:
                item_key = (item.get("item_name", ""), item.get("company_name", ""))
            agg = active_by_item.get(item_key)
            if agg is None:
                active_by_item[item_key] = {
                    "item_id": item.get("item_id"),
                    "item_name": item.get("item_name", ""),
                    "company_name": item.get("company_name", ""),
                    "batch_no": item.get("batch_no", ""),
                    "expiry": item.get("expiry", ""),
                    "qty": max(qty, 0.0),
                    "reorder_level": reorder,
                    "mrp": mrp,
                    "mrp_value": mrp_value,
                    "active_batches": 1 if qty > 0 else 0,
                }
            else:
                agg["qty"] += max(qty, 0.0)
                agg["mrp_value"] = round(agg["mrp_value"] + mrp_value, 2)
                if qty > 0:
                    agg["active_batches"] += 1
                if reorder > agg["reorder_level"]:
                    agg["reorder_level"] = reorder
                if not agg["batch_no"] and item.get("batch_no"):
                    agg["batch_no"] = item.get("batch_no", "")
                    agg["expiry"] = item.get("expiry", "")
                    agg["mrp"] = mrp

    low_stock = []
    for agg in active_by_item.values():
        if agg["reorder_level"] > 0 and agg["qty"] <= agg["reorder_level"]:
            agg["qty"] = round(agg["qty"], 2)
            low_stock.append(agg)

    expired.sort(key=lambda r: (r["days_to_expiry"] if r["days_to_expiry"] is not None else 0, str(r["item_name"])))
    expiring_30.sort(key=lambda r: (r["days_to_expiry"] if r["days_to_expiry"] is not None else 0, str(r["item_name"])))
    expiring_60.sort(key=lambda r: (r["days_to_expiry"] if r["days_to_expiry"] is not None else 0, str(r["item_name"])))
    expiring_90.sort(key=lambda r: (r["days_to_expiry"] if r["days_to_expiry"] is not None else 0, str(r["item_name"])))
    low_stock.sort(key=lambda r: (r["qty"] - r["reorder_level"], str(r["item_name"])))

    alerts["expired"] = expired
    alerts["expiring_30"] = expiring_30
    alerts["expiring_60"] = expiring_60
    alerts["expiring_90"] = expiring_90
    alerts["low_stock"] = low_stock
    alerts["counts"] = {
        "expired": len(expired),
        "expiring_30": len(expiring_30),
        "expiring_60": len(expiring_60),
        "expiring_90": len(expiring_90),
        "expiring_60_cum": len(expiring_30) + len(expiring_60),
        "expiring_90_cum": len(expiring_30) + len(expiring_60) + len(expiring_90),
        "low_stock": len(low_stock),
    }
    alerts["values"] = {
        "expired_mrp": round(sum(r["mrp_value"] for r in expired), 2),
        "expiring_30_mrp": round(sum(r["mrp_value"] for r in expiring_30), 2),
        "expiring_60_mrp": round(sum(r["mrp_value"] for r in expiring_60), 2),
        "expiring_90_mrp": round(sum(r["mrp_value"] for r in expiring_90), 2),
    }
    return alerts


def _resolve_snapshot_alerts(payload: dict, ref_date: date | None = None) -> dict:
    raw_alerts = payload.get("alerts")
    effective_ref = _parse_dl_date(payload.get("business_date")) or ref_date
    if isinstance(raw_alerts, dict):
        empty = _empty_alerts()
        resolved = dict(empty)
        resolved.update(raw_alerts)
        if not isinstance(raw_alerts.get("counts"), dict):
            resolved["counts"] = empty["counts"]
        if not isinstance(raw_alerts.get("values"), dict):
            resolved["values"] = empty["values"]
        if isinstance(raw_alerts.get("drug_licence_alerts"), list):
            if not isinstance(raw_alerts.get("drug_licence_counts"), dict):
                resolved["drug_licence_counts"] = _summarize_dl_counts(
                    raw_alerts["drug_licence_alerts"]
                )
        else:
            dl_list, dl_counts = _evaluate_dl_alerts_from_shop(
                payload.get("shop"), effective_ref
            )
            resolved["drug_licence_alerts"] = dl_list
            resolved["drug_licence_counts"] = dl_counts
        return resolved
    alerts = _compute_legacy_alerts(payload.get("stock") or [])
    dl_list, dl_counts = _evaluate_dl_alerts_from_shop(payload.get("shop"), effective_ref)
    alerts["drug_licence_alerts"] = dl_list
    alerts["drug_licence_counts"] = dl_counts
    return alerts


def _resolve_shop_name(snapshot: ShopSyncSnapshot | None, lic: License, session: Session) -> str:
    if snapshot:
        if snapshot.shop_name:
            return snapshot.shop_name
        payload_shop = (snapshot.payload or {}).get("shop") or {}
        if isinstance(payload_shop, dict) and payload_shop.get("name"):
            return str(payload_shop.get("name"))
    cust = session.get(Customer, lic.customer_id) if lic.customer_id else None
    return cust.name if cust else ""


def _license_validity(lic: License | None, now: datetime) -> tuple[bool, str]:
    if not lic:
        return False, "UNKNOWN"
    if lic.status == "DISABLED":
        return False, "REVOKED"
    if lic.status == "ARCHIVED":
        return False, "ARCHIVED"
    if utc(lic.expires_at) <= now:
        return False, "EXPIRED"
    return True, "ACTIVE"


def create_owner_router(settings, sessions, clock, throttle, request_ip, shutdown_registry=None):
    router = APIRouter()

    def db():
        with sessions() as session:
            yield session

    def owner_audit(
        session: Session,
        *,
        event: str,
        actor: str,
        license_id: str | None = None,
        mobile_device_id: str | None = None,
        desktop_device_id: str | None = None,
        detail: str = "",
        ip_address: str | None = None,
    ) -> None:
        session.add(
            OwnerAuditLog(
                id=str(uuid.uuid4()),
                license_id=license_id,
                mobile_device_id=mobile_device_id,
                desktop_device_id=desktop_device_id,
                event=event,
                actor=actor[:100],
                detail=detail,
                ip_address=ip_address,
                created_at=clock(),
            )
        )

    def require_mobile(request: Request, session: Session = Depends(db)) -> MobileDevice:
        auth_header = request.headers.get("Authorization", "")
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise HTTPException(401, "Mobile authentication required")
        raw_token = parts[1].strip()
        mobile = session.scalar(
            select(MobileDevice).where(MobileDevice.token_hash == digest(raw_token, settings.pepper))
        )
        if not mobile:
            raise HTTPException(401, "Invalid mobile token")
        return mobile

    def require_approved_mobile(
        request: Request,
        auth_mobile: MobileDevice = Depends(require_mobile),
        session: Session = Depends(db),
    ) -> tuple[MobileDevice, License, ShopSyncSnapshot | None]:
        now = clock()
        mobile = session.get(MobileDevice, auth_mobile.id)
        if not mobile or mobile.status != "approved":
            status_label = mobile.status if mobile else "unknown"
            raise HTTPException(403, f"Mobile device access is {status_label}")
        lic = session.get(License, mobile.license_id)
        valid, status_name = _license_validity(lic, now)
        if not valid:
            raise HTTPException(403, f"License is {status_name.lower()}")
        client_ip = request_ip(request)
        last_seen_dt = utc(mobile.last_seen) if mobile.last_seen else None
        needs_touch = (
            last_seen_dt is None
            or (now - last_seen_dt).total_seconds() >= 60
            or (client_ip and mobile.ip_address != client_ip)
        )
        if needs_touch:
            mobile.last_seen = now
            if client_ip and (mobile.ip_address != client_ip or mobile.last_ip != client_ip):
                mobile.ip_address = client_ip
                mobile.last_ip = client_ip
            session.commit()
        snapshot = session.scalar(
            select(ShopSyncSnapshot).where(ShopSyncSnapshot.license_id == mobile.license_id)
        )
        return mobile, lic, snapshot

    def require_desktop(request: Request, session: Session = Depends(db)) -> tuple[Device, License]:
        raw_id = (request.headers.get("X-Device-Id") or "").strip()
        raw_secret = request.headers.get("X-Device-Secret") or ""
        if not raw_id or not raw_secret:
            raise HTTPException(401, "Desktop device credentials required")
        try:
            device_id = str(uuid.UUID(raw_id))
        except ValueError as exc:
            raise HTTPException(401, "Invalid desktop device credentials") from exc
        device = session.get(Device, device_id)
        if not device or device.secret_hash in ("", None, "PRE_AUTHORIZED"):
            raise HTTPException(401, "Desktop device credentials rejected")
        if not hmac.compare_digest(device.secret_hash, digest(raw_secret, settings.pepper)):
            raise HTTPException(401, "Desktop device credentials rejected")
        if device.status != "AUTHORIZED" or not device.license_id:
            raise HTTPException(403, "Desktop device is not authorized")
        lic = session.get(License, device.license_id)
        valid, status_name = _license_validity(lic, clock())
        if not valid:
            raise HTTPException(403, f"License is {status_name.lower()}")
        return device, lic

    @router.options("/owner/{path:path}")
    def owner_preflight(path: str):
        return Response(status_code=204, headers=OWNER_CORS_HEADERS)

    @router.post("/owner/connect")
    def owner_connect(body: OwnerConnectRequest, request: Request, session: Session = Depends(db)):
        client_ip = request_ip(request)
        raw_key = body.resolved_key()
        resolved_license_id: str | None = None
        resolved_mobile_id: str | None = None
        issued_token: str | None = None

        def _check_throttle_and_audit(throttle_key: str, limit: int, reason_tag: str, *, license_id: str | None = None):
            try:
                throttle(session, throttle_key, limit, 900, wait_message=True)
            except HTTPException as exc:
                if exc.status_code == 429:
                    owner_audit(
                        session,
                        license_id=license_id,
                        event="mobile_connect_throttled",
                        actor="mobile",
                        detail=f"429 {reason_tag}",
                        ip_address=client_ip,
                    )
                    session.commit()
                raise

        try:
            # Generous IP abuse protection; valid-key reconnects are never key-throttled.
            _check_throttle_and_audit(f"owner-connect-ip:{client_ip}", 60, "IP safety limit")
            key_for_throttle = str(uuid.UUID(raw_key)).lower() if _is_uuid(raw_key) else raw_key

            clean_key = raw_key.lower()
            lic = session.scalar(
                select(License).where(func.lower(License.id) == clean_key).with_for_update()
            )
            if not lic:
                lic = session.scalar(
                    select(License)
                    .where(License.activation_hash == digest(raw_key, settings.pepper))
                    .with_for_update()
                )
            if not lic:
                _check_throttle_and_audit(f"owner-connect-fail-ip:{client_ip}", 10, "failed connect IP limit")
                _check_throttle_and_audit(
                    f"owner-connect-fail-key:{digest(key_for_throttle, settings.pepper)}",
                    10,
                    "failed connect key limit",
                )
                owner_audit(
                    session,
                    event="mobile_connect_failed",
                    actor="mobile",
                    detail="Unknown license key",
                    ip_address=client_ip,
                )
                session.commit()
                raise HTTPException(401, "Invalid license key")

            resolved_license_id = lic.id
            now = clock()
            valid, lic_status = _license_validity(lic, now)
            if not valid:
                _check_throttle_and_audit(
                    f"owner-connect-fail-ip:{client_ip}", 10, "invalid license IP limit", license_id=lic.id
                )
                _check_throttle_and_audit(
                    f"owner-connect-fail-key:{digest(key_for_throttle, settings.pepper)}",
                    10,
                    "invalid license key limit",
                    license_id=lic.id,
                )
                owner_audit(
                    session,
                    license_id=lic.id,
                    event="mobile_connect_rejected",
                    actor="mobile",
                    detail=f"License status {lic_status}",
                    ip_address=client_ip,
                )
                session.commit()
                raise HTTPException(403, f"License is {lic_status.lower()}")

            fp_hash = compute_mobile_fingerprint(
                manufacturer=body.manufacturer,
                device_model=body.device_model,
                platform=body.platform,
                os_version=body.os_version,
                install_id=body.install_id,
            )
            existing_same_install: MobileDevice | None = None
            if body.install_id:
                existing_same_install = session.scalar(
                    select(MobileDevice)
                    .where(
                        MobileDevice.license_id == lic.id,
                        MobileDevice.install_id == body.install_id,
                    )
                    .order_by(MobileDevice.created_at.desc())
                    .limit(1)
                    .with_for_update()
                )

            revoked_fp_match = False
            if existing_same_install and (existing_same_install.status == "revoked" or existing_same_install.revoked_at is not None):
                revoked_fp_match = True
            elif fp_hash:
                revoked_fp_match = (
                    session.scalar(
                        select(MobileDevice.id)
                        .where(
                            MobileDevice.fingerprint_hash == fp_hash,
                            or_(MobileDevice.status == "revoked", MobileDevice.revoked_at.is_not(None)),
                        )
                        .limit(1)
                    )
                    is not None
                )

            limit = settings.owner_mobile_limit
            approved_query = select(func.count()).select_from(MobileDevice).where(
                MobileDevice.license_id == lic.id,
                MobileDevice.status == "approved",
            )
            if existing_same_install and existing_same_install.status == "approved":
                approved_query = approved_query.where(MobileDevice.id != existing_same_install.id)
            approved_count = session.scalar(approved_query) or 0
            if approved_count >= limit:
                owner_audit(
                    session,
                    license_id=lic.id,
                    event="mobile_connect_limit_reached",
                    actor="mobile",
                    detail=f"{approved_count}/{limit} mobile devices approved",
                    ip_address=client_ip,
                )
                session.commit()
                raise HTTPException(409, f"Mobile device limit reached ({approved_count}/{limit})")

            pending_query = select(func.count()).select_from(MobileDevice).where(
                MobileDevice.license_id == lic.id,
                MobileDevice.status == "pending",
            )
            if existing_same_install and existing_same_install.status == "pending":
                pending_query = pending_query.where(MobileDevice.id != existing_same_install.id)
            pending_count = session.scalar(pending_query) or 0
            if pending_count >= MAX_PENDING_PER_LICENSE and not (existing_same_install and existing_same_install.status == "approved"):
                owner_audit(
                    session,
                    license_id=lic.id,
                    event="mobile_connect_pending_cap",
                    actor="mobile",
                    detail=f"Pending requests cap reached ({pending_count})",
                    ip_address=client_ip,
                )
                session.commit()
                raise HTTPException(
                    429,
                    "Too many pending mobile approval requests. Please approve or deny existing requests on the desktop app.",
                )

            mobile_token = secrets.token_urlsafe(48)
            issued_token = mobile_token
            customer = session.get(Customer, lic.customer_id) if lic.customer_id else None
            shop_name = customer.name if customer else ""
            default_loc_status = (
                body.location_sharing
                if body.location_sharing and body.location_sharing != "unknown"
                else ("granted" if (body.lat is not None and body.lng is not None) else ("pending_permission" if body.app_version else "unknown"))
            )

            if existing_same_install is not None:
                mobile_obj = existing_same_install
                mobile_id = mobile_obj.id
                resolved_mobile_id = mobile_id
                was_revoked = mobile_obj.status == "revoked"
                mobile_obj.device_name = body.device_name
                mobile_obj.device_model = body.device_model
                mobile_obj.manufacturer = body.manufacturer
                mobile_obj.platform = body.platform
                mobile_obj.os_version = body.os_version
                mobile_obj.app_version = body.app_version
                mobile_obj.app_build = body.app_build
                mobile_obj.fingerprint_hash = fp_hash
                mobile_obj.language = body.language
                mobile_obj.timezone = body.timezone
                mobile_obj.token_hash = digest(mobile_token, settings.pepper)
                mobile_obj.connect_count = int(mobile_obj.connect_count or 1) + 1
                if not mobile_obj.created_at:
                    mobile_obj.created_at = now
                if not mobile_obj.first_seen:
                    mobile_obj.first_seen = mobile_obj.created_at or now
                mobile_obj.last_seen = now
                mobile_obj.ip_address = client_ip
                mobile_obj.last_ip = client_ip
                if was_revoked:
                    mobile_obj.status = "pending"
                    mobile_obj.status_reason = "Previously revoked device requested reconnect"
                elif mobile_obj.status == "pending":
                    mobile_obj.status_reason = (
                        "Matched previously revoked fingerprint; waiting for desktop approval"
                        if revoked_fp_match
                        else "Waiting for approval on desktop app"
                    )
                target_status = mobile_obj.status
                audit_event = "mobile_reconnected"
            else:
                mobile_id = str(uuid.uuid4())
                resolved_mobile_id = mobile_id
                mobile_obj = MobileDevice(
                    id=mobile_id,
                    license_id=lic.id,
                    device_name=body.device_name,
                    device_model=body.device_model,
                    manufacturer=body.manufacturer,
                    platform=body.platform,
                    os_version=body.os_version,
                    app_version=body.app_version,
                    app_build=body.app_build,
                    install_id=body.install_id,
                    fingerprint_hash=fp_hash,
                    language=body.language,
                    timezone=body.timezone,
                    token_hash=digest(mobile_token, settings.pepper),
                    status="pending",
                    status_reason=(
                        "Matched previously revoked fingerprint; waiting for desktop approval"
                        if revoked_fp_match
                        else "Waiting for approval on desktop app"
                    ),
                    created_at=now,
                    first_seen=now,
                    connect_count=1,
                    last_seen=now,
                    ip_address=client_ip,
                    last_ip=client_ip,
                    location_sharing=default_loc_status,
                )
                session.add(mobile_obj)
                target_status = "pending"
                audit_event = "mobile_connect_requested"

            session.flush()
            if body.lat is not None and body.lng is not None:
                _record_mobile_location(
                    session,
                    mobile_obj,
                    lat=body.lat,
                    lng=body.lng,
                    accuracy_m=body.accuracy_m,
                    location_sharing=default_loc_status,
                    source="connect",
                    client_ip=client_ip,
                    now=now,
                )
            else:
                mobile_obj.location_sharing = default_loc_status

            owner_audit(
                session,
                license_id=lic.id,
                mobile_device_id=mobile_id,
                event=audit_event,
                actor="mobile",
                detail=f"{body.device_name} ({body.platform}){' [revoked-fp]' if revoked_fp_match else ''}",
                ip_address=client_ip,
            )
            session.commit()
            return {
                "device_id": mobile_id,
                "mobile_token": mobile_token,
                "status": target_status,
                "shop_name": shop_name,
                "mobile_limit": limit,
                "connect_count": int(mobile_obj.connect_count or 1),
                "revoked_fingerprint": bool(revoked_fp_match),
                "message": "Connected" if target_status == "approved" else "Waiting for approval on desktop app",
            }
        except HTTPException:
            raise
        except Exception as exc:
            ref_id = uuid.uuid4().hex[:10]
            log.exception("owner_connect unexpected error ref=%s", ref_id)
            try:
                session.rollback()
            except Exception:
                pass
            raw_err = " ".join(str(exc or "").split())
            for secret_val in (raw_key, issued_token, settings.pepper):
                if secret_val and len(secret_val) >= 4:
                    raw_err = raw_err.replace(secret_val, "[redacted]")
            err_summary = f"ref={ref_id} {exc.__class__.__name__}: {raw_err}"[:300]
            try:
                with sessions() as err_session:
                    err_ts = clock()
                    err_session.add(
                        OwnerAuditLog(
                            id=str(uuid.uuid4()),
                            license_id=resolved_license_id,
                            mobile_device_id=resolved_mobile_id,
                            desktop_device_id=None,
                            event="mobile_connect_error",
                            actor="mobile",
                            detail=err_summary,
                            ip_address=client_ip,
                            created_at=err_ts,
                        )
                    )
                    err_session.commit()
            except Exception:
                pass
            raise HTTPException(500, f"Connect failed on server, reference {ref_id}") from exc

    @router.get("/owner/status")
    def owner_status(
        request: Request,
        auth_mobile: MobileDevice = Depends(require_mobile),
        session: Session = Depends(db),
    ):
        mobile = session.get(MobileDevice, auth_mobile.id)
        now = clock()
        client_ip = request_ip(request)
        if mobile and mobile.status != "revoked":
            last_seen_dt = utc(mobile.last_seen) if mobile.last_seen else None
            needs_touch = (
                last_seen_dt is None
                or (now - last_seen_dt).total_seconds() >= 60
                or (client_ip and (mobile.ip_address != client_ip or mobile.last_ip != client_ip))
            )
            if needs_touch:
                mobile.last_seen = now
                if client_ip and (mobile.ip_address != client_ip or mobile.last_ip != client_ip):
                    mobile.ip_address = client_ip
                    mobile.last_ip = client_ip
                session.commit()

        lic = session.get(License, mobile.license_id)
        cust = session.get(Customer, lic.customer_id) if lic else None
        snap = session.get(ShopSyncSnapshot, mobile.license_id)
        license_valid, license_status = _license_validity(lic, now)
        shop_name = snap.shop_name if snap and snap.shop_name else (cust.name if cust else "")
        reason = mobile.status_reason or ""
        if not license_valid and mobile.status != "revoked":
            reason = f"License is {license_status.lower()}"
        return {
            "device_id": mobile.id,
            "device_name": mobile.device_name,
            "status": mobile.status,
            "license_valid": license_valid,
            "license_status": license_status,
            "shop_name": shop_name,
            "last_synced_at": utc(snap.synced_at).isoformat() if snap else None,
            "reason": reason,
            "location_sharing": mobile.location_sharing,
            "location_at": utc(mobile.location_at).isoformat() if mobile.location_at else None,
        }

    @router.post("/owner/location")
    def owner_update_location(
        body: MobileLocationUpdate,
        request: Request,
        auth_mobile: MobileDevice = Depends(require_mobile),
        session: Session = Depends(db),
    ):
        mobile = session.scalar(
            select(MobileDevice).where(MobileDevice.id == auth_mobile.id).with_for_update()
        )
        if not mobile or mobile.status == "revoked":
            raise HTTPException(403, "Mobile device access is revoked")
        lic = session.get(License, mobile.license_id)
        valid, status_name = _license_validity(lic, clock())
        if not valid:
            raise HTTPException(403, f"License is {status_name.lower()}")
        now = clock()
        client_ip = request_ip(request)
        if body.os_version is not None:
            mobile.os_version = body.os_version.strip()[:60]
        if body.app_version is not None:
            mobile.app_version = body.app_version.strip()[:60]
        if body.app_build is not None:
            mobile.app_build = body.app_build.strip()[:40]
        if body.language is not None:
            mobile.language = body.language.strip()[:30]
        if body.timezone is not None:
            mobile.timezone = body.timezone.strip()[:80]
        _record_mobile_location(
            session,
            mobile,
            lat=body.lat,
            lng=body.lng,
            accuracy_m=body.accuracy_m,
            location_sharing=body.location_sharing,
            source=body.source,
            client_ip=client_ip,
            now=now,
        )
        session.commit()
        return {
            "ok": True,
            "location_sharing": mobile.location_sharing,
            "location_at": utc(mobile.location_at).isoformat() if mobile.location_at else None,
        }

    @router.post("/owner/bill-share-log")
    def owner_bill_share_log(
        body: BillShareLogRequest,
        request: Request,
        ctx=Depends(require_approved_mobile),
        session: Session = Depends(db),
    ):
        mobile, lic, _ = ctx
        now = clock()
        client_ip = request_ip(request)
        entry_id = str(uuid.uuid4())
        session.add(
            BillShareLog(
                id=entry_id,
                license_id=lic.id,
                mobile_device_id=mobile.id,
                bill_id=str(body.bill_id or "")[:80],
                bill_no=(body.bill_no or "").strip()[:80],
                amount=float(body.amount or 0.0),
                share_type=body.share_type,
                device_name=mobile.device_name or "",
                device_model=mobile.device_model or "",
                shared_at=now,
            )
        )
        owner_audit(
            session,
            license_id=lic.id,
            mobile_device_id=mobile.id,
            event="bill_shared",
            actor="mobile",
            detail=f"{body.share_type}: {(body.bill_no or body.bill_id)} ({body.amount:.2f})",
            ip_address=client_ip,
        )
        session.commit()
        return {"ok": True, "id": entry_id, "shared_at": utc(now).isoformat()}

    @router.post("/owner/logout")
    def owner_logout(
        request: Request,
        auth_mobile: MobileDevice = Depends(require_mobile),
        session: Session = Depends(db),
    ):
        mobile = session.scalar(
            select(MobileDevice).where(MobileDevice.id == auth_mobile.id).with_for_update()
        )
        now = clock()
        client_ip = request_ip(request)
        if mobile.status != "revoked":
            mobile.status = "revoked"
            mobile.status_reason = "Owner logged out from mobile"
            mobile.revoked_at = now
        owner_audit(
            session,
            license_id=mobile.license_id,
            mobile_device_id=mobile.id,
            event="mobile_logout",
            actor="mobile",
            detail="Owner logged out from mobile",
            ip_address=client_ip,
        )
        session.commit()
        return {"ok": True}

    @router.get("/owner/summary")
    def owner_summary(
        ctx=Depends(require_approved_mobile),
        session: Session = Depends(db),
    ):
        mobile, lic, snapshot = ctx
        if not snapshot:
            cust = session.get(Customer, lic.customer_id)
            empty_alerts = _empty_alerts()
            return {
                "has_snapshot": False,
                "last_synced_at": None,
                "shop": {"name": cust.name if cust else ""},
                "business_date": None,
                "summary": None,
                "alerts_summary": {
                    "counts": empty_alerts["counts"],
                    "values": empty_alerts["values"],
                    "drug_licence_alerts": empty_alerts["drug_licence_alerts"],
                    "drug_licence_counts": empty_alerts["drug_licence_counts"],
                },
            }
        payload = snapshot.payload or {}
        alerts = _resolve_snapshot_alerts(payload, ref_date=clock().date())
        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "shop": payload.get("shop") or {},
            "business_date": payload.get("business_date"),
            "summary": payload.get("summary") or {},
            "alerts_summary": {
                "counts": alerts.get("counts") or {},
                "values": alerts.get("values") or {},
                "drug_licence_alerts": alerts.get("drug_licence_alerts") or [],
                "drug_licence_counts": alerts.get("drug_licence_counts") or {},
            },
        }

    @router.get("/owner/alerts")
    def owner_alerts(
        ctx=Depends(require_approved_mobile),
        session: Session = Depends(db),
    ):
        _, lic, snapshot = ctx
        shop_name = _resolve_shop_name(snapshot, lic, session)
        if not snapshot:
            return {
                "synced_at": None,
                "shop_name": shop_name,
                "alerts": _empty_alerts(),
            }
        payload = snapshot.payload or {}
        return {
            "synced_at": utc(snapshot.synced_at).isoformat(),
            "shop_name": shop_name,
            "alerts": _resolve_snapshot_alerts(payload, ref_date=clock().date()),
        }

    @router.get("/owner/reports")
    def owner_reports(
        ctx=Depends(require_approved_mobile),
        session: Session = Depends(db),
    ):
        _, lic, snapshot = ctx
        shop_name = _resolve_shop_name(snapshot, lic, session)
        if not snapshot:
            return {
                "synced_at": None,
                "shop_name": shop_name,
                "reports": _empty_reports(),
            }
        payload = snapshot.payload or {}
        raw_reports = payload.get("reports")
        if isinstance(raw_reports, dict):
            reports_out = dict(raw_reports)
            reports_out["has_data"] = bool(raw_reports.get("has_data", True))
        else:
            reports_out = _empty_reports()
        return {
            "synced_at": utc(snapshot.synced_at).isoformat(),
            "shop_name": shop_name,
            "reports": reports_out,
        }

    @router.get("/owner/stock")
    def owner_stock(
        q: str = Query(default="", max_length=200),
        filter: Literal["all", "low_stock", "expiring_30", "expiring_60", "expiring_90", "expired"] = "all",
        limit: int = Query(default=200, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        ctx=Depends(require_approved_mobile),
    ):
        _, _, snapshot = ctx
        if not snapshot:
            return {
                "has_snapshot": False,
                "last_synced_at": None,
                "total": 0,
                "counts": {
                    "all": 0,
                    "low_stock": 0,
                    "expiring_30": 0,
                    "expiring_60": 0,
                    "expiring_90": 0,
                    "expired": 0,
                },
                "items": [],
            }
        payload = snapshot.payload or {}
        stock_items = payload.get("stock") or []

        counts = {
            "all": len(stock_items),
            "low_stock": 0,
            "expiring_30": 0,
            "expiring_60": 0,
            "expiring_90": 0,
            "expired": 0,
        }
        for item in stock_items:
            if _is_low_stock(item):
                counts["low_stock"] += 1
            days = _days_to_expiry(item)
            if days is not None:
                if days < 0:
                    counts["expired"] += 1
                else:
                    if days <= 30:
                        counts["expiring_30"] += 1
                    if days <= 60:
                        counts["expiring_60"] += 1
                    if days <= 90:
                        counts["expiring_90"] += 1

        q_lower = q.strip().lower()
        filtered = []
        for item in stock_items:
            if not _matches_query(
                q_lower,
                item.get("item_name"),
                item.get("company_name"),
                item.get("batch_no"),
                item.get("unit_name"),
            ):
                continue
            if filter == "low_stock":
                if not _is_low_stock(item):
                    continue
            elif filter != "all":
                days = _days_to_expiry(item)
                if days is None:
                    continue
                if filter == "expired" and not (days < 0):
                    continue
                if filter == "expiring_30" and not (0 <= days <= 30):
                    continue
                if filter == "expiring_60" and not (0 <= days <= 60):
                    continue
                if filter == "expiring_90" and not (0 <= days <= 90):
                    continue
            filtered.append(item)

        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "total": len(filtered),
            "counts": counts,
            "items": filtered[offset : offset + limit],
        }

    @router.get("/owner/outstanding")
    def owner_outstanding(
        type_: Literal["all", "customer", "supplier"] = Query(default="all", alias="type"),
        q: str = Query(default="", max_length=200),
        ctx=Depends(require_approved_mobile),
    ):
        _, _, snapshot = ctx
        if not snapshot:
            return {
                "has_snapshot": False,
                "last_synced_at": None,
                "totals": {"customer_receivable": 0.0, "supplier_payable": 0.0},
                "customers": [],
                "suppliers": [],
            }
        payload = snapshot.payload or {}
        outstanding = payload.get("outstanding") or {}
        summary = payload.get("summary") or {}
        raw_customers = outstanding.get("customers") or []
        raw_suppliers = outstanding.get("suppliers") or []

        cust_total = summary.get("customer_outstanding_total")
        if cust_total is None:
            cust_total = round(sum(float(c.get("balance") or 0.0) for c in raw_customers), 2)
        supp_total = summary.get("supplier_outstanding_total")
        if supp_total is None:
            supp_total = round(sum(float(s.get("balance") or 0.0) for s in raw_suppliers), 2)

        q_lower = q.strip().lower()
        customers = []
        if type_ in ("all", "customer"):
            customers = [
                _serialize_party_summary(c, "customer")
                for c in raw_customers
                if _matches_query(q_lower, c.get("name"), c.get("phone"), c.get("city"))
            ]
        suppliers = []
        if type_ in ("all", "supplier"):
            suppliers = [
                _serialize_party_summary(s, "supplier")
                for s in raw_suppliers
                if _matches_query(q_lower, s.get("name"), s.get("phone"), s.get("city"))
            ]
        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "totals": {
                "customer_receivable": float(cust_total),
                "supplier_payable": float(supp_total),
            },
            "customers": customers,
            "suppliers": suppliers,
        }

    @router.get("/owner/outstanding/{party_type}/{party_id}")
    def owner_outstanding_detail(
        party_type: Literal["customer", "supplier"],
        party_id: str,
        ctx=Depends(require_approved_mobile),
    ):
        _, _, snapshot = ctx
        if not snapshot:
            raise HTTPException(404, "Party not found")
        payload = snapshot.payload or {}
        outstanding = payload.get("outstanding") or {}
        group_key = "customers" if party_type == "customer" else "suppliers"
        parties = outstanding.get(group_key) or []
        match = next(
            (
                p
                for p in parties
                if str(p.get("party_id") if p.get("party_id") is not None else p.get("id")) == str(party_id)
            ),
            None,
        )
        if not match:
            raise HTTPException(404, "Party not found")
        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "party": _serialize_party_summary(match, party_type),
            "ledger": match.get("ledger") or [],
        }

    @router.get("/owner/bills")
    def owner_bills(
        q: str = Query(default="", max_length=200),
        sale_type: Literal["all", "Cash", "Credit"] = "all",
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        ctx=Depends(require_approved_mobile),
    ):
        _, _, snapshot = ctx
        if not snapshot:
            return {
                "has_snapshot": False,
                "last_synced_at": None,
                "total": 0,
                "bills": [],
            }
        payload = snapshot.payload or {}
        raw_bills = payload.get("bills") or []
        q_lower = q.strip().lower()
        target_type = sale_type.lower()

        filtered = []
        for bill in raw_bills:
            if target_type != "all":
                if str(bill.get("sale_type") or "").strip().lower() != target_type:
                    continue
            if not _matches_query(
                q_lower,
                bill.get("bill_no"),
                bill.get("patient_name"),
                bill.get("customer_name"),
                bill.get("doctor_name"),
            ):
                continue
            summary_bill = {k: v for k, v in bill.items() if k != "items"}
            if summary_bill.get("items_count") is None:
                summary_bill["items_count"] = len(bill.get("items") or [])
            filtered.append(summary_bill)

        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "total": len(filtered),
            "bills": filtered[offset : offset + limit],
        }

    @router.get("/owner/bills/{bill_id}")
    def owner_bill_detail(
        bill_id: str,
        ctx=Depends(require_approved_mobile),
    ):
        _, _, snapshot = ctx
        if not snapshot:
            raise HTTPException(404, "Bill not found")
        payload = snapshot.payload or {}
        raw_bills = payload.get("bills") or []
        match = next(
            (b for b in raw_bills if str(b.get("id")) == str(bill_id)),
            None,
        )
        if not match:
            raise HTTPException(404, "Bill not found")
        bill_data = dict(match)
        bill_data["items"] = bill_data.get("items") or []
        if bill_data.get("items_count") is None:
            bill_data["items_count"] = len(bill_data["items"])
        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "shop": payload.get("shop") or {},
            "bill": bill_data,
        }

    @router.get("/owner/desktop/pending")
    def desktop_pending(
        ctx=Depends(require_desktop),
        session: Session = Depends(db),
    ):
        device, _ = ctx
        pending_rows = list(
            session.scalars(
                select(MobileDevice)
                .where(MobileDevice.license_id == device.license_id, MobileDevice.status == "pending")
                .order_by(MobileDevice.created_at.asc(), MobileDevice.id)
            )
        )
        approved_rows = list(
            session.scalars(
                select(MobileDevice)
                .where(MobileDevice.license_id == device.license_id, MobileDevice.status == "approved")
                .order_by(MobileDevice.approved_at.desc(), MobileDevice.created_at.desc())
            )
        )
        return {
            "license_id": device.license_id,
            "mobile_limit": settings.owner_mobile_limit,
            "approved_count": len(approved_rows),
            "pending": [
                _serialize_mobile_for_desktop(
                    m,
                    revoked_fingerprint=_has_revoked_fingerprint(session, m),
                )
                for m in pending_rows
            ],
            "approved": [
                _serialize_mobile_for_desktop(
                    m,
                    revoked_fingerprint=_has_revoked_fingerprint(session, m),
                )
                for m in approved_rows
            ],
        }

    @router.post("/owner/desktop/devices/{mobile_id}/allow")
    def desktop_allow_mobile(
        mobile_id: uuid.UUID,
        request: Request,
        ctx=Depends(require_desktop),
        session: Session = Depends(db),
    ):
        device, _ = ctx
        session.scalar(
            select(License).where(License.id == device.license_id).with_for_update()
        )
        mobile = session.scalar(
            select(MobileDevice).where(MobileDevice.id == str(mobile_id)).with_for_update()
        )
        if not mobile or mobile.license_id != device.license_id:
            raise HTTPException(404, "Mobile device not found")
        if mobile.status == "revoked":
            raise HTTPException(409, "Revoked mobile device cannot be approved")
        if mobile.status == "approved":
            return {
                "ok": True,
                "device_id": mobile.id,
                "status": mobile.status,
                "approved_at": utc(mobile.approved_at).isoformat() if mobile.approved_at else None,
            }

        approved_count = (
            session.scalar(
                select(func.count())
                .select_from(MobileDevice)
                .where(MobileDevice.license_id == device.license_id, MobileDevice.status == "approved")
            )
            or 0
        )
        if approved_count >= settings.owner_mobile_limit:
            raise HTTPException(
                409,
                f"Mobile device limit reached ({approved_count}/{settings.owner_mobile_limit})",
            )

        now = clock()
        mobile.status = "approved"
        mobile.status_reason = "Approved on desktop"
        mobile.approved_at = now
        mobile.approved_by_device_id = device.id
        mobile.revoked_at = None
        owner_audit(
            session,
            license_id=device.license_id,
            mobile_device_id=mobile.id,
            desktop_device_id=device.id,
            event="mobile_approved",
            actor=f"desktop:{device.id}",
            detail=mobile.device_name,
            ip_address=request_ip(request),
        )
        session.commit()
        return {
            "ok": True,
            "device_id": mobile.id,
            "status": "approved",
            "approved_at": utc(now).isoformat(),
        }

    @router.post("/owner/desktop/devices/{mobile_id}/deny")
    def desktop_deny_mobile(
        mobile_id: uuid.UUID,
        request: Request,
        ctx=Depends(require_desktop),
        session: Session = Depends(db),
    ):
        device, _ = ctx
        mobile = session.scalar(
            select(MobileDevice).where(MobileDevice.id == str(mobile_id)).with_for_update()
        )
        if not mobile or mobile.license_id != device.license_id:
            raise HTTPException(404, "Mobile device not found")
        if mobile.status == "approved":
            raise HTTPException(409, "Approved mobile device cannot be denied; revoke it instead")
        now = clock()
        mobile.status = "revoked"
        mobile.status_reason = "Denied on desktop"
        mobile.revoked_at = now
        owner_audit(
            session,
            license_id=device.license_id,
            mobile_device_id=mobile.id,
            desktop_device_id=device.id,
            event="mobile_denied",
            actor=f"desktop:{device.id}",
            detail="Denied on desktop",
            ip_address=request_ip(request),
        )
        session.commit()
        return {"ok": True, "device_id": mobile.id, "status": "revoked"}

    @router.post("/owner/desktop/devices/{mobile_id}/revoke")
    def desktop_revoke_mobile(
        mobile_id: uuid.UUID,
        request: Request,
        body: DesktopMobileRevokeBody | None = Body(default=None),
        ctx=Depends(require_desktop),
        session: Session = Depends(db),
    ):
        device, _ = ctx
        mobile = session.scalar(
            select(MobileDevice).where(MobileDevice.id == str(mobile_id)).with_for_update()
        )
        if not mobile or mobile.license_id != device.license_id:
            raise HTTPException(404, "Mobile device not found")
        now = clock()
        reason = (body.reason.strip() if body and body.reason else "") or "Revoked on desktop"
        mobile.status = "revoked"
        mobile.status_reason = reason
        mobile.revoked_at = now
        owner_audit(
            session,
            license_id=device.license_id,
            mobile_device_id=mobile.id,
            desktop_device_id=device.id,
            event="mobile_revoked",
            actor=f"desktop:{device.id}",
            detail=reason,
            ip_address=request_ip(request),
        )
        session.commit()
        return {"ok": True, "device_id": mobile.id, "status": "revoked"}

    @router.post("/owner/desktop/sync")
    async def desktop_sync(
        request: Request,
        ctx=Depends(require_desktop),
        session: Session = Depends(db),
    ):
        device, _ = ctx
        content_length = request.headers.get("Content-Length")
        if content_length is not None:
            try:
                if int(content_length) > MAX_SYNC_PAYLOAD_BYTES:
                    raise HTTPException(413, "Snapshot payload exceeds 5 MB limit")
            except ValueError as exc:
                raise HTTPException(400, "Invalid Content-Length header") from exc

        raw_body = await request.body()
        if len(raw_body) > MAX_SYNC_PAYLOAD_BYTES:
            raise HTTPException(413, "Snapshot payload exceeds 5 MB limit")

        content_encoding = (request.headers.get("content-encoding") or "").lower()
        if "gzip" in content_encoding:
            import zlib
            try:
                dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                raw_body = dec.decompress(raw_body, MAX_SYNC_PAYLOAD_BYTES + 1)
                if len(raw_body) > MAX_SYNC_PAYLOAD_BYTES or dec.unconsumed_tail:
                    raise HTTPException(413, "Snapshot payload exceeds 5 MB limit")
                tail = dec.flush(MAX_SYNC_PAYLOAD_BYTES + 1 - len(raw_body))
                raw_body += tail
                if len(raw_body) > MAX_SYNC_PAYLOAD_BYTES:
                    raise HTTPException(413, "Snapshot payload exceeds 5 MB limit")
            except HTTPException:
                raise
            except zlib.error as exc:
                raise HTTPException(400, "Invalid gzip payload") from exc

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(422, "Invalid snapshot JSON payload") from exc

        if not isinstance(payload, dict):
            raise HTTPException(422, "Snapshot payload must be a JSON object")

        schema_version = payload.get("schema_version")
        if not isinstance(schema_version, int) or isinstance(schema_version, bool) or schema_version != 1:
            raise HTTPException(422, "Unsupported or missing snapshot schema_version")

        shop = payload.get("shop")
        summary = payload.get("summary")
        stock = payload.get("stock")
        outstanding = payload.get("outstanding")
        bills = payload.get("bills")

        if (
            not isinstance(shop, dict)
            or not isinstance(summary, dict)
            or not isinstance(stock, list)
            or not isinstance(outstanding, dict)
            or not isinstance(bills, list)
        ):
            raise HTTPException(422, "Snapshot payload missing required sections")

        if "customers" in outstanding and not isinstance(outstanding["customers"], list):
            raise HTTPException(422, "Snapshot outstanding.customers must be a list")
        if "suppliers" in outstanding and not isinstance(outstanding["suppliers"], list):
            raise HTTPException(422, "Snapshot outstanding.suppliers must be a list")

        # Lock the parent License row so concurrent first syncs replace rather than race on insert.
        session.scalar(
            select(License).where(License.id == device.license_id).with_for_update()
        )
        now = clock()
        client_ip = request_ip(request)
        shop_name = str(shop.get("name") or "")[:200]

        snapshot = session.scalar(
            select(ShopSyncSnapshot)
            .where(ShopSyncSnapshot.license_id == device.license_id)
            .with_for_update()
        )
        if snapshot is None:
            snapshot = ShopSyncSnapshot(
                license_id=device.license_id,
                source_device_id=device.id,
                shop_name=shop_name,
                payload=payload,
                synced_at=now,
                updated_at=now,
            )
            session.add(snapshot)
        else:
            snapshot.source_device_id = device.id
            snapshot.shop_name = shop_name
            snapshot.payload = payload
            snapshot.synced_at = now
            snapshot.updated_at = now

        desktop_row = session.scalar(
            select(Device).where(Device.id == device.id).with_for_update()
        )
        if desktop_row:
            desktop_row.last_seen = now
            if client_ip and desktop_row.ip_address != client_ip:
                desktop_row.ip_address = client_ip
        if shutdown_registry is not None:
            shutdown_registry.mark_online(device.id)

        owner_audit(
            session,
            license_id=device.license_id,
            desktop_device_id=device.id,
            event="snapshot_synced",
            actor=f"desktop:{device.id}",
            detail=f"stock={len(stock)}, bills={len(bills)}",
            ip_address=client_ip,
        )
        session.commit()
        return {
            "ok": True,
            "license_id": device.license_id,
            "synced_at": utc(now).isoformat(),
        }

    return router
