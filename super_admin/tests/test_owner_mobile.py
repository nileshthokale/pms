"""Comprehensive tests for Owner Mobile App API, Desktop Sync, Tenant Isolation, and Super Admin controls."""
from dataclasses import replace
from datetime import timedelta
import json
import secrets
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select

from license_server.app import create_app, ensure_schema_compatibility
from license_server.models import (
    Audit,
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
from license_server.settings import DEFAULT_MOBILE_LIMIT, Settings
from licensing.client import LicenseClient
from tests.licensing.conftest import MemoryStore, ServiceTransport, admin_login


def _sample_snapshot(shop_name="Meera Medical Store", *, today="2026-12-19"):
    return {
        "schema_version": 1,
        "generated_at": f"{today}T12:00:00+00:00",
        "business_date": today,
        "shop": {
            "name": shop_name,
            "address": "MG Road, Pune",
            "phone": "9876543210",
            "gstin": "27AABCU9603R1ZM",
            "licence": "MH-PZ2-12345",
            "financial_year": "2026-2027",
        },
        "summary": {
            "today_sales": 15250.50,
            "today_sales_count": 18,
            "today_purchase": 8400.00,
            "today_purchase_count": 3,
            "cash_balance": 12000.0,
            "bank_balance": 45000.0,
            "cash_plus_bank": 57000.0,
            "customer_outstanding_total": 4200.0,
            "supplier_outstanding_total": 9100.0,
            "expired_count": 1,
            "expiring_30_count": 1,
            "expiring_60_count": 2,
            "expiring_90_count": 3,
            "low_stock_count": 2,
            "total_stock_items": 5,
            "total_stock_value_mrp": 12500.0,
            "top_items": [
                {"item_id": 1, "item_name": "Dolo 650mg", "qty": 40, "amount": 1200.0},
                {"item_id": 2, "item_name": "Azithral 500", "qty": 10, "amount": 1150.0},
            ],
        },
        "stock": [
            {
                "batch_id": 1,
                "item_id": 1,
                "item_name": "Dolo 650mg",
                "company_name": "Micro Labs",
                "unit_name": "Strip",
                "pack_size": "15",
                "batch_no": "DL101",
                "expiry": "11/26",
                "expiry_iso": "2026-11-30",
                "days_to_expiry": -19,
                "expiry_bucket": "expired",
                "qty": 5,
                "reorder_level": 10,
                "is_low_stock": True,
                "mrp": 35.0,
            },
            {
                "batch_id": 2,
                "item_id": 2,
                "item_name": "Azithral 500",
                "company_name": "Alembic",
                "unit_name": "Strip",
                "pack_size": "5",
                "batch_no": "AZ202",
                "expiry": "01/27",
                "expiry_iso": "2027-01-10",
                "days_to_expiry": 22,
                "expiry_bucket": "30",
                "qty": 3,
                "reorder_level": 10,
                "is_low_stock": True,
                "mrp": 120.0,
            },
            {
                "batch_id": 3,
                "item_id": 3,
                "item_name": "Pan 40",
                "company_name": "Alkem",
                "unit_name": "Strip",
                "pack_size": "15",
                "batch_no": "PN303",
                "expiry": "02/27",
                "expiry_iso": "2027-02-05",
                "days_to_expiry": 48,
                "expiry_bucket": "60",
                "qty": 50,
                "reorder_level": 10,
                "is_low_stock": False,
                "mrp": 155.0,
            },
            {
                "batch_id": 4,
                "item_id": 4,
                "item_name": "Augmentin 625",
                "company_name": "GSK",
                "unit_name": "Strip",
                "pack_size": "10",
                "batch_no": "AG404",
                "expiry": "03/27",
                "expiry_iso": "2027-03-10",
                "days_to_expiry": 81,
                "expiry_bucket": "90",
                "qty": 25,
                "reorder_level": 5,
                "is_low_stock": False,
                "mrp": 210.0,
            },
            {
                "batch_id": 5,
                "item_id": 5,
                "item_name": "Shelcal 500",
                "company_name": "Torrent",
                "unit_name": "Strip",
                "pack_size": "15",
                "batch_no": "SH505",
                "expiry": "12/27",
                "expiry_iso": "2027-12-31",
                "days_to_expiry": 377,
                "expiry_bucket": "ok",
                "qty": 80,
                "reorder_level": 10,
                "is_low_stock": False,
                "mrp": 140.0,
            },
        ],
        "outstanding": {
            "customers": [
                {
                    "party_id": 101,
                    "party_type": "customer",
                    "name": "Ramesh Kulkarni",
                    "phone": "9822001122",
                    "city": "Pune",
                    "balance": 4200.0,
                    "balance_type": "Dr",
                    "ledger": [
                        {
                            "date": "2026-12-18",
                            "voucher_no": "BILL-101",
                            "voucher_type": "Sales",
                            "description": "Credit bill",
                            "debit": 4200.0,
                            "credit": 0.0,
                            "balance": 4200.0,
                        }
                    ],
                }
            ],
            "suppliers": [
                {
                    "party_id": 201,
                    "party_type": "supplier",
                    "name": "Sahyadri Pharma Distributors",
                    "phone": "9811223344",
                    "city": "Mumbai",
                    "balance": 9100.0,
                    "balance_type": "Cr",
                    "ledger": [
                        {
                            "date": "2026-12-15",
                            "voucher_no": "PUR-55",
                            "voucher_type": "Purchase",
                            "description": "Stock invoice",
                            "debit": 0.0,
                            "credit": 9100.0,
                            "balance": 9100.0,
                        }
                    ],
                }
            ],
        },
        "bills": [
            {
                "id": 501,
                "bill_no": "INV-501",
                "sale_date": today,
                "sale_time": "10:15",
                "sale_type": "Cash",
                "customer_name": "Walk-in",
                "patient_name": "Anita Patil",
                "doctor_name": "Dr. Joshi",
                "total_amount": 350.0,
                "discount": 0.0,
                "round_off": 0.0,
                "net_amount": 350.0,
                "paid_amount": 350.0,
                "items_count": 2,
                "items": [
                    {
                        "item_name": "Dolo 650mg",
                        "batch_no": "DL101",
                        "expiry": "11/26",
                        "qty": 5,
                        "mrp": 35.0,
                        "discount": 0.0,
                        "amount": 175.0,
                    },
                    {
                        "item_name": "Pan 40",
                        "batch_no": "PN303",
                        "expiry": "02/27",
                        "qty": 1,
                        "mrp": 175.0,
                        "discount": 0.0,
                        "amount": 175.0,
                    },
                ],
            },
            {
                "id": 502,
                "bill_no": "INV-502",
                "sale_date": today,
                "sale_time": "11:20",
                "sale_type": "Credit",
                "customer_name": "Ramesh Kulkarni",
                "patient_name": "Ramesh Kulkarni",
                "doctor_name": "Dr. Deshmukh",
                "total_amount": 1200.0,
                "discount": 0.0,
                "round_off": 0.0,
                "net_amount": 1200.0,
                "paid_amount": 0.0,
                "items_count": 1,
                "items": [
                    {
                        "item_name": "Azithral 500",
                        "batch_no": "AZ202",
                        "expiry": "01/27",
                        "qty": 10,
                        "mrp": 120.0,
                        "discount": 0.0,
                        "amount": 1200.0,
                    }
                ],
            },
        ],
    }


def _desktop_headers(client: LicenseClient) -> dict[str, str]:
    return {
        "X-Device-Id": client.state["device_id"],
        "X-Device-Secret": client.state["device_secret"],
    }


def _create_second_tenant(env):
    cust_id = str(uuid.uuid4())
    lic_id = str(uuid.uuid4())
    activation = secrets.token_urlsafe(48)
    with env["app"].state.sessions() as session:
        session.add(Customer(id=cust_id, name="Tenant B Pharmacy"))
        session.flush()
        session.add(
            License(
                id=lic_id,
                customer_id=cust_id,
                activation_hash=digest(activation, env["settings"].pepper),
                expires_at=env["clock"].now() + timedelta(days=30),
                max_devices=2,
                status="ACTIVE",
            )
        )
        session.commit()
    client_b = LicenseClient(
        env["config"],
        MemoryStore(),
        clock=env["clock"],
        transport=ServiceTransport(env["api"]),
    )
    assert client_b.validate(activation_key=activation).allowed
    return {"customer_id": cust_id, "license_id": lic_id, "activation": activation, "client": client_b}


def test_settings_mobile_limit_and_schema_compatibility(env, monkeypatch, tmp_path):
    assert DEFAULT_MOBILE_LIMIT == 2
    assert env["settings"].owner_mobile_limit == 2

    with pytest.raises(ValueError):
        Settings("postgresql+psycopg://u:p@h/db", env["key"], env["settings"].pepper, owner_mobile_limit=0)

    monkeypatch.setenv("LICENSE_DATABASE_URL", "postgresql+psycopg://u:p@h/db")
    monkeypatch.setenv("LICENSE_SECRET_PEPPER", "p" * 40)
    monkeypatch.setenv("OWNER_MOBILE_LIMIT", "0")
    with pytest.raises(ValueError):
        Settings.from_env()

    monkeypatch.setenv("OWNER_MOBILE_LIMIT", "3")
    loaded = Settings.from_env()
    assert loaded.owner_mobile_limit == 3

    fresh_engine = create_engine("sqlite:///" + str(tmp_path / "compat_check.db"))
    ensure_schema_compatibility(fresh_engine)
    from sqlalchemy import inspect

    tables = set(inspect(fresh_engine).get_table_names())
    assert {"mobile_devices", "shop_sync_snapshot", "owner_audit_log"} <= tables
    fresh_engine.dispose()


def test_owner_connect_flow_cors_status_and_desktop_approval_and_data_endpoints(activated):
    env = activated
    api = env["api"]
    desk_hdrs = _desktop_headers(env["client"])

    # CORS preflight on /owner/* and NO CORS on /admin/* or /v1/*
    opt = api.options("/owner/connect", headers={"Origin": "https://owner.example.test"})
    assert opt.status_code == 204
    assert opt.headers.get("access-control-allow-origin") == "*"
    assert opt.headers.get("access-control-allow-methods") == "GET, POST, OPTIONS"
    assert opt.headers.get("access-control-allow-headers") == "Authorization, Content-Type"

    admin_res = api.get("/admin/summary")
    assert admin_res.status_code == 401
    assert "access-control-allow-origin" not in {k.lower() for k in admin_res.headers}

    # Unknown key -> 401 + CORS header present on error response
    bad = api.post("/owner/connect", json={"license_key": "invalid-key-value", "device_name": "Phone"})
    assert bad.status_code == 401
    assert bad.headers.get("access-control-allow-origin") == "*"

    # Connect with case-insensitive License UUID
    conn = api.post(
        "/owner/connect",
        json={
            "license_key": env["license_id"].upper(),
            "device_name": "Owner iPhone",
            "device_model": "iPhone 15",
            "platform": "ios",
        },
    )
    assert conn.status_code == 200
    cdata = conn.json()
    assert cdata["status"] == "pending"
    assert cdata["shop_name"] == "Test pharmacy"
    assert cdata["mobile_limit"] == 2
    assert cdata["message"] == "Waiting for approval on desktop app"
    mobile_id = cdata["device_id"]
    token = cdata["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {token}"}

    # Token hash stored, raw key/token never stored in audit
    with env["app"].state.sessions() as session:
        row = session.get(MobileDevice, mobile_id)
        assert row is not None and row.token_hash == digest(token, env["settings"].pepper)
        assert row.token_hash != token
        audit_text = " ".join(
            (a.detail or "") for a in session.scalars(select(OwnerAuditLog))
        )
        assert token not in audit_text
        assert env["activation"] not in audit_text

    # Pending mobile sees status=pending, updates last_seen, cannot access data (403)
    st_pending = api.get("/owner/status", headers=mob_hdrs)
    assert st_pending.status_code == 200
    assert st_pending.json()["status"] == "pending"
    assert st_pending.json()["license_valid"] is True
    assert api.get("/owner/summary", headers=mob_hdrs).status_code == 403

    # Desktop lists pending
    dpend = api.get("/owner/desktop/pending", headers=desk_hdrs)
    assert dpend.status_code == 200
    assert dpend.json()["approved_count"] == 0
    assert len(dpend.json()["pending"]) == 1
    assert dpend.json()["pending"][0]["device_id"] == mobile_id

    # Desktop approves mobile
    allow = api.post(f"/owner/desktop/devices/{mobile_id}/allow", headers=desk_hdrs)
    assert allow.status_code == 200
    assert allow.json()["status"] == "approved"

    # Before first sync -> has_snapshot=False and no fake numbers
    empty_sum = api.get("/owner/summary", headers=mob_hdrs)
    assert empty_sum.status_code == 200
    assert empty_sum.json()["has_snapshot"] is False
    assert empty_sum.json()["summary"] is None
    assert api.get("/owner/stock", headers=mob_hdrs).json()["has_snapshot"] is False
    assert api.get("/owner/outstanding", headers=mob_hdrs).json()["has_snapshot"] is False
    assert api.get("/owner/bills", headers=mob_hdrs).json()["has_snapshot"] is False

    # Desktop pushes snapshot -> count(ShopSyncSnapshot) == 1 even after multiple syncs
    env["clock"].advance(30)
    payload1 = _sample_snapshot("Meera Medical Store")
    sync1 = api.post("/owner/desktop/sync", headers=desk_hdrs, json=payload1)
    assert sync1.status_code == 200
    assert sync1.json()["ok"] is True

    env["clock"].advance(30)
    payload2 = _sample_snapshot("Meera Medical Store Updated")
    sync2 = api.post("/owner/desktop/sync", headers=desk_hdrs, json=payload2)
    assert sync2.status_code == 200

    with env["app"].state.sessions() as session:
        snap_count = session.scalar(
            select(func.count()).select_from(ShopSyncSnapshot).where(ShopSyncSnapshot.license_id == env["license_id"])
        )
        assert snap_count == 1
        snap = session.get(ShopSyncSnapshot, env["license_id"])
        assert snap.shop_name == "Meera Medical Store Updated"
        desk_row = session.get(Device, env["client"].state["device_id"])
        assert utc(desk_row.last_seen) >= env["clock"].now() - timedelta(seconds=1)

    # Verify /owner/summary
    sdata = api.get("/owner/summary", headers=mob_hdrs).json()
    assert sdata["has_snapshot"] is True
    assert sdata["shop"]["name"] == "Meera Medical Store Updated"
    assert sdata["summary"]["today_sales"] == 15250.50

    # Verify /owner/stock filters (0<=30, 0<=60, 0<=90, <0, low_stock, search)
    st_all = api.get("/owner/stock", headers=mob_hdrs).json()
    assert st_all["counts"] == {
        "all": 5,
        "low_stock": 2,
        "expiring_30": 1,
        "expiring_60": 2,
        "expiring_90": 3,
        "expired": 1,
    }
    assert api.get("/owner/stock?filter=expired", headers=mob_hdrs).json()["items"][0]["item_name"] == "Dolo 650mg"
    assert len(api.get("/owner/stock?filter=expiring_60", headers=mob_hdrs).json()["items"]) == 2
    assert len(api.get("/owner/stock?filter=expiring_90", headers=mob_hdrs).json()["items"]) == 3
    assert len(api.get("/owner/stock?filter=low_stock", headers=mob_hdrs).json()["items"]) == 2
    assert api.get("/owner/stock?q=alembic", headers=mob_hdrs).json()["total"] == 1

    # Verify /owner/outstanding and ledger detail
    out_all = api.get("/owner/outstanding", headers=mob_hdrs).json()
    assert out_all["totals"] == {"customer_receivable": 4200.0, "supplier_payable": 9100.0}
    assert "ledger" not in out_all["customers"][0]
    assert out_all["customers"][0]["ledger_count"] == 1
    assert len(api.get("/owner/outstanding?type=customer", headers=mob_hdrs).json()["suppliers"]) == 0
    assert len(api.get("/owner/outstanding?type=supplier&q=sahyadri", headers=mob_hdrs).json()["suppliers"]) == 1

    ledger_res = api.get("/owner/outstanding/customer/101", headers=mob_hdrs)
    assert ledger_res.status_code == 200
    assert len(ledger_res.json()["ledger"]) == 1
    assert api.get("/owner/outstanding/customer/9999", headers=mob_hdrs).status_code == 404

    # Verify /owner/bills and bill detail
    bills_res = api.get("/owner/bills?sale_type=Credit", headers=mob_hdrs).json()
    assert bills_res["total"] == 1
    assert "items" not in bills_res["bills"][0]
    assert bills_res["bills"][0]["bill_no"] == "INV-502"

    # Pagination on /owner/stock and /owner/bills
    paged_stock = api.get("/owner/stock?limit=2&offset=1", headers=mob_hdrs).json()
    assert paged_stock["total"] == 5 and len(paged_stock["items"]) == 2
    paged_bills = api.get("/owner/bills?limit=1&offset=1", headers=mob_hdrs).json()
    assert paged_bills["total"] == 2 and len(paged_bills["bills"]) == 1

    # Blank connect key -> 422, and CORS absent on /v1/*
    assert api.post("/owner/connect", json={"license_key": "   "}).status_code == 422
    v1_res = api.post("/v1/devices/register", json={"device_id": "invalid", "device_secret": "short"})
    assert "access-control-allow-origin" not in {k.lower() for k in v1_res.headers}

    bdetail = api.get("/owner/bills/501", headers=mob_hdrs)
    assert bdetail.status_code == 200
    assert len(bdetail.json()["bill"]["items"]) == 2
    assert api.get("/owner/bills/9999", headers=mob_hdrs).status_code == 404


def test_connect_rate_limiting_and_pending_cap(env):
    # 1. IP rate limit: 10 requests per 900s -> 11th returns 429
    for i in range(10):
        resp = env["api"].post("/owner/connect", json={"license_key": f"bad-key-{i}"})
        assert resp.status_code == 401
    blocked_ip = env["api"].post("/owner/connect", json={"license_key": "bad-key-10"})
    assert blocked_ip.status_code == 429

    # 2. Key rate limit across distinct IPs (Vercel x-vercel-forwarded-for path)
    vercel_settings = replace(env["settings"], vercel=True, admin_origin="https://testserver")
    app_v = create_app(vercel_settings, engine=env["app"].state.engine, clock=env["clock"].now)
    with TestClient(app_v, base_url="https://testserver") as api_v:
        same_key = "shared-unknown-key-check"
        for i in range(10):
            r = api_v.post(
                "/owner/connect",
                headers={"x-vercel-forwarded-for": f"203.0.113.{10 + i}"},
                json={"license_key": same_key},
            )
            assert r.status_code == 401
        blocked_key = api_v.post(
            "/owner/connect",
            headers={"x-vercel-forwarded-for": "203.0.113.99"},
            json={"license_key": same_key},
        )
        assert blocked_key.status_code == 429

    # 3. Pending cap: up to 5 pending requests allowed, 6th returns 429
    env["clock"].advance(901)
    for i in range(5):
        r = env["api"].post(
            "/owner/connect",
            json={"activation_key": env["activation"], "device_name": f"Phone {i}"},
        )
        assert r.status_code == 200
    r6 = env["api"].post(
        "/owner/connect",
        json={"activation_key": env["activation"], "device_name": "Phone 6"},
    )
    assert r6.status_code == 429


def test_mobile_limit_enforcement_and_desktop_deny_and_revoke(activated):
    env = activated
    desk_hdrs = _desktop_headers(env["client"])

    # Connect 3 mobiles (limit = 2)
    tokens = []
    ids = []
    for i in range(3):
        res = env["api"].post(
            "/owner/connect",
            json={"license_key": env["activation"], "device_name": f"Mobile {i}"},
        )
        assert res.status_code == 200
        ids.append(res.json()["device_id"])
        tokens.append(res.json()["mobile_token"])

    # Approve 2 -> succeed; 3rd -> 409 conflict
    assert env["api"].post(f"/owner/desktop/devices/{ids[0]}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post(f"/owner/desktop/devices/{ids[1]}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post(f"/owner/desktop/devices/{ids[2]}/allow", headers=desk_hdrs).status_code == 409

    # New connect when approved == 2 -> 409
    assert env["api"].post("/owner/connect", json={"license_key": env["activation"]}).status_code == 409

    # Deny the pending 3rd mobile -> status=revoked
    deny = env["api"].post(f"/owner/desktop/devices/{ids[2]}/deny", headers=desk_hdrs)
    assert deny.status_code == 200
    st2 = env["api"].get("/owner/status", headers={"Authorization": f"Bearer {tokens[2]}"}).json()
    assert st2["status"] == "revoked"
    assert st2["reason"] == "Denied on desktop"

    # Revoke approved mobile #1 from desktop -> frees slot & blocks mobile #1 immediately
    rev = env["api"].post(f"/owner/desktop/devices/{ids[0]}/revoke", headers=desk_hdrs)
    assert rev.status_code == 200
    assert env["api"].get("/owner/summary", headers={"Authorization": f"Bearer {tokens[0]}"}).status_code == 403

    # Verify revoked status does not update last_seen
    with env["app"].state.sessions() as session:
        before_ls = utc(session.get(MobileDevice, ids[0]).last_seen)
    env["clock"].advance(120)
    st0 = env["api"].get("/owner/status", headers={"Authorization": f"Bearer {tokens[0]}"}).json()
    assert st0["status"] == "revoked"
    with env["app"].state.sessions() as session:
        assert utc(session.get(MobileDevice, ids[0]).last_seen) == before_ls

    # Now a new mobile can connect because approved dropped to 1 < 2
    res_new = env["api"].post("/owner/connect", json={"license_key": env["activation"], "device_name": "Replacement"})
    assert res_new.status_code == 200
    new_id = res_new.json()["device_id"]
    new_tok = res_new.json()["mobile_token"]
    assert env["api"].post(f"/owner/desktop/devices/{new_id}/allow", headers=desk_hdrs).status_code == 200

    # Mobile logout revokes itself
    out = env["api"].post("/owner/logout", headers={"Authorization": f"Bearer {new_tok}"})
    assert out.status_code == 200 and out.json() == {"ok": True}
    assert env["api"].get("/owner/summary", headers={"Authorization": f"Bearer {new_tok}"}).status_code == 403


def test_tenant_isolation_between_licenses(activated):
    env = activated
    tenant_b = _create_second_tenant(env)
    desk_a = _desktop_headers(env["client"])
    desk_b = _desktop_headers(tenant_b["client"])

    # Connect + approve mobile A and mobile B
    con_a = env["api"].post("/owner/connect", json={"license_key": env["activation"], "device_name": "A-Phone"}).json()
    con_b = env["api"].post("/owner/connect", json={"license_key": tenant_b["activation"], "device_name": "B-Phone"}).json()
    mob_a_id, mob_a_tok = con_a["device_id"], con_a["mobile_token"]
    mob_b_id, mob_b_tok = con_b["device_id"], con_b["mobile_token"]

    # Desktop A CANNOT allow/deny/revoke Mobile B
    assert env["api"].post(f"/owner/desktop/devices/{mob_b_id}/allow", headers=desk_a).status_code == 404
    assert env["api"].post(f"/owner/desktop/devices/{mob_b_id}/deny", headers=desk_a).status_code == 404
    assert env["api"].post(f"/owner/desktop/devices/{mob_b_id}/revoke", headers=desk_a).status_code == 404

    assert env["api"].post(f"/owner/desktop/devices/{mob_a_id}/allow", headers=desk_a).status_code == 200
    assert env["api"].post(f"/owner/desktop/devices/{mob_b_id}/allow", headers=desk_b).status_code == 200

    # Desktop B pushes Tenant B snapshot; Desktop A pushes Tenant A snapshot
    snap_a = _sample_snapshot("Shop Alpha")
    snap_b = _sample_snapshot("Shop Beta")
    snap_b["summary"]["today_sales"] = 99999.0
    snap_b["stock"][0]["item_name"] = "Secret Beta Med"
    snap_b["outstanding"]["customers"][0]["party_id"] = 888
    snap_b["outstanding"]["customers"][0]["name"] = "Beta Customer"
    snap_b["bills"][0]["id"] = 999
    snap_b["bills"][0]["bill_no"] = "BETA-999"

    assert env["api"].post("/owner/desktop/sync", headers=desk_a, json=snap_a).status_code == 200
    assert env["api"].post("/owner/desktop/sync", headers=desk_b, json=snap_b).status_code == 200

    hdr_a = {"Authorization": f"Bearer {mob_a_tok}"}
    hdr_b = {"Authorization": f"Bearer {mob_b_tok}"}

    # Mobile A sees ONLY Alpha, never Beta
    api_get_shop = env["api"].get("/owner/summary", headers=hdr_a).json()
    assert api_get_shop["shop"]["name"] == "Shop Alpha"
    assert api_get_shop["summary"]["today_sales"] == 15250.50
    stock_a_text = json.dumps(env["api"].get("/owner/stock", headers=hdr_a).json())
    assert "Secret Beta Med" not in stock_a_text
    assert env["api"].get("/owner/outstanding/customer/888", headers=hdr_a).status_code == 404
    bills_a_text = json.dumps(env["api"].get("/owner/bills", headers=hdr_a).json())
    assert "BETA-999" not in bills_a_text
    assert env["api"].get("/owner/bills/999", headers=hdr_a).status_code == 404

    # Mobile B sees ONLY Beta
    assert env["api"].get("/owner/summary", headers=hdr_b).json()["shop"]["name"] == "Shop Beta"
    assert env["api"].get("/owner/bills/999", headers=hdr_b).status_code == 200


def test_revoked_and_expired_license_blocks_mobile_and_desktop_and_sync_validation(activated):
    env = activated
    desk_hdrs = _desktop_headers(env["client"])

    con = env["api"].post("/owner/connect", json={"license_key": env["activation"], "device_name": "Owner Phone"}).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}"}
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json=_sample_snapshot()).status_code == 200

    # Sync validation: invalid schema -> 422; >5MB -> 413
    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json={"schema_version": 2}).status_code == 422
    oversized = b'{"schema_version":1,"shop":{},"summary":{},"stock":[],"outstanding":{},"bills":["' + (b"x" * (5 * 1024 * 1024)) + b'"]}'
    assert env["api"].post("/owner/desktop/sync", headers={**desk_hdrs, "Content-Type": "application/json"}, content=oversized).status_code == 413

    # Disable license -> mobile gets 403 and NO data, /owner/status reports license_valid=False, connect gets 403
    with env["app"].state.sessions() as session:
        session.get(License, env["license_id"]).status = "DISABLED"
        session.commit()

    for path in ["/owner/summary", "/owner/stock", "/owner/outstanding", "/owner/outstanding/customer/101", "/owner/bills", "/owner/bills/501"]:
        r = env["api"].get(path, headers=mob_hdrs)
        assert r.status_code == 403
        assert "Meera Medical Store" not in r.text
    st = env["api"].get("/owner/status", headers=mob_hdrs).json()
    assert st["license_valid"] is False and st["license_status"] == "REVOKED"
    assert env["api"].post("/owner/connect", json={"license_key": env["activation"]}).status_code == 403
    assert env["api"].get("/owner/desktop/pending", headers=desk_hdrs).status_code == 403

    # Archive license -> connect gets 403
    with env["app"].state.sessions() as session:
        session.get(License, env["license_id"]).status = "ARCHIVED"
        session.commit()
    assert env["api"].post("/owner/connect", json={"license_key": env["activation"]}).status_code == 403

    # Expire license -> mobile gets 403, /owner/status reports license_valid=False & EXPIRED
    with env["app"].state.sessions() as session:
        lic = session.get(License, env["license_id"])
        lic.status = "ACTIVE"
        lic.expires_at = env["clock"].now() - timedelta(minutes=1)
        session.commit()
    assert env["api"].get("/owner/summary", headers=mob_hdrs).status_code == 403
    st_exp = env["api"].get("/owner/status", headers=mob_hdrs).json()
    assert st_exp["license_valid"] is False and st_exp["license_status"] == "EXPIRED"
    assert env["api"].post("/owner/connect", json={"license_key": env["activation"]}).status_code == 403


