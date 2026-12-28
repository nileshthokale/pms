"""Comprehensive tests for incremental Pharma-WINNER .sql import."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from database import auth, financial_year
from database.account_roles import (
    ROLE_CASH,
    ROLE_PURCHASE,
    ROLE_SALES,
    ensure_system_ledgers,
)
from database.company_dao import CompanyDAO
from database.connection import get_connection, init_database
from database.credit_note_dao import CreditNoteDAO
from database.customer_dao import CustomerDAO
from database.debit_note_dao import DebitNoteDAO
from database.incremental_sql_import import (
    IncrementalImportError,
    analyze_incremental_sql,
    apply_incremental_sql,
    fix_imported_walkin_bill_numbers,
)
from database.item_dao import ItemDAO
from database.ledger_dao import LedgerDAO
from database.purchase_dao import PurchaseDAO
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.stock_dao import StockDAO
from database.supplier_dao import SupplierDAO
from database.trial_balance_dao import TrialBalanceDAO
from database.unit_dao import UnitDAO


REPO_ROOT = Path(__file__).resolve().parent.parent
PROD_DB_PATH = REPO_ROOT / "data" / "pharmacy.db"
REAL_SQL_PATH = REPO_ROOT / "PharmaWinner202612281203.sql"


def _file_fingerprint(path: Path) -> tuple[int, float, str]:
    st = path.stat()
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return st.st_size, st.st_mtime, h.hexdigest()


def _db_table_counts(db_path: Path) -> dict[str, int]:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    finally:
        conn.close()


def _build_synthetic_sql(path: Path) -> Path:
    """Create a realistic Pharma-WINNER .sql fixture covering all incremental rules."""
    sql = """
