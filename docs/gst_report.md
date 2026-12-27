# GST Report

**Menu:** Reports → GST Report
**Files:** `database/gst_report_dao.py`, `screens/gst_report.py`

---

## 1. Purpose

The read-only report shows Purchase GST (input), Sales GST (output),
credit/debit note reversals, rate summaries, GSTR-1-style B2B/B2C totals, and
net GST payable. Amounts come from values stored on transactions; the report
does not infer a split from an item master or calculate tax for historical rows.

Existing sales without recorded GST remain outside GST totals and are counted
separately as **GST not recorded (old bills)**. Purchase lines without a stored
CGST/SGST/IGST split display as **Not recorded** and are excluded from split
totals. An explicit, separately labelled migration is available if an owner
chooses to derive purchase splits from stored tax percentages.

## 2. Purchase GST Detail Table

For each purchase line, the report displays:

| Column | Source |
|--------|--------|
| Voucher No | `purchase_invoices.voucher_no` |
| Voucher Date | `purchase_invoices.voucher_date` |
| Invoice No | `purchase_invoices.invoice_no` |
| Invoice Date | `purchase_invoices.invoice_date` |
| Supplier Name | `suppliers.supplier_name` |
| Item Name | `items.item_name` |
| Company Name | `companies.company_name` |
| Batch No | `purchase_invoice_items.batch_no` |
| Pay Qty | `purchase_invoice_items.pay_qty` |
| Free Qty | `purchase_invoice_items.free_qty` |
| GST % | `purchase_invoice_items.gst_percent` |
| Taxable Amount | Stored `taxable_amount` |
| CGST / SGST / IGST | Stored split columns; legacy NULL values display as “Not recorded” |
| Total GST | Stored `gst_amount` |
| Amount | `purchase_invoice_items.amount` (stored) |

## 3. GST Rate Summary Table

Purchase and sales summaries are grouped by their stored GST percentage, with
standard 0%, 5%, 12%, 18%, and 28% slabs shown even when a slab has no rows.
Credit notes reduce output GST; debit notes reduce input GST. The combined
summary shows the resulting net CGST, SGST, IGST, and total payable by rate.

| Column | Source |
|--------|--------|
| GST % | `DISTINCT purchase_invoice_items.gst_percent` |
| Taxable Amount | Sum of stored taxable amounts |
| CGST / SGST / IGST | Sum of recorded split amounts only |
| Total GST | Sum of stored GST amounts |

The GST % filter uses matching transaction data; the rate summary always shows
the standard slabs, including rates with zero activity.

## 4. Data Sources

The report reads from:

- Purchase/sales invoice headers and items, including stored tax fields.
- Credit/debit note headers and items, including stored reversal values.
- `items`, `companies`, `suppliers`, and `customers` for names and filter values.
- Shop settings for the displayed shop GSTIN.

Source documents are never modified. The report is purely read-only.

## 5. Stored GST Calculation

New purchases retain the existing line formula: amount is
`(pay_qty + free_qty) × rate`; GST is the taxable amount times GST%. The report
uses the persisted taxable and split values. Intra-state purchases split GST
between CGST and SGST; inter-state purchases record IGST. “GST on free qty” is
a saved setting, defaulting to Yes to preserve the existing behavior.

```
sales taxable = round(MRP-inclusive amount / (1 + GST% / 100), 2)
sales GST     = MRP-inclusive amount - taxable
net payable   = (sales GST - credit-note GST) - (purchase GST - debit-note GST)
```

For intra-state sales, CGST is rounded to paise and SGST is the remainder, so
the split always equals stored total GST. Inter-state sales record the total as
IGST. A missing item tax structure produces zero GST with a visible bill
warning; no rate is guessed.

## 6. Date Logic

Date filtering uses `purchase_invoices.voucher_date` (same as the existing Purchase Report):

- **From Date:** `voucher_date >= from_date` (inclusive)
- **To Date:** `voucher_date <= to_date` (inclusive)
- `invoice_date` is displayed but NOT used for filtering — the application convention is to filter on `voucher_date`.

## 7. Filters