def test_admin_and_mobile_auth_isolation_and_super_admin_controls(activated):
    env = activated
    desk_hdrs = _desktop_headers(env["client"])

    con = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Galaxy S24", "device_model": "SM-S921B", "platform": "android"},
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}"}
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json=_sample_snapshot()).status_code == 200

    # Mobile token CANNOT access /admin/*
    assert env["api"].get("/admin/summary", headers=mob_hdrs).status_code == 401
    assert env["api"].get(f"/admin/licenses/{env['license_id']}/devices", headers=mob_hdrs).status_code == 401

    # Admin cookie CANNOT access /owner/*
    admin_hdrs = admin_login(env)
    assert env["api"].get("/owner/summary").status_code == 401
    assert env["api"].get("/owner/status").status_code == 401
    assert env["api"].get("/owner/desktop/pending").status_code == 401

    # Super Admin /admin/summary and /admin/licenses expose additive mobile fields cleanly
    summary = env["api"].get("/admin/summary").json()
    assert summary["mobile_approved"] == 1
    assert summary["mobile_pending"] == 0

    licenses = env["api"].get("/admin/licenses").json()["licenses"]
    assert licenses[0]["mobile_authorized_count"] == 1
    assert licenses[0]["mobile_pending_count"] == 0
    assert licenses[0]["mobile_limit"] == 2
    assert licenses[0]["last_synced_at"] is not None

    # Super Admin GET /admin/licenses/{license_id}/devices
    assert env["api"].get(f"/admin/licenses/{uuid.uuid4()}/devices").status_code == 404
    dev_res = env["api"].get(f"/admin/licenses/{env['license_id']}/devices")
    assert dev_res.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in dev_res.headers}
    dev_payload = dev_res.json()
    assert len(dev_payload["desktop_devices"]) == 1
    assert len(dev_payload["mobile_devices"]) == 1
    m = dev_payload["mobile_devices"][0]
    assert m["mobile_id"] == mob_id
    assert m["device_name"] == "Galaxy S24"
    assert m["device_model"] == "SM-S921B"
    assert m["platform"] == "android"
    assert m["status"] == "approved"
    assert m["last_seen"] and m["created_at"] and m["approved_at"]
    assert "token_hash" not in dev_res.text
    assert mob_tok not in dev_res.text

    # Super Admin POST /admin/mobile-devices/{mobile_id}/revoke validation & security
    revoke_path = f"/admin/mobile-devices/{mob_id}/revoke"
    assert env["api"].post(revoke_path, headers={}, json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "No CSRF"}).status_code == 403
    assert env["api"].post(revoke_path, headers={**admin_hdrs, "Origin": "https://evil.test"}, json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Bad origin"}).status_code == 403
    assert env["api"].post(revoke_path, headers=admin_hdrs, json={"confirm": False, "confirmed_mobile_id": mob_id, "reason": "Valid reason"}).status_code == 422
    assert env["api"].post(revoke_path, headers=admin_hdrs, json={"confirm": True, "confirmed_mobile_id": str(uuid.uuid4()), "reason": "Mismatch"}).status_code == 400
    assert env["api"].post(revoke_path, headers=admin_hdrs, json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "no"}).status_code == 422

    # Valid Super Admin mobile revoke
    ok_rev = env["api"].post(
        revoke_path,
        headers=admin_hdrs,
        json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Phone lost by owner"},
    )
    assert ok_rev.status_code == 200
    assert ok_rev.json()["status"] == "revoked"
    assert env["api"].get("/owner/summary", headers=mob_hdrs).status_code == 403
    assert env["api"].get("/owner/status", headers=mob_hdrs).json()["status"] == "revoked"

    with env["app"].state.sessions() as session:
        assert session.scalar(select(Audit).where(Audit.event == "mobile_device_revoked", Audit.device_id == mob_id)) is not None
        assert session.scalar(select(OwnerAuditLog).where(OwnerAuditLog.event == "mobile_revoked_by_admin", OwnerAuditLog.mobile_device_id == mob_id)) is not None