CREATE TABLE `acyear` (
  `ID` int(11) NOT NULL,
  `FromDate` datetime DEFAULT NULL,
  `ToDate` datetime DEFAULT NULL,
  `FinancialYear` varchar(20) DEFAULT NULL,
  `AcClosed` char(1) DEFAULT NULL,
  `FromYear` int(11) DEFAULT NULL,
  `ToYear` int(11) DEFAULT NULL
);
CREATE TABLE `companymst` (
  `ID` int(11),
  `CompanyName` varchar(100),
  `ShortName` varchar(20)
);
CREATE TABLE `unitmst` (
  `ID` int(11),
  `ItemUnit` varchar(30)
);
CREATE TABLE `drugmst` (
  `ID` int(11),
  `DrugName` varchar(100)
);
CREATE TABLE `doctormst` (
  `ID` int(11),
  `DoctorName` varchar(100),
  `Specality` varchar(50),
  `City` varchar(50),
  `PhoneNo` varchar(20)
);
CREATE TABLE `pathymst` (
  `ID` int(11),
  `Pathy` varchar(50)
);
CREATE TABLE `statemst` (
  `ID` int(11),
  `State` varchar(50)
);
CREATE TABLE `gpmst` (
  `ID` int(11),
  `SGpHead` varchar(60),
  `GpID` int(11),
  `NGpID` int(11),
  `AdminCreated` char(1)
);
CREATE TABLE `ledger` (
  `ID` int(11),
  `LedHead` varchar(100),
  `SGpID` int(11),
  `AdminCreated` char(1),
  `OpeningBal` double
);
CREATE TABLE `sundaryinfo` (
  `ID` int(11),
  `LedID` int(11),
  `SalesTaxNo` varchar(30),
  `VATorTIN` varchar(30),
  `DiscountPer` double,
  `CreditLimit` double,
  `CreditPeriod` int(11),
  `Address` varchar(200),
  `City` varchar(50),
  `StateID` int(11),
  `ContactPerson` varchar(80),
  `ContactNo` varchar(30)
);
CREATE TABLE `itemmst` (
  `ID` int(11),
  `ItemName` varchar(100),
  `UnitID` int(11),
  `PathyID` int(11),
  `CompanyID` int(11),
  `PackSize` varchar(20),
  `DiscountPer` double,
  `ReorderStockLevel` int(11),
  `Rate` double,
  `MRP` double,
  `TaxID` varchar(40),
  `Location` varchar(50),
  `SheduledID` varchar(20),
  `SellLoose` char(1),
  `BillCompulsory` char(1),
  `DPCO` char(1)
);
CREATE TABLE `itemdrugs` (
  `ID` int(11),
  `ItemID` int(11),
  `DrugID` int(11),
  `Power` varchar(30)
);
CREATE TABLE `invoicevhheader` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhType` varchar(20),
  `VhNo` int(11),
  `VhDate` datetime,
  `VhTime` varchar(20),
  `VhNarration` varchar(200),
  `VhAmount` double,
  `SuppID` int(11),
  `InvoiceNo` varchar(40),
  `InvoiceDate` datetime,
  `DueDate` datetime,
  `GrossAmount` double,
  `DiscountEntered` char(1),
  `DiscountPer` double,
  `DiscountAmt` double,
  `RoundOff` double,
  `LessDNAmount` double,
  `AddCNAmount` double,
  `AddTaxAmount` double,
  `PaidAmount` double
);
CREATE TABLE `invoiceitemdetail` (
  `ID` int(11),
  `VhID` int(11),
  `ItemID` int(11),
  `BatchNo` varchar(40),
  `PackSize` varchar(20),
  `ExpiryDate` datetime,
  `PayPackQty` double,
  `FreePackQty` double,
  `RcvdPackQty` double,
  `TotalLooseQty` double,
  `Rate` double,
  `MRP` double,
  `DiscEntered` char(1),
  `DiscPer` double,
  `DiscAmt` double,
  `Amount` double,
  `TaxPer` double,
  `TaxAmt` double,
  `PurRate` double,
  `NetRate` double,
  `SaleRate` double,
  `ChallanID` int(11)
);
CREATE TABLE `invoicevhdetail` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhDate` datetime,
  `VhID` int(11),
  `TrnType` varchar(5),
  `LedID` int(11),
  `LedAmount` double,
  `LedNarration` varchar(150)
);
CREATE TABLE `salesvhheader` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhType` varchar(20),
  `VhNo` int(11),
  `VhDate` datetime,
  `VhTime` varchar(20),
  `VhNarration` varchar(200),
  `VhAmount` double,
  `BillNo` int(11),
  `CustID` int(11),
  `PatientName` varchar(100),
  `PatientAddress` varchar(150),
  `PatientPhone` varchar(30),
  `DoctID` int(11),
  `GrossAmount` double,
  `DiscountEntered` char(1),
  `DiscountPer` double,
  `DiscountAmt` double,
  `RoundOff` double,
  `AddDNAmount` double,
  `LessCNAmount` double,
  `PaidAmount` double
);
CREATE TABLE `salesitemdetail` (
  `ID` int(11),
  `VhID` int(11),
  `ItemID` int(11),
  `PackSize` varchar(20),
  `BatchNo` varchar(40),
  `ExpiryDate` datetime,
  `MRP` double,
  `SalesQty` double,
  `SalesRate` double,
  `NetSalesRate` double,
  `DiscEntered` char(1),
  `DiscPer` double,
  `DiscAmt` double,
  `Amount` double,
  `TaxPer` double,
  `TaxableAmt` double,
  `CGST` double,
  `SGST` double,
  `IGST` double
);
CREATE TABLE `salesvhdetail` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhDate` datetime,
  `VhID` int(11),
  `TrnType` varchar(5),
  `LedID` int(11),
  `LedAmount` double,
  `LedNarration` varchar(150)
);
CREATE TABLE `creditnotevhheader` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhType` varchar(20),
  `VhNo` int(11),
  `VhDate` datetime,
  `VhTime` varchar(20),
  `VhNarration` varchar(200),
  `VhAmount` double,
  `LedID` int(11),
  `DiscountEntered` char(1),
  `DiscountPer` double,
  `DiscountAmt` double,
  `CNDate` datetime,
  `CNType` varchar(20),
  `AddedToLedger` char(1)
);
CREATE TABLE `creditnoteitemdetail` (
  `ID` int(11),
  `VhID` int(11),
  `ReasonID` int(11),
  `PriceFactor` double,
  `ItemID` int(11),
  `BatchNo` varchar(40),
  `PackSize` varchar(20),
  `ExpiryDate` datetime,
  `Qty` double,
  `FreeQty` double,
  `TotQty` double,
  `MRP` double,
  `Rate` double,
  `CNRate` double,
  `NetCNRate` double,
  `DiscEntered` char(1),
  `DiscPer` double,
  `DiscAmt` double,
  `Amount` double
);
CREATE TABLE `creditnotevhdetail` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhDate` datetime,
  `VhID` int(11),
  `TrnType` varchar(5),
  `LedID` int(11),
  `LedAmount` double,
  `LedNarration` varchar(150)
);
CREATE TABLE `debitnotevhheader` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhType` varchar(20),
  `VhNo` int(11),
  `VhDate` datetime,
  `VhTime` varchar(20),
  `VhNarration` varchar(200),
  `VhAmount` double,
  `LedID` int(11),
  `DiscountEntered` char(1),
  `DiscountPer` double,
  `DiscountAmt` double,
  `DNDate` datetime,
  `DNType` varchar(20),
  `AddedToLedger` char(1)
);
CREATE TABLE `debitnoteitemdetail` (
  `ID` int(11),
  `VhID` int(11),
  `ReasonID` int(11),
  `PriceFactor` double,
  `ItemID` int(11),
  `BatchNo` varchar(40),
  `PackSize` varchar(20),
  `ExpiryDate` datetime,
  `Qty` double,
  `FreeQty` double,
  `TotQty` double,
  `MRP` double,
  `Rate` double,
  `DNRate` double,
  `NetDNRate` double,
  `DiscEntered` char(1),
  `DiscPer` double,
  `DiscAmt` double,
  `Amount` double
);
CREATE TABLE `debitnotevhdetail` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhDate` datetime,
  `VhID` int(11),
  `TrnType` varchar(5),
  `LedID` int(11),
  `LedAmount` double,
  `LedNarration` varchar(150)
);
CREATE TABLE `receiptvhheader` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhType` varchar(20),
  `VhNo` int(11),
  `VhDate` datetime,
  `VhTime` varchar(20),
  `VhNarration` varchar(200),
  `VhAmount` double,
  `LedID` int(11),
  `CashBankID` int(11)
);
CREATE TABLE `receiptvhdetail` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhDate` datetime,
  `VhID` int(11),
  `TrnType` varchar(5),
  `LedID` int(11),
  `LedAmount` double,
  `LedNarration` varchar(150)
);
CREATE TABLE `paymentvhheader` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhType` varchar(20),
  `VhNo` int(11),
  `VhDate` datetime,
  `VhTime` varchar(20),
  `VhNarration` varchar(200),
  `VhAmount` double,
  `LedID` int(11),
  `CashBankID` int(11),
  `PaymentRefNo` varchar(50)
);
CREATE TABLE `paymentvhdetail` (
  `ID` int(11),
  `AcYearID` int(11),
  `VhDate` datetime,
  `VhID` int(11),
  `TrnType` varchar(5),
  `LedID` int(11),
  `LedAmount` double,
  `LedNarration` varchar(150)
);
CREATE TABLE `stockadjusted` (
  `ID` int(11),
  `AcYearID` int(11),
  `AdjustedDate` datetime,
  `ItemID` int(11),
  `BatchNo` varchar(40),
  `ExpiryDate` datetime,
  `AdjustedQty` double,
  `MRP` double,
  `Rate` double,
  `PackSize` varchar(20),
  `TaxPer` double,
  `TaxAmt` double,
  `NetRate` double
);

INSERT INTO `acyear` VALUES (13,'2026-04-01','2027-03-31','2026-2027','N',2026,2027);
INSERT INTO `companymst` VALUES (1,'Cipla Ltd','CIP'),(2,'Sun Pharma','SUN');
INSERT INTO `unitmst` VALUES (1,'Strip'),(2,'Bottle');
INSERT INTO `drugmst` VALUES (1,'Paracetamol');
INSERT INTO `doctormst` VALUES (1,'DR. SHARMA','MD','Pune','9811111111');
INSERT INTO `pathymst` VALUES (1,'Allopathy');
INSERT INTO `statemst` VALUES (1,'MAHARASHTRA');
INSERT INTO `gpmst` VALUES (1,'SUNDRY DEBTORS',1,1,'Y'),(2,'SUNDRY CREDITORS',2,2,'Y'),(3,'CASH IN HAND',3,3,'Y'),(4,'SALES ACCOUNTS',4,4,'Y'),(5,'PURCHASE ACCOUNTS',5,5,'Y');

-- Ledgers:
-- 1 = Cash in Hand, 2 = Sales Account, 3 = Purchase Account
-- 7 = WALKIN, 10 = MATCHED CUST (exact name+phone match), 11 = AMBIG CUST (duplicate name in DB),
-- 12 = BRAND NEW CUST (new master), 20 = MATCHED SUPPLIER (exact name+phone)
INSERT INTO `ledger` VALUES (1,'Cash-in-Hand',3,'Y',0),(2,'Sales Account',4,'Y',0),(3,'Purchase Account',5,'Y',0),(7,'WALKIN',1,'Y',0),(10,'Ramesh Patil',1,'N',0),(11,'Duplicate Sharma',1,'N',0),(12,'Meera Deshmukh',1,'N',0),(20,'Apex Distributors',2,'N',0);

INSERT INTO `sundaryinfo` VALUES (1,10,'','',0,0,0,'MG Road','Pune',1,'Ramesh','9822001122'),(2,11,'','',0,0,0,'Station Rd','Pune',1,'Dup',''),(3,12,'','',0,0,0,'FC Road','Pune',1,'Meera','9899887766'),(4,20,'27AABCA1234A1Z5','',0,0,0,'MIDC','Pune',1,'Apex','9823009900');

-- Items:
-- 1 = DOLO 650 (existing in PMS)
-- 2 = NEW SYRUP 100ML (new item master)
INSERT INTO `itemmst` VALUES (1,'DOLO 650',1,1,1,'10',0,5,20,30,'12','A1','N','Y','N','N'),(2,'NEW SYRUP 100ML',2,1,2,'1',0,2,80,100,'12','B2','N','N','N','N');

-- Purchases:
-- ID 10 <= existing (duplicate voucher 2026-2027-Credit-10) -> SKIP
-- ID 11 > cutoff (2026-11-30) with PayPackQty=2, FreePackQty=1 (pack 10 => +30 loose) + 12% GST
INSERT INTO `invoicevhheader` VALUES (10,13,'Credit',10,'2026-11-28','10:00 AM','Old purchase',1000,20,'INV-10','2026-11-28','2026-12-28',1000,'N',0,0,0,0,0,0,0),(11,13,'Credit',11,'2026-11-30','11:15 AM','New incremental purchase',224,20,'INV-11','2026-11-30','2026-12-30',200,'N',0,0,0,0,0,24,0);
INSERT INTO `invoiceitemdetail` VALUES (100,10,1,'B-OLD','10','2027-12-31',5,0,5,50,200,300,'N',0,0,1000,0,0,200,200,300,0),(101,11,1,'B-PUR-NEW','10','2028-06-30',2,1,3,30,100,150,'N',0,0,200,12,24,66.67,74.67,150,0);
INSERT INTO `invoicevhdetail` VALUES (1,13,'2026-11-28',10,'DR',3,1000,'Pur'),(2,13,'2026-11-28',10,'CR',20,1000,'Supp'),(3,13,'2026-11-30',11,'DR',3,224,'New Purchase'),(4,13,'2026-11-30',11,'CR',20,224,'Apex Distributors');

-- Stock adjustments:
-- ID 1 on 2026-11-29 (cutoff date) -> SKIP
-- ID 2 on 2026-12-01 (> cutoff date) -> APPLY (+5 on NEW SYRUP 100ML batch SYP-1)
INSERT INTO `stockadjusted` VALUES (1,13,'2026-11-29',1,'B-EXIST-EARLY','2027-06-30',10,30,20,'10',12,0,20),(2,13,'2026-12-01',2,'SYP-1','2027-12-31',5,100,80,'1',12,0,80);

-- Sales:
-- ID 1001: BillNo 2343 (2026-11-28) -> SKIP (<= 2344)
-- ID 1002: BillNo 2344 (2026-11-29) -> SKIP (<= 2344)
-- ID 1003: BillNo 2345 (2026-11-29 afternoon on cutoff date, matched customer 10, exact batch B-EXIST-EARLY qty 4) -> IMPORT
-- ID 1004: BillNo 2346 (2026-11-30, new customer 12, explicit GST split 12% on item 1 batch B-EXIST-LATE qty 5) -> IMPORT
-- ID 1005: BillNo 2347 (2026-12-01, missing batch B-NO-EXIST qty 3 -> FEFO fallback from remaining B-EXIST-EARLY/B-EXIST-LATE/B-PUR-NEW, NULL GST legacy bill) -> IMPORT
-- ID 1006: BillNo 2348 (2026-12-01, AMBIGUOUS customer 11) -> SKIP safely without guessing!
INSERT INTO `salesvhheader` VALUES (1001,13,'Cash',2343,'2026-11-28','10:00 AM','',30,2343,7,'WALKIN','','',1,30,'N',0,0,0,0,0,30),(1002,13,'Cash',2344,'2026-11-29','11:00 AM','',30,2344,7,'WALKIN','','',1,30,'N',0,0,0,0,0,30),(1003,13,'Credit',2345,'2026-11-29','03:30 PM','Afternoon cutoff bill',60,2345,10,'Ramesh Patil','','9822001122',1,60,'N',0,0,0,0,0,0),(1004,13,'Cash',2346,'2026-11-30','09:15 AM','With GST split',112,2346,12,'Meera Deshmukh','','9899887766',1,112,'N',0,0,0,0,0,112),(1005,13,'Cash',2347,'2026-12-01','10:45 AM','Legacy no-GST & missing batch',45,2347,7,'WALKIN','','',1,45,'N',0,0,0,0,0,45),(1006,13,'Credit',2348,'2026-12-01','12:00 PM','Ambiguous customer bill',30,2348,11,'Duplicate Sharma','','',1,30,'N',0,0,0,0,0,0);

INSERT INTO `salesitemdetail` VALUES (501,1001,1,'10','B-EXIST-EARLY','2027-06-30',30,1,3,3,'N',0,0,30,NULL,NULL,NULL,NULL,NULL),(502,1002,1,'10','B-EXIST-EARLY','2027-06-30',30,1,3,3,'N',0,0,30,NULL,NULL,NULL,NULL,NULL),(503,1003,1,'10','B-EXIST-EARLY','2027-06-30',30,4,15,15,'N',0,0,60,NULL,NULL,NULL,NULL,NULL),(504,1004,1,'10','B-EXIST-LATE','2028-01-31',30,5,22.4,22.4,'N',0,0,112,12,100,6,6,0),(505,1005,1,'10','B-NO-EXIST','2028-01-31',30,3,15,15,'N',0,0,45,NULL,NULL,NULL,NULL,NULL),(506,1006,1,'10','B-EXIST-LATE','2028-01-31',30,1,30,30,'N',0,0,30,NULL,NULL,NULL,NULL,NULL);

INSERT INTO `salesvhdetail` VALUES (10,13,'2026-11-28',1001,'DR',1,30,'Cash'),(11,13,'2026-11-28',1001,'CR',2,30,'Sale'),(12,13,'2026-11-29',1002,'DR',1,30,'Cash'),(13,13,'2026-11-29',1002,'CR',2,30,'Sale'),(14,13,'2026-11-29',1003,'DR',10,60,'Credit sale'),(15,13,'2026-11-29',1003,'CR',2,60,'Sale'),(16,13,'2026-11-30',1004,'DR',1,112,'Cash'),(17,13,'2026-11-30',1004,'CR',2,112,'Sale'),(18,13,'2026-12-01',1005,'DR',1,45,'Cash'),(19,13,'2026-12-01',1005,'CR',2,45,'Sale'),(20,13,'2026-12-01',1006,'DR',11,30,'Amb'),(21,13,'2026-12-01',1006,'CR',2,30,'Amb');

-- Credit Note ID 50 (new)
INSERT INTO `creditnotevhheader` VALUES (50,13,'CreditNote',50,'2026-12-01','01:00 PM','Return item',30,10,'N',0,0,'2026-12-01','Customer','Y');
INSERT INTO `creditnoteitemdetail` VALUES (1,50,1,1,1,'B-EXIST-EARLY','10','2027-06-30',1,0,1,30,15,30,30,'N',0,0,30);
INSERT INTO `creditnotevhdetail` VALUES (1,13,'2026-12-01',50,'DR',2,30,'CN return'),(2,13,'2026-12-01',50,'CR',10,30,'Customer credit');

-- Debit Note ID 20 (new)
INSERT INTO `debitnotevhheader` VALUES (20,13,'DebitNote',20,'2026-12-01','02:00 PM','Return to supplier',50,20,'N',0,0,'2026-12-01','Supplier','Y');
INSERT INTO `debitnoteitemdetail` VALUES (1,20,1,1,1,'B-PUR-NEW','10','2028-06-30',1,0,1,150,50,50,50,'N',0,0,50);
INSERT INTO `debitnotevhdetail` VALUES (1,13,'2026-12-01',20,'DR',20,50,'Supp debit'),(2,13,'2026-12-01',20,'CR',3,50,'Pur return');

-- Receipt ID 30 (new)
INSERT INTO `receiptvhheader` VALUES (30,13,'Receipt',30,'2026-12-01','03:00 PM','Part payment',25,10,1);
INSERT INTO `receiptvhdetail` VALUES (1,13,'2026-12-01',30,'DR',1,25,'Cash received'),(2,13,'2026-12-01',30,'CR',10,25,'From Ramesh Patil');

-- Payment ID 40 (new)
INSERT INTO `paymentvhheader` VALUES (40,13,'Payment',40,'2026-12-01','04:00 PM','Paid supplier',100,20,1,'CHQ-40');
INSERT INTO `paymentvhdetail` VALUES (1,13,'2026-12-01',40,'DR',20,100,'Paid Apex'),(2,13,'2026-12-01',40,'CR',1,100,'Cash paid');
"""
    path.write_text(sql.strip() + "\n", encoding="utf-8")
    return path


def _seed_synthetic_pms_db(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Initialize a fresh PMS SQLite DB with pre-cutoff bills, batches, and masters."""
    monkeypatch.setenv("PHARMACY_DB", str(db_path))
    init_database()
    ensure_system_ledgers()
    auth.ensure_auth_schema()
    financial_year.create_financial_year("2026-2027", "2026-04-01", "2027-03-31", activate=True)
    SettingsDAO.save_shop_profile(
        shop_name="TEST PHARMACY",
        shop_gstin="27AABCU9603R1ZM",
        shop_state="MAHARASHTRA",
        shop_state_code="27",
    )

    comp_id = CompanyDAO.insert("Cipla Ltd", "CIP")
    unit_id = UnitDAO.insert("Strip")
    item_id = ItemDAO.insert(
        item_name="DOLO 650",
        unit_id=unit_id,
        company_id=comp_id,
        pack_size="10",
        tax_structure="12",
        rate=20.0,
        mrp=30.0,
    )

    # Customers:
    # 1) WALKIN
    # 2) Ramesh Patil with exact phone 9822001122 (matched master)
    # 3 & 4) Two Duplicate Sharma records (different case -> bypasses SQLite UNIQUE, triggers normalized ambiguous match)
    walkin_id = CustomerDAO.insert("WALKIN")
    matched_cust_id = CustomerDAO.insert("Ramesh Patil", contact_no="9822001122")
    dup_cust_1 = CustomerDAO.insert("Duplicate Sharma", contact_no="9000000001")
    dup_cust_2 = CustomerDAO.insert("duplicate sharma", contact_no="9000000002")

    # Supplier: Apex Distributors with exact phone
    supp_id = SupplierDAO.insert("Apex Distributors", contact_no="9823009900")

    # Seed existing purchase 2026-2027-Credit-10 and initial stock batches
    conn = get_connection()
    try:
        cur = conn.cursor()
        # Initial batches on DOLO 650: B-EXIST-EARLY (exp 2027-06-30, qty 6), B-EXIST-LATE (exp 2028-01-31, qty 8)
        cur.execute(
            "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
            "VALUES (?, 'B-EXIST-EARLY', '2027-06-30', '10', 30, 20, 20, 6.0)",
            (item_id,),
        )
        early_batch_id = cur.lastrowid
        cur.execute(
            "INSERT INTO stock_batches (item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty) "
            "VALUES (?, 'B-EXIST-LATE', '2028-01-31', '10', 30, 20, 20, 8.0)",
            (item_id,),
        )

        # Existing purchase voucher 2026-2027-Credit-10
        cur.execute(
            """INSERT INTO purchase_invoices (
                   voucher_no, voucher_date, voucher_time, purchase_type, supplier_id,
                   invoice_no, invoice_date, invoice_net_amount, total_amount, net_amount
               ) VALUES ('2026-2027-Credit-10', '2026-11-28', '10:00 AM', 'Credit', ?, 'INV-10', '2026-11-28', 1000, 1000, 1000)""",
            (supp_id,),
        )

        # Existing sales up to 2026-2027-2344 on 2026-11-29
        cur.execute(
            """INSERT INTO sales_invoices (
                   bill_no, sale_date, sale_time, sale_type, customer_id,
                   patient_name, total_amount, net_amount, paid_amount
               ) VALUES ('2026-2027-2343', '2026-11-28', '10:00 AM', 'Cash', ?, 'WALKIN', 30, 30, 30)""",
            (walkin_id,),
        )
        cur.execute(
            """INSERT INTO sales_invoices (
                   bill_no, sale_date, sale_time, sale_type, customer_id,
                   patient_name, total_amount, net_amount, paid_amount
               ) VALUES ('2026-2027-2344', '2026-11-29', '11:00 AM', 'Cash', ?, 'WALKIN', 30, 30, 30)""",
            (walkin_id,),
        )
        s2344_id = cur.lastrowid
        cur.execute(
            """INSERT INTO sales_invoice_items (
                   sales_invoice_id, item_id, stock_batch_id, pack_size, batch_no,
                   expiry, mrp, sale_qty, discount_amount, amount
               ) VALUES (?, ?, ?, '10', 'B-EXIST-EARLY', '2027-06-30', 30, 1, 0, 30)""",
            (s2344_id, item_id, early_batch_id),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "item_id": item_id,
        "walkin_id": walkin_id,
        "matched_cust_id": matched_cust_id,
        "dup_cust_1": dup_cust_1,
        "dup_cust_2": dup_cust_2,
        "supp_id": supp_id,
    }


def test_synthetic_dry_run_and_apply_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "synthetic_pms.db"
    ids = _seed_synthetic_pms_db(db_path, monkeypatch)
    sql_path = _build_synthetic_sql(tmp_path / "synthetic.sql")
    backup_dir = tmp_path / "backups"

    # 1. Dry-run must perform ZERO writes to DB
    pre_fp = _file_fingerprint(db_path)
    progress_events: list[tuple[int, str]] = []
    dry = analyze_incremental_sql(
        sql_path,
        db_path=db_path,
        progress_cb=lambda pct, msg: progress_events.append((pct, msg)),
    )
    post_dry_fp = _file_fingerprint(db_path)
    assert post_dry_fp == pre_fp
    assert progress_events and progress_events[-1][0] == 100

    # Cutoff & counts checks
    assert dry["cutoff"]["last_bill_no"] == "2026-2027-2344"
    assert dry["cutoff"]["last_sale_date"] == "2026-11-29"
    assert dry["ready_to_apply"] is True

    imp_plan = dry["to_import"]
    assert imp_plan["sales_bills"] == 3  # 2345 (afternoon cutoff), 2346, 2347; 2343/2344 skipped, 2348 ambiguous skipped
    assert imp_plan["sales_bill_range"] == "2345 .. 2347"
    assert imp_plan["purchase_bills"] == 1  # ID 11 only
    assert imp_plan["credit_notes"] == 1
    assert imp_plan["debit_notes"] == 1
    assert imp_plan["receipts"] == 1
    assert imp_plan["payments"] == 1
    assert imp_plan["stock_adjustments"] == 1  # ID 2 (> 2026-11-29) only
    assert imp_plan["ambiguous_skipped"] == 1

    # Skipped duplicates include 2343, 2344, purchase 10, adj 1, and ambiguous 2348
    assert dry["skipped_duplicates"]["sales_bills"] >= 2
    assert dry["skipped_duplicates"]["purchase_bills"] == 1
    assert dry["skipped_duplicates"]["stock_adjustments"] == 1

    # Master matching: Ramesh Patil reused, Meera Deshmukh & NEW SYRUP new, Duplicate Sharma ambiguous
    mm = dry["master_matching"]
    assert any(c["name"] == "Ramesh Patil" and c["existing_id"] == ids["matched_cust_id"] for c in mm["reused_customers"])
    assert any(c["name"] == "Meera Deshmukh" for c in mm["new_customers"])
    assert any(c["name"] == "Duplicate Sharma" for c in mm["ambiguous_customers"])
    assert any(i["name"] == "NEW SYRUP 100ML" for i in mm["new_items"])
    assert any(w["kind"] == "ambiguous_customer" for w in dry["warnings"])

    # Missing batch B-NO-EXIST on bill 2347 must be flagged honestly (never invent phantom stock)
    assert any(m["requested_batch"] == "B-NO-EXIST" and m["bill_no"] == "2026-2027-2347" for m in dry["missing_batches"])

    # 2. Apply incremental SQL
    res = apply_incremental_sql(
        sql_path,
        db_path=db_path,
        backup_dir=backup_dir,
        trigger_mobile_sync=False,
    )
    assert res["backup"]["validated"] is True
    assert res["backup"]["sha256_match"] is True
    assert res["backup"]["integrity_check"] == "ok"
    assert Path(res["backup"]["path"]).is_file()

    assert res["integrity_check"] == "ok"
    assert res["tb_diff_delta"] == 0.0
    assert res["trial_balance_after"]["totals"]["difference"] == res["trial_balance_before"]["totals"]["difference"]

    assert res["imported"]["sales_bills"] == 3
    assert res["imported"]["purchase_bills"] == 1
    assert res["imported"]["credit_notes"] == 1
    assert res["imported"]["debit_notes"] == 1
    assert res["imported"]["receipts"] == 1
    assert res["imported"]["payments"] == 1
    assert res["imported"]["stock_adjustments"] == 1
    assert res["last_bill_no"] == "2026-2027-2347"
    assert res["next_bill_no"] == "2026-2027-2348"
    assert SalesDAO.generate_next_bill_no() == "2026-2027-2348"

    # Verify DB rows directly: original bills preserved, GST split preserved on 2346 and NULL on 2347,
    # ambiguous customer NOT created, stock updated via purchase + FEFO + CN + DN + adjustment
    conn = get_connection()
    try:
        bills = {
            r["bill_no"]: dict(r)
            for r in conn.execute("SELECT * FROM sales_invoices").fetchall()
        }
        assert "2026-2027-2345" in bills
        assert "2026-2027-2346" in bills
        assert "2026-2027-2347" in bills
        assert "2026-2027-2348" not in bills  # ambiguous customer skipped

        # Bill 2346 GST split preserved
        assert bills["2026-2027-2346"]["taxable_amount"] == 100.0
        assert bills["2026-2027-2346"]["cgst_amount"] == 6.0
        assert bills["2026-2027-2346"]["sgst_amount"] == 6.0
        assert bills["2026-2027-2346"]["igst_amount"] == 0.0

        # Bill 2347 legacy unrecorded GST left NULL
        assert bills["2026-2027-2347"]["taxable_amount"] is None
        assert bills["2026-2027-2347"]["cgst_amount"] is None
        assert bills["2026-2027-2347"]["sgst_amount"] is None
        assert bills["2026-2027-2347"]["total_gst_amount"] is None

        # Matched customer reused (only 1 Ramesh Patil row)
        ramesh_rows = conn.execute("SELECT id FROM customers WHERE customer_name = 'Ramesh Patil'").fetchall()
        assert len(ramesh_rows) == 1
        assert bills["2026-2027-2345"]["customer_id"] == ids["matched_cust_id"]

        # Ambiguous customer not duplicated
        dup_rows = conn.execute("SELECT id FROM customers WHERE UPPER(customer_name) = 'DUPLICATE SHARMA'").fetchall()
        assert len(dup_rows) == 2

        # Stock check:
        # B-EXIST-EARLY: started 6.0 - 4.0 (2345) - 2.0 (FEFO for 2347) + 1.0 (CN 50) = 1.0
        # B-EXIST-LATE: started 8.0 - 5.0 (2346) - 1.0 (remaining FEFO for 2347) = 2.0
        # B-PUR-NEW: +30.0 (purchase 2+1 * 10) - 1.0 (DN 20) = 29.0
        # B-NO-EXIST: history anchor only, stock_qty == 0.0 (never invented positive stock!)
        batches = {
            (r["item_id"], r["batch_no"]): float(r["stock_qty"])
            for r in conn.execute("SELECT item_id, batch_no, stock_qty FROM stock_batches").fetchall()
        }
        assert batches[(ids["item_id"], "B-EXIST-EARLY")] == pytest.approx(1.0)
        assert batches[(ids["item_id"], "B-EXIST-LATE")] == pytest.approx(2.0)
        assert batches[(ids["item_id"], "B-PUR-NEW")] == pytest.approx(29.0)
        # Missing batch B-NO-EXIST was covered via FEFO and never invented phantom positive stock
        assert batches.get((ids["item_id"], "B-NO-EXIST"), 0.0) == pytest.approx(0.0)
        assert any(
            m["requested_batch"] == "B-NO-EXIST" and m["status"] == "fefo_fallback"
            for m in res["missing_batches"]
        )

        new_item_row = conn.execute("SELECT id FROM items WHERE item_name = 'NEW SYRUP 100ML'").fetchone()
        assert new_item_row is not None
        assert batches[(new_item_row["id"], "SYP-1")] == pytest.approx(5.0)
    finally:
        conn.close()

    # 3. Idempotent 2nd run: imports 0 everywhere, skips everything already imported
    res2 = apply_incremental_sql(
        sql_path,
        db_path=db_path,
        backup_dir=backup_dir,
        trigger_mobile_sync=False,
    )
    assert res2["imported"]["sales_bills"] == 0
    assert res2["imported"]["purchase_bills"] == 0
    assert res2["imported"]["credit_notes"] == 0
    assert res2["imported"]["debit_notes"] == 0
    assert res2["imported"]["receipts"] == 0
    assert res2["imported"]["payments"] == 0
    assert res2["imported"]["stock_adjustments"] == 0
    assert res2["imported"]["journals"] == 0
    assert res2["imported"]["new_masters"] == 0
    assert res2["imported"]["new_batches"] == 0
    assert res2["imported"]["ledger_entries"] == 0
    assert res2["tb_diff_delta"] == 0.0


def test_rollback_on_mid_transaction_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "rollback_pms.db"
    _seed_synthetic_pms_db(db_path, monkeypatch)
    sql_path = _build_synthetic_sql(tmp_path / "synthetic.sql")
    backup_dir = tmp_path / "backups"

    # Checkpoint any WAL before fingerprinting
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()

    counts_before = _db_table_counts(db_path)
    _, _, sha_before = _file_fingerprint(db_path)

    with pytest.raises(IncrementalImportError, match="Injected failure at stage: sales"):
        apply_incremental_sql(
            sql_path,
            db_path=db_path,
            backup_dir=backup_dir,
            trigger_mobile_sync=False,
            _inject_error_stage="sales",
        )

    counts_after = _db_table_counts(db_path)
    _, _, sha_after = _file_fingerprint(db_path)
    assert counts_after == counts_before
    assert sha_after == sha_before


@pytest.mark.skipif(
    not (PROD_DB_PATH.is_file() and REAL_SQL_PATH.is_file()),
    reason="Real pharmacy.db or PharmaWinner202612281203.sql not present",
)
def test_real_db_copy_e2e_with_pharmawinner_dump(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run full dry-run, apply, TB verification, and idempotent 2nd run on a copy of data/pharmacy.db."""
    prod_before = _file_fingerprint(PROD_DB_PATH)

    db_copy = tmp_path / "pharmacy_copy.db"
    shutil.copy2(PROD_DB_PATH, db_copy)
    monkeypatch.setenv("PHARMACY_DB", str(db_copy))
    backup_dir = tmp_path / "backups"

    counts_before = _db_table_counts(db_copy)
    dry_fp_before = _file_fingerprint(db_copy)

    # 1. Read-only dry-run
    dry = analyze_incremental_sql(REAL_SQL_PATH, db_path=db_copy)
    assert _file_fingerprint(db_copy) == dry_fp_before  # zero bytes written
    assert dry["trial_balance_before"]["totals"]["difference"] == pytest.approx(-273666.0, abs=0.01)
    assert dry["ready_to_apply"] is True

    already_imported = dry["cutoff"]["max_legacy_ids"].get("sale", 0) >= 73081
    if not already_imported:
        assert dry["cutoff"]["last_bill_no"] == "2026-2027-2344"
        assert dry["cutoff"]["last_sale_date"] == "2026-11-29"
        imp = dry["to_import"]
        assert imp["sales_bills"] > 0
        assert imp["purchase_bills"] > 0
        assert imp["sales_bill_range"] == "3 .. 2598"
        assert imp["sales_date_range"] == "2026-11-29 .. 2026-12-27"
    else:
        # Production DB already has this dump applied: dry-run must report 0 pending items & full skip list
        assert dry["to_import"]["sales_bills"] == 0
        assert dry["to_import"]["purchase_bills"] == 0
        assert dry["skipped_duplicates"]["sales_bills"] >= 72900

    # 2. Apply incremental SQL on temp copy
    res = apply_incremental_sql(
        REAL_SQL_PATH,
        db_path=db_copy,
        backup_dir=backup_dir,
        trigger_mobile_sync=False,
    )
    assert res["integrity_check"] == "ok"
    assert res["backup"]["validated"] is True
    assert res["backup"]["sha256_match"] is True
    assert res["backup"]["integrity_check"] == "ok"
    assert res["tb_diff_delta"] == 0.0
    assert res["trial_balance_before"]["totals"]["difference"] == pytest.approx(-273666.0, abs=0.01)
    assert res["trial_balance_after"]["totals"]["difference"] == pytest.approx(-273666.0, abs=0.01)
    assert res["last_bill_no"] == "2026-2027-2598"
    assert res["next_bill_no"] == "2026-2027-2599"
    assert SalesDAO.generate_next_bill_no() == "2026-2027-2599"

    counts_after = _db_table_counts(db_copy)
    assert counts_after["sales_invoices"] == counts_before["sales_invoices"] + res["imported"]["sales_bills"]
    assert counts_after["purchase_invoices"] == counts_before["purchase_invoices"] + res["imported"]["purchase_bills"]
    assert counts_after["credit_notes"] == counts_before["credit_notes"] + res["imported"]["credit_notes"]
    assert counts_after["supplier_payments"] == counts_before["supplier_payments"] + res["imported"]["payments"]
    assert counts_after["customer_receipts"] == counts_before["customer_receipts"] + res["imported"]["receipts"]
    assert counts_after["stock_adjustments"] == counts_before["stock_adjustments"] + res["imported"]["stock_adjustments"]

    # TrialBalanceDAO on copied DB matches exact -273666.0
    tb_dao = TrialBalanceDAO.get_trial_balance()
    assert tb_dao["totals"]["difference"] == pytest.approx(-273666.0, abs=0.01)

    # 3. Idempotent 2nd run imports 0 everywhere
    res2 = apply_incremental_sql(
        REAL_SQL_PATH,
        db_path=db_copy,
        backup_dir=backup_dir,
        trigger_mobile_sync=False,
    )
    for k in (
        "sales_bills", "sales_lines", "purchase_bills", "purchase_lines",
        "credit_notes", "credit_note_lines", "debit_notes", "debit_note_lines",
        "stock_adjustments", "receipts", "payments", "journals", "journal_lines",
        "new_masters", "new_batches", "ledger_entries",
    ):
        assert res2["imported"][k] == 0, f"Expected 0 on 2nd run for {k}"
    assert res2["tb_diff_delta"] == 0.0

    # Production DB MUST be 100% untouched
    assert _file_fingerprint(PROD_DB_PATH) == prod_before


def test_import_data_page_sql_ui_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify ImportDataPage incremental .sql UI flow in offscreen PySide6."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    import time
    from PySide6.QtWidgets import QApplication
    from screens.import_data import ImportDataPage

    app = QApplication.instance() or QApplication([])
    db_path = tmp_path / "ui_pms.db"
    _seed_synthetic_pms_db(db_path, monkeypatch)
    if auth.user_count() == 0:
        auth.create_first_admin("admin", "admin123")
    auth.session.login("admin", "admin123")

    sql_path = _build_synthetic_sql(tmp_path / "synthetic.sql")
    backup_dir = tmp_path / "ui_backups"

    page = ImportDataPage()
    page.resize(1360, 960)
    try:
        # Initially on CSV/XLSX wizard with promo card visible
        assert page._mode_stack.currentIndex() == 0
        assert page._card_sql_promo.isVisible() or not page._card_sql_promo.isHidden()

        # Switch to .sql mode via promo button
        page._btn_open_sql_mode.click()
        assert page._mode_stack.currentIndex() == 1
        assert page._btn_mode_sql.isChecked()

        # Select file & run dry-run in background
        page._set_sql_file(str(sql_path))
        assert page._sql_btn_analyze.isEnabled()
        assert "synthetic.sql" in page._sql_file_name_lbl.text()

        page._sql_run_analyze(db_path=str(db_path))
        deadline = time.time() + 15.0
        while page._sql_busy and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()

        assert not page._sql_busy
        assert page._sql_analysis is not None
        assert not page._sql_card_preview.isHidden()
        assert "2026-2027-2344" in page._sql_cutoff_lbl.text()
        assert "Trial Balance Before" in page._sql_tb_before_lbl.text()
        assert page._sql_summary_table.rowCount() >= 8
        assert page._sql_masters_table.rowCount() >= 1
        assert page._sql_warnings_table.rowCount() >= 1

        # Confirm IMPORT gate
        assert not page._sql_btn_apply.isEnabled()
        page._sql_confirm_edit.setText("import")
        assert not page._sql_btn_apply.isEnabled()
        page._sql_confirm_edit.setText("IMPORT")
        assert page._sql_btn_apply.isEnabled()

        # Apply in background
        page._sql_run_apply(db_path=str(db_path), backup_dir=str(backup_dir))
        deadline = time.time() + 15.0
        while page._sql_busy and time.time() < deadline:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()

        assert not page._sql_busy
        assert not page._sql_card_result.isHidden()
        assert "OK" in page._sql_res_integrity_chip.text().upper()
        assert Path(page._sql_res_backup_path.text().strip()).is_file()
        assert "Unchanged" in page._sql_res_tb_lbl.text()
        assert "2026-2027-2347" in page._sql_res_bill_lbl.text()
        assert "2026-2027-2348" in page._sql_res_bill_lbl.text()
        assert page._sql_result_table.rowCount() >= 8

        # Error card rendering
        page._populate_sql_error(IncrementalImportError("Simulated rollback test"))
        assert not page._sql_card_error.isHidden()
        assert "Simulated rollback test" in page._sql_error_detail_lbl.text()

        # Theme refresh
        page.refresh_theme()
    finally:
        page.close()
        page.deleteLater()
        app.processEvents()


def test_walkin_billno_zero_imports_blank_and_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Walk-in (BillNo=0) sales import with bill_no='', report dry-run count, and stay idempotent."""
    db_path = tmp_path / "walkin_pms.db"
    ids = _seed_synthetic_pms_db(db_path, monkeypatch)
    backup_dir = tmp_path / "backups"

    sql_text = _build_synthetic_sql(tmp_path / "base.sql").read_text(encoding="utf-8")
    # Append two same-day walk-in bills (BillNo=0, one empty PatientName, one 'WALKIN')
    extra_walkins = """
INSERT INTO `salesvhheader` VALUES (1007,13,'Cash',240,'2026-12-01','01:10 PM','',60,0,7,'','','',1,60,'N',0,0,0,0,0,60),(1008,13,'Cash',240,'2026-12-01','04:45 PM','',90,0,7,'WALKIN','','',1,90,'N',0,0,0,0,0,90);
INSERT INTO `salesitemdetail` VALUES (507,1007,1,'10','B-EXIST-LATE','2028-01-31',30,2,30,30,'N',0,0,60,NULL,NULL,NULL,NULL,NULL),(508,1008,1,'10','B-PUR-NEW','2028-06-30',30,3,30,30,'N',0,0,90,NULL,NULL,NULL,NULL,NULL);
INSERT INTO `salesvhdetail` VALUES (22,13,'2026-12-01',1007,'DR',1,60,'Cash'),(23,13,'2026-12-01',1007,'CR',2,60,'Sale'),(24,13,'2026-12-01',1008,'DR',1,90,'Cash'),(25,13,'2026-12-01',1008,'CR',2,90,'Sale');
"""
    sql_path = tmp_path / "walkin_synthetic.sql"
    sql_path.write_text(sql_text + extra_walkins, encoding="utf-8")

    dry = analyze_incremental_sql(sql_path, db_path=db_path)
    assert dry["to_import"]["sales_bills"] == 5  # 2345, 2346, 2347 + 2 walk-in bills
    assert dry["to_import"]["walkin_bills_no_number"] == 2
    assert any(
        w["kind"] == "walkin_bills_no_number" and "walkin bills (no number): 2" in w["message"]
        for w in dry["warnings"]
    )

    res = apply_incremental_sql(
        sql_path,
        db_path=db_path,
        backup_dir=backup_dir,
        trigger_mobile_sync=False,
    )
    assert res["imported"]["sales_bills"] == 5
    assert res["imported"]["walkin_bills_no_number"] == 2
    assert res["last_bill_no"] == "2026-2027-2347"
    assert res["next_bill_no"] == "2026-2027-2348"
    assert SalesDAO.generate_next_bill_no() == "2026-2027-2348"

    conn = get_connection()
    try:
        walkin_rows = conn.execute(
            "SELECT id, bill_no, patient_name, net_amount, remarks FROM sales_invoices "
            "WHERE remarks LIKE '%BillNo 0%' ORDER BY id"
        ).fetchall()
        assert len(walkin_rows) == 2
        for wr in walkin_rows:
            assert wr["bill_no"] == ""
            assert wr["patient_name"] == "WALKIN"
            assert SalesDAO.display_bill_no(wr["bill_no"], "2026-2027", wr["patient_name"]) == ""
        assert not conn.execute(
            "SELECT 1 FROM sales_invoices WHERE bill_no LIKE '%-Cash-%'"
        ).fetchall()

        # Ledger entries keep stable Cash voucher_no even though sales_invoices.bill_no is ''
        lt_cnt = conn.execute(
            "SELECT COUNT(*) FROM ledger_transactions WHERE voucher_no LIKE '2026-2027-Cash-240-S100%'"
        ).fetchone()[0]
        assert lt_cnt == 4
    finally:
        conn.close()

    # 2nd run must be 100% idempotent even with empty bill_no
    res2 = apply_incremental_sql(
        sql_path,
        db_path=db_path,
        backup_dir=backup_dir,
        trigger_mobile_sync=False,
    )
    assert res2["imported"]["sales_bills"] == 0
    assert res2["imported"]["walkin_bills_no_number"] == 0

    # Even if legacy_id_map 'sale' rows were removed, remarks + signature matching prevents duplicate import
    conn = get_connection()
    try:
        conn.execute("DELETE FROM legacy_id_map WHERE entity = 'sale'")
        conn.commit()
    finally:
        conn.close()
    dry_no_lmap = analyze_incremental_sql(sql_path, db_path=db_path)
    assert dry_no_lmap["to_import"]["sales_bills"] == 0


def test_fix_imported_walkin_bill_numbers_synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """fix_imported_walkin_bill_numbers clears only incremental walk-in bills and preserves everything else."""
    db_path = tmp_path / "fix_walkin.db"
    ids = _seed_synthetic_pms_db(db_path, monkeypatch)
    backup_dir = tmp_path / "backups"

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """CREATE TABLE IF NOT EXISTS legacy_id_map (
                   entity TEXT NOT NULL, legacy_id TEXT NOT NULL, new_id INTEGER NOT NULL,
                   PRIMARY KEY (entity, legacy_id)
               )"""
        )
        # 1) Pre-cutoff old-migration walk-in row (empty patient_name) -> must NOT be touched
        cur.execute(
            """INSERT INTO sales_invoices (
                   bill_no, sale_date, sale_time, sale_type, customer_id,
                   patient_name, total_amount, net_amount, paid_amount, remarks
               ) VALUES ('2026-2027-Cash-187-S72213', '2026-10-05', '10:00 AM', 'Cash', ?,
                         '', 100, 100, 100, 'Legacy salesvhheader ID 72213; Vh Cash 187; BillNo 0')""",
            (ids["walkin_id"],),
        )
        old_id = cur.lastrowid

        # 2) Incrementally imported wrong walk-in row ('WALKIN' + Vh Cash 267 + BillNo 0) -> MUST be cleared
        cur.execute(
            """INSERT INTO sales_invoices (
                   bill_no, sale_date, sale_time, sale_type, customer_id,
                   patient_name, total_amount, net_amount, paid_amount, remarks
               ) VALUES ('2026-2027-Cash-267-S73070', '2026-12-26', '11:38 AM', 'Cash', ?,
                         'WALKIN', 299, 299, 299, 'Legacy salesvhheader ID 73070; Vh Cash 267; BillNo 0')""",
            (ids["walkin_id"],),
        )
        wrong_id = cur.lastrowid

        # 3) Named incremental bill -> must NOT be touched
        cur.execute(
            """INSERT INTO sales_invoices (
                   bill_no, sale_date, sale_time, sale_type, customer_id,
                   patient_name, total_amount, net_amount, paid_amount, remarks
               ) VALUES ('2026-2027-2598', '2026-12-26', '07:30 PM', 'Cash', ?,
                         'MRS TEST', 830, 830, 830, 'Legacy salesvhheader ID 73080; Vh Cash 267; BillNo 2598')""",
            (ids["matched_cust_id"],),
        )
        named_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    # Dry-run leaves DB untouched
    fp_before = _file_fingerprint(db_path)
    dry = fix_imported_walkin_bill_numbers(db_path=db_path, dry_run=True, trigger_mobile_sync=False)
    assert _file_fingerprint(db_path) == fp_before
    assert dry["before_count"] == 1
    assert dry["affected_rows"][0]["id"] == wrong_id
    assert dry["affected_rows"][0]["old_bill_no"] == "2026-2027-Cash-267-S73070"

    # Apply fix
    res = fix_imported_walkin_bill_numbers(
        db_path=db_path, backup_dir=backup_dir, dry_run=False, trigger_mobile_sync=False
    )
    assert res["backup"]["validated"] is True
    assert res["backup"]["sha256_match"] is True
    assert res["before_count"] == 1
    assert res["after_count"] == 0
    assert res["updated_count"] == 1
    assert res["legacy_id_map_inserted"] == 1
    assert res["tb_diff_delta"] == 0.0
    assert res["integrity_check"] == "ok"
    assert res["next_bill_no"] == "2026-2027-2599"

    conn = get_connection()
    try:
        assert conn.execute("SELECT bill_no FROM sales_invoices WHERE id = ?", (wrong_id,)).fetchone()[0] == ""
        assert conn.execute("SELECT bill_no FROM sales_invoices WHERE id = ?", (old_id,)).fetchone()[0] == "2026-2027-Cash-187-S72213"
        assert conn.execute("SELECT bill_no FROM sales_invoices WHERE id = ?", (named_id,)).fetchone()[0] == "2026-2027-2598"
        lmap = conn.execute(
            "SELECT new_id FROM legacy_id_map WHERE entity = 'sale' AND legacy_id = '73070'"
        ).fetchone()
        assert lmap is not None and lmap[0] == wrong_id
    finally:
        conn.close()


@pytest.mark.skipif(
    not (PROD_DB_PATH.is_file() and REAL_SQL_PATH.is_file()),
    reason="Real pharmacy.db or PharmaWinner202612281203.sql not present",
)
def test_real_db_copy_fix_walkin_bill_numbers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Verify fix_imported_walkin_bill_numbers on a copy of data/pharmacy.db + idempotent re-run."""
    prod_before = _file_fingerprint(PROD_DB_PATH)
    db_copy = tmp_path / "pharmacy_walkin_copy.db"
    shutil.copy2(PROD_DB_PATH, db_copy)
    monkeypatch.setenv("PHARMACY_DB", str(db_copy))
    backup_dir = tmp_path / "backups"

    dry = fix_imported_walkin_bill_numbers(db_path=db_copy, dry_run=True, trigger_mobile_sync=False)
    assert dry["tb_before"]["totals"]["difference"] == pytest.approx(-273666.0, abs=0.01)

    if dry["before_count"] > 0:
        assert dry["before_count"] == 64
        lt_before = sqlite3.connect(db_copy).execute("SELECT COUNT(*), COALESCE(SUM(debit),0), COALESCE(SUM(credit),0) FROM ledger_transactions").fetchone()
        sb_before = sqlite3.connect(db_copy).execute("SELECT COUNT(*), COALESCE(SUM(stock_qty),0) FROM stock_batches").fetchone()

        res = fix_imported_walkin_bill_numbers(
            db_path=db_copy, backup_dir=backup_dir, dry_run=False, trigger_mobile_sync=False
        )
        assert res["backup"]["validated"] is True
        assert res["before_count"] == 64
        assert res["after_count"] == 0
        assert res["updated_count"] == 64
        assert res["tb_diff_delta"] == 0.0
        assert res["tb_after"]["totals"]["difference"] == pytest.approx(-273666.0, abs=0.01)
        assert res["integrity_check"] == "ok"
        assert res["next_bill_no"] == "2026-2027-2599"

        conn = sqlite3.connect(db_copy)
        try:
            lt_after = conn.execute("SELECT COUNT(*), COALESCE(SUM(debit),0), COALESCE(SUM(credit),0) FROM ledger_transactions").fetchone()
            sb_after = conn.execute("SELECT COUNT(*), COALESCE(SUM(stock_qty),0) FROM stock_batches").fetchone()
            assert lt_after == lt_before
            assert sb_after[0] == sb_before[0]
            assert sb_after[1] == pytest.approx(sb_before[1], abs=1e-4)
        finally:
            conn.close()

    # Re-running incremental .sql dry-run and apply must import 0 everywhere
    dry_sql = analyze_incremental_sql(REAL_SQL_PATH, db_path=db_copy)
    assert dry_sql["to_import"]["sales_bills"] == 0
    assert dry_sql["to_import"]["walkin_bills_no_number"] == 0
    res_sql = apply_incremental_sql(
        REAL_SQL_PATH, db_path=db_copy, backup_dir=backup_dir, trigger_mobile_sync=False
    )
    assert res_sql["imported"]["sales_bills"] == 0
    assert res_sql["tb_diff_delta"] == 0.0
    assert _file_fingerprint(PROD_DB_PATH) == prod_before


