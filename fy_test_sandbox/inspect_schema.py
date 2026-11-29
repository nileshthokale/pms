import sqlite3
conn = sqlite3.connect('data/pharmacy.db')
conn.row_factory = sqlite3.Row
si_cols = [r[1] for r in conn.execute('PRAGMA table_info(sales_invoices)').fetchall()]
print('sales_invoices cols:', si_cols)
cr_cols = [r[1] for r in conn.execute('PRAGMA table_info(customer_receipts)').fetchall()]
print('customer_receipts cols:', cr_cols)
tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
print('All tables:', sorted(tables))
# account groups
ag = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='account_groups'").fetchone()
print('account_groups table:', ag)
al = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='account_ledgers'").fetchone()
print('account_ledgers table:', al)
# sales_invoice_items
sii_cols = [r[1] for r in conn.execute('PRAGMA table_info(sales_invoice_items)').fetchall()]
print('sales_invoice_items cols:', sii_cols)
# purchase_invoices
pi_cols = [r[1] for r in conn.execute('PRAGMA table_info(purchase_invoices)').fetchall()]
print('purchase_invoices cols:', pi_cols)
conn.close()