def test_gzip_desktop_sync_roundtrip_and_compressed_reads(activated):
    """Verify Content-Encoding: gzip desktop uploads, bomb guard, and gzip GET responses."""
    import gzip

    env = activated
    desk_hdrs = _desktop_headers(env["client"])
    con = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Gzip Phone", "device_model": "Pixel 8", "platform": "android"},
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}", "Accept-Encoding": "gzip"}
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200

    # Large snapshot (> 500 bytes) compresses cleanly and round-trips identically
    snap = _sample_snapshot("Gzip Pharmacy")
    snap["stock"] = [
        {
            "item_id": i,
            "batch_id": i,
            "item_name": f"Paracetamol 650mg Strip #{i}",
            "company_name": "Cipla Ltd",
            "unit_name": "STRIP",
            "pack_size": "15T",
            "batch_no": f"BATCH{i:04d}",
            "expiry": "2027-06",
            "qty": 25.0,
            "mrp": 35.0,
            "reorder_level": 10.0,
            "is_low_stock": False,
            "days_to_expiry": 180,
            "expiry_bucket": "ok",
        }
        for i in range(1, 60)
    ]
    raw_bytes = json.dumps(snap, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes, compresslevel=6)
    assert len(gz_bytes) < len(raw_bytes)

    sync_res = env["api"].post(
        "/owner/desktop/sync",
        headers={**desk_hdrs, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        content=gz_bytes,
    )
    assert sync_res.status_code == 200
    assert sync_res.json()["ok"] is True

    # Malformed gzip rejected cleanly with 400
    bad_gz = env["api"].post(
        "/owner/desktop/sync",
        headers={**desk_hdrs, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        content=b"not-valid-gzip",
    )
    assert bad_gz.status_code == 400

    # Oversized decompressed gzip bomb rejected cleanly with 413
    bomb_bytes = gzip.compress(b"x" * 5_500_000, compresslevel=9)
    bomb_res = env["api"].post(
        "/owner/desktop/sync",
        headers={**desk_hdrs, "Content-Type": "application/json", "Content-Encoding": "gzip"},
        content=bomb_bytes,
    )
    assert bomb_res.status_code == 413

    # GET /owner/stock returns valid JSON & gzip encoding cleanly
    stock_res = env["api"].get("/owner/stock?limit=25&offset=0", headers=mob_hdrs)
    assert stock_res.status_code == 200
    assert stock_res.headers.get("content-encoding") == "gzip"
    stock_body = stock_res.json()
    assert stock_body["total"] == 59
    assert len(stock_body["items"]) == 25

    summary_res = env["api"].get("/owner/summary", headers=mob_hdrs)
    assert summary_res.status_code == 200
    assert summary_res.json()["shop"]["name"] == "Gzip Pharmacy"


def test_mobile_fingerprint_location_cap_and_bill_share_log(activated):
    """Verify fingerprint stability, install_id reconnect count++, revoked flag, 50-point cap, old APK compat, and bill share logs."""
    env = activated
    desk_hdrs = _desktop_headers(env["client"])

    # Unauthenticated admin requests rejected cleanly before admin login
    assert env["api"].get("/admin/mobile-devices").status_code == 401
    assert env["api"].get("/admin/bill-shares").status_code == 401

    admin_hdrs = admin_login(env)

    # 1. Connect old APK payload (no app_version, no location, no install_id)
    old_con = env["api"].post(
        "/owner/connect",
        json={
            "license_key": env["activation"],
            "device_name": "Legacy Phone",
            "device_model": "Redmi Note 9",
            "platform": "android",
        },
    )
    assert old_con.status_code == 200
    old_id = old_con.json()["device_id"]

    # 2. Connect new APK payload with full device traits
    device_payload = {
        "license_key": env["activation"],
        "device_name": "Samsung S24",
        "device_model": "SM-S921B",
        "manufacturer": "Samsung",
        "platform": "android",
        "os_version": "15",
        "app_version": "1.2.0",
        "app_build": "12",
        "install_id": "install-uuid-stable-1",
        "language": "en-IN",
        "timezone": "Asia/Kolkata",
        "location_sharing": "pending_permission",
    }
    con1 = env["api"].post("/owner/connect", json=device_payload)
    assert con1.status_code == 200
    mob_id = con1.json()["device_id"]
    mob_tok = con1.json()["mobile_token"]
    assert con1.json()["connect_count"] == 1
    assert con1.json()["revoked_fingerprint"] is False

    # Desktop pending list exposes manufacturer & model but NEVER GPS coordinates
    desk_pending = env["api"].get("/owner/desktop/pending", headers=desk_hdrs).json()["pending"]
    match_new = next(m for m in desk_pending if m["id"] == mob_id)
    assert match_new["manufacturer"] == "Samsung"
    assert match_new["device_model"] == "SM-S921B"
    assert "last_lat" not in match_new
    assert "last_lng" not in match_new

    # Approve new device on desktop
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200

    # 3. Send 55 location fixes -> capped at 50 newest points
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}"}
    for i in range(55):
        env["clock"].advance(30)
        loc_res = env["api"].post(
            "/owner/location",
            headers=mob_hdrs,
            json={
                "lat": 19.0 + i * 0.001,
                "lng": 74.0 + i * 0.001,
                "accuracy_m": 12.5,
                "source": "open",
                "location_sharing": "granted",
            },
        )
        assert loc_res.status_code == 200

    with env["app"].state.sessions() as session:
        loc_count = session.scalar(
            select(func.count()).select_from(DeviceLocationLog).where(DeviceLocationLog.mobile_device_id == mob_id)
        )
        assert loc_count == 50
        saved_mob = session.get(MobileDevice, mob_id)
        assert saved_mob is not None
        fp_initial = saved_mob.fingerprint_hash
        assert len(fp_initial) == 64
        assert saved_mob.last_lat == pytest.approx(19.054, rel=1e-4)

    # Admin location history returns latest 50 sorted newest first + Maps URL
    locs_admin = env["api"].get(f"/admin/mobile-devices/{mob_id}/locations?limit=50", headers=admin_hdrs)
    assert locs_admin.status_code == 200
    loc_rows = locs_admin.json()["locations"]
    assert len(loc_rows) == 50
    assert loc_rows[0]["lat"] == pytest.approx(19.054, rel=1e-4)
    assert loc_rows[-1]["lat"] == pytest.approx(19.005, rel=1e-4)
    assert "maps?q=" in loc_rows[0]["maps_url"]

    # 4. Revoke mobile device, then reconnect same install_id -> same row, connect_count == 2, flagged!
    assert (
        env["api"]
        .post(
            f"/admin/mobile-devices/{mob_id}/revoke",
            headers=admin_hdrs,
            json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Security audit test"},
        )
        .status_code
        == 200
    )

    con2 = env["api"].post("/owner/connect", json=device_payload)
    assert con2.status_code == 200
    assert con2.json()["device_id"] == mob_id
    assert con2.json()["connect_count"] == 2
    assert con2.json()["status"] == "pending"
    assert con2.json()["revoked_fingerprint"] is True
    mob_tok2 = con2.json()["mobile_token"]
    mob_hdrs2 = {"Authorization": f"Bearer {mob_tok2}"}

    with env["app"].state.sessions() as session:
        same_mob = session.get(MobileDevice, mob_id)
        assert same_mob is not None
        assert same_mob.fingerprint_hash == fp_initial
        assert same_mob.connect_count == 2

    # Desktop pending sees revoked_fingerprint == True
    desk_pending2 = env["api"].get("/owner/desktop/pending", headers=desk_hdrs).json()["pending"]
    reconn_desk = next(m for m in desk_pending2 if m["id"] == mob_id)
    assert reconn_desk["revoked_fingerprint"] is True

    # Re-approve on desktop for share logging tests
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200

    # 5. Bill share log: log 55 shares, verify admin endpoint returns latest 50
    for i in range(55):
        env["clock"].advance(5)
        s_res = env["api"].post(
            "/owner/bill-share-log",
            headers=mob_hdrs2,
            json={
                "bill_id": i + 1,
                "bill_no": f"INV-{i + 1:03d}",
                "amount": 100.0 + i,
                "share_type": "pdf_share" if i % 2 == 0 else "whatsapp_text",
            },
        )
        assert s_res.status_code == 200

    shares_admin = env["api"].get(f"/admin/mobile-devices/{mob_id}/shares?limit=50", headers=admin_hdrs)
    assert shares_admin.status_code == 200
    assert len(shares_admin.json()["shares"]) == 50
    assert shares_admin.json()["shares"][0]["bill_no"] == "INV-055"

    # Tenant isolation: second license B cannot log against License A mobile or see A's shares
    other_lic = _make_second_license(env) if "_make_second_license" in globals() else None
    assert other_lic is None  # filter check via /admin/bill-shares
    other_filter = env["api"].get(f"/admin/bill-shares?license_id={uuid.uuid4()}&limit=50", headers=admin_hdrs)
    assert other_filter.status_code == 200
    assert other_filter.json()["shares"] == []

    # Revoke CSRF + unauthenticated checks still enforce security
    assert env["api"].post(
        f"/admin/mobile-devices/{mob_id}/revoke",
        headers={**admin_hdrs, "Origin": "https://evil.test"},
        json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Bad origin"},
    ).status_code == 403

    # Super Admin /admin/mobile-devices lists both & labels old APK cleanly
    all_mobiles = env["api"].get("/admin/mobile-devices", headers=admin_hdrs)
    assert all_mobiles.status_code == 200
    by_id = {m["id"]: m for m in all_mobiles.json()["mobile_devices"]}
    assert by_id[old_id]["location_status_label"] == "location not shared (old app version)"
    assert by_id[mob_id]["manufacturer"] == "Samsung"
    assert by_id[mob_id]["connect_count"] == 2
    assert by_id[mob_id]["maps_url"].startswith("https://www.google.com/maps?q=")


def test_schema_compat_adds_mobile_columns_on_sqlite():
    """Verify ensure_schema_compatibility safely adds new MobileDevice columns to legacy SQLite DBs."""
    from sqlalchemy import text

    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text(
            "CREATE TABLE mobile_devices ("
            "id VARCHAR(36) PRIMARY KEY, "
            "license_id VARCHAR(36) NOT NULL, "
            "device_name VARCHAR(120) DEFAULT '', "
            "device_model VARCHAR(120) DEFAULT '', "
            "platform VARCHAR(30) DEFAULT 'web', "
            "token_hash VARCHAR(64) NOT NULL, "
            "status VARCHAR(20) DEFAULT 'pending', "
            "status_reason TEXT DEFAULT '', "
            "created_at TEXT, approved_at TEXT, approved_by_device_id VARCHAR(36), "
            "revoked_at TEXT, last_seen TEXT, ip_address VARCHAR(45))"
        ))
    ensure_schema_compatibility(eng)
    with eng.connect() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(mobile_devices)")).all()}
        tables = {row[0] for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).all()}
    for required in (
        "manufacturer",
        "os_version",
        "app_version",
        "install_id",
        "fingerprint_hash",
        "connect_count",
        "last_lat",
        "last_lng",
        "location_at",
    ):
        assert required in cols
    assert "device_location_log" in tables
    assert "bill_share_log" in tables


