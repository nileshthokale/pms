"""Duplicate Master Merge DAO (Customer / Supplier / Item).

Safety guarantees:
  - Schema auto-upgrade adds ``is_active INTEGER DEFAULT 1`` and
    ``merged_into_id INTEGER DEFAULT NULL`` to ``customers``, ``suppliers``,
    and ``items``; existing rows stay active (1) and unchanged.
  - Admin-only enforcement for merge execution (raises ``PermissionDenied``
    for any signed-in non-admin staff or inactive user).
  - Automatic SQLite online ``.backup()`` snapshot written beside the DB in
    ``backups/pre_merge_<entity>_<timestamp>.db`` and validated with
    ``PRAGMA integrity_check == 'ok'`` BEFORE any write transaction begins.
  - Atomic ``BEGIN IMMEDIATE`` transaction moving ALL foreign-key references,
    blending overlapping ``stock_batches`` via
    ``database.purchase_dao._blend_batch_net_rate``, folding linked ledger
    opening balances so Trial Balance difference is mathematically invariant,
    verifying ``PRAGMA foreign_key_check`` and TB diff before commit.
  - Merged master rows are marked inactive (``is_active = 0``,
    ``merged_into_id = keep_id``) — never deleted.
  - Immutable audit log record appended to ``bill_audit_log``.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from database import auth
from database.audit_log_dao import AuditLogDAO
from database.backup_restore import compute_sha256
from database.connection import _ensure_columns, get_connection, get_db_path
from database.purchase_dao import _blend_batch_net_rate
from database.trial_balance_dao import EPSILON

ENTITY_TYPES = ("customer", "supplier", "item")

_ENTITY_META = {
    "customer": {
        "table": "customers",
        "name_col": "customer_name",
        "has_phone": True,
        "has_ledger": True,
        "label": "Customer",
    },
    "supplier": {
        "table": "suppliers",
        "name_col": "supplier_name",
        "has_phone": True,
        "has_ledger": True,
        "label": "Supplier",
    },
    "item": {
        "table": "items",
        "name_col": "item_name",
        "has_phone": False,
        "has_ledger": False,
        "label": "Item",
    },
}


class MasterMergeError(ValueError):
    """Raised when a duplicate master merge cannot proceed safely."""


def _normalize_entity_type(entity_type: str) -> str:
    et = str(entity_type or "").strip().lower()
    if et not in _ENTITY_META:
        raise MasterMergeError(
            f"Unsupported entity_type {entity_type!r}; must be one of {ENTITY_TYPES}."
        )
    return et


def _table_exists(cur_or_conn: sqlite3.Connection | sqlite3.Cursor, table: str) -> bool:
    row = cur_or_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(cur_or_conn: sqlite3.Connection | sqlite3.Cursor, table: str) -> set[str]:
    if not _table_exists(cur_or_conn, table):
        return set()
    return {
        row[1]
        for row in cur_or_conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    }


def _signed_opening_balance(amount: float | None, ob_type: str | None) -> float:
    """Return signed opening balance: Debit positive, Credit negative."""
    amt = float(amount or 0.0)
    typ = str(ob_type or "Debit").strip().lower()
    return amt if typ == "debit" else -amt


def _open_readonly(path: str) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema(conn_or_cur: sqlite3.Connection | sqlite3.Cursor | None = None) -> None:
    """Idempotently add ``is_active`` / ``merged_into_id`` and audit log schema."""
    own = conn_or_cur is None
    conn = get_connection() if own else conn_or_cur
    try:
        cur = conn.cursor() if isinstance(conn, sqlite3.Connection) else conn
        cols = (
            ("is_active", "INTEGER DEFAULT 1"),
            ("merged_into_id", "INTEGER DEFAULT NULL"),
        )
        for tbl in ("customers", "suppliers", "items"):
            if _table_exists(cur, tbl):
                _ensure_columns(cur, tbl, cols)
        AuditLogDAO.ensure_schema(cur)
        if own and isinstance(conn, sqlite3.Connection):
            conn.commit()
    finally:
        if own and isinstance(conn, sqlite3.Connection):
            conn.close()


def require_admin_access(actor: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Block any signed-in non-admin staff or inactive user.

    Returns the effective actor dict (or ``None`` for unauthenticated headless tests,
    matching :meth:`AuditLogDAO.require_audit_access`).
    """
    effective = actor if actor is not None else getattr(auth.session, "user", None)
    if effective is None:
        return None
    if (
        not isinstance(effective, dict)
        or not effective.get("is_active")
        or effective.get("role") != auth.ROLE_ADMIN
        or not auth.has_permission(effective, auth.PERM_MASTER_MERGE)
    ):
        raise auth.PermissionDenied(
            "Owner (ADMIN) permission required for Duplicate Master Merge."
        )
    return effective


def normalize_name(name: str | None) -> str:
    """Normalize master name: lowercase, strip punctuation, collapse whitespace."""
    if not name:
        return ""
    s = str(name).lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def normalize_phone_numbers(raw: str | None) -> set[str]:
    """Extract normalized phone tokens (7+ digits) from a potentially multi-phone string."""
    if not raw:
        return set()
    phones: set[str] = set()
    for part in re.split(r"[,;/|\n]+", str(raw)):
        digits = "".join(ch for ch in part if ch.isdigit())
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if len(digits) >= 7:
            phones.add(digits)
    return phones


def _get_tb_diff_on_conn(conn: sqlite3.Connection) -> float:
    """Compute exact Trial Balance difference (total_debit - total_credit) on *conn*."""
    rows = conn.execute(
        """
        SELECT
            l.opening_balance      AS opening_balance,
            l.opening_balance_type AS opening_balance_type,
            COALESCE(SUM(t.debit), 0.0)  AS txn_debit,
            COALESCE(SUM(t.credit), 0.0) AS txn_credit
        FROM account_ledgers l
        LEFT JOIN ledger_transactions t ON t.ledger_id = l.id
        GROUP BY l.id, l.opening_balance, l.opening_balance_type
        """
    ).fetchall()
    total_debit = 0.0
    total_credit = 0.0
    for r in rows:
        ob = float(r[0] or 0.0)
        ob_type = r[1] or "Debit"
        debit_total = float(r[2] or 0.0) + (ob if ob_type == "Debit" else 0.0)
        credit_total = float(r[3] or 0.0) + (ob if ob_type == "Credit" else 0.0)
        net = debit_total - credit_total
        if net > EPSILON:
            total_debit += net
        elif net < -EPSILON:
            total_credit += -net
    return round(total_debit - total_credit, 2)


