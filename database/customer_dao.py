from __future__ import annotations

from database.connection import get_connection
from database.account_roles import resolve_account_group_id
from database.name_normalize import normalize_master_name
from database.tax_structures import normalize_gstin


class PatientOption(str):
    """Patient name suggestion with optional saved address context.

    Subclasses str so that isinstance(opt, str) and opt == 'NAME' remain true
    for full backward compatibility with any code expecting string suggestions.
    """
    def __new__(cls, name: str, address: str = "", is_duplicate: bool = False, contact_no: str = ""):
        clean_name = " ".join((name or "").split()).strip()
        obj = str.__new__(cls, clean_name)
        obj.name = clean_name
        clean_addr = " ".join((address or "").split()).strip()
        obj.address = clean_addr
        raw_contact = "".join(c for c in str(contact_no or "") if c.isdigit())
        if raw_contact.startswith("91") and len(raw_contact) == 12:
            raw_contact = raw_contact[2:]
        elif raw_contact.startswith("0") and len(raw_contact) == 11:
            raw_contact = raw_contact[1:]
        obj.contact_no = raw_contact[:10]
        # Show address in parentheses when disambiguation is needed for duplicate names
        obj.display_text = f"{clean_name}  ({clean_addr})" if (is_duplicate and clean_addr) else clean_name
        return obj