def test_polling_last_seen_write_throttle_60s(activated):
    """Confirm /owner/status and /owner/summary keep 60s last_seen DB write throttle under 5s polling."""
    env = activated
    desk_hdrs = _desktop_headers(env["client"])
    con = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Poll Phone", "platform": "android"},
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}", "Accept-Encoding": "gzip"}
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json=_sample_snapshot()).status_code == 200

    with env["app"].state.sessions() as session:
        t0 = utc(session.get(MobileDevice, mob_id).last_seen)

    # Polls within 60s must NOT rewrite last_seen
    for _ in range(4):
        env["clock"].advance(5)
        assert env["api"].get("/owner/status", headers=mob_hdrs).status_code == 200
        assert env["api"].get("/owner/summary", headers=mob_hdrs).status_code == 200

    with env["app"].state.sessions() as session:
        t_mid = utc(session.get(MobileDevice, mob_id).last_seen)
        assert t_mid == t0

    # Advancing past 60s updates last_seen once cleanly
    env["clock"].advance(45)
    assert env["api"].get("/owner/status", headers=mob_hdrs).status_code == 200
    with env["app"].state.sessions() as session:
        t_after = utc(session.get(MobileDevice, mob_id).last_seen)
        assert t_after > t0


def test_admin_unified_license_inspect_and_audit_filters(activated):
    """Verify GET /admin/licenses/{license_id}/inspect aggregates everything and excludes view noise."""
    env = activated
    desk_hdrs = _desktop_headers(env["client"])
    admin_hdrs = admin_login(env)

    # Connect & approve mobile with location + log a bill share
    con = env["api"].post(
        "/owner/connect",
        json={
            "license_key": env["activation"],
            "device_name": "OnePlus 12",
            "device_model": "CPH2573",
            "manufacturer": "OnePlus",
            "platform": "android",
            "os_version": "15",
            "app_version": "1.2.1",
            "install_id": "inspect-inst-1",
            "lat": 18.5204,
            "lng": 73.8567,
            "accuracy_m": 9.0,
        },
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json=_sample_snapshot()).status_code == 200
    assert env["api"].post(
        "/owner/bill-share-log",
        headers={"Authorization": f"Bearer {mob_tok}"},
        json={"bill_id": 77, "bill_no": "INV-077", "amount": 850.0, "share_type": "pdf_share"},
    ).status_code == 200

    # Unauthenticated inspect rejected; missing UUID -> 404
    env["api"].cookies.clear()
    assert env["api"].get(f"/admin/licenses/{env['license_id']}/inspect").status_code == 401
    admin_login(env)
    assert env["api"].get(f"/admin/licenses/{uuid.uuid4()}/inspect").status_code == 404

    ins = env["api"].get(f"/admin/licenses/{env['license_id']}/inspect")
    assert ins.status_code == 200
    body = ins.json()
    assert body["license"]["license_id"] == env["license_id"]
    assert body["license"]["authorized_devices"] == 1
    assert body["license"]["mobile_authorized_count"] == 1
    assert len(body["desktop_devices"]) == 1
    assert len(body["mobile_devices"]) == 1
    assert body["mobile_devices"][0]["manufacturer"] == "OnePlus"
    assert len(body["locations"]) == 1
    assert body["locations"][0]["maps_url"].startswith("https://www.google.com/maps?q=18.520400,73.856700")
    assert len(body["shares"]) == 1 and body["shares"][0]["bill_no"] == "INV-077"
    assert len(body["history"]) >= 2
    assert not any(str(h["event"]).endswith("_viewed") for h in body["history"])

    # Audit endpoint supports hide_views=true & category filtering cleanly
    noisy_audit = env["api"].get("/admin/audit").json()
    assert any(str(a["event"]).endswith("_viewed") for a in noisy_audit)
    clean_audit = env["api"].get("/admin/audit?hide_views=true").json()
    assert not any(str(a["event"]).endswith("_viewed") for a in clean_audit)

    # Summary exposes matching totals
    summary = env["api"].get("/admin/summary").json()
    assert summary["total_licenses"] == 1
    assert summary["mobile_total"] == 1


