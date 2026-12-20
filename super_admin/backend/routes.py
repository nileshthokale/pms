"""Developer-only administration over the existing licensing schema and security."""
from datetime import datetime, timedelta, timezone
import hmac
from pathlib import Path
import secrets
from typing import Literal
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, delete, func, or_, select, text
from sqlalchemy.orm import Session

from license_server.models import (
    AdminSession,
    Administrator,
    Alert,
    Audit,
    BillShareLog,
    Customer,
    Device,
    DeviceLocationLog,
    License,
    MobileDevice,
    OwnerAuditLog,
    RateLimit,
    ShopSyncSnapshot,
)
from license_server.security import digest, utc

class Login(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=512)


class DeviceAction(BaseModel):
    confirm: Literal[True]
    confirmed_device_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()


class LicenseAction(BaseModel):
    confirm: Literal[True]
    confirmed_license_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        return DeviceAction.nonblank(value)


class LicenseIssue(BaseModel):
    customer: str = Field(min_length=1, max_length=200)
    expires_at: datetime
    max_devices: int = Field(ge=1, le=1000)
    notes: str = Field(default="", max_length=1000)

    @field_validator("customer")
    @classmethod
    def nonblank_customer(cls, value: str):
        if not value.strip():
            raise ValueError("Customer / Pharmacy Name cannot be blank")
        return value.strip()

    @field_validator("expires_at")
    @classmethod
    def ensure_tz(cls, value: datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


class LicenseRenew(BaseModel):
    confirm: Literal[True]
    confirmed_license_id: uuid.UUID
    extension_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: datetime | None = None
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()

    @field_validator("expires_at")
    @classmethod
    def ensure_tz(cls, value: datetime | None):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


class LicenseEdit(BaseModel):
    confirm: Literal[True]
    confirmed_license_id: uuid.UUID
    customer_name: str | None = Field(default=None, max_length=200)
    max_devices: int | None = Field(default=None, ge=1, le=1000)
    expires_at: datetime | None = None
    notes: str | None = Field(default=None, max_length=1000)
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()

    @field_validator("expires_at")
    @classmethod
    def ensure_tz(cls, value: datetime | None):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


class LicenseArchive(BaseModel):
    confirm: Literal[True]
    confirmed_license_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()


class DeviceUnlink(BaseModel):
    confirm: Literal[True]
    confirmed_device_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()


class DeviceDelete(BaseModel):
    confirm: Literal[True]
    confirmed_device_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()


class DeviceAssign(BaseModel):
    confirmed_device_id: uuid.UUID
    license_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()


class DeviceAuthorize(BaseModel):
    device_id: uuid.UUID
    license_id: uuid.UUID
    reason: str = Field(default="Authorized by Super Admin", max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        v = (value or "Authorized by Super Admin").strip()
        return v if len(v) >= 3 else "Authorized by Super Admin"


class LicenseRegenerateKey(BaseModel):
    confirm: Literal[True]
    confirmed_license_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if len(value.strip()) < 3:
            raise ValueError("A meaningful reason is required")
        return value.strip()


class MobileDeviceAction(BaseModel):
    confirm: Literal[True]
    confirmed_mobile_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        return DeviceAction.nonblank(value)


class LicenseResetConnectLimit(BaseModel):
    confirm: Literal[True]
    confirmed_license_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=1000)
    ip_address: str = Field(default="", max_length=64)

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        return DeviceAction.nonblank(value)


def create_admin_router(settings, sessions, clock, audit, throttle, request_ip, shutdown_registry=None):
    if shutdown_registry is None:
        from license_server.app import ShutdownRegistry
        shutdown_registry = ShutdownRegistry()
    router = APIRouter()
    password_hasher = PasswordHasher()
    dummy_hash = password_hasher.hash(secrets.token_urlsafe(32))

    def db():
        with sessions() as session:
            yield session

    def deny(session, event, actor, message, code=403, device_id=None):
        audit(session, event, actor, device_id)
        session.commit()
        raise HTTPException(code, message)

    def check_origin(request, session, actor="anonymous"):
        expected = settings.admin_origin or str(request.base_url).rstrip("/")
        origin = request.headers.get("origin")
        if (origin and origin != expected) or (settings.vercel and origin != expected and request.method not in ("GET", "HEAD")):
            deny(session, "admin_origin_rejected", actor, "Invalid request origin")

    VIEW_AUDIT_WINDOW = timedelta(minutes=5)
    view_audit_seen: dict[tuple[str, str, str], datetime] = {}

    def _set_session_cookie(target_response: Response, token: str, request: Request) -> None:
        is_secure = settings.vercel or request.url.scheme == "https"
        target_response.set_cookie(
            settings.cookie_name,
            token,
            secure=is_secure,
            httponly=True,
            samesite="strict" if is_secure else "lax",
            max_age=settings.session_seconds,
            path="/admin",
        )

    def _resolve_session(request: Request, session: Session):
        token = request.cookies.get(settings.cookie_name, "")
        auth_session = session.get(AdminSession, digest(token, settings.pepper)) if token else None
        user = session.get(Administrator, auth_session.username) if auth_session else None
        now = clock()
        if (not auth_session or utc(auth_session.expires_at) <= now
                or not user or not user.active):
            return None, None, "", now
        return user, auth_session, token, now

    def _maybe_renew_session(
        session: Session,
        auth_session: AdminSession,
        token: str,
        now: datetime,
        request: Request,
        response: Response | None = None,
    ) -> bool:
        if request.url.path == "/admin/logout":
            return False
        half_window = timedelta(seconds=settings.session_seconds / 2)
        if utc(auth_session.expires_at) - now <= half_window:
            auth_session.expires_at = now + timedelta(seconds=settings.session_seconds)
            session.commit()
            if response is not None:
                _set_session_cookie(response, token, request)
            return True
        return False

    def record_view(session, user, event, device_id=None, *, token_hash: str | None = None):
        now = clock()
        if token_hash:
            key = (token_hash, event, str(device_id or ""))
            last_logged = view_audit_seen.get(key)
            if last_logged is not None and timedelta(0) <= (now - last_logged) < VIEW_AUDIT_WINDOW:
                return
            if len(view_audit_seen) > 2000:
                cutoff = now - VIEW_AUDIT_WINDOW
                for k in [k for k, ts in view_audit_seen.items() if ts <= cutoff]:
                    view_audit_seen.pop(k, None)
            view_audit_seen[key] = now
        audit(session, event, user.username, device_id)
        session.commit()

    def admin(request: Request, response: Response, session: Session = Depends(db)):
        user, auth_session, token, now = _resolve_session(request, session)
        if not auth_session or not user:
            deny(session, "admin_unauthenticated_request", "anonymous", "Developer login required", 401)
        if user.role != "DEVELOPER":
            deny(session, "admin_authorization_rejected", user.username, "Developer authorization required")
        if request.method not in ("GET", "HEAD"):
            csrf = request.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(digest(csrf, settings.pepper), auth_session.csrf_hash):
                deny(session, "admin_csrf_rejected", user.username, "Invalid CSRF token")
            check_origin(request, session, user.username)
        _maybe_renew_session(session, auth_session, token, now, request, response)
        return user, auth_session

    @router.post("/admin/login")
    def login(body: Login, request: Request, response: Response, session: Session = Depends(db)):
        check_origin(request, session)  # Login CSRF must also be rejected, before setting any cookie.
        throttle(session, "login-ip:" + request_ip(request), 10, 900)
        throttle(session, "login-user:" + body.username, 10, 900)
        user = session.get(Administrator, body.username)
        try:
            password_hasher.verify(user.password_hash if user else dummy_hash, body.password)
            valid = bool(user and user.active and user.role == "DEVELOPER")
        except (VerificationError, InvalidHashError):
            valid = False
        if not valid:
            audit(session, "admin_login_failed", "anonymous")
            session.commit()
            raise HTTPException(401, "Invalid developer credentials")
        token, csrf = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        session.add(AdminSession(token_hash=digest(token, settings.pepper), username=user.username,
                                 csrf_hash=digest(csrf, settings.pepper), csrf_value=csrf,
                                 expires_at=clock() + timedelta(seconds=settings.session_seconds)))
        audit(session, "admin_login", user.username)
        session.commit()
        _set_session_cookie(response, token, request)
        return {"csrf_token": csrf}

    @router.get("/admin/me")
    def me(auth=Depends(admin)):
        return {"username": auth[0].username, "csrf_token": auth[1].csrf_value, "environment": settings.environment}

    @router.post("/admin/logout")
    def logout(request: Request, response: Response, auth=Depends(admin), session: Session = Depends(db)):
        session.delete(auth[1])
        audit(session, "admin_logout", auth[0].username)
        session.commit()
        is_secure = settings.vercel or request.url.scheme == "https"
        response.delete_cookie(settings.cookie_name, path="/admin", secure=is_secure, httponly=True, samesite="strict" if is_secure else "lax")
        return {"ok": True}

    def device_record(d, l, c, a, now):
        is_closed = shutdown_registry.is_shut_down(d.id, d.last_seen)
        is_online = (not is_closed) and (utc(d.last_seen) >= now - timedelta(seconds=settings.heartbeat_threshold))
        if is_online:
            activity_status = "online"
        elif (not is_closed) and (utc(d.last_seen) >= now - timedelta(seconds=settings.recent_threshold)):
            activity_status = "recently_online"
        else:
            activity_status = "offline"

        return {"device_id": d.id, "status": d.status,
                "effective_status": "REVOKED" if d.status == "REVOKED" or l and l.status != "ACTIVE" else ("EXPIRED" if l and utc(l.expires_at) <= now else d.status),
                "detection": "NEW" if a and a.acknowledged_at is None else "SEEN",
                "online": is_online,
                "activity_status": activity_status,
                "activity": activity_status,
                "first_seen": utc(d.first_seen).isoformat(), "first_activation": utc(d.first_activation).isoformat() if d.first_activation else None,
                "last_seen": utc(d.last_seen).isoformat(), "app_version": d.app_version,
                "customer": c.name if c else None, "license_id": d.license_id,
                "license_status": l.status if l else None, "license_expires_at": utc(l.expires_at).isoformat() if l else None,
                "max_devices": l.max_devices if l else None, "ip_address": d.ip_address, "device_info": d.device_info}

    def device_query():
        return (select(Device, License, Customer, Alert)
                .outerjoin(License, Device.license_id == License.id)
                .outerjoin(Customer, License.customer_id == Customer.id)
                .outerjoin(Alert, Alert.device_id == Device.id))

    def _query_devices(session: Session, now: datetime, offset: int, limit: int,
                       activity: str, q: str, status: str, license_id: uuid.UUID | None) -> dict:
        query = device_query()
        threshold = now - timedelta(seconds=settings.heartbeat_threshold)
        recent_threshold = now - timedelta(seconds=settings.recent_threshold)
        shut_down_ids = shutdown_registry.active_shut_down_ids()
        if activity == "online":
            query = query.where(Device.last_seen >= threshold)
            if shut_down_ids:
                query = query.where(Device.id.not_in(shut_down_ids))
        elif activity in ("recent", "recently_online"):
            query = query.where(Device.last_seen >= recent_threshold, Device.last_seen < threshold)
            if shut_down_ids:
                query = query.where(Device.id.not_in(shut_down_ids))
        elif activity == "offline":
            if shut_down_ids:
                query = query.where(or_(Device.last_seen < threshold, Device.id.in_(shut_down_ids)))
            else:
                query = query.where(Device.last_seen < threshold)
        if q.strip():
            query = query.where(or_(*(column.icontains(q.strip(), autoescape=True) for column in
                                     (Device.id, Device.app_version, Customer.name, Device.license_id))))
        if license_id:
            query = query.where(Device.license_id == str(license_id))
        if status == "NEW":
            query = query.where(Alert.id.is_not(None), Alert.acknowledged_at.is_(None))
        elif status == "UNLINKED":
            query = query.where(Device.license_id.is_(None))
        elif status != "all":
            effective = case((or_(Device.status == "REVOKED", License.status == "DISABLED"), "REVOKED"),
                             (License.expires_at <= now, "EXPIRED"), else_=Device.status)
            query = query.where(effective == status)
        total = session.scalar(select(func.count()).select_from(query.with_only_columns(Device.id).subquery()))
        rows = session.execute(query.order_by(Device.first_seen.desc(), Device.id).offset(offset).limit(limit)).all()
        return {"heartbeat_threshold_seconds": settings.heartbeat_threshold, "recent_threshold_seconds": settings.recent_threshold,
                "server_time": now.isoformat(), "total": total,
                "devices": [device_record(d, l, c, a, now) for d, l, c, a in rows]}

    def _query_summary(session: Session, now: datetime) -> dict:
        shut_down_ids = shutdown_registry.active_shut_down_ids()
        def count(model, *conditions):
            return session.scalar(select(func.count()).select_from(model).where(*conditions))
        total = count(Device)
        if shut_down_ids:
            online = count(Device, Device.last_seen >= now - timedelta(seconds=settings.heartbeat_threshold), Device.id.not_in(shut_down_ids))
        else:
            online = count(Device, Device.last_seen >= now - timedelta(seconds=settings.heartbeat_threshold))
        offline = total - online
        recently_seen = count(Device, Device.last_seen >= now - timedelta(seconds=settings.recent_threshold))
        if shut_down_ids:
            recently_online = count(Device, Device.last_seen >= now - timedelta(seconds=settings.recent_threshold),
                                    Device.last_seen < now - timedelta(seconds=settings.heartbeat_threshold),
                                    Device.id.not_in(shut_down_ids))
        else:
            recently_online = count(Device, Device.last_seen >= now - timedelta(seconds=settings.recent_threshold),
                                    Device.last_seen < now - timedelta(seconds=settings.heartbeat_threshold))
        return {"total": total, "online": online, "offline": offline,
                "recently_seen": recently_seen, "recently_online": recently_online,
                "new_alerts": count(Alert, Alert.acknowledged_at.is_(None)), "revoked": count(Device, Device.status == "REVOKED"),
                "active_licenses": count(License, License.status == "ACTIVE", License.expires_at > now),
                "revoked_licenses": count(License, License.status == "DISABLED"),
                "expired_licenses": count(License, License.status == "ACTIVE", License.expires_at <= now),
                "archived_licenses": count(License, License.status == "ARCHIVED"),
                "total_licenses": count(License),
                "mobile_approved": count(MobileDevice, MobileDevice.status == "approved"),
                "mobile_pending": count(MobileDevice, MobileDevice.status == "pending"),
                "mobile_revoked": count(MobileDevice, MobileDevice.status == "revoked"),
                "mobile_total": count(MobileDevice),
                "heartbeat_threshold_seconds": settings.heartbeat_threshold, "recent_threshold_seconds": settings.recent_threshold}

    def _query_alerts(session: Session) -> list[dict]:
        rows = session.execute(select(Alert, Device, License, Customer).join(Device, Alert.device_id == Device.id)
                .outerjoin(License, Device.license_id == License.id).outerjoin(Customer, License.customer_id == Customer.id)
                .where(Alert.acknowledged_at.is_(None)).order_by(Alert.created_at.desc(), Alert.id).limit(500)).all()
        return [{"id": a.id, "device_id": a.device_id, "created_at": utc(a.created_at).isoformat(),
                 "first_seen": utc(d.first_seen).isoformat(), "customer": c.name if c else None,
                 "license_id": d.license_id, "app_version": d.app_version, "acknowledged": False} for a, d, l, c in rows]

    @router.get("/admin/devices")
    def devices(offset: int = 0, limit: int = 100,
                activity: Literal["all", "online", "recent", "recently_online", "offline"] = "all",
                q: str = Query(default="", max_length=200),
                status: Literal["all", "AUTHORIZED", "PENDING", "REVOKED", "EXPIRED", "LIMIT_REACHED", "NEW", "UNLINKED"] = "all",
                license_id: uuid.UUID | None = None, auth=Depends(admin), session: Session = Depends(db)):
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(422, "Invalid pagination")
        result = _query_devices(session, clock(), offset, limit, activity, q, status, license_id)
        record_view(session, auth[0], "admin_devices_viewed", token_hash=auth[1].token_hash)
        return result

    @router.get("/admin/devices/{device_id}")
    def device_details(device_id: uuid.UUID, auth=Depends(admin), session: Session = Depends(db)):
        row = session.execute(device_query().where(Device.id == str(device_id))).first()
        if not row:
            raise HTTPException(404, "Device not found")
        record_view(session, auth[0], "admin_device_details_viewed", str(device_id), token_hash=auth[1].token_hash)
        return device_record(*row, clock())

    @router.get("/admin/summary")
    def summary(auth=Depends(admin), session: Session = Depends(db)):
        result = _query_summary(session, clock())
        record_view(session, auth[0], "admin_summary_viewed", token_hash=auth[1].token_hash)
        return result

    @router.get("/admin/alerts")
    def alerts(auth=Depends(admin), session: Session = Depends(db)):
        result = _query_alerts(session)
        record_view(session, auth[0], "admin_alerts_viewed", token_hash=auth[1].token_hash)
        return result

    @router.post("/admin/alerts/{alert_id}/acknowledge")
    def acknowledge(alert_id: uuid.UUID, auth=Depends(admin), session: Session = Depends(db)):
        alert = session.get(Alert, str(alert_id))
        if not alert:
            raise HTTPException(404, "Alert not found")
        alert.acknowledged_at, alert.acknowledged_by = clock(), auth[0].username
        audit(session, "alert_acknowledged", auth[0].username, alert.device_id)
        session.commit()
        return {"ok": True}

    def action(device_id, body, auth, session, reactivate):
        if str(body.confirmed_device_id) != str(device_id):
            raise HTTPException(400, "Device confirmation does not match")
        device = session.scalar(select(Device).where(Device.id == str(device_id)).with_for_update())
        if not device:
            raise HTTPException(404, "Device not found")
        if reactivate:
            license = session.scalar(select(License).where(License.id == device.license_id).with_for_update())
            if not license or license.status != "ACTIVE" or utc(license.expires_at) <= clock():
                raise HTTPException(409, "A valid active license is required for reactivation")
            used = session.scalar(select(func.count()).select_from(Device).where(
                Device.license_id == license.id, Device.status == "AUTHORIZED", Device.id != device.id))
            if used >= license.max_devices:
                raise HTTPException(409, "License device limit reached")
            device.status = "AUTHORIZED"
            if not device.first_activation:
                device.first_activation = clock()
        else:
            device.status = "REVOKED"
        device.revision += 1
        audit(session, "device_reactivated" if reactivate else "device_revoked", auth[0].username, device.id, body.reason)
        session.commit()
        return {"device_id": device.id, "status": device.status,
                "message": "Device reactivated. Access resumes after signed validation." if reactivate else "Device revoked. Access locks after the next successful validation."}

    @router.post("/admin/devices/{device_id}/revoke")
    def revoke(device_id: uuid.UUID, body: DeviceAction, auth=Depends(admin), session: Session = Depends(db)):
        return action(device_id, body, auth, session, False)

    @router.post("/admin/devices/{device_id}/reactivate")
    def reactivate(device_id: uuid.UUID, body: DeviceAction, auth=Depends(admin), session: Session = Depends(db)):
        return action(device_id, body, auth, session, True)

    @router.post("/admin/devices/{device_id}/unlink")
    def unlink_device(device_id: uuid.UUID, body: DeviceUnlink, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_device_id) != str(device_id):
            raise HTTPException(400, "Device confirmation does not match")
        device = session.scalar(select(Device).where(Device.id == str(device_id)).with_for_update())
        if not device:
            raise HTTPException(404, "Device not found")
        if not device.license_id:
            raise HTTPException(400, "Device is not linked to any license")
        old_license_id = device.license_id
        device.license_id = None
        device.status = "PENDING"
        device.revision += 1
        audit(session, "device_unlinked", auth[0].username, device.id, reason=f"Unlinked from license {old_license_id}. Reason: {body.reason}")
        session.commit()
        return {
            "device_id": device.id,
            "status": device.status,
            "message": "Device unlinked successfully. License capacity has been freed."
        }

    @router.post("/admin/devices/{device_id}/delete")
    def delete_device(device_id: uuid.UUID, body: DeviceDelete, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_device_id) != str(device_id):
            raise HTTPException(400, "Device confirmation does not match")
        device = session.scalar(select(Device).where(Device.id == str(device_id)).with_for_update())
        if not device:
            raise HTTPException(404, "Device not found")
        old_license = device.license_id
        session.execute(delete(Alert).where(Alert.device_id == str(device_id)))
        session.delete(device)
        audit(session, "device_deleted", auth[0].username, str(device_id),
              reason=f"Deleted device record. Prior license: {old_license or 'None'}. Reason: {body.reason}")
        session.commit()
        return {
            "device_id": str(device_id),
            "message": "Device record permanently deleted from registry."
        }

    @router.post("/admin/devices/{device_id}/assign")
    def assign_device(device_id: uuid.UUID, body: DeviceAssign, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_device_id) != str(device_id):
            raise HTTPException(400, "Device confirmation does not match")
        target_license = session.scalar(select(License).where(License.id == str(body.license_id)).with_for_update())
        if not target_license:
            raise HTTPException(404, "Target license not found")
        if target_license.status != "ACTIVE":
            raise HTTPException(409, f"Target license is {target_license.status}. Only ACTIVE licenses can be assigned.")
        if utc(target_license.expires_at) <= clock():
            raise HTTPException(409, "Target license is expired. Please renew it before assigning devices.")
        used = session.scalar(select(func.count()).select_from(Device).where(
            Device.license_id == target_license.id, Device.status == "AUTHORIZED", Device.id != str(device_id)))
        if used >= target_license.max_devices:
            raise HTTPException(409, f"License capacity reached ({used}/{target_license.max_devices} seats used). Increase capacity first.")

        device = session.scalar(select(Device).where(Device.id == str(device_id)).with_for_update())
        now = clock()
        if device:
            old_license_id = device.license_id
            device.license_id = target_license.id
            device.status = "AUTHORIZED"
            device.revision += 1
            if not device.first_activation:
                device.first_activation = now
            audit(session, "device_assigned", auth[0].username, device.id,
                  reason=f"Assigned to license {target_license.id} (previously: {old_license_id or 'None'}). Reason: {body.reason}")
        else:
            device = Device(id=str(device_id), secret_hash="PRE_AUTHORIZED", license_id=target_license.id,
                            status="AUTHORIZED", app_version="1.0.0", first_seen=now, last_seen=now, revision=1, first_activation=now)
            session.add(device)
            session.flush()
            session.add(Alert(id=str(uuid.uuid4()), device_id=device.id, created_at=now))
            audit(session, "device_pre_authorized", auth[0].username, device.id,
                  reason=f"Device {device.id} pre-authorized for license {target_license.id}. Reason: {body.reason}")
        session.commit()
        return {
            "device_id": device.id,
            "license_id": device.license_id,
            "status": device.status,
            "message": f"Device successfully assigned to license {target_license.id}."
        }

    @router.post("/admin/devices/authorize")
    def authorize_device(body: DeviceAuthorize, auth=Depends(admin), session: Session = Depends(db)):
        target_license = session.scalar(select(License).where(License.id == str(body.license_id)).with_for_update())
        if not target_license:
            raise HTTPException(404, "Target license not found")
        if target_license.status != "ACTIVE":
            raise HTTPException(409, f"Target license is {target_license.status}. Only ACTIVE licenses can be assigned.")
        if utc(target_license.expires_at) <= clock():
            raise HTTPException(409, "Target license is expired. Please renew it before assigning devices.")
        device_id_str = str(body.device_id)
        used = session.scalar(select(func.count()).select_from(Device).where(
            Device.license_id == target_license.id, Device.status == "AUTHORIZED", Device.id != device_id_str))
        if used >= target_license.max_devices:
            raise HTTPException(409, f"License capacity reached ({used}/{target_license.max_devices} seats used). Increase capacity first.")

        device = session.scalar(select(Device).where(Device.id == device_id_str).with_for_update())
        now = clock()
        if device:
            old_license_id = device.license_id
            device.license_id = target_license.id
            device.status = "AUTHORIZED"
            device.revision += 1
            if not device.first_activation:
                device.first_activation = now
            audit(session, "device_assigned", auth[0].username, device.id,
                  reason=f"Authorized device {device.id} for license {target_license.id} (previously: {old_license_id or 'None'}). Reason: {body.reason}")
        else:
            device = Device(id=device_id_str, secret_hash="PRE_AUTHORIZED", license_id=target_license.id,
                            status="AUTHORIZED", app_version="1.0.0", first_seen=now, last_seen=now, revision=1, first_activation=now)
            session.add(device)
            session.flush()
            session.add(Alert(id=str(uuid.uuid4()), device_id=device.id, created_at=now))
            audit(session, "device_pre_authorized", auth[0].username, device.id,
                  reason=f"New device {device.id} pre-authorized for license {target_license.id}. Reason: {body.reason}")
        session.commit()
        return {
            "device_id": device.id,
            "license_id": device.license_id,
            "status": device.status,
            "message": f"Device {device.id} successfully authorized."
        }

    @router.get("/admin/devices/{device_id}/history")
    def device_history(device_id: uuid.UUID, offset: int = 0, limit: int = 100, auth=Depends(admin), session: Session = Depends(db)):
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(422, "Invalid pagination")
        device = session.get(Device, str(device_id))
        if not device:
            raise HTTPException(404, "Device not found")
        # History uses existing licensing audit events only; no client business data is collected.
        events = ("new_device_registered", "device_activated", "activation_failed", "device_revoked", "device_reactivated", "device_shutdown", "device_unlinked")
        condition = (Audit.device_id == device.id, Audit.event.in_(events))
        total = session.scalar(select(func.count()).select_from(Audit).where(*condition))
        rows = list(session.scalars(select(Audit).where(*condition).order_by(Audit.created_at.desc(), Audit.id).offset(offset).limit(limit)))
        record_view(session, auth[0], "admin_device_history_viewed", device.id, token_hash=auth[1].token_hash)
        return {"device_id": device.id, "first_seen": utc(device.first_seen).isoformat(),
                "first_activation": utc(device.first_activation).isoformat() if device.first_activation else None,
                "total": total, "events": [{"event": a.event, "actor": a.actor, "reason": a.reason, "created_at": utc(a.created_at).isoformat()} for a in rows]}

    def _query_licenses(session: Session, now: datetime, offset: int, limit: int, q: str, status: str) -> dict:
        query = select(License, Customer).join(Customer, License.customer_id == Customer.id)
        if q.strip():
            query = query.where(or_(License.id.icontains(q.strip(), autoescape=True), Customer.name.icontains(q.strip(), autoescape=True)))
        if status == "ARCHIVED":
            query = query.where(License.status == "ARCHIVED")
        elif status == "REVOKED":
            query = query.where(License.status == "DISABLED")
        elif status == "ACTIVE":
            query = query.where(License.status == "ACTIVE", License.expires_at > now)
        elif status == "EXPIRED":
            query = query.where(License.status == "ACTIVE", License.expires_at <= now)
        rows = session.execute(query.order_by(License.id).offset(offset).limit(limit)).all()
        usage = dict(session.execute(select(Device.license_id, func.count()).where(Device.status == "AUTHORIZED").group_by(Device.license_id)).all())
        license_ids = [l.id for l, _ in rows]
        mobile_approved_map: dict[str, int] = {}
        mobile_pending_map: dict[str, int] = {}
        sync_map: dict[str, str] = {}
        if license_ids:
            mobile_counts = session.execute(
                select(MobileDevice.license_id, MobileDevice.status, func.count())
                .where(MobileDevice.license_id.in_(license_ids), MobileDevice.status.in_(("approved", "pending")))
                .group_by(MobileDevice.license_id, MobileDevice.status)
            ).all()
            for lid, st, cnt in mobile_counts:
                if st == "approved":
                    mobile_approved_map[lid] = cnt
                elif st == "pending":
                    mobile_pending_map[lid] = cnt
            sync_rows = session.execute(
                select(ShopSyncSnapshot.license_id, ShopSyncSnapshot.synced_at)
                .where(ShopSyncSnapshot.license_id.in_(license_ids))
            ).all()
            sync_map = {lid: utc(ts).isoformat() for lid, ts in sync_rows if ts is not None}
        total = session.scalar(select(func.count()).select_from(query.with_only_columns(License.id).subquery()))
        return {"total": total, "licenses": [{"license_id": l.id, "customer_id": c.id, "customer": c.name,
                 "status": "ARCHIVED" if l.status == "ARCHIVED" else ("REVOKED" if l.status == "DISABLED" else ("EXPIRED" if utc(l.expires_at) <= now else "ACTIVE")),
                 "expires_at": utc(l.expires_at).isoformat(), "max_devices": l.max_devices,
                 "authorized_devices": usage.get(l.id, 0),
                 "mobile_authorized_count": mobile_approved_map.get(l.id, 0),
                 "mobile_pending_count": mobile_pending_map.get(l.id, 0),
                 "mobile_limit": settings.owner_mobile_limit,
                 "last_synced_at": sync_map.get(l.id)} for l, c in rows]}

    @router.get("/admin/licenses")
    def licenses(offset: int = 0, limit: int = 100, q: str = Query(default="", max_length=200),
                 status: Literal["all", "ACTIVE", "REVOKED", "EXPIRED", "ARCHIVED"] = "all", auth=Depends(admin), session: Session = Depends(db)):
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(422, "Invalid pagination")
        result = _query_licenses(session, clock(), offset, limit, q, status)
        record_view(session, auth[0], "admin_licenses_viewed", token_hash=auth[1].token_hash)
        return result

    def _mobile_location_status_label(m: MobileDevice) -> str:
        if m.last_lat is not None and m.last_lng is not None:
            return m.location_sharing or "granted"
        if not (getattr(m, "app_version", "") or "").strip():
            return "location not shared (old app version)"
        return getattr(m, "location_sharing", "") or "not_shared"

    def _revoked_fingerprints(session: Session) -> set[str]:
        rows = session.scalars(
            select(MobileDevice.fingerprint_hash).where(
                MobileDevice.fingerprint_hash != "",
                or_(MobileDevice.status == "revoked", MobileDevice.revoked_at.is_not(None)),
            )
        )
        return {fp for fp in rows if fp}

    def _serialize_admin_mobile(
        m: MobileDevice,
        *,
        revoked_fps: set[str],
        customer_name: str | None = None,
    ) -> dict:
        fp = (getattr(m, "fingerprint_hash", "") or "").strip()
        is_revoked_fp = bool(
            m.status == "revoked"
            or m.revoked_at is not None
            or (fp and fp in revoked_fps)
        )
        last_lat = getattr(m, "last_lat", None)
        last_lng = getattr(m, "last_lng", None)
        return {
            "mobile_id": m.id,
            "id": m.id,
            "license_id": m.license_id,
            "customer": customer_name,
            "device_name": m.device_name,
            "device_model": m.device_model,
            "manufacturer": getattr(m, "manufacturer", "") or "",
            "platform": m.platform,
            "os_version": getattr(m, "os_version", "") or "",
            "app_version": getattr(m, "app_version", "") or "",
            "app_build": getattr(m, "app_build", "") or "",
            "install_id": getattr(m, "install_id", "") or "",
            "fingerprint_hash": fp,
            "revoked_fingerprint": is_revoked_fp,
            "language": getattr(m, "language", "") or "",
            "timezone": getattr(m, "timezone", "") or "",
            "connect_count": int(getattr(m, "connect_count", 1) or 1),
            "status": m.status,
            "status_reason": m.status_reason,
            "created_at": utc(m.created_at).isoformat(),
            "first_seen": utc(getattr(m, "first_seen", None) or m.created_at).isoformat(),
            "approved_at": utc(m.approved_at).isoformat() if m.approved_at else None,
            "approved_by_device_id": m.approved_by_device_id,
            "revoked_at": utc(m.revoked_at).isoformat() if m.revoked_at else None,
            "last_seen": utc(m.last_seen).isoformat(),
            "ip_address": m.ip_address,
            "last_ip": getattr(m, "last_ip", None) or m.ip_address,
            "last_lat": last_lat,
            "last_lng": last_lng,
            "location_accuracy_m": getattr(m, "location_accuracy_m", None),
            "location_at": utc(m.location_at).isoformat() if getattr(m, "location_at", None) else None,
            "location_sharing": getattr(m, "location_sharing", "unknown") or "unknown",
            "location_status_label": _mobile_location_status_label(m),
            "maps_url": (
                f"https://www.google.com/maps?q={last_lat:.6f},{last_lng:.6f}"
                if last_lat is not None and last_lng is not None
                else None
            ),
        }

    def _query_all_mobiles(
        session: Session,
        *,
        offset: int = 0,
        limit: int = 20,
        status: str = "all",
        location_state: str = "all",
        q: str = "",
        license_id: uuid.UUID | None = None,
    ) -> dict:
        query = (
            select(MobileDevice, Customer)
            .outerjoin(License, MobileDevice.license_id == License.id)
            .outerjoin(Customer, License.customer_id == Customer.id)
        )
        if status != "all":
            query = query.where(MobileDevice.status == status)
        if license_id is not None:
            query = query.where(MobileDevice.license_id == str(license_id))
        if location_state == "shared":
            query = query.where(MobileDevice.last_lat.is_not(None), MobileDevice.last_lng.is_not(None))
        elif location_state == "old_app":
            query = query.where(
                MobileDevice.last_lat.is_(None),
                or_(MobileDevice.app_version == "", MobileDevice.app_version.is_(None)),
            )
        elif location_state == "missing":
            query = query.where(MobileDevice.last_lat.is_(None))
        if q.strip():
            term = q.strip()
            query = query.where(
                or_(
                    *(
                        col.icontains(term, autoescape=True)
                        for col in (
                            MobileDevice.id,
                            MobileDevice.device_name,
                            MobileDevice.device_model,
                            MobileDevice.manufacturer,
                            MobileDevice.fingerprint_hash,
                            MobileDevice.license_id,
                            Customer.name,
                        )
                    )
                )
            )
        total = session.scalar(select(func.count()).select_from(query.with_only_columns(MobileDevice.id).subquery())) or 0
        rows = session.execute(
            query.order_by(MobileDevice.last_seen.desc(), MobileDevice.created_at.desc(), MobileDevice.id)
            .offset(offset)
            .limit(limit)
        ).all()
        revoked_fps = _revoked_fingerprints(session)
        return {
            "total": total,
            "mobile_devices": [
                _serialize_admin_mobile(
                    m,
                    revoked_fps=revoked_fps,
                    customer_name=c.name if c else None,
                )
                for m, c in rows
            ],
        }

    @router.get("/admin/licenses/{license_id}/devices")
    def license_devices(license_id: uuid.UUID, auth=Depends(admin), session: Session = Depends(db)):
        lic = session.get(License, str(license_id))
        if not lic:
            raise HTTPException(404, "License not found")
        now = clock()
        customer = session.get(Customer, lic.customer_id)
        desktop_rows = session.execute(
            device_query().where(Device.license_id == lic.id).order_by(Device.first_seen.desc(), Device.id)
        ).all()
        mobile_rows = list(session.scalars(
            select(MobileDevice).where(MobileDevice.license_id == lic.id).order_by(MobileDevice.created_at.desc(), MobileDevice.id)
        ))
        revoked_fps = _revoked_fingerprints(session)
        snap = session.get(ShopSyncSnapshot, lic.id)
        share_rows = list(
            session.scalars(
                select(BillShareLog)
                .where(BillShareLog.license_id == lic.id)
                .order_by(BillShareLog.shared_at.desc(), BillShareLog.id.desc())
                .limit(50)
            )
        )
        record_view(session, auth[0], "admin_license_devices_viewed", token_hash=auth[1].token_hash)
        return {
            "license_id": lic.id,
            "customer": customer.name if customer else None,
            "mobile_limit": settings.owner_mobile_limit,
            "mobile_authorized_count": sum(1 for m in mobile_rows if m.status == "approved"),
            "mobile_pending_count": sum(1 for m in mobile_rows if m.status == "pending"),
            "last_synced_at": utc(snap.synced_at).isoformat() if snap else None,
            "desktop_devices": [device_record(d, l, c, a, now) for d, l, c, a in desktop_rows],
            "mobile_devices": [
                _serialize_admin_mobile(
                    m,
                    revoked_fps=revoked_fps,
                    customer_name=customer.name if customer else None,
                )
                for m in mobile_rows
            ],
            "bill_shares": [
                {
                    "id": s.id,
                    "mobile_device_id": s.mobile_device_id,
                    "bill_id": s.bill_id,
                    "bill_no": s.bill_no,
                    "amount": float(s.amount or 0.0),
                    "share_type": s.share_type,
                    "device_name": s.device_name,
                    "device_model": s.device_model,
                    "shared_at": utc(s.shared_at).isoformat(),
                }
                for s in share_rows
            ],
        }

    def _audit_event_category(event_name: str) -> str:
        ev = (event_name or "").lower()
        if any(k in ev for k in ("rejected", "failed", "tamper", "csrf", "revok", "denied")):
            if "mobile" in ev:
                return "mobile"
            if "license" in ev:
                return "license"
            return "security"
        if "mobile" in ev or "bill_shared" in ev or "snapshot" in ev:
            return "mobile"
        if "license" in ev:
            return "license"
        return "desktop"

    @router.get("/admin/licenses/{license_id}/inspect")
    def license_inspect(license_id: uuid.UUID, auth=Depends(admin), session: Session = Depends(db)):
        lic = session.get(License, str(license_id))
        if not lic:
            raise HTTPException(404, "License not found")
        now = clock()
        customer = session.get(Customer, lic.customer_id)
        desktop_rows = session.execute(
            device_query().where(Device.license_id == lic.id).order_by(Device.first_seen.desc(), Device.id)
        ).all()
        mobile_rows = list(
            session.scalars(
                select(MobileDevice)
                .where(MobileDevice.license_id == lic.id)
                .order_by(MobileDevice.last_seen.desc(), MobileDevice.created_at.desc(), MobileDevice.id)
            )
        )
        revoked_fps = _revoked_fingerprints(session)
        snap = session.get(ShopSyncSnapshot, lic.id)

        mobile_lookup = {m.id: m for m in mobile_rows}
        location_rows = list(
            session.scalars(
                select(DeviceLocationLog)
                .where(DeviceLocationLog.license_id == lic.id)
                .order_by(DeviceLocationLog.recorded_at.desc(), DeviceLocationLog.id.desc())
                .limit(250)
            )
        )
        share_rows = list(
            session.scalars(
                select(BillShareLog)
                .where(BillShareLog.license_id == lic.id)
                .order_by(BillShareLog.shared_at.desc(), BillShareLog.id.desc())
                .limit(200)
            )
        )

        target_ids = [lic.id, *[d.id for d, _, _, _ in desktop_rows], *[m.id for m in mobile_rows]]
        audit_cond = [Audit.reason.icontains(lic.id, autoescape=True)]
        if target_ids:
            audit_cond.append(Audit.device_id.in_(target_ids))
        raw_audits = list(
            session.scalars(
                select(Audit)
                .where(
                    or_(*audit_cond),
                    ~Audit.event.ilike("%_viewed"),
                )
                .order_by(Audit.created_at.desc(), Audit.id.desc())
                .limit(200)
            )
        )
        raw_owner_audits = list(
            session.scalars(
                select(OwnerAuditLog)
                .where(OwnerAuditLog.license_id == lic.id)
                .order_by(OwnerAuditLog.created_at.desc(), OwnerAuditLog.id.desc())
                .limit(200)
            )
        )

        merged_history: list[dict] = []
        for a in raw_audits:
            merged_history.append(
                {
                    "source": "licensing",
                    "category": _audit_event_category(a.event),
                    "event": a.event,
                    "actor": a.actor,
                    "target_id": a.device_id or lic.id,
                    "detail": a.reason or "",
                    "created_at": utc(a.created_at).isoformat(),
                }
            )
        for oa in raw_owner_audits:
            merged_history.append(
                {
                    "source": "owner_mobile",
                    "category": "license" if oa.event == "shop_snapshot_synced" else "mobile",
                    "event": oa.event,
                    "actor": oa.actor,
                    "target_id": oa.mobile_device_id or oa.desktop_device_id or lic.id,
                    "detail": oa.detail or "",
                    "ip_address": oa.ip_address,
                    "created_at": utc(oa.created_at).isoformat(),
                }
            )
        merged_history.sort(key=lambda item: item["created_at"], reverse=True)

        lic_status = (
            "ARCHIVED"
            if lic.status == "ARCHIVED"
            else ("REVOKED" if lic.status == "DISABLED" else ("EXPIRED" if utc(lic.expires_at) <= now else "ACTIVE"))
        )
        auth_desktops = sum(1 for d, _, _, _ in desktop_rows if d.status == "AUTHORIZED")

        record_view(session, auth[0], "admin_license_inspect_viewed", lic.id, token_hash=auth[1].token_hash)
        return {
            "server_time": now.isoformat(),
            "heartbeat_threshold_seconds": settings.heartbeat_threshold,
            "recent_threshold_seconds": settings.recent_threshold,
            "license": {
                "license_id": lic.id,
                "customer_id": lic.customer_id,
                "customer": customer.name if customer else None,
                "status": lic_status,
                "expires_at": utc(lic.expires_at).isoformat(),
                "max_devices": lic.max_devices,
                "authorized_devices": auth_desktops,
                "mobile_limit": settings.owner_mobile_limit,
                "mobile_authorized_count": sum(1 for m in mobile_rows if m.status == "approved"),
                "mobile_pending_count": sum(1 for m in mobile_rows if m.status == "pending"),
                "last_synced_at": utc(snap.synced_at).isoformat() if snap else None,
            },
            "desktop_devices": [device_record(d, l, c, a, now) for d, l, c, a in desktop_rows],
            "mobile_devices": [
                _serialize_admin_mobile(
                    m,
                    revoked_fps=revoked_fps,
                    customer_name=customer.name if customer else None,
                )
                for m in mobile_rows
            ],
            "locations": [
                {
                    "id": loc.id,
                    "mobile_device_id": loc.mobile_device_id,
                    "device_name": (mobile_lookup[loc.mobile_device_id].device_name if loc.mobile_device_id in mobile_lookup else "Mobile"),
                    "device_model": (mobile_lookup[loc.mobile_device_id].device_model if loc.mobile_device_id in mobile_lookup else ""),
                    "lat": loc.lat,
                    "lng": loc.lng,
                    "accuracy_m": loc.accuracy_m,
                    "ip_address": loc.ip_address,
                    "source": loc.source,
                    "recorded_at": utc(loc.recorded_at).isoformat(),
                    "maps_url": f"https://www.google.com/maps?q={loc.lat:.6f},{loc.lng:.6f}",
                }
                for loc in location_rows
            ],
            "shares": [
                {
                    "id": s.id,
                    "mobile_device_id": s.mobile_device_id,
                    "bill_id": s.bill_id,
                    "bill_no": s.bill_no,
                    "amount": float(s.amount or 0.0),
                    "share_type": s.share_type,
                    "device_name": s.device_name,
                    "device_model": s.device_model,
                    "shared_at": utc(s.shared_at).isoformat(),
                }
                for s in share_rows
            ],
            "history": merged_history[:200],
        }

    @router.get("/admin/mobile-devices")
    def all_mobile_devices(
        offset: int = 0,
        limit: int = 50,
        status: Literal["all", "pending", "approved", "revoked"] = "all",
        location_state: Literal["all", "shared", "old_app", "missing"] = "all",
        q: str = Query(default="", max_length=200),
        license_id: uuid.UUID | None = None,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(422, "Invalid pagination")
        result = _query_all_mobiles(
            session,
            offset=offset,
            limit=limit,
            status=status,
            location_state=location_state,
            q=q,
            license_id=license_id,
        )
        record_view(session, auth[0], "admin_mobile_devices_viewed", token_hash=auth[1].token_hash)
        return result

    @router.get("/admin/mobile-devices/{mobile_id}/locations")
    def mobile_device_locations(
        mobile_id: uuid.UUID,
        limit: int = 50,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if not 1 <= limit <= 50:
            raise HTTPException(422, "Limit must be between 1 and 50")
        mobile = session.get(MobileDevice, str(mobile_id))
        if not mobile:
            raise HTTPException(404, "Mobile device not found")
        rows = list(
            session.scalars(
                select(DeviceLocationLog)
                .where(DeviceLocationLog.mobile_device_id == mobile.id)
                .order_by(DeviceLocationLog.recorded_at.desc(), DeviceLocationLog.id.desc())
                .limit(limit)
            )
        )
        record_view(session, auth[0], "admin_mobile_locations_viewed", mobile.id, token_hash=auth[1].token_hash)
        return {
            "mobile_id": mobile.id,
            "license_id": mobile.license_id,
            "device_name": mobile.device_name,
            "location_status_label": _mobile_location_status_label(mobile),
            "total": len(rows),
            "locations": [
                {
                    "id": loc.id,
                    "lat": loc.lat,
                    "lng": loc.lng,
                    "accuracy_m": loc.accuracy_m,
                    "ip_address": loc.ip_address,
                    "source": loc.source,
                    "recorded_at": utc(loc.recorded_at).isoformat(),
                    "maps_url": f"https://www.google.com/maps?q={loc.lat:.6f},{loc.lng:.6f}",
                }
                for loc in rows
            ],
        }

    @router.get("/admin/mobile-devices/{mobile_id}/shares")
    def mobile_device_shares(
        mobile_id: uuid.UUID,
        limit: int = 50,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if not 1 <= limit <= 50:
            raise HTTPException(422, "Limit must be between 1 and 50")
        mobile = session.get(MobileDevice, str(mobile_id))
        if not mobile:
            raise HTTPException(404, "Mobile device not found")
        rows = list(
            session.scalars(
                select(BillShareLog)
                .where(BillShareLog.mobile_device_id == mobile.id)
                .order_by(BillShareLog.shared_at.desc(), BillShareLog.id.desc())
                .limit(limit)
            )
        )
        record_view(session, auth[0], "admin_mobile_shares_viewed", mobile.id, token_hash=auth[1].token_hash)
        return {
            "mobile_id": mobile.id,
            "license_id": mobile.license_id,
            "total": len(rows),
            "shares": [
                {
                    "id": s.id,
                    "bill_id": s.bill_id,
                    "bill_no": s.bill_no,
                    "amount": float(s.amount or 0.0),
                    "share_type": s.share_type,
                    "device_name": s.device_name,
                    "device_model": s.device_model,
                    "shared_at": utc(s.shared_at).isoformat(),
                }
                for s in rows
            ],
        }

    @router.get("/admin/bill-shares")
    def bill_shares_list(
        license_id: uuid.UUID | None = None,
        mobile_device_id: uuid.UUID | None = None,
        limit: int = 50,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if not 1 <= limit <= 50:
            raise HTTPException(422, "Limit must be between 1 and 50")
        query = select(BillShareLog, Customer).outerjoin(License, BillShareLog.license_id == License.id).outerjoin(
            Customer, License.customer_id == Customer.id
        )
        if license_id is not None:
            query = query.where(BillShareLog.license_id == str(license_id))
        if mobile_device_id is not None:
            query = query.where(BillShareLog.mobile_device_id == str(mobile_device_id))
        rows = session.execute(
            query.order_by(BillShareLog.shared_at.desc(), BillShareLog.id.desc()).limit(limit)
        ).all()
        record_view(session, auth[0], "admin_bill_shares_viewed", token_hash=auth[1].token_hash)
        return {
            "total": len(rows),
            "shares": [
                {
                    "id": s.id,
                    "license_id": s.license_id,
                    "customer": c.name if c else None,
                    "mobile_device_id": s.mobile_device_id,
                    "bill_id": s.bill_id,
                    "bill_no": s.bill_no,
                    "amount": float(s.amount or 0.0),
                    "share_type": s.share_type,
                    "device_name": s.device_name,
                    "device_model": s.device_model,
                    "shared_at": utc(s.shared_at).isoformat(),
                }
                for s, c in rows
            ],
        }

    @router.post("/admin/mobile-devices/{mobile_id}/approve")
    def approve_mobile_device(
        mobile_id: uuid.UUID,
        body: MobileDeviceAction,
        request: Request,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if str(body.confirmed_mobile_id) != str(mobile_id):
            raise HTTPException(400, "Mobile device confirmation does not match")
        mobile = session.scalar(select(MobileDevice).where(MobileDevice.id == str(mobile_id)).with_for_update())
        if not mobile:
            raise HTTPException(404, "Mobile device not found")
        lic = session.scalar(select(License).where(License.id == mobile.license_id).with_for_update())
        now = clock()
        if not lic or lic.status != "ACTIVE":
            raise HTTPException(409, "Cannot approve mobile for an inactive or disabled license")
        if utc(lic.expires_at) <= now:
            raise HTTPException(409, "Renew the expired license before approving a mobile device")
        if mobile.status == "revoked":
            raise HTTPException(409, "Revoked mobile device cannot be approved; ask owner to reconnect")
        if mobile.status == "approved":
            return {
                "mobile_id": mobile.id,
                "license_id": mobile.license_id,
                "status": mobile.status,
                "approved_at": utc(mobile.approved_at).isoformat() if mobile.approved_at else None,
                "message": "Mobile device is already approved.",
            }
        approved_count = (
            session.scalar(
                select(func.count())
                .select_from(MobileDevice)
                .where(MobileDevice.license_id == lic.id, MobileDevice.status == "approved")
            )
            or 0
        )
        if approved_count >= settings.owner_mobile_limit:
            raise HTTPException(
                409,
                f"Mobile device limit reached ({approved_count}/{settings.owner_mobile_limit})",
            )

        mobile.status = "approved"
        mobile.status_reason = f"Approved by Super Admin: {body.reason}"
        mobile.approved_at = now
        mobile.approved_by_device_id = None
        mobile.revoked_at = None
        audit(session, "mobile_device_approved", auth[0].username, mobile.id, body.reason)
        session.add(
            OwnerAuditLog(
                id=str(uuid.uuid4()),
                license_id=mobile.license_id,
                mobile_device_id=mobile.id,
                event="mobile_approved_by_admin",
                actor=auth[0].username,
                detail=body.reason,
                ip_address=request_ip(request),
                created_at=now,
            )
        )
        session.commit()
        return {
            "mobile_id": mobile.id,
            "license_id": mobile.license_id,
            "status": mobile.status,
            "approved_at": utc(now).isoformat(),
            "message": "Mobile device approved. Owner mobile access granted.",
        }

    @router.post("/admin/mobile-devices/{mobile_id}/revoke")
    def revoke_mobile_device(
        mobile_id: uuid.UUID,
        body: MobileDeviceAction,
        request: Request,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if str(body.confirmed_mobile_id) != str(mobile_id):
            raise HTTPException(400, "Mobile device confirmation does not match")
        mobile = session.scalar(select(MobileDevice).where(MobileDevice.id == str(mobile_id)).with_for_update())
        if not mobile:
            raise HTTPException(404, "Mobile device not found")
        now = clock()
        mobile.status = "revoked"
        mobile.status_reason = body.reason
        mobile.revoked_at = now
        audit(session, "mobile_device_revoked", auth[0].username, mobile.id, body.reason)
        session.add(
            OwnerAuditLog(
                id=str(uuid.uuid4()),
                license_id=mobile.license_id,
                mobile_device_id=mobile.id,
                event="mobile_revoked_by_admin",
                actor=auth[0].username,
                detail=body.reason,
                ip_address=request_ip(request),
                created_at=now,
            )
        )
        session.commit()
        return {
            "mobile_id": mobile.id,
            "license_id": mobile.license_id,
            "status": mobile.status,
            "message": "Mobile device revoked. Owner mobile access terminated.",
        }

    def license_action(license_id, body, auth, session, reactivate):
        if str(body.confirmed_license_id) != str(license_id):
            raise HTTPException(400, "License confirmation does not match")
        license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
        if not license:
            raise HTTPException(404, "License not found")
        if reactivate:
            if utc(license.expires_at) <= clock():
                raise HTTPException(409, "Renew the expired license before reactivation")
            used = session.scalar(select(func.count()).select_from(Device).where(Device.license_id == license.id, Device.status == "AUTHORIZED"))
            if used > license.max_devices:
                raise HTTPException(409, "License capacity must cover its authorized devices")
        license.status = "ACTIVE" if reactivate else "DISABLED"
        audit(session, "license_reactivated" if reactivate else "license_revoked", auth[0].username,
              reason=license.id + ": " + body.reason)
        session.commit()
        return {"license_id": license.id, "status": "ACTIVE" if reactivate else "REVOKED",
                "message": "License reactivated. Individually revoked devices remain revoked." if reactivate else "License revoked for all associated devices at their next successful validation."}

    @router.post("/admin/licenses/{license_id}/revoke")
    def revoke_license(license_id: uuid.UUID, body: LicenseAction, auth=Depends(admin), session: Session = Depends(db)):
        return license_action(license_id, body, auth, session, False)

    @router.post("/admin/licenses/{license_id}/reactivate")
    def reactivate_license(license_id: uuid.UUID, body: LicenseAction, auth=Depends(admin), session: Session = Depends(db)):
        return license_action(license_id, body, auth, session, True)

    @router.post("/admin/licenses/{license_id}/reset-connect-limit")
    def reset_license_connect_limit(
        license_id: uuid.UUID,
        body: LicenseResetConnectLimit,
        request: Request,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if str(body.confirmed_license_id) != str(license_id):
            raise HTTPException(400, "License confirmation does not match")
        lic = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
        if not lic:
            raise HTTPException(404, "License not found")

        ips: set[str] = set()
        for ip_val in session.scalars(select(Device.ip_address).where(Device.license_id == lic.id)).all():
            if ip_val and str(ip_val).strip():
                ips.add(str(ip_val).strip())
        for ip1, ip2 in session.execute(
            select(MobileDevice.ip_address, MobileDevice.last_ip).where(MobileDevice.license_id == lic.id)
        ).all():
            for ip_val in (ip1, ip2):
                if ip_val and str(ip_val).strip():
                    ips.add(str(ip_val).strip())
        for ip_val in session.scalars(
            select(DeviceLocationLog.ip_address).where(DeviceLocationLog.license_id == lic.id)
        ).all():
            if ip_val and str(ip_val).strip():
                ips.add(str(ip_val).strip())
        for ip_val in session.scalars(
            select(OwnerAuditLog.ip_address).where(OwnerAuditLog.license_id == lic.id)
        ).all():
            if ip_val and str(ip_val).strip():
                ips.add(str(ip_val).strip())
        if body.ip_address and body.ip_address.strip():
            ips.add(body.ip_address.strip())

        lic_key_digest = digest(lic.id.lower(), settings.pepper)
        raw_throttle_keys: list[str] = [
            f"owner-connect-fail-key:{lic_key_digest}",
            f"owner-connect-key:{lic_key_digest}",
        ]
        for ip_val in ips:
            raw_throttle_keys.append(f"owner-connect-ip:{ip_val}")
            raw_throttle_keys.append(f"owner-connect-fail-ip:{ip_val}")

        hashed_keys = [digest(k, settings.pepper) for k in raw_throttle_keys]
        result = session.execute(delete(RateLimit).where(RateLimit.key.in_(hashed_keys)))
        cleared_count = int(result.rowcount or 0)
        now = clock()
        audit(
            session,
            "license_connect_limit_reset",
            auth[0].username,
            lic.id,
            f"{lic.id}: {body.reason} (cleared {cleared_count} entries, {len(ips)} IP(s))",
        )
        session.add(
            OwnerAuditLog(
                id=str(uuid.uuid4()),
                license_id=lic.id,
                event="connect_limit_reset_by_admin",
                actor=auth[0].username,
                detail=f"{body.reason} (cleared {cleared_count} entries)",
                ip_address=request_ip(request),
                created_at=now,
            )
        )
        session.commit()
        return {
            "license_id": lic.id,
            "cleared_entries": cleared_count,
            "cleared_ips": sorted(ips),
            "message": f"Connect rate limit reset ({cleared_count} throttle record(s) cleared).",
        }

    @router.post("/admin/licenses/{license_id}/renew")
    def renew_license(license_id: uuid.UUID, body: LicenseRenew, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_license_id) != str(license_id):
            raise HTTPException(400, "License confirmation does not match")
        license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
        if not license:
            raise HTTPException(404, "License not found")
        if license.status == "ARCHIVED":
            raise HTTPException(400, "Archived licenses cannot be renewed; reactivate or issue a new license")
        now = clock()
        if body.expires_at is not None:
            new_expiry = body.expires_at
            if new_expiry.tzinfo is None:
                new_expiry = new_expiry.replace(tzinfo=timezone.utc)
            if new_expiry <= now:
                raise HTTPException(400, "License expiration date must be in the future")
        elif body.extension_days is not None:
            if utc(license.expires_at) > now:
                new_expiry = utc(license.expires_at) + timedelta(days=body.extension_days)
            else:
                new_expiry = now + timedelta(days=body.extension_days)
        else:
            raise HTTPException(422, "Either extension_days or expires_at must be provided")

        old_expiry = utc(license.expires_at).isoformat()
        license.expires_at = new_expiry
        if license.status != "ACTIVE":
            license.status = "ACTIVE"
        audit(session, "license_renewed", auth[0].username, reason=f"{license.id}: Extended from {old_expiry} to {utc(new_expiry).isoformat()}. Reason: {body.reason}")
        session.commit()
        return {
            "license_id": license.id,
            "status": license.status,
            "expires_at": utc(license.expires_at).isoformat(),
            "message": "License renewed successfully"
        }

    @router.post("/admin/licenses/{license_id}/edit")
    def edit_license(license_id: uuid.UUID, body: LicenseEdit, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_license_id) != str(license_id):
            raise HTTPException(400, "License confirmation does not match")
        license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
        if not license:
            raise HTTPException(404, "License not found")
        if body.max_devices is not None:
            used = session.scalar(select(func.count()).select_from(Device).where(Device.license_id == license.id, Device.status == "AUTHORIZED"))
            if body.max_devices < used:
                raise HTTPException(409, f"Cannot reduce capacity to {body.max_devices}; {used} devices are currently authorized")
            license.max_devices = body.max_devices
        if body.expires_at is not None:
            new_expiry = body.expires_at
            if new_expiry.tzinfo is None:
                new_expiry = new_expiry.replace(tzinfo=timezone.utc)
            if new_expiry <= clock():
                raise HTTPException(400, "License expiration date must be in the future")
            license.expires_at = new_expiry
        if body.customer_name is not None and body.customer_name.strip():
            customer = session.get(Customer, license.customer_id)
            if customer:
                customer.name = body.customer_name.strip()
        audit(session, "license_updated", auth[0].username, reason=f"{license.id}: Edited details. Reason: {body.reason}")
        session.commit()
        customer = session.get(Customer, license.customer_id)
        effective_status = "ARCHIVED" if license.status == "ARCHIVED" else ("REVOKED" if license.status == "DISABLED" else ("EXPIRED" if utc(license.expires_at) <= clock() else "ACTIVE"))
        return {
            "license_id": license.id,
            "customer_id": license.customer_id,
            "customer": customer.name if customer else None,
            "max_devices": license.max_devices,
            "expires_at": utc(license.expires_at).isoformat(),
            "status": effective_status,
            "message": "License details updated successfully"
        }

    @router.post("/admin/licenses/{license_id}/archive")
    def archive_license(license_id: uuid.UUID, body: LicenseArchive, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_license_id) != str(license_id):
            raise HTTPException(400, "License confirmation does not match")
        license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
        if not license:
            raise HTTPException(404, "License not found")
        license.status = "ARCHIVED"
        audit(session, "license_archived", auth[0].username, reason=f"{license.id}: License archived. Reason: {body.reason}")
        try:
            session.commit()
        except Exception:
            session.rollback()
            try:
                # If constraint rejected ARCHIVED on PostgreSQL, update constraint and retry
                if session.bind and session.bind.dialect.name == "postgresql":
                    session.execute(text("ALTER TABLE licenses DROP CONSTRAINT IF EXISTS licenses_status_check"))
                    session.execute(text("ALTER TABLE licenses ADD CONSTRAINT licenses_status_check CHECK (status IN ('ACTIVE', 'DISABLED', 'ARCHIVED'))"))
                    session.commit()
                    license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
                    license.status = "ARCHIVED"
                    audit(session, "license_archived", auth[0].username, reason=f"{license.id}: License archived. Reason: {body.reason}")
                    session.commit()
                else:
                    raise
            except Exception:
                session.rollback()
                license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
                license.status = "DISABLED"
                audit(session, "license_archived", auth[0].username, reason=f"{license.id}: [ARCHIVED] {body.reason}")
                session.commit()
        return {
            "license_id": license.id,
            "status": "ARCHIVED",
            "message": "License safely archived. Historical associations preserved."
        }

    @router.post("/admin/licenses/{license_id}/regenerate-key")
    def regenerate_license_key(license_id: uuid.UUID, body: LicenseRegenerateKey, auth=Depends(admin), session: Session = Depends(db)):
        if str(body.confirmed_license_id) != str(license_id):
            raise HTTPException(400, "License confirmation does not match")
        license = session.scalar(select(License).where(License.id == str(license_id)).with_for_update())
        if not license:
            raise HTTPException(404, "License not found")
        if license.status == "ARCHIVED":
            raise HTTPException(409, "Cannot regenerate activation key for an archived license")
        new_key = secrets.token_urlsafe(48)
        license.activation_hash = digest(new_key, settings.pepper)
        customer = session.get(Customer, license.customer_id)
        audit(session, "license_key_regenerated", auth[0].username,
              reason=f"{license.id}: Activation key regenerated. Reason: {body.reason}")
        session.commit()
        return {
            "license_id": license.id,
            "customer": customer.name if customer else "Unknown",
            "activation_key": new_key,
            "expires_at": utc(license.expires_at).isoformat(),
            "max_devices": license.max_devices,
            "message": "Activation key regenerated successfully. Store it securely; it will not be displayed again."
        }

    @router.get("/admin/licenses/{license_id}/history")
    def license_history(license_id: uuid.UUID, offset: int = 0, limit: int = 100, auth=Depends(admin), session: Session = Depends(db)):
        if offset < 0 or not 1 <= limit <= 500:
            raise HTTPException(422, "Invalid pagination")
        license = session.get(License, str(license_id))
        if not license:
            raise HTTPException(404, "License not found")
        condition = or_(Audit.reason.icontains(str(license_id)), Audit.device_id.in_(select(Device.id).where(Device.license_id == str(license_id))))
        total = session.scalar(select(func.count()).select_from(Audit).where(condition))
        rows = list(session.scalars(select(Audit).where(condition).order_by(Audit.created_at.desc(), Audit.id).offset(offset).limit(limit)))
        record_view(session, auth[0], "admin_license_history_viewed", token_hash=auth[1].token_hash)
        return {
            "license_id": license.id,
            "total": total,
            "events": [
                {
                    "event": a.event,
                    "actor": a.actor,
                    "device_id": a.device_id,
                    "reason": a.reason,
                    "created_at": utc(a.created_at).isoformat()
                }
                for a in rows
            ]
        }

    @router.post("/admin/licenses/issue")
    def issue_license(body: LicenseIssue, auth=Depends(admin), session: Session = Depends(db)):
        now = clock()
        expires = body.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires <= now:
            raise HTTPException(400, "License expiration date must be in the future")
        if body.max_devices < 1:
            raise HTTPException(422, "Maximum allowed devices must be at least 1")

        throttle(session, "issue-license:" + auth[0].username, 30, 300)

        customer = session.scalars(select(Customer).where(Customer.name == body.customer)).first()
        if not customer:
            customer = Customer(id=str(uuid.uuid4()), name=body.customer)
            session.add(customer)
            session.flush()

        activation = secrets.token_urlsafe(48)
        license_id = str(uuid.uuid4())
        activation_hash = digest(activation, settings.pepper)

        license = License(
            id=license_id,
            customer_id=customer.id,
            activation_hash=activation_hash,
            expires_at=expires,
            max_devices=body.max_devices,
            status="ACTIVE",
        )
        session.add(license)

        audit_reason = f"{license_id}: {body.notes.strip()}" if body.notes.strip() else license_id
        audit(session, "license_issued", auth[0].username, reason=audit_reason)
        session.commit()

        return {
            "license_id": license.id,
            "customer_id": customer.id,
            "customer": customer.name,
            "activation_key": activation,
            "expires_at": utc(license.expires_at).isoformat(),
            "max_devices": license.max_devices,
            "status": "ACTIVE",
        }

    def _query_audit(
        session: Session,
        *,
        hide_views: bool = False,
        category: str = "all",
        q: str = "",
    ) -> list[dict]:
        query = select(Audit)
        if hide_views:
            query = query.where(~Audit.event.ilike("%_viewed"))
        if q.strip():
            term = q.strip()
            query = query.where(
                or_(
                    Audit.event.icontains(term, autoescape=True),
                    Audit.actor.icontains(term, autoescape=True),
                    Audit.device_id.icontains(term, autoescape=True),
                    Audit.reason.icontains(term, autoescape=True),
                )
            )
        rows = list(session.scalars(query.order_by(Audit.created_at.desc(), Audit.id.desc()).limit(200)))
        items = [
            {
                "event": a.event,
                "category": _audit_event_category(a.event),
                "actor": a.actor,
                "device_id": a.device_id,
                "reason": a.reason,
                "created_at": utc(a.created_at).isoformat(),
            }
            for a in rows
        ]
        oa_query = select(OwnerAuditLog)
        if hide_views:
            oa_query = oa_query.where(~OwnerAuditLog.event.ilike("%_viewed"))
        if q.strip():
            term = q.strip()
            oa_query = oa_query.where(
                or_(
                    OwnerAuditLog.event.icontains(term, autoescape=True),
                    OwnerAuditLog.actor.icontains(term, autoescape=True),
                    OwnerAuditLog.license_id.icontains(term, autoescape=True),
                    OwnerAuditLog.mobile_device_id.icontains(term, autoescape=True),
                    OwnerAuditLog.detail.icontains(term, autoescape=True),
                    OwnerAuditLog.ip_address.icontains(term, autoescape=True),
                )
            )
        oa_rows = list(session.scalars(oa_query.order_by(OwnerAuditLog.created_at.desc(), OwnerAuditLog.id.desc()).limit(100)))
        for oa in oa_rows:
            detail_text = oa.detail or ""
            if oa.ip_address and oa.ip_address not in detail_text:
                detail_text = f"{detail_text} (IP {oa.ip_address})".strip()
            items.append(
                {
                    "event": oa.event,
                    "category": _audit_event_category(oa.event),
                    "actor": oa.actor,
                    "device_id": oa.mobile_device_id or oa.license_id or oa.desktop_device_id,
                    "reason": detail_text,
                    "created_at": utc(oa.created_at).isoformat(),
                }
            )
        items.sort(key=lambda item: item["created_at"], reverse=True)
        if category != "all":
            items = [item for item in items if item["category"] == category]
        return items[:200]

    @router.get("/admin/audit")
    def audit_list(
        hide_views: bool = False,
        category: Literal["all", "license", "desktop", "mobile", "security"] = "all",
        q: str = Query(default="", max_length=200),
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        result = _query_audit(session, hide_views=hide_views, category=category, q=q)
        record_view(session, auth[0], "admin_audit_viewed", token_hash=auth[1].token_hash)
        return result

    @router.get("/admin/dashboard-data")
    def dashboard_data(
        device_offset: int = 0,
        device_limit: int = 20,
        activity: Literal["all", "online", "recent", "recently_online", "offline"] = "all",
        device_q: str = Query(default="", max_length=200),
        device_status: Literal["all", "AUTHORIZED", "PENDING", "REVOKED", "EXPIRED", "LIMIT_REACHED", "NEW", "UNLINKED"] = "all",
        license_id: uuid.UUID | None = None,
        license_offset: int = 0,
        license_limit: int = 20,
        license_q: str = Query(default="", max_length=200),
        license_status: Literal["all", "ACTIVE", "REVOKED", "EXPIRED", "ARCHIVED"] = "all",
        mobile_offset: int = 0,
        mobile_limit: int = 20,
        mobile_status: Literal["all", "pending", "approved", "revoked"] = "all",
        mobile_location: Literal["all", "shared", "old_app", "missing"] = "all",
        mobile_q: str = Query(default="", max_length=200),
        audit_hide_views: bool = False,
        audit_category: Literal["all", "license", "desktop", "mobile", "security"] = "all",
        audit_q: str = Query(default="", max_length=200),
        network_limit: int = 24,
        auth=Depends(admin),
        session: Session = Depends(db),
    ):
        if (device_offset < 0 or not 1 <= device_limit <= 500
                or license_offset < 0 or not 1 <= license_limit <= 500
                or mobile_offset < 0 or not 1 <= mobile_limit <= 500
                or not 1 <= network_limit <= 500):
            raise HTTPException(422, "Invalid pagination")
        now = clock()
        summary_data = _query_summary(session, now)
        devices_data = _query_devices(session, now, device_offset, device_limit, activity, device_q, device_status, license_id)
        licenses_data = _query_licenses(session, now, license_offset, license_limit, license_q, license_status)
        mobiles_data = _query_all_mobiles(
            session,
            offset=mobile_offset,
            limit=mobile_limit,
            status=mobile_status,
            location_state=mobile_location,
            q=mobile_q,
            license_id=license_id,
        )
        alerts_data = _query_alerts(session)
        audit_data = _query_audit(
            session,
            hide_views=audit_hide_views,
            category=audit_category,
            q=audit_q,
        )
        if (device_offset == 0 and activity == "all" and device_status == "all"
                and not device_q.strip() and license_id is None and device_limit == network_limit):
            network_data = devices_data
        else:
            network_data = _query_devices(session, now, 0, network_limit, "all", "", "all", None)
        record_view(session, auth[0], "admin_dashboard_data_viewed", token_hash=auth[1].token_hash)
        return {
            "me": {
                "username": auth[0].username,
                "csrf_token": auth[1].csrf_value,
                "environment": settings.environment,
            },
            "summary": summary_data,
            "devices": devices_data,
            "licenses": licenses_data,
            "mobile_devices": mobiles_data,
            "alerts": alerts_data,
            "audit": audit_data,
            "network": network_data,
        }

    static = Path(__file__).resolve().parents[1] / "frontend"
    @router.get("/")
    def home():
        return RedirectResponse("/admin/sign-in", status_code=303)

    @router.get("/admin")
    def dashboard(request: Request, session: Session = Depends(db)):
        user, auth_session, token, now = _resolve_session(request, session)
        if not auth_session or not user:
            return RedirectResponse("/admin/sign-in", status_code=303)
        if user.role != "DEVELOPER":
            deny(session, "admin_authorization_rejected", user.username, "Developer authorization required")
        renewed = _maybe_renew_session(session, auth_session, token, now, request, response=None)
        record_view(session, user, "admin_dashboard_viewed", token_hash=auth_session.token_hash)
        resp = FileResponse(static / "index.html")
        if renewed:
            _set_session_cookie(resp, token, request)
        return resp

    @router.get("/admin/sign-in")
    def signin():
        return FileResponse(static / "login.html")

    @router.get("/admin/assets/{name}")
    def asset(name: Literal["dashboard.js", "login.js", "style.css", "network.js", "three.module.min.js", "THREE-LICENSE.txt"]):
        return FileResponse(static / name)

    return router
