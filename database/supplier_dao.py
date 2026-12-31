from __future__ import annotations

from database.connection import get_connection
from database.account_roles import resolve_account_group_id
from database.name_normalize import normalize_master_name
from database.tax_structures import normalize_gstin


class SupplierDAO:

    @staticmethod
    def get_all(include_inactive: bool = False) -> list[dict]:
        conn = get_connection()
        try:
            where = "" if include_inactive else "WHERE COALESCE(s.is_active, 1) = 1"
            rows = conn.execute(
                f"""SELECT s.*, al.ledger_name, COALESCE(al.tax_no, '') AS ledger_tax_no
                   FROM suppliers s
                   LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                   {where}
                   ORDER BY s.supplier_name"""
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(supplier_id: int) -> dict | None:
        conn = get_connection()
        try:
            row = conn.execute(
                """SELECT s.*, al.ledger_name, COALESCE(al.tax_no, '') AS ledger_tax_no
                   FROM suppliers s
                   LEFT JOIN account_ledgers al ON al.id = s.ledger_id
                   WHERE s.id = ?""",
                (supplier_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _find_duplicate_name_in_conn(
        conn, name: str, exclude_id: int | None = None
    ) -> dict | None:
        target = normalize_master_name(name)
        if not target:
            return None
        if exclude_id is not None:
            rows = conn.execute(
                "SELECT id, supplier_name FROM suppliers WHERE id != ? ORDER BY id ASC",
                (exclude_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, supplier_name FROM suppliers ORDER BY id ASC"
            ).fetchall()
        for row in rows:
            existing_name = row["supplier_name"] if hasattr(row, "keys") else row[1]
            if normalize_master_name(existing_name) == target:
                existing_id = row["id"] if hasattr(row, "keys") else row[0]
                return {"id": existing_id, "supplier_name": existing_name}
        return None

    @staticmethod
    def find_duplicate_name(name: str, exclude_id: int | None = None) -> dict | None:
        """Return an existing supplier matching ``name`` after normalization."""
        if not normalize_master_name(name):
            return None
        conn = get_connection()
        try:
            return SupplierDAO._find_duplicate_name_in_conn(conn, name, exclude_id)
        finally:
            conn.close()

    @staticmethod
    def name_exists(name: str, exclude_id: int | None = None) -> bool:
        return SupplierDAO.find_duplicate_name(name, exclude_id) is not None

    # ── ledger mapping helpers ──────────────────────────────────────
    @staticmethod
    def get_ledger_id(supplier_id: int) -> int | None:
        """Return the ledger_id linked to this supplier, or None."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT ledger_id FROM suppliers WHERE id = ?",
                (supplier_id,),
            ).fetchone()
            return row["ledger_id"] if row else None
        finally:
            conn.close()

    @staticmethod
    def get_supplier_by_ledger(ledger_id: int) -> dict | None:
        """Return the supplier linked to this ledger, or None."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM suppliers WHERE ledger_id = ?",
                (ledger_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    # ── create / update ─────────────────────────────────────────────
    @staticmethod
    def insert(
        supplier_name: str,
        sales_tax_no: str = "",
        vat_or_tin: str = "",
        city: str = "",
        contact_person: str = "",
        contact_no: str = "",
        address: str = "",
        state: str = "",
        discount: float = 0.0,
        credit_limit: float = 0.0,
        credit_period: int = 0,
        vat_tin: str = "",
        opening_balance: float = 0.0,
        gstin: str = "",
    ) -> int:
        """Insert a new supplier and automatically create + link an Account Ledger.

        Returns the new supplier id.
        """
        norm_gstin = normalize_gstin(gstin)
        tax_ref = norm_gstin or sales_tax_no or vat_tin or vat_or_tin
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            dup = SupplierDAO._find_duplicate_name_in_conn(cur, supplier_name)
            if dup is not None:
                raise ValueError(
                    f"Duplicate supplier name: '{dup['supplier_name']}' already exists."
                )

            # 1. Create the supplier
            cur.execute(
                """INSERT INTO suppliers (
                    supplier_name, sales_tax_no, vat_or_tin, gstin, city,
                    contact_person, contact_no, address, state,
                    discount, credit_limit, credit_period, vat_tin, opening_balance
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    supplier_name, sales_tax_no, vat_or_tin, norm_gstin, city,
                    contact_person, contact_no, address, state,
                    discount, credit_limit, credit_period, vat_tin, opening_balance,
                ),
            )
            supplier_id = cur.lastrowid

            # 2. Create linked Account Ledger (idempotent: reuse if name exists)
            ledger_name = f"Supplier - {supplier_name}"
            ob_type = "Credit" if opening_balance >= 0 else "Debit"
            ob_amount = abs(opening_balance)

            existing = cur.execute(
                "SELECT id, account_group, account_group_id FROM account_ledgers WHERE ledger_name = ?",
                (ledger_name,),
            ).fetchone()

            if existing:
                ledger_id = existing["id"]
                if existing["account_group_id"] is None:
                    gid = resolve_account_group_id(
                        cur, existing["account_group"] or "Sundry Creditors"
                    )
                    if gid is not None:
                        cur.execute(
                            "UPDATE account_ledgers SET account_group_id = ? WHERE id = ?",
                            (gid, ledger_id),
                        )
            else:
                gid = resolve_account_group_id(cur, "Sundry Creditors")
                cur.execute(
                    """INSERT INTO account_ledgers
                        (ledger_name, account_group, account_group_id, opening_balance,
                         opening_balance_type, credit_limit, credit_period,
                         address, city, state, contact_person, contact_no, tax_no)
                    VALUES (?, 'Sundry Creditors', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ledger_name, gid, ob_amount, ob_type,
                        credit_limit, credit_period,
                        address, city, state, contact_person, contact_no,
                        tax_ref,
                    ),
                )
                ledger_id = cur.lastrowid

            # 3. Link supplier to ledger
            cur.execute(
                "UPDATE suppliers SET ledger_id = ? WHERE id = ?",
                (ledger_id, supplier_id),
            )

            conn.commit()
            return supplier_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def update(
        supplier_id: int,
        supplier_name: str,
        sales_tax_no: str = "",
        vat_or_tin: str = "",
        city: str = "",
        contact_person: str = "",
        contact_no: str = "",
        address: str = "",
        state: str = "",
        discount: float = 0.0,
        credit_limit: float = 0.0,
        credit_period: int = 0,
        vat_tin: str = "",
        opening_balance: float = 0.0,
        gstin: str = "",
    ) -> None:
        """Update supplier and sync the linked ledger name/details.

        Does NOT create a second ledger. If no ledger exists yet, creates one.
        """
        norm_gstin = normalize_gstin(gstin)
        tax_ref = norm_gstin or sales_tax_no or vat_tin or vat_or_tin
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            existing_row = cur.execute(
                "SELECT supplier_name FROM suppliers WHERE id = ?",
                (supplier_id,),
            ).fetchone()
            if existing_row is not None:
                current_sup_name = existing_row["supplier_name"]
                if normalize_master_name(supplier_name) != normalize_master_name(current_sup_name):
                    dup = SupplierDAO._find_duplicate_name_in_conn(
                        cur, supplier_name, exclude_id=supplier_id
                    )
                    if dup is not None:
                        raise ValueError(
                            f"Duplicate supplier name: '{dup['supplier_name']}' already exists."
                        )

            # 1. Update the supplier record
            cur.execute(
                """UPDATE suppliers SET
                    supplier_name = ?,
                    sales_tax_no = ?,
                    vat_or_tin = ?,
                    gstin = ?,
                    city = ?,
                    contact_person = ?,
                    contact_no = ?,
                    address = ?,
                    state = ?,
                    discount = ?,
                    credit_limit = ?,
                    credit_period = ?,
                    vat_tin = ?,
                    opening_balance = ?
                WHERE id = ?""",
                (
                    supplier_name, sales_tax_no, vat_or_tin, norm_gstin, city,
                    contact_person, contact_no, address, state,
                    discount, credit_limit, credit_period, vat_tin,
                    opening_balance,
                    supplier_id,
                ),
            )

            # 2. Sync linked ledger (create if missing)
            row = cur.execute(
                "SELECT ledger_id FROM suppliers WHERE id = ?",
                (supplier_id,),
            ).fetchone()
            ledger_id = row["ledger_id"] if row else None

            if ledger_id:
                # Update existing ledger — do NOT rename migrated ledgers that
                # do not follow the "Supplier - " naming pattern.
                existing_ledger = cur.execute(
                    "SELECT ledger_name, account_group, account_group_id "
                    "FROM account_ledgers WHERE id = ?",
                    (ledger_id,),
                ).fetchone()
                current_name = existing_ledger["ledger_name"] if existing_ledger else ""
                if current_name.startswith("Supplier - "):
                    new_ledger_name = f"Supplier - {supplier_name}"
                else:
                    new_ledger_name = current_name or f"Supplier - {supplier_name}"

                existing_gid = existing_ledger["account_group_id"] if existing_ledger else None
                if existing_gid is None:
                    grp_text = (
                        existing_ledger["account_group"]
                        if existing_ledger and existing_ledger["account_group"]
                        else "Sundry Creditors"
                    )
                    resolved_gid = resolve_account_group_id(cur, grp_text)
                else:
                    resolved_gid = existing_gid

                ob_val = float(opening_balance or 0.0)
                ob_type = "Credit" if ob_val >= 0 else "Debit"
                ob_amount = abs(ob_val)
                cur.execute(
                    """UPDATE account_ledgers SET
                        ledger_name = ?,
                        account_group_id = ?,
                        opening_balance = ?,
                        opening_balance_type = ?,
                        credit_limit = ?,
                        credit_period = ?,
                        address = ?,
                        city = ?,
                        state = ?,
                        contact_person = ?,
                        contact_no = ?,
                        tax_no = ?
                    WHERE id = ?""",
                    (
                        new_ledger_name, resolved_gid, ob_amount, ob_type,
                        credit_limit, credit_period,
                        address, city, state, contact_person, contact_no,
                        tax_ref,
                        ledger_id,
                    ),
                )
            else:
                # Create new ledger and link
                ledger_name = f"Supplier - {supplier_name}"
                ob_type = "Credit" if opening_balance >= 0 else "Debit"
                ob_amount = abs(opening_balance)
                gid = resolve_account_group_id(cur, "Sundry Creditors")

                cur.execute(
                    """INSERT INTO account_ledgers
                        (ledger_name, account_group, account_group_id, opening_balance,
                         opening_balance_type, credit_limit, credit_period,
                         address, city, state, contact_person, contact_no, tax_no)
                    VALUES (?, 'Sundry Creditors', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ledger_name, gid, ob_amount, ob_type,
                        credit_limit, credit_period,
                        address, city, state, contact_person, contact_no,
                        tax_ref,
                    ),
                )
                ledger_id = cur.lastrowid
                cur.execute(
                    "UPDATE suppliers SET ledger_id = ? WHERE id = ?",
                    (ledger_id, supplier_id),
                )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def delete(supplier_id: int) -> bool:
        """Delete supplier. Does NOT delete the linked ledger if it has transactions.

        Returns True if deleted, False if blocked (ledger has transactions).
        """
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            # Check if linked ledger has transactions
            row = cur.execute(
                "SELECT ledger_id FROM suppliers WHERE id = ?",
                (supplier_id,),
            ).fetchone()

            if row and row["ledger_id"]:
                txn_count = cur.execute(
                    "SELECT COUNT(*) FROM ledger_transactions WHERE ledger_id = ?",
                    (row["ledger_id"],),
                ).fetchone()[0]
                if txn_count > 0:
                    conn.rollback()
                    return False

            cur.execute("DELETE FROM suppliers WHERE id = ?", (supplier_id,))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