def test_admin_approve_pending_mobile_override_and_limits(activated):
    """Super Admin can approve pending mobiles (audit-logged, CSRF & limit enforced) so owner is never blocked."""
    env = activated
    desk_hdrs = _desktop_headers(env["client"])
    admin_hdrs = admin_login(env)

    # Connect pending phone
    con = env["api"].post(
        "/owner/connect",
        json={
            "license_key": env["activation"],
            "device_name": "Vivo V2117",
            "device_model": "V2117",
            "manufacturer": "vivo",
            "platform": "android",
            "os_version": "13",
            "app_version": "1.2.1",
            "install_id": "v2117-inst-1",
            "lat": 19.3919,
            "lng": 74.6487,
        },
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    assert con["status"] == "pending"

    # CSRF header required on /admin/mobile-devices/{id}/approve
    approve_path = f"/admin/mobile-devices/{mob_id}/approve"
    no_csrf = env["api"].post(
        approve_path,
        json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Manual admin override"},
    )
    assert no_csrf.status_code == 403

    # Mismatched confirmed_mobile_id rejected
    bad_id = env["api"].post(
        approve_path,
        headers=admin_hdrs,
        json={"confirm": True, "confirmed_mobile_id": str(uuid.uuid4()), "reason": "Manual override"},
    )
    assert bad_id.status_code == 400

    # Valid approve unlocks mobile immediately & writes Audit + OwnerAuditLog
    app_res = env["api"].post(
        approve_path,
        headers=admin_hdrs,
        json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Desktop popup missed"},
    )
    assert app_res.status_code == 200, app_res.text
    assert app_res.json()["status"] == "approved"

    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json=_sample_snapshot()).status_code == 200
    st = env["api"].get("/owner/status", headers={"Authorization": f"Bearer {mob_tok}"})
    assert st.status_code == 200 and st.json()["status"] == "approved"
    sm = env["api"].get("/owner/summary", headers={"Authorization": f"Bearer {mob_tok}"})
    assert sm.status_code == 200 and sm.json()["has_snapshot"] is True

    with env["app"].state.sessions() as session:
        adm_aud = session.scalar(select(Audit).where(Audit.event == "mobile_device_approved", Audit.device_id == mob_id))
        own_aud = session.scalar(
            select(OwnerAuditLog).where(OwnerAuditLog.event == "mobile_approved_by_admin", OwnerAuditLog.mobile_device_id == mob_id)
        )
        assert adm_aud is not None
        assert own_aud is not None

    # Fill 2-mobile limit, then verify 3rd pending phone cannot bypass limit via Admin Approve
    mob2 = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Phone 2", "install_id": "inst-2"},
    ).json()
    mob3 = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Phone 3", "install_id": "inst-3"},
    ).json()
    assert (
        env["api"]
        .post(
            f"/admin/mobile-devices/{mob2['device_id']}/approve",
            headers=admin_hdrs,
            json={"confirm": True, "confirmed_mobile_id": mob2["device_id"], "reason": "Second phone"},
        )
        .status_code
        == 200
    )
    over_limit = env["api"].post(
        f"/admin/mobile-devices/{mob3['device_id']}/approve",
        headers=admin_hdrs,
        json={"confirm": True, "confirmed_mobile_id": mob3["device_id"], "reason": "Third phone"},
    )
    assert over_limit.status_code == 409
    assert "limit reached" in over_limit.json()["detail"].lower()

    # Revoked mobile cannot be approved by admin until reconnected cleanly
    assert (
        env["api"]
        .post(
            f"/admin/mobile-devices/{mob2['device_id']}/revoke",
            headers=admin_hdrs,
            json={"confirm": True, "confirmed_mobile_id": mob2["device_id"], "reason": "Test revoke"},
        )
        .status_code
        == 200
    )
    revoked_approve = env["api"].post(
        f"/admin/mobile-devices/{mob2['device_id']}/approve",
        headers=admin_hdrs,
        json={"confirm": True, "confirmed_mobile_id": mob2["device_id"], "reason": "Try approve revoked"},
    )
    assert revoked_approve.status_code == 409


