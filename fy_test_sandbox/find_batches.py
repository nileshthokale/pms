import sqlite3
conn = sqlite3.connect('data/pharmacy.db')
conn.row_factory = sqlite3.Row
batches = conn.execute(
    "SELECT id, item_id, mrp, pack_size, batch_no, expiry, stock_qty FROM stock_batches "
    "WHERE stock_qty > 5 AND expiry > '2027-01-01' ORDER BY stock_qty DESC LIMIT 10"
).fetchall()
for b in batches:
    print(dict(b))
conn.close()
