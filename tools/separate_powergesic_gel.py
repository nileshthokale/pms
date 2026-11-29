"""Separate misplaced POWERGESIC GEL batch (G8515) & transactions out of POWERGESIC TABLET (id=996).

Idempotent, transactional, and strictly validates FK integrity before commit.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def separate_powergesic_gel(db_path: Path, *, make_backup: bool = True) -> dict:
    db_resolved = db_path.resolve()
    if not db_resolved.exists():
        raise FileNotFoundError(f"Database not found: {db_resolved}")

    file_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = None
    if make_backup:
        backup_dir = ROOT / "data" / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{db_resolved.parent.name}_{db_resolved.stem}_pre_powergesic_split_{file_stamp}.db"
        b_src = sqlite3.connect(str(db_resolved))
        b_dst = sqlite3.connect(str(backup_path))
        b_src.backup(b_dst)
        b_dst.close()
        b_src.close()

    conn = sqlite3.connect(str(db_resolved))
    conn.row_factory = sqlite3.Row
    stats = {
        "database": str(db_resolved),
        "backup_path": str(backup_path) if backup_path else None,
        "tablet_item_id": 996,
        "gel_item_id": None,
        "gel_item_created": False,
        "batches_moved": 0,
        "purchase_items_moved": 0,
        "sales_items_moved": 0,
        "credit_note_items_moved": 0,
        "debit_note_items_moved": 0,
        "stock_adjustments_moved": 0,
        "hold_bill_items_moved": 0,
        "ingredients_moved": 0,
    }

    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()

        tab_row = cur.execute("SELECT * FROM items WHERE id = 996").fetchone()
        if not tab_row or tab_row["item_name"].strip().upper() != "POWERGESIC":
            raise RuntimeError("Expected item_id=996 POWERGESIC not found")

        gel_unit_row = cur.execute("SELECT id FROM units WHERE UPPER(TRIM(unit_name)) = 'GEL' LIMIT 1").fetchone()
        if not gel_unit_row:
            raise RuntimeError("Unit 'GEL' not found in units table")
        gel_unit_id = gel_unit_row["id"]

        # Find or create POWERGESIC (GEL)
        existing_gel = cur.execute(
            "SELECT id FROM items WHERE UPPER(TRIM(item_name)) = 'POWERGESIC' AND unit_id = ?",
            (gel_unit_id,),
        ).fetchone()

        g8515_batch = cur.execute(
            "SELECT * FROM stock_batches WHERE id = 6702 AND batch_no = 'G8515'"
        ).fetchone()

        if existing_gel:
            gel_item_id = existing_gel["id"]
        else:
            cur_new = conn.execute(
                """INSERT INTO items (
                       item_name, unit_id, company_id, category_id, pack_size,
                       tax_structure, discount, mrp, rate, reorder_stock_level,
                       scheduled, location, pathy, dpco, legacy_tax_id, opening_stock
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0)""",
                (
                    "POWERGESIC",
                    gel_unit_id,
                    tab_row["company_id"],
                    tab_row["category_id"],
                    "1",
                    tab_row["tax_structure"],
                    tab_row["discount"],
                    float(g8515_batch["mrp"]) if g8515_batch else 155.39,
                    float(g8515_batch["purchase_rate"]) if g8515_batch else 118.39,
                    0,
                    tab_row["scheduled"],
                    tab_row["location"] or "",
                    tab_row["pathy"] or "ALLOPATHIC MEDICINES",
                    tab_row["dpco"] or "N",
                    tab_row["legacy_tax_id"],
                ),
            )
            gel_item_id = cur_new.lastrowid
            stats["gel_item_created"] = True

        stats["gel_item_id"] = gel_item_id

        # Move batch G8515 (id=6702) if still under 996
        cur.execute(
            """UPDATE stock_batches
               SET item_id = ?
               WHERE item_id = 996 AND (id = 6702 OR (TRIM(batch_no) = 'G8515' AND TRIM(pack_size) = '1'))""",
            (gel_item_id,),
        )
        stats["batches_moved"] = cur.rowcount

        # Move purchase_invoice_items for G8515
        cur.execute(
            """UPDATE purchase_invoice_items
               SET item_id = ?
               WHERE item_id = 996 AND TRIM(batch_no) = 'G8515' AND TRIM(COALESCE(pack_size, '')) = '1'""",
            (gel_item_id,),
        )
        stats["purchase_items_moved"] = cur.rowcount

        # Move sales_invoice_items referencing batch 6702 / G8515
        cur.execute(
            """UPDATE sales_invoice_items
               SET item_id = ?
               WHERE item_id = 996 AND (stock_batch_id = 6702 OR (TRIM(batch_no) = 'G8515' AND TRIM(COALESCE(pack_size, '')) = '1'))""",
            (gel_item_id,),
        )
        stats["sales_items_moved"] = cur.rowcount

        # Move any credit/debit/adjustment/hold lines if present
        cur.execute(
            "UPDATE credit_note_items SET item_id = ? WHERE item_id = 996 AND (stock_batch_id = 6702 OR TRIM(batch_no) = 'G8515')",
            (gel_item_id,),
        )
        stats["credit_note_items_moved"] = cur.rowcount

        cur.execute(
            "UPDATE debit_note_items SET item_id = ? WHERE item_id = 996 AND (stock_batch_id = 6702 OR TRIM(batch_no) = 'G8515')",
            (gel_item_id,),
        )
        stats["debit_note_items_moved"] = cur.rowcount

        cur.execute(
            "UPDATE stock_adjustments SET item_id = ? WHERE item_id = 996 AND (stock_batch_id = 6702 OR TRIM(batch_no) = 'G8515')",
            (gel_item_id,),
        )
        stats["stock_adjustments_moved"] = cur.rowcount

        cur.execute(
            "UPDATE hold_bill_items SET item_id = ? WHERE item_id = 996 AND TRIM(batch_no) = 'G8515'",
            (gel_item_id,),
        )
        stats["hold_bill_items_moved"] = cur.rowcount

        # Move DICLOFENAC GEL ingredient (id=800 / drug_name LIKE '%GEL%')
        cur.execute(
            """UPDATE item_ingredients
               SET item_id = ?
               WHERE item_id = 996
                 AND (id = 800 OR drug_id IN (SELECT id FROM drugs WHERE UPPER(drug_name) LIKE '%GEL%'))""",
            (gel_item_id,),
        )
        stats["ingredients_moved"] = cur.rowcount

        integ = [tuple(r) for r in cur.execute("PRAGMA integrity_check").fetchall()]
        if integ != [("ok",)]:
            raise RuntimeError(f"PRAGMA integrity_check failed: {integ}")
        fk_errs = [tuple(r) for r in cur.execute("PRAGMA foreign_key_check").fetchall()]
        if fk_errs:
            raise RuntimeError(f"PRAGMA foreign_key_check failed: {fk_errs[:5]}")

        conn.commit()
        return stats
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, help="Target SQLite DB path")
    ap.add_argument("--no-backup", action="store_true", help="Skip pre-change backup")
    ap.add_argument("--confirm-live", action="store_true", help="Required for live DB targets")
    args = ap.parse_args(argv)

    target_res = Path(args.db).resolve()
    live_prod = (ROOT / "data" / "pharmacy.db").resolve()
    appdata_prod = (Path(os.environ.get("LOCALAPPDATA", "")) / "PharmacyManagementSystem" / "pharmacy.db").resolve()
    if target_res in (live_prod, appdata_prod) and not args.confirm_live:
        print(f"ERROR: Refusing to modify {target_res} without --confirm-live")
        return 1

    res = separate_powergesic_gel(target_res, make_backup=not args.no_backup)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