| Filter | Type | Behavior |
|--------|------|----------|
| From Date | Date (checkbox-enabled) | `voucher_date >= value` |
| To Date | Date (checkbox-enabled) | `voucher_date <= value` |
| Supplier | Combo (All / specific) | `supplier_id = value` |
| Customer | Combo (All / specific) | `customer_id = value` |
| Company | Combo (All / specific) | `items.company_id = value` |
| Item | Combo (All / specific) | `item_id = value` |
| GST % | Combo (All / specific) | `gst_percent = value` |
| Invoice No | Text (partial match) | `invoice_no LIKE '%value%'` |
| Voucher No | Text (partial match) | `voucher_no LIKE '%value%'` |

All filters are optional. No filter = all data returned.

## 8. Summary Totals

| Total | Calculation |
|-------|-------------|
| Bills | Count of distinct `purchase_invoices.id` in result |
| Items | Count of line rows |
| Taxable | `SUM(purchase_invoice_items.amount)` |
| GST | `SUM(purchase_invoice_items.gst_amount)` |
| Discount | `SUM(purchase_invoices.bill_discount)` per invoice (once per invoice) |
| Net | `SUM(purchase_invoices.net_amount)` per invoice (once per invoice) |

## 9. Historical data and scope

- Old sales where GST was not recorded are counted separately and excluded
  from totals; no GST is back-filled from today's item tax structure.
- Old purchase splits remain NULL and display as “Not recorded”. The optional
  migration reports how many rows it changes and is never run automatically.
- GSTR-1-style B2B classification uses a customer GSTIN. Rows without GSTIN
  appear as B2C. If the filtered data contains no B2B customer GSTIN, the UI
  explicitly reports B2C totals only.
- Excel and CSV exports carry the same stored-value columns, summaries,
  legacy counts, and net GST values. This is a CA-ready internal report, not a
  government filing submission.

## 10. UI Layout

```
┌─────────────────────────────────────────────────────┐
│ GST Report                         Shop GSTIN ...   │
├─────────────────────────────────────────────────────┤
│ GST not recorded (old bills) │ Legacy split status │
├─────────────────────────────────────────────────────┤
│ [From] [date] [To] [date]  Supplier [▼] Company [▼]│
│ Item [▼]  GST % [▼]  Invoice No [__] Voucher No [__]│
│                              [Search] [Clear]       │
├─────────────────────────────────────────────────────┤
│ Purchase GST (Input)                               │
│ ┌─────────────────────────────────────────────────┐ │
│ │ Voucher No │ Date │ Invoice │ Supplier │ ...    │ │
│ │ PV-0001    │ ...  │ INV-001 │ SupplierA│ 5% 480 │ │
│ └─────────────────────────────────────────────────┘ │
├─────────────────────────────────────────────────────┤
│ Sales GST (Output)                                 │
│ [Rate Summary] [GSTR-1 B2B/B2C] [Credit/Debit Notes]│
├─────────────────────────────────────────────────────┤
│ Bills: 1  Items: 2  Taxable: 1,080  GST: 96  Net:  │
└─────────────────────────────────────────────────────┘
```

## 11. DAO and export API

### `GSTReportDAO.get_full_gst_report(**filters) -> dict`

Returns purchase, sales, credit-note, debit-note, combined rate summaries,
GSTR-1-style summaries, old-bill counts, and net payable values.

Filters include `from_date`, `to_date`, `supplier_id`, `customer_id`,
`item_id`, `company_id`, `gst_percent`, `invoice_no`, and `voucher_no`.

`GSTReportDAO.export_gst_report_excel(report, path)` and
`GSTReportDAO.export_gst_report_csv(report, path)` export the current report.

## 12. Test Coverage

`tests/test_gst_report_upgrade.py` covers stored input/output values, return
reversals, net payable arithmetic, old sales/purchase handling, rate slabs,
B2B/B2C, filters, and Excel/CSV contents. `test_gst_report.py` and
`tests/test_gst_report_search_dropdowns.py` cover existing report behavior.

## 13. Regression Safety

The GST Report is read-only. GST capture and posting happen in transaction
DAOs; the report reads their stored fields and does not change source documents
or stock.

## 14. Wiring

- `screens/__init__.py` — imports `GSTReportPage`
- `ui/main_window.py` — maps `"Reports" → "GST Report"` to `GSTReportPage()`
- `ui/menu_data.py` — already contains `"GST Report"` in Reports menu

## 15. Architecture

```
database/gst_report_dao.py  ←── read-only queries
screens/gst_report.py       ←── PySide6 UI page
test_gst_report.py          ←── 41 unit tests
```

The report screen is read-only. Tests use their own temporary databases.
