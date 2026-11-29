"""Safe, transactional, idempotent incremental importer for PharmaWinner MySQL dumps.

Designed for importing new data after an existing SQLite cutover (default cutoff:
transactions after 2026-11-11, plus any unmapped masters and credit notes)
without duplicating rows that were already imported or entered earlier without
legacy_id_map entries.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from database.legacy_migration import LegacyDump, _date, _number, _pack, _text


def _ensure_legacy_map(conn: sqlite3.Connection, entity: str, legacy_id: str, new_id: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO legacy_id_map (entity, legacy_id, new_id) VALUES (?, ?, ?)",
        (entity, str(legacy_id), int(new_id)),
    )


def _resolve_batch_id(
    conn: sqlite3.Connection,
    item_id: int,
    batch_no: str,
    expiry: str = "",
    pack_size: str = "1",
    mrp: float = 0.0,
    rate: float = 0.0,
    net_rate: float = 0.0,
) -> tuple[int, bool]:
    clean_batch = (batch_no or "").strip()
    row = conn.execute(
        "SELECT id FROM stock_batches WHERE item_id = ? AND TRIM(batch_no) = ?",
        (item_id, clean_batch),
    ).fetchone()
    if row:
        return row[0], False
    cur = conn.execute(
        """INSERT INTO stock_batches (
               item_id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty
           ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0)""",
        (item_id, clean_batch, expiry, pack_size or "1", mrp, rate, net_rate),
    )
    return cur.lastrowid, True


def _upsert_patient_address(
    conn: sqlite3.Connection,
    patient_name: str,
    address: str,
    customer_id: int | None,
    contact_no: str = "",
) -> bool:
    pname = (patient_name or "").strip()
    addr = (address or "").strip()
    phone = (contact_no or "").strip()
    if not pname or pname.upper() == "WALKIN" or (not addr and not phone):
        return False
    existing = conn.execute(
        "SELECT id FROM patient_addresses WHERE UPPER(TRIM(patient_name)) = UPPER(?) AND UPPER(TRIM(address)) = UPPER(?)",
        (pname, addr),
    ).fetchone()
    if existing:
        if phone:
            conn.execute(
                "UPDATE patient_addresses SET contact_no = COALESCE(NULLIF(contact_no, ''), ?), updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (phone, existing[0]),
            )
        return False
    conn.execute(
        """INSERT OR IGNORE INTO patient_addresses (patient_name, address, customer_id, contact_no)
           VALUES (?, ?, ?, ?)""",
        (pname, addr, customer_id, phone),
    )
    return True


def run_incremental_import(
    db_path: Path,
    source_path: Path,
    *,
    cutoff_date: str = "2026-11-11",
    sync_stock: bool = True,
    make_backup: bool = True,
) -> dict:
    db_resolved = db_path.resolve()
    src_resolved = source_path.resolve()
    if not db_resolved.exists():
        raise FileNotFoundError(f"Target database not found: {db_resolved}")
    if not src_resolved.exists():
        raise FileNotFoundError(f"Source SQL dump not found: {src_resolved}")

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    file_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    backup_path = None
    if make_backup:
        backup_dir = ROOT / "data" / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        # Checkpoint source WAL cleanly before copying if needed via sqlite backup API
        backup_path = backup_dir / f"{db_resolved.parent.name}_{db_resolved.stem}_pre_import_{file_stamp}.db"
        b_src = sqlite3.connect(str(db_resolved))
        b_dst = sqlite3.connect(str(backup_path))
        b_src.backup(b_dst)
        b_dst.close()
        b_src.close()

    dump = LegacyDump(src_resolved)
    conn = sqlite3.connect(str(db_resolved))
    conn.row_factory = sqlite3.Row

    stats = {
        "database": str(db_resolved),
        "source_dump": src_resolved.name,
        "backup_path": str(backup_path) if backup_path else None,
        "cutoff_date": cutoff_date,
        "items_linked": 0,
        "items_inserted": 0,
        "ledgers_inserted": 0,
        "suppliers_inserted": 0,
        "customers_inserted": 0,
        "purchases_linked": 0,
        "purchases_inserted": 0,
        "purchase_items_inserted": 0,
        "purchase_ledger_rows": 0,
        "sales_linked": 0,
        "sales_inserted": 0,
        "sales_items_inserted": 0,
        "sales_ledger_rows": 0,
        "patient_addresses_inserted": 0,
        "credit_notes_inserted": 0,
        "credit_note_items_inserted": 0,
        "stock_batches_inserted": 0,
        "stock_batches_updated": 0,
    }

    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")

        cur = conn.cursor()
        item_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'item'").fetchall())
        unit_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'unit'").fetchall())
        comp_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'company'").fetchall())
        drug_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'drug'").fetchall())
        supp_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'supplier_by_ledger'").fetchall())
        cust_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'customer_by_ledger'").fetchall())
        doc_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'doctor'").fetchall())
        fy_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'financial_year'").fetchall())
        pur_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'purchase'").fetchall())
        sale_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'sale'").fetchall())
        cn_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'credit_note'").fetchall())
        ledger_map = dict(cur.execute("SELECT legacy_id, new_id FROM legacy_id_map WHERE entity = 'ledger'").fetchall())

        fy_names = dict(cur.execute("SELECT id, name FROM financial_years").fetchall())
        legacy_fy_names = {r[0]: r[3] for r in dump.iter_rows("acyear")}
        pathy_dict = {r[0]: _text(r[1]) for r in dump.iter_rows("pathymst")}
        states = {r[0]: _text(r[1]) for r in dump.iter_rows("statemst")} if "statemst" in dump.table_columns else {}
        groups = {r[0]: _text(r[1]).upper() for r in dump.iter_rows("gpmst")} if "gpmst" in dump.table_columns else {}
        info_by_ledger = {r[1]: r for r in dump.iter_rows("sundaryinfo")}

        # ── Step 1: Master Items & Ingredients ───────────────────────
        mapped_target_items = set(item_map.values())
        existing_items_by_name_unit = {}
        unmapped_items_by_name = defaultdict(list)
        for r in cur.execute("SELECT id, item_name, unit_id FROM items").fetchall():
            existing_items_by_name_unit[(r[1].strip().upper(), r[2])] = r[0]
            if r[0] not in mapped_target_items:
                unmapped_items_by_name[r[1].strip().upper()].append(r[0])

        for r in dump.iter_rows("itemmst"):
            leg_id = str(r[0])
            if leg_id in item_map:
                continue
            name = _text(r[1])
            target_unit = unit_map.get(str(r[2]))
            target_comp = comp_map.get(str(r[4]))
            key = (name.upper(), target_unit)
            if key in existing_items_by_name_unit:
                tgt_id = existing_items_by_name_unit[key]
                item_map[leg_id] = tgt_id
                _ensure_legacy_map(conn, "item", leg_id, tgt_id)
                stats["items_linked"] += 1
            elif len(unmapped_items_by_name.get(name.upper(), [])) == 1:
                tgt_id = unmapped_items_by_name[name.upper()][0]
                item_map[leg_id] = tgt_id
                mapped_target_items.add(tgt_id)
                _ensure_legacy_map(conn, "item", leg_id, tgt_id)
                stats["items_linked"] += 1
            else:
                tax_id = r[10]
                cur_it = conn.execute(
                    """INSERT INTO items (
                           item_name, unit_id, company_id, category_id, pack_size,
                           tax_structure, legacy_tax_id, discount, mrp, rate,
                           reorder_stock_level, scheduled, location, pathy, dpco
                       ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        name, target_unit, target_comp, _pack(r[5]),
                        _text(tax_id), int(tax_id) if tax_id is not None else None,
                        _number(r[6]), _number(r[9]), _number(r[8]),
                        int(_number(r[7])), _text(r[12]), _text(r[11]),
                        pathy_dict.get(r[3], ""), _text(r[15]),
                    ),
                )
                tgt_id = cur_it.lastrowid
                item_map[leg_id] = tgt_id
                existing_items_by_name_unit[key] = tgt_id
                _ensure_legacy_map(conn, "item", leg_id, tgt_id)
                stats["items_inserted"] += 1

        for r in dump.iter_rows("itemdrugs"):
            tgt_item = item_map.get(str(r[1]))
            tgt_drug = drug_map.get(str(r[2]))
            if tgt_item and tgt_drug:
                exists = cur.execute(
                    "SELECT 1 FROM item_ingredients WHERE item_id = ? AND drug_id = ?",
                    (tgt_item, tgt_drug),
                ).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO item_ingredients (item_id, drug_id, power) VALUES (?, ?, ?)",
                        (tgt_item, tgt_drug, _text(r[3])),
                    )

        # ── Step 2: New Ledgers, Suppliers, Customers ────────────────
        grp_id_rows = dict(cur.execute("SELECT UPPER(group_name), id FROM account_groups").fetchall())
        existing_ledgers = {r[1].strip().upper(): r[0] for r in cur.execute("SELECT id, ledger_name FROM account_ledgers").fetchall()}
        existing_suppliers = {r[1].strip().upper(): r[0] for r in cur.execute("SELECT id, supplier_name FROM suppliers").fetchall()}
        existing_customers = {r[1].strip().upper(): r[0] for r in cur.execute("SELECT id, customer_name FROM customers").fetchall()}

        for r in dump.iter_rows("ledger"):
            leg_id_int = r[0]
            leg_id = str(leg_id_int)
            name = _text(r[1])
            if not name:
                continue
            grp_raw = groups.get(r[2], "")
            info = info_by_ledger.get(leg_id_int)
            opening = _number(r[4])

            if grp_raw == "SUNDRY CREDITORS":
                acct_group = "Sundry Creditors"
                bal_val = abs(opening)
                bal_type = "Debit" if opening > 0 else "Credit"
            elif grp_raw == "SUNDRY DEBTORS":
                acct_group = "Sundry Debtors"
                bal_val = abs(opening)
                bal_type = "Credit" if opening < 0 else "Debit"
            else:
                acct_group = grp_raw.title() if grp_raw else "Current Assets"
                bal_val = abs(opening)
                bal_type = "Credit" if opening < 0 else "Debit"

            acct_group_id = grp_id_rows.get(acct_group.upper())
            if leg_id not in ledger_map:
                if name.upper() in existing_ledgers:
                    led_id = existing_ledgers[name.upper()]
                else:
                    cur_l = conn.execute(
                        """INSERT INTO account_ledgers (
                               ledger_name, account_group, opening_balance, opening_balance_type,
                               discount, credit_limit, credit_period, address, city, state,
                               contact_person, contact_no, tax_no, account_group_id
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            name, acct_group, bal_val, bal_type,
                            _number(info[4]) if info else 0.0,
                            _number(info[5]) if info else 0.0,
                            int(_number(info[6])) if info else 0,
                            _text(info[7]) if info else "",
                            _text(info[8]) if info else "",
                            states.get(info[9], "") if info else "",
                            _text(info[10]) if info else "",
                            _text(info[11]) if info else "",
                            _text(info[3]) if info else "",
                            acct_group_id,
                        ),
                    )
                    led_id = cur_l.lastrowid
                    existing_ledgers[name.upper()] = led_id
                    stats["ledgers_inserted"] += 1
                ledger_map[leg_id] = led_id
                _ensure_legacy_map(conn, "ledger", leg_id, led_id)
            else:
                led_id = ledger_map[leg_id]

            if grp_raw == "SUNDRY CREDITORS" and leg_id not in supp_map:
                if name.upper() in existing_suppliers:
                    s_id = existing_suppliers[name.upper()]
                else:
                    cur_s = conn.execute(
                        """INSERT INTO suppliers (
                               supplier_name, sales_tax_no, vat_or_tin, city, contact_person,
                               contact_no, address, state, discount, credit_limit, credit_period,
                               vat_tin, opening_balance, ledger_id
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            name,
                            _text(info[2]) if info else "",
                            _text(info[3]) if info else "",
                            _text(info[8]) if info else "",
                            _text(info[10]) if info else "",
                            _text(info[11]) if info else "",
                            _text(info[7]) if info else "",
                            states.get(info[9], "") if info else "",
                            _number(info[4]) if info else 0.0,
                            _number(info[5]) if info else 0.0,
                            int(_number(info[6])) if info else 0,
                            _text(info[3]) if info else "",
                            opening,
                            led_id,
                        ),
                    )
                    s_id = cur_s.lastrowid
                    existing_suppliers[name.upper()] = s_id
                    stats["suppliers_inserted"] += 1
                supp_map[leg_id] = s_id
                _ensure_legacy_map(conn, "supplier_by_ledger", leg_id, s_id)

            if grp_raw == "SUNDRY DEBTORS" and leg_id not in cust_map:
                if name.upper() in existing_customers:
                    c_id = existing_customers[name.upper()]
                else:
                    cur_c = conn.execute(
                        """INSERT INTO customers (
                               customer_name, city, contact_person, contact_no, address, state,
                               discount, credit_limit, credit_period, opening_balance, ledger_id
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            name,
                            _text(info[8]) if info else "",
                            _text(info[10]) if info else "",
                            _text(info[11]) if info else "",
                            _text(info[7]) if info else "",
                            states.get(info[9], "") if info else "",
                            _number(info[4]) if info else 0.0,
                            _number(info[5]) if info else 0.0,
                            int(_number(info[6])) if info else 0,
                            opening,
                            led_id,
                        ),
                    )
                    c_id = cur_c.lastrowid
                    existing_customers[name.upper()] = c_id
                    stats["customers_inserted"] += 1
                cust_map[leg_id] = c_id
                _ensure_legacy_map(conn, "customer_by_ledger", leg_id, c_id)

        # ── Step 3: Purchases (> cutoff_date, plus linking existing <= cutoff_date) ──
        existing_pur_by_vh = {
            r[1]: r[0] for r in cur.execute("SELECT id, voucher_no FROM purchase_invoices").fetchall() if r[1]
        }
        pur_lines_by_h = defaultdict(list)
        for l in dump.iter_rows("invoiceitemdetail"):
            pur_lines_by_h[str(l[1])].append(l)
        pur_acct_by_h = defaultdict(list)
        for a in dump.iter_rows("invoicevhdetail"):
            if len(a) >= 7:
                pur_acct_by_h[str(a[3])].append(a)

        for r in dump.iter_rows("invoicevhheader"):
            leg_id = str(r[0])
            if leg_id in pur_map:
                continue
            v_date = _date(r[4])
            fy_name = fy_names.get(fy_map.get(str(r[1])), legacy_fy_names.get(r[1], "2026-2027"))
            voucher_no = f"{fy_name}-{_text(r[2]) or 'Credit'}-{r[3]}"

            if voucher_no in existing_pur_by_vh:
                tgt_pid = existing_pur_by_vh[voucher_no]
                pur_map[leg_id] = tgt_pid
                _ensure_legacy_map(conn, "purchase", leg_id, tgt_pid)
                stats["purchases_linked"] += 1
                continue

            if v_date <= cutoff_date:
                continue

            supp_target = supp_map.get(str(r[8]))
            if not supp_target:
                raise RuntimeError(f"Unmapped supplier legacy ledger ID {r[8]} on purchase {leg_id}")

            cur_p = conn.execute(
                """INSERT INTO purchase_invoices (
                       voucher_no, voucher_date, voucher_time, purchase_type,
                       supplier_id, invoice_no, invoice_date,
                       invoice_net_amount, bill_discount, due_date,
                       total_amount, gst_amount, debit_note_amount,
                       other_amount, paid_amount, round_off, net_amount, remarks
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    voucher_no, v_date, _text(r[5]), _text(r[2]) or "Credit",
                    supp_target, _text(r[9]), _date(r[10]),
                    _number(r[12]), _number(r[15]), _date(r[11]),
                    _number(r[12]), _number(r[19]), _number(r[17]),
                    _number(r[18]), _number(r[20]), _number(r[16]),
                    _number(r[7]), f"Legacy invoicevhheader ID {leg_id}; {_text(r[6])}".strip("; "),
                ),
            )
            new_pid = cur_p.lastrowid
            pur_map[leg_id] = new_pid
            existing_pur_by_vh[voucher_no] = new_pid
            _ensure_legacy_map(conn, "purchase", leg_id, new_pid)
            stats["purchases_inserted"] += 1

            for l in pur_lines_by_h.get(leg_id, []):
                tgt_item = item_map.get(str(l[2]))
                if not tgt_item:
                    continue
                batch_str = _text(l[3])
                _bid, b_created = _resolve_batch_id(
                    conn, tgt_item, batch_str,
                    expiry=_date(l[5]), pack_size=_pack(l[4]),
                    mrp=_number(l[11]), rate=_number(l[10]), net_rate=_number(l[19]),
                )
                if b_created:
                    stats["stock_batches_inserted"] += 1
                conn.execute(
                    """INSERT INTO purchase_invoice_items (
                           purchase_invoice_id, item_id, pack_size, pay_qty,
                           free_qty, batch_no, expiry, rate, mrp, discount,
                           gst_percent, gst_amount, amount, purchase_rate, net_rate, pp
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0)""",
                    (
                        new_pid, tgt_item, _pack(l[4]), _number(l[6]),
                        _number(l[7]), batch_str, _date(l[5]),
                        _number(l[10]), _number(l[11]), _number(l[14]),
                        _number(l[16]), _number(l[17]), _number(l[15]),
                        _number(l[18]), _number(l[19]),
                    ),
                )
                stats["purchase_items_inserted"] += 1

            for a in pur_acct_by_h.get(leg_id, []):
                tgt_led = ledger_map.get(str(a[5]))
                if not tgt_led:
                    continue
                amt = _number(a[6])
                is_dr = _text(a[4]).upper() == "DR"
                conn.execute(
                    """INSERT INTO ledger_transactions (
                           ledger_id, transaction_date, transaction_time,
                           voucher_type, voucher_no, reference_type,
                           reference_id, description, debit, credit
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tgt_led, _date(a[2]) or v_date, _text(r[5]),
                        "PURCHASE", voucher_no, "PURCHASE_INVOICE", new_pid,
                        _text(a[7]), amt if is_dr else 0.0, 0.0 if is_dr else amt,
                    ),
                )
                stats["purchase_ledger_rows"] += 1

        # ── Step 4: Sales (> cutoff_date, plus linking existing <= cutoff_date) ──
        existing_sales_by_bill = {}
        existing_unmapped_walkins = defaultdict(list)
        existing_unmapped_by_pat_amt = {}
        for s_row in cur.execute(
            """SELECT s.id, s.bill_no, s.sale_date, s.patient_name, ROUND(s.net_amount, 2) AS net
               FROM sales_invoices s
               LEFT JOIN legacy_id_map m ON m.entity='sale' AND m.new_id = s.id
               WHERE m.new_id IS NULL"""
        ).fetchall():
            b = (s_row[1] or "").strip()
            if b:
                existing_sales_by_bill[b] = s_row[0]
                if "-" in b:
                    existing_sales_by_bill.setdefault(b.split("-")[-1], s_row[0])
                p = (s_row[3] or "").strip().upper()
                if p:
                    existing_unmapped_by_pat_amt[(s_row[2], p, float(s_row[4]))] = s_row[0]
            else:
                existing_unmapped_walkins[(s_row[2], float(s_row[4]))].append(s_row[0])

        all_nonblank_bills = {
            r[0] for r in cur.execute("SELECT bill_no FROM sales_invoices WHERE bill_no <> ''").fetchall()
        }
        linked_walkin_used = set()

        sale_lines_by_h = defaultdict(list)
        for l in dump.iter_rows("salesitemdetail"):
            sale_lines_by_h[str(l[1])].append(l)
        sale_acct_by_h = defaultdict(list)
        for a in dump.iter_rows("salesvhdetail"):
            if len(a) >= 7:
                sale_acct_by_h[str(a[3])].append(a)

        walkin_cust_id = cust_map.get("7")
        if walkin_cust_id is None:
            w_row = cur.execute("SELECT id FROM customers WHERE UPPER(customer_name)='WALKIN' LIMIT 1").fetchone()
            walkin_cust_id = w_row[0] if w_row else None

        for r in dump.iter_rows("salesvhheader"):
            leg_id = str(r[0])
            if leg_id in sale_map:
                continue
            v_date = _date(r[4])
            fy_name = fy_names.get(fy_map.get(str(r[1])), legacy_fy_names.get(r[1], "2026-2027"))
            bill_raw = str(int(_number(r[8]))) if _number(r[8]) else ""
            full_bill = f"{fy_name}-{bill_raw}" if bill_raw else ""
            pat_name = _text(r[10])
            net_val = round(_number(r[7]), 2)

            if v_date <= cutoff_date:
                matched_sid = None
                if bill_raw:
                    matched_sid = existing_sales_by_bill.get(full_bill) or existing_sales_by_bill.get(bill_raw)
                if matched_sid is None and pat_name:
                    matched_sid = existing_unmapped_by_pat_amt.get((v_date, pat_name.upper(), net_val))
                if matched_sid is None and not bill_raw:
                    for cid in existing_unmapped_walkins.get((v_date, net_val), []):
                        if cid not in linked_walkin_used:
                            linked_walkin_used.add(cid)
                            matched_sid = cid
                            break
                if matched_sid is not None:
                    sale_map[leg_id] = matched_sid
                    _ensure_legacy_map(conn, "sale", leg_id, matched_sid)
                    stats["sales_linked"] += 1
                continue

            # Genuinely post-cutoff sale (> 2026-11-11)
            if full_bill:
                bill_no = full_bill
                if bill_no in all_nonblank_bills:
                    bill_no = f"{full_bill}#{leg_id}"
                all_nonblank_bills.add(bill_no)
            else:
                bill_no = ""

            cust_target = cust_map.get(str(r[9])) or walkin_cust_id
            doc_leg = str(r[13]) if r[13] is not None else None
            doc_target = doc_map.get(doc_leg) if doc_leg else None
            stored_pat = pat_name if pat_name else "WALKIN"
            narration = _text(r[6])
            remarks = f"Legacy salesvhheader ID {leg_id}; BillNo {bill_raw or '0'}" + (f"; {narration}" if narration else "")

            cur_s = conn.execute(
                """INSERT INTO sales_invoices (
                       bill_no, sale_date, sale_time, sale_type, customer_id,
                       patient_name, doctor_id, discount, paid_amount,
                       total_amount, round_off, net_amount, remarks
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    bill_no, v_date, _text(r[5]), _text(r[2]) or "Cash",
                    cust_target, stored_pat, doc_target,
                    _number(r[16]), _number(r[21]), _number(r[14]),
                    _number(r[18]), _number(r[7]), remarks,
                ),
            )
            new_sid = cur_s.lastrowid
            sale_map[leg_id] = new_sid
            _ensure_legacy_map(conn, "sale", leg_id, new_sid)
            stats["sales_inserted"] += 1

            if _upsert_patient_address(conn, pat_name, _text(r[11]), cust_target, _text(r[12])):
                stats["patient_addresses_inserted"] += 1

            for l in sale_lines_by_h.get(leg_id, []):
                tgt_item = item_map.get(str(l[2]))
                if not tgt_item:
                    continue
                batch_str = _text(l[4])
                bid, b_created = _resolve_batch_id(
                    conn, tgt_item, batch_str,
                    expiry=_date(l[5]), pack_size=_pack(l[3]),
                    mrp=_number(l[6]), rate=_number(l[8]),
                )
                if b_created:
                    stats["stock_batches_inserted"] += 1
                conn.execute(
                    """INSERT INTO sales_invoice_items (
                           sales_invoice_id, item_id, stock_batch_id, pack_size,
                           location, batch_no, expiry, mrp, sale_qty,
                           discount_amount, amount
                       ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)""",
                    (
                        new_sid, tgt_item, bid, _pack(l[3]), batch_str,
                        _date(l[5]), _number(l[6]), _number(l[7]),
                        _number(l[12]), _number(l[13]),
                    ),
                )
                stats["sales_items_inserted"] += 1

            voucher_ref = bill_no if bill_no else f"{fy_name}-Cash-{r[3]}-S{leg_id}"
            for a in sale_acct_by_h.get(leg_id, []):
                tgt_led = ledger_map.get(str(a[5]))
                if not tgt_led:
                    continue
                amt = _number(a[6])
                is_dr = _text(a[4]).upper() == "DR"
                conn.execute(
                    """INSERT INTO ledger_transactions (
                           ledger_id, transaction_date, transaction_time,
                           voucher_type, voucher_no, reference_type,
                           reference_id, description, debit, credit
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        tgt_led, _date(a[2]) or v_date, _text(r[5]),
                        "SALE", voucher_ref, "COUNTER_SALE", new_sid,
                        _text(a[7]), amt if is_dr else 0.0, 0.0 if is_dr else amt,
                    ),
                )
                stats["sales_ledger_rows"] += 1

        # ── Step 5: Credit Notes (all unmapped, honoring AddedToLedger='N') ──
        existing_cn_vouchers = {r[0] for r in cur.execute("SELECT voucher_no FROM credit_notes").fetchall()}
        cn_lines_by_h = defaultdict(list)
        for l in dump.iter_rows("creditnoteitemdetail"):
            cn_lines_by_h[str(l[1])].append(l)

        for r in dump.iter_rows("creditnotevhheader"):
            leg_id = str(r[0])
            if leg_id in cn_map:
                continue
            fy_name = fy_names.get(fy_map.get(str(r[1])), legacy_fy_names.get(r[1], "2026-2027"))
            voucher_no = f"{fy_name}-{_text(r[2]) or 'CreditNote'}-{r[3]}"
            if voucher_no in existing_cn_vouchers:
                voucher_no = f"{voucher_no}#{leg_id}"
            existing_cn_vouchers.add(voucher_no)

            cust_target = cust_map.get(str(r[8])) or walkin_cust_id
            added_to_ledger = _text(r[14]) or "N"
            narration = _text(r[6])
            remarks = (
                f"Legacy creditnotevhheader ID {leg_id}; AddedToLedger='{added_to_ledger}'"
                + (" (Unposted in legacy source)" if added_to_ledger == "N" else "")
                + (f"; {narration}" if narration else "")
            )
            cur_cn = conn.execute(
                """INSERT INTO credit_notes (
                       voucher_no, voucher_date, voucher_time, cn_date,
                       cn_type, customer_id, total_amount, ledger_amount,
                       remarks, added_to_ledger, discount_pct, less_amount
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    voucher_no, _date(r[4]), _text(r[5]), _date(r[12]) or _date(r[4]),
                    _text(r[13]) or "Customer", cust_target, _number(r[7]),
                    _number(r[7]) if added_to_ledger == "Y" else 0.0,
                    remarks, added_to_ledger,
                    _number(r[10]), _number(r[11]),
                ),
            )
            new_cn_id = cur_cn.lastrowid
            cn_map[leg_id] = new_cn_id
            _ensure_legacy_map(conn, "credit_note", leg_id, new_cn_id)
            stats["credit_notes_inserted"] += 1

            for l in cn_lines_by_h.get(leg_id, []):
                tgt_item = item_map.get(str(l[4]))
                if not tgt_item:
                    continue
                batch_str = _text(l[5])
                bid, b_created = _resolve_batch_id(
                    conn, tgt_item, batch_str,
                    expiry=_date(l[7]), pack_size=_pack(l[6]),
                    mrp=_number(l[11]), rate=_number(l[12]),
                )
                if b_created:
                    stats["stock_batches_inserted"] += 1
                conn.execute(
                    """INSERT INTO credit_note_items (
                           credit_note_id, item_id, stock_batch_id, batch_no,
                           expiry, pack_size, rate, mrp, return_qty,
                           less_amount, amount, return_reason, price_factor
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 1.0)""",
                    (
                        new_cn_id, tgt_item, bid, batch_str, _date(l[7]),
                        _pack(l[6]), _number(l[12]), _number(l[11]),
                        _number(l[8]), _number(l[17]), _number(l[18]),
                    ),
                )
                stats["credit_note_items_inserted"] += 1

        # ── Step 6: Stock Balances Synchronization from dump stockbalance ──
        if sync_stock:
            for r in dump.iter_rows("stockbalance"):
                tgt_item = item_map.get(str(r[0]))
                if not tgt_item:
                    continue
                batch_str = _text(r[1]).strip()
                dump_loose = _number(r[6]) - _number(r[9])
                existing_b = cur.execute(
                    "SELECT id, stock_qty FROM stock_batches WHERE item_id = ? AND TRIM(batch_no) = ?",
                    (tgt_item, batch_str),
                ).fetchone()
                if existing_b:
                    if abs(float(existing_b[1] or 0.0) - dump_loose) > 0.001:
                        conn.execute(
                            "UPDATE stock_batches SET stock_qty = ? WHERE id = ?",
                            (dump_loose, existing_b[0]),
                        )
                        stats["stock_batches_updated"] += 1
                else:
                    conn.execute(
                        """INSERT INTO stock_batches (
                               item_id, batch_no, expiry, pack_size, mrp,
                               purchase_rate, net_rate, stock_qty
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            tgt_item, batch_str, _date(r[2]), _pack(r[7]),
                            _number(r[3]), _number(r[4]), _number(r[5]), dump_loose,
                        ),
                    )
                    stats["stock_batches_inserted"] += 1

        # ── Step 7: Post-Import Verification before COMMIT ────────────
        integ = [tuple(x) for x in cur.execute("PRAGMA integrity_check").fetchall()]
        if integ != [("ok",)]:
            raise RuntimeError(f"PRAGMA integrity_check failed: {integ}")
        fk_errs = [tuple(x) for x in cur.execute("PRAGMA foreign_key_check").fetchall()]
        if fk_errs:
            raise RuntimeError(f"PRAGMA foreign_key_check failed: {fk_errs[:5]}")
        dr, cr = cur.execute(
            "SELECT ROUND(COALESCE(SUM(debit), 0), 2), ROUND(COALESCE(SUM(credit), 0), 2) FROM ledger_transactions"
        ).fetchone()
        if round(abs(dr - cr), 2) > 0.05:
            raise RuntimeError(f"Ledger unbalanced: debit={dr}, credit={cr}")

        conn.execute("INSERT OR REPLACE INTO legacy_migration_meta (key, value) VALUES ('last_refresh_at', ?)", (stamp,))
        conn.execute("INSERT OR REPLACE INTO legacy_migration_meta (key, value) VALUES ('refresh_dump', ?)", (src_resolved.name,))

        conn.commit()
        stats["ledger_debit_total"] = dr
        stats["ledger_credit_total"] = cr
        return stats
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, help="Target SQLite database path")
    ap.add_argument("--source", default=str(ROOT / "PharmaWinner202611291150.sql"), help="Source PharmaWinner SQL dump")
    ap.add_argument("--cutoff-date", default="2026-11-11", help="Only insert transactions strictly after this YYYY-MM-DD date")
    ap.add_argument("--no-backup", action="store_true", help="Skip pre-import backup")
    ap.add_argument("--confirm-live", action="store_true", help="Required when targeting live/production databases")
    args = ap.parse_args(argv)

    target_res = Path(args.db).resolve()
    live_prod = (ROOT / "data" / "pharmacy.db").resolve()
    appdata_prod = (Path(os.environ.get("LOCALAPPDATA", "")) / "PharmacyManagementSystem" / "pharmacy.db").resolve()
    if target_res in (live_prod, appdata_prod) and not args.confirm_live:
        print(f"ERROR: Refusing to modify {target_res} without --confirm-live")
        return 1

    res = run_incremental_import(
        target_res,
        Path(args.source),
        cutoff_date=args.cutoff_date,
        make_backup=not args.no_backup,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
