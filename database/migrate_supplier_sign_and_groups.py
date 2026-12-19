"""
Migration: Supplier Opening-Balance Sign Normalisation + NULL account_group_id Cleanup

Idempotent, transactional cleanup migration addressing two issues discovered in
the 2026-12-19 Trial Balance / Balance Sheet audit:

1. Supplier opening-balance sign landmine:
   Legacy PharmaWinner migration stored raw signed opening balances in
   ``suppliers.opening_balance`` (negative = Credit payable), while
   ``SupplierDAO`` assumes ``opening_balance >= 0`` means Credit. Editing any
   migrated supplier in Supplier Master would flip its ledger opening balance
   from Credit to Debit (2× swing).

   Rule: for every supplier where
     - ``suppliers.opening_balance < 0``, AND
     - linked ``account_ledgers.opening_balance_type == 'Credit'``, AND
     - ``ABS(ABS(suppliers.opening_balance) - account_ledgers.opening_balance) <= 0.005``
   set ``suppliers.opening_balance = ABS(suppliers.opening_balance)``.
   Any supplier that does NOT match this rule is reported, never modified.

2. Missing ``account_ledgers.account_group_id`` cleanup:
   Resolves ``account_group_id`` dynamically from ``account_groups`` by name
   (never hardcoded IDs) using ``database.account_roles.resolve_account_group_id``
   (driven by ``_CLASSIFICATION_MAP``).  For ``"Investments"``, maps only if an
   ``"Investments"`` group exists in ``account_groups``; otherwise leaves
   unmapped and reports.

   Targeted reversible override (pending owner confirmation):
   Ledger ``id=67`` (``DISCOUNT GIVEN``, text ``'Investments'``, zero opening
   balance, zero transactions) is mapped to ``'Operating Expenses'`` if that
   group exists in ``account_groups``, and flagged in ``reversible_overrides``.

Safety:
- Never touches ``account_ledgers.opening_balance``,
  ``account_ledgers.opening_balance_type``, or ``ledger_transactions``.
- Never creates any Opening Balance Difference / Capital ledger.
- Trial Balance totals are mathematically unchanged.
- Transactional: rolls back on error or when ``dry_run=True``.
- Idempotent: running a second time changes 0 rows.

Usage (always back up the database first!):
    python -m database.migrate_supplier_sign_and_groups --dry-run
    python -m database.migrate_supplier_sign_and_groups --apply
    python -m database.migrate_supplier_sign_and_groups --db-path path/to/copy.db --apply
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from typing import Optional

from database.account_roles import resolve_account_group_id
from database.connection import get_connection

EPSILON = 0.005


def _connect(db_path: Optional[str]) -> sqlite3.Connection:
    if db_path is not None:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn
    return get_connection()


def run_migration(
    db_path: Optional[str] = None,
    dry_run: bool = False,
) -> dict:
    """Run supplier sign normalisation and NULL account_group_id cleanup.

    Args:
        db_path: Optional explicit SQLite file path. When None, uses
                 ``database.connection.get_connection()`` (respects
                 ``PHARMACY_DB``).
        dry_run: When True, executes all checks and updates inside a
                 transaction and then rolls back instead of committing.

    Returns:
        Structured summary dict suitable for inspection, logging, and tests.
    """
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("BEGIN")

        # ── Verify account_groups dynamically by name ─────────────────
        group_rows = cur.execute(
            "SELECT id, group_name FROM account_groups ORDER BY id"
        ).fetchall()
        name_to_id: dict[str, int] = {r["group_name"]: r["id"] for r in group_rows}

        # ── 1. Supplier opening-balance sign normalisation ────────────
        suppliers_normalized: list[dict] = []
        suppliers_flagged: list[dict] = []

        sup_rows = cur.execute(
            """
            SELECT
                s.id AS supplier_id,
                s.supplier_name,
                s.opening_balance AS sup_ob,
                s.ledger_id,
                l.id AS resolved_ledger_id,
                l.ledger_name,
                l.opening_balance AS led_ob,
                l.opening_balance_type AS led_type
            FROM suppliers s
            LEFT JOIN account_ledgers l ON l.id = s.ledger_id
            ORDER BY s.id
            """
        ).fetchall()

        for row in sup_rows:
            sup_ob = float(row["sup_ob"] or 0.0)
            led_id = row["resolved_ledger_id"]
            led_ob = float(row["led_ob"] or 0.0)
            led_type = row["led_type"] or ""

            if sup_ob < -EPSILON:
                if (
                    led_id is not None
                    and led_type == "Credit"
                    and abs(abs(sup_ob) - led_ob) <= EPSILON
                ):
                    new_ob = abs(sup_ob)
                    cur.execute(
                        "UPDATE suppliers SET opening_balance = ? WHERE id = ?",
                        (new_ob, row["supplier_id"]),
                    )
                    suppliers_normalized.append(
                        {
                            "supplier_id": row["supplier_id"],
                            "supplier_name": row["supplier_name"],
                            "ledger_id": led_id,
                            "ledger_name": row["ledger_name"],
                            "old_opening_balance": round(sup_ob, 2),
                            "new_opening_balance": round(new_ob, 2),
                            "ledger_opening_type": led_type,
                        }
                    )
                else:
                    if led_id is None:
                        reason = "no linked account_ledgers row"
                    elif led_type != "Credit":
                        reason = f"linked ledger opening_balance_type is {led_type!r} (expected 'Credit')"
                    else:
                        reason = (
                            f"ABS amount mismatch (supplier={abs(sup_ob):.2f}, "
                            f"ledger={led_ob:.2f})"
                        )
                    suppliers_flagged.append(
                        {
                            "supplier_id": row["supplier_id"],
                            "supplier_name": row["supplier_name"],
                            "ledger_id": led_id,
                            "sup_opening_balance": round(sup_ob, 2),
                            "ledger_opening_balance": round(led_ob, 2),
                            "ledger_opening_type": led_type,
                            "reason": reason,
                        }
                    )
            elif sup_ob > EPSILON:
                # Verify positive supplier opening balances also match Credit convention
                if (
                    led_id is None
                    or led_type != "Credit"
                    or abs(sup_ob - led_ob) > EPSILON
                ):
                    suppliers_flagged.append(
                        {
                            "supplier_id": row["supplier_id"],
                            "supplier_name": row["supplier_name"],
                            "ledger_id": led_id,
                            "sup_opening_balance": round(sup_ob, 2),
                            "ledger_opening_balance": round(led_ob, 2),
                            "ledger_opening_type": led_type,
                            "reason": "positive supplier opening does not match Credit ledger opening",
                        }
                    )

        # ── 2. NULL account_group_id cleanup ──────────────────────────
        groups_assigned: list[dict] = []
        reversible_overrides: list[dict] = []
        groups_unmapped: list[dict] = []

        null_ledgers = cur.execute(
            """
            SELECT
                l.id,
                l.ledger_name,
                l.account_group,
                COALESCE(l.opening_balance, 0.0) AS opening_balance,
                COUNT(t.id) AS txn_count
            FROM account_ledgers l
            LEFT JOIN ledger_transactions t ON t.ledger_id = l.id
            WHERE l.account_group_id IS NULL
            GROUP BY l.id, l.ledger_name, l.account_group, l.opening_balance
            ORDER BY l.id
            """
        ).fetchall()

        id_to_name = {gid: gname for gname, gid in name_to_id.items()}

        for row in null_ledgers:
            lid = row["id"]
            lname = row["ledger_name"]
            grp_text = (row["account_group"] or "").strip()
            ob = float(row["opening_balance"] or 0.0)
            txn_count = int(row["txn_count"] or 0)

            gid = resolve_account_group_id(cur, grp_text, name_to_id)
            note = ""

            if (
                gid is None
                and lid == 67
                and lname == "DISCOUNT GIVEN"
                and grp_text == "Investments"
                and abs(ob) <= EPSILON
                and txn_count == 0
                and "Operating Expenses" in name_to_id
            ):
                gid = name_to_id["Operating Expenses"]
                note = (
                    "Reversible override pending owner confirmation "
                    "(legacy 'Investments', zero opening balance, zero transactions)"
                )
                reversible_overrides.append(
                    {
                        "ledger_id": lid,
                        "ledger_name": lname,
                        "account_group": grp_text,
                        "assigned_group_id": gid,
                        "assigned_group_name": "Operating Expenses",
                        "note": note,
                    }
                )

            if gid is not None:
                cur.execute(
                    "UPDATE account_ledgers SET account_group_id = ? "
                    "WHERE id = ? AND account_group_id IS NULL",
                    (gid, lid),
                )
                groups_assigned.append(
                    {
                        "ledger_id": lid,
                        "ledger_name": lname,
                        "account_group": grp_text,
                        "assigned_group_id": gid,
                        "assigned_group_name": id_to_name.get(gid, ""),
                        "note": note,
                    }
                )
            else:
                groups_unmapped.append(
                    {
                        "ledger_id": lid,
                        "ledger_name": lname,
                        "account_group": grp_text,
                        "opening_balance": round(ob, 2),
                        "txn_count": txn_count,
                        "reason": (
                            "No 'Investments' group in account_groups"
                            if grp_text == "Investments"
                            else f"No mapping for account_group {grp_text!r}"
                        ),
                    }
                )

        if dry_run:
            conn.rollback()
            status = "dry_run"
        else:
            conn.commit()
            status = "success"

        return {
            "status": status,
            "account_groups_resolved": name_to_id,
            "suppliers_normalized_count": len(suppliers_normalized),
            "suppliers_normalized": suppliers_normalized,
            "suppliers_flagged_count": len(suppliers_flagged),
            "suppliers_flagged": suppliers_flagged,
            "groups_assigned_count": len(groups_assigned),
            "groups_assigned": groups_assigned,
            "reversible_overrides": reversible_overrides,
            "groups_unmapped_count": len(groups_unmapped),
            "groups_unmapped": groups_unmapped,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _main() -> None:
    parser = argparse.ArgumentParser(
        description="Normalize migrated supplier opening-balance signs and assign missing account_group_id values."
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Explicit SQLite DB path (default: uses PHARMACY_DB / database.connection).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes and roll back (no database modifications).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Commit changes to the target database (back up first!).",
    )
    args = parser.parse_args()
    result = run_migration(db_path=args.db_path, dry_run=args.dry_run)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    _main()