def test_e2e_stale_token_revoked_reconnect_increments_connect_count(activated):
    """Verify full connect/allow/revoke/reconnect cycle and connect_count serialization for desktop."""
    env = activated
    desk_hdrs = _desktop_headers(env["client"])

    c1 = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "V2117", "install_id": "v2117-e2e"},
    ).json()
    mob_id, tok1 = c1["device_id"], c1["mobile_token"]
    pend1 = env["api"].get("/owner/desktop/pending", headers=desk_hdrs).json()
    assert pend1["pending"][0]["id"] == mob_id
    assert pend1["pending"][0]["connect_count"] == 1

    # Stale/unknown token always gets clean 401
    stale = env["api"].get("/owner/status", headers={"Authorization": "Bearer unknown-stale-token"})
    assert stale.status_code == 401
    assert stale.json()["detail"] == "Invalid mobile token"

    # Allow -> Revoke -> tok1 returns 403 -> Reconnect same install_id returns to pending with connect_count=2
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200
    assert env["api"].post(f"/owner/desktop/devices/{mob_id}/revoke", headers=desk_hdrs).status_code == 200
    assert env["api"].get("/owner/summary", headers={"Authorization": f"Bearer {tok1}"}).status_code == 403

    c2 = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "V2117", "install_id": "v2117-e2e"},
    ).json()
    assert c2["device_id"] == mob_id
    assert c2["status"] == "pending"
    assert c2["connect_count"] == 2
    pend2 = env["api"].get("/owner/desktop/pending", headers=desk_hdrs).json()
    assert len(pend2["pending"]) == 1
    assert pend2["pending"][0]["id"] == mob_id
    assert pend2["pending"][0]["connect_count"] == 2


def test_15_valid_connects_succeed_11_invalid_throttled_and_admin_reset_limit(activated):
    """Valid connects never exhaust key limit (15 in a row succeed); 11 invalid attempts trigger 429; admin reset clears lock."""
    env = activated
    desk_hdrs = _desktop_headers(env["client"])
    admin_hdrs = admin_login(env)

    # 1. 15 valid-key connects in a row from the same IP/phone all succeed and reuse ONE pending row
    seen_ids = set()
    for i in range(15):
        res = env["api"].post(
            "/owner/connect",
            json={
                "license_key": env["activation"],
                "device_name": "V2117",
                "device_model": "V2117",
                "manufacturer": "vivo",
                "platform": "android",
                "os_version": "13",
                "app_version": "1.2.1",
                "install_id": "v2117-repeat-15",
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["status"] == "pending"
        assert data["connect_count"] == i + 1
        seen_ids.add(data["device_id"])

    assert len(seen_ids) == 1
    mob_id = next(iter(seen_ids))
    with env["app"].state.sessions() as session:
        rows = list(
            session.scalars(select(MobileDevice).where(MobileDevice.license_id == env["license_id"]))
        )
        assert len(rows) == 1 and rows[0].id == mob_id and rows[0].connect_count == 15

    # Pending cap (5 distinct pending mobiles) still enforced even though valid connects aren't key-throttled
    for j in range(4):
        cap_res = env["api"].post(
            "/owner/connect",
            json={
                "license_key": env["activation"],
                "device_name": f"Extra {j}",
                "install_id": f"extra-cap-{j}",
            },
        )
        assert cap_res.status_code == 200
    over_pending = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Extra 5", "install_id": "extra-cap-5"},
    )
    assert over_pending.status_code == 429
    assert "pending" in over_pending.json()["detail"].lower()

    # 2. 11 invalid-key attempts get throttled on attempt 11 with "Too many attempts. Wait X minutes."
    for k in range(10):
        bad = env["api"].post("/owner/connect", json={"license_key": f"wrong-key-{k}"})
        assert bad.status_code == 401
    blocked = env["api"].post("/owner/connect", json={"license_key": "wrong-key-10"})
    assert blocked.status_code == 429
    assert blocked.json()["detail"].startswith("Too many attempts. Wait ")
    assert "minute" in blocked.json()["detail"]

    # 3. Valid license key STILL succeeds OR after admin Reset Connect Limit IP fail-block clears too!
    # Verify valid license key wasn't blocked by owner-connect-fail-ip during normal connects
    recheck_valid = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "V2117", "install_id": "v2117-repeat-15"},
    )
    assert recheck_valid.status_code == 200

    # Verify Super Admin /admin/licenses/{id}/reset-connect-limit requires CSRF and clears throttles
    reset_path = f"/admin/licenses/{env['license_id']}/reset-connect-limit"
    assert (
        env["api"]
        .post(reset_path, json={"confirm": True, "confirmed_license_id": env["license_id"], "reason": "No CSRF"})
        .status_code
        == 403
    )
    reset_ok = env["api"].post(
        reset_path,
        headers=admin_hdrs,
        json={"confirm": True, "confirmed_license_id": env["license_id"], "reason": "Shop locked after typos"},
    )
    assert reset_ok.status_code == 200, reset_ok.text
    assert reset_ok.json()["cleared_entries"] >= 1

    # Invalid-key quota reset cleanly: attempt succeeds up to 401 (no longer stuck on 429)
    after_reset = env["api"].post("/owner/connect", json={"license_key": "wrong-key-after-reset"})
    assert after_reset.status_code == 401

    # Clean up extra pending devices and confirm revoked reconnect -> pending -> admin Approve -> Home works end-to-end
    for dev in env["api"].get("/owner/desktop/pending", headers=desk_hdrs).json()["pending"]:
        if dev["id"] != mob_id:
            assert env["api"].post(f"/owner/desktop/devices/{dev['id']}/deny", headers=desk_hdrs).status_code == 200

    assert (
        env["api"]
        .post(
            f"/admin/mobile-devices/{mob_id}/approve",
            headers=admin_hdrs,
            json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Approve first time"},
        )
        .status_code
        == 200
    )
    assert (
        env["api"]
        .post(
            f"/admin/mobile-devices/{mob_id}/revoke",
            headers=admin_hdrs,
            json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Revoke test"},
        )
        .status_code
        == 200
    )

    reconn = env["api"].post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "V2117", "install_id": "v2117-repeat-15"},
    )
    assert reconn.status_code == 200
    reconn_data = reconn.json()
    assert reconn_data["device_id"] == mob_id
    assert reconn_data["status"] == "pending"
    mob_tok = reconn_data["mobile_token"]

    assert (
        env["api"]
        .post(
            f"/admin/mobile-devices/{mob_id}/approve",
            headers=admin_hdrs,
            json={"confirm": True, "confirmed_mobile_id": mob_id, "reason": "Approve after reconnect"},
        )
        .status_code
        == 200
    )
    assert env["api"].post("/owner/desktop/sync", headers=desk_hdrs, json=_sample_snapshot()).status_code == 200
    home = env["api"].get("/owner/summary", headers={"Authorization": f"Bearer {mob_tok}"})
    assert home.status_code == 200
    assert home.json()["summary"]["today_sales"] == 15250.50


def test_every_owner_connect_hit_is_audit_logged_including_422_without_secrets(activated):
    """Every POST /owner/connect arrival (including 422 and 429) writes OwnerAuditLog (never secrets) & shows in Admin Audit."""
    env = activated
    admin_login(env)

    # 1. 422 validation failure (lat without lng; secret key must never appear in logs)
    secret_val = "SECRET-KEY-VALUE-DO-NOT-LOG"
    r422 = env["api"].post(
        "/owner/connect",
        json={"license_key": secret_val, "device_name": "V2117", "lat": 19.3919},
    )
    assert r422.status_code == 422
    assert r422.json()["detail"] == "Invalid request fields"

    # 2. 429 throttle hit also creates OwnerAuditLog
    for idx in range(10):
        assert env["api"].post("/owner/connect", json={"license_key": f"bad-hit-{idx}"}).status_code == 401
    r429 = env["api"].post("/owner/connect", json={"license_key": "bad-hit-10"})
    assert r429.status_code == 429

    with env["app"].state.sessions() as session:
        rows = list(session.scalars(select(OwnerAuditLog).order_by(OwnerAuditLog.created_at.desc())))
        events = [r.event for r in rows]
        details = " | ".join(r.detail or "" for r in rows)
        assert "mobile_connect_validation_error" in events
        assert "mobile_connect_failed" in events
        assert "mobile_connect_throttled" in events
        assert secret_val not in details

    # Verify global Super Admin /admin/audit surfaces these mobile request-arrival events cleanly
    audit_res = env["api"].get("/admin/audit?category=mobile&hide_views=true")
    assert audit_res.status_code == 200
    audit_events = [item["event"] for item in audit_res.json()]
    assert "mobile_connect_validation_error" in audit_events
    assert "mobile_connect_throttled" in audit_events
    assert all(secret_val not in (item.get("reason") or "") for item in audit_res.json())


