"""Tests for read-only owner snapshot builder, MobileSyncClient, and desktop Qt UI."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
import pytest
from PySide6.QtWidgets import QApplication

from database.account_roles import ensure_system_ledgers
from database.bank_book_dao import BankBookDAO
from database.cash_book_dao import CashBookDAO
from database.company_dao import CompanyDAO
from database.connection import init_database
from database.customer_dao import CustomerDAO
from database.customer_receipt_dao import CustomerReceiptDAO
from database.financial_year import create_financial_year
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.owner_sync_dao import build_owner_snapshot
from database.party_wise_report_dao import PartyWiseReportDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.supplier_payment_dao import SupplierPaymentDAO
from database.unit_dao import UnitDAO
from licensing.client import LicenseClient
from licensing.gate import OperationGate, install_gate
from licensing.mobile_sync import MobileSyncClient
from licensing.protocol import sign_license
from licensing.qt import LicenseController, MobileApprovalDialog
from screens.user_management import LicenseValidityPanel
from tests.licensing.conftest import MemoryStore


class MockOwnerDesktopTransport(httpx.BaseTransport):
    """In-memory transport recording desktop sync/approval requests."""

    def __init__(self):
        self.requests: list[dict] = []
        self.failure: str | None = None
        self.status_override: int | None = None
        self.pending_devices: list[dict] = [
            {
                "id": "mob-pending-1",
                "device_id": "mob-pending-1",
                "device_name": "Owner Pixel 8",
                "device_model": "Pixel 8",
                "platform": "android",
                "status": "pending",
                "created_at": "2026-12-19T10:00:00+00:00",
                "last_seen": "2026-12-19T10:00:00+00:00",
                "ip_address": "127.0.0.1",
            }
        ]
        self.approved_devices: list[dict] = [
            {
                "id": "mob-approved-1",
                "device_id": "mob-approved-1",
                "device_name": "Owner iPhone",
                "device_model": "iPhone 15",
                "platform": "ios",
                "status": "approved",
                "created_at": "2026-12-18T09:00:00+00:00",
                "approved_at": "2026-12-18T09:05:00+00:00",
                "last_seen": "2026-12-19T09:30:00+00:00",
            }
        ]

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        import gzip as _gzip

        body = None
        if request.content:
            raw_content = request.content
            if "gzip" in (request.headers.get("content-encoding") or "").lower():
                raw_content = _gzip.decompress(raw_content)
            try:
                body = json.loads(raw_content.decode("utf-8"))
            except Exception:
                body = raw_content.decode("utf-8", errors="replace")

        self.requests.append(
            {
                "method": request.method,
                "path": request.url.path,
                "headers": dict(request.headers),
                "body": body,
            }
        )

        if self.failure == "timeout":
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if self.failure == "connect":
            raise httpx.ConnectError("simulated offline", request=request)
        if self.status_override is not None:
            return httpx.Response(
                self.status_override,
                json={"detail": "Forced error"},
                request=request,
            )

        path = request.url.path
        if request.method == "POST" and path == "/owner/desktop/sync":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "license_id": "test-license-uuid-5678",
                    "synced_at": "2026-12-19T11:45:00+00:00",
                },
                request=request,
            )
        if request.method == "GET" and path == "/owner/desktop/pending":
            return httpx.Response(
                200,
                json={
                    "license_id": "test-license-uuid-5678",
                    "mobile_limit": 2,
                    "approved_count": len(self.approved_devices),
                    "pending": list(self.pending_devices),
                    "approved": list(self.approved_devices),
                },
                request=request,
            )
        if request.method == "POST" and path.startswith("/owner/desktop/devices/"):
            parts = path.split("/")
            mobile_id = parts[-2]
            action = parts[-1]
            if action == "allow":
                for i, d in enumerate(self.pending_devices):
                    if d["id"] == mobile_id:
                        moved = dict(d)
                        moved["status"] = "approved"
                        self.pending_devices.pop(i)
                        self.approved_devices.append(moved)
                        break
                return httpx.Response(
                    200,
                    json={"ok": True, "device_id": mobile_id, "status": "approved"},
                    request=request,
                )
            if action in ("deny", "revoke"):
                self.pending_devices = [
                    d for d in self.pending_devices if d["id"] != mobile_id
                ]
                self.approved_devices = [
                    d for d in self.approved_devices if d["id"] != mobile_id
                ]
                return httpx.Response(
                    200,
                    json={"ok": True, "device_id": mobile_id, "status": "revoked"},
                    request=request,
                )
        return httpx.Response(404, json={"detail": "Not found"}, request=request)


def _make_licensed_client(
    tmp_path: Path,
    *,
    transport: httpx.BaseTransport | None = None,
    status: str = "AUTHORIZED",
) -> LicenseClient:
    priv = Ed25519PrivateKey.generate()
    pub = base64.b64encode(
        priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode()
    config = {
        "server_url": "https://license.test",
        "activation_mode": "ALERT",
        "offline_grace_hours": 48,
        "public_keys": {"primary": pub},
    }
    now = time.time()
    payload = {
        "schema": 1,
        "issuer": "pharmacy-license-service",
        "audience": "pharmacy-desktop",
        "device_id": "desktop-device-uuid-1111",
        "license_id": "test-license-uuid-5678",
        "customer_id": "test-customer-uuid-9999",
        "status": status,
        "issued_at": now,
        "offline_until": now + 172800,
        "license_expires_at": now + 30 * 86400,
        "revision": 1,
        "nonce": "nonce-1",
    }
    envelope = sign_license(priv, "primary", payload)
    store = MemoryStore()
    store.directory = tmp_path / "licensing"
    store.write(
        {
            "device_id": "desktop-device-uuid-1111",
            "device_secret": "super-secret-device-token-xyz",
            "registered": True,
            "license": envelope,
            "trusted_time": now,
            "wall_high": now,
        }
    )
    client = LicenseClient(config, store, transport=transport)
    client.connectivity = "ONLINE"
    return client


def _seed_isolated_pharmacy_db(db_path: Path, monkeypatch) -> Path:
    """Create a rich, isolated SQLite pharmacy DB for snapshot verification."""
    monkeypatch.setenv("PHARMACY_DB", str(db_path))
    monkeypatch.setenv("PHARMACY_TEST_PROTECTED_DB", str(Path("data/pharmacy.db").resolve()))
    monkeypatch.setenv("PHARMACY_TEST_SAFE_DB", str(db_path))
    init_database()
    ensure_system_ledgers()
    create_financial_year("2026-2027", "2026-04-01", "2027-03-31", activate=True)
    # Seed a test drug licence explicitly (pharmacy_a6_receipt no longer hardcodes a default)
    from database.settings_dao import SettingsDAO
    SettingsDAO.set("shop_licence", "TEST-DL-20B-21B")

    # Set opening Cash & Bank balances cleanly
    cash_ledger = LedgerDAO.get_by_system_role("CASH")
    bank_ledger = LedgerDAO.get_by_system_role("BANK")
    LedgerDAO.update_ledger(
        cash_ledger["id"],
        cash_ledger["ledger_name"],
        account_group=cash_ledger["account_group"],
        opening_balance=1000.0,
        opening_balance_type="Debit",
        account_group_id=cash_ledger["account_group_id"],
    )
    LedgerDAO.update_ledger(
        bank_ledger["id"],
        bank_ledger["ledger_name"],
        account_group=bank_ledger["account_group"],
        opening_balance=5000.0,
        opening_balance_type="Debit",
        account_group_id=bank_ledger["account_group_id"],
    )

    comp_id = CompanyDAO.insert("ACME PHARMA", "AP")
    unit_id = UnitDAO.insert("TAB")
    sup_id = SupplierDAO.insert(
        "SUNRISE DISTRIBUTORS",
        city="Pune",
        contact_no="9822001122",
    )
    cust_open_id = CustomerDAO.insert(
        "RAMESH PATIL",
        city="Rahuri",
        contact_no="9890011223",
    )
    cust_settled_id = CustomerDAO.insert(
        "SURESH JOSHI",
        city="Ahmednagar",
        contact_no="9890099887",
    )
    walkin_id = CustomerDAO.get_or_create_walkin()

    # 7 items to test top-5 ranking, pack conversion, low-stock, and expiry buckets
    items_spec = [
        ("ITEM A ALPHA", "10", 5),
        ("ITEM B BETA", "10", 50),
        ("ITEM C GAMMA", "10", 5),
        ("ITEM D DELTA", "10", 5),
        ("ITEM E EPSILON", "10", 5),
        ("ITEM F ZETA", "10", 5),
        ("ITEM G OMEGA", "10", 5),
    ]
    item_ids = []
    for name, pack_sz, reorder in items_spec:
        item_ids.append(
            ItemDAO.insert(
                item_name=name,
                unit_id=unit_id,
                company_id=comp_id,
                pack_size=pack_sz,
                reorder_stock_level=reorder,
            )
        )

    # Purchase on 2026-12-19 (today) for 5 items + earlier purchases for expired/buckets
    # Item 0: expired (11/26 -> 2026-11-01 < 2026-12-19)
    # Item 1: expiring in 17 days (2027-01-05) & low stock (qty 20 <= reorder 50)
    # Item 2: expiring in 53 days (2027-02-10)
    # Item 3: expiring in 81 days (2027-03-10)
    # Item 4..6: ok (12/28 -> 2028-12-01)
    PurchaseDAO.insert_invoice(
        voucher_no="2026-2027-Credit-001",
        voucher_date="2026-12-10",
        voucher_time="10:00",
        purchase_type="Credit",
        supplier_id=sup_id,
        invoice_no="SUP-100",
        invoice_date="2026-12-10",
        invoice_net_amount=1000.0,
        bill_discount=0.0,
        due_date="2027-01-10",
        total_amount=1000.0,
        gst_amount=0.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=0.0,
        round_off=0.0,
        net_amount=1000.0,
        remarks="Stock setup",
        items=[
            {
                "item_id": item_ids[0],
                "pack_size": "10",
                "pay_qty": 2,
                "free_qty": 0,
                "batch_no": "EXP-OLD",
                "expiry": "11/26",
                "rate": 50.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 100.0,
                "purchase_rate": 50.0,
                "net_rate": 50.0,
                "pp": 50.0,
            },
            {
                "item_id": item_ids[1],
                "pack_size": "10",
                "pay_qty": 2,
                "free_qty": 0,
                "batch_no": "EXP-30",
                "expiry": "2027-01-05",
                "rate": 100.0,
                "mrp": 150.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 200.0,
                "purchase_rate": 100.0,
                "net_rate": 100.0,
                "pp": 100.0,
            },
            {
                "item_id": item_ids[2],
                "pack_size": "10",
                "pay_qty": 4,
                "free_qty": 0,
                "batch_no": "EXP-60",
                "expiry": "2027-02-10",
                "rate": 75.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 300.0,
                "purchase_rate": 75.0,
                "net_rate": 75.0,
                "pp": 75.0,
            },
            {
                "item_id": item_ids[3],
                "pack_size": "10",
                "pay_qty": 4,
                "free_qty": 0,
                "batch_no": "EXP-90",
                "expiry": "2027-03-10",
                "rate": 100.0,
                "mrp": 120.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 400.0,
                "purchase_rate": 100.0,
                "net_rate": 100.0,
                "pp": 100.0,
            },
        ],
    )

    PurchaseDAO.insert_invoice(
        voucher_no="2026-2027-Cash-002",
        voucher_date="2026-12-19",
        voucher_time="11:00",
        purchase_type="Cash",
        supplier_id=sup_id,
        invoice_no="SUP-101",
        invoice_date="2026-12-19",
        invoice_net_amount=600.0,
        bill_discount=0.0,
        due_date="",
        total_amount=600.0,
        gst_amount=0.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=600.0,
        round_off=0.0,
        net_amount=600.0,
        remarks="Today cash purchase",
        items=[
            {
                "item_id": item_ids[4],
                "pack_size": "10",
                "pay_qty": 5,
                "free_qty": 0,
                "batch_no": "OK-E",
                "expiry": "12/28",
                "rate": 40.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 200.0,
                "purchase_rate": 40.0,
                "net_rate": 40.0,
                "pp": 40.0,
            },
            {
                "item_id": item_ids[5],
                "pack_size": "10",
                "pay_qty": 5,
                "free_qty": 0,
                "batch_no": "OK-F",
                "expiry": "12/28",
                "rate": 40.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 200.0,
                "purchase_rate": 40.0,
                "net_rate": 40.0,
                "pp": 40.0,
            },
            {
                "item_id": item_ids[6],
                "pack_size": "10",
                "pay_qty": 5,
                "free_qty": 0,
                "batch_no": "OK-G",
                "expiry": "12/28",
                "rate": 40.0,
                "mrp": 100.0,
                "discount": 0.0,
                "gst_percent": 0.0,
                "gst_amount": 0.0,
                "amount": 200.0,
                "purchase_rate": 40.0,
                "net_rate": 40.0,
                "pp": 40.0,
            },
        ],
    )

    batches = {
        idx: StockDAO.get_stock_batches_for_item(iid)[0]
        for idx, iid in enumerate(item_ids)
    }

    # Historical bill 91 days before 2026-12-19 -> 2026-09-19 (must be EXCLUDED)
    SalesDAO.insert_invoice(
        bill_no="2026-2027-001",
        sale_date="2026-09-19",
        sale_time="09:00",
        sale_type="Cash",
        customer_id=walkin_id,
        patient_name="OLD PATIENT",
        doctor_id=None,
        discount=0.0,
        paid_amount=50.0,
        total_amount=50.0,
        round_off=0.0,
        net_amount=50.0,
        remarks="",
        items=[
            {
                "item_id": item_ids[4],
                "stock_batch_id": batches[4]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[4]["batch_no"],
                "expiry": batches[4]["expiry"],
                "mrp": 100.0,
                "sale_qty": 5.0,
                "discount_amount": 0.0,
                "amount": 50.0,
            }
        ],
    )

    # Bill exactly 90 days before 2026-12-19 -> 2026-09-20 (must be INCLUDED)
    SalesDAO.insert_invoice(
        bill_no="2026-2027-002",
        sale_date="2026-09-20",
        sale_time="10:30",
        sale_type="Credit",
        customer_id=cust_settled_id,
        patient_name="SURESH JOSHI",
        doctor_id=None,
        discount=0.0,
        paid_amount=0.0,
        total_amount=100.0,
        round_off=0.0,
        net_amount=100.0,
        remarks="",
        items=[
            {
                "item_id": item_ids[5],
                "stock_batch_id": batches[5]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[5]["batch_no"],
                "expiry": batches[5]["expiry"],
                "mrp": 100.0,
                "sale_qty": 10.0,
                "discount_amount": 0.0,
                "amount": 100.0,
            }
        ],
    )
    # Settle SURESH JOSHI completely via Bank receipt -> balance becomes 0
    CustomerReceiptDAO.insert_receipt(
        {
            "voucher_no": "CR-001",
            "receipt_date": "2026-10-01",
            "receipt_time": "11:00",
            "customer_id": cust_settled_id,
            "receipt_mode": "Bank",
            "amount": 100.0,
            "reference_no": "UPI-99",
            "remarks": "Full settlement",
        }
    )

    # Today (2026-12-19) sales across 6 items to test Top 5 & Credit/Cash bills
    SalesDAO.insert_invoice(
        bill_no="2026-2027-003",
        sale_date="2026-12-19",
        sale_time="14:00",
        sale_type="Credit",
        customer_id=cust_open_id,
        patient_name="RAMESH PATIL",
        doctor_id=None,
        discount=0.0,
        paid_amount=100.0,
        total_amount=520.0,
        round_off=0.0,
        net_amount=520.0,
        remarks="",
        items=[
            {
                "item_id": item_ids[4],
                "stock_batch_id": batches[4]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[4]["batch_no"],
                "expiry": batches[4]["expiry"],
                "mrp": 100.0,
                "sale_qty": 20.0,
                "discount_amount": 0.0,
                "amount": 200.0,
            },
            {
                "item_id": item_ids[5],
                "stock_batch_id": batches[5]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[5]["batch_no"],
                "expiry": batches[5]["expiry"],
                "mrp": 100.0,
                "sale_qty": 15.0,
                "discount_amount": 0.0,
                "amount": 150.0,
            },
            {
                "item_id": item_ids[6],
                "stock_batch_id": batches[6]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[6]["batch_no"],
                "expiry": batches[6]["expiry"],
                "mrp": 100.0,
                "sale_qty": 10.0,
                "discount_amount": 0.0,
                "amount": 100.0,
            },
            {
                "item_id": item_ids[2],
                "stock_batch_id": batches[2]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[2]["batch_no"],
                "expiry": batches[2]["expiry"],
                "mrp": 100.0,
                "sale_qty": 5.0,
                "discount_amount": 0.0,
                "amount": 50.0,
            },
            {
                "item_id": item_ids[3],
                "stock_batch_id": batches[3]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[3]["batch_no"],
                "expiry": batches[3]["expiry"],
                "mrp": 120.0,
                "sale_qty": 1.0,
                "discount_amount": 0.0,
                "amount": 12.0,
            },
            {
                "item_id": item_ids[1],
                "stock_batch_id": batches[1]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[1]["batch_no"],
                "expiry": batches[1]["expiry"],
                "mrp": 150.0,
                "sale_qty": 0.5,
                "discount_amount": 0.0,
                "amount": 8.0,
            },
        ],
    )

    # Supplier payment of 250 via Cash on 2026-12-19 -> Supplier balance becomes 750 Cr
    SupplierPaymentDAO.insert_payment(
        {
            "voucher_no": "SP-001",
            "payment_date": "2026-12-19",
            "payment_time": "15:00",
            "supplier_id": sup_id,
            "payment_mode": "Cash",
            "amount": 250.0,
            "reference_no": "",
            "remarks": "Partial payment",
        }
    )

    # Insert 35 small ledger transactions on RAMESH PATIL's ledger (sum = 0 net) to test 30-row cap
    cust_ledger_id = CustomerDAO.get_ledger_id(cust_open_id)
    for idx in range(35):
        LedgerDAO.add_transaction(
            {
                "ledger_id": cust_ledger_id,
                "transaction_date": "2026-12-19",
                "transaction_time": f"16:{idx:02d}",
                "voucher_type": "Adjustment",
                "voucher_no": f"ADJ-{idx+1:02d}",
                "description": f"Note {idx+1}",
                "debit": 10.0 if idx % 2 == 0 else 0.0,
                "credit": 10.0 if idx % 2 == 1 else 0.0,
            }
        )
    # Balance out the extra odd 10.0 debit so net receivable stays exact: 420 + 10 = 430
    LedgerDAO.add_transaction(
        {
            "ledger_id": cust_ledger_id,
            "transaction_date": "2026-12-19",
            "transaction_time": "16:59",
            "voucher_type": "Adjustment",
            "voucher_no": "ADJ-36",
            "description": "Offset",
            "debit": 0.0,
            "credit": 10.0,
        }
    )

    return db_path


def test_snapshot_empty_db_returns_zero_and_empty_lists(tmp_path, monkeypatch):
    empty_db = tmp_path / "empty_pharmacy.db"
    monkeypatch.setenv("PHARMACY_DB", str(empty_db))
    monkeypatch.setenv("PHARMACY_TEST_PROTECTED_DB", str(Path("data/pharmacy.db").resolve()))
    monkeypatch.setenv("PHARMACY_TEST_SAFE_DB", str(empty_db))
    init_database()

    snap = build_owner_snapshot(today="2026-12-19")
    assert snap["schema_version"] == 1
    assert snap["business_date"] == "2026-12-19"
    assert snap["shop"]["name"]
    assert snap["shop"]["financial_year"] == ""

    s = snap["summary"]
    assert s["today_sales"] == 0.0
    assert s["today_sales_count"] == 0
    assert s["today_purchase"] == 0.0
    assert s["today_purchase_count"] == 0
    assert s["cash_balance"] == 0.0
    assert s["bank_balance"] == 0.0
    assert s["cash_plus_bank"] == 0.0
    assert s["customer_outstanding_total"] == 0.0
    assert s["supplier_outstanding_total"] == 0.0
    assert s["expired_count"] == 0
    assert s["expiring_30_count"] == 0
    assert s["expiring_60_count"] == 0
    assert s["expiring_90_count"] == 0
    assert s["low_stock_count"] == 0
    assert s["total_stock_items"] == 0
    assert s["total_stock_value_mrp"] == 0.0
    assert s["top_items"] == []

    assert snap["stock"] == []
    assert snap["outstanding"] == {"customers": [], "suppliers": []}
    assert snap["bills"] == []

    # Alerts empty shape
    assert snap["alerts"]["expired"] == []
    assert snap["alerts"]["expiring_30"] == []
    assert snap["alerts"]["expiring_60"] == []
    assert snap["alerts"]["expiring_90"] == []
    assert snap["alerts"]["low_stock"] == []
    assert snap["alerts"]["counts"] == {
        "expired": 0,
        "expiring_30": 0,
        "expiring_60": 0,
        "expiring_90": 0,
        "expiring_60_cum": 0,
        "expiring_90_cum": 0,
        "low_stock": 0,
    }
    assert snap["alerts"]["values"] == {
        "expired_mrp": 0.0,
        "expiring_30_mrp": 0.0,
        "expiring_60_mrp": 0.0,
        "expiring_90_mrp": 0.0,
    }

    # Reports empty shape
    assert len(snap["reports"]["daily_sales_30d"]) == 30
    assert snap["reports"]["daily_sales_30d"][-1]["date"] == "2026-12-19"
    assert all(
        d["sales_total"] == 0.0 and d["bills_count"] == 0
        for d in snap["reports"]["daily_sales_30d"]
    )
    assert snap["reports"]["month_comparison"] == {
        "current_month_label": "Dec 2026",
        "last_month_label": "Nov 2026",
        "current_month_sales": 0.0,
        "last_month_sales": 0.0,
        "current_month_bills": 0,
        "last_month_bills": 0,
        "pct_change": None,
    }
    assert snap["reports"]["top_items_month"] == []
    for key, label in (("current_month", "Dec 2026"), ("last_month", "Nov 2026")):
        assert snap["reports"]["gst_summary"][key] == {
            "label": label,
            "output_gst": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0},
            "input_gst": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0},
            "net_payable": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0},
            "sales_bill_count": 0,
            "purchase_bill_count": 0,
            "sales_gst_not_recorded_count": 0,
            "purchase_gst_not_recorded_count": 0,
        }


def test_snapshot_contract_accuracy_and_read_only(tmp_path, monkeypatch):
    db_path = _seed_isolated_pharmacy_db(tmp_path / "seeded_pharmacy.db", monkeypatch)

    gate = OperationGate()
    gate.set_access(True, "Authorized")
    install_gate(gate)
    try:
        # Both get_connection() path and explicit db_path must match cleanly
        snap = build_owner_snapshot(today="2026-12-19")
        snap_via_path = build_owner_snapshot(db_path=db_path, today="2026-12-19")
        assert gate.active == 0
    finally:
        install_gate(None)

    assert snap["schema_version"] == 1
    assert snap["business_date"] == "2026-12-19"
    assert snap["shop"]["financial_year"] == "2026-2027"
    assert snap["shop"]["licence"]

    # Sales & purchases today
    s = snap["summary"]
    assert s["today_sales"] == 520.0
    assert s["today_sales_count"] == 1
    assert s["today_purchase"] == 600.0
    assert s["today_purchase_count"] == 1

    # Cash & Bank closing balances match CashBookDAO / BankBookDAO
    assert s["cash_balance"] == CashBookDAO.get_closing_balance("2026-12-19", "2026-12-19")
    assert s["bank_balance"] == BankBookDAO.get_closing_balance("2026-12-19", "2026-12-19")
    assert s["cash_plus_bank"] == round(s["cash_balance"] + s["bank_balance"], 2)

    # Top 5 sold items today by amount (6 items sold today -> only top 5 returned)
    assert len(s["top_items"]) == 5
    assert [it["item_name"] for it in s["top_items"]] == [
        "ITEM E EPSILON",
        "ITEM F ZETA",
        "ITEM G OMEGA",
        "ITEM C GAMMA",
        "ITEM D DELTA",
    ]
    assert s["top_items"][0]["amount"] == 200.0
    assert s["top_items"][0]["qty"] == 20.0

    # Expiry & low stock counts
    assert s["expired_count"] == 1
    assert s["expiring_30_count"] == 1
    assert s["expiring_60_count"] == 2
    assert s["expiring_90_count"] == 3
    assert s["low_stock_count"] == 1
    assert s["total_stock_items"] == 7
    assert s["total_stock_value_mrp"] > 0

    buckets = {row["batch_no"]: row["expiry_bucket"] for row in snap["stock"]}
    assert buckets["EXP-OLD"] == "expired"
    assert buckets["EXP-30"] == "30"
    assert buckets["EXP-60"] == "60"
    assert buckets["EXP-90"] == "90"
    assert buckets["OK-E"] == "ok"

    low_flags = {row["batch_no"]: row["is_low_stock"] for row in snap["stock"]}
    assert low_flags["EXP-30"] is True
    assert low_flags["OK-E"] is False

    # Outstanding matches PartyWiseReportDAO, excludes settled zero-balance parties, caps ledger at 30
    cust_summary = PartyWiseReportDAO.get_customer_summary()
    sup_summary = PartyWiseReportDAO.get_supplier_summary()
    assert s["customer_outstanding_total"] == cust_summary["total_outstanding"]
    assert s["supplier_outstanding_total"] == sup_summary["total_outstanding"]

    customers = snap["outstanding"]["customers"]
    suppliers = snap["outstanding"]["suppliers"]
    assert [c["name"] for c in customers] == ["RAMESH PATIL"]
    assert customers[0]["balance"] == 420.0
    assert customers[0]["balance_type"] == "Dr"
    assert len(customers[0]["ledger"]) == 30
    assert customers[0]["ledger"][-1]["balance"] == 420.0

    assert [sp["name"] for sp in suppliers] == ["SUNRISE DISTRIBUTORS"]
    assert suppliers[0]["balance"] == 750.0
    assert suppliers[0]["balance_type"] == "Cr"

    # Bills strictly from last 90 days relative to 2026-12-19 (2026-09-19 excluded, 2026-09-20 included)
    bill_nos = [b["bill_no"] for b in snap["bills"]]
    assert bill_nos == ["2026-2027-003", "2026-2027-002"]
    assert snap["bills"][0]["items_count"] == 6
    assert len(snap["bills"][0]["items"]) == 6

    # On a date with 0 sales, top_items must be [] (no fake numbers)
    snap_idle = build_owner_snapshot(db_path=db_path, today="2026-12-20")
    assert snap_idle["summary"]["today_sales"] == 0.0
    assert snap_idle["summary"]["today_sales_count"] == 0
    assert snap_idle["summary"]["top_items"] == []
    assert snap_via_path["bills"] == snap["bills"]


def test_mobile_sync_client_opt_in_headers_errors_and_no_secret_leak(
    tmp_path, monkeypatch, caplog
):
    db_path = _seed_isolated_pharmacy_db(tmp_path / "sync_test.db", monkeypatch)
    transport = MockOwnerDesktopTransport()
    client = _make_licensed_client(tmp_path, transport=transport)
    sync = MobileSyncClient(client)

    # Default opt-in is False; file is not created until mutated
    assert sync.is_enabled() is False
    assert sync.get_settings()["last_sync_status"] == "never"

    # Disabled sync skips network call unless force=True
    skipped = sync.push_snapshot(today="2026-12-19", db_path=db_path)
    assert skipped["ok"] is False and skipped["skipped"] is True
    assert len(transport.requests) == 0

    # Force push works and sends X-Device-Id / X-Device-Secret
    forced = sync.push_snapshot(today="2026-12-19", force=True, db_path=db_path)
    assert forced["ok"] is True
    assert len(transport.requests) == 1
    req = transport.requests[0]
    assert req["path"] == "/owner/desktop/sync"
    assert req["headers"]["x-device-id"] == "desktop-device-uuid-1111"
    assert req["headers"]["x-device-secret"] == "super-secret-device-token-xyz"
    assert req["body"]["schema_version"] == 1
    assert req["body"]["summary"]["today_sales"] == 520.0

    # Enable sync -> subsequent push runs automatically
    sync.set_enabled(True)
    assert sync.is_enabled() is True
    with caplog.at_level(logging.INFO, logger="pharmacy.licensing.mobile_sync"):
        ok_res = sync.push_snapshot(today="2026-12-19", db_path=db_path)
    assert ok_res["ok"] is True
    assert sync.get_settings()["last_sync_status"] == "ok"

    # Network / server failures never raise and record safe error status
    transport.failure = "timeout"
    err_timeout = sync.push_snapshot(today="2026-12-19", db_path=db_path)
    assert err_timeout["ok"] is False and err_timeout["status"] == "error"

    transport.failure = "connect"
    err_conn = sync.push_snapshot(today="2026-12-19", db_path=db_path)
    assert err_conn["ok"] is False and err_conn["status"] == "error"

    transport.failure = None
    transport.status_override = 500
    err_500 = sync.push_snapshot(today="2026-12-19", db_path=db_path)
    assert err_500["ok"] is False and err_500["status_code"] == 500
    transport.status_override = None

    # Pending, Allow, Deny, Revoke device calls + path traversal guard
    pending_res = sync.fetch_pending_mobiles()
    assert pending_res["ok"] is True
    assert len(pending_res["pending"]) == 1
    assert len(pending_res["approved"]) == 1

    allow_res = sync.allow_mobile("mob-pending-1")
    assert allow_res["ok"] is True
    assert sync.revoke_mobile("mob-approved-1")["ok"] is True
    assert sync.deny_mobile("mob-pending-1")["ok"] is True
    assert sync.allow_mobile("../bad")["ok"] is False

    # Settings file and logs must never contain device_secret or activation keys
    settings_text = sync.settings_path.read_text(encoding="utf-8")
    assert "super-secret-device-token-xyz" not in settings_text
    assert "super-secret-device-token-xyz" not in caplog.text


def test_desktop_ui_panel_and_pending_approval_popup(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    app = QApplication.instance() or QApplication([])

    transport = MockOwnerDesktopTransport()
    client = _make_licensed_client(tmp_path, transport=transport)
    ctrl = LicenseController(client, app)
    try:
        ctrl.decision = client.decision()
        ctrl.gate.set_access(True, "Authorized")

        panel = LicenseValidityPanel()
        assert panel._mobile_sync_toggle.isChecked() is False
        assert panel._mobile_sync_now_btn.isEnabled() is False
        assert "Never" in panel._mobile_sync_status_label.text()

        # Toggling opt-in enables Sync now button and persists setting
        panel._mobile_sync_toggle.setChecked(True)
        assert ctrl.mobile_sync.is_enabled() is True
        assert panel._mobile_sync_now_btn.isEnabled() is True

        # Device table updates cleanly from poll payload
        poll_res = ctrl.mobile_sync.fetch_pending_mobiles()
        panel._on_mobile_devices_updated(poll_res)
        assert panel._mobile_devices_table.rowCount() == 2
        assert panel._mobile_devices_table.item(0, 0).text() == "Owner Pixel 8"
        assert panel._mobile_devices_table.item(0, 2).text() == "Pending Approval"
        assert "1 / 2" in panel._mobile_limit_label.text()

        # Non-blocking approval popup opens once per unseen pending mobile device
        from PySide6.QtWidgets import QMainWindow

        win = QMainWindow()
        ctrl.window = win
        ctrl._on_mobile_polled(poll_res)
        assert isinstance(ctrl._pending_mobile_dialog, MobileApprovalDialog)
        assert ctrl._pending_mobile_dialog.isVisible()

        # Repeat poll for the same mobile ID must NOT open another dialog
        first_dlg = ctrl._pending_mobile_dialog
        ctrl._on_mobile_polled(poll_res)
        assert ctrl._pending_mobile_dialog is first_dlg

        # Clicking Allow triggers allow action (and immediate snapshot push if enabled)
        called = []
        monkeypatch.setattr(
            ctrl,
            "perform_mobile_action",
            lambda action, mid, from_popup=False: called.append((action, mid, from_popup)) or True,
        )
        first_dlg.allow_btn.click()
        assert called == [("allow", "mob-pending-1", True)]

        panel.close()
        panel.deleteLater()
        win.close()
        win.deleteLater()
    finally:
        ctrl.shutdown()
        ctrl.deleteLater()
        app.processEvents()
        install_gate(None)


def test_controller_allow_triggers_sync_and_failures_do_not_block_billing(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    db_path = _seed_isolated_pharmacy_db(tmp_path / "bg_sync.db", monkeypatch)
    app = QApplication.instance() or QApplication([])

    transport = MockOwnerDesktopTransport()
    client = _make_licensed_client(tmp_path, transport=transport)
    ctrl = LicenseController(client, app)
    try:
        ctrl.decision = client.decision()
        ctrl.gate.set_access(True, "Authorized")
        ctrl.mobile_sync.set_enabled(True)

        # Approving a mobile device when sync is enabled triggers snapshot push
        triggered = []
        monkeypatch.setattr(
            ctrl, "trigger_mobile_sync", lambda force=False: triggered.append(force) or True
        )
        polled = []
        monkeypatch.setattr(
            ctrl, "poll_pending_mobiles", lambda: polled.append(True) or True
        )
        ctrl._on_mobile_action_completed({"ok": True, "action": "allow"})
        assert len(triggered) == 1
        assert len(polled) == 1

        # Real background sync failure does not block OperationGate or raise
        monkeypatch.undo()
        transport.failure = "connect"
        synced_results = []
        ctrl.mobile_sync_updated.connect(lambda r: synced_results.append(r))
        assert ctrl.trigger_mobile_sync() is True
        assert ctrl._mobile_sync_worker is not None
        ctrl._mobile_sync_worker.wait(5000)
        app.processEvents()

        assert len(synced_results) == 1
        assert synced_results[0]["ok"] is False
        assert ctrl.gate.allowed is True
        assert ctrl.gate.active == 0

        # Ensure DB still readable and untouched
        snap = build_owner_snapshot(db_path=db_path, today="2026-12-19")
        assert snap["summary"]["today_sales"] == 520.0
    finally:
        ctrl.shutdown()
        ctrl.deleteLater()
        app.processEvents()
        install_gate(None)


def test_debounced_sync_trigger_coalesces_bursts_and_resyncs():
    """Verify rapid edits coalesce into one sync and mid-run edits schedule follow-up."""
    import threading
    from licensing.mobile_sync import (
        DebouncedSyncTrigger,
        SYNC_DEBOUNCE_SECONDS,
        SYNC_INTERVAL_SECONDS,
    )
    assert SYNC_DEBOUNCE_SECONDS == 2
    assert SYNC_INTERVAL_SECONDS == 900

    calls: list[float] = []
    entered = threading.Event()
    release = threading.Event()

    def _callback():
        calls.append(time.monotonic())
        if len(calls) == 1:
            entered.set()
            release.wait(timeout=2.0)

    debouncer = DebouncedSyncTrigger(_callback, delay_seconds=0.06)
    try:
        # 5 rapid bursts -> only 1 execution after debounce window
        for _ in range(5):
            debouncer.trigger("db_commit")
            time.sleep(0.01)

        assert entered.wait(timeout=2.0)
        # Mutation during active sync run -> must trigger a 2nd follow-up execution
        debouncer.trigger("db_commit")
        release.set()

        deadline = time.monotonic() + 2.0
        while debouncer.execution_count < 2 and time.monotonic() < deadline:
            time.sleep(0.02)

        assert debouncer.trigger_count == 6
        assert debouncer.execution_count == 2
        assert len(calls) == 2
    finally:
        debouncer.cancel()


def test_db_commit_mutation_hook_and_auth_suppression(tmp_path, monkeypatch):
    """Verify SQLite commits notify sync on business edits while suppressing init/login."""
    from database import auth
    from database.connection import get_connection
    from database.sync_events import register_sync_listener, unregister_sync_listener

    db_path = tmp_path / "hook_test.db"
    monkeypatch.setenv("PHARMACY_DB", str(db_path))

    events: list[str] = []
    listener = lambda reason: events.append(reason)
    register_sync_listener(listener)
    try:
        init_database()
        assert events == []

        auth.ensure_auth_schema()
        events.clear()
        auth.create_first_admin("hookadmin", "StrongPass#123")
        events.clear()
        assert auth.authenticate("hookadmin", "StrongPass#123") is not None
        # Login audit / last_login_at updates must NOT trigger redundant sync
        assert events == []

        # Read-only select commit must NOT trigger sync
        conn = get_connection()
        try:
            conn.execute("SELECT COUNT(*) FROM companies").fetchone()
            conn.commit()
        finally:
            conn.close()
        assert events == []

        # Actual data change (add company master) MUST fire listener
        CompanyDAO.insert("Sync Trigger Pharma", "STP")
        assert events == ["db_commit"]
    finally:
        unregister_sync_listener(listener)


def test_non_blocking_cached_login_decision(tmp_path):
    """Verify LicenseClient.decision() and get_license_details() never block on validate()."""
    import threading

    started = threading.Event()
    allow_finish = threading.Event()

    class _SlowTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            started.set()
            allow_finish.wait(timeout=2.0)
            return httpx.Response(503, json={"detail": "slow"}, request=request)

    client = _make_licensed_client(tmp_path, transport=_SlowTransport())
    t = threading.Thread(target=lambda: client.validate(heartbeat=True), daemon=True)
    t.start()
    try:
        assert started.wait(timeout=5.0)
        t0 = time.perf_counter()
        decision = client.decision()
        details = client.get_license_details()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert decision.allowed is True
        assert details["has_license"] is True
        assert elapsed_ms < 80.0
    finally:
        allow_finish.set()
        t.join(timeout=2.0)


def test_e2e_desktop_bill_insert_syncs_via_debounce_to_mobile_api(tmp_path, monkeypatch):
    """Timed E2E: add bill on desktop DB copy -> debounced gzip sync -> /owner/bills."""
    import gzip as _gzip
    import threading
    import uuid
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, select
    from license_server.app import create_app, ensure_schema_compatibility
    from license_server.models import Customer as LicCustomer, License as LicModel
    from license_server.security import digest
    from license_server.settings import Settings
    from licensing.mobile_sync import (
        DebouncedSyncTrigger,
        SYNC_DEBOUNCE_SECONDS,
        SYNC_INTERVAL_SECONDS,
    )
    assert SYNC_DEBOUNCE_SECONDS == 2
    assert SYNC_INTERVAL_SECONDS == 900
    from licensing.protocol import sign_license
    from database.sync_events import register_sync_listener, unregister_sync_listener
    from tests.licensing.conftest import ServiceTransport

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    db_path = _seed_isolated_pharmacy_db(tmp_path / "e2e_shop.db", monkeypatch)

    # Set up real FastAPI license_server backed by an isolated SQLite DB
    srv_db = tmp_path / "license_server.db"
    engine = create_engine(f"sqlite:///{srv_db}", future=True)
    ensure_schema_compatibility(engine)
    priv = Ed25519PrivateKey.generate()
    pub = base64.b64encode(
        priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode()
    settings = Settings(
        database_url=engine.url.render_as_string(hide_password=False),
        private_key=priv,
        pepper="test-pepper-secret-at-least-32-chars!!",
        key_id="test-key-id",
    )
    app = create_app(settings, engine=engine)
    api = TestClient(app, base_url="https://testserver")

    class _ForwardingApiTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            fwd_headers = {
                k: v for k, v in request.headers.items() if k.lower() != "host"
            }
            response = api.request(
                request.method,
                str(request.url.raw_path, "ascii"),
                content=request.content,
                headers=fwd_headers,
            )
            return httpx.Response(
                response.status_code,
                content=response.content,
                headers={"Content-Type": response.headers.get("content-type", "application/json")},
                request=request,
            )

    raw_lic_key = str(uuid.uuid4())
    lic_id = raw_lic_key
    desk_id = str(uuid.uuid4())
    desk_secret = "desk-secret-token-value-123456"
    with app.state.sessions() as session:
        cust = LicCustomer(id=str(uuid.uuid4()), name="E2E Pharmacy")
        session.add(cust)
        lic = LicModel(
            id=lic_id,
            customer_id=cust.id,
            activation_hash=digest(raw_lic_key, settings.pepper),
            expires_at=datetime.now(timezone.utc).replace(year=2028),
            max_devices=3,
            status="ACTIVE",
        )
        session.add(lic)
        from license_server.models import Device as LicDevice
        session.add(
            LicDevice(
                id=desk_id,
                license_id=lic_id,
                secret_hash=digest(desk_secret, settings.pepper),
                app_version="1.0.0",
                status="AUTHORIZED",
                first_seen=datetime.now(timezone.utc),
                first_activation=datetime.now(timezone.utc),
                last_seen=datetime.now(timezone.utc),
                device_info={},
            )
        )
        session.commit()

    # Connect & approve mobile phone via real API endpoints
    con = api.post(
        "/owner/connect",
        json={"license_key": raw_lic_key, "device_name": "E2E Owner Phone", "platform": "android"},
    )
    assert con.status_code == 200
    mob_id = con.json()["device_id"]
    mob_tok = con.json()["mobile_token"]
    desk_hdrs = {"X-Device-Id": desk_id, "X-Device-Secret": desk_secret}
    assert api.post(f"/owner/desktop/devices/{mob_id}/allow", headers=desk_hdrs).status_code == 200

    # Desktop client backed by ServiceTransport -> real FastAPI owner routes
    config = {
        "server_url": "https://license.test",
        "activation_mode": "ALERT",
        "offline_grace_hours": 48,
        "public_keys": {"test-key-id": pub},
    }
    store = MemoryStore()
    store.directory = tmp_path / "licensing"
    now_ts = time.time()
    envelope = sign_license(
        priv,
        "test-key-id",
        {
            "schema": 1,
            "issuer": "pharmacy-license-service",
            "audience": "pharmacy-desktop",
            "device_id": desk_id,
            "license_id": lic_id,
            "customer_id": cust.id,
            "status": "AUTHORIZED",
            "issued_at": now_ts,
            "offline_until": now_ts + 172800,
            "license_expires_at": now_ts + 86400 * 30,
            "revision": 1,
            "nonce": "n-e2e",
        },
    )
    store.write(
        {
            "device_id": desk_id,
            "device_secret": desk_secret,
            "registered": True,
            "license": envelope,
            "trusted_time": now_ts,
            "wall_high": now_ts,
        }
    )
    transport = _ForwardingApiTransport()
    client = LicenseClient(config, store, transport=transport)
    sync = MobileSyncClient(client, transport=transport)
    sync.set_enabled(True)

    synced_event = threading.Event()
    last_sync_res: dict = {}

    def _run_sync():
        res = sync.push_snapshot(today="2026-12-19", db_path=db_path)
        last_sync_res.update(res)
        if res.get("ok"):
            synced_event.set()

    debouncer = DebouncedSyncTrigger(_run_sync)  # uses real 2s SYNC_DEBOUNCE_SECONDS
    register_sync_listener(debouncer.trigger)
    try:
        batches = StockDAO.get_all()
        chosen = next(b for b in batches if b["batch_no"] == "OK-E" and b["stock_qty"] >= 2)

        t_start = time.perf_counter()
        SalesDAO.insert_invoice(
            bill_no="E2E-INSTANT-99",
            sale_date="2026-12-19",
            sale_time="16:45",
            sale_type="Cash",
            customer_id=CustomerDAO.get_or_create_walkin(),
            patient_name="E2E Patient",
            doctor_id=None,
            discount=0.0,
            paid_amount=150.0,
            total_amount=150.0,
            round_off=0.0,
            net_amount=150.0,
            remarks="",
            items=[
                {
                    "item_id": chosen["item_id"],
                    "stock_batch_id": chosen["id"],
                    "pack_size": chosen.get("pack_size", "10"),
                    "location": "",
                    "batch_no": chosen["batch_no"],
                    "expiry": chosen.get("expiry", ""),
                    "mrp": float(chosen.get("mrp") or 100.0),
                    "sale_qty": 1.0,
                    "discount_amount": 0.0,
                    "amount": 150.0,
                }
            ],
        )
        assert synced_event.wait(timeout=6.0)
        assert last_sync_res["ok"] is True
        assert last_sync_res["compressed_bytes"] < last_sync_res["raw_bytes"]
        assert debouncer.execution_count == 1

        bills_res = api.get(
            "/owner/bills?q=E2E-INSTANT-99&limit=50&offset=0",
            headers={"Authorization": f"Bearer {mob_tok}", "Accept-Encoding": "gzip"},
        )
        elapsed_s = time.perf_counter() - t_start
        assert bills_res.status_code == 200
        bills = bills_res.json()["bills"]
        assert any(b["bill_no"] == "E2E-INSTANT-99" and b["net_amount"] == 150.0 for b in bills)
        assert elapsed_s < 4.5  # 2s debounce + upload + read << 8s target even with 5s poll worst-case
    finally:
        unregister_sync_listener(debouncer.trigger)
        debouncer.cancel()
        assert len(_gzip.compress(b"ok")) > 0


def test_desktop_pending_poll_interval_repopup_and_visible_errors(tmp_path):
    """Pending poll runs <= 10s, re-pops up when a device reconnects, and shows poll errors visibly in User Management."""
    from licensing.mobile_sync import POLL_INTERVAL_SECONDS

    assert POLL_INTERVAL_SECONDS <= 10

    app = QApplication.instance() or QApplication([])
    priv = Ed25519PrivateKey.generate()
    pub = base64.b64encode(
        priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode()
    config = {
        "server_url": "https://license.test",
        "activation_mode": "ALERT",
        "offline_grace_hours": 48,
        "public_keys": {"primary": pub},
    }
    now_ts = time.time()
    envelope = sign_license(
        priv,
        "primary",
        {
            "schema": 1,
            "issuer": "pharmacy-license-service",
            "audience": "pharmacy-desktop",
            "device_id": "desk-poll-1",
            "license_id": "lic-poll-1",
            "customer_id": "cust-poll-1",
            "status": "AUTHORIZED",
            "issued_at": now_ts,
            "offline_until": now_ts + 172800,
            "license_expires_at": now_ts + 86400 * 30,
            "revision": 1,
            "nonce": "n-poll",
        },
    )
    store = MemoryStore()
    store.write(
        {
            "device_id": "desk-poll-1",
            "device_secret": "sec-poll",
            "registered": True,
            "license": envelope,
            "trusted_time": now_ts,
            "wall_high": now_ts,
        }
    )
    transport = MockOwnerDesktopTransport()
    client = LicenseClient(config, store, transport=transport)
    ctrl = LicenseController(client, app)
    from PySide6.QtWidgets import QMainWindow

    win = QMainWindow()
    ctrl.window = win
    ctrl.decision = client.decision()
    ctrl.gate.set_access(True, "Authorized")

    try:
        # 1. First pending request -> popup appears
        ctrl._on_mobile_polled(
            {
                "ok": True,
                "mobile_limit": 2,
                "approved_count": 0,
                "pending": [
                    {
                        "id": "mob-reconn-1",
                        "device_name": "V2117",
                        "device_model": "V2117",
                        "manufacturer": "vivo",
                        "platform": "android",
                        "status": "pending",
                        "connect_count": 1,
                    }
                ],
                "approved": [],
            }
        )
        assert ctrl._pending_mobile_dialog is not None
        first_dlg = ctrl._pending_mobile_dialog
        first_dlg.reject()  # Decide Later
        app.processEvents()

        # 2. Same pending request still waiting (connect_count=1) -> does NOT nag repeatedly
        ctrl._pending_mobile_dialog = None
        ctrl._on_mobile_polled(
            {
                "ok": True,
                "mobile_limit": 2,
                "approved_count": 0,
                "pending": [
                    {
                        "id": "mob-reconn-1",
                        "device_name": "V2117",
                        "device_model": "V2117",
                        "manufacturer": "vivo",
                        "platform": "android",
                        "status": "pending",
                        "connect_count": 1,
                    }
                ],
                "approved": [],
            }
        )
        assert ctrl._pending_mobile_dialog is None

        # 3. Same mobile reconnects later (connect_count=2) -> popup appears again!
        ctrl._on_mobile_polled(
            {
                "ok": True,
                "mobile_limit": 2,
                "approved_count": 0,
                "pending": [
                    {
                        "id": "mob-reconn-1",
                        "device_name": "V2117",
                        "device_model": "V2117",
                        "manufacturer": "vivo",
                        "platform": "android",
                        "status": "pending",
                        "connect_count": 2,
                    }
                ],
                "approved": [],
            }
        )
        assert ctrl._pending_mobile_dialog is not None
        ctrl._pending_mobile_dialog.close()

        # 4. Panel displays poll errors visibly and allows manual refresh/table actions
        panel = LicenseValidityPanel()
        panel._on_mobile_devices_updated({"ok": False, "error": "Server error (401): Invalid desktop credentials"})
        assert "Invalid desktop credentials" in panel._mobile_poll_status_label.text()
        assert not panel._mobile_poll_status_label.isHidden()

        panel._on_mobile_devices_updated(
            {
                "ok": True,
                "mobile_limit": 2,
                "approved_count": 0,
                "pending": [
                    {
                        "id": "mob-reconn-1",
                        "device_name": "V2117",
                        "device_model": "V2117",
                        "manufacturer": "vivo",
                        "platform": "android",
                        "status": "pending",
                        "connect_count": 2,
                    }
                ],
                "approved": [],
            }
        )
        assert "1 pending mobile approval" in panel._mobile_poll_status_label.text()
        assert panel._mobile_devices_table.rowCount() == 1
        panel.close()
    finally:
        ctrl.shutdown()
        win.close()
        install_gate(None)


def test_snapshot_alerts_exclude_expired_from_low_stock_and_phones(
    tmp_path, monkeypatch
):
    """Hand-calculated proof: expired excluded from low stock, alert MRP values, and phone pass-through."""
    db_path = tmp_path / "alerts_phones.db"
    monkeypatch.setenv("PHARMACY_DB", str(db_path))
    monkeypatch.setenv(
        "PHARMACY_TEST_PROTECTED_DB", str(Path("data/pharmacy.db").resolve())
    )
    monkeypatch.setenv("PHARMACY_TEST_SAFE_DB", str(db_path))
    init_database()
    ensure_system_ledgers()
    create_financial_year("2026-2027", "2026-04-01", "2027-03-31", activate=True)
    # Seed a test drug licence explicitly (pharmacy_a6_receipt no longer hardcodes a default)
    from database.settings_dao import SettingsDAO
    SettingsDAO.set("shop_licence", "TEST-DL-20B-21B")

    comp_id = CompanyDAO.insert("ALERT PHARMA", "AL")
    unit_id = UnitDAO.insert("TAB")
    sup_with_phone = SupplierDAO.insert("SUP WITH PHONE", city="Pune", contact_no="9822112233")
    sup_no_phone = SupplierDAO.insert("SUP NO PHONE", city="Pune", contact_no="")
    cust_with_phone = CustomerDAO.insert("CUST PHONE", city="Rahuri", contact_no=" 9890011223 ")
    cust_no_phone = CustomerDAO.insert("CUST NO PHONE", city="Rahuri", contact_no="")

    # 4 items:
    # 0) ONLY_EXPIRED: 1 expired batch qty=10 (1 pack of 10), reorder=50, MRP=200 -> expired ONLY, NOT low stock
    # 1) MIXED_LOW: 1 expired batch qty=100 MRP=100 + 1 active batch (exp in 20d) qty=15 MRP=120, reorder=50
    #    -> active qty=15 <= 50 -> LOW STOCK (active_batches=1, mrp_value=15*120/10=180.0)
    # 2) MULTI_HEALTHY: 2 active batches (exp in 45d qty=40 MRP=100, exp in 75d qty=40 MRP=50), reorder=50
    #    -> total active qty=80 > 50 -> NOT low stock (neither batch flagged!)
    # 3) OK_ACTIVE: 1 active batch (exp in 180d qty=10 MRP=90), reorder=5 -> neither expired nor low stock
    i_only_exp = ItemDAO.insert("ONLY EXPIRED", unit_id=unit_id, company_id=comp_id, pack_size="10", reorder_stock_level=50)
    i_mixed = ItemDAO.insert("MIXED LOW", unit_id=unit_id, company_id=comp_id, pack_size="10", reorder_stock_level=50)
    i_multi = ItemDAO.insert("MULTI HEALTHY", unit_id=unit_id, company_id=comp_id, pack_size="10", reorder_stock_level=50)
    i_ok = ItemDAO.insert("OK ACTIVE", unit_id=unit_id, company_id=comp_id, pack_size="10", reorder_stock_level=5)

    today = "2026-12-28"
    PurchaseDAO.insert_invoice(
        voucher_no="PV-ALERT-1",
        voucher_date="2026-12-01",
        voucher_time="10:00",
        purchase_type="Credit",
        supplier_id=sup_with_phone,
        invoice_no="A1",
        invoice_date="2026-12-01",
        invoice_net_amount=1000.0,
        bill_discount=0.0,
        due_date="2027-01-01",
        total_amount=1000.0,
        gst_amount=0.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=0.0,
        round_off=0.0,
        net_amount=1000.0,
        remarks="",
        items=[
            # Expired (2026-12-01 < 2026-12-28, -27 days): 1 strip = 10 loose, MRP=200 -> mrp_value=200.0
            {"item_id": i_only_exp, "pack_size": "10", "pay_qty": 1, "free_qty": 0, "batch_no": "EXP1", "expiry": "2026-12-01", "rate": 100.0, "mrp": 200.0, "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 100.0, "purchase_rate": 100.0, "net_rate": 100.0, "pp": 100.0},
            # Expired (2026-11-28, -30 days): 10 strips = 100 loose, MRP=100 -> mrp_value=1000.0
            {"item_id": i_mixed, "pack_size": "10", "pay_qty": 10, "free_qty": 0, "batch_no": "EXP2", "expiry": "2026-11-28", "rate": 50.0, "mrp": 100.0, "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 500.0, "purchase_rate": 50.0, "net_rate": 50.0, "pp": 50.0},
            # Expiring in 20 days (2027-01-17): 1.5 strips = 15 loose, MRP=120 -> mrp_value=180.0
            {"item_id": i_mixed, "pack_size": "10", "pay_qty": 1.5, "free_qty": 0, "batch_no": "ACT30", "expiry": "2027-01-17", "rate": 60.0, "mrp": 120.0, "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 90.0, "purchase_rate": 60.0, "net_rate": 60.0, "pp": 60.0},
            # Expiring in 45 days (2027-02-11): 4 strips = 40 loose, MRP=100 -> mrp_value=400.0
            {"item_id": i_multi, "pack_size": "10", "pay_qty": 4, "free_qty": 0, "batch_no": "ACT60", "expiry": "2027-02-11", "rate": 50.0, "mrp": 100.0, "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 200.0, "purchase_rate": 50.0, "net_rate": 50.0, "pp": 50.0},
            # Expiring in 75 days (2027-03-13): 4 strips = 40 loose, MRP=50 -> mrp_value=200.0
            {"item_id": i_multi, "pack_size": "10", "pay_qty": 4, "free_qty": 0, "batch_no": "ACT90", "expiry": "2027-03-13", "rate": 25.0, "mrp": 50.0, "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 100.0, "purchase_rate": 25.0, "net_rate": 25.0, "pp": 25.0},
            # OK (2027-06-26): 1 strip = 10 loose, MRP=90 -> mrp_value=90.0
            {"item_id": i_ok, "pack_size": "10", "pay_qty": 1, "free_qty": 0, "batch_no": "ACTOK", "expiry": "2027-06-26", "rate": 45.0, "mrp": 90.0, "discount": 0.0, "gst_percent": 0.0, "gst_amount": 0.0, "amount": 45.0, "purchase_rate": 45.0, "net_rate": 45.0, "pp": 45.0},
        ],
    )
    # Give sup_no_phone a balance too (zero-item purchase or ledger opening)
    sup_no_phone_lid = SupplierDAO.get_ledger_id(sup_no_phone)
    LedgerDAO.add_transaction(
        {"ledger_id": sup_no_phone_lid, "transaction_date": "2026-12-01", "transaction_time": "10:00", "voucher_type": "Opening", "voucher_no": "OP-1", "description": "Bal", "debit": 0.0, "credit": 50.0}
    )
    for cid, amt in ((cust_with_phone, 300.0), (cust_no_phone, 150.0)):
        LedgerDAO.add_transaction(
            {"ledger_id": CustomerDAO.get_ledger_id(cid), "transaction_date": "2026-12-10", "transaction_time": "11:00", "voucher_type": "Sale", "voucher_no": f"CS-{cid}", "description": "Credit", "debit": amt, "credit": 0.0}
        )

    snap = build_owner_snapshot(db_path=db_path, today=today)

    # Stock batch flags & mrp_value
    by_batch = {b["batch_no"]: b for b in snap["stock"]}
    assert by_batch["EXP1"]["is_expired"] is True
    assert by_batch["EXP1"]["is_low_stock"] is False
    assert by_batch["EXP1"]["mrp_value"] == 200.0

    assert by_batch["EXP2"]["is_expired"] is True
    assert by_batch["EXP2"]["is_low_stock"] is False
    assert by_batch["EXP2"]["mrp_value"] == 1000.0

    assert by_batch["ACT30"]["is_expired"] is False
    assert by_batch["ACT30"]["is_low_stock"] is True
    assert by_batch["ACT30"]["mrp_value"] == 180.0

    assert by_batch["ACT60"]["is_low_stock"] is False
    assert by_batch["ACT90"]["is_low_stock"] is False
    assert by_batch["ACTOK"]["is_low_stock"] is False

    # Summary & alerts match exactly
    assert snap["summary"]["low_stock_count"] == 1
    assert snap["summary"]["expired_count"] == 2
    assert snap["summary"]["expiring_30_count"] == 1
    assert snap["summary"]["expiring_60_count"] == 2
    assert snap["summary"]["expiring_90_count"] == 3
    assert snap["summary"]["total_stock_value_mrp"] == 2070.0  # 200+1000+180+400+200+90

    alerts = snap["alerts"]
    assert alerts["counts"] == {
        "expired": 2,
        "expiring_30": 1,
        "expiring_60": 1,
        "expiring_90": 1,
        "expiring_60_cum": 2,
        "expiring_90_cum": 3,
        "low_stock": 1,
    }
    assert alerts["values"] == {
        "expired_mrp": 1200.0,
        "expiring_30_mrp": 180.0,
        "expiring_60_mrp": 400.0,
        "expiring_90_mrp": 200.0,
    }
    assert len(alerts["low_stock"]) == 1
    assert alerts["low_stock"][0] == {
        "item_id": i_mixed,
        "item_name": "MIXED LOW",
        "company_name": "ALERT PHARMA",
        "batch_no": "ACT30",
        "expiry": "2027-01-17",
        "qty": 15.0,
        "reorder_level": 50,
        "mrp": 120.0,
        "mrp_value": 180.0,
        "active_batches": 1,
    }
    assert [a["batch_no"] for a in alerts["expired"]] == ["EXP2", "EXP1"]
    assert [a["days_to_expiry"] for a in alerts["expired"]] == [-30, -27]

    # Phone pass-through: exact trimmed string from DB, "" when missing (never guessed)
    cust_map = {c["name"]: c["phone"] for c in snap["outstanding"]["customers"]}
    assert cust_map == {"CUST PHONE": "9890011223", "CUST NO PHONE": ""}
    sup_map = {s["name"]: s["phone"] for s in snap["outstanding"]["suppliers"]}
    assert sup_map == {"SUP WITH PHONE": "9822112233", "SUP NO PHONE": ""}


def test_snapshot_reports_sales_top10_gst_split_and_trial_balance_untouched(
    tmp_path, monkeypatch
):
    """Hand-calculated proof: 30d sales, month % change, top-10 items, GST split + CN/DN + legacy, TB untouched."""
    from database.gst_report_dao import GSTReportDAO
    from database.trial_balance_dao import TrialBalanceDAO

    db_path = tmp_path / "reports_gst.db"
    monkeypatch.setenv("PHARMACY_DB", str(db_path))
    monkeypatch.setenv(
        "PHARMACY_TEST_PROTECTED_DB", str(Path("data/pharmacy.db").resolve())
    )
    monkeypatch.setenv("PHARMACY_TEST_SAFE_DB", str(db_path))
    init_database()
    ensure_system_ledgers()
    create_financial_year("2026-2027", "2026-04-01", "2027-03-31", activate=True)
    # Seed a test drug licence explicitly (pharmacy_a6_receipt no longer hardcodes a default)
    from database.settings_dao import SettingsDAO
    SettingsDAO.set("shop_licence", "TEST-DL-20B-21B")

    comp_id = CompanyDAO.insert("REP PHARMA", "RP")
    unit_id = UnitDAO.insert("TAB")
    sup_id = SupplierDAO.insert("GST SUP", city="Pune", contact_no="9988776655")
    walkin_id = CustomerDAO.get_or_create_walkin()

    # 12 items to test top-10 truncation
    item_ids = [
        ItemDAO.insert(f"MED {idx:02d}", unit_id=unit_id, company_id=comp_id, pack_size="10", reorder_stock_level=0)
        for idx in range(1, 13)
    ]

    # Purchase 1 (Dec 2026, recorded GST split): Taxable=1000, CGST=60, SGST=60, IGST=0 (total=1120)
    PurchaseDAO.insert_invoice(
        voucher_no="PV-DEC-REC",
        voucher_date="2026-12-05",
        voucher_time="10:00",
        purchase_type="Credit",
        supplier_id=sup_id,
        invoice_no="P-REC-1",
        invoice_date="2026-12-05",
        invoice_net_amount=1120.0,
        bill_discount=0.0,
        due_date="2027-01-05",
        total_amount=1000.0,
        gst_amount=120.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=0.0,
        round_off=0.0,
        net_amount=1120.0,
        remarks="",
        taxable_amount=1000.0,
        cgst_amount=60.0,
        sgst_amount=60.0,
        igst_amount=0.0,
        record_gst_split=True,
        items=[
            {
                "item_id": iid,
                "pack_size": "10",
                "pay_qty": 10,
                "free_qty": 0,
                "batch_no": f"B-{idx}",
                "expiry": "12/28",
                "rate": 10.0,
                "mrp": 20.0,
                "discount": 0.0,
                "gst_percent": 12.0,
                "gst_amount": 10.0 if idx < 12 else 10.0,
                "amount": 93.33,
                "purchase_rate": 10.0,
                "net_rate": 10.0,
                "pp": 10.0,
                "taxable_amount": 83.33 if idx < 12 else 83.37,
                "cgst_amount": 5.0,
                "sgst_amount": 5.0,
                "igst_amount": 0.0,
            }
            for idx, iid in enumerate(item_ids, start=1)
        ],
    )

    # Purchase 2 (Dec 2026, legacy UNSPLIT GST — cgst/sgst/igst NULL! MUST NOT enter tax totals)
    PurchaseDAO.insert_invoice(
        voucher_no="PV-DEC-LEG",
        voucher_date="2026-12-06",
        voucher_time="10:00",
        purchase_type="Cash",
        supplier_id=sup_id,
        invoice_no="P-LEG-1",
        invoice_date="2026-12-06",
        invoice_net_amount=560.0,
        bill_discount=0.0,
        due_date="",
        total_amount=500.0,
        gst_amount=60.0,
        debit_note_amount=0.0,
        other_amount=0.0,
        paid_amount=560.0,
        round_off=0.0,
        net_amount=560.0,
        remarks="",
        record_gst_split=False,
        items=[
            {
                "item_id": item_ids[0],
                "pack_size": "10",
                "pay_qty": 1,
                "free_qty": 0,
                "batch_no": "B-LEG",
                "expiry": "12/28",
                "rate": 500.0,
                "mrp": 600.0,
                "discount": 0.0,
                "gst_percent": 12.0,
                "gst_amount": 60.0,
                "amount": 560.0,
                "purchase_rate": 500.0,
                "net_rate": 500.0,
                "pp": 500.0,
            }
        ],
    )

    batches = [StockDAO.get_stock_batches_for_item(iid)[0] for iid in item_ids]

    # Last month (Nov 2026): 1 legacy sale bill (no GST recorded) = 1000.0
    SalesDAO.insert_invoice(
        bill_no="S-NOV-LEG",
        sale_date="2026-11-29",
        sale_time="12:00",
        sale_type="Cash",
        customer_id=walkin_id,
        patient_name="NOV PAT",
        doctor_id=None,
        discount=0.0,
        paid_amount=1000.0,
        total_amount=1000.0,
        round_off=0.0,
        net_amount=1000.0,
        remarks="",
        items=[
            {"item_id": item_ids[0], "stock_batch_id": batches[0]["id"], "pack_size": "10", "location": "", "batch_no": batches[0]["batch_no"], "expiry": "12/28", "mrp": 20.0, "sale_qty": 1.0, "discount_amount": 0.0, "amount": 1000.0}
        ],
    )

    # Current month (Dec 2026):
    # - Sale 1 (2026-12-10, recorded GST): 12 items with amounts 120, 110, ..., 10 (sum=780)
    #   Taxable=696.43, CGST=41.79, SGST=41.78, IGST=0.0, total_gst=83.57, net=780.0
    sale_items_12 = []
    for rank_idx, (iid, b) in enumerate(zip(item_ids, batches), start=1):
        amt = float(rank_idx * 10)  # MED 12 = 120 (highest), MED 01 = 10 (lowest)
        sale_items_12.append(
            {
                "item_id": iid,
                "stock_batch_id": b["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": b["batch_no"],
                "expiry": "12/28",
                "mrp": 20.0,
                "sale_qty": float(rank_idx),
                "discount_amount": 0.0,
                "amount": amt,
                "gst_percent": 12.0,
                "taxable_amount": round(amt / 1.12, 2),
                "cgst_amount": round((amt - amt / 1.12) / 2, 2),
                "sgst_amount": round((amt - amt / 1.12) / 2, 2),
                "igst_amount": 0.0,
            }
        )
    SalesDAO.insert_invoice(
        bill_no="S-DEC-REC-1",
        sale_date="2026-12-10",
        sale_time="11:00",
        sale_type="Cash",
        customer_id=walkin_id,
        patient_name="DEC P1",
        doctor_id=None,
        discount=0.0,
        paid_amount=780.0,
        total_amount=780.0,
        round_off=0.0,
        net_amount=780.0,
        remarks="",
        taxable_amount=696.43,
        cgst_amount=41.79,
        sgst_amount=41.78,
        igst_amount=0.0,
        total_gst_amount=83.57,
        items=sale_items_12,
    )

    # - Sale 2 (2026-12-20, recorded IGST interstate): Taxable=400, IGST=72 (total=472)
    SalesDAO.insert_invoice(
        bill_no="S-DEC-REC-2",
        sale_date="2026-12-20",
        sale_time="15:00",
        sale_type="Cash",
        customer_id=walkin_id,
        patient_name="DEC P2",
        doctor_id=None,
        discount=0.0,
        paid_amount=472.0,
        total_amount=472.0,
        round_off=0.0,
        net_amount=472.0,
        remarks="",
        taxable_amount=400.0,
        cgst_amount=0.0,
        sgst_amount=0.0,
        igst_amount=72.0,
        total_gst_amount=72.0,
        items=[
            {
                "item_id": item_ids[11],
                "stock_batch_id": batches[11]["id"],
                "pack_size": "10",
                "location": "",
                "batch_no": batches[11]["batch_no"],
                "expiry": "12/28",
                "mrp": 20.0,
                "sale_qty": 2.0,
                "discount_amount": 0.0,
                "amount": 472.0,
                "gst_percent": 18.0,
                "taxable_amount": 400.0,
                "cgst_amount": 0.0,
                "sgst_amount": 0.0,
                "igst_amount": 72.0,
            }
        ],
    )

    # - Sale 3 (2026-12-28, legacy UNRECORDED GST): 248.0 -> total Dec sales = 780 + 472 + 248 = 1500.0
    SalesDAO.insert_invoice(
        bill_no="S-DEC-LEG",
        sale_date="2026-12-28",
        sale_time="18:00",
        sale_type="Cash",
        customer_id=walkin_id,
        patient_name="DEC LEG",
        doctor_id=None,
        discount=0.0,
        paid_amount=248.0,
        total_amount=248.0,
        round_off=0.0,
        net_amount=248.0,
        remarks="",
        items=[
            {"item_id": item_ids[0], "stock_batch_id": batches[0]["id"], "pack_size": "10", "location": "", "batch_no": batches[0]["batch_no"], "expiry": "12/28", "mrp": 20.0, "sale_qty": 1.0, "discount_amount": 0.0, "amount": 248.0}
        ],
    )

    # Recorded Credit Note (Dec 2026): reverses CGST=5.0, SGST=5.0, IGST=0.0
    # Recorded Debit Note (Dec 2026): reverses CGST=2.0, SGST=2.0, IGST=0.0
    # Legacy Credit Note (Dec 2026): taxable_amount NULL (MUST NOT affect totals)
    # Simulate true legacy pre-GST sales rows (SalesDAO auto-fills taxable_amount on insert)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """UPDATE sales_invoices
               SET taxable_amount = NULL, cgst_amount = NULL, sgst_amount = NULL,
                   igst_amount = NULL, total_gst_amount = NULL
               WHERE bill_no IN ('S-NOV-LEG', 'S-DEC-LEG')"""
        )
        conn.execute(
            """UPDATE sales_invoice_items
               SET taxable_amount = NULL, cgst_amount = NULL, sgst_amount = NULL,
                   igst_amount = NULL
               WHERE sales_invoice_id IN (
                   SELECT id FROM sales_invoices WHERE bill_no IN ('S-NOV-LEG', 'S-DEC-LEG')
               )"""
        )
        conn.execute(
            """INSERT INTO credit_notes (voucher_no, voucher_date, voucher_time, cn_date, cn_type, customer_id, total_amount, ledger_amount, remarks, added_to_ledger, taxable_amount, cgst_amount, sgst_amount, igst_amount, total_gst_amount)
               VALUES ('CN-REC-1', '2026-12-22', '12:00', '2026-12-22', 'Return', ?, 110.0, 110.0, '', 0, 100.0, 5.0, 5.0, 0.0, 10.0)""",
            (walkin_id,),
        )
        cn_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            """INSERT INTO credit_note_items (credit_note_id, item_id, stock_batch_id, batch_no, expiry, pack_size, rate, mrp, return_qty, less_amount, amount, gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
               VALUES (?, ?, ?, 'B-12', '12/28', '10', 100.0, 20.0, 1.0, 0.0, 110.0, 10.0, 100.0, 5.0, 5.0, 0.0)""",
            (cn_id, item_ids[11], batches[11]["id"]),
        )
        conn.execute(
            """INSERT INTO credit_notes (voucher_no, voucher_date, voucher_time, cn_date, cn_type, customer_id, total_amount, ledger_amount, remarks, added_to_ledger)
               VALUES ('CN-LEG-1', '2026-12-23', '12:00', '2026-12-23', 'Return', ?, 50.0, 50.0, '', 0)""",
            (walkin_id,),
        )
        conn.execute(
            """INSERT INTO debit_notes (voucher_no, voucher_date, voucher_time, dn_date, dn_type, supplier_id, total_amount, ledger_amount, remarks, added_to_ledger, taxable_amount, cgst_amount, sgst_amount, igst_amount, total_gst_amount)
               VALUES ('DN-REC-1', '2026-12-24', '12:00', '2026-12-24', 'Return', ?, 44.0, 44.0, '', 0, 40.0, 2.0, 2.0, 0.0, 4.0)""",
            (sup_id,),
        )
        dn_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            """INSERT INTO debit_note_items (debit_note_id, item_id, stock_batch_id, batch_no, expiry, pack_size, rate, mrp, return_qty, less_amount, amount, gst_percent, taxable_amount, cgst_amount, sgst_amount, igst_amount)
               VALUES (?, ?, ?, 'B-1', '12/28', '10', 40.0, 20.0, 1.0, 0.0, 44.0, 10.0, 40.0, 2.0, 2.0, 0.0)""",
            (dn_id, item_ids[0], batches[0]["id"]),
        )
        conn.commit()
    finally:
        conn.close()

    tb_before = TrialBalanceDAO.get_totals()
    assert TrialBalanceDAO.verify_balanced() is True

    snap = build_owner_snapshot(db_path=db_path, today="2026-12-28")

    # Trial balance completely untouched by read-only snapshot
    tb_after = TrialBalanceDAO.get_totals()
    assert tb_after == tb_before
    assert TrialBalanceDAO.verify_balanced() is True

    rep = snap["reports"]

    # 30-day daily sales ends on 2026-12-28 (starts 2026-11-29)
    d30 = rep["daily_sales_30d"]
    assert len(d30) == 30
    assert d30[0] == {"date": "2026-11-29", "sales_total": 1000.0, "bills_count": 1}
    assert d30[-1] == {"date": "2026-12-28", "sales_total": 248.0, "bills_count": 1}
    dmap = {d["date"]: d for d in d30}
    assert dmap["2026-12-10"] == {"date": "2026-12-10", "sales_total": 780.0, "bills_count": 1}
    assert dmap["2026-12-20"] == {"date": "2026-12-20", "sales_total": 472.0, "bills_count": 1}
    assert dmap["2026-12-15"] == {"date": "2026-12-15", "sales_total": 0.0, "bills_count": 0}

    # Month comparison: Dec 1500.0 (3 bills) vs Nov 1000.0 (1 bill) -> +50.0%
    assert rep["month_comparison"] == {
        "current_month_label": "Dec 2026",
        "last_month_label": "Nov 2026",
        "current_month_sales": 1500.0,
        "last_month_sales": 1000.0,
        "current_month_bills": 3,
        "last_month_bills": 1,
        "pct_change": 50.0,
    }

    # Top 10 items in Dec 2026: MED 12 (120+472=592) #1, MED 01 (10+248=258) #2, MED 11 (110) #3 ... MED 04 (40) #10
    top10 = rep["top_items_month"]
    assert len(top10) == 10
    assert top10[0]["item_name"] == "MED 12"
    assert top10[0]["amount"] == 592.0
    assert top10[0]["qty"] == 14.0
    assert top10[1]["item_name"] == "MED 01"
    assert top10[1]["amount"] == 258.0
    assert top10[2]["item_name"] == "MED 11"
    assert top10[2]["amount"] == 110.0
    assert top10[9]["item_name"] == "MED 04"
    assert top10[9]["amount"] == 40.0

    # Hand-calculated GST for Dec 2026:
    # Output = Sales (41.79, 41.78, 72.00) - CN (5.00, 5.00, 0.00) = (36.79, 36.78, 72.00; total=145.57)
    # Input  = Pur   (60.00, 60.00, 0.00)  - DN (2.00, 2.00, 0.00)  = (58.00, 58.00, 0.00; total=116.00)
    # Net    = Output - Input = (-21.21, -21.22, 72.00; total=29.57)
    dec_gst = rep["gst_summary"]["current_month"]
    assert dec_gst == {
        "label": "Dec 2026",
        "output_gst": {"cgst": 36.79, "sgst": 36.78, "igst": 72.0, "total": 145.57},
        "input_gst": {"cgst": 58.0, "sgst": 58.0, "igst": 0.0, "total": 116.0},
        "net_payable": {"cgst": -21.21, "sgst": -21.22, "igst": 72.0, "total": 29.57},
        "sales_bill_count": 2,
        "purchase_bill_count": 1,
        "sales_gst_not_recorded_count": 1,
        "purchase_gst_not_recorded_count": 1,
    }

    # Cross-check directly against GSTReportDAO.get_full_gst_report()
    full_gst = GSTReportDAO.get_full_gst_report(
        from_date="2026-12-01", to_date="2026-12-28"
    )
    assert dec_gst["net_payable"]["cgst"] == full_gst["net_payable"]["cgst"]
    assert dec_gst["net_payable"]["sgst"] == full_gst["net_payable"]["sgst"]
    assert dec_gst["net_payable"]["igst"] == full_gst["net_payable"]["igst"]
    # Owner snapshot strictly excludes unsplit legacy purchase GST from totals
    # so cgst + sgst + igst == total; GSTReportDAO also exposes unsplit_input_gst separately.
    assert full_gst["net_payable"]["unsplit_input_gst"] == 60.0
    assert dec_gst["net_payable"]["total"] == round(
        full_gst["net_payable"]["total"] + full_gst["net_payable"]["unsplit_input_gst"], 2
    )
    assert dec_gst["sales_gst_not_recorded_count"] == full_gst["sales"]["legacy_unrecorded"]["bill_count"]
    assert dec_gst["purchase_gst_not_recorded_count"] == full_gst["purchase"]["summary"]["unsplit_bills_count"]

    # Last month (Nov 2026): 1 legacy sale bill, 0 recorded GST
    nov_gst = rep["gst_summary"]["last_month"]
    assert nov_gst == {
        "label": "Nov 2026",
        "output_gst": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0},
        "input_gst": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0},
        "net_payable": {"cgst": 0.0, "sgst": 0.0, "igst": 0.0, "total": 0.0},
        "sales_bill_count": 0,
        "purchase_bill_count": 0,
        "sales_gst_not_recorded_count": 1,
        "purchase_gst_not_recorded_count": 0,
    }

    # Also prove pct_change is None when last month has zero sales
    snap_jan = build_owner_snapshot(db_path=db_path, today="2026-11-30")
    assert snap_jan["reports"]["month_comparison"]["last_month_sales"] == 0.0
    assert snap_jan["reports"]["month_comparison"]["pct_change"] is None