class CustomerDAO:

    @staticmethod
    def get_all(include_inactive: bool = False) -> list[dict]:
        conn = get_connection()
        try:
            where = "" if include_inactive else "WHERE COALESCE(c.is_active, 1) = 1"
            rows = conn.execute(
                f"""SELECT c.*, al.ledger_name, COALESCE(al.tax_no, '') AS ledger_tax_no
                   FROM customers c
                   LEFT JOIN account_ledgers al ON al.id = c.ledger_id
                   {where}
                   ORDER BY c.customer_name"""
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(customer_id: int) -> dict | None:
        conn = get_connection()
        try:
            row = conn.execute(
                """SELECT c.*, al.ledger_name, COALESCE(al.tax_no, '') AS ledger_tax_no
                   FROM customers c
                   LEFT JOIN account_ledgers al ON al.id = c.ledger_id
                   WHERE c.id = ?""",
                (customer_id,),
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
                "SELECT id, customer_name FROM customers WHERE id != ? ORDER BY id ASC",
                (exclude_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, customer_name FROM customers ORDER BY id ASC"
            ).fetchall()
        for row in rows:
            existing_name = row["customer_name"] if hasattr(row, "keys") else row[1]
            if normalize_master_name(existing_name) == target:
                existing_id = row["id"] if hasattr(row, "keys") else row[0]
                return {"id": existing_id, "customer_name": existing_name}
        return None

    @staticmethod
    def find_duplicate_name(name: str, exclude_id: int | None = None) -> dict | None:
        """Return an existing customer matching ``name`` after normalization."""
        if not normalize_master_name(name):
            return None
        conn = get_connection()
        try:
            return CustomerDAO._find_duplicate_name_in_conn(conn, name, exclude_id)
        finally:
            conn.close()

    @staticmethod
    def name_exists(name: str, exclude_id: int | None = None) -> bool:
        return CustomerDAO.find_duplicate_name(name, exclude_id) is not None

    @staticmethod
    def search(name: str, include_inactive: bool = False) -> list[dict]:
        conn = get_connection()
        try:
            active_clause = "" if include_inactive else "AND COALESCE(c.is_active, 1) = 1"
            rows = conn.execute(
                f"""SELECT c.*, al.ledger_name, COALESCE(al.tax_no, '') AS ledger_tax_no
                   FROM customers c
                   LEFT JOIN account_ledgers al ON al.id = c.ledger_id
                   WHERE c.customer_name LIKE ?
                   {active_clause}
                   ORDER BY c.customer_name""",
                (f"{name.strip()}%",),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    # ── ledger mapping helpers ──────────────────────────────────────
    @staticmethod
    def get_ledger_id(customer_id: int) -> int | None:
        """Return the ledger_id linked to this customer, or None."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT ledger_id FROM customers WHERE id = ?",
                (customer_id,),
            ).fetchone()
            return row["ledger_id"] if row else None
        finally:
            conn.close()

    @staticmethod
    def get_customer_by_ledger(ledger_id: int) -> dict | None:
        """Return the customer linked to this ledger, or None."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM customers WHERE ledger_id = ?",
                (ledger_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def get_or_create_walkin() -> int:
        """Return the id of an existing WALKIN customer, or create one if none exists."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT id FROM customers WHERE UPPER(TRIM(customer_name)) = 'WALKIN' AND COALESCE(is_active, 1) = 1 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT id FROM customers WHERE UPPER(TRIM(customer_name)) = 'WALKIN CUSTOMER' AND COALESCE(is_active, 1) = 1 ORDER BY id ASC LIMIT 1"
                ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT id FROM customers WHERE UPPER(TRIM(customer_name)) LIKE 'WALKIN%' AND COALESCE(is_active, 1) = 1 ORDER BY id ASC LIMIT 1"
                ).fetchone()
            if row:
                return row["id"]
        finally:
            conn.close()
        return CustomerDAO.insert("WALKIN")

    @staticmethod
    def _ensure_patient_addresses_table():
        conn = get_connection()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS patient_addresses (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    patient_name TEXT    NOT NULL COLLATE NOCASE,
                    address      TEXT    NOT NULL,
                    customer_id  INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                    updated_at   TEXT    DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(patient_name, address)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_patient_addresses_pat "
                "ON patient_addresses(patient_name COLLATE NOCASE)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_patient_addresses_addr "
                "ON patient_addresses(address COLLATE NOCASE)"
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO patient_addresses (patient_name, address, customer_id)
                SELECT customer_name, address, id
                FROM customers
                WHERE address IS NOT NULL AND TRIM(address) <> ''
                  AND UPPER(TRIM(customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
                """
            )
            cols = [r[1] for r in conn.execute("PRAGMA table_info(patient_addresses)").fetchall()]
            if "contact_no" not in cols:
                conn.execute("ALTER TABLE patient_addresses ADD COLUMN contact_no TEXT DEFAULT ''")
            conn.execute(
                """
                UPDATE patient_addresses
                SET contact_no = (
                    SELECT c.contact_no FROM customers c
                    WHERE c.id = patient_addresses.customer_id
                      AND c.contact_no IS NOT NULL AND TRIM(c.contact_no) <> ''
                )
                WHERE (contact_no IS NULL OR TRIM(contact_no) = '')
                  AND customer_id IS NOT NULL
                """
            )
            conn.commit()
        except Exception:
            pass
        finally:
            conn.close()

    @staticmethod
    def get_saved_mobile_for_patient(patient_name: str) -> str:
        """Return the saved mobile number (10 digits) for the specified patient name.

        Checks patient_addresses, customers, and sales_invoices in priority order.
        """
        raw = (patient_name or "").strip()
        if not raw:
            return ""
        import re
        match = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", raw)
        if match:
            clean_name = match.group(1).strip()
            if clean_name:
                raw = clean_name
        norm = " ".join(raw.split()).upper()
        if norm in ("WALKIN", "WALKIN CUSTOMER"):
            return ""

        CustomerDAO._ensure_patient_addresses_table()

        import sqlite3
        conn = get_connection()
        try:
            # 1. From patient_addresses table
            cur = conn.execute(
                """
                SELECT contact_no
                FROM patient_addresses
                WHERE UPPER(TRIM(patient_name)) = ?
                  AND contact_no IS NOT NULL AND TRIM(contact_no) <> ''
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
                """,
                (norm,),
            )
            row = cur.fetchone()
            if row:
                val = row["contact_no"] if isinstance(row, sqlite3.Row) else row[0]
                digits = "".join(c for c in str(val or "") if c.isdigit())
                if digits.startswith("91") and len(digits) == 12:
                    digits = digits[2:]
                elif digits.startswith("0") and len(digits) == 11:
                    digits = digits[1:]
                if len(digits) >= 10:
                    return digits[:10]

            # 2. From customers table (customer_name match)
            cur = conn.execute(
                """
                SELECT contact_no
                FROM customers
                WHERE UPPER(TRIM(customer_name)) = ?
                  AND contact_no IS NOT NULL AND TRIM(contact_no) <> ''
                  AND UPPER(TRIM(customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
                ORDER BY id DESC
                LIMIT 1
                """,
                (norm,),
            )
            row = cur.fetchone()
            if row:
                val = row["contact_no"] if isinstance(row, sqlite3.Row) else row[0]
                digits = "".join(c for c in str(val or "") if c.isdigit())
                if digits.startswith("91") and len(digits) == 12:
                    digits = digits[2:]
                elif digits.startswith("0") and len(digits) == 11:
                    digits = digits[1:]
                if len(digits) >= 10:
                    return digits[:10]

            # 3. From historical sales where patient_name matches and customer has contact_no
            cur = conn.execute(
                """
                SELECT c.contact_no
                FROM sales_invoices si
                JOIN customers c ON si.customer_id = c.id
                WHERE UPPER(TRIM(si.patient_name)) = ?
                  AND c.contact_no IS NOT NULL AND TRIM(c.contact_no) <> ''
                  AND UPPER(TRIM(c.customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
                ORDER BY si.sale_date DESC, si.id DESC
                LIMIT 1
                """,
                (norm,),
            )
            row = cur.fetchone()
            if row:
                val = row["contact_no"] if isinstance(row, sqlite3.Row) else row[0]
                digits = "".join(c for c in str(val or "") if c.isdigit())
                if digits.startswith("91") and len(digits) == 12:
                    digits = digits[2:]
                elif digits.startswith("0") and len(digits) == 11:
                    digits = digits[1:]
                if len(digits) >= 10:
                    return digits[:10]
        finally:
            conn.close()

        return ""

    @staticmethod
    def get_saved_addresses_for_patient(patient_name: str) -> list[str]:
        """Return distinct saved addresses for the specified patient name.

        Normalizes names (collapsing whitespace, ignoring case) and matches
        strictly to avoid false-positive address selection.
        """
        raw = (patient_name or "").strip()
        if not raw:
            return []
        import re
        match = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", raw)
        embedded_addr = ""
        if match:
            clean_name = match.group(1).strip()
            embedded_addr = match.group(2).strip()
            if clean_name:
                raw = clean_name
        norm = " ".join(raw.split()).upper()
        if norm in ("WALKIN", "WALKIN CUSTOMER"):
            return []

        CustomerDAO._ensure_patient_addresses_table()

        import sqlite3
        conn = get_connection()
        addresses: list[str] = []
        seen: set[str] = set()

        def _add(addr: str | None):
            if not addr:
                return
            cleaned = " ".join(str(addr).split()).strip()
            if not cleaned:
                return
            key = cleaned.upper()
            if key not in seen:
                seen.add(key)
                addresses.append(cleaned)

        try:
            # 1. From dedicated patient_addresses table
            cur = conn.execute(
                """
                SELECT address
                FROM patient_addresses
                WHERE UPPER(TRIM(patient_name)) = ?
                ORDER BY updated_at DESC, id DESC
                """,
                (norm,),
            )
            for row in cur.fetchall():
                _add(row["address"] if isinstance(row, sqlite3.Row) else row[0])

            # 2. Direct matches from customers table
            cur = conn.execute(
                """
                SELECT address
                FROM customers
                WHERE address IS NOT NULL AND TRIM(address) <> ''
                  AND UPPER(TRIM(customer_name)) = ?
                  AND UPPER(TRIM(customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
                ORDER BY id DESC
                """,
                (norm,),
            )
            for row in cur.fetchall():
                _add(row["address"] if isinstance(row, sqlite3.Row) else row[0])

            # 3. Historical sales where patient_name matches
            cur = conn.execute(
                """
                SELECT c.address
                FROM sales_invoices si
                JOIN customers c ON si.customer_id = c.id
                WHERE c.address IS NOT NULL AND TRIM(c.address) <> ''
                  AND UPPER(TRIM(c.customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
                  AND UPPER(TRIM(si.patient_name)) = ?
                ORDER BY si.sale_date DESC, si.id DESC
                LIMIT 100
                """,
                (norm,),
            )
            for row in cur.fetchall():
                _add(row["address"] if isinstance(row, sqlite3.Row) else row[0])

            # If embedded address was extracted and no addresses found, include embedded address
            if embedded_addr and not addresses:
                _add(embedded_addr)
        finally:
            conn.close()

        return addresses

    @staticmethod
    def get_matching_patients(query: str = "", limit: int = 50) -> list[PatientOption]:
        """Search existing patient and customer records in SQLite for matching patients.

        Queries:
          1. patient_addresses (saved mapping of patient_name -> address)
          2. customers (customer_name -> address, excluding WALKIN)
          3. sales_invoices (distinct patient_name, excluding WALKIN)

        Matches case-insensitively across words, prioritizes exact and prefix matches,
        and includes address context for disambiguation.
        """
        CustomerDAO._ensure_patient_addresses_table()

        clean = " ".join((query or "").split()).strip()

        import sqlite3
        conn = get_connection()
        try:
            clauses = []
            params = []
            if clean:
                clauses.append("patient_name LIKE ?")
                params.append(f"{clean}%")
            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else "WHERE 1=1"

            sql = f"""
            WITH combined AS (
                SELECT patient_name, address, contact_no, 1 as priority
                FROM patient_addresses
                WHERE patient_name IS NOT NULL AND TRIM(patient_name) <> ''
                  AND UPPER(TRIM(patient_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')

                UNION ALL

                SELECT customer_name as patient_name, address, contact_no, 2 as priority
                FROM customers
                WHERE customer_name IS NOT NULL AND TRIM(customer_name) <> ''
                  AND COALESCE(is_active, 1) = 1
                  AND UPPER(TRIM(customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')

                UNION ALL

                SELECT patient_name, '' as address, '' as contact_no, 3 as priority
                FROM sales_invoices
                WHERE patient_name IS NOT NULL AND TRIM(patient_name) <> ''
                  AND UPPER(TRIM(patient_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
            )
            SELECT patient_name, address, contact_no, priority
            FROM combined
            {where_sql}
            ORDER BY
                CASE
                    WHEN UPPER(TRIM(patient_name)) = UPPER(?) THEN 1
                    WHEN UPPER(TRIM(patient_name)) LIKE UPPER(?) || '%' THEN 2
                    ELSE 3
                END,
                priority ASC,
                patient_name ASC,
                address ASC
            """
            cur = conn.execute(sql, params + [clean, clean])
            rows = cur.fetchall()

            raw_items = []
            seen = set()
            name_counts = {}
            for row in rows:
                name = " ".join(str(row[0] if not isinstance(row, sqlite3.Row) else row["patient_name"] or "").split()).strip()
                addr = " ".join(str(row[1] if not isinstance(row, sqlite3.Row) else row["address"] or "").split()).strip()
                cnt = str(row[2] if not isinstance(row, sqlite3.Row) else row["contact_no"] or "").strip()
                if not name:
                    continue
                key = (name.upper(), addr.upper())
                if key in seen:
                    continue
                seen.add(key)
                raw_items.append((name, addr, cnt))
                name_counts[name.upper()] = name_counts.get(name.upper(), 0) + 1
                if len(raw_items) >= limit:
                    break

            results: list[PatientOption] = []
            for name, addr, cnt in raw_items:
                is_dup = name_counts.get(name.upper(), 0) > 1
                results.append(PatientOption(name, addr, is_duplicate=is_dup, contact_no=cnt))
            return results
        finally:
            conn.close()

    @staticmethod
    def get_distinct_addresses(query: str = "") -> list[tuple[str, str]]:
        """Return distinct saved addresses matching query as (clean_address, display_text).

        Includes matching address and associated patient/customer name for context.
        """
        CustomerDAO._ensure_patient_addresses_table()

        text = " ".join((query or "").split()).strip()
        pattern = f"%{text}%" if text else "%"

        import sqlite3
        conn = get_connection()
        results: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(clean_addr: str):
            clean = " ".join((clean_addr or "").split()).strip()
            if not clean:
                return
            key = clean.upper()
            if key not in seen:
                seen.add(key)
                results.append((clean, clean))

        try:
            # 1. From patient_addresses table
            cur = conn.execute(
                """
                SELECT address
                FROM patient_addresses
                WHERE address IS NOT NULL AND TRIM(address) <> ''
                  AND address COLLATE NOCASE LIKE ?
                ORDER BY updated_at DESC, id DESC
                LIMIT 50
                """,
                (pattern,),
            )
            for row in cur.fetchall():
                c_addr = row["address"] if isinstance(row, sqlite3.Row) else row[0]
                _add(c_addr)

            # 2. From customers table
            cur = conn.execute(
                """
                SELECT address
                FROM customers
                WHERE address IS NOT NULL AND TRIM(address) <> ''
                  AND address COLLATE NOCASE LIKE ?
                  AND UPPER(TRIM(customer_name)) NOT IN ('WALKIN', 'WALKIN CUSTOMER')
                ORDER BY address ASC
                LIMIT 50
                """,
                (pattern,),
            )
            for row in cur.fetchall():
                c_addr = row["address"] if isinstance(row, sqlite3.Row) else row[0]
                _add(c_addr)
        finally:
            conn.close()

        # Prioritize addresses that start with the query
        if text:
            upper_q = text.upper()
            starts = [r for r in results if r[0].upper().startswith(upper_q)]
            others = [r for r in results if not r[0].upper().startswith(upper_q)]
            return (starts + others)[:50]

        return results[:50]

    @staticmethod
    def save_patient_address(
        patient_name: str,
        address: str,
        customer_id: int | None = None,
        contact_no: str = "",
    ) -> None:
        """Preserve the patient's address and mobile number in accordance with the existing data model."""
        clean_addr = " ".join((address or "").split()).strip()
        clean_pat = " ".join((patient_name or "").split()).strip()

        clean_contact = "".join(c for c in (contact_no or "") if c.isdigit())
        if clean_contact.startswith("91") and len(clean_contact) == 12:
            clean_contact = clean_contact[2:]
        elif clean_contact.startswith("0") and len(clean_contact) == 11:
            clean_contact = clean_contact[1:]
        clean_contact = clean_contact[:10]

        if not clean_addr and not clean_contact:
            return

        CustomerDAO._ensure_patient_addresses_table()

        import sqlite3
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            walkin_ids = set()
            for r in cur.execute(
                "SELECT id FROM customers WHERE UPPER(TRIM(customer_name)) IN ('WALKIN', 'WALKIN CUSTOMER')"
            ).fetchall():
                walkin_ids.add(r[0] if not isinstance(r, sqlite3.Row) else r["id"])

            is_named_customer = customer_id is not None and customer_id not in walkin_ids

            pat_key = clean_pat if clean_pat else "WALKIN"

            # 1. Dedicated patient_addresses persistence
            if clean_addr:
                cur.execute(
                    """
                    SELECT id, contact_no FROM patient_addresses
                    WHERE UPPER(TRIM(patient_name)) = UPPER(TRIM(?))
                      AND UPPER(TRIM(address)) = UPPER(TRIM(?))
                    """,
                    (pat_key, clean_addr),
                )
                existing_pa = cur.fetchone()
                if existing_pa:
                    pa_id = existing_pa[0] if not isinstance(existing_pa, sqlite3.Row) else existing_pa["id"]
                    old_cnt = existing_pa[1] if not isinstance(existing_pa, sqlite3.Row) else existing_pa["contact_no"]
                    cnt_to_save = clean_contact if clean_contact else (old_cnt or "")
                    cur.execute(
                        """
                        UPDATE patient_addresses
                        SET customer_id = COALESCE(?, customer_id),
                            contact_no = ?,
                            updated_at = datetime('now', 'localtime')
                        WHERE id = ?
                        """,
                        (customer_id, cnt_to_save, pa_id),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO patient_addresses (patient_name, address, customer_id, contact_no, updated_at)
                        VALUES (?, ?, ?, ?, datetime('now', 'localtime'))
                        """,
                        (pat_key, clean_addr, customer_id, clean_contact),
                    )
            elif clean_contact and clean_pat and clean_pat.upper() not in ("WALKIN", "WALKIN CUSTOMER"):
                cur.execute(
                    """
                    UPDATE patient_addresses
                    SET contact_no = ?
                    WHERE UPPER(TRIM(patient_name)) = UPPER(TRIM(?))
                      AND (contact_no IS NULL OR TRIM(contact_no) = '')
                    """,
                    (clean_contact, clean_pat),
                )

            # 2. If customer_id is a named customer, update their registered address & contact
            if is_named_customer:
                if clean_addr:
                    cur.execute(
                        "UPDATE customers SET address = ? WHERE id = ?",
                        (clean_addr, customer_id),
                    )
                    cur.execute(
                        """
                        UPDATE account_ledgers SET address = ?
                        WHERE id = (SELECT ledger_id FROM customers WHERE id = ?)
                        """,
                        (clean_addr, customer_id),
                    )
                if clean_contact:
                    cur.execute(
                        """
                        UPDATE customers
                        SET contact_no = ?
                        WHERE id = ? AND (contact_no IS NULL OR TRIM(contact_no) = '')
                        """,
                        (clean_contact, customer_id),
                    )
                    cur.execute(
                        """
                        UPDATE account_ledgers
                        SET contact_no = ?
                        WHERE id = (SELECT ledger_id FROM customers WHERE id = ?)
                          AND (contact_no IS NULL OR TRIM(contact_no) = '')
                        """,
                        (clean_contact, customer_id),
                    )
                conn.commit()
                return

            # 3. If patient name matches an existing registered customer, keep their address/contact updated safely
            if clean_pat and clean_pat.upper() not in ("WALKIN", "WALKIN CUSTOMER"):
                cur.execute(
                    "SELECT id, ledger_id, contact_no FROM customers WHERE UPPER(TRIM(customer_name)) = UPPER(TRIM(?))",
                    (clean_pat,),
                )
                existing = cur.fetchone()
                if existing:
                    cid = existing[0] if not isinstance(existing, sqlite3.Row) else existing["id"]
                    lid = existing[1] if not isinstance(existing, sqlite3.Row) else existing["ledger_id"]
                    if clean_addr:
                        cur.execute(
                            "UPDATE customers SET address = ? WHERE id = ?",
                            (clean_addr, cid),
                        )
                        if lid:
                            cur.execute(
                                "UPDATE account_ledgers SET address = ? WHERE id = ?",
                                (clean_addr, lid),
                            )
                    if clean_contact:
                        cur.execute(
                            """
                            UPDATE customers
                            SET contact_no = ?
                            WHERE id = ? AND (contact_no IS NULL OR TRIM(contact_no) = '')
                            """,
                            (clean_contact, cid),
                        )
                        if lid:
                            cur.execute(
                                """
                                UPDATE account_ledgers
                                SET contact_no = ?
                                WHERE id = ? AND (contact_no IS NULL OR TRIM(contact_no) = '')
                                """,
                                (clean_contact, lid),
                            )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ── create / update ─────────────────────────────────────────────
    @staticmethod
    def insert(
        customer_name: str,
        city: str = "",
        contact_person: str = "",
        contact_no: str = "",
        address: str = "",
        state: str = "",
        discount: float = 0.0,
        credit_limit: float = 0.0,
        credit_period: int = 0,
        opening_balance: float = 0.0,
        gstin: str = "",
    ) -> int:
        """Insert a new customer and automatically create + link an Account Ledger.

        Returns the new customer id.
        """
        clean_gstin = normalize_gstin(gstin)
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            dup = CustomerDAO._find_duplicate_name_in_conn(cur, customer_name)
            if dup is not None:
                raise ValueError(
                    f"Duplicate customer name: '{dup['customer_name']}' already exists."
                )

            # 1. Create the customer
            cur.execute(
                """INSERT INTO customers (
                    customer_name, city, contact_person, contact_no,
                    address, state, discount, credit_limit,
                    credit_period, opening_balance, gstin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    customer_name, city, contact_person, contact_no,
                    address, state, discount, credit_limit,
                    credit_period, opening_balance, clean_gstin,
                ),
            )
            customer_id = cur.lastrowid

            # 2. Create linked Account Ledger (idempotent: reuse if name exists)
            ledger_name = f"Customer - {customer_name}"
            ob_type = "Debit" if opening_balance >= 0 else "Credit"
            ob_amount = abs(opening_balance)

            existing = cur.execute(
                "SELECT id, account_group, account_group_id FROM account_ledgers WHERE ledger_name = ?",
                (ledger_name,),
            ).fetchone()

            if existing:
                ledger_id = existing["id"]
                if existing["account_group_id"] is None:
                    gid = resolve_account_group_id(
                        cur, existing["account_group"] or "Sundry Debtors"
                    )
                    if gid is not None:
                        cur.execute(
                            "UPDATE account_ledgers SET account_group_id = ? WHERE id = ?",
                            (gid, ledger_id),
                        )
                if clean_gstin:
                    cur.execute(
                        "UPDATE account_ledgers SET tax_no = ? WHERE id = ? AND (tax_no IS NULL OR TRIM(tax_no) = '')",
                        (clean_gstin, ledger_id),
                    )
            else:
                gid = resolve_account_group_id(cur, "Sundry Debtors")
                cur.execute(
                    """INSERT INTO account_ledgers
                        (ledger_name, account_group, account_group_id, opening_balance,
                         opening_balance_type, credit_limit, credit_period,
                         address, city, state, contact_person, contact_no, tax_no)
                    VALUES (?, 'Sundry Debtors', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ledger_name, gid, ob_amount, ob_type,
                        credit_limit, credit_period,
                        address, city, state, contact_person, contact_no, clean_gstin,
                    ),
                )
                ledger_id = cur.lastrowid

            # 3. Link customer to ledger
            cur.execute(
                "UPDATE customers SET ledger_id = ? WHERE id = ?",
                (ledger_id, customer_id),
            )

            conn.commit()
            return customer_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def update(
        customer_id: int,
        customer_name: str,
        city: str = "",
        contact_person: str = "",
        contact_no: str = "",
        address: str = "",
        state: str = "",
        discount: float = 0.0,
        credit_limit: float = 0.0,
        credit_period: int = 0,
        opening_balance: float = 0.0,
        gstin: str | None = None,
    ) -> None:
        """Update customer and sync the linked ledger name/details.

        Does NOT create a second ledger. If no ledger exists yet, creates one.
        """
        clean_gstin = normalize_gstin(gstin) if gstin is not None else None
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            existing_row = cur.execute(
                "SELECT customer_name FROM customers WHERE id = ?",
                (customer_id,),
            ).fetchone()
            if existing_row is not None:
                current_cust_name = existing_row["customer_name"]
                if normalize_master_name(customer_name) != normalize_master_name(current_cust_name):
                    dup = CustomerDAO._find_duplicate_name_in_conn(
                        cur, customer_name, exclude_id=customer_id
                    )
                    if dup is not None:
                        raise ValueError(
                            f"Duplicate customer name: '{dup['customer_name']}' already exists."
                        )

            # 1. Update the customer record
            if clean_gstin is not None:
                cur.execute(
                    """UPDATE customers SET
                        customer_name = ?,
                        city = ?,
                        contact_person = ?,
                        contact_no = ?,
                        address = ?,
                        state = ?,
                        discount = ?,
                        credit_limit = ?,
                        credit_period = ?,
                        opening_balance = ?,
                        gstin = ?
                    WHERE id = ?""",
                    (
                        customer_name, city, contact_person, contact_no,
                        address, state, discount, credit_limit,
                        credit_period, opening_balance, clean_gstin,
                        customer_id,
                    ),
                )
            else:
                cur.execute(
                    """UPDATE customers SET
                        customer_name = ?,
                        city = ?,
                        contact_person = ?,
                        contact_no = ?,
                        address = ?,
                        state = ?,
                        discount = ?,
                        credit_limit = ?,
                        credit_period = ?,
                        opening_balance = ?
                    WHERE id = ?""",
                    (
                        customer_name, city, contact_person, contact_no,
                        address, state, discount, credit_limit,
                        credit_period, opening_balance,
                        customer_id,
                    ),
                )

            # 2. Sync linked ledger (create if missing)
            row = cur.execute(
                "SELECT ledger_id, gstin FROM customers WHERE id = ?",
                (customer_id,),
            ).fetchone()
            ledger_id = row["ledger_id"] if row else None
            effective_gstin = clean_gstin if clean_gstin is not None else ((row["gstin"] or "") if row else "")

            if ledger_id:
                # Update existing ledger (fill account_group_id if missing)
                existing_ledger = cur.execute(
                    "SELECT account_group, account_group_id FROM account_ledgers WHERE id = ?",
                    (ledger_id,),
                ).fetchone()
                existing_gid = existing_ledger["account_group_id"] if existing_ledger else None
                if existing_gid is None:
                    grp_text = (
                        existing_ledger["account_group"]
                        if existing_ledger and existing_ledger["account_group"]
                        else "Sundry Debtors"
                    )
                    resolved_gid = resolve_account_group_id(cur, grp_text)
                else:
                    resolved_gid = existing_gid

                ledger_name = f"Customer - {customer_name}"
                ob_val = float(opening_balance or 0.0)
                ob_type = "Debit" if ob_val >= 0 else "Credit"
                ob_amount = abs(ob_val)
                if clean_gstin is not None:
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
                            ledger_name, resolved_gid, ob_amount, ob_type,
                            credit_limit, credit_period,
                            address, city, state, contact_person, contact_no,
                            clean_gstin,
                            ledger_id,
                        ),
                    )
                else:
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
                            contact_no = ?
                        WHERE id = ?""",
                        (
                            ledger_name, resolved_gid, ob_amount, ob_type,
                            credit_limit, credit_period,
                            address, city, state, contact_person, contact_no,
                            ledger_id,
                        ),
                    )
            else:
                # Create new ledger and link
                ledger_name = f"Customer - {customer_name}"
                ob_type = "Debit" if opening_balance >= 0 else "Credit"
                ob_amount = abs(opening_balance)
                gid = resolve_account_group_id(cur, "Sundry Debtors")

                cur.execute(
                    """INSERT INTO account_ledgers
                        (ledger_name, account_group, account_group_id, opening_balance,
                         opening_balance_type, credit_limit, credit_period,
                         address, city, state, contact_person, contact_no, tax_no)
                    VALUES (?, 'Sundry Debtors', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        ledger_name, gid, ob_amount, ob_type,
                        credit_limit, credit_period,
                        address, city, state, contact_person, contact_no,
                        effective_gstin,
                    ),
                )
                ledger_id = cur.lastrowid
                cur.execute(
                    "UPDATE customers SET ledger_id = ? WHERE id = ?",
                    (ledger_id, customer_id),
                )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def delete(customer_id: int) -> bool:
        """Delete customer. Does NOT delete the linked ledger if it has transactions.

        Returns True if deleted, False if blocked (ledger has transactions).
        """
        conn = get_connection()
        try:
            cur = conn.cursor()
            cur.execute("BEGIN")

            # Check if linked ledger has transactions
            row = cur.execute(
                "SELECT ledger_id FROM customers WHERE id = ?",
                (customer_id,),
            ).fetchone()

            if row and row["ledger_id"]:
                txn_count = cur.execute(
                    "SELECT COUNT(*) FROM ledger_transactions WHERE ledger_id = ?",
                    (row["ledger_id"],),
                ).fetchone()[0]
                if txn_count > 0:
                    conn.rollback()
                    return False

            cur.execute("DELETE FROM customers WHERE id = ?", (customer_id,))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