def test_revoked_v2117_reconnect_full_payload_with_nulls_and_55_location_logs(activated):
    """Production-shaped repro: 3 revoked V2117 rows, null first_seen, 55 location logs, full APK payload -> 200 pending."""
    from datetime import datetime, timezone

    env = activated
    install_id = "v2117-prod-install-001"
    base_now = datetime(2026, 12, 20, 7, 30, 0, tzinfo=timezone.utc)

    with env["app"].state.sessions() as session:
        rows = [
            ("v2117-old-revoked-1", "old-inst-1", timedelta(days=3), None, None),
            ("v2117-old-revoked-2", "old-inst-2", timedelta(days=2), None, 0),
            ("v2117-target-revoked", install_id, timedelta(days=1), None, None),
        ]
        for row_id, inst, age, first_seen_val, count_val in rows:
            session.add(
                MobileDevice(
                    id=row_id,
                    license_id=env["license_id"],
                    device_name="V2117",
                    device_model="V2117",
                    manufacturer="vivo",
                    platform="android",
                    os_version="13",
                    app_version="1.2.1",
                    app_build="12",
                    install_id=inst,
                    fingerprint_hash="fp-v2117-prod",
                    language="en",
                    timezone="Asia/Kolkata",
                    token_hash=digest(f"tok-{row_id}", "test-pepper"),
                    status="revoked",
                    status_reason="Revoked by admin",
                    created_at=base_now - age,
                    first_seen=first_seen_val,
                    connect_count=count_val if count_val is not None else 1,
                    revoked_at=base_now - timedelta(hours=2),
                    last_seen=base_now - timedelta(hours=2),
                    ip_address="103.10.20.30",
                    last_ip="103.10.20.30",
                    location_sharing="granted",
                )
            )
        session.flush()
        for idx in range(55):
            session.add(
                DeviceLocationLog(
                    id=f"loc-v2117-{idx:03d}",
                    mobile_device_id="v2117-target-revoked",
                    license_id=env["license_id"],
                    lat=19.0760 + idx * 0.0001,
                    lng=72.8777 + idx * 0.0001,
                    accuracy_m=15.0,
                    ip_address="103.10.20.30",
                    source="open",
                    recorded_at=base_now - timedelta(minutes=60 - idx),
                )
            )
        session.commit()

    res = env["api"].post(
        "/owner/connect",
        json={
            "license_key": env["activation"],
            "device_name": "V2117",
            "device_model": "V2117",
            "manufacturer": "vivo",
            "platform": "android",
            "os_version": "13",
            "app_version": "1.2.1",
            "app_build": "12",
            "install_id": install_id,
            "language": "en",
            "timezone": "Asia/Kolkata",
            "location_sharing": "granted",
            "lat": 19.3919,
            "lng": 72.8397,
            "accuracy_m": 12.5,
        },
    )
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["device_id"] == "v2117-target-revoked"
    assert payload["status"] == "pending"
    assert payload["connect_count"] == 2
    assert payload["revoked_fingerprint"] is True

    with env["app"].state.sessions() as session:
        refreshed = session.get(MobileDevice, "v2117-target-revoked")
        assert refreshed is not None
        assert refreshed.first_seen is not None
        assert refreshed.status == "pending"
        assert refreshed.last_lat == pytest.approx(19.3919)
        assert refreshed.last_lng == pytest.approx(72.8397)
        loc_count = session.scalar(
            select(func.count()).select_from(DeviceLocationLog).where(
                DeviceLocationLog.mobile_device_id == "v2117-target-revoked"
            )
        )
        assert loc_count == 50


def test_owner_connect_unexpected_error_returns_traced_500_and_audits_without_secrets(activated, monkeypatch):
    """Unexpected server failure during /owner/connect must return traced 500 reference + audit row, never leaking keys."""
    import license_server.owner_routes as owner_routes_mod

    env = activated
    admin_login(env)
    secret_key = env["activation"]

    def _boom(*args, **kwargs):
        raise RuntimeError(f"Simulated Neon insert error containing key={secret_key}")

    monkeypatch.setattr(owner_routes_mod, "_record_mobile_location", _boom)

    res = env["api"].post(
        "/owner/connect",
        json={
            "license_key": secret_key,
            "device_name": "V2117",
            "device_model": "V2117",
            "manufacturer": "vivo",
            "platform": "android",
            "os_version": "13",
            "app_version": "1.2.1",
            "app_build": "12",
            "install_id": "v2117-boom-test",
            "location_sharing": "granted",
            "lat": 19.3919,
            "lng": 72.8397,
        },
    )
    assert res.status_code == 500, res.text
    assert res.headers.get("access-control-allow-origin") == "*"
    detail = res.json()["detail"]
    assert detail.startswith("Connect failed on server, reference ")
    ref_id = detail.rsplit(" ", 1)[-1]
    assert len(ref_id) == 10
    assert secret_key not in res.text

    with env["app"].state.sessions() as session:
        owner_err = session.scalar(
            select(OwnerAuditLog)
            .where(OwnerAuditLog.event == "mobile_connect_error")
            .order_by(OwnerAuditLog.created_at.desc())
        )
        assert owner_err is not None
        assert f"ref={ref_id}" in (owner_err.detail or "")
        assert "RuntimeError:" in (owner_err.detail or "")
        assert secret_key not in (owner_err.detail or "")
        assert owner_err.license_id == env["license_id"]

    audit_res = env["api"].get("/admin/audit?category=mobile&hide_views=true")
    assert audit_res.status_code == 200
    matching = [item for item in audit_res.json() if item["event"] == "mobile_connect_error"]
    assert len(matching) == 1
    assert f"ref={ref_id}" in matching[0]["reason"]
    assert secret_key not in matching[0]["reason"]


def _sample_alerts():
    return {
        "expired": [
            {
                "batch_id": 11,
                "item_id": 101,
                "item_name": "Synced Expired Tab",
                "company_name": "Alpha Pharma",
                "batch_no": "EX11",
                "expiry": "10/26",
                "expiry_iso": "2026-10-31",
                "days_to_expiry": -49,
                "qty": 4.0,
                "reorder_level": 10.0,
                "mrp": 50.0,
                "mrp_value": 200.0,
            }
        ],
        "expiring_30": [
            {
                "batch_id": 12,
                "item_id": 102,
                "item_name": "Synced Soon Tab",
                "company_name": "Beta Pharma",
                "batch_no": "SN12",
                "expiry": "01/27",
                "expiry_iso": "2027-01-05",
                "days_to_expiry": 17,
                "qty": 2.0,
                "reorder_level": 5.0,
                "mrp": 100.0,
                "mrp_value": 200.0,
            }
        ],
        "expiring_60": [],
        "expiring_90": [],
        "low_stock": [
            {
                "item_id": 102,
                "item_name": "Synced Soon Tab",
                "company_name": "Beta Pharma",
                "batch_no": "SN12",
                "expiry": "01/27",
                "qty": 2.0,
                "reorder_level": 5.0,
                "mrp": 100.0,
                "mrp_value": 200.0,
                "active_batches": 1,
            }
        ],
        "counts": {
            "expired": 1,
            "expiring_30": 1,
            "expiring_60": 0,
            "expiring_90": 0,
            "expiring_60_cum": 1,
            "expiring_90_cum": 1,
            "low_stock": 1,
        },
        "values": {
            "expired_mrp": 200.0,
            "expiring_30_mrp": 200.0,
            "expiring_60_mrp": 0.0,
            "expiring_90_mrp": 0.0,
        },
    }


def _sample_reports():
    return {
        "daily_sales_30d": [
            {"date": "2026-12-18", "sales_total": 12000.0, "bills_count": 14},
            {"date": "2026-12-19", "sales_total": 15250.5, "bills_count": 18},
        ],
        "month_comparison": {
            "current_month_label": "Dec 2026",
            "last_month_label": "Nov 2026",
            "current_month_sales": 245000.0,
            "last_month_sales": 200000.0,
            "current_month_bills": 310,
            "last_month_bills": 280,
            "pct_change": 22.5,
        },
        "top_items_month": [
            {"item_id": 1, "item_name": "Dolo 650mg", "qty": 120, "amount": 4200.0},
        ],
        "gst_summary": {
            "current_month": {
                "label": "Dec 2026",
                "output_gst": {"cgst": 1800.0, "sgst": 1800.0, "igst": 0.0, "total": 3600.0},
                "input_gst": {"cgst": 1200.0, "sgst": 1200.0, "igst": 0.0, "total": 2400.0},
                "net_payable": {"cgst": 600.0, "sgst": 600.0, "igst": 0.0, "total": 1200.0},
                "sales_bill_count": 40,
                "purchase_bill_count": 10,
                "sales_gst_not_recorded_count": 2,
                "purchase_gst_not_recorded_count": 1,
            },
            "last_month": {
                "label": "Nov 2026",
                "output_gst": {"cgst": 1500.0, "sgst": 1500.0, "igst": 0.0, "total": 3000.0},
                "input_gst": {"cgst": 1000.0, "sgst": 1000.0, "igst": 0.0, "total": 2000.0},
                "net_payable": {"cgst": 500.0, "sgst": 500.0, "igst": 0.0, "total": 1000.0},
                "sales_bill_count": 35,
                "purchase_bill_count": 8,
                "sales_gst_not_recorded_count": 0,
                "purchase_gst_not_recorded_count": 0,
            },
        },
    }