def get_trial_balance_diff(conn: sqlite3.Connection | None = None) -> float:
    """Return rounded Trial Balance difference (total_debit - total_credit)."""
    if conn is not None:
        return _get_tb_diff_on_conn(conn)
    own_conn = get_connection()
    try:
        return _get_tb_diff_on_conn(own_conn)
    finally:
        own_conn.close()


def _fetch_master_row(
    conn: sqlite3.Connection,
    entity_type: str,
    record_id: int,
) -> dict[str, Any] | None:
    meta = _ENTITY_META[entity_type]
    table = meta["table"]
    cols = _table_columns(conn, table)
    active_expr = "COALESCE(t.is_active, 1)" if "is_active" in cols else "1"
    merged_expr = "t.merged_into_id" if "merged_into_id" in cols else "NULL"
    if entity_type == "item":
        row = conn.execute(
            f"""
            SELECT t.*,
                   {active_expr} AS _is_active,
                   {merged_expr} AS _merged_into_id,
                   COALESCE(u.unit_name, '') AS unit_name,
                   COALESCE(c.company_name, '') AS company_name
            FROM items t
            LEFT JOIN units u ON u.id = t.unit_id
            LEFT JOIN companies c ON c.id = t.company_id
            WHERE t.id = ?
            """,
            (int(record_id),),
        ).fetchone()
    else:
        row = conn.execute(
            f"""
            SELECT t.*,
                   {active_expr} AS _is_active,
                   {merged_expr} AS _merged_into_id,
                   al.ledger_name,
                   COALESCE(al.opening_balance, 0.0) AS ledger_opening_balance,
                   COALESCE(al.opening_balance_type, 'Debit') AS ledger_opening_balance_type
            FROM {table} t
            LEFT JOIN account_ledgers al ON al.id = t.ledger_id
            WHERE t.id = ?
            """,
            (int(record_id),),
        ).fetchone()
    if not row:
        return None
    data = dict(row)
    data["name"] = str(data.get(meta["name_col"]) or "")
    data["is_active"] = int(data.pop("_is_active", 1))
    data["merged_into_id"] = data.pop("_merged_into_id", None)
    return data


def _usage_counts_map(conn: sqlite3.Connection, entity_type: str) -> dict[int, int]:
    """Quick transaction/reference count per master ID to rank suggested keep record."""
    counts: dict[int, int] = defaultdict(int)
    if entity_type == "customer":
        specs = (
            ("sales_invoices", "customer_id"),
            ("credit_notes", "customer_id"),
            ("customer_receipts", "customer_id"),
        )
    elif entity_type == "supplier":
        specs = (
            ("purchase_invoices", "supplier_id"),
            ("debit_notes", "supplier_id"),
            ("supplier_payments", "supplier_id"),
        )
    else:
        specs = (
            ("purchase_invoice_items", "item_id"),
            ("sales_invoice_items", "item_id"),
            ("stock_batches", "item_id"),
        )
    for tbl, col in specs:
        if _table_exists(conn, tbl):
            for r in conn.execute(
                f"SELECT {col}, COUNT(*) FROM {tbl} WHERE {col} IS NOT NULL GROUP BY {col}"
            ).fetchall():
                counts[int(r[0])] += int(r[1])
    return counts


