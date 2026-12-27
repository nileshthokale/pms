# Item Master GST Tax Structure

The Item Master **Tax Structure** control is a fixed dropdown offering exactly
five GST options. Display text is descriptive; every consumer reads the
internal value — the bare GST rate as a string — which is also what is stored.

## The five options

| Display | Internal value |
|---|---|
| `GST @ 5% (CGST-2.5% & SGST-2.5%)` | `5` |
| `GST @ 12% (CGST-6% & SGST-6%)` | `12` |
| `GST @ 18% (CGST-9% & SGST-9%)` | `18` |
| `GST @ 28% (CGST-14% & SGST-14%)` | `28` |
| `ZERO GST` | `0` |

The definitions live in `database/tax_structures.py` and are the single source
of truth for the dropdown, purchase entry, counter sale, and return notes.

## Storage

`items.tax_structure` remains a plain `TEXT` column. **No schema change, no
lookup table, no CHECK constraint** — a new item's value is written as the bare
rate (`"5"`, `"0"`, …), never the display label.

## New items

The dropdown contains exactly the five options above and nothing else — no
`VAT @ 12.50%`, `NO-TAX` or other legacy label is offered. A new item defaults
to **ZERO GST**, so creating an item never silently implies a tax liability; no
non-zero rate is ever pre-selected.

A new item can only be saved with `0`, `5`, `12`, `18` or `28`. Arbitrary text
cannot reach the database through the normal UI.

## Existing imported items — never rewritten

Imported items do **not** hold labels like `VAT @ 12.50%`. They hold **legacy
numeric tax codes** copied verbatim from the old `itemmst.TaxID` column (see
`legacy_data_migration.md`). The imported values in the live database are:

```
'12' 326   '6' 305   '11' 213   '2' 43   '13' 24
'7' 18     '1' 5     '14' 2     '4' 1    '15' 1
```

When such an item is opened for editing:

- the stored value is kept as-is and shown as an extra, clearly marked entry
  (`Legacy Tax Code 11 — Mapping Required`) alongside the five GST options;
- saving an unrelated field change (MRP, reorder level, …) leaves the tax value
  **and its provenance byte-for-byte unchanged** — editing a legacy item is
  never blocked by tax;
- nothing is mass-updated. There is no migration, no backfill and no rewrite.

A user can still deliberately move a legacy item onto one of the five GST rates;
that is an explicit choice, saved only when the user saves the item. Because the
legacy code no longer describes the stored value, that deliberate conversion
clears `legacy_tax_id`.

### Provenance — `items.legacy_tax_id`

`items.legacy_tax_id` is a nullable `INTEGER` recording the old Pharma-WINNER
`TaxID` a value came from:

| Stored value | `legacy_tax_id` | Meaning |
|---|---|---|
| `0` `5` `12` `18` `28` | `NULL` | a genuine new-system GST selection |
| any | non-`NULL` | the legacy code preserved for audit |

A later owner-approved pass (`tools/apply_gst_only_tax_mapping.py`) rewrote
`tax_structure` to GST rates for the imported items using GST-era evidence,
leaving `legacy_tax_id` untouched. So the two fields can disagree, and the
**stored value decides what is displayed**:

- a genuine GST rate shows its full GST name — whether it is a new selection or
  an imported item the owner remapped;
- an unmapped legacy code shows `Legacy Tax Code N — Mapping Required`;
- EMPTY (a VAT-only imported item) shows blank.

`database/tax_structures.resolve_tax_display()` implements that rule for the
grid. Called without a provenance argument it defers to `display_for()`, which
is deliberately stricter: with no provenance information at all a **known**
legacy code wins over a numeric GST coincidence, so a bare `12` is flagged
rather than shown as GST.

### One unavoidable ambiguity

Legacy code `'12'` is numerically identical to GST 12%. A value of `'12'` whose
provenance is `NULL` is a genuine GST 12% selection and displays as
`GST @ 12% (CGST-6% & SGST-6%)`; the same value called through `display_for()`,
which has no provenance to consult, displays the mapping flag instead. The
stored value round-trips unchanged in every case, so **no data is rewritten** —
only the label is an interpretation. The original tax master was not present in
the imported dump, so the true historical rate for the legacy code is not
recoverable, and may not be assumed from the numeric coincidence.

## GST capture and empty-tax items

Sales use the item's stored rate for MRP-inclusive GST calculation. Purchase
lines keep the existing `(pay_qty + free_qty) × rate` formula and split GST
between CGST/SGST or IGST based on supplier/shop state. The saved “GST on free
qty” setting defaults to Yes, preserving the previous behavior.

`database/tax_structures.py` parses both plain percentage values and display
labels such as `GST @ 5% (CGST-2.5% & SGST-2.5%)`. Empty or unrecognized tax
structures yield zero GST and a visible warning on transaction screens; they
are not silently assigned a guessed rate.

Item Master can filter “Items with empty tax” and explicitly bulk-assign one
of the supported rates to selected items. Only the owner/user chooses the
rate; there is no automatic mass assignment.

## Historical transaction data

GST rates/splits are stored on invoice and return lines and header totals.
Historical sales without GST remain unrecorded; old purchase splits remain
NULL unless the owner explicitly runs the labelled migration. Reports show
those old values separately and never derive values from the current item
master.

## Tests

`test_item_tax_structure.py` covers the five options and
their exact text, internal values, the ZERO GST default, saving and editing at
every rate, rejection of unsupported values, legacy-code preservation, no mass
update, purchase pre-fill and compatibility, and data-safety checks.
`tests/test_item_empty_tax_bulk_assign.py` covers empty-tax filtering and
explicit bulk assignment. GST workflow tests use disposable temporary
databases; `data/pharmacy.db` is never a test target.