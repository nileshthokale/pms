from database.connection import get_connection
from database.name_normalize import normalize_master_name
from database.tax_structures import (
    VALID_TAX_VALUES,
    normalize_hsn_code,
    parse_gst_percent,
    rate_percent,
    validate_hsn_code,
)

# Sentinel for ItemDAO.update meaning "the caller did not mention provenance",
# so whatever is stored must be preserved.  Distinct from an explicit ``None``,
# which deliberately clears it when the user converts a legacy code to GST.
_KEEP_PROVENANCE = object()
_KEEP_HSN = object()


def is_item_tax_empty(tax_structure: object, legacy_tax_id: object = None) -> bool:
    """Return True when an item lacks a resolved GST rate ('0', '5', '12', '18', '28').

    Blank/None ``tax_structure`` values always count as empty even if an old
    ``legacy_tax_id`` is still recorded.  Unmapped legacy codes (e.g. 1, 4, 15)
    return True because ``parse_gst_percent(...)`` is ``None``.  ``'0'``
    (ZERO GST) and GST display labels (e.g. ``'GST @ 5% (CGST-2.5% & SGST-2.5%)'``)
    are explicitly assigned rates and return False.
    """
    if tax_structure is None or not str(tax_structure).strip():
        return True
    return parse_gst_percent(tax_structure, legacy_tax_id) is None


def _has_legacy_id_map(conn) -> bool:
    try:
        r = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_id_map'"
        ).fetchone()
        return r is not None
    except Exception:
        return False


