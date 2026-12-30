"""Application authentication and two-role permission policy.

This module is the only source of truth for user roles and application
permissions. Ledger system roles in ``database.account_roles`` are unrelated.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from typing import Any

from database.connection import get_connection

ROLE_ADMIN = "ADMIN"
ROLE_PHARMACIST_STAFF = "PHARMACIST/STAFF"
USER_ROLES = (ROLE_ADMIN, ROLE_PHARMACIST_STAFF)

PERM_VIEW_MASTERS = "view_masters"
PERM_PURCHASE = "purchase"
PERM_SALES = "sales"
PERM_COUNTER_SALE = "counter_sale"
PERM_CREDIT_NOTE = "credit_note"
PERM_DEBIT_NOTE = "debit_note"
PERM_CUSTOMER_RECEIPT = "customer_receipt"
PERM_SUPPLIER_PAYMENT = "supplier_payment"
PERM_REPORTS = "reports"
PERM_PRINT_PDF = "print_pdf"
PERM_EDIT_TRANSACTIONS = "edit_transactions"
PERM_DELETE_TRANSACTIONS = "delete_transactions"
PERM_IMPORT_DATA = "import_data"
PERM_BACKUP = "backup"
PERM_RESTORE = "restore"
PERM_USER_MANAGEMENT = "user_management"
PERM_ROLE_ADMINISTRATION = "role_administration"
PERM_SECURITY_AUDIT = "security_audit"
PERM_PASSWORD_RESET_OTHERS = "password_reset_others"
PERM_DEACTIVATE_USERS = "deactivate_users"
PERM_FINANCIAL_YEAR_MANAGEMENT = "financial_year_management"
PERM_CATEGORY_MANAGEMENT = "category_management"
PERM_STOCK_ADJUSTMENT = "stock_adjustment"
PERM_ACCOUNT_VOUCHERS = "account_vouchers"
PERM_MASTER_MERGE = "master_merge"

# Granular permission ticks shown on the New User / Edit Permissions screen.
# Each entry is (storage_key, display_label, tuple_of_granted_permissions).
STAFF_PERMISSION_TICKS = (
    ("sale_entry", "Sale Entry", (PERM_SALES, PERM_COUNTER_SALE, PERM_PRINT_PDF)),
    ("purchase_entry", "Purchase Entry", (PERM_PURCHASE, PERM_DEBIT_NOTE, PERM_CREDIT_NOTE, PERM_PRINT_PDF)),
    ("stock_adjustment", "Stock Adjustment", (PERM_STOCK_ADJUSTMENT,)),
    ("account_vouchers", "Account Vouchers", (PERM_ACCOUNT_VOUCHERS, PERM_CUSTOMER_RECEIPT, PERM_SUPPLIER_PAYMENT, PERM_PRINT_PDF)),
    ("reports", "Reports", (PERM_REPORTS, PERM_PRINT_PDF)),
    ("masters", "Masters", (PERM_VIEW_MASTERS,)),
    ("backup", "Backup", (PERM_BACKUP,)),
    ("delete", "Delete", (PERM_DELETE_TRANSACTIONS,)),
)
STAFF_PERMISSION_KEYS = tuple(key for key, _label, _perms in STAFF_PERMISSION_TICKS)
_TICK_TO_PERMISSIONS = {key: frozenset(perms) for key, _label, perms in STAFF_PERMISSION_TICKS}
STAFF_ASSIGNABLE_PERMISSIONS = frozenset().union(*_TICK_TO_PERMISSIONS.values())

# Permissions that can NEVER be granted to non-ADMIN staff accounts.
ADMIN_ONLY_PERMISSIONS = frozenset({
    PERM_USER_MANAGEMENT,
    PERM_ROLE_ADMINISTRATION,
    PERM_SECURITY_AUDIT,
    PERM_PASSWORD_RESET_OTHERS,
    PERM_DEACTIVATE_USERS,
    PERM_FINANCIAL_YEAR_MANAGEMENT,
    PERM_CATEGORY_MANAGEMENT,
    PERM_IMPORT_DATA,
    PERM_RESTORE,
    PERM_MASTER_MERGE,
})

STAFF_PERMISSIONS = frozenset({
    PERM_VIEW_MASTERS, PERM_PURCHASE, PERM_SALES, PERM_COUNTER_SALE,
    PERM_CREDIT_NOTE, PERM_DEBIT_NOTE, PERM_CUSTOMER_RECEIPT,
    PERM_SUPPLIER_PAYMENT, PERM_REPORTS, PERM_PRINT_PDF,
    PERM_STOCK_ADJUSTMENT, PERM_ACCOUNT_VOUCHERS,
})
ADMIN_PERMISSIONS = frozenset({
    PERM_VIEW_MASTERS, PERM_PURCHASE, PERM_SALES, PERM_COUNTER_SALE,
    PERM_CREDIT_NOTE, PERM_DEBIT_NOTE, PERM_CUSTOMER_RECEIPT,
    PERM_SUPPLIER_PAYMENT, PERM_REPORTS, PERM_PRINT_PDF,
    PERM_STOCK_ADJUSTMENT, PERM_ACCOUNT_VOUCHERS,
    PERM_EDIT_TRANSACTIONS, PERM_DELETE_TRANSACTIONS, PERM_IMPORT_DATA,
    PERM_BACKUP, PERM_RESTORE, PERM_USER_MANAGEMENT,
    PERM_ROLE_ADMINISTRATION, PERM_SECURITY_AUDIT,
    PERM_PASSWORD_RESET_OTHERS, PERM_DEACTIVATE_USERS,
    PERM_FINANCIAL_YEAR_MANAGEMENT,
    PERM_CATEGORY_MANAGEMENT,
    PERM_MASTER_MERGE,
})
PERMISSIONS = {
    ROLE_ADMIN: ADMIN_PERMISSIONS,
    ROLE_PHARMACIST_STAFF: STAFF_PERMISSIONS,
}
MENU_PERMISSIONS = {
    "Account Roles": PERM_ROLE_ADMINISTRATION,
    "Import Data": PERM_IMPORT_DATA,
    "Backup & Restore": PERM_BACKUP,
    "User Management": PERM_USER_MANAGEMENT,
    "User Master": PERM_USER_MANAGEMENT,
    "Financial Year": PERM_FINANCIAL_YEAR_MANAGEMENT,
    "Category Master": PERM_CATEGORY_MANAGEMENT,
    "Today's Edits & Deletes": PERM_SECURITY_AUDIT,
    "Duplicate Master Merge": PERM_MASTER_MERGE,
}

# Exact permission required for every (menu, action) route in the app.
_ACTION_PERMISSIONS = {
    # Sales
    ("Sales", "New Bill"): PERM_COUNTER_SALE,
    ("Sales", "Counter Sale"): PERM_COUNTER_SALE,
    ("Sales", "Sales Bill"): PERM_COUNTER_SALE,
    ("Sales", "Patient Bill History"): PERM_SALES,
    ("Sales", "Patient History – Bill Number Wise"): PERM_SALES,
    ("Sales", "Patient History - Bill Number Wise"): PERM_SALES,
    ("Sales", "Day End"): PERM_SALES,
    # Purchase
    ("Purchase", "New Purchase"): PERM_PURCHASE,
    ("Purchase", "Purchase History"): PERM_PURCHASE,
    ("Purchase", "Stock Adjustment"): PERM_STOCK_ADJUSTMENT,
    ("Purchase", "Adjusted Stock"): PERM_STOCK_ADJUSTMENT,
    ("Purchase", "Debit Note (Return to Supplier)"): PERM_DEBIT_NOTE,
    ("Purchase", "Debit Note"): PERM_DEBIT_NOTE,
    ("Purchase", "Credit Note (Return from Customer)"): PERM_CREDIT_NOTE,
    ("Purchase", "Credit Note"): PERM_CREDIT_NOTE,
    # Account
    ("Account", "Supplier Payment Voucher"): PERM_SUPPLIER_PAYMENT,
    ("Account", "Supplier Payment"): PERM_SUPPLIER_PAYMENT,
    ("Account", "Customer Receipt Voucher"): PERM_CUSTOMER_RECEIPT,
    ("Account", "Customer Receipt"): PERM_CUSTOMER_RECEIPT,
    ("Account", "Customer Payment Voucher"): PERM_CUSTOMER_RECEIPT,
    ("Account", "Customer Payment"): PERM_CUSTOMER_RECEIPT,
    ("Account", "Cash Book"): PERM_ACCOUNT_VOUCHERS,
    ("Account", "Bank Book"): PERM_ACCOUNT_VOUCHERS,
    ("Account", "Ledger"): PERM_ACCOUNT_VOUCHERS,
    ("Account", "Journal Entry"): PERM_ACCOUNT_VOUCHERS,
    ("Account", "Account Roles"): PERM_ROLE_ADMINISTRATION,
    ("Account", "Trial Balance"): PERM_ACCOUNT_VOUCHERS,
    ("Account", "Profit & Loss"): PERM_ACCOUNT_VOUCHERS,
    ("Account", "Balance Sheet"): PERM_ACCOUNT_VOUCHERS,
    # Master (ADMIN-only + Backup + operational masters)
    ("Master", "User Master"): PERM_USER_MANAGEMENT,
    ("Master", "User Management"): PERM_USER_MANAGEMENT,
    ("Master", "Import Data"): PERM_IMPORT_DATA,
    ("Master", "Financial Year"): PERM_FINANCIAL_YEAR_MANAGEMENT,
    ("Master", "Category Master"): PERM_CATEGORY_MANAGEMENT,
    ("Master", "Backup & Restore"): PERM_BACKUP,
    ("Master", "Duplicate Master Merge"): PERM_MASTER_MERGE,
    ("Reports", "Today's Edits & Deletes"): PERM_SECURITY_AUDIT,
    ("Master", "Today's Edits & Deletes"): PERM_SECURITY_AUDIT,
}


def get_menu_permission(menu: str, action: str) -> str | None:
    """Return the required permission name for a top-level menu + action route."""
    if action in MENU_PERMISSIONS:
        return MENU_PERMISSIONS[action]
    if (menu, action) in _ACTION_PERMISSIONS:
        return _ACTION_PERMISSIONS[(menu, action)]
    if menu in ("Reports", "Schedule"):
        return PERM_REPORTS
    if menu == "Master":
        return PERM_VIEW_MASTERS
    if menu == "Sales":
        return PERM_SALES
    if menu == "Purchase":
        return PERM_PURCHASE
    if menu == "Account":
        return PERM_ACCOUNT_VOUCHERS
    return None

PBKDF2_ALGORITHM = "sha256"
PBKDF2_ITERATIONS = 240_000


class AuthenticationError(ValueError):
    """Raised when authentication or account administration is refused."""


class PermissionDenied(AuthenticationError):
    """Raised when the active user lacks a named permission."""


def ensure_auth_schema() -> None:
    conn = get_connection()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS app_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login_at TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS auth_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            username TEXT NOT NULL,
            action TEXT NOT NULL,
            success INTEGER NOT NULL,
            details TEXT DEFAULT ''
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS app_user_permissions (
            user_id INTEGER NOT NULL,
            permission_key TEXT NOT NULL,
            allowed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, permission_key),
            FOREIGN KEY (user_id) REFERENCES app_users(id) ON DELETE CASCADE
        )""")
        conn.commit()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 8:
        raise AuthenticationError("Password must contain at least 8 characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(PBKDF2_ALGORITHM, password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_{PBKDF2_ALGORITHM}${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, iterations, salt_hex, digest_hex = encoded.split("$", 3)
        if scheme != f"pbkdf2_{PBKDF2_ALGORITHM}":
            return False
        digest = hashlib.pbkdf2_hmac(PBKDF2_ALGORITHM, password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (AttributeError, TypeError, ValueError):
        return False


def _validate_role(role: str) -> str:
    if role not in USER_ROLES:
        raise AuthenticationError("Role is not supported.")
    return role


def _audit(username: str, action: str, success: bool, details: str = "") -> None:
    conn = get_connection()
    conn._suppress_sync_notify = True
    try:
        conn.execute("INSERT INTO auth_audit_log (timestamp, username, action, success, details) VALUES (?, ?, ?, ?, ?)", (_now(), username, action, int(success), details))
        conn.commit()
    finally:
        conn.close()


def list_users() -> list[dict[str, Any]]:
    ensure_auth_schema()
    conn = get_connection()
    try:
        rows = conn.execute("SELECT id, username, role, is_active, created_at, updated_at, last_login_at FROM app_users ORDER BY username").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_user(username: str) -> dict[str, Any] | None:
    ensure_auth_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM app_users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def user_count() -> int:
    return len(list_users())


def active_admin_count(conn=None) -> int:
    own = conn is None
    conn = conn or get_connection()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM app_users WHERE role = ? AND is_active = 1", (ROLE_ADMIN,)).fetchone()[0])
    finally:
        if own:
            conn.close()


def create_first_admin(username: str, password: str) -> dict[str, Any]:
    ensure_auth_schema()
    username = username.strip()
    if not username:
        raise AuthenticationError("Username is required.")
    conn = get_connection()
    try:
        if conn.execute("SELECT COUNT(*) FROM app_users").fetchone()[0]:
            raise AuthenticationError("First ADMIN already exists.")
        now = _now()
        cursor = conn.execute("INSERT INTO app_users (username, password_hash, role, created_at, updated_at) VALUES (?, ?, ?, ?, ?)", (username, hash_password(password), ROLE_ADMIN, now, now))
        conn.commit()
        _audit(username, "first_admin_created", True)
        return {"id": cursor.lastrowid, "username": username, "role": ROLE_ADMIN, "is_active": 1}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def authenticate(username: str, password: str) -> dict[str, Any] | None:
    ensure_auth_schema()
    user = get_user(username.strip())
    if not user or not user["is_active"] or not verify_password(password, user["password_hash"]):
        _audit(username.strip(), "login", False, "invalid credentials or inactive account")
        return None
    conn = get_connection()
    conn._suppress_sync_notify = True
    try:
        conn.execute("UPDATE app_users SET last_login_at = ?, updated_at = ? WHERE id = ?", (_now(), _now(), user["id"]))
        conn.commit()
    finally:
        conn.close()
    _audit(user["username"], "login", True)
    return {key: user[key] for key in ("id", "username", "role", "is_active")}


def _require_actor(actor: dict[str, Any] | None, permission: str) -> None:
    if not actor or not has_permission(actor, permission):
        raise PermissionDenied(f"Permission required: {permission}")


def _normalize_permission_ticks(
    permissions: dict[str, Any] | list[str] | set[str] | tuple[str, ...],
) -> dict[str, bool]:
    """Normalize a mapping or iterable of tick keys/labels to all 8 canonical keys."""
    label_to_key = {label.lower(): key for key, label, _perms in STAFF_PERMISSION_TICKS}
    normalized = {key: False for key in STAFF_PERMISSION_KEYS}
    if isinstance(permissions, dict):
        for raw_key, value in permissions.items():
            key = str(raw_key).strip()
            if key not in normalized:
                key = label_to_key.get(key.lower(), "")
            if key in normalized:
                normalized[key] = bool(value)
    else:
        for raw_key in permissions:
            key = str(raw_key).strip()
            if key not in normalized:
                key = label_to_key.get(key.lower(), "")
            if key in normalized:
                normalized[key] = True
    return normalized


def get_user_permission_ticks(user_id: int) -> dict[str, bool] | None:
    """Return saved custom permission ticks for ``user_id``, or ``None`` if legacy/default."""
    ensure_auth_schema()
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT permission_key, allowed FROM app_user_permissions WHERE user_id = ?",
            (int(user_id),),
        ).fetchall()
        if not rows:
            return None
        result = {key: False for key in STAFF_PERMISSION_KEYS}
        for row in rows:
            key = row["permission_key"]
            if key in result:
                result[key] = bool(row["allowed"])
        return result
    finally:
        conn.close()


def get_effective_permission_ticks(user: dict[str, Any] | None) -> dict[str, bool]:
    """Return the effective 8-tick dictionary for UI display."""
    if not user or not user.get("is_active"):
        return {key: False for key in STAFF_PERMISSION_KEYS}
    if user.get("role") == ROLE_ADMIN:
        return {key: True for key in STAFF_PERMISSION_KEYS}
    uid = user.get("id")
    if uid is not None:
        custom = get_user_permission_ticks(int(uid))
        if custom is not None:
            return custom
    default_perms = PERMISSIONS.get(user.get("role"), frozenset())
    return {
        key: all(p in default_perms for p in perms if p != PERM_PRINT_PDF)
        for key, _label, perms in STAFF_PERMISSION_TICKS
    }


def set_user_permissions(
    actor: dict[str, Any],
    user_id: int,
    permissions: dict[str, Any] | list[str] | set[str] | tuple[str, ...],
) -> dict[str, bool]:
    """ADMIN-only: replace the granular permission ticks for a user."""
    _require_actor(actor, PERM_USER_MANAGEMENT)
    normalized = _normalize_permission_ticks(permissions)
    ensure_auth_schema()
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, username, role FROM app_users WHERE id = ?", (int(user_id),)
        ).fetchone()
        if not row:
            raise AuthenticationError("User not found.")
        if row["role"] == ROLE_ADMIN:
            raise AuthenticationError("ADMIN always has full permissions.")
        for key, allowed in normalized.items():
            conn.execute(
                """INSERT INTO app_user_permissions (user_id, permission_key, allowed)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user_id, permission_key)
                   DO UPDATE SET allowed = excluded.allowed""",
                (int(user_id), key, int(bool(allowed))),
            )
        conn.commit()
    finally:
        conn.close()
    enabled = [k for k, v in normalized.items() if v]
    _audit(actor["username"], "permissions_changed", True, f"{row['username']}:{','.join(enabled) or 'none'}")
    return normalized


