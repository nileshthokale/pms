"""Central schema only; independent from the local pharmacy SQLite schema."""
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.dialects.postgresql import JSONB


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "license_customers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))


class License(Base):
    __tablename__ = "licenses"
    __table_args__ = (CheckConstraint("max_devices > 0"), CheckConstraint("status IN ('ACTIVE', 'DISABLED', 'ARCHIVED')"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey("license_customers.id"), index=True)
    activation_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_devices: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (CheckConstraint("status IN ('AUTHORIZED', 'PENDING', 'REVOKED', 'LIMIT_REACHED')"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    secret_hash: Mapped[str] = mapped_column(String(64))
    license_id: Mapped[str | None] = mapped_column(ForeignKey("licenses.id"), nullable=True, index=True)
    app_version: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_activation: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    device_info: Mapped[dict | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)


class Alert(Base):
    __tablename__ = "new_device_alerts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(100), nullable=True)


class Administrator(Base):
    __tablename__ = "administrators"
    username: Mapped[str] = mapped_column(String(100), primary_key=True)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(20), default="DEVELOPER")
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("administrators.username"))
    csrf_hash: Mapped[str] = mapped_column(String(64))
    # CSRF is not an authentication token; keep it so the dashboard can recover after refresh.
    csrf_value: Mapped[str] = mapped_column(String(80))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class RateLimit(Base):
    __tablename__ = "license_rate_limits"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer, default=0)


class Audit(Base):
    __tablename__ = "license_audit"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event: Mapped[str] = mapped_column(String(80), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    device_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class MobileDevice(Base):
    __tablename__ = "mobile_devices"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'revoked')"),
        Index("ix_mobile_devices_license_status", "license_id", "status"),
        Index("ix_mobile_devices_license_install", "license_id", "install_id"),
        Index("ix_mobile_devices_fingerprint", "fingerprint_hash"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    license_id: Mapped[str] = mapped_column(ForeignKey("licenses.id"), index=True, nullable=False)
    device_name: Mapped[str] = mapped_column(String(120), default="")
    device_model: Mapped[str] = mapped_column(String(120), default="")
    manufacturer: Mapped[str] = mapped_column(String(120), default="")
    platform: Mapped[str] = mapped_column(String(30), default="web")
    os_version: Mapped[str] = mapped_column(String(60), default="")
    app_version: Mapped[str] = mapped_column(String(60), default="")
    app_build: Mapped[str] = mapped_column(String(40), default="")
    install_id: Mapped[str] = mapped_column(String(128), default="")
    fingerprint_hash: Mapped[str] = mapped_column(String(64), default="")
    language: Mapped[str] = mapped_column(String(30), default="")
    timezone: Mapped[str] = mapped_column(String(80), default="")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(20), index=True, default="pending")
    status_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    connect_count: Mapped[int] = mapped_column(Integer, default=1)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by_device_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    last_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    last_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_accuracy_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    location_sharing: Mapped[str] = mapped_column(String(40), default="unknown")


class DeviceLocationLog(Base):
    __tablename__ = "device_location_log"
    __table_args__ = (
        Index("ix_device_location_log_device_time", "mobile_device_id", "recorded_at"),
        Index("ix_device_location_log_license_time", "license_id", "recorded_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    mobile_device_id: Mapped[str] = mapped_column(ForeignKey("mobile_devices.id"), index=True, nullable=False)
    license_id: Mapped[str] = mapped_column(ForeignKey("licenses.id"), index=True, nullable=False)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lng: Mapped[float] = mapped_column(Float, nullable=False)
    accuracy_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    source: Mapped[str] = mapped_column(String(30), default="open")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class BillShareLog(Base):
    __tablename__ = "bill_share_log"
    __table_args__ = (
        Index("ix_bill_share_log_license_time", "license_id", "shared_at"),
        Index("ix_bill_share_log_device_time", "mobile_device_id", "shared_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    license_id: Mapped[str] = mapped_column(ForeignKey("licenses.id"), index=True, nullable=False)
    mobile_device_id: Mapped[str] = mapped_column(ForeignKey("mobile_devices.id"), index=True, nullable=False)
    bill_id: Mapped[str] = mapped_column(String(80), default="")
    bill_no: Mapped[str] = mapped_column(String(80), default="")
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    share_type: Mapped[str] = mapped_column(String(30), default="pdf_share")
    device_name: Mapped[str] = mapped_column(String(120), default="")
    device_model: Mapped[str] = mapped_column(String(120), default="")
    shared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ShopSyncSnapshot(Base):
    __tablename__ = "shop_sync_snapshot"
    license_id: Mapped[str] = mapped_column(ForeignKey("licenses.id"), primary_key=True)
    source_device_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    shop_name: Mapped[str] = mapped_column(String(200), default="")
    payload: Mapped[dict] = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OwnerAuditLog(Base):
    __tablename__ = "owner_audit_log"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    license_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    mobile_device_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    desktop_device_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    event: Mapped[str] = mapped_column(String(80), index=True)
    actor: Mapped[str] = mapped_column(String(100))
    detail: Mapped[str] = mapped_column(Text, default="")
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
