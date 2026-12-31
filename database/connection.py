import os
import shutil
import sqlite3
import sys
import threading
from datetime import datetime

APP_DATA_DIR_NAME = "PharmacyManagementSystem"
APP_DB_FILE_NAME = "pharmacy.db"

_DB_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
_DB_PATH = os.path.join(_DB_DIR, "pharmacy.db")


def get_app_data_dir() -> str:
    """Per-user writable directory for the packaged application.

    Packaging-only helper: development (unfrozen) runs keep using
    ``data/`` next to the source tree.  A PyInstaller build (``sys.frozen``)
    resolves to ``%LOCALAPPDATA%\\PharmacyManagementSystem`` so the EXE
    never writes beside itself (Program Files is not writable) and never
    touches the development database.
    """
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        # Non-standard Windows setups: fall back to ~/.AppData/Local.
        base = os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, APP_DATA_DIR_NAME)


def _default_db_path() -> str:
    if getattr(sys, "frozen", False):
        return os.path.join(get_app_data_dir(), APP_DB_FILE_NAME)
    return _DB_PATH


def get_db_path() -> str:
    """Resolve the database file path for connections.

    Honors PHARMACY_DB or PHARMACY_DB_PATH when set, except in explicit
    PRODUCTION mode, which is restricted to the existing source-tree
    production database. The test suite sets PHARMACY_DB per test class
    to a throwaway *_test_*.db file so the real application database is
    never touched by tests. The path is resolved on every call (not at
    import) so test classes can each point at their own database.

    Production code never sets PHARMACY_DB and always uses
    data/pharmacy.db (development) or the per-user app-data directory
    (packaged EXE — see get_app_data_dir()).
    """
    configured_path = (
        os.environ.get("PHARMACY_DB")
        or os.environ.get("PHARMACY_DB_PATH")
    )
    if os.environ.get("PHARMACY_MODE", "").upper() == "PRODUCTION":
        production_path = os.path.realpath(_DB_PATH)
        if os.environ.get("PHARMACY_STAGING_MODE") == "1":
            raise RuntimeError(
                "Production mode cannot be combined with the staging startup flag."
            )
        if configured_path and os.path.normcase(
            os.path.realpath(configured_path)
        ) != os.path.normcase(production_path):
            raise RuntimeError(
                "Production mode is restricted to the existing production "
                f"database: {production_path}"
            )
        return production_path

    db_path = configured_path or _default_db_path()
    # The full-suite runner sets this guard so a test that accidentally drops
    # PHARMACY_DB (or points it back at the app database) still cannot open
    # the real business database for writing.
    protected_path = os.environ.get("PHARMACY_TEST_PROTECTED_DB")
    safe_path = os.environ.get("PHARMACY_TEST_SAFE_DB")
    if protected_path and safe_path:
        if os.path.normcase(os.path.abspath(db_path)) == os.path.normcase(
            os.path.abspath(protected_path)
        ):
            return safe_path
    # The isolated test release must never fall back to a normal database.
    # Its entry point sets PHARMACY_DB explicitly; if that configuration is
    # ever lost, refuse rather than silently opening the production path.
    if os.environ.get("PHARMACY_TEST_RELEASE") == "1" and not (
        os.environ.get("PHARMACY_DB") or os.environ.get("PHARMACY_DB_PATH")
    ):
        raise RuntimeError(
            "[TEST RELEASE] PHARMACY_DB is not configured. Refusing to fall back "
            "to a normal application database."
        )
    return db_path


class _LicensedConnection(sqlite3.Connection):
    """A license lease covers the connection lifetime, including its transaction."""
    _license_gate = None
    _suppress_sync_notify = False
    _last_notified_changes = 0

    def commit(self):
        changes_before = self._last_notified_changes
        super().commit()
        try:
            current_changes = self.total_changes
        except sqlite3.Error:
            return
        if current_changes > changes_before:
            self._last_notified_changes = current_changes
            if not self._suppress_sync_notify:
                from database.sync_events import notify_data_changed
                notify_data_changed("db_commit")

    def close(self):
        try:
            super().close()
        finally:
            if self._license_gate is not None:
                self._license_gate.release()
                self._license_gate = None

    def __del__(self):
        # Explicit close is used by DAOs; also release abandoned read connections.
        try:
            self.close()
        except sqlite3.Error:
            pass  # interpreter/thread teardown must not raise an unraisable error


def get_connection() -> sqlite3.Connection:
    from licensing.gate import current_gate

    gate = current_gate()
    if gate is not None:
        gate.acquire()
    try:
        conn = _open_connection()
        conn._license_gate = gate
        return conn
    except BaseException:
        if gate is not None:
            gate.release()
        raise


_WAL_CONFIGURED_PATHS: set[str] = set()
_SEED_INIT_LOCK = threading.Lock()


def _bundled_seed_db_path() -> str | None:
    """Return the bundled seed database path inside a frozen EXE, if present."""
    if not getattr(sys, "frozen", False):
        return None
    candidates: list[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "seed", APP_DB_FILE_NAME))
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidates.append(os.path.join(exe_dir, "_internal", "seed", APP_DB_FILE_NAME))
    candidates.append(os.path.join(exe_dir, "seed", APP_DB_FILE_NAME))
    for cand in candidates:
        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
            return cand
    return None