class _UnionFind:
    def __init__(self, ids: list[int]):
        self.parent = {i: i for i in ids}

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def list_active_records(entity_type: str, include_inactive: bool = False) -> list[dict[str, Any]]:
    """Return lightweight list of records for keep/merge dropdowns."""
    et = _normalize_entity_type(entity_type)
    meta = _ENTITY_META[et]
    conn = get_connection()
    try:
        cols = _table_columns(conn, meta["table"])
        where = ""
        if not include_inactive and "is_active" in cols:
            where = "WHERE COALESCE(t.is_active, 1) = 1"
        active_expr = "COALESCE(t.is_active, 1)" if "is_active" in cols else "1"
        merged_expr = "t.merged_into_id" if "merged_into_id" in cols else "NULL"
        if et == "item":
            rows = conn.execute(
                f"""
                SELECT t.id, t.item_name AS name, COALESCE(u.unit_name, '') AS unit_name,
                       COALESCE(c.company_name, '') AS company_name,
                       COALESCE(t.pack_size, '') AS pack_size,
                       {active_expr} AS is_active,
                       {merged_expr} AS merged_into_id
                FROM items t
                LEFT JOIN units u ON u.id = t.unit_id
                LEFT JOIN companies c ON c.id = t.company_id
                {where}
                ORDER BY t.item_name COLLATE NOCASE, t.id
                """
            ).fetchall()
        else:
            name_col = meta["name_col"]
            rows = conn.execute(
                f"""
                SELECT t.id, t.{name_col} AS name,
                       COALESCE(t.contact_no, '') AS contact_no,
                       COALESCE(t.city, '') AS city,
                       t.ledger_id,
                       {active_expr} AS is_active,
                       {merged_expr} AS merged_into_id
                FROM {meta['table']} t
                {where}
                ORDER BY t.{name_col} COLLATE NOCASE, t.id
                """
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def find_duplicates(
    entity_type: str,
    *,
    similarity_threshold: float = 0.84,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """Group likely duplicate Customer / Supplier / Item records.

    Matches by:
      - Normalized name equality (case-insensitive, punctuation/whitespace stripped)
      - ``SequenceMatcher`` ratio >= ``similarity_threshold``
      - Matching non-empty normalized phone number (customer / supplier only)
    """
    et = _normalize_entity_type(entity_type)
    meta = _ENTITY_META[et]
    conn = get_connection()
    try:
        cols = _table_columns(conn, meta["table"])
        where = ""
        if not include_inactive and "is_active" in cols:
            where = "WHERE COALESCE(t.is_active, 1) = 1"
        active_expr = "COALESCE(t.is_active, 1)" if "is_active" in cols else "1"
        merged_expr = "t.merged_into_id" if "merged_into_id" in cols else "NULL"

        if et == "item":
            rows = conn.execute(
                f"""
                SELECT t.id, t.item_name AS name,
                       COALESCE(u.unit_name, '') AS unit_name,
                       COALESCE(c.company_name, '') AS company_name,
                       COALESCE(t.pack_size, '') AS pack_size,
                       '' AS contact_no,
                       '' AS city,
                       {active_expr} AS is_active,
                       {merged_expr} AS merged_into_id
                FROM items t
                LEFT JOIN units u ON u.id = t.unit_id
                LEFT JOIN companies c ON c.id = t.company_id
                {where}
                ORDER BY t.id
                """
            ).fetchall()
        else:
            name_col = meta["name_col"]
            rows = conn.execute(
                f"""
                SELECT t.id, t.{name_col} AS name,
                       COALESCE(t.contact_no, '') AS contact_no,
                       COALESCE(t.city, '') AS city,
                       COALESCE(t.gstin, '') AS gstin,
                       t.ledger_id,
                       {active_expr} AS is_active,
                       {merged_expr} AS merged_into_id
                FROM {meta['table']} t
                {where}
                ORDER BY t.id
                """
            ).fetchall()

        usage = _usage_counts_map(conn, et)
    finally:
        conn.close()

    records: dict[int, dict[str, Any]] = {}
    norm_names: dict[int, str] = {}
    phones_by_id: dict[int, set[str]] = {}
    for row in rows:
        rec = dict(row)
        rid = int(rec["id"])
        rec["usage_count"] = usage.get(rid, 0)
        records[rid] = rec
        norm_names[rid] = normalize_name(rec.get("name"))
        phones_by_id[rid] = (
            normalize_phone_numbers(rec.get("contact_no"))
            if meta["has_phone"]
            else set()
        )

    ids = list(records.keys())
    if len(ids) < 2:
        return []

    uf = _UnionFind(ids)
    group_reasons: dict[int, set[str]] = defaultdict(set)
    pair_reasons: list[tuple[int, int, str]] = []

    # 1. Exact normalized name buckets
    by_norm: dict[str, list[int]] = defaultdict(list)
    for rid in ids:
        nn = norm_names[rid]
        if nn:
            by_norm[nn].append(rid)
    for nn, bucket in by_norm.items():
        if len(bucket) > 1:
            base = bucket[0]
            for other in bucket[1:]:
                uf.union(base, other)
                pair_reasons.append((base, other, "Exact Normalized Name"))

    # 2. Phone number buckets (customer/supplier)
    if meta["has_phone"]:
        by_phone: dict[str, list[int]] = defaultdict(list)
        for rid in ids:
            for ph in phones_by_id[rid]:
                by_phone[ph].append(rid)
        for ph, bucket in by_phone.items():
            if len(bucket) > 1:
                base = bucket[0]
                for other in bucket[1:]:
                    uf.union(base, other)
                    pair_reasons.append((base, other, f"Matching Phone ({ph})"))

    # 3. Similar name buckets (SequenceMatcher) — bucketed to stay fast on large DBs
    buckets: dict[str, list[int]] = defaultdict(list)
    for rid in ids:
        nn = norm_names[rid]
        if len(nn) < 3:
            continue
        compact = nn.replace(" ", "")
        # Prefix key + first token key catches typos in middle/end and prefix titles
        if len(compact) >= 3:
            buckets[f"p:{compact[:3]}"].append(rid)
        tokens = [tok for tok in nn.split() if len(tok) >= 3]
        for tok in tokens[:2]:
            buckets[f"t:{tok}"].append(rid)
        if len(compact) >= 4:
            buckets[f"s:{compact[-3:]}"].append(rid)

    seen_pairs: set[tuple[int, int]] = set()
    for bucket in buckets.values():
        n = len(bucket)
        if n < 2 or n > 250:
            # Extremely common generic tokens (>250) would produce noise; prefix/suffix still catch near dupes.
            if n > 250:
                continue
        for i in range(n):
            a = bucket[i]
            na = norm_names[a]
            len_a = len(na)
            for j in range(i + 1, n):
                b = bucket[j]
                pair = (a, b) if a < b else (b, a)
                if pair in seen_pairs:
                    continue
                nb = norm_names[b]
                if na == nb:
                    seen_pairs.add(pair)
                    continue
                len_b = len(nb)
                min_len = min(len_a, len_b)
                max_len = max(len_a, len_b)
                if max_len == 0 or (min_len / max_len) < max(0.55, similarity_threshold - 0.16):
                    continue
                seen_pairs.add(pair)
                ratio = SequenceMatcher(None, na, nb).ratio()
                if ratio >= similarity_threshold:
                    uf.union(a, b)
                    pair_reasons.append(
                        (a, b, f"Similar Name ({int(round(ratio * 100))}%)")
                    )

    # Collect connected components
    components: dict[int, list[int]] = defaultdict(list)
    for rid in ids:
        components[uf.find(rid)].append(rid)

    for a, b, reason in pair_reasons:
        root = uf.find(a)
        group_reasons[root].add(reason)

    groups: list[dict[str, Any]] = []
    for root, member_ids in components.items():
        if len(member_ids) < 2:
            continue
        members = [records[rid] for rid in member_ids]
        # Suggest the record with the most history (tie-break: lowest id)
        members.sort(key=lambda r: (-int(r.get("usage_count") or 0), int(r["id"])))
        reasons = sorted(group_reasons.get(root, {"Possible Duplicate"}))
        groups.append(
            {
                "entity_type": et,
                "reasons": reasons,
                "suggested_keep_id": int(members[0]["id"]),
                "records": members,
            }
        )

    groups.sort(key=lambda g: (-len(g["records"]), -sum(r["usage_count"] for r in g["records"]), g["suggested_keep_id"]))
    for idx, g in enumerate(groups, start=1):
        g["group_id"] = idx
    return groups


def _validate_pair(
    conn: sqlite3.Connection,
    entity_type: str,
    keep_id: int,
    merge_id: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if int(keep_id) == int(merge_id):
        raise MasterMergeError("Keep record and Merge record must be different.")
    keep = _fetch_master_row(conn, entity_type, int(keep_id))
    merge = _fetch_master_row(conn, entity_type, int(merge_id))
    label = _ENTITY_META[entity_type]["label"]
    if keep is None:
        raise MasterMergeError(f"Keep {label} (ID {keep_id}) was not found.")
    if merge is None:
        raise MasterMergeError(f"Merge {label} (ID {merge_id}) was not found.")
    if not keep["is_active"] or keep["merged_into_id"] is not None:
        raise MasterMergeError(
            f"Keep {label} '{keep['name']}' (ID {keep_id}) is already inactive/merged."
        )
    if not merge["is_active"] or merge["merged_into_id"] is not None:
        raise MasterMergeError(
            f"Merge {label} '{merge['name']}' (ID {merge_id}) is already inactive/merged."
        )
    return keep, merge


def preview_merge(entity_type: str, keep_id: int, merge_id: int) -> dict[str, Any]:
    """Read-only preview of exact row counts and batch/ledger effects of merging."""
    et = _normalize_entity_type(entity_type)
    conn = get_connection()
    try:
        keep, merge = _validate_pair(conn, et, keep_id, merge_id)
        counts: dict[str, int] = {}
        warnings: list[str] = []
        extra: dict[str, Any] = {}

        if et == "customer":
            counts["sales_invoices"] = int(
                conn.execute("SELECT COUNT(*) FROM sales_invoices WHERE customer_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["credit_notes"] = int(
                conn.execute("SELECT COUNT(*) FROM credit_notes WHERE customer_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["customer_receipts"] = int(
                conn.execute("SELECT COUNT(*) FROM customer_receipts WHERE customer_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["patient_addresses"] = (
                int(conn.execute("SELECT COUNT(*) FROM patient_addresses WHERE customer_id = ?", (merge_id,)).fetchone()[0])
                if _table_exists(conn, "patient_addresses") else 0
            )
            counts["hold_bills"] = (
                int(conn.execute("SELECT COUNT(*) FROM hold_bills WHERE customer_id = ?", (merge_id,)).fetchone()[0])
                if _table_exists(conn, "hold_bills") else 0
            )
            keep_lid = keep.get("ledger_id")
            merge_lid = merge.get("ledger_id")
            if merge_lid and merge_lid != keep_lid:
                counts["ledger_transactions"] = int(
                    conn.execute("SELECT COUNT(*) FROM ledger_transactions WHERE ledger_id = ?", (merge_lid,)).fetchone()[0]
                )
                counts["journal_entry_items"] = int(
                    conn.execute("SELECT COUNT(*) FROM journal_entry_items WHERE ledger_id = ?", (merge_lid,)).fetchone()[0]
                )
                merge_ob = _signed_opening_balance(
                    merge.get("ledger_opening_balance"),
                    merge.get("ledger_opening_balance_type"),
                )
                keep_ob = _signed_opening_balance(
                    keep.get("ledger_opening_balance"),
                    keep.get("ledger_opening_balance_type"),
                )
                extra["ledger_transfer"] = {
                    "keep_ledger_id": keep_lid,
                    "merge_ledger_id": merge_lid,
                    "keep_opening_balance_signed": round(keep_ob, 2),
                    "merge_opening_balance_signed": round(merge_ob, 2),
                    "combined_opening_balance_signed": round(keep_ob + merge_ob, 2),
                }
                if merge_ob != 0.0 and keep_ob != 0.0 and (merge_ob > 0) != (keep_ob > 0):
                    warnings.append(
                        "Keep and Merge ledgers have opposite opening balance signs; "
                        "their net signed balance will be combined cleanly (Trial Balance diff unchanged)."
                    )
            else:
                counts["ledger_transactions"] = 0
                counts["journal_entry_items"] = 0
                extra["ledger_transfer"] = None

            if merge["name"].strip().upper() in ("WALKIN", "WALKIN CUSTOMER"):
                warnings.append(
                    "Merging the WALKIN customer is strongly discouraged unless you are certain!"
                )

        elif et == "supplier":
            counts["purchase_invoices"] = int(
                conn.execute("SELECT COUNT(*) FROM purchase_invoices WHERE supplier_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["debit_notes"] = int(
                conn.execute("SELECT COUNT(*) FROM debit_notes WHERE supplier_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["supplier_payments"] = int(
                conn.execute("SELECT COUNT(*) FROM supplier_payments WHERE supplier_id = ?", (merge_id,)).fetchone()[0]
            )
            keep_lid = keep.get("ledger_id")
            merge_lid = merge.get("ledger_id")
            if merge_lid and merge_lid != keep_lid:
                counts["ledger_transactions"] = int(
                    conn.execute("SELECT COUNT(*) FROM ledger_transactions WHERE ledger_id = ?", (merge_lid,)).fetchone()[0]
                )
                counts["journal_entry_items"] = int(
                    conn.execute("SELECT COUNT(*) FROM journal_entry_items WHERE ledger_id = ?", (merge_lid,)).fetchone()[0]
                )
                merge_ob = _signed_opening_balance(
                    merge.get("ledger_opening_balance"),
                    merge.get("ledger_opening_balance_type"),
                )
                keep_ob = _signed_opening_balance(
                    keep.get("ledger_opening_balance"),
                    keep.get("ledger_opening_balance_type"),
                )
                extra["ledger_transfer"] = {
                    "keep_ledger_id": keep_lid,
                    "merge_ledger_id": merge_lid,
                    "keep_opening_balance_signed": round(keep_ob, 2),
                    "merge_opening_balance_signed": round(merge_ob, 2),
                    "combined_opening_balance_signed": round(keep_ob + merge_ob, 2),
                }
                if merge_ob != 0.0 and keep_ob != 0.0 and (merge_ob > 0) != (keep_ob > 0):
                    warnings.append(
                        "Keep and Merge ledgers have opposite opening balance signs; "
                        "their net signed balance will be combined cleanly (Trial Balance diff unchanged)."
                    )
            else:
                counts["ledger_transactions"] = 0
                counts["journal_entry_items"] = 0
                extra["ledger_transfer"] = None

        else:  # item
            counts["purchase_invoice_items"] = int(
                conn.execute("SELECT COUNT(*) FROM purchase_invoice_items WHERE item_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["sales_invoice_items"] = int(
                conn.execute("SELECT COUNT(*) FROM sales_invoice_items WHERE item_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["credit_note_items"] = int(
                conn.execute("SELECT COUNT(*) FROM credit_note_items WHERE item_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["debit_note_items"] = int(
                conn.execute("SELECT COUNT(*) FROM debit_note_items WHERE item_id = ?", (merge_id,)).fetchone()[0]
            )
            counts["stock_adjustments"] = (
                int(conn.execute("SELECT COUNT(*) FROM stock_adjustments WHERE item_id = ?", (merge_id,)).fetchone()[0])
                if _table_exists(conn, "stock_adjustments") else 0
            )
            counts["hold_bill_items"] = (
                int(conn.execute("SELECT COUNT(*) FROM hold_bill_items WHERE item_id = ?", (merge_id,)).fetchone()[0])
                if _table_exists(conn, "hold_bill_items") else 0
            )

            # Stock batches: split into non-overlapping moves vs overlapping blends
            keep_batches = {
                r["batch_no"]: dict(r)
                for r in conn.execute(
                    "SELECT id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty "
                    "FROM stock_batches WHERE item_id = ?",
                    (keep_id,),
                ).fetchall()
            }
            merge_batches = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty "
                    "FROM stock_batches WHERE item_id = ?",
                    (merge_id,),
                ).fetchall()
            ]
            overlap_details: list[dict[str, Any]] = []
            move_batches = 0
            for mb in merge_batches:
                kb = keep_batches.get(mb["batch_no"])
                if kb is not None:
                    blended_net = _blend_batch_net_rate(
                        kb["stock_qty"],
                        kb["net_rate"],
                        kb["pack_size"],
                        mb["stock_qty"],
                        mb["net_rate"],
                        mb["pack_size"],
                    )
                    overlap_details.append(
                        {
                            "batch_no": mb["batch_no"],
                            "keep_batch_id": int(kb["id"]),
                            "merge_batch_id": int(mb["id"]),
                            "keep_qty": float(kb["stock_qty"] or 0.0),
                            "merge_qty": float(mb["stock_qty"] or 0.0),
                            "combined_qty": float(kb["stock_qty"] or 0.0) + float(mb["stock_qty"] or 0.0),
                            "keep_net_rate": float(kb["net_rate"] or 0.0),
                            "merge_net_rate": float(mb["net_rate"] or 0.0),
                            "blended_net_rate": blended_net,
                        }
                    )
                else:
                    move_batches += 1
            counts["stock_batches_move"] = move_batches
            counts["stock_batches_blend"] = len(overlap_details)
            extra["overlapping_batches"] = overlap_details
            if overlap_details:
                warnings.append(
                    f"{len(overlap_details)} overlapping batch(es) share the same batch_no; "
                    "loose quantities will be summed and net_rate blended using weighted average."
                )

            # Item ingredients (dedup check)
            if _table_exists(conn, "item_ingredients"):
                keep_ings = {
                    (int(r[0]), str(r[1] or "").strip().upper())
                    for r in conn.execute(
                        "SELECT drug_id, power FROM item_ingredients WHERE item_id = ?",
                        (keep_id,),
                    ).fetchall()
                }
                merge_ings = conn.execute(
                    "SELECT drug_id, power FROM item_ingredients WHERE item_id = ?",
                    (merge_id,),
                ).fetchall()
                ing_move = sum(
                    1 for r in merge_ings if (int(r[0]), str(r[1] or "").strip().upper()) not in keep_ings
                )
                counts["item_ingredients_move"] = ing_move
                counts["item_ingredients_dedup"] = len(merge_ings) - ing_move
            else:
                counts["item_ingredients_move"] = 0
                counts["item_ingredients_dedup"] = 0

            # Item opening balances (UNIQUE(item_id, opening_date))
            if _table_exists(conn, "item_opening_balances"):
                keep_dates = {
                    r[0]
                    for r in conn.execute(
                        "SELECT opening_date FROM item_opening_balances WHERE item_id = ?",
                        (keep_id,),
                    ).fetchall()
                }
                merge_dates = [
                    r[0]
                    for r in conn.execute(
                        "SELECT opening_date FROM item_opening_balances WHERE item_id = ?",
                        (merge_id,),
                    ).fetchall()
                ]
                ob_blend = sum(1 for d in merge_dates if d in keep_dates)
                counts["item_opening_balances_move"] = len(merge_dates) - ob_blend
                counts["item_opening_balances_blend"] = ob_blend
            else:
                counts["item_opening_balances_move"] = 0
                counts["item_opening_balances_blend"] = 0

            if (keep.get("unit_id") != merge.get("unit_id")):
                warnings.append(
                    f"Different units: '{keep.get('unit_name') or 'None'}' vs "
                    f"'{merge.get('unit_name') or 'None'}'. Verify these are truly the same item."
                )

        tb_diff = _get_tb_diff_on_conn(conn)
        total_rows = sum(v for k, v in counts.items() if not k.endswith("_dedup"))
        return {
            "entity_type": et,
            "keep_id": int(keep_id),
            "merge_id": int(merge_id),
            "keep_record": keep,
            "merge_record": merge,
            "counts": counts,
            "total_rows_to_move": total_rows,
            "tb_diff_before": tb_diff,
            "warnings": warnings,
            **extra,
        }
    finally:
        conn.close()


def create_verified_pre_merge_backup(
    entity_type: str,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Create a SQLite online ``.backup()`` snapshot and verify ``integrity_check == ok``."""
    et = _normalize_entity_type(entity_type)
    source_path = db_path or get_db_path()
    if not os.path.isfile(source_path):
        raise MasterMergeError(f"Database file not found for pre-merge backup: {source_path}")

    backup_dir = os.path.join(os.path.dirname(os.path.abspath(source_path)), "backups")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = os.path.join(backup_dir, f"pre_merge_{et}_{stamp}.db")

    try:
        os.makedirs(backup_dir, exist_ok=True)
        src = sqlite3.connect(source_path)
        try:
            dest = sqlite3.connect(backup_path)
            try:
                src.backup(dest)
                dest.commit()
            finally:
                dest.close()
        finally:
            src.close()
    except (OSError, sqlite3.Error) as exc:
        raise MasterMergeError(
            f"Merge aborted — failed to create pre-merge backup: {exc}"
        ) from exc

    # Verify backup strictly read-only
    try:
        if not os.path.isfile(backup_path) or os.path.getsize(backup_path) == 0:
            raise MasterMergeError("Merge aborted — pre-merge backup file is empty.")
        chk = _open_readonly(backup_path)
        try:
            integrity = str(chk.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            chk.close()
        if integrity != "ok":
            raise MasterMergeError(
                f"Merge aborted — pre-merge backup integrity check failed: {integrity}"
            )
    except MasterMergeError:
        raise
    except sqlite3.Error as exc:
        raise MasterMergeError(
            f"Merge aborted — could not verify pre-merge backup: {exc}"
        ) from exc

    return {
        "path": backup_path,
        "integrity": integrity,
        "size_bytes": os.path.getsize(backup_path),
        "sha256": compute_sha256(backup_path),
    }


def _rowcount(cur: sqlite3.Cursor) -> int:
    return int(cur.rowcount) if cur.rowcount and cur.rowcount > 0 else 0


def _merge_ledger_pair(
    cur: sqlite3.Cursor,
    entity_table: str,
    keep_id: int,
    merge_id: int,
    keep_ledger_id: int | None,
    merge_ledger_id: int | None,
    *,
    is_customer: bool,
) -> tuple[int, int, float]:
    """Transfer ledger txns, journal lines, and opening balance from merge_ledger to keep_ledger."""
    moved_txns = 0
    moved_je = 0
    ob_transferred = 0.0

    if not merge_ledger_id:
        return moved_txns, moved_je, ob_transferred

    if not keep_ledger_id:
        # Keep record has no ledger yet — adopt merge's ledger cleanly.
        cur.execute(
            f"UPDATE {entity_table} SET ledger_id = ? WHERE id = ?",
            (int(merge_ledger_id), int(keep_id)),
        )
        cur.execute(
            f"UPDATE {entity_table} SET ledger_id = NULL WHERE id = ?",
            (int(merge_id),),
        )
        return 0, 0, 0.0

    if int(keep_ledger_id) == int(merge_ledger_id):
        return 0, 0, 0.0

    cur.execute(
        "UPDATE ledger_transactions SET ledger_id = ? WHERE ledger_id = ?",
        (int(keep_ledger_id), int(merge_ledger_id)),
    )
    moved_txns = _rowcount(cur)

    cur.execute(
        "UPDATE journal_entry_items SET ledger_id = ? WHERE ledger_id = ?",
        (int(keep_ledger_id), int(merge_ledger_id)),
    )
    moved_je = _rowcount(cur)

    keep_row = cur.execute(
        "SELECT opening_balance, opening_balance_type FROM account_ledgers WHERE id = ?",
        (int(keep_ledger_id),),
    ).fetchone()
    merge_row = cur.execute(
        "SELECT opening_balance, opening_balance_type FROM account_ledgers WHERE id = ?",
        (int(merge_ledger_id),),
    ).fetchone()

    if keep_row and merge_row:
        keep_signed = _signed_opening_balance(keep_row[0], keep_row[1])
        merge_signed = _signed_opening_balance(merge_row[0], merge_row[1])
        if abs(merge_signed) > 0.0:
            new_signed = round(keep_signed + merge_signed, 4)
            new_ob_amt = round(abs(new_signed), 4)
            if abs(new_signed) <= 1e-6:
                new_ob_amt = 0.0
                new_ob_type = str(keep_row[1] or ("Debit" if is_customer else "Credit"))
            else:
                new_ob_type = "Debit" if new_signed > 0 else "Credit"

            cur.execute(
                "UPDATE account_ledgers SET opening_balance = ?, opening_balance_type = ? WHERE id = ?",
                (new_ob_amt, new_ob_type, int(keep_ledger_id)),
            )
            cur.execute(
                "UPDATE account_ledgers SET opening_balance = 0.0 WHERE id = ?",
                (int(merge_ledger_id),),
            )
            # Keep master opening_balance in sync with ledger convention
            # (Customer: +Debit / -Credit; Supplier: +Credit / -Debit)
            master_ob = round(new_signed if is_customer else -new_signed, 2)
            cur.execute(
                f"UPDATE {entity_table} SET opening_balance = ? WHERE id = ?",
                (master_ob, int(keep_id)),
            )
            ob_transferred = round(merge_signed, 2)

    return moved_txns, moved_je, ob_transferred


def _merge_item_references(
    cur: sqlite3.Cursor,
    keep_id: int,
    merge_id: int,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    moved: dict[str, int] = {}
    blended_batches: list[dict[str, Any]] = []

    # 1. Handle stock_batches carefully (UNIQUE(item_id, batch_no))
    keep_batches = {
        r[1]: {
            "id": int(r[0]),
            "batch_no": r[1],
            "expiry": r[2] or "",
            "pack_size": r[3] or "",
            "mrp": float(r[4] or 0.0),
            "purchase_rate": float(r[5] or 0.0),
            "net_rate": float(r[6] or 0.0),
            "stock_qty": float(r[7] or 0.0),
        }
        for r in cur.execute(
            "SELECT id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty "
            "FROM stock_batches WHERE item_id = ?",
            (int(keep_id),),
        ).fetchall()
    }
    merge_batches = cur.execute(
        "SELECT id, batch_no, expiry, pack_size, mrp, purchase_rate, net_rate, stock_qty "
        "FROM stock_batches WHERE item_id = ?",
        (int(merge_id),),
    ).fetchall()

    batches_moved = 0
    batches_blended = 0
    batch_fk_tables = (
        "sales_invoice_items",
        "credit_note_items",
        "debit_note_items",
        "stock_adjustments",
    )

    for mb in merge_batches:
        mb_id = int(mb[0])
        batch_no = mb[1]
        mb_expiry = mb[2] or ""
        mb_pack = mb[3] or ""
        mb_mrp = float(mb[4] or 0.0)
        mb_pr = float(mb[5] or 0.0)
        mb_nr = float(mb[6] or 0.0)
        mb_qty = float(mb[7] or 0.0)

        kb = keep_batches.get(batch_no)
        if kb is not None:
            kb_id = kb["id"]
            blended_net = _blend_batch_net_rate(
                kb["stock_qty"],
                kb["net_rate"],
                kb["pack_size"],
                mb_qty,
                mb_nr,
                mb_pack,
            )
            blended_pr = _blend_batch_net_rate(
                kb["stock_qty"],
                kb["purchase_rate"],
                kb["pack_size"],
                mb_qty,
                mb_pr,
                mb_pack,
            )
            new_qty = kb["stock_qty"] + mb_qty
            new_expiry = kb["expiry"] or mb_expiry
            new_pack = kb["pack_size"] or mb_pack
            new_mrp = kb["mrp"] if kb["mrp"] > 0 else mb_mrp

            cur.execute(
                """
                UPDATE stock_batches
                SET stock_qty = ?, net_rate = ?, purchase_rate = ?,
                    expiry = ?, pack_size = ?, mrp = ?
                WHERE id = ?
                """,
                (new_qty, blended_net, blended_pr, new_expiry, new_pack, new_mrp, kb_id),
            )
            # Repoint every FK referencing merge_batch_id before deleting it
            for btbl in batch_fk_tables:
                if _table_exists(cur, btbl):
                    cur.execute(
                        f"UPDATE {btbl} SET stock_batch_id = ? WHERE stock_batch_id = ?",
                        (kb_id, mb_id),
                    )
            cur.execute("DELETE FROM stock_batches WHERE id = ?", (mb_id,))
            batches_blended += 1
            blended_batches.append(
                {
                    "batch_no": batch_no,
                    "keep_batch_id": kb_id,
                    "merge_batch_id": mb_id,
                    "combined_qty": new_qty,
                    "blended_net_rate": blended_net,
                }
            )
        else:
            cur.execute(
                "UPDATE stock_batches SET item_id = ? WHERE id = ?",
                (int(keep_id), mb_id),
            )
            batches_moved += 1

    moved["stock_batches_move"] = batches_moved
    moved["stock_batches_blend"] = batches_blended

    # 2. Move line-item & adjustment references
    for tbl in (
        "purchase_invoice_items",
        "sales_invoice_items",
        "credit_note_items",
        "debit_note_items",
        "stock_adjustments",
        "hold_bill_items",
    ):
        if _table_exists(cur, tbl):
            cur.execute(
                f"UPDATE {tbl} SET item_id = ? WHERE item_id = ?",
                (int(keep_id), int(merge_id)),
            )
            moved[tbl] = _rowcount(cur)
        else:
            moved[tbl] = 0

    # 3. Item ingredients (avoid duplicate (drug_id, power) rows)
    if _table_exists(cur, "item_ingredients"):
        keep_ings = {
            (int(r[0]), str(r[1] or "").strip().upper())
            for r in cur.execute(
                "SELECT drug_id, power FROM item_ingredients WHERE item_id = ?",
                (int(keep_id),),
            ).fetchall()
        }
        ing_moved = 0
        ing_dedup = 0
        for row in cur.execute(
            "SELECT id, drug_id, power FROM item_ingredients WHERE item_id = ?",
            (int(merge_id),),
        ).fetchall():
            sig = (int(row[1]), str(row[2] or "").strip().upper())
            if sig in keep_ings:
                cur.execute("DELETE FROM item_ingredients WHERE id = ?", (int(row[0]),))
                ing_dedup += 1
            else:
                cur.execute(
                    "UPDATE item_ingredients SET item_id = ? WHERE id = ?",
                    (int(keep_id), int(row[0])),
                )
                keep_ings.add(sig)
                ing_moved += 1
        moved["item_ingredients_move"] = ing_moved
        moved["item_ingredients_dedup"] = ing_dedup
    else:
        moved["item_ingredients_move"] = 0
        moved["item_ingredients_dedup"] = 0

    # 4. Item opening balances (UNIQUE(item_id, opening_date))
    if _table_exists(cur, "item_opening_balances"):
        keep_obs = {
            r[0]: (int(r[1]), float(r[2] or 0.0))
            for r in cur.execute(
                "SELECT opening_date, id, opening_stock FROM item_opening_balances WHERE item_id = ?",
                (int(keep_id),),
            ).fetchall()
        }
        ob_moved = 0
        ob_blended = 0
        for row in cur.execute(
            "SELECT id, opening_date, opening_stock FROM item_opening_balances WHERE item_id = ?",
            (int(merge_id),),
        ).fetchall():
            mid, odate, ostock = int(row[0]), row[1], float(row[2] or 0.0)
            if odate in keep_obs:
                kid, kstock = keep_obs[odate]
                cur.execute(
                    "UPDATE item_opening_balances SET opening_stock = ? WHERE id = ?",
                    (kstock + ostock, kid),
                )
                cur.execute("DELETE FROM item_opening_balances WHERE id = ?", (mid,))
                ob_blended += 1
            else:
                cur.execute(
                    "UPDATE item_opening_balances SET item_id = ? WHERE id = ?",
                    (int(keep_id), mid),
                )
                ob_moved += 1
        moved["item_opening_balances_move"] = ob_moved
        moved["item_opening_balances_blend"] = ob_blended
    else:
        moved["item_opening_balances_move"] = 0
        moved["item_opening_balances_blend"] = 0

    # Sync items.opening_stock column if present
    item_cols = _table_columns(cur, "items")
    if "opening_stock" in item_cols:
        row = cur.execute(
            "SELECT COALESCE(opening_stock, 0.0) FROM items WHERE id = ?",
            (int(merge_id),),
        ).fetchone()
        merge_os = float(row[0] or 0.0) if row else 0.0
        if merge_os != 0.0:
            cur.execute(
                "UPDATE items SET opening_stock = COALESCE(opening_stock, 0.0) + ? WHERE id = ?",
                (merge_os, int(keep_id)),
            )
            cur.execute("UPDATE items SET opening_stock = 0.0 WHERE id = ?", (int(merge_id),))

    return moved, blended_batches


def merge_masters(
    entity_type: str,
    keep_id: int,
    merge_id: int,
    *,
    reason: str = "",
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge ``merge_id`` into ``keep_id`` atomically with verified pre-merge backup."""
    effective_actor = require_admin_access(actor)
    et = _normalize_entity_type(entity_type)
    keep_id = int(keep_id)
    merge_id = int(merge_id)
    clean_reason = str(reason or "").strip()

    # Ensure schema exists before backup & transaction (no DDL inside BEGIN IMMEDIATE)
    ensure_schema()

    # Pre-validate before taking a backup
    chk_conn = get_connection()
    try:
        _validate_pair(chk_conn, et, keep_id, merge_id)
    finally:
        chk_conn.close()

    # 1. Mandatory validated online backup BEFORE mutation
    backup = create_verified_pre_merge_backup(et)

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")

        keep, merge = _validate_pair(conn, et, keep_id, merge_id)
        tb_diff_before = _get_tb_diff_on_conn(conn)
        moved: dict[str, int] = {}
        blended_batches: list[dict[str, Any]] = []
        ob_transferred = 0.0

        if et == "customer":
            for tbl in ("sales_invoices", "credit_notes", "customer_receipts"):
                cur.execute(
                    f"UPDATE {tbl} SET customer_id = ? WHERE customer_id = ?",
                    (keep_id, merge_id),
                )
                moved[tbl] = _rowcount(cur)
            for opt_tbl in ("patient_addresses", "hold_bills"):
                if _table_exists(cur, opt_tbl):
                    cur.execute(
                        f"UPDATE {opt_tbl} SET customer_id = ? WHERE customer_id = ?",
                        (keep_id, merge_id),
                    )
                    moved[opt_tbl] = _rowcount(cur)
                else:
                    moved[opt_tbl] = 0

            tx_n, je_n, ob_transferred = _merge_ledger_pair(
                cur,
                "customers",
                keep_id,
                merge_id,
                keep.get("ledger_id"),
                merge.get("ledger_id"),
                is_customer=True,
            )
            moved["ledger_transactions"] = tx_n
            moved["journal_entry_items"] = je_n
            cur.execute(
                "UPDATE customers SET is_active = 0, merged_into_id = ?, opening_balance = 0.0 WHERE id = ?",
                (keep_id, merge_id),
            )

        elif et == "supplier":
            for tbl in ("purchase_invoices", "debit_notes", "supplier_payments"):
                cur.execute(
                    f"UPDATE {tbl} SET supplier_id = ? WHERE supplier_id = ?",
                    (keep_id, merge_id),
                )
                moved[tbl] = _rowcount(cur)

            tx_n, je_n, ob_transferred = _merge_ledger_pair(
                cur,
                "suppliers",
                keep_id,
                merge_id,
                keep.get("ledger_id"),
                merge.get("ledger_id"),
                is_customer=False,
            )
            moved["ledger_transactions"] = tx_n
            moved["journal_entry_items"] = je_n
            cur.execute(
                "UPDATE suppliers SET is_active = 0, merged_into_id = ?, opening_balance = 0.0 WHERE id = ?",
                (keep_id, merge_id),
            )

        else:  # item
            moved, blended_batches = _merge_item_references(cur, keep_id, merge_id)
            cur.execute(
                "UPDATE items SET is_active = 0, merged_into_id = ? WHERE id = ?",
                (keep_id, merge_id),
            )

        # Verify FK integrity inside the transaction
        fk_violations = cur.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise MasterMergeError(
                f"Merge aborted and rolled back — {len(fk_violations)} foreign key violation(s)."
            )

        # Verify Trial Balance difference is mathematically unchanged
        tb_diff_after = _get_tb_diff_on_conn(conn)
        if abs(tb_diff_after - tb_diff_before) > EPSILON:
            raise MasterMergeError(
                f"Merge aborted and rolled back — Trial Balance diff changed "
                f"from {tb_diff_before:.2f} to {tb_diff_after:.2f}."
            )

        moved_summary = ", ".join(f"{k}={v}" for k, v in moved.items() if v)
        if ob_transferred:
            moved_summary = (
                f"{moved_summary}, ob_transferred={ob_transferred:+.2f}"
                if moved_summary
                else f"ob_transferred={ob_transferred:+.2f}"
            )
        audit_reason_parts = [
            f"Merged {et.upper()} '{merge['name']}' (ID {merge_id}) into '{keep['name']}' (ID {keep_id})",
            f"moved=[{moved_summary or 'none'}]",
            f"backup={backup['path']}",
        ]
        if clean_reason:
            audit_reason_parts.append(f"reason={clean_reason}")
        audit_reason = " | ".join(audit_reason_parts)

        audit_id = AuditLogDAO.record(
            module="MASTER_MERGE",
            doc_id=merge_id,
            doc_no=f"{et.upper()}:{merge_id}->{keep_id}",
            action="MERGE",
            old_amount=tb_diff_before,
            new_amount=tb_diff_after,
            reason=audit_reason,
            actor=effective_actor,
            cur=cur,
        )

        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()

    return {
        "entity_type": et,
        "keep_id": keep_id,
        "keep_name": keep["name"],
        "merge_id": merge_id,
        "merge_name": merge["name"],
        "moved_counts": moved,
        "blended_batches": blended_batches,
        "ob_transferred": ob_transferred,
        "backup_path": backup["path"],
        "backup_sha256": backup["sha256"],
        "backup_integrity": backup["integrity"],
        "audit_log_id": audit_id,
        "tb_diff_before": tb_diff_before,
        "tb_diff_after": tb_diff_after,
    }


__all__ = [
    "ENTITY_TYPES",
    "MasterMergeError",
    "ensure_schema",
    "require_admin_access",
    "normalize_name",
    "normalize_phone_numbers",
    "get_trial_balance_diff",
    "list_active_records",
    "find_duplicates",
    "preview_merge",
    "create_verified_pre_merge_backup",
    "merge_masters",
]
