"""Owner mobile app and desktop sync router; strictly tenant-isolated per license."""
from datetime import datetime
import hmac
import json
import secrets
from typing import Literal
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from license_server.models import Customer, Device, License, MobileDevice, OwnerAuditLog, ShopSyncSnapshot
from license_server.security import digest, utc

MAX_SYNC_PAYLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_PENDING_PER_LICENSE = 5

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
    platform: str = Field(default="web", max_length=30)

    @field_validator("device_name", mode="before")
    @classmethod
    def clean_device_name(cls, value):
        text = str(value or "").strip()
        return text[:120] if text else "Owner Mobile"

    @field_validator("device_model", mode="before")
    @classmethod
    def clean_device_model(cls, value):
        return str(value or "").strip()[:120]

    @field_validator("platform", mode="before")
    @classmethod
    def clean_platform(cls, value):
        text = str(value or "").strip()
        return text[:30] if text else "web"

    @model_validator(mode="after")
    def require_key(self):
        key = (self.license_key or self.activation_key or "").strip()
        if not key:
            raise ValueError("License key is required")
        return self

    def resolved_key(self) -> str:
        return (self.license_key or self.activation_key or "").strip()


class DesktopMobileRevokeBody(BaseModel):
    reason: str = Field(default="Revoked on desktop", max_length=500)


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


def _serialize_mobile_for_desktop(mobile: MobileDevice) -> dict:
    return {
        "device_id": mobile.id,
        "id": mobile.id,
        "device_name": mobile.device_name,
        "device_model": mobile.device_model,
        "platform": mobile.platform,
        "status": mobile.status,
        "status_reason": mobile.status_reason,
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
        "phone": party.get("phone", ""),
        "city": party.get("city", ""),
        "balance": float(party.get("balance") or 0.0),
        "balance_type": party.get("balance_type", ""),
        "ledger_count": len(ledger),
    }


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
            if client_ip and mobile.ip_address != client_ip:
                mobile.ip_address = client_ip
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
        throttle(session, f"owner-connect-ip:{client_ip}", 10, 900)
        key_for_throttle = str(uuid.UUID(raw_key)).lower() if _is_uuid(raw_key) else raw_key
        throttle(session, f"owner-connect-key:{digest(key_for_throttle, settings.pepper)}", 10, 900)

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
            owner_audit(
                session,
                event="mobile_connect_failed",
                actor="mobile",
                detail="Unknown license key",
                ip_address=client_ip,
            )
            session.commit()
            raise HTTPException(401, "Invalid license key")

        now = clock()
        valid, lic_status = _license_validity(lic, now)
        if not valid:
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

        limit = settings.owner_mobile_limit
        approved_count = (
            session.scalar(
                select(func.count())
                .select_from(MobileDevice)
                .where(MobileDevice.license_id == lic.id, MobileDevice.status == "approved")
            )
            or 0
        )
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

        pending_count = (
            session.scalar(
                select(func.count())
                .select_from(MobileDevice)
                .where(MobileDevice.license_id == lic.id, MobileDevice.status == "pending")
            )
            or 0
        )
        if pending_count >= MAX_PENDING_PER_LICENSE:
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
        mobile_id = str(uuid.uuid4())
        customer = session.get(Customer, lic.customer_id)
        shop_name = customer.name if customer else ""

        session.add(
            MobileDevice(
                id=mobile_id,
                license_id=lic.id,
                device_name=body.device_name,
                device_model=body.device_model,
                platform=body.platform,
                token_hash=digest(mobile_token, settings.pepper),
                status="pending",
                status_reason="Waiting for approval on desktop app",
                created_at=now,
                last_seen=now,
                ip_address=client_ip,
            )
        )
        owner_audit(
            session,
            license_id=lic.id,
            mobile_device_id=mobile_id,
            event="mobile_connect_requested",
            actor="mobile",
            detail=f"{body.device_name} ({body.platform})",
            ip_address=client_ip,
        )
        session.commit()
        return {
            "device_id": mobile_id,
            "mobile_token": mobile_token,
            "status": "pending",
            "shop_name": shop_name,
            "mobile_limit": limit,
            "message": "Waiting for approval on desktop app",
        }

    @router.get("/owner/status")
    def owner_status(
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
            mobile.last_seen = now
            if client_ip and mobile.ip_address != client_ip:
                mobile.ip_address = client_ip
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
        }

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
            return {
                "has_snapshot": False,
                "last_synced_at": None,
                "shop": {"name": cust.name if cust else ""},
                "business_date": None,
                "summary": None,
            }
        payload = snapshot.payload or {}
        return {
            "has_snapshot": True,
            "last_synced_at": utc(snapshot.synced_at).isoformat(),
            "shop": payload.get("shop") or {},
            "business_date": payload.get("business_date"),
            "summary": payload.get("summary") or {},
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
            "pending": [_serialize_mobile_for_desktop(m) for m in pending_rows],
            "approved": [_serialize_mobile_for_desktop(m) for m in approved_rows],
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