def _ensure_frozen_seed_database(target_path: str) -> None:
    """Copy the bundled seed database to ``target_path`` on first frozen launch.

    Existing non-empty user databases are never overwritten.
    """
    if not getattr(sys, "frozen", False):
        return
    if os.environ.get("PHARMACY_DB") or os.environ.get("PHARMACY_DB_PATH"):
        return
    if (
        os.environ.get("PHARMACY_TEST_RELEASE") == "1"
        or os.environ.get("PHARMACY_REQUIRE_EXISTING_DB") == "1"
        or os.environ.get("PHARMACY_MODE", "").upper() == "PRODUCTION"
    ):
        return
    with _SEED_INIT_LOCK:
        if os.path.isfile(target_path) and os.path.getsize(target_path) > 0:
            return
        seed_path = _bundled_seed_db_path()
        if not seed_path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
        for sidecar in (f"{target_path}-wal", f"{target_path}-shm"):
            if os.path.exists(sidecar):
                try:
                    os.remove(sidecar)
                except OSError:
                    pass
        tmp_path = f"{target_path}.seed.tmp"
        try:
            shutil.copyfile(seed_path, tmp_path)
            os.replace(tmp_path, target_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


def _open_connection() -> sqlite3.Connection:
    db_path = get_db_path()
    if os.environ.get("PHARMACY_MODE", "").upper() == "PRODUCTION":
        if not os.path.isfile(db_path):
            raise RuntimeError(
                f"Production database not found: {db_path}. "
                "Refusing to create an empty production database."
            )
        if os.path.getsize(db_path) == 0:
            raise RuntimeError(
                f"Production database is empty: {db_path}. "
                "Refusing to initialize an empty production database."
            )
    # A test release seeds its database from the bundled snapshot on first
    # launch.  It must never silently create an empty database if that file
    # later disappears (which would look like all business data vanished).
    if (
        os.environ.get("PHARMACY_REQUIRE_EXISTING_DB") == "1"
        and not os.path.isfile(db_path)
    ):
        raise RuntimeError(
            f"[TEST RELEASE] Refusing to create a new empty database at {db_path}. "
            "The isolated test database is missing; restore it instead."
        )
    abs_path = os.path.abspath(db_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    _ensure_frozen_seed_database(abs_path)
    existed_before = os.path.isfile(abs_path) and os.path.getsize(abs_path) > 0
    norm_key = os.path.normcase(abs_path)
    conn = sqlite3.connect(db_path, factory=_LicensedConnection)
    try:
        if not existed_before or norm_key not in _WAL_CONFIGURED_PATHS:
            conn.execute("PRAGMA journal_mode=WAL")
            _WAL_CONFIGURED_PATHS.add(norm_key)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16000")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        return conn
    except BaseException:
        conn.close()
        raise


def _seed_legacy_shop_settings_if_existing(conn: sqlite3.Connection) -> None:
    """Seed legacy shop identity only when upgrading an existing DB that has sales.

    Fresh databases (no sales rows and no saved shop_name) are left unseeded so
    new medical stores start blank and are prompted to fill their own details.
    """
    try:
        existing_name = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'shop_name' LIMIT 1"
        ).fetchone()
        if existing_name is not None:
            return
        has_sales = conn.execute("SELECT 1 FROM sales_invoices LIMIT 1").fetchone()
        if has_sales is None:
            return
        conn.executemany(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
            (
                ("shop_name", "SHREE SAMARTH MEDICAL AND GEN STORE"),
                ("shop_address", "GHORPADE HOSPITAL, RAHURI"),
                ("shop_jurisdiction", "AHMEDNAGAR"),
                ("shop_licence", "20-MH-AHM-61069,21-MH-AHM-61070,20C-MH-AHM-61071"),
                ("shop_state", "MAHARASHTRA"),
                ("shop_state_code", "27"),
                ("gst_on_free_qty", "0"),
            ),
        )
    except sqlite3.Error:
        pass


def _ensure_columns(
    cur: sqlite3.Cursor,
    table: str,
    columns: tuple[tuple[str, str], ...],
) -> None:
    """Add any missing columns to *table* via PRAGMA table_info + ALTER TABLE."""
    existing = {
        row[1] for row in cur.execute(f'PRAGMA table_info("{table}")').fetchall()
    }
    for col_name, col_def in columns:
        if col_name not in existing:
            cur.execute(f'ALTER TABLE "{table}" ADD COLUMN {col_name} {col_def}')


def backfill_sales_item_cost_snapshots(conn: sqlite3.Connection) -> int:
    """Backfill NULL cost_net_rate/cost_purchase_rate on sales_invoice_items.

    Copies current ``stock_batches.net_rate`` and ``stock_batches.purchase_rate``
    by ``stock_batch_id`` only where the snapshot column is still NULL.
    Returns the number of rows updated and logs the count.
    """
    import logging

    cur = conn.execute(
        """
        UPDATE sales_invoice_items
        SET
            cost_net_rate = COALESCE(
                cost_net_rate,
                (SELECT sb.net_rate FROM stock_batches sb
                 WHERE sb.id = sales_invoice_items.stock_batch_id)
            ),
            cost_purchase_rate = COALESCE(
                cost_purchase_rate,
                (SELECT sb.purchase_rate FROM stock_batches sb
                 WHERE sb.id = sales_invoice_items.stock_batch_id)
            )
        WHERE (cost_net_rate IS NULL OR cost_purchase_rate IS NULL)
          AND EXISTS (
              SELECT 1 FROM stock_batches sb
              WHERE sb.id = sales_invoice_items.stock_batch_id
                AND (
                    (sales_invoice_items.cost_net_rate IS NULL AND sb.net_rate IS NOT NULL)
                    OR (sales_invoice_items.cost_purchase_rate IS NULL AND sb.purchase_rate IS NOT NULL)
                )
          )
        """
    )
    updated = int(cur.rowcount or 0)
    if updated > 0:
        logging.getLogger(__name__).info(
            "Backfilled cost snapshot (cost_net_rate/cost_purchase_rate) on %d sales_invoice_items row(s).",
            updated,
        )
    return updated


def init_database():
    conn = get_connection()
    conn._suppress_sync_notify = True
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS companies (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                company_name TEXT    NOT NULL UNIQUE,
                short_name   TEXT    NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS units (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                unit_name TEXT    NOT NULL UNIQUE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS drugs (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                drug_name TEXT    NOT NULL UNIQUE
            )
            """
        )
        # Category is normal item master data.  It deliberately has no
        # accounting or stock-side relationship of its own.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS categories (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                category_name TEXT    NOT NULL,
                description   TEXT,
                is_active     INTEGER NOT NULL DEFAULT 1,
                created_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # SQLite's ordinary UNIQUE constraint is case-sensitive and retains
        # surrounding whitespace.  This index protects normalized names too.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_normalized_name "
            "ON categories(lower(trim(category_name)))"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key         TEXT PRIMARY KEY,
                value       TEXT DEFAULT '',
                updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gst_mode_logs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_name   TEXT    NOT NULL DEFAULT '',
                switched_at TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
                old_mode    TEXT    NOT NULL,
                new_mode    TEXT    NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_gst_mode_logs_no_update
            BEFORE UPDATE ON gst_mode_logs
            BEGIN
                SELECT RAISE(ABORT, 'gst_mode_logs is immutable and append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_gst_mode_logs_no_delete
            BEFORE DELETE ON gst_mode_logs
            BEGIN
                SELECT RAISE(ABORT, 'gst_mode_logs is immutable and append-only');
            END
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gst_filed_periods (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                period_ym     TEXT    NOT NULL UNIQUE,
                status        TEXT    NOT NULL DEFAULT 'UNFILED'
                              CHECK(status IN ('FILED', 'UNFILED')),
                filed_by      TEXT    NOT NULL DEFAULT '',
                filed_at      TEXT    NOT NULL DEFAULT '',
                unfiled_by    TEXT    NOT NULL DEFAULT '',
                unfiled_at    TEXT    NOT NULL DEFAULT '',
                unfile_reason TEXT    NOT NULL DEFAULT '',
                notes         TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gst_filed_periods_status "
            "ON gst_filed_periods(status)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS suppliers (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_name    TEXT    NOT NULL UNIQUE,
                sales_tax_no     TEXT    DEFAULT '',
                vat_or_tin       TEXT    DEFAULT '',
                gstin            TEXT    DEFAULT '',
                city             TEXT    DEFAULT '',
                contact_person   TEXT    DEFAULT '',
                contact_no       TEXT    DEFAULT '',
                address          TEXT    DEFAULT '',
                state            TEXT    DEFAULT '',
                discount         REAL    DEFAULT 0.0,
                credit_limit     REAL    DEFAULT 0.0,
                credit_period    INTEGER DEFAULT 0,
                vat_tin          TEXT    DEFAULT '',
                opening_balance  REAL    DEFAULT 0.0,
                is_active        INTEGER DEFAULT 1,
                merged_into_id   INTEGER DEFAULT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS customers (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name    TEXT    NOT NULL UNIQUE,
                gstin            TEXT    DEFAULT '',
                city             TEXT    DEFAULT '',
                contact_person   TEXT    DEFAULT '',
                contact_no       TEXT    DEFAULT '',
                address          TEXT    DEFAULT '',
                state            TEXT    DEFAULT '',
                discount         REAL    DEFAULT 0.0,
                credit_limit     REAL    DEFAULT 0.0,
                credit_period    INTEGER DEFAULT 0,
                opening_balance  REAL    DEFAULT 0.0,
                is_active        INTEGER DEFAULT 1,
                merged_into_id   INTEGER DEFAULT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS doctors (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                doctor_name  TEXT    NOT NULL,
                city         TEXT    DEFAULT '',
                specialty    TEXT    DEFAULT '',
                phone_no     TEXT    DEFAULT ''
            )
            """
        )
        # Item identity is the composite (item_name, unit_id), matching the old
        # Pharma-WINNER key UNIQUE(UnitID, ItemName): the same name under a
        # different unit is legitimate data (POWERGESIC as TABLET and as GEL),
        # so a plain UNIQUE(item_name) would wrongly reject it.  Databases
        # created before this change are rebuilt by
        # _migrate_items_name_unit_unique().
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                item_name           TEXT    NOT NULL,
                unit_id             INTEGER REFERENCES units(id) ON DELETE SET NULL,
                company_id          INTEGER REFERENCES companies(id) ON DELETE SET NULL,
                category_id         INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                pack_size           TEXT    DEFAULT '',
                tax_structure       TEXT    DEFAULT '',
                hsn_code            TEXT    DEFAULT '',
                legacy_tax_id       INTEGER DEFAULT NULL,
                discount            REAL    DEFAULT 0.0,
                mrp                 REAL    DEFAULT 0.0,
                rate                REAL    DEFAULT 0.0,
                reorder_stock_level INTEGER DEFAULT 0,
                scheduled           TEXT    DEFAULT '',
                location            TEXT    DEFAULT '',
                pathy               TEXT    DEFAULT '',
                dpco                TEXT    DEFAULT '',
                UNIQUE(item_name, unit_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS item_ingredients (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                drug_id INTEGER NOT NULL REFERENCES drugs(id) ON DELETE CASCADE,
                power   TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS purchase_invoices (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                voucher_no          TEXT    NOT NULL UNIQUE,
                voucher_date        TEXT    NOT NULL,
                voucher_time        TEXT    DEFAULT '',
                purchase_type       TEXT    DEFAULT 'Credit',
                supplier_id         INTEGER REFERENCES suppliers(id) ON DELETE SET NULL,
                invoice_no          TEXT    DEFAULT '',
                invoice_date        TEXT    DEFAULT '',
                invoice_net_amount  REAL    DEFAULT 0.0,
                bill_discount       REAL    DEFAULT 0.0,
                due_date            TEXT    DEFAULT '',
                total_amount        REAL    DEFAULT 0.0,
                taxable_amount      REAL    DEFAULT NULL,
                cgst_amount         REAL    DEFAULT NULL,
                sgst_amount         REAL    DEFAULT NULL,
                igst_amount         REAL    DEFAULT NULL,
                gst_amount          REAL    DEFAULT 0.0,
                debit_note_amount   REAL    DEFAULT 0.0,
                other_amount        REAL    DEFAULT 0.0,
                paid_amount         REAL    DEFAULT 0.0,
                round_off           REAL    DEFAULT 0.0,
                net_amount          REAL    DEFAULT 0.0,
                is_composition      INTEGER NOT NULL DEFAULT 0,
                version             INTEGER NOT NULL DEFAULT 1,
                remarks             TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS purchase_invoice_items (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_invoice_id INTEGER NOT NULL REFERENCES purchase_invoices(id) ON DELETE CASCADE,
                item_id             INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                pack_size           TEXT    DEFAULT '',
                pay_qty             REAL    DEFAULT 0.0,
                free_qty            REAL    DEFAULT 0.0,
                batch_no            TEXT    DEFAULT '',
                expiry              TEXT    DEFAULT '',
                rate                REAL    DEFAULT 0.0,
                mrp                 REAL    DEFAULT 0.0,
                discount            REAL    DEFAULT 0.0,
                header_discount_share REAL  DEFAULT 0.0,
                gst_percent         REAL    DEFAULT 0.0,
                hsn_code            TEXT    DEFAULT '',
                taxable_amount      REAL    DEFAULT NULL,
                cgst_amount         REAL    DEFAULT NULL,
                sgst_amount         REAL    DEFAULT NULL,
                igst_amount         REAL    DEFAULT NULL,
                gst_amount          REAL    DEFAULT 0.0,
                amount              REAL    DEFAULT 0.0,
                purchase_rate       REAL    DEFAULT 0.0,
                net_rate            REAL    DEFAULT 0.0,
                pp                  REAL    DEFAULT 0.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_batches (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id         INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                batch_no        TEXT    NOT NULL,
                expiry          TEXT    DEFAULT '',
                pack_size       TEXT    DEFAULT '',
                mrp             REAL    DEFAULT 0.0,
                purchase_rate   REAL    DEFAULT 0.0,
                net_rate        REAL    DEFAULT 0.0,
                stock_qty       REAL    DEFAULT 0.0,
                is_recalled       INTEGER DEFAULT 0,
                recalled_at       TEXT    DEFAULT '',
                recalled_reason   TEXT    DEFAULT '',
                recalled_by       TEXT    DEFAULT '',
                is_quarantined    INTEGER DEFAULT 0,
                quarantine_qty    REAL    DEFAULT 0.0,
                quarantine_reason TEXT    DEFAULT '',
                UNIQUE(item_id, batch_no)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sales_invoices (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                -- A counter sale created without a patient name has a
                -- genuinely blank business bill number.  Empty strings are
                -- allowed to repeat; the partial unique index created by
                -- _migrate_sales_invoices_blank_bill_no() keeps every
                -- non-empty bill number unique.
                bill_no         TEXT    NOT NULL DEFAULT '',
                sale_date       TEXT    NOT NULL,
                sale_time       TEXT    DEFAULT '',
                sale_type       TEXT    DEFAULT 'Cash',
                customer_id     INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                patient_name    TEXT    DEFAULT '',
                doctor_id       INTEGER REFERENCES doctors(id) ON DELETE SET NULL,
                discount        REAL    DEFAULT 0.0,
                paid_amount     REAL    DEFAULT 0.0,
                total_amount    REAL    DEFAULT 0.0,
                round_off       REAL    DEFAULT 0.0,
                cn_amount       REAL    DEFAULT 0.0,
                dr_amount       REAL    DEFAULT 0.0,
                taxable_amount  REAL    DEFAULT NULL,
                cgst_amount     REAL    DEFAULT NULL,
                sgst_amount     REAL    DEFAULT NULL,
                igst_amount     REAL    DEFAULT NULL,
                total_gst_amount REAL   DEFAULT NULL,
                cash_amount     REAL    DEFAULT NULL,
                upi_amount      REAL    DEFAULT NULL,
                card_amount     REAL    DEFAULT NULL,
                credit_amount   REAL    DEFAULT NULL,
                net_amount      REAL    DEFAULT 0.0,
                is_composition  INTEGER NOT NULL DEFAULT 0,
                version         INTEGER NOT NULL DEFAULT 1,
                print_count     INTEGER DEFAULT 0,
                last_printed_at TEXT    DEFAULT '',
                remarks         TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sales_invoice_items (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                sales_invoice_id    INTEGER NOT NULL REFERENCES sales_invoices(id) ON DELETE CASCADE,
                item_id             INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                stock_batch_id      INTEGER NOT NULL REFERENCES stock_batches(id) ON DELETE CASCADE,
                pack_size           TEXT    DEFAULT '',
                location            TEXT    DEFAULT '',
                batch_no            TEXT    NOT NULL,
                expiry              TEXT    DEFAULT '',
                mrp                 REAL    DEFAULT 0.0,
                sale_qty            REAL    DEFAULT 0.0,
                discount_amount     REAL    DEFAULT 0.0,
                hsn_code            TEXT    DEFAULT '',
                header_discount_share REAL  DEFAULT 0.0,
                gst_percent         REAL    DEFAULT NULL,
                taxable_amount      REAL    DEFAULT NULL,
                cgst_amount         REAL    DEFAULT NULL,
                sgst_amount         REAL    DEFAULT NULL,
                igst_amount         REAL    DEFAULT NULL,
                cost_net_rate       REAL    DEFAULT NULL,
                cost_purchase_rate  REAL    DEFAULT NULL,
                amount              REAL    DEFAULT 0.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_notes (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                voucher_no      TEXT    NOT NULL UNIQUE,
                voucher_date    TEXT    NOT NULL,
                voucher_time    TEXT    DEFAULT '',
                cn_date         TEXT    DEFAULT '',
                cn_type         TEXT    DEFAULT 'Customer',
                customer_id     INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                total_amount    REAL    DEFAULT 0.0,
                taxable_amount  REAL    DEFAULT NULL,
                cgst_amount     REAL    DEFAULT NULL,
                sgst_amount     REAL    DEFAULT NULL,
                igst_amount     REAL    DEFAULT NULL,
                total_gst_amount REAL   DEFAULT NULL,
                ledger_amount   REAL    DEFAULT 0.0,
                discount_pct    REAL    DEFAULT 0.0,
                less_amount     REAL    DEFAULT 0.0,
                settled_amount  REAL    DEFAULT 0.0,
                settlement_status TEXT  DEFAULT 'UNSETTLED',
                remarks         TEXT    DEFAULT '',
                added_to_ledger TEXT    DEFAULT 'N',
                original_bill_id INTEGER DEFAULT NULL,
                original_bill_no TEXT   DEFAULT '',
                no_bill_reason  TEXT    DEFAULT '',
                is_no_bill_return INTEGER DEFAULT 0,
                exchange_sale_id INTEGER DEFAULT NULL,
                exchange_sale_amount REAL DEFAULT 0.0,
                exchange_diff_amount REAL DEFAULT 0.0,
                exchange_diff_mode TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_note_items (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                credit_note_id  INTEGER NOT NULL REFERENCES credit_notes(id) ON DELETE CASCADE,
                item_id         INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                stock_batch_id  INTEGER NOT NULL REFERENCES stock_batches(id) ON DELETE CASCADE,
                batch_no        TEXT    NOT NULL,
                expiry          TEXT    DEFAULT '',
                pack_size       TEXT    DEFAULT '',
                rate            REAL    DEFAULT 0.0,
                mrp             REAL    DEFAULT 0.0,
                return_qty      REAL    DEFAULT 0.0,
                less_amount     REAL    DEFAULT 0.0,
                gst_percent     REAL    DEFAULT NULL,
                taxable_amount  REAL    DEFAULT NULL,
                cgst_amount     REAL    DEFAULT NULL,
                sgst_amount     REAL    DEFAULT NULL,
                igst_amount     REAL    DEFAULT NULL,
                amount          REAL    DEFAULT 0.0,
                return_reason   TEXT    DEFAULT '',
                price_factor    REAL    DEFAULT 1.0,
                price_factor_mode TEXT  DEFAULT 'MRP',
                is_pack_qty     INTEGER DEFAULT 0,
                is_quarantined  INTEGER DEFAULT 0,
                refund_basis    TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS debit_notes (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                voucher_no      TEXT    NOT NULL UNIQUE,
                voucher_date    TEXT    NOT NULL,
                voucher_time    TEXT    DEFAULT '',
                dn_date         TEXT    DEFAULT '',
                dn_type         TEXT    DEFAULT 'Supplier',
                supplier_id     INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
                total_amount    REAL    DEFAULT 0.0,
                taxable_amount  REAL    DEFAULT NULL,
                cgst_amount     REAL    DEFAULT NULL,
                sgst_amount     REAL    DEFAULT NULL,
                igst_amount     REAL    DEFAULT NULL,
                total_gst_amount REAL   DEFAULT NULL,
                ledger_amount   REAL    DEFAULT 0.0,
                discount_pct    REAL    DEFAULT 0.0,
                less_amount     REAL    DEFAULT 0.0,
                settled_amount  REAL    DEFAULT 0.0,
                settlement_status TEXT  DEFAULT 'UNSETTLED',
                remarks         TEXT    DEFAULT '',
                added_to_ledger TEXT    DEFAULT 'N',
                original_bill_id INTEGER DEFAULT NULL,
                original_bill_no TEXT   DEFAULT '',
                no_bill_reason  TEXT    DEFAULT '',
                is_no_bill_return INTEGER DEFAULT 0,
                exchange_sale_id INTEGER DEFAULT NULL,
                exchange_sale_amount REAL DEFAULT 0.0,
                exchange_diff_amount REAL DEFAULT 0.0,
                exchange_diff_mode TEXT DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS debit_note_items (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                debit_note_id   INTEGER NOT NULL REFERENCES debit_notes(id) ON DELETE CASCADE,
                item_id         INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                stock_batch_id  INTEGER NOT NULL REFERENCES stock_batches(id) ON DELETE CASCADE,
                batch_no        TEXT    NOT NULL,
                expiry          TEXT    DEFAULT '',
                pack_size       TEXT    DEFAULT '',
                rate            REAL    DEFAULT 0.0,
                mrp             REAL    DEFAULT 0.0,
                return_qty      REAL    DEFAULT 0.0,
                free_qty        REAL    DEFAULT 0.0,
                less_amount     REAL    DEFAULT 0.0,
                gst_percent     REAL    DEFAULT NULL,
                taxable_amount  REAL    DEFAULT NULL,
                cgst_amount     REAL    DEFAULT NULL,
                sgst_amount     REAL    DEFAULT NULL,
                igst_amount     REAL    DEFAULT NULL,
                amount          REAL    DEFAULT 0.0,
                return_reason   TEXT    DEFAULT '',
                price_factor    REAL    DEFAULT 1.0,
                price_factor_mode TEXT  DEFAULT 'MRP',
                is_pack_qty     INTEGER DEFAULT 0,
                is_quarantined  INTEGER DEFAULT 0,
                refund_basis    TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS supplier_payments (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                voucher_no      TEXT    NOT NULL UNIQUE,
                payment_date    TEXT    NOT NULL,
                payment_time    TEXT    DEFAULT '',
                supplier_id     INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
                payment_mode    TEXT    DEFAULT 'Cash',
                amount          REAL    DEFAULT 0.0,
                reference_no    TEXT    DEFAULT '',
                remarks         TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS customer_receipts (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                voucher_no      TEXT    NOT NULL UNIQUE,
                receipt_date    TEXT    NOT NULL,
                receipt_time    TEXT    DEFAULT '',
                customer_id     INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                receipt_mode    TEXT    DEFAULT 'Cash',
                amount          REAL    DEFAULT 0.0,
                reference_no    TEXT    DEFAULT '',
                remarks         TEXT    DEFAULT '',
                advance_amount  REAL    DEFAULT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS customer_advance_applications (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_receipt_id INTEGER NOT NULL REFERENCES customer_receipts(id) ON DELETE RESTRICT,
                customer_id         INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                sales_invoice_id    INTEGER NOT NULL REFERENCES sales_invoices(id) ON DELETE CASCADE,
                applied_amount      REAL    NOT NULL DEFAULT 0.0,
                applied_date        TEXT    NOT NULL,
                applied_time        TEXT    DEFAULT '',
                remarks             TEXT    DEFAULT '',
                created_at          TEXT    DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_caa_receipt "
            "ON customer_advance_applications(customer_receipt_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_caa_customer "
            "ON customer_advance_applications(customer_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_caa_invoice "
            "ON customer_advance_applications(sales_invoice_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS supplier_payment_allocations (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_payment_id INTEGER NOT NULL REFERENCES supplier_payments(id) ON DELETE CASCADE,
                purchase_invoice_id INTEGER NOT NULL REFERENCES purchase_invoices(id) ON DELETE CASCADE,
                allocated_amount    REAL    NOT NULL DEFAULT 0.0,
                discount_amount     REAL    DEFAULT 0.0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_spa_payment "
            "ON supplier_payment_allocations(supplier_payment_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_spa_invoice "
            "ON supplier_payment_allocations(purchase_invoice_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS customer_receipt_allocations (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_receipt_id INTEGER NOT NULL REFERENCES customer_receipts(id) ON DELETE CASCADE,
                sales_invoice_id    INTEGER NOT NULL REFERENCES sales_invoices(id) ON DELETE CASCADE,
                allocated_amount    REAL    NOT NULL DEFAULT 0.0,
                discount_amount     REAL    DEFAULT 0.0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cra_receipt "
            "ON customer_receipt_allocations(customer_receipt_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cra_invoice "
            "ON customer_receipt_allocations(sales_invoice_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS account_ledgers (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_name             TEXT    NOT NULL UNIQUE,
                account_group           TEXT    DEFAULT '',
                opening_balance         REAL    DEFAULT 0.0,
                opening_balance_type    TEXT    DEFAULT 'Debit',
                discount                REAL    DEFAULT 0.0,
                credit_limit            REAL    DEFAULT 0.0,
                credit_period           INTEGER DEFAULT 0,
                address                 TEXT    DEFAULT '',
                city                    TEXT    DEFAULT '',
                state                   TEXT    DEFAULT '',
                contact_person          TEXT    DEFAULT '',
                contact_no              TEXT    DEFAULT '',
                tax_no                  TEXT    DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_transactions (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id           INTEGER NOT NULL REFERENCES account_ledgers(id) ON DELETE CASCADE,
                transaction_date    TEXT    NOT NULL,
                transaction_time    TEXT    DEFAULT '',
                voucher_type        TEXT    NOT NULL,
                voucher_no          TEXT    NOT NULL,
                reference_type      TEXT    DEFAULT '',
                reference_id        INTEGER,
                description         TEXT    DEFAULT '',
                debit               REAL    DEFAULT 0.0,
                credit              REAL    DEFAULT 0.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS journal_entries (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                voucher_no      TEXT    NOT NULL UNIQUE,
                entry_date      TEXT    NOT NULL,
                entry_time      TEXT    DEFAULT '',
                narration       TEXT    DEFAULT '',
                is_closing      INTEGER NOT NULL DEFAULT 0,
                closing_fy_id   INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS journal_entry_items (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                journal_entry_id    INTEGER NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
                ledger_id           INTEGER NOT NULL REFERENCES account_ledgers(id),
                description         TEXT    DEFAULT '',
                debit               REAL    DEFAULT 0.0,
                credit              REAL    DEFAULT 0.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS financial_years (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_financial_year_active "
            "ON financial_years(is_active) WHERE is_active = 1"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS legacy_id_map (
                entity TEXT NOT NULL,
                legacy_id TEXT NOT NULL,
                new_id INTEGER NOT NULL,
                PRIMARY KEY (entity, legacy_id)
            )
            """
        )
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

        # ── Phase 1: Customer/Supplier → Account Ledger mapping ──
        # Safe migration: only adds columns if they don't already exist.
        cur = conn.cursor()

        # Phase 6B-7: category is an optional item relationship.  ALTER TABLE
        # only adds the nullable column; it never rebuilds items or touches
        # stock, invoices, ledgers, or existing item values.
        cur.execute("PRAGMA table_info(items)")
        item_cols = {row[1] for row in cur.fetchall()}
        if "category_id" not in item_cols:
            cur.execute(
                "ALTER TABLE items ADD COLUMN category_id "
                "INTEGER REFERENCES categories(id) ON DELETE SET NULL"
            )

        # Phase 1 provenance: items.legacy_tax_id records the old Pharma-WINNER
        # TaxID an imported value came from.  NULL means a genuine new-system
        # GST selection.  Nullable and never backfilled here — the import tool
        # writes it — so this only widens the table.
        if "legacy_tax_id" not in item_cols:
            cur.execute(
                "ALTER TABLE items ADD COLUMN legacy_tax_id INTEGER DEFAULT NULL"
            )

        # customers.ledger_id
        cur.execute("PRAGMA table_info(customers)")
        cust_cols = {row[1] for row in cur.fetchall()}
        if "ledger_id" not in cust_cols:
            cur.execute(
                "ALTER TABLE customers ADD COLUMN ledger_id "
                "INTEGER REFERENCES account_ledgers(id) ON DELETE SET NULL"
            )

        # suppliers.ledger_id
        cur.execute("PRAGMA table_info(suppliers)")
        sup_cols = {row[1] for row in cur.fetchall()}
        if "ledger_id" not in sup_cols:
            cur.execute(
                "ALTER TABLE suppliers ADD COLUMN ledger_id "
                "INTEGER REFERENCES account_ledgers(id) ON DELETE SET NULL"
            )

        # ── Phase 2B: Account Ledger system roles ──
        # Safe migration: adds a nullable system_role column (if missing) and a
        # partial unique index so each system role (e.g. 'CASH') can be assigned
        # to at most one ledger. Existing ledgers and transactions are untouched;
        # NULL system_role values are not constrained by the partial index.
        cur.execute("PRAGMA table_info(account_ledgers)")
        al_cols = {row[1] for row in cur.fetchall()}
        if "system_role" not in al_cols:
            cur.execute(
                "ALTER TABLE account_ledgers ADD COLUMN system_role TEXT"
            )

        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_account_ledgers_system_role "
            "ON account_ledgers(system_role) WHERE system_role IS NOT NULL"
        )

        # ── Phase 4A: Account Groups structured classification ──
        # account_groups table: hierarchical groups for financial-statement
        # classification.  Idempotent — CREATE IF NOT EXISTS.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS account_groups (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                group_name          TEXT    NOT NULL UNIQUE,
                parent_group_id     INTEGER NULL
                                    REFERENCES account_groups(id) ON DELETE SET NULL,
                statement_type      TEXT    DEFAULT '',
                normal_balance      TEXT    DEFAULT '',
                is_system           BOOLEAN DEFAULT 0
            )
            """
        )

        # account_ledgers.account_group_id  (nullable FK → account_groups)
        cur.execute("PRAGMA table_info(account_ledgers)")
        al_cols = {row[1] for row in cur.fetchall()}
        if "account_group_id" not in al_cols:
            cur.execute(
                "ALTER TABLE account_ledgers ADD COLUMN account_group_id "
                "INTEGER NULL REFERENCES account_groups(id) ON DELETE SET NULL"
            )

        # ── Debit Note & Credit Note migrations ──
        cur.execute("PRAGMA table_info(debit_note_items)")
        dni_cols = {row[1] for row in cur.fetchall()}
        if "free_qty" not in dni_cols:
            cur.execute("ALTER TABLE debit_note_items ADD COLUMN free_qty REAL DEFAULT 0.0")
        if "is_pack_qty" not in dni_cols:
            cur.execute("ALTER TABLE debit_note_items ADD COLUMN is_pack_qty INTEGER DEFAULT 0")

        cur.execute("PRAGMA table_info(debit_notes)")
        dn_cols = {row[1] for row in cur.fetchall()}
        if "discount_pct" not in dn_cols:
            cur.execute("ALTER TABLE debit_notes ADD COLUMN discount_pct REAL DEFAULT 0.0")
        if "less_amount" not in dn_cols:
            cur.execute("ALTER TABLE debit_notes ADD COLUMN less_amount REAL DEFAULT 0.0")
        if "added_to_ledger" not in dn_cols:
            cur.execute("ALTER TABLE debit_notes ADD COLUMN added_to_ledger TEXT DEFAULT 'N'")
            cur.execute(
                """
                UPDATE debit_notes SET added_to_ledger = 'Y'
                WHERE id IN (
                    SELECT DISTINCT reference_id FROM ledger_transactions
                    WHERE reference_type = 'DEBIT_NOTE'
                )
                """
            )

        cur.execute("PRAGMA table_info(credit_notes)")
        cn_cols = {row[1] for row in cur.fetchall()}
        if "discount_pct" not in cn_cols:
            cur.execute("ALTER TABLE credit_notes ADD COLUMN discount_pct REAL DEFAULT 0.0")
        if "less_amount" not in cn_cols:
            cur.execute("ALTER TABLE credit_notes ADD COLUMN less_amount REAL DEFAULT 0.0")
        if "added_to_ledger" not in cn_cols:
            cur.execute("ALTER TABLE credit_notes ADD COLUMN added_to_ledger TEXT DEFAULT 'N'")
            cur.execute(
                """
                UPDATE credit_notes SET added_to_ledger = 'Y'
                WHERE id IN (
                    SELECT DISTINCT reference_id FROM ledger_transactions
                    WHERE reference_type = 'CREDIT_NOTE'
                )
                """
            )

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sales_invoices_patient "
            "ON sales_invoices(patient_name COLLATE NOCASE)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_customers_name_nocase "
            "ON customers(customer_name COLLATE NOCASE)"
        )

        # ── Item Opening Balances & Baseline Stock Reconciliation ──
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS item_opening_balances (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id        INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                opening_date   TEXT    NOT NULL DEFAULT '2015-04-01',
                opening_stock  REAL    NOT NULL DEFAULT 0.0,
                source         TEXT    DEFAULT 'legacy_baseline',
                notes          TEXT    DEFAULT '',
                created_at     TEXT    DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(item_id, opening_date)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_item_opening_balances_item_id "
            "ON item_opening_balances(item_id)"
        )

        cur.execute("PRAGMA table_info(items)")
        item_cols = {row[1] for row in cur.fetchall()}
        if "opening_stock" not in item_cols:
            cur.execute("ALTER TABLE items ADD COLUMN opening_stock REAL DEFAULT 0.0")

        # Auto-populate baseline opening stock if table is empty but items and transactions exist
        cur.execute("SELECT 1 FROM item_opening_balances LIMIT 1")
        if cur.fetchone() is None:
            cur.execute("SELECT 1 FROM items LIMIT 1")
            if cur.fetchone() is not None:
                from database.ledger_report_dao import LedgerReportDAO
                LedgerReportDAO.reconcile_item_baseline_stock(conn=conn, overwrite=False)

        # ── Stock Adjustments Audit & Tracking ──
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_adjustments (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                adjustment_date     TEXT    NOT NULL,
                adjustment_time     TEXT    DEFAULT '',
                item_id             INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                stock_batch_id      INTEGER NOT NULL REFERENCES stock_batches(id) ON DELETE CASCADE,
                batch_no            TEXT    NOT NULL,
                expiry              TEXT    DEFAULT '',
                pack_size           TEXT    DEFAULT '',
                previous_qty        REAL    NOT NULL DEFAULT 0.0,
                adjusted_qty        REAL    NOT NULL,
                resulting_qty       REAL    NOT NULL DEFAULT 0.0,
                mrp                 REAL    DEFAULT 0.0,
                rate                REAL    DEFAULT 0.0,
                tax_percent         REAL    DEFAULT 0.0,
                net_rate            REAL    DEFAULT 0.0,
                reason              TEXT    DEFAULT '',
                user_name           TEXT    DEFAULT '',
                created_at          TEXT    DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_adjustments_item "
            "ON stock_adjustments(item_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_adjustments_batch "
            "ON stock_adjustments(stock_batch_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_adjustments_date "
            "ON stock_adjustments(adjustment_date)"
        )

        # ── Credit Note Settlements & Sales Invoice Extensions ──
        cur.execute("PRAGMA table_info(credit_notes)")
        cn_cols = {row[1] for row in cur.fetchall()}
        if "settled_amount" not in cn_cols:
            cur.execute("ALTER TABLE credit_notes ADD COLUMN settled_amount REAL DEFAULT 0.0")
        if "settlement_status" not in cn_cols:
            cur.execute("ALTER TABLE credit_notes ADD COLUMN settlement_status TEXT DEFAULT 'UNSETTLED'")

        cur.execute("PRAGMA table_info(sales_invoices)")
        si_cols = {row[1] for row in cur.fetchall()}
        if "cn_amount" not in si_cols:
            cur.execute("ALTER TABLE sales_invoices ADD COLUMN cn_amount REAL DEFAULT 0.0")
        if "dr_amount" not in si_cols:
            cur.execute("ALTER TABLE sales_invoices ADD COLUMN dr_amount REAL DEFAULT 0.0")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_note_settlements (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                credit_note_id      INTEGER NOT NULL REFERENCES credit_notes(id) ON DELETE CASCADE,
                sales_invoice_id    INTEGER NOT NULL REFERENCES sales_invoices(id) ON DELETE CASCADE,
                settled_amount      REAL NOT NULL DEFAULT 0.0,
                discount_amount     REAL NOT NULL DEFAULT 0.0,
                settlement_date     TEXT NOT NULL,
                settlement_time     TEXT DEFAULT '',
                created_at          TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cn_settlements_cn "
            "ON credit_note_settlements(credit_note_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cn_settlements_si "
            "ON credit_note_settlements(sales_invoice_id)"
        )

        # ── Debit Note Settlements & Purchase Invoice Extensions ──
        cur.execute("PRAGMA table_info(debit_notes)")
        dn_cols = {row[1] for row in cur.fetchall()}
        if "settled_amount" not in dn_cols:
            cur.execute("ALTER TABLE debit_notes ADD COLUMN settled_amount REAL DEFAULT 0.0")
        if "settlement_status" not in dn_cols:
            cur.execute("ALTER TABLE debit_notes ADD COLUMN settlement_status TEXT DEFAULT 'UNSETTLED'")

        cur.execute("PRAGMA table_info(purchase_invoices)")
        pi_cols = {row[1] for row in cur.fetchall()}
        if "debit_note_amount" not in pi_cols:
            cur.execute("ALTER TABLE purchase_invoices ADD COLUMN debit_note_amount REAL DEFAULT 0.0")
        if "other_amount" not in pi_cols:
            cur.execute("ALTER TABLE purchase_invoices ADD COLUMN other_amount REAL DEFAULT 0.0")
        if "paid_amount" not in pi_cols:
            cur.execute("ALTER TABLE purchase_invoices ADD COLUMN paid_amount REAL DEFAULT 0.0")
        if "round_off" not in pi_cols:
            cur.execute("ALTER TABLE purchase_invoices ADD COLUMN round_off REAL DEFAULT 0.0")
        if "remarks" not in pi_cols:
            cur.execute("ALTER TABLE purchase_invoices ADD COLUMN remarks TEXT DEFAULT ''")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS debit_note_settlements (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                debit_note_id       INTEGER NOT NULL REFERENCES debit_notes(id) ON DELETE CASCADE,
                purchase_invoice_id INTEGER NOT NULL REFERENCES purchase_invoices(id) ON DELETE CASCADE,
                settled_amount      REAL NOT NULL DEFAULT 0.0,
                discount_amount     REAL NOT NULL DEFAULT 0.0,
                settlement_date     TEXT NOT NULL,
                settlement_time     TEXT DEFAULT '',
                created_at          TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dn_settlements_dn "
            "ON debit_note_settlements(debit_note_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dn_settlements_pi "
            "ON debit_note_settlements(purchase_invoice_id)"
        )

        # ── Closing-journal metadata columns (idempotent) ──
        cur.execute("PRAGMA table_info(journal_entries)")
        je_cols = {row[1] for row in cur.fetchall()}
        if "is_closing" not in je_cols:
            cur.execute(
                "ALTER TABLE journal_entries ADD COLUMN is_closing INTEGER NOT NULL DEFAULT 0"
            )
        if "closing_fy_id" not in je_cols:
            cur.execute(
                "ALTER TABLE journal_entries ADD COLUMN closing_fy_id INTEGER"
            )

        # ── GST & Party GSTIN schema auto-upgrade (nullable REAL = GST not recorded) ──
        _gst_upgrade_specs: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
            ("items", (("hsn_code", "TEXT DEFAULT ''"),)),
            ("customers", (("gstin", "TEXT DEFAULT ''"),)),
            ("suppliers", (("gstin", "TEXT DEFAULT ''"),)),
            ("customers", (
                ("is_active", "INTEGER DEFAULT 1"),
                ("merged_into_id", "INTEGER DEFAULT NULL"),
            )),
            ("suppliers", (
                ("is_active", "INTEGER DEFAULT 1"),
                ("merged_into_id", "INTEGER DEFAULT NULL"),
            )),
            ("items", (
                ("is_active", "INTEGER DEFAULT 1"),
                ("merged_into_id", "INTEGER DEFAULT NULL"),
            )),
            ("sales_invoice_items", (
                ("hsn_code", "TEXT DEFAULT ''"),
                ("header_discount_share", "REAL DEFAULT 0.0"),
                ("gst_percent", "REAL DEFAULT NULL"),
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
                ("cost_net_rate", "REAL DEFAULT NULL"),
                ("cost_purchase_rate", "REAL DEFAULT NULL"),
            )),
            ("sales_invoices", (
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
                ("total_gst_amount", "REAL DEFAULT NULL"),
                ("cash_amount", "REAL DEFAULT NULL"),
                ("upi_amount", "REAL DEFAULT NULL"),
                ("card_amount", "REAL DEFAULT NULL"),
                ("credit_amount", "REAL DEFAULT NULL"),
                ("is_composition", "INTEGER NOT NULL DEFAULT 0"),
                ("version", "INTEGER NOT NULL DEFAULT 1"),
                ("print_count", "INTEGER DEFAULT 0"),
                ("last_printed_at", "TEXT DEFAULT ''"),
            )),
            ("purchase_invoice_items", (
                ("hsn_code", "TEXT DEFAULT ''"),
                ("header_discount_share", "REAL DEFAULT 0.0"),
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
            )),
            ("purchase_invoices", (
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
                ("is_composition", "INTEGER NOT NULL DEFAULT 0"),
                ("version", "INTEGER NOT NULL DEFAULT 1"),
            )),
            ("stock_batches", (
                ("is_quarantined", "INTEGER DEFAULT 0"),
                ("quarantine_qty", "REAL DEFAULT 0.0"),
                ("quarantine_reason", "TEXT DEFAULT ''"),
            )),
            ("credit_note_items", (
                ("price_factor_mode", "TEXT DEFAULT 'MRP'"),
                ("is_pack_qty", "INTEGER DEFAULT 0"),
                ("is_quarantined", "INTEGER DEFAULT 0"),
                ("refund_basis", "TEXT DEFAULT ''"),
                ("gst_percent", "REAL DEFAULT NULL"),
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
            )),
            ("credit_notes", (
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
                ("total_gst_amount", "REAL DEFAULT NULL"),
                ("original_bill_id", "INTEGER DEFAULT NULL"),
                ("original_bill_no", "TEXT DEFAULT ''"),
                ("no_bill_reason", "TEXT DEFAULT ''"),
                ("is_no_bill_return", "INTEGER DEFAULT 0"),
                ("exchange_sale_id", "INTEGER DEFAULT NULL"),
                ("exchange_sale_amount", "REAL DEFAULT 0.0"),
                ("exchange_diff_amount", "REAL DEFAULT 0.0"),
                ("exchange_diff_mode", "TEXT DEFAULT ''"),
            )),
            ("debit_note_items", (
                ("gst_percent", "REAL DEFAULT NULL"),
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
            )),
            ("debit_notes", (
                ("taxable_amount", "REAL DEFAULT NULL"),
                ("cgst_amount", "REAL DEFAULT NULL"),
                ("sgst_amount", "REAL DEFAULT NULL"),
                ("igst_amount", "REAL DEFAULT NULL"),
                ("total_gst_amount", "REAL DEFAULT NULL"),
            )),
            ("stock_batches", (
                ("is_recalled", "INTEGER DEFAULT 0"),
                ("recalled_at", "TEXT DEFAULT ''"),
                ("recalled_reason", "TEXT DEFAULT ''"),
                ("recalled_by", "TEXT DEFAULT ''"),
            )),
        )
        for tbl, cols in _gst_upgrade_specs:
            _ensure_columns(cur, tbl, cols)

        _ensure_columns(
            cur,
            "customer_receipts",
            (("advance_amount", "REAL DEFAULT NULL"),),
        )

        # Backfill cost snapshot columns on historical sales_invoice_items rows once
        backfill_sales_item_cost_snapshots(conn)

        _seed_legacy_shop_settings_if_existing(conn)

        # ── Performance Optimization Indexes (Debit/Credit Notes, Invoices, Ledgers) ──
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pii_item_batch "
            "ON purchase_invoice_items(item_id, batch_no)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pii_invoice_id "
            "ON purchase_invoice_items(purchase_invoice_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pi_supplier_id "
            "ON purchase_invoices(supplier_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sii_item_batch "
            "ON sales_invoice_items(item_id, batch_no)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sii_invoice_id "
            "ON sales_invoice_items(sales_invoice_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_si_customer_id "
            "ON sales_invoices(customer_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_batches_item_expiry "
            "ON stock_batches(item_id, expiry)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dni_debit_note_id "
            "ON debit_note_items(debit_note_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dn_supplier_id "
            "ON debit_notes(supplier_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dn_voucher_date "
            "ON debit_notes(voucher_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cni_credit_note_id "
            "ON credit_note_items(credit_note_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cn_customer_id "
            "ON credit_notes(customer_id, voucher_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cn_voucher_date "
            "ON credit_notes(voucher_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_transactions_ref "
            "ON ledger_transactions(reference_type, reference_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_transactions_ledger "
            "ON ledger_transactions(ledger_id)"
        )
        # Performance indexes for fast date-range reports, billing, and stock queries
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sales_invoices_date "
            "ON sales_invoices(sale_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sales_invoices_doctor "
            "ON sales_invoices(doctor_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_purchase_invoices_voucher_date "
            "ON purchase_invoices(voucher_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_purchase_invoices_invoice_date "
            "ON purchase_invoices(invoice_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_transactions_date "
            "ON ledger_transactions(transaction_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_transactions_ledger_date "
            "ON ledger_transactions(ledger_id, transaction_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_batches_item_batch "
            "ON stock_batches(item_id, batch_no)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_batches_positive_qty "
            "ON stock_batches(stock_qty) WHERE stock_qty > 0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sii_item_batch_qty "
            "ON sales_invoice_items(item_id, batch_no, sale_qty)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_customers_ledger_id "
            "ON customers(ledger_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_suppliers_ledger_id "
            "ON suppliers(ledger_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pi_supplier_voucher_date "
            "ON purchase_invoices(supplier_id, voucher_date)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_si_date_time_id "
            "ON sales_invoices(sale_date, sale_time, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_stock_batches_item_qty "
            "ON stock_batches(item_id, stock_qty)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sii_invoice_line_id "
            "ON sales_invoice_items(sales_invoice_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_name_nocase "
            "ON items(item_name COLLATE NOCASE)"
        )
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_id_map'"
        ).fetchone():
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_legacy_id_map_entity_new "
                "ON legacy_id_map(entity, new_id)"
            )

        # ── Immutable Bill Edit / Delete Audit Log ──
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bill_audit_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_name   TEXT    NOT NULL DEFAULT '',
                user_role   TEXT    NOT NULL DEFAULT '',
                event_time  TEXT    NOT NULL,
                module      TEXT    NOT NULL,
                doc_id      INTEGER NOT NULL,
                doc_no      TEXT    NOT NULL DEFAULT '',
                action      TEXT    NOT NULL,
                old_amount  REAL    NOT NULL DEFAULT 0.0,
                new_amount  REAL    NOT NULL DEFAULT 0.0,
                reason      TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bill_audit_log_time "
            "ON bill_audit_log(event_time)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bill_audit_log_module_action "
            "ON bill_audit_log(module, action)"
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_bill_audit_log_no_update
            BEFORE UPDATE ON bill_audit_log
            BEGIN
                SELECT RAISE(ABORT, 'Audit log is immutable');
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS trg_bill_audit_log_no_delete
            BEFORE DELETE ON bill_audit_log
            BEGIN
                SELECT RAISE(ABORT, 'Audit log is immutable');
            END
            """
        )

        # ── Day End Closed Dates Lock ──
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS day_end_closings (
                business_date TEXT PRIMARY KEY,
                is_closed     INTEGER NOT NULL DEFAULT 1,
                closed_by     TEXT NOT NULL DEFAULT '',
                closed_at     TEXT NOT NULL DEFAULT '',
                close_note    TEXT NOT NULL DEFAULT '',
                unlocked_by   TEXT NOT NULL DEFAULT '',
                unlocked_at   TEXT NOT NULL DEFAULT '',
                unlock_reason TEXT NOT NULL DEFAULT ''
            )
            """
        )

        conn.commit()

        # Runs after the commit above so that no transaction is open: PRAGMA
        # foreign_keys is a silent no-op inside one, and the rebuild has to be
        # able to switch foreign keys off.
        _migrate_items_name_unit_unique(conn)

        # Existing databases were created with bill_no TEXT NOT NULL UNIQUE.
        # The UNIQUE constraint allows only one empty string, which is
        # incompatible with multiple unnamed walk-in sales having a genuinely
        # blank Bill No.  Replace it with a partial unique index that keeps
        # every non-empty number unique while allowing any number of blanks.
        _migrate_sales_invoices_blank_bill_no(conn)
    finally:
        conn.close()


def _snapshot_before_items_rebuild(conn: sqlite3.Connection) -> str | None:
    """Copy the database beside itself before the items table is rebuilt.

    Uses the SQLite online backup API, so the snapshot is consistent even
    though the database runs in WAL mode.  Best effort: the rebuild itself is
    atomic and verified, so a snapshot that cannot be written must not stop the
    application from starting.
    """
    db_path = get_db_path()
    try:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = os.path.join(
            os.path.dirname(os.path.abspath(db_path)), "backups"
        )
        os.makedirs(backup_dir, exist_ok=True)
        backup_path = os.path.join(
            backup_dir, f"pharmacy_backup_pre_items_rebuild_{stamp}.db"
        )
        destination = sqlite3.connect(backup_path)
        try:
            conn.backup(destination)
            destination.commit()
        finally:
            destination.close()
        return backup_path
    except (OSError, sqlite3.Error):
        return None


def _migrate_items_name_unit_unique(conn: sqlite3.Connection) -> None:
    """Rebuild ``items`` onto UNIQUE(item_name, unit_id) when it still is not.

    SQLite cannot drop a column-level UNIQUE in place, so a database created
    before the composite identity existed needs the documented table rebuild.
    A database that already carries the composite constraint — including every
    fresh one — is left completely untouched, so this is a no-op on the live
    dev database.

    Foreign keys are switched off for the duration because ``item_ingredients``
    and the invoice-item tables reference ``items(id)`` with ON DELETE CASCADE:
    dropping the old table with enforcement on would delete their rows.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
    ).fetchone()
    if row is None or not row[0]:
        return
    normalized = "".join(row[0].split()).lower()
    if ("unique(item_name,unit_id)" in normalized
            or "unique(unit_id,item_name)" in normalized):
        return

    target_columns = (
        "id", "item_name", "unit_id", "company_id", "category_id", "pack_size",
        "tax_structure", "hsn_code", "legacy_tax_id", "discount", "mrp", "rate",
        "reorder_stock_level", "scheduled", "location", "pathy", "dpco",
    )
    existing = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    shared = [column for column in target_columns if column in existing]
    if "id" not in shared or "item_name" not in shared:
        return
    column_list = ", ".join(f'"{column}"' for column in shared)

    # The rebuild is transactional and verified, but this carries a legacy
    # database's item history: snapshot it first, as every other migration in
    # this project does.
    _snapshot_before_items_rebuild(conn)

    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE items_rebuild (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                item_name           TEXT    NOT NULL,
                unit_id             INTEGER REFERENCES units(id) ON DELETE SET NULL,
                company_id          INTEGER REFERENCES companies(id) ON DELETE SET NULL,
                category_id         INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                pack_size           TEXT    DEFAULT '',
                tax_structure       TEXT    DEFAULT '',
                hsn_code            TEXT    DEFAULT '',
                legacy_tax_id       INTEGER DEFAULT NULL,
                discount            REAL    DEFAULT 0.0,
                mrp                 REAL    DEFAULT 0.0,
                rate                REAL    DEFAULT 0.0,
                reorder_stock_level INTEGER DEFAULT 0,
                scheduled           TEXT    DEFAULT '',
                location            TEXT    DEFAULT '',
                pathy               TEXT    DEFAULT '',
                dpco                TEXT    DEFAULT '',
                UNIQUE(item_name, unit_id)
            )
            """
        )
        expected = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        conn.execute(
            f"INSERT INTO items_rebuild ({column_list}) "
            f"SELECT {column_list} FROM items"
        )
        conn.execute("DROP TABLE items")
        conn.execute("ALTER TABLE items_rebuild RENAME TO items")

        # AUTOINCREMENT keeps its high-water mark in sqlite_sequence, and the
        # rebuild replaced the table; restore it so a new item can never reuse
        # an ID preserved by the legacy import.
        high = conn.execute("SELECT COALESCE(MAX(id), 0) FROM items").fetchone()[0]
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN ('items', 'items_rebuild')"
        )
        if high:
            conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('items', ?)",
                (high,),
            )

        copied = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if copied != expected or violations:
            conn.execute("ROLLBACK")
            raise RuntimeError(
                "items rebuild failed and was rolled back: "
                f"{copied} of {expected} rows copied, "
                f"{len(violations)} foreign key violations"
            )
        conn.execute("COMMIT")
    finally:
        try:
            conn.execute("PRAGMA foreign_keys=ON")
        except sqlite3.Error:  # pragma: no cover - connection already closing
            pass


def _snapshot_before_sales_invoice_rebuild(conn: sqlite3.Connection) -> str | None:
    """Best-effort consistent snapshot before rebuilding sales_invoices."""
    db_path = get_db_path()
    try:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = os.path.join(
            os.path.dirname(os.path.abspath(db_path)), "backups"
        )
        os.makedirs(backup_dir, exist_ok=True)
        backup_path = os.path.join(
            backup_dir, f"pharmacy_backup_pre_sales_bill_rebuild_{stamp}.db"
        )
        destination = sqlite3.connect(backup_path)
        try:
            conn.backup(destination)
            destination.commit()
        finally:
            destination.close()
        return backup_path
    except (OSError, sqlite3.Error):
        return None


def _sales_invoices_has_inline_bill_unique(conn: sqlite3.Connection) -> bool:
    """True when the old column-level ``UNIQUE`` on bill_no is still present.

    A partial unique index created by this module has an SQL definition in
    sqlite_master; the implicit index created by a column-level UNIQUE does
    not.  Only the implicit one forces a table rebuild.
    """
    try:
        indexes = conn.execute("PRAGMA index_list(sales_invoices)").fetchall()
    except sqlite3.Error:
        return False
    for index in indexes:
        try:
            if not index["unique"]:
                continue
            name = index["name"]
            quoted = str(name).replace('"', '""')
            columns = [
                row["name"]
                for row in conn.execute(f'PRAGMA index_info("{quoted}")')
            ]
            if columns != ["bill_no"]:
                continue
            definition = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
                (name,),
            ).fetchone()
            if definition is None or not definition["sql"]:
                return True
        except (sqlite3.Error, KeyError, IndexError):
            continue
    return False


def _migrate_sales_invoices_blank_bill_no(conn: sqlite3.Connection) -> None:
    """Allow multiple genuinely blank business bill numbers.

    New counter sales created without a patient name must store an empty
    ``bill_no``.  The original schema used ``bill_no TEXT NOT NULL UNIQUE``,
    which permits only one empty string; a second unnamed sale would fail or
    be forced to invent a number.  The table is rebuilt only when that old
    implicit UNIQUE index is detected.  Every non-empty bill number remains
    unique through a partial unique index, and the internal ``id`` / foreign
    keys are copied unchanged.
    """
    rebuild = _sales_invoices_has_inline_bill_unique(conn)
    if rebuild:
        _snapshot_before_sales_invoice_rebuild(conn)

        target_columns = (
            "id", "bill_no", "sale_date", "sale_time", "sale_type",
            "customer_id", "patient_name", "doctor_id", "discount",
            "paid_amount", "total_amount", "round_off", "cn_amount",
            "dr_amount", "taxable_amount", "cgst_amount", "sgst_amount",
            "igst_amount", "total_gst_amount", "cash_amount", "upi_amount",
            "card_amount", "credit_amount", "net_amount",
            "is_composition", "version", "print_count", "last_printed_at", "remarks",
        )
        existing = {
            row["name"] for row in conn.execute("PRAGMA table_info(sales_invoices)")
        }
        shared = [column for column in target_columns if column in existing]
        if "id" not in shared or "bill_no" not in shared:
            return
        column_list = ", ".join(f'"{column}"' for column in shared)

        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE sales_invoices_rebuild (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    bill_no          TEXT    NOT NULL DEFAULT '',
                    sale_date        TEXT    NOT NULL,
                    sale_time        TEXT    DEFAULT '',
                    sale_type        TEXT    DEFAULT 'Cash',
                    customer_id      INTEGER REFERENCES customers(id) ON DELETE SET NULL,
                    patient_name     TEXT    DEFAULT '',
                    doctor_id        INTEGER REFERENCES doctors(id) ON DELETE SET NULL,
                    discount         REAL    DEFAULT 0.0,
                    paid_amount      REAL    DEFAULT 0.0,
                    total_amount     REAL    DEFAULT 0.0,
                    round_off        REAL    DEFAULT 0.0,
                    cn_amount        REAL    DEFAULT 0.0,
                    dr_amount        REAL    DEFAULT 0.0,
                    taxable_amount   REAL    DEFAULT NULL,
                    cgst_amount      REAL    DEFAULT NULL,
                    sgst_amount      REAL    DEFAULT NULL,
                    igst_amount      REAL    DEFAULT NULL,
                    total_gst_amount REAL    DEFAULT NULL,
                    cash_amount      REAL    DEFAULT NULL,
                    upi_amount       REAL    DEFAULT NULL,
                    card_amount      REAL    DEFAULT NULL,
                    credit_amount    REAL    DEFAULT NULL,
                    net_amount       REAL    DEFAULT 0.0,
                    is_composition   INTEGER NOT NULL DEFAULT 0,
                    version          INTEGER NOT NULL DEFAULT 1,
                    print_count      INTEGER DEFAULT 0,
                    last_printed_at  TEXT    DEFAULT '',
                    remarks          TEXT    DEFAULT ''
                )
                """
            )
            expected = conn.execute(
                "SELECT COUNT(*) FROM sales_invoices"
            ).fetchone()[0]
            conn.execute(
                f"INSERT INTO sales_invoices_rebuild ({column_list}) "
                f"SELECT {column_list} FROM sales_invoices"
            )
            conn.execute("DROP TABLE sales_invoices")
            conn.execute(
                "ALTER TABLE sales_invoices_rebuild RENAME TO sales_invoices"
            )

            # AUTOINCREMENT's high-water mark lived in the dropped table.
            # Preserve it so a new sale can never reuse a historical id.
            high = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM sales_invoices"
            ).fetchone()[0]
            conn.execute(
                "DELETE FROM sqlite_sequence "
                "WHERE name IN ('sales_invoices', 'sales_invoices_rebuild')"
            )
            if high:
                conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) "
                    "VALUES ('sales_invoices', ?)",
                    (high,),
                )

            copied = conn.execute(
                "SELECT COUNT(*) FROM sales_invoices"
            ).fetchone()[0]
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if copied != expected or violations:
                conn.execute("ROLLBACK")
                raise RuntimeError(
                    "sales_invoices rebuild failed and was rolled back: "
                    f"{copied} of {expected} rows copied, "
                    f"{len(violations)} foreign key violations"
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            try:
                conn.execute("PRAGMA foreign_keys=ON")
            except sqlite3.Error:  # pragma: no cover - connection already closing
                pass

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sales_invoices_patient "
        "ON sales_invoices(patient_name COLLATE NOCASE)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_sales_invoices_bill_no_nonblank "
        "ON sales_invoices(bill_no) WHERE bill_no <> ''"
    )
    conn.commit()