class ItemDAO:
    @staticmethod
    def get_items_for_selector(include_inactive: bool = False) -> list[dict]:
        """Fast, lightweight query for item selection combos.

        Fetches only id, item_name, and unit_name using the index on (item_name, unit_id),
        completely avoiding heavy joins with legacy_id_map, generic_names, companies, etc.
        """
        conn = get_connection()
        try:
            where = "" if include_inactive else "WHERE COALESCE(i.is_active, 1) = 1"
            rows = conn.execute(
                f"""
                SELECT i.id, i.item_name, u.unit_name
                FROM items i
                LEFT JOIN units u ON i.unit_id = u.id
                {where}
                ORDER BY i.item_name
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def get_tax_lookup() -> dict[int, dict]:
        """Lightweight map {item_id: {id, item_name, tax_structure, legacy_tax_id, hsn_code}}."""
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT id, item_name, tax_structure, legacy_tax_id, COALESCE(hsn_code, '') AS hsn_code FROM items"
            ).fetchall()
            return {int(r["id"]): dict(r) for r in rows}
        finally:
            conn.close()

    @staticmethod
    def get_all(include_inactive: bool = False) -> list[dict]:
        conn = get_connection()
        try:
            has_lim = _has_legacy_id_map(conn)
            lim_col = "GROUP_CONCAT(DISTINCT lim.legacy_id) AS legacy_id" if has_lim else "NULL AS legacy_id"
            lim_join = "LEFT JOIN legacy_id_map lim ON lim.entity = 'item' AND lim.new_id = i.id" if has_lim else ""
            where = "" if include_inactive else "WHERE COALESCE(i.is_active, 1) = 1"
            rows = conn.execute(
                f"""SELECT
                    i.id,
                    i.item_name,
                    COALESCE(generic_names.generic_name, '') AS generic_name,
                    i.unit_id,
                    u.unit_name,
                    i.company_id,
                    c.company_name,
                    i.category_id,
                    cat.category_name,
                    i.pack_size,
                    i.tax_structure,
                    COALESCE(i.hsn_code, '') AS hsn_code,
                    i.legacy_tax_id,
                    i.discount,
                    i.mrp,
                    i.rate,
                    i.reorder_stock_level,
                    i.scheduled,
                    i.location,
                    i.pathy,
                    i.dpco,
                    {lim_col}
                FROM items i
                {lim_join}
                LEFT JOIN units u ON i.unit_id = u.id
                LEFT JOIN companies c ON i.company_id = c.id
                LEFT JOIN categories cat ON i.category_id = cat.id
                LEFT JOIN (
                    SELECT ii.item_id, GROUP_CONCAT(DISTINCT d.drug_name) AS generic_name
                    FROM item_ingredients ii
                    JOIN drugs d ON d.id = ii.drug_id
                    GROUP BY ii.item_id
                ) generic_names ON generic_names.item_id = i.id
                {where}
                GROUP BY i.id
                ORDER BY i.item_name"""
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def get_by_id(item_id: int) -> dict | None:
        conn = get_connection()
        try:
            row = conn.execute(
                """SELECT
                    i.id,
                    i.item_name,
                    i.unit_id,
                    u.unit_name,
                    i.company_id,
                    c.company_name,
                    i.category_id,
                    cat.category_name,
                    i.pack_size,
                    i.tax_structure,
                    COALESCE(i.hsn_code, '') AS hsn_code,
                    i.legacy_tax_id,
                    i.discount,
                    i.mrp,
                    i.rate,
                    i.reorder_stock_level,
                    i.scheduled,
                    i.location,
                    i.pathy,
                    i.dpco
                FROM items i
                LEFT JOIN units u ON i.unit_id = u.id
                LEFT JOIN companies c ON i.company_id = c.id
                LEFT JOIN categories cat ON i.category_id = cat.id
                WHERE i.id = ?""",
                (item_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def _find_duplicate_name_in_conn(
        conn, name: str, unit_id: int | None = None, exclude_id: int | None = None
    ) -> dict | None:
        target = normalize_master_name(name)
        if not target:
            return None
        if exclude_id is not None:
            rows = conn.execute(
                "SELECT id, item_name, unit_id FROM items WHERE unit_id IS ? AND id != ? ORDER BY id ASC",
                (unit_id, exclude_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, item_name, unit_id FROM items WHERE unit_id IS ? ORDER BY id ASC",
                (unit_id,),
            ).fetchall()
        for row in rows:
            existing_name = row["item_name"] if hasattr(row, "keys") else row[1]
            if normalize_master_name(existing_name) == target:
                existing_id = row["id"] if hasattr(row, "keys") else row[0]
                existing_unit = row["unit_id"] if hasattr(row, "keys") else row[2]
                return {
                    "id": existing_id,
                    "item_name": existing_name,
                    "unit_id": existing_unit,
                }
        return None

    @staticmethod
    def find_duplicate_name(
        name: str, unit_id: int | None = None, exclude_id: int | None = None
    ) -> dict | None:
        """Return an existing item matching ``(normalized name, unit_id)``."""
        if not normalize_master_name(name):
            return None
        conn = get_connection()
        try:
            return ItemDAO._find_duplicate_name_in_conn(conn, name, unit_id, exclude_id)
        finally:
            conn.close()

    @staticmethod
    def name_exists(
        name: str, unit_id: int | None = None, exclude_id: int | None = None
    ) -> bool:
        """True when the (normalized name, unit) identity is already taken.

        Item identity is the composite (item_name, unit_id) — the old
        Pharma-WINNER key was UNIQUE(UnitID, ItemName) — so the same name under
        a different unit is legitimate data (POWERGESIC as TABLET and as GEL).
        ``unit_id IS ?`` rather than ``=`` so a NULL unit compares correctly
        instead of never matching.
        """
        return ItemDAO.find_duplicate_name(name, unit_id, exclude_id) is not None

    @staticmethod
    def parse_name_and_unit(name: str) -> tuple[str, str]:
        """Split 'ITEM NAME (UNIT)' into ('ITEM NAME', 'UNIT'), or (name, '')."""
        clean = (name or "").strip()
        if clean.endswith(")") and "(" in clean:
            lp = clean.rfind("(")
            base = clean[:lp].strip()
            unit_part = clean[lp + 1 : -1].strip()
            if base and unit_part:
                return base, unit_part
        return clean, ""

    @staticmethod
    def find_all_by_name(name: str, include_inactive: bool = False) -> list[dict]:
        """Find all existing items matching a display 'NAME (UNIT)' or base 'NAME'.

        If 'name' matches exact 'ITEM_NAME (UNIT_NAME)', returns only exact display
        match(es). Otherwise returns all items sharing that base item_name
        (across units/formulations), ordered by i.id ASC.
        """
        clean_name = (name or "").strip()
        if not clean_name:
            return []
        active_clause = "" if include_inactive else " AND COALESCE(i.is_active, 1) = 1"
        conn = get_connection()
        try:
            select_sql = """SELECT
                    i.id,
                    i.item_name,
                    i.unit_id,
                    u.unit_name,
                    i.company_id,
                    c.company_name,
                    i.category_id,
                    cat.category_name,
                    i.pack_size,
                    i.tax_structure,
                    COALESCE(i.hsn_code, '') AS hsn_code,
                    i.legacy_tax_id,
                    i.discount,
                    i.mrp,
                    i.rate,
                    i.reorder_stock_level,
                    i.scheduled,
                    i.location,
                    i.pathy,
                    i.dpco
                FROM items i
                LEFT JOIN units u ON i.unit_id = u.id
                LEFT JOIN companies c ON i.company_id = c.id
                LEFT JOIN categories cat ON i.category_id = cat.id"""

            exact_rows = conn.execute(
                select_sql
                + f"""
                WHERE TRIM(COALESCE(u.unit_name, '')) <> ''
                  AND (TRIM(i.item_name) || ' (' || TRIM(u.unit_name) || ')') = ? COLLATE NOCASE{active_clause}
                ORDER BY i.id ASC""",
                (clean_name,),
            ).fetchall()
            if exact_rows:
                return [dict(r) for r in exact_rows]

            base_rows = conn.execute(
                select_sql
                + f"""
                WHERE TRIM(i.item_name) = ? COLLATE NOCASE{active_clause}
                ORDER BY i.id ASC""",
                (clean_name,),
            ).fetchall()
            return [dict(r) for r in base_rows]
        finally:
            conn.close()

    @staticmethod
    def find_by_name(name: str, *, allow_ambiguous: bool = False) -> dict | None:
        """Find a single unambiguous existing item by name or 'NAME (UNIT)'.

        Returns the matching item dict if uniquely identified, or None when no
        match exists or when multiple formulations share the same bare name and
        allow_ambiguous is False.
        """
        matches = ItemDAO.find_all_by_name(name)
        if not matches:
            return None
        if len(matches) == 1 or allow_ambiguous:
            return matches[0]
        return None

    @staticmethod
    def get_version_key() -> tuple:
        """Lightweight state tuple (count, max_id, total_id, sum_len) to detect item changes."""
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(TOTAL(id), 0), COALESCE(SUM(LENGTH(item_name)), 0) FROM items"
            ).fetchone()
            return tuple(row)
        finally:
            conn.close()

    is_item_tax_empty = staticmethod(is_item_tax_empty)

    @staticmethod
    def search(
        name: str = "",
        category_id: int | None = None,
        empty_tax_only: bool = False,
        include_inactive: bool = False,
    ) -> list[dict]:
        conn = get_connection()
        try:
            clean = (name or "").strip()
            has_lim = _has_legacy_id_map(conn)
            lim_col = "GROUP_CONCAT(DISTINCT lim.legacy_id) AS legacy_id" if has_lim else "NULL AS legacy_id"
            lim_join = "LEFT JOIN legacy_id_map lim ON lim.entity = 'item' AND lim.new_id = i.id" if has_lim else ""
            where_match = "(i.item_name LIKE ? OR lim.legacy_id = ? OR CAST(i.id AS TEXT) = ?)" if has_lim else "(i.item_name LIKE ? OR CAST(i.id AS TEXT) = ?)"
            active_clause = "" if include_inactive else "AND COALESCE(i.is_active, 1) = 1"
            params = (f"{clean}%", clean, clean, category_id, category_id) if has_lim else (f"{clean}%", clean, category_id, category_id)
            rows = conn.execute(
                f"""SELECT
                    i.id,
                    i.item_name,
                    i.unit_id,
                    u.unit_name,
                    i.company_id,
                    c.company_name,
                    i.category_id,
                    cat.category_name,
                    i.pack_size,
                    i.tax_structure,
                    COALESCE(i.hsn_code, '') AS hsn_code,
                    i.legacy_tax_id,
                    i.discount,
                    i.mrp,
                    i.rate,
                    i.reorder_stock_level,
                    i.scheduled,
                    i.location,
                    i.pathy,
                    i.dpco,
                    {lim_col}
                FROM items i
                {lim_join}
                LEFT JOIN units u ON i.unit_id = u.id
                LEFT JOIN companies c ON i.company_id = c.id
                LEFT JOIN categories cat ON i.category_id = cat.id
                WHERE {where_match}
                AND (? IS NULL OR i.category_id = ?)
                {active_clause}
                GROUP BY i.id
                ORDER BY i.item_name""",
                params,
            ).fetchall()
            items = [dict(row) for row in rows]
            if empty_tax_only:
                items = [
                    item for item in items
                    if is_item_tax_empty(
                        item.get("tax_structure"), item.get("legacy_tax_id")
                    )
                ]
            return items
        finally:
            conn.close()

    @staticmethod
    def get_empty_tax_items(
        name: str = "", category_id: int | None = None
    ) -> list[dict]:
        """Return items with empty or unmapped tax structures."""
        return ItemDAO.search(
            name=name, category_id=category_id, empty_tax_only=True
        )

    @staticmethod
    def count_empty_tax_items() -> int:
        """Count active items with empty or unmapped tax structures."""
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT tax_structure, legacy_tax_id FROM items WHERE COALESCE(is_active, 1) = 1"
            ).fetchall()
            return sum(
                1
                for row in rows
                if is_item_tax_empty(row["tax_structure"], row["legacy_tax_id"])
            )
        finally:
            conn.close()

    @staticmethod
    def _clean_bulk_item_ids(item_ids: list[int] | tuple[int, ...]) -> list[int]:
        clean_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in item_ids or ():
            if isinstance(raw_id, bool):
                raise ValueError(f"Invalid item id: {raw_id!r}")
            iid = int(raw_id)
            if iid not in seen:
                seen.add(iid)
                clean_ids.append(iid)
        return clean_ids

    @staticmethod
    def _bulk_update_items(
        item_ids: list[int],
        set_clause: str,
        set_params: tuple[object, ...],
    ) -> int:
        clean_ids = ItemDAO._clean_bulk_item_ids(item_ids)
        if not clean_ids:
            return 0
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            updated = 0
            chunk_size = 500
            for idx in range(0, len(clean_ids), chunk_size):
                chunk = clean_ids[idx : idx + chunk_size]
                placeholders = ", ".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE items SET {set_clause} WHERE id IN ({placeholders})",
                    [*set_params, *chunk],
                )
                updated += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.commit()
            return updated
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def bulk_update_tax_structure(item_ids: list[int], tax_value: str) -> int:
        """Assign an explicit GST rate to the selected item IDs in one transaction.

        Validates ``tax_value in VALID_TAX_VALUES`` and clears ``legacy_tax_id``
        to NULL so the explicit assignment displays as a genuine GST rate.
        """
        if not isinstance(tax_value, str) or tax_value not in VALID_TAX_VALUES:
            raise ValueError(
                f"Invalid GST tax structure {tax_value!r}; "
                f"must be one of {VALID_TAX_VALUES}."
            )
        return ItemDAO._bulk_update_items(
            item_ids,
            "tax_structure = ?, legacy_tax_id = NULL",
            (tax_value,),
        )

    @staticmethod
    def bulk_update_hsn_code(item_ids: list[int], hsn_code: str = "") -> int:
        """Assign or clear ``hsn_code`` on the selected item IDs in one transaction.

        Blank ``''`` is explicitly allowed to clear HSN; non-blank values are
        cleaned and validated (4-8 digits). Unselected items are untouched.
        """
        clean_hsn = validate_hsn_code(hsn_code)
        return ItemDAO._bulk_update_items(
            item_ids,
            "hsn_code = ?",
            (clean_hsn,),
        )

    @staticmethod
    def insert(
        item_name: str,
        unit_id: int | None = None,
        company_id: int | None = None,
        pack_size: str = "",
        tax_structure: str = "",
        discount: float = 0.0,
        mrp: float = 0.0,
        rate: float = 0.0,
        reorder_stock_level: int = 0,
        scheduled: str = "",
        location: str = "",
        pathy: str = "",
        dpco: str = "",
        category_id: int | None = None,
        legacy_tax_id: int | None = None,
        hsn_code: str = "",
    ) -> int:
        clean_hsn = validate_hsn_code(hsn_code)
        conn = get_connection()
        try:
            dup = ItemDAO._find_duplicate_name_in_conn(conn, item_name, unit_id)
            if dup is not None:
                raise ValueError(
                    f"Duplicate item name: '{dup['item_name']}' already exists for this unit."
                )
            ItemDAO._validate_category_assignment(conn, category_id)
            cursor = conn.execute(
                """INSERT INTO items (
                    item_name, unit_id, company_id, category_id, pack_size,
                    tax_structure, hsn_code, legacy_tax_id, discount, mrp, rate,
                    reorder_stock_level, scheduled, location, pathy, dpco
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    item_name, unit_id, company_id, category_id, pack_size,
                    tax_structure, clean_hsn, legacy_tax_id, discount, mrp, rate,
                    reorder_stock_level, scheduled, location, pathy, dpco,
                ),
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    @staticmethod
    def update(
        item_id: int,
        item_name: str,
        unit_id: int | None = None,
        company_id: int | None = None,
        pack_size: str = "",
        tax_structure: str = "",
        discount: float = 0.0,
        mrp: float = 0.0,
        rate: float = 0.0,
        reorder_stock_level: int = 0,
        scheduled: str = "",
        location: str = "",
        pathy: str = "",
        dpco: str = "",
        category_id: int | None = None,
        legacy_tax_id: int | None | object = _KEEP_PROVENANCE,
        hsn_code: str | object = _KEEP_HSN,
    ) -> None:
        validated_hsn = None if hsn_code is _KEEP_HSN else validate_hsn_code(hsn_code)
        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT item_name, unit_id, category_id, legacy_tax_id, COALESCE(hsn_code, '') AS hsn_code "
                "FROM items WHERE id = ?",
                (item_id,),
            ).fetchone()
            if not existing:
                raise ValueError("Item not found.")
            identity_changed = (
                normalize_master_name(item_name) != normalize_master_name(existing["item_name"])
                or unit_id != existing["unit_id"]
            )
            if identity_changed:
                dup = ItemDAO._find_duplicate_name_in_conn(
                    conn, item_name, unit_id, exclude_id=item_id
                )
                if dup is not None:
                    raise ValueError(
                        f"Duplicate item name: '{dup['item_name']}' already exists for this unit."
                    )
            ItemDAO._validate_category_assignment(conn, category_id, existing["category_id"])
            # Provenance survives any edit that does not mention it, so saving
            # an unrelated field cannot destroy an imported item's tax history.
            provenance = (
                existing["legacy_tax_id"]
                if legacy_tax_id is _KEEP_PROVENANCE
                else legacy_tax_id
            )
            final_hsn = (
                normalize_hsn_code(existing["hsn_code"])
                if hsn_code is _KEEP_HSN
                else validated_hsn
            )
            conn.execute(
                """UPDATE items SET
                    item_name = ?,
                    unit_id = ?,
                    company_id = ?,
                    category_id = ?,
                    pack_size = ?,
                    tax_structure = ?,
                    hsn_code = ?,
                    legacy_tax_id = ?,
                    discount = ?,
                    mrp = ?,
                    rate = ?,
                    reorder_stock_level = ?,
                    scheduled = ?,
                    location = ?,
                    pathy = ?,
                    dpco = ?
                WHERE id = ?""",
                (
                    item_name, unit_id, company_id, category_id, pack_size,
                    tax_structure, final_hsn, provenance, discount, mrp, rate,
                    reorder_stock_level, scheduled, location, pathy, dpco,
                    item_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _validate_category_assignment(conn, category_id: int | None, existing_category_id: int | None = None) -> None:
        """Allow blank categories and preserve an existing inactive selection.

        New items can only select active categories.  An item already linked to
        a category remains editable after that category is deactivated, but it
        cannot be changed to a different inactive category.
        """
        if category_id is None:
            return
        category = conn.execute("SELECT is_active FROM categories WHERE id = ?", (category_id,)).fetchone()
        if not category:
            raise ValueError("Selected category does not exist.")
        if not category["is_active"] and category_id != existing_category_id:
            raise ValueError("Inactive categories cannot be selected for a new item.")

    @staticmethod
    def get_ingredients(item_id: int) -> list[dict]:
        conn = get_connection()
        try:
            rows = conn.execute(
                """SELECT
                    ii.id,
                    ii.item_id,
                    ii.drug_id,
                    d.drug_name,
                    ii.power
                FROM item_ingredients ii
                LEFT JOIN drugs d ON ii.drug_id = d.id
                WHERE ii.item_id = ?
                ORDER BY ii.id""",
                (item_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    @staticmethod
    def save_ingredients(item_id: int, ingredients: list[dict]) -> None:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM item_ingredients WHERE item_id = ?", (item_id,))
            for ing in ingredients:
                conn.execute(
                    "INSERT INTO item_ingredients (item_id, drug_id, power) VALUES (?, ?, ?)",
                    (item_id, ing["drug_id"], ing["power"]),
                )
            conn.commit()
        finally:
            conn.close()