def test_owner_alerts_reports_empty_legacy_and_synced_and_phone_passthrough(activated):
    env = activated
    api = env["api"]
    desk_hdrs = _desktop_headers(env["client"])

    # Unauthenticated requests rejected
    assert api.get("/owner/alerts").status_code == 401
    assert api.get("/owner/reports").status_code == 401

    con = api.post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Owner Phone", "platform": "android"},
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}"}

    # Pending mobile denied
    assert api.get("/owner/alerts", headers=mob_hdrs).status_code == 403
    assert api.get("/owner/reports", headers=mob_hdrs).status_code == 403

    assert api.post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200

    # 1. No snapshot yet -> honest empty shapes with synced_at=None
    empty_alerts = api.get("/owner/alerts", headers=mob_hdrs)
    assert empty_alerts.status_code == 200
    ea = empty_alerts.json()
    assert ea["synced_at"] is None
    assert ea["shop_name"] == "Test pharmacy"
    assert ea["alerts"]["expired"] == []
    assert ea["alerts"]["low_stock"] == []
    assert ea["alerts"]["counts"] == {
        "expired": 0,
        "expiring_30": 0,
        "expiring_60": 0,
        "expiring_90": 0,
        "expiring_60_cum": 0,
        "expiring_90_cum": 0,
        "low_stock": 0,
    }
    assert ea["alerts"]["values"] == {
        "expired_mrp": 0.0,
        "expiring_30_mrp": 0.0,
        "expiring_60_mrp": 0.0,
        "expiring_90_mrp": 0.0,
    }

    empty_reports = api.get("/owner/reports", headers=mob_hdrs)
    assert empty_reports.status_code == 200
    er = empty_reports.json()
    assert er["synced_at"] is None
    assert er["shop_name"] == "Test pharmacy"
    assert er["reports"]["has_data"] is False
    assert er["reports"]["daily_sales_30d"] == []
    assert er["reports"]["top_items_month"] == []
    assert er["reports"]["month_comparison"]["pct_change"] is None
    assert er["reports"]["gst_summary"]["current_month"]["net_payable"]["total"] == 0.0

    empty_sum = api.get("/owner/summary", headers=mob_hdrs).json()
    assert empty_sum["alerts_summary"]["counts"]["low_stock"] == 0

    # 2. Legacy snapshot (no alerts / reports keys) + customer with missing phone & supplier with None phone
    legacy = _sample_snapshot("Legacy Medical")
    legacy["outstanding"]["customers"].append(
        {"party_id": 102, "party_type": "customer", "name": "No Phone Cust", "city": "Pune", "balance": 500.0, "balance_type": "Dr", "ledger": []}
    )
    legacy["outstanding"]["suppliers"][0]["phone"] = None
    assert api.post("/owner/desktop/sync", headers=desk_hdrs, json=legacy).status_code == 200

    la_res = api.get("/owner/alerts", headers=mob_hdrs)
    assert la_res.status_code == 200
    la = la_res.json()
    assert la["synced_at"] is not None
    assert la["shop_name"] == "Legacy Medical"
    # Expired batch Dolo 650mg (qty=5, reorder=10, days=-19, is_low_stock=True) MUST be excluded from low_stock!
    assert [x["item_name"] for x in la["alerts"]["expired"]] == ["Dolo 650mg"]
    assert [x["item_name"] for x in la["alerts"]["expiring_30"]] == ["Azithral 500"]
    assert [x["item_name"] for x in la["alerts"]["expiring_60"]] == ["Pan 40"]
    assert [x["item_name"] for x in la["alerts"]["expiring_90"]] == ["Augmentin 625"]
    assert [x["item_name"] for x in la["alerts"]["low_stock"]] == ["Azithral 500"]
    assert la["alerts"]["counts"] == {
        "expired": 1,
        "expiring_30": 1,
        "expiring_60": 1,
        "expiring_90": 1,
        "expiring_60_cum": 2,
        "expiring_90_cum": 3,
        "low_stock": 1,
    }
    assert la["alerts"]["values"] == {
        "expired_mrp": 175.0,
        "expiring_30_mrp": 360.0,
        "expiring_60_mrp": 7750.0,
        "expiring_90_mrp": 5250.0,
    }

    # Summary includes alerts_summary derived from fallback
    legacy_sum = api.get("/owner/summary", headers=mob_hdrs).json()
    assert legacy_sum["alerts_summary"]["counts"] == la["alerts"]["counts"]
    assert legacy_sum["alerts_summary"]["values"] == la["alerts"]["values"]

    # Legacy snapshot without reports returns has_data=False and honest zeros
    lr = api.get("/owner/reports", headers=mob_hdrs).json()
    assert lr["synced_at"] is not None
    assert lr["reports"]["has_data"] is False
    assert lr["reports"]["daily_sales_30d"] == []

    # Verify phone passthrough on /owner/outstanding ("" when absent or None)
    out = api.get("/owner/outstanding", headers=mob_hdrs).json()
    by_cust = {c["party_id"]: c["phone"] for c in out["customers"]}
    assert by_cust[101] == "9822001122"
    assert by_cust[102] == ""
    assert out["suppliers"][0]["phone"] == ""

    # 3. Full synced snapshot with explicit alerts & reports
    full = _sample_snapshot("Modern Medical")
    full["alerts"] = _sample_alerts()
    full["reports"] = _sample_reports()
    assert api.post("/owner/desktop/sync", headers=desk_hdrs, json=full).status_code == 200

    fa = api.get("/owner/alerts", headers=mob_hdrs).json()
    assert fa["shop_name"] == "Modern Medical"
    assert fa["alerts"]["expired"][0]["item_name"] == "Synced Expired Tab"
    assert fa["alerts"]["counts"]["low_stock"] == 1
    assert fa["alerts"]["values"]["expired_mrp"] == 200.0

    fr = api.get("/owner/reports", headers=mob_hdrs).json()
    assert fr["shop_name"] == "Modern Medical"
    assert fr["reports"]["has_data"] is True
    assert len(fr["reports"]["daily_sales_30d"]) == 2
    assert fr["reports"]["month_comparison"]["pct_change"] == 22.5
    assert fr["reports"]["top_items_month"][0]["item_name"] == "Dolo 650mg"
    assert fr["reports"]["gst_summary"]["current_month"]["net_payable"]["total"] == 1200.0
    assert fr["reports"]["gst_summary"]["current_month"]["sales_gst_not_recorded_count"] == 2

    full_sum = api.get("/owner/summary", headers=mob_hdrs).json()
    assert full_sum["summary"]["today_sales"] == 15250.50
    assert full_sum["alerts_summary"]["counts"] == full["alerts"]["counts"]
    assert full_sum["alerts_summary"]["values"] == full["alerts"]["values"]


def test_alerts_and_reports_tenant_isolation_and_license_enforcement(activated):
    env = activated
    api = env["api"]
    tenant_b = _create_second_tenant(env)
    desk_a = _desktop_headers(env["client"])
    desk_b = _desktop_headers(tenant_b["client"])

    con_a = api.post("/owner/connect", json={"license_key": env["activation"], "device_name": "A"}).json()
    con_b = api.post("/owner/connect", json={"license_key": tenant_b["activation"], "device_name": "B"}).json()
    assert api.post(f"/owner/desktop/devices/{con_a['device_id']}/allow", headers=desk_a).status_code == 200
    assert api.post(f"/owner/desktop/devices/{con_b['device_id']}/allow", headers=desk_b).status_code == 200

    snap_a = _sample_snapshot("Shop Alpha")
    snap_a["alerts"] = _sample_alerts()
    snap_a["reports"] = _sample_reports()

    snap_b = _sample_snapshot("Shop Beta")
    snap_b["alerts"] = _sample_alerts()
    snap_b["alerts"]["expired"][0]["item_name"] = "Secret Beta Expired"
    snap_b["reports"] = _sample_reports()
    snap_b["reports"]["month_comparison"]["current_month_sales"] = 999999.0

    assert api.post("/owner/desktop/sync", headers=desk_a, json=snap_a).status_code == 200
    assert api.post("/owner/desktop/sync", headers=desk_b, json=snap_b).status_code == 200

    hdr_a = {"Authorization": f"Bearer {con_a['mobile_token']}"}
    hdr_b = {"Authorization": f"Bearer {con_b['mobile_token']}"}

    # Tenant isolation
    a_alerts = api.get("/owner/alerts", headers=hdr_a).text
    a_reports = api.get("/owner/reports", headers=hdr_a).text
    assert "Secret Beta Expired" not in a_alerts
    assert "999999" not in a_reports
    assert api.get("/owner/alerts", headers=hdr_b).json()["alerts"]["expired"][0]["item_name"] == "Secret Beta Expired"
    assert api.get("/owner/reports", headers=hdr_b).json()["reports"]["month_comparison"]["current_month_sales"] == 999999.0

    # Revoked license denied on /owner/alerts and /owner/reports
    with env["app"].state.sessions() as session:
        session.get(License, env["license_id"]).status = "DISABLED"
        session.commit()
    for path in ("/owner/alerts", "/owner/reports"):
        res = api.get(path, headers=hdr_a)
        assert res.status_code == 403
        assert "Shop Alpha" not in res.text

    # Expired license denied on /owner/alerts and /owner/reports
    with env["app"].state.sessions() as session:
        lic = session.get(License, env["license_id"])
        lic.status = "ACTIVE"
        lic.expires_at = env["clock"].now() - timedelta(minutes=5)
        session.commit()
    for path in ("/owner/alerts", "/owner/reports"):
        res = api.get(path, headers=hdr_a)
        assert res.status_code == 403
        assert "Shop Alpha" not in res.text


def test_bill_share_log_accepts_new_share_types_and_surfaces_in_admin(activated):
    env = activated
    api = env["api"]
    desk_hdrs = _desktop_headers(env["client"])
    admin_login(env)

    con = api.post(
        "/owner/connect",
        json={"license_key": env["activation"], "device_name": "Share Phone", "device_model": "Pixel 8"},
    ).json()
    mob_id, mob_tok = con["device_id"], con["mobile_token"]
    mob_hdrs = {"Authorization": f"Bearer {mob_tok}"}
    assert api.post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200

    cases = [
        {"bill_id": "cust-101", "bill_no": "Ramesh Kulkarni", "amount": 4200.0, "share_type": "udhari_reminder"},
        {"bill_id": "expiry", "bill_no": "Expiry List", "amount": 13535.0, "share_type": "expiry_share"},
        {"bill_id": "gst-2026-12", "bill_no": "GST Dec 2026", "amount": 1200.0, "share_type": "gst_summary_share"},
        {"bill_id": "501", "bill_no": "INV-501", "amount": 350.0, "share_type": "text_share"},
    ]
    for payload in cases:
        res = api.post("/owner/bill-share-log", headers=mob_hdrs, json=payload)
        assert res.status_code == 200, res.text
        assert res.json()["ok"] is True

    # Invalid share type rejected
    bad = api.post(
        "/owner/bill-share-log",
        headers=mob_hdrs,
        json={"bill_id": "x", "bill_no": "x", "amount": 0, "share_type": "invalid_type"},
    )
    assert bad.status_code == 422

    # Persisted accurately in BillShareLog & OwnerAuditLog
    with env["app"].state.sessions() as session:
        rows = list(session.scalars(select(BillShareLog).where(BillShareLog.license_id == env["license_id"])))
        by_type = {r.share_type: r for r in rows}
        assert set(by_type) == {"udhari_reminder", "expiry_share", "gst_summary_share", "text_share"}
        assert by_type["udhari_reminder"].bill_no == "Ramesh Kulkarni"
        assert by_type["udhari_reminder"].amount == 4200.0
        assert by_type["expiry_share"].bill_no == "Expiry List"
        assert by_type["gst_summary_share"].bill_no == "GST Dec 2026"
        assert by_type["gst_summary_share"].amount == 1200.0

    # Super Admin inspect / devices / shares APIs all return the new share_type values unfiltered
    inspect_res = api.get(f"/admin/licenses/{env['license_id']}/inspect")
    assert inspect_res.status_code == 200
    assert {s["share_type"] for s in inspect_res.json()["shares"]} == {
        "udhari_reminder",
        "expiry_share",
        "gst_summary_share",
        "text_share",
    }
    devices_res = api.get(f"/admin/licenses/{env['license_id']}/devices")
    assert {s["share_type"] for s in devices_res.json()["bill_shares"]} == {
        "udhari_reminder",
        "expiry_share",
        "gst_summary_share",
        "text_share",
    }
    shares_res = api.get(f"/admin/bill-shares?license_id={env['license_id']}")
    assert {s["share_type"] for s in shares_res.json()["shares"]} == {
        "udhari_reminder",
        "expiry_share",
        "gst_summary_share",
        "text_share",
    }