def _user_has_effective_permission(user: dict[str, Any], permission: str) -> bool:
    role = user.get("role")
    if role == ROLE_ADMIN:
        return permission in ADMIN_PERMISSIONS
    if role != ROLE_PHARMACIST_STAFF:
        return False
    if permission in ADMIN_ONLY_PERMISSIONS:
        return False
    uid = user.get("id")
    if uid is not None:
        custom = get_user_permission_ticks(int(uid))
        if custom is not None:
            granted: set[str] = set()
            for key, allowed in custom.items():
                if allowed:
                    granted.update(_TICK_TO_PERMISSIONS.get(key, frozenset()))
            return permission in granted
    return permission in STAFF_PERMISSIONS


def has_permission(user: dict[str, Any] | None, permission: str) -> bool:
    return bool(user and user.get("is_active") and _user_has_effective_permission(user, permission))


def create_user(
    actor: dict[str, Any],
    username: str,
    password: str,
    role: str,
    permissions: dict[str, Any] | list[str] | set[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    _require_actor(actor, PERM_USER_MANAGEMENT)
    role = _validate_role(role)
    username = username.strip()
    if not username:
        raise AuthenticationError("Username is required.")
    ensure_auth_schema()
    now = _now()
    conn = get_connection()
    try:
        cursor = conn.execute("INSERT INTO app_users (username, password_hash, role, created_at, updated_at) VALUES (?, ?, ?, ?, ?)", (username, hash_password(password), role, now, now))
        user_id = cursor.lastrowid
        if permissions is not None and role == ROLE_PHARMACIST_STAFF:
            normalized = _normalize_permission_ticks(permissions)
            for key, allowed in normalized.items():
                conn.execute(
                    """INSERT INTO app_user_permissions (user_id, permission_key, allowed)
                       VALUES (?, ?, ?)
                       ON CONFLICT(user_id, permission_key)
                       DO UPDATE SET allowed = excluded.allowed""",
                    (user_id, key, int(bool(allowed))),
                )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        raise AuthenticationError("Could not create user.") from exc
    finally:
        conn.close()
    _audit(actor["username"], "user_created", True, username)
    return {"id": user_id, "username": username, "role": role, "is_active": 1}


def change_role(actor: dict[str, Any], user_id: int, role: str) -> None:
    _require_actor(actor, PERM_ROLE_ADMINISTRATION)
    role = _validate_role(role)
    ensure_auth_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT username, role, is_active FROM app_users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise AuthenticationError("User not found.")
        if row["role"] == ROLE_ADMIN and role != ROLE_ADMIN and row["is_active"] and active_admin_count(conn) <= 1:
            raise AuthenticationError("At least one active ADMIN must remain.")
        conn.execute("UPDATE app_users SET role = ?, updated_at = ? WHERE id = ?", (role, _now(), user_id)); conn.commit()
    finally:
        conn.close()
    _audit(actor["username"], "role_changed", True, str(user_id))


def set_user_active(actor: dict[str, Any], user_id: int, active: bool) -> None:
    _require_actor(actor, PERM_DEACTIVATE_USERS)
    active = bool(active)
    ensure_auth_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT username, role, is_active FROM app_users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise AuthenticationError("User not found.")
        if row["role"] == ROLE_ADMIN and row["is_active"] and not active and active_admin_count(conn) <= 1:
            raise AuthenticationError("At least one active ADMIN must remain.")
        conn.execute("UPDATE app_users SET is_active = ?, updated_at = ? WHERE id = ?", (int(active), _now(), user_id)); conn.commit()
    finally:
        conn.close()
    _audit(actor["username"], "user_activation_changed", True,
           f"{row['username']}:{'activated' if active else 'deactivated'}")


def change_password(
    actor: dict[str, Any] | None,
    user_id: int,
    current_password: str,
    new_password: str,
) -> None:
    """Change a user's password with strict verification and permission checks.

    - If actor changes their own password: actor's current password must be verified.
    - If actor changes another user's password: actor must have PERM_PASSWORD_RESET_OTHERS,
      and the administrator's own current password must be verified.
    - Password strength is enforced: minimum 8 characters, non-whitespace,
      and different from current password when changing own password.
    """
    if not actor or not actor.get("is_active"):
        raise AuthenticationError("Active user session required.")

    if not isinstance(new_password, str) or len(new_password) < 8:
        raise AuthenticationError("Password must contain at least 8 characters.")

    if not new_password.strip():
        raise AuthenticationError("Password cannot consist solely of whitespace.")

    ensure_auth_schema()
    conn = get_connection()
    try:
        target_row = conn.execute(
            "SELECT id, username, password_hash, role, is_active FROM app_users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if not target_row:
            raise AuthenticationError("User not found.")

        actor_row = conn.execute(
            "SELECT id, username, password_hash, role, is_active FROM app_users WHERE id = ?",
            (actor.get("id"),),
        ).fetchone()
        if not actor_row or not actor_row["is_active"]:
            raise AuthenticationError("Active administrator/user account required.")

        is_self = actor_row["id"] == target_row["id"]

        if is_self:
            if not verify_password(current_password, actor_row["password_hash"]):
                _audit(actor_row["username"], "password_change_failed", False, "incorrect current password")
                raise AuthenticationError("Current password is incorrect.")
            if new_password == current_password:
                raise AuthenticationError("New password must be different from current password.")
            action = "password_changed"
            details = "own_password"
        else:
            if not has_permission(actor, PERM_PASSWORD_RESET_OTHERS):
                _audit(actor_row["username"], "password_reset_denied", False, f"target_user:{target_row['username']}")
                raise PermissionDenied(f"Permission required: {PERM_PASSWORD_RESET_OTHERS}")
            if not verify_password(current_password, actor_row["password_hash"]):
                _audit(actor_row["username"], "password_reset_failed", False, f"target_user:{target_row['username']} - incorrect admin password")
                raise AuthenticationError("Current administrator password is incorrect.")
            action = "password_reset"
            details = f"target_user:{target_row['username']} id:{user_id}"

        new_hash = hash_password(new_password)
        conn.execute(
            "UPDATE app_users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (new_hash, _now(), user_id),
        )
        conn.commit()
        _audit(actor_row["username"], action, True, details)
    finally:
        conn.close()


def reset_password(actor: dict[str, Any], user_id: int, password: str) -> None:
    _require_actor(actor, PERM_PASSWORD_RESET_OTHERS)
    ensure_auth_schema()
    conn = get_connection()
    try:
        row = conn.execute("SELECT username FROM app_users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise AuthenticationError("User not found.")
        conn.execute("UPDATE app_users SET password_hash = ?, updated_at = ? WHERE id = ?", (hash_password(password), _now(), user_id)); conn.commit()
    finally:
        conn.close()
    _audit(actor["username"], "password_reset", True, str(user_id))


def get_audit_log(limit: int = 100) -> list[dict[str, Any]]:
    ensure_auth_schema()
    conn = get_connection()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM auth_audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        conn.close()


class AuthSession:
    def __init__(self):
        self.user: dict[str, Any] | None = None

    def login(self, username: str, password: str) -> bool:
        self.user = authenticate(username, password)
        return self.user is not None

    def logout(self) -> None:
        if self.user:
            _audit(self.user["username"], "logout", True)
        self.user = None

    def has_permission(self, permission: str) -> bool:
        return has_permission(self.user, permission)

    def require(self, permission: str) -> None:
        _require_actor(self.user, permission)

    def is_admin(self) -> bool:
        return bool(self.user and self.user.get("is_active") and self.user.get("role") == ROLE_ADMIN)

    def can_delete(self) -> bool:
        """True if no user is logged in (headless tests) or active user has Delete permission."""
        if self.user is None:
            return True
        return self.has_permission(PERM_DELETE_TRANSACTIONS)

    def can_backup(self) -> bool:
        """True if no user is logged in (headless tests) or active user has Backup permission."""
        if self.user is None:
            return True
        return self.has_permission(PERM_BACKUP)

    def can_edit(self) -> bool:
        """True if no user is logged in (headless tests) or active user has Edit permission."""
        if self.user is None:
            return True
        return self.has_permission(PERM_EDIT_TRANSACTIONS)

    def can_access_menu(self, menu: str, action: str) -> bool:
        """Return whether the current session may open ``(menu, action)``."""
        perm = get_menu_permission(menu, action)
        if self.user is None:
            return perm is None or action not in MENU_PERMISSIONS
        if perm is None:
            return True
        return self.has_permission(perm)


session = AuthSession()

__all__ = [
    "ROLE_ADMIN", "ROLE_PHARMACIST_STAFF", "USER_ROLES", "PERMISSIONS", "STAFF_PERMISSIONS", "ADMIN_PERMISSIONS",
    "PERM_VIEW_MASTERS", "PERM_PURCHASE", "PERM_SALES", "PERM_COUNTER_SALE", "PERM_CREDIT_NOTE", "PERM_DEBIT_NOTE",
    "PERM_CUSTOMER_RECEIPT", "PERM_SUPPLIER_PAYMENT", "PERM_REPORTS", "PERM_PRINT_PDF", "PERM_EDIT_TRANSACTIONS",
    "PERM_DELETE_TRANSACTIONS", "PERM_IMPORT_DATA", "PERM_BACKUP", "PERM_RESTORE", "PERM_USER_MANAGEMENT",
    "PERM_ROLE_ADMINISTRATION", "PERM_SECURITY_AUDIT", "PERM_PASSWORD_RESET_OTHERS", "PERM_DEACTIVATE_USERS",
    "PERM_FINANCIAL_YEAR_MANAGEMENT",
    "PERM_CATEGORY_MANAGEMENT",
    "PERM_STOCK_ADJUSTMENT",
    "PERM_ACCOUNT_VOUCHERS",
    "PERM_MASTER_MERGE",
    "STAFF_PERMISSION_TICKS",
    "STAFF_PERMISSION_KEYS",
    "STAFF_ASSIGNABLE_PERMISSIONS",
    "ADMIN_ONLY_PERMISSIONS",
    "MENU_PERMISSIONS",
    "get_menu_permission",
    "get_user_permission_ticks",
    "get_effective_permission_ticks",
    "set_user_permissions",
    "AuthenticationError", "PermissionDenied", "ensure_auth_schema", "hash_password", "verify_password",
    "create_first_admin", "authenticate", "has_permission", "create_user", "change_role", "set_user_active",
    "reset_password", "change_password", "list_users", "get_user", "user_count", "active_admin_count", "get_audit_log", "AuthSession", "session",
]
