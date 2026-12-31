from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from PySide6.QtCore import (
    QDate,
    QEvent,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    QTimer,
    Qt,
    Signal,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QCompleter,
    QDateEdit,
    QDialog,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import QColor, QFontMetrics, QPalette, QStandardItem, QStandardItemModel, QKeyEvent, QKeySequence

from database.customer_dao import CustomerDAO, PatientOption
from database.discount_distribution import distribute_header_discount_decimal
from database.doctor_dao import DoctorDAO
from database.item_dao import ItemDAO, is_item_tax_empty
from database.sales_dao import (
    H1NrxValidationError,
    RecalledBatchError,
    SalesDAO,
    is_walkin_name,
    validate_h1_nrx_sale_requirements,
)
from database.payment_split import (
    PaymentSplitError,
    default_split_for_mode,
    derive_sale_type,
    has_recorded_split,
    is_walkin_customer_name,
    round2 as _split_round2,
    validate_and_normalize_split,
)
from database.settings_dao import SettingsDAO
from database.tax_structures import (
    compute_gst_split,
    extract_gstin_state_code,
    is_inter_state,
    normalize_hsn_code,
    parse_gst_percent,
)
from database.draft_stock import reserved_quantity
from database import auth
from database import financial_year
from database.document_printing import DocumentPrintError, a6_profile
from database.pharmacy_a6_receipt import ReceiptPrintError
from database.counter_sale_a6_bill import (
    CounterSaleBillA6PreviewDialog,
    generate_counter_sale_pdf,
    print_counter_sale_bill,
)


def print_saved_bill_safely(
    invoice_id: int,
    parent: QWidget | None = None,
    *,
    is_duplicate: bool | None = None,
    show_dialog: bool = True,
) -> bool:
    """Print an already-committed sales bill without ever rolling back or re-billing.

    On any printer error (offline printer, missing default printer, OSError,
    ReceiptPrintError, etc.), displays ``"Bill saved, print failed — Reprint"``
    with a one-click **Reprint** button that reprints the same *invoice_id*
    stamped as ``DUPLICATE``.
    """
    import logging

    dup_flag = is_duplicate
    while True:
        try:
            return bool(
                print_counter_sale_bill(
                    invoice_id,
                    parent=parent,
                    show_dialog=show_dialog,
                    is_duplicate=dup_flag,
                )
            )
        except (ReceiptPrintError, DocumentPrintError, OSError, RuntimeError, Exception) as exc:
            logging.warning("Print failed for saved invoice %s: %s", invoice_id, exc)
            bill_label = ""
            try:
                inv = SalesDAO.get_by_id(invoice_id)
                if inv:
                    bill_label = _display_bill_no(
                        inv.get("bill_no") or "",
                        patient_name=inv.get("patient_name"),
                    )
            except Exception:
                pass
            msg_box = QMessageBox(parent)
            msg_box.setIcon(QMessageBox.Warning)
            msg_box.setWindowTitle("Print Failed")
            msg_box.setText("Bill saved, print failed — Reprint")
            detail = (
                f"Bill #{bill_label} is safely saved. "
                if bill_label
                else "Bill is safely saved. "
            )
            msg_box.setInformativeText(f"{detail}Do not re-bill.\n\nError: {exc}")
            reprint_btn = msg_box.addButton("Reprint", QMessageBox.AcceptRole)
            msg_box.addButton("Close", QMessageBox.RejectRole)
            msg_box.exec()
            if msg_box.clickedButton() is reprint_btn:
                dup_flag = True
                continue
            return False

from screens.counter_sale_actions import (
    DrugSubstituteDialog,
    DemandOrderDialog,
    CustomerBalanceDialog,
    SupplierBalanceDialog,
)
from screens.item_master import _ItemDialog

from ui.theme import combo_subcontrols, date_subcontrols, palette
from ui.theme import indicator_style
from ui.components import FONT_FAMILY, readable_font, refresh_containers, safe_set_tab_order, TableComboBox
from ui.db_retry import (
    CONCURRENT_EDIT_MESSAGE,
    accepts_keyword_arg,
    call_with_db_lock_retry,
    is_concurrent_edit_error,
)
from ui.input_rules import attach_uppercase
from ui import fy_view
from ui.theme import (
    TYPE_BUTTON,
    TYPE_FORM_LABEL,
    TYPE_HINT,
    TYPE_INPUT,
    TYPE_INPUT_COMPACT,
    TYPE_PAGE_TITLE,
    TYPE_SECTION_HEADER,
    TYPE_TABLE_DATA,
    TYPE_TABLE_HEADER,
    TYPE_VALUE,
    TYPE_VALUE_EMPHASIS,
)
_p = palette()
_DARK_BG = _p["bg"]
_SURFACE = _p["surface"]
_BORDER = _p["border"]
_ACCENT = _p["accent"]
_ACCENT_HOVER = _p["accent_hover"]
_TEXT = _p["text"]
_TEXT_DIM = _p["text_dim"]
_SELECTED = _p["selected"]
_SELECTED_TEXT = _p["selected_text"]
_ERROR = "#c0392b"
_WARNING = "#b26a00"
# Completion-popup colours follow the active Day/Night theme.  They used to be
# hardcoded light-mode values, which left every popup in this screen blank in
# Night Mode: the popup background stayed white while the primary text colour
# flipped to white, so the product names were painted white on white.
def _popup_palette(p: dict | None = None) -> dict:
    """Popup colours derived from a theme palette (the active one by default).

    ``bg``/``text`` are the same pair the shared stylesheet uses for item
    views, so the popup matches the combo it drops from in both modes.
    """
    p = p or palette()
    return {
        "bg": p["bg"],
        "text": p["text"],
        "border": p["border"],
        "selected": p["selected"],
    }


_POPUP = _popup_palette()
_POPUP_BG = _POPUP["bg"]
_POPUP_TEXT = _POPUP["text"]
_POPUP_BORDER = _POPUP["border"]
_POPUP_SELECTED = _POPUP["selected"]

_COMBO_STYLE = (
    f"QComboBox {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: 4px 6px; font-size: {TYPE_INPUT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
    + combo_subcontrols(_p, width=22)
    + f"QComboBox QAbstractItemView {{"
    f"  background-color: {_POPUP_BG}; color: {_POPUP_TEXT};"
    f"  border: 1px solid {_POPUP_BORDER}; selection-background-color: {_POPUP_SELECTED};"
    f"  selection-color: {_POPUP_TEXT}; outline: 0;"
    f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
    f"}}"
    f"QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 6px; }}"
    f"QComboBox QAbstractItemView::item:selected {{"
    f"  background-color: {_POPUP_SELECTED}; color: {_POPUP_TEXT};"
    f"}}"
)

_ENTRY_COMBO_STYLE = (
    f"QComboBox {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: 4px 3px; font-size: {TYPE_HINT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
    + combo_subcontrols(_p, width=16)
    + f"QComboBox QAbstractItemView {{"
    f"  background-color: {_POPUP_BG}; color: {_POPUP_TEXT};"
    f"  border: 1px solid {_POPUP_BORDER};"
    f"  selection-background-color: {_POPUP_SELECTED};"
    f"  selection-color: {_POPUP_TEXT}; outline: 0;"
    f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
    f"}}"
    f"QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 6px; }}"
    f"QComboBox QAbstractItemView::item:selected {{"
    f"  background-color: {_POPUP_SELECTED}; color: {_POPUP_TEXT};"
    f"}}"
)

_ENTRY_EDIT_STYLE = (
    f"QLineEdit {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: 4px 3px; font-size: {TYPE_HINT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QLineEdit:focus {{ border: 1px solid {_ACCENT}; }}"
)

_EDIT_STYLE = (
    f"QLineEdit {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: 4px 6px; font-size: {TYPE_INPUT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QLineEdit:focus {{ border: 1px solid {_ACCENT}; }}"
)

_DATE_STYLE = (
    f"QDateEdit {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: 4px 6px; font-size: {TYPE_INPUT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QDateEdit:focus {{ border: 1px solid {_ACCENT}; }}"
    # Shared calendar chevron (ui.theme.date_subcontrols) — never
    # `image: none`, which hid the icon on every date field.
    + date_subcontrols(_p, width=22)
)

# â”€â”€ Compact controls for the bottom billing block â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# The Sale Header strip and the totals/action footer live in a fixed
# ~100 px area, so their controls use 2 px vertical padding instead of the
# 4 px used by the entry bar.  Same fonts, same colours, same border: only
# the box is shorter so two metadata rows and a label/value stack both fit
# without clipping.
_COMPACT_PADDING = "2px 5px"

_COMPACT_EDIT_STYLE = (
    f"QLineEdit {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: {_COMPACT_PADDING}; font-size: {TYPE_INPUT_COMPACT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QLineEdit:focus {{ border: 1px solid {_ACCENT}; }}"
)

_COMPACT_COMBO_STYLE = (
    f"QComboBox {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: {_COMPACT_PADDING}; font-size: {TYPE_INPUT_COMPACT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
    + combo_subcontrols(_p, width=18)
    + f"QComboBox QAbstractItemView {{"
    f"  background-color: {_POPUP_BG}; color: {_POPUP_TEXT};"
    f"  border: 1px solid {_POPUP_BORDER}; selection-background-color: {_POPUP_SELECTED};"
    f"  selection-color: {_POPUP_TEXT}; outline: 0;"
    f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
    f"}}"
    f"QComboBox QAbstractItemView::item {{ min-height: 24px; padding: 2px 6px; }}"
    f"QComboBox QAbstractItemView::item:selected {{"
    f"  background-color: {_POPUP_SELECTED}; color: {_POPUP_TEXT};"
    f"}}"
)

_COMPACT_DATE_STYLE = (
    f"QDateEdit {{"
    f"  background-color: {_SURFACE}; color: {_TEXT};"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  padding: {_COMPACT_PADDING}; font-size: {TYPE_INPUT_COMPACT}px;"
    f"  font-family: {FONT_FAMILY};"
    f"}}"
    f"QDateEdit:focus {{ border: 1px solid {_ACCENT}; }}"
    # Shared calendar chevron (ui.theme.date_subcontrols) — never
    # `image: none`, which hid the icon on every date field.
    + date_subcontrols(_p, width=18)
)

# â”€â”€ Classic front-page buttons â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Reference look (legacy Pharma-WINNER front page): every button is a light,
# softly-rounded face with a thin coloured edge and dark bold text.  The
# button's *edge* carries its role instead of a flat coloured fill, so
# primary / hold / delete still read apart at a glance.
_BTN_FACE = _p["surface_alt"]
_BTN_FACE_HOVER = _p["selected"]
_BTN_FACE_PRESSED = _p["surface"]
_BTN_EDGE = _p["text_dim"]
_BTN_EDGE_HOVER = _p["accent"]
_BTN_FACE_DISABLED = _p["disabled_bg"]
_BTN_TEXT_DISABLED = _p["disabled_text"]
_BTN_DANGER_EDGE = _p.get("danger", _ERROR)
_BTN_WARNING_EDGE = _p.get("warning", _WARNING)


def _btn_style(
    edge: str,
    *,
    face: str | None = None,
    face_hover: str | None = None,
    face_pressed: str | None = None,
    fg: str | None = None,
    padding: str = "5px 14px",
    radius: str = "5px",
    font_size: str = f"{TYPE_BUTTON}px",
) -> str:
    """Build a classic (light face + thin edge) QPushButton stylesheet."""
    face = face or _BTN_FACE
    face_hover = face_hover or _BTN_FACE_HOVER
    face_pressed = face_pressed or _BTN_FACE_PRESSED
    return (
        "QPushButton {"
        f"  background-color: {face}; color: {fg or _TEXT};"
        f"  border: 1px solid {edge}; border-radius: {radius};"
        f"  padding: {padding}; font-weight: bold;"
        f"  font-size: {font_size}; font-family: {FONT_FAMILY};"
        "}"
        "QPushButton:hover {"
        f"  background-color: {face_hover}; border: 1px solid {edge};"
        "}"
        "QPushButton:pressed {"
        f"  background-color: {face_pressed}; border: 1px solid {edge};"
        "}"
        "QPushButton:disabled {"
        f"  background-color: {_BTN_FACE_DISABLED};"
        f"  color: {_BTN_TEXT_DISABLED}; border: 1px solid {_BTN_EDGE};"
        "}"
    )


# Primary action â€” blue edge (Save Sale, New Sale).
_BTN_SAVE = _btn_style(_p["accent"])
# Neutral action (Cancel, Edit, Print / PDF).
_BTN_SECONDARY = _btn_style(_BTN_EDGE)
# Destructive action â€” red edge (the right-panel Delete button).
_BTN_DANGER = _btn_style(_BTN_DANGER_EDGE, padding="3px 8px", radius="4px")
# Compact primary (the "+ Add" button in the entry row).
_BTN_GREEN_SM = _btn_style(_p["accent"], padding="4px 10px", radius="4px")
# Table row action (per-row Delete inside the Bill Items "Del" column).
# A quiet red edge on the light surface: it reads as a control inside a
# table cell rather than as a standalone button competing with the row.
# Sized at TYPE_BUTTON (14 px) because the button is pinned to the 26 px
# table row action box; the caption still reads as bold red-on-light and is
# not part of the main action hierarchy.
_BTN_ROW_ACTION = (
    "QPushButton {"
    f"  background-color: {_p['surface_alt']}; color: {_BTN_DANGER_EDGE};"
    f"  border: 1px solid {_BTN_DANGER_EDGE}; border-radius: 3px;"
    f"  padding: 0px 0px; font-size: 16px; font-weight: bold;"
    f"  font-family: {FONT_FAMILY};"
    "}"
    "QPushButton:hover {"
    f"  background-color: {_p['selected']}; border: 1px solid {_BTN_DANGER_EDGE};"
    "}"
    "QPushButton:pressed {"
    f"  background-color: {_p['surface']}; border: 1px solid {_BTN_DANGER_EDGE};"
    "}"
    "QPushButton:disabled {"
    f"  background-color: {_p['disabled_bg']}; color: {_p['disabled_text']};"
    f"  border: 1px solid {_p['border']};"
    "}"
)

# ── Caption / label typography ────────────────────────────────────────
# Captions are black and bold: a classic desktop form reads its field
# captions, and grey captions were the single biggest cause of the "washed
# out" look.  ``_LABEL_DIM`` is reserved for genuinely secondary notes
# (hints, paper size) that must not compete with the data.
_LABEL_STYLE = (
    f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
    f"font-family: {FONT_FAMILY}; background: transparent;"
)
_LABEL_DIM = (
    f"color: {_TEXT_DIM}; font-size: {TYPE_HINT}px;"
    f"font-family: {FONT_FAMILY}; background: transparent;"
)
# Field captions (entry bar, totals, metadata strip): black, bold, 11 px.
_CAPTION_STYLE = (
    f"color: {_TEXT}; font-size: {TYPE_HINT}px; font-weight: bold;"
    f"font-family: {FONT_FAMILY}; background: transparent;"
)
# Captions of the item entry row only.  One step up from the other captions
# (12 px ~= 9 pt, the readable end of the 9-10 pt the row is specified at),
# so the row's twelve captions stay legible without enlarging the screen.
# Scoped to the entry bar so no other screen or strip changes with it.
_ENTRY_CAPTION_STYLE = (
    f"color: {_TEXT}; font-size: 12px; font-weight: bold;"
    f"font-family: {FONT_FAMILY}; background: transparent;"
)
_HEADER_LABEL = (
    f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
    f"font-family: {FONT_FAMILY}; background: transparent;"
)

# ── Item entry bar metrics ─────────────────────────────────────────────
# One compact row shared by all twelve controls.  Every control uses the
# same box height so the bar reads as a single instrument strip instead of
# a row of mismatched boxes, and the label width is measured from the real
# font (capped) so labels stay on the LEFT of each field without squeezing
# Batch / Exp / MRP / Amt at 1366x768 or 1920x1080.
_ENTRY_BAR_HEIGHT = 40          # label + control box, one straight row (unchanged)
_ENTRY_TWO_ROW_HEIGHT = 86      # legacy two-lane height (unused: bar is single-row)
_ENTRY_ADD_WIDTH = 70           # compact "+ Add": inside the 70-90 px target
_ENTRY_CAPTION_SIZE = 12        # crisp left caption size inside the 40 px single row

_ENTRY_LABEL_GAP = 1            # compact gap between left caption and field
_ENTRY_LABEL_MAX_WIDTH = 42     # longest left caption + gap

_ENTRY_GROUP_GAP = 2
_ENTRY_ITEM_BATCH_GAP = 4

# Proportional field shares matching owner targets across the 10 flexible fields
# (alongside CNo ~5% and + Add fixed right button ~5%, summing to 100% of bar).
_ENTRY_PROPORTIONS = {
    "item_combo": 24,
    "batch_combo": 12,
    "pack_edit": 5,
    "location_edit": 6,
    "expiry_edit": 10,
    "mrp_edit": 8,
    "stock_edit": 6,
    "qty_edit": 5,
    "discount_edit": 6,
    "amount_edit": 8,
}
_ENTRY_MAX_WIDTHS = {
    "item_combo": 320,          # never turns into an oversized banner
    "batch_combo": 240,
    "pack_edit": 96,
    "location_edit": 120,
    "expiry_edit": 170,
    "mrp_edit": 110,
    "stock_edit": 105,
    "qty_edit": 88,
    "discount_edit": 100,
    "amount_edit": 110,
}
_ENTRY_PREFERRED_WIDTHS = dict(_ENTRY_MAX_WIDTHS)
_ENTRY_FLOOR_WIDTHS = {
    "item_combo": 138,
    "batch_combo": 112,         # fits full batch number even at 1366x768
    "pack_edit": 44,
    "location_edit": 44,
    "expiry_edit": 78,          # fits full "2029-02-28" date even at 1366x768
    "mrp_edit": 55,             # fits full MRP digits even at 1366x768
    "stock_edit": 44,
    "qty_edit": 44,
    "discount_edit": 44,
    "amount_edit": 61,          # fits full line amount even at 1366x768
}
_ENTRY_MIN_DRAWABLE = 30
_ENTRY_MIN_BAR_WIDTH = 420

_ENTRY_BATCH_CHROME = 3 + 3 + 16 + 2
_ENTRY_BATCH_MIN_WIDTH = 112   # matches _ENTRY_FLOOR_WIDTHS["batch_combo"]
_ENTRY_BATCH_MAX_WIDTH = 190

# â”€â”€ Bottom billing block metrics â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# The Sale Header strip and the totals/action footer together form the
# fixed bottom billing section (~98 px), and both rows inside the strip use
# one shared box height so nothing is squeezed or clipped.
_METADATA_STRIP_HEIGHT = 62    # Bill No / Date / Time / Type + Customer row
_METADATA_CONTROL_HEIGHT = 30  # shared box height for every metadata control
_TOTALS_FOOTER_HEIGHT = 70     # totals + Save / Cancel (taller footer)
_TOTALS_CONTROL_HEIGHT = 30    # shared box height for footer totals
_ACTION_BUTTON_HEIGHT = 38     # Save Sale / Cancel
_BILL_ROW_HEIGHT = 34          # Bill Items body row height (14 px text)
_BILL_HEADER_HEIGHT = 38       # header band is slightly taller than a row
_BILL_DELETE_WIDTH = 30        # compact x action (30x26) inside the Del column
_BILL_DELETE_HEIGHT = 26

# Bill Items columns meeting content ranges. Item Name is the only section
# that stretches (it owns the spare viewport width); Batch 140-160 and
# Amount 90-110 stay at their compact bases so they can never re-expand.
# Pack 60-75, Loc 90-120, Expiry 105-115, MRP fits 341.34,
# Qty/Disc/Del compact readable.
_BILL_COLUMN_WIDTHS = (40, 295, 75, 115, 155, 110, 100, 55, 82, 105, 60)
_BILL_CENTERED_COLUMNS = (0, 10)
_BILL_RIGHT_COLUMNS = (6, 7, 8, 9)

def _group_box_style(p: dict | None = None) -> str:
    """QGroupBox style built from a palette (live palette by default).

    The box is opaque in the workspace ``bg`` with the title cut out in the
    same ``bg``: without an explicit background the interior stays
    transparent and shows the backing store (a solid black rectangle in Day
    Mode after a Night -> Day switch, or a washed-out frame in Night Mode).
    """
    p = p or palette()
    return (
        f"QGroupBox {{"
        f"  background-color: {p['bg']};"
        f"  color: {p['text']}; font-weight: bold; font-size: {TYPE_SECTION_HEADER}px;"
        f"  font-family: {FONT_FAMILY};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  margin-top: 10px; padding-top: 14px;"
        f"}}"
        f"QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 6px;"
        f"  color: {p['text']}; background-color: {p['bg']}; }}"
    )


_GROUP_BOX = _group_box_style(_p)


# ── Live (Day/Night-safe) style builders ──────────────────────────────
# Module-level ``_COMBO_STYLE`` / ``_EDIT_STYLE`` / … constants are snapshots
# baked at import time.  After a Day/Night switch the module is reloaded so
# FUTURE widgets bake fresh colours, but EXISTING widgets keep the stale
# snapshot (dark ``#000000`` backgrounds persisting in Day Mode is the
# reported black rectangle below "Bill Items").  These builders recompute the
# identical structural styles from the LIVE centralized palette, so
# ``refresh_theme()`` can re-apply them in place without losing bill drafts,
# focus, selection or scroll state.  Every colour comes from ``palette()``.
def _fresh_popup(p: dict | None = None) -> dict:
    return _popup_palette(p or palette())


def _fresh_combo_style(p: dict | None = None) -> str:
    p = p or palette()
    pp = _popup_palette(p)
    return (
        f"QComboBox {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: 4px 6px; font-size: {TYPE_INPUT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QComboBox:hover {{ border: 1px solid {p['accent']}; }}"
        + combo_subcontrols(p, width=22)
        + f"QComboBox QAbstractItemView {{"
        f"  background-color: {pp['bg']}; color: {pp['text']};"
        f"  border: 1px solid {pp['border']}; selection-background-color: {pp['selected']};"
        f"  selection-color: {pp['text']}; outline: 0;"
        f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
        f"}}"
        f"QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 6px; }}"
        f"QComboBox QAbstractItemView::item:selected {{"
        f"  background-color: {pp['selected']}; color: {pp['text']};"
        f"}}"
    )


def _fresh_entry_combo_style(p: dict | None = None) -> str:
    p = p or palette()
    pp = _popup_palette(p)
    return (
        f"QComboBox {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: 4px 3px; font-size: {TYPE_HINT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QComboBox:hover {{ border: 1px solid {p['accent']}; }}"
        + combo_subcontrols(p, width=16)
        + f"QComboBox QAbstractItemView {{"
        f"  background-color: {pp['bg']}; color: {pp['text']};"
        f"  border: 1px solid {pp['border']};"
        f"  selection-background-color: {pp['selected']};"
        f"  selection-color: {pp['text']}; outline: 0;"
        f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
        f"}}"
        f"QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 6px; }}"
        f"QComboBox QAbstractItemView::item:selected {{"
        f"  background-color: {pp['selected']}; color: {pp['text']};"
        f"}}"
    )


def _fresh_entry_edit_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QLineEdit {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: 4px 3px; font-size: {TYPE_HINT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QLineEdit:focus {{ border: 1px solid {p['accent']}; }}"
    )


def _fresh_edit_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QLineEdit {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: 4px 6px; font-size: {TYPE_INPUT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QLineEdit:focus {{ border: 1px solid {p['accent']}; }}"
    )


def _fresh_date_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QDateEdit {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: 4px 6px; font-size: {TYPE_INPUT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QDateEdit:focus {{ border: 1px solid {p['accent']}; }}"
        # Shared calendar chevron (ui.theme.date_subcontrols) — never
        # `image: none`, which hid the icon on every date field.
        + date_subcontrols(p, width=22)
    )


def _fresh_compact_edit_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QLineEdit {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: {_COMPACT_PADDING}; font-size: {TYPE_INPUT_COMPACT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QLineEdit:focus {{ border: 1px solid {p['accent']}; }}"
    )


def _fresh_compact_combo_style(p: dict | None = None) -> str:
    p = p or palette()
    pp = _popup_palette(p)
    return (
        f"QComboBox {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: {_COMPACT_PADDING}; font-size: {TYPE_INPUT_COMPACT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QComboBox:hover {{ border: 1px solid {p['accent']}; }}"
        + combo_subcontrols(p, width=18)
        + f"QComboBox QAbstractItemView {{"
        f"  background-color: {pp['bg']}; color: {pp['text']};"
        f"  border: 1px solid {pp['border']}; selection-background-color: {pp['selected']};"
        f"  selection-color: {pp['text']}; outline: 0;"
        f"  font-size: {TYPE_INPUT}px; font-family: {FONT_FAMILY};"
        f"}}"
        f"QComboBox QAbstractItemView::item {{ min-height: 24px; padding: 2px 6px; }}"
        f"QComboBox QAbstractItemView::item:selected {{"
        f"  background-color: {pp['selected']}; color: {pp['text']};"
        f"}}"
    )


def _fresh_compact_date_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QDateEdit {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; border-radius: 2px;"
        f"  padding: {_COMPACT_PADDING}; font-size: {TYPE_INPUT_COMPACT}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
        f"QDateEdit:focus {{ border: 1px solid {p['accent']}; }}"
        # Shared calendar chevron (ui.theme.date_subcontrols) — never
        # `image: none`, which hid the icon on every date field.
        + date_subcontrols(p, width=18)
    )


def _fresh_btn_style(edge: str, p: dict | None = None, **kwargs) -> str:
    """Fresh classic button (light face + thin edge) from live palette."""
    p = p or palette()
    face = kwargs.get("face") or p["surface_alt"]
    face_hover = kwargs.get("face_hover") or p["selected"]
    face_pressed = kwargs.get("face_pressed") or p["surface"]
    fg = kwargs.get("fg") or p["text"]
    padding = kwargs.get("padding", "5px 14px")
    radius = kwargs.get("radius", "5px")
    font_size = kwargs.get("font_size", f"{TYPE_BUTTON}px")
    return (
        "QPushButton {"
        f"  background-color: {face}; color: {fg};"
        f"  border: 1px solid {edge}; border-radius: {radius};"
        f"  padding: {padding}; font-weight: bold;"
        f"  font-size: {font_size}; font-family: {FONT_FAMILY};"
        "}"
        "QPushButton:hover {"
        f"  background-color: {face_hover}; border: 1px solid {edge};"
        "}"
        "QPushButton:pressed {"
        f"  background-color: {face_pressed}; border: 1px solid {edge};"
        "}"
        "QPushButton:disabled {"
        f"  background-color: {p['disabled_bg']};"
        f"  color: {p['disabled_text']}; border: 1px solid {p['text_dim']};"
        "}"
    )


def _fresh_row_action_style(p: dict | None = None) -> str:
    p = p or palette()
    danger = p.get("danger", "#c0392b")
    return (
        "QPushButton {"
        f"  background-color: {p['surface_alt']}; color: {danger};"
        f"  border: 1px solid {danger}; border-radius: 3px;"
        f"  padding: 0px 0px; font-size: 16px; font-weight: bold;"
        f"  font-family: {FONT_FAMILY};"
        "}"
        "QPushButton:hover {"
        f"  background-color: {p['selected']}; border: 1px solid {danger};"
        "}"
        "QPushButton:pressed {"
        f"  background-color: {p['surface']}; border: 1px solid {danger};"
        "}"
        "QPushButton:disabled {"
        f"  background-color: {p['disabled_bg']}; color: {p['disabled_text']};"
        f"  border: 1px solid {p['border']};"
        "}"
    )


def _fresh_completer_popup_style(p: dict | None = None) -> str:
    """Fresh QCompleter popup (top-level QListView) from live palette."""
    p = p or palette()
    pp = _popup_palette(p)
    return (
        f"QAbstractItemView {{ background-color: {pp['bg']}; color: {pp['text']}; "
        f"border: 1px solid {pp['border']}; selection-background-color: {pp['selected']}; "
        f"selection-color: {pp['text']}; font: {TYPE_INPUT}px 'Segoe UI'; outline: 0; }}"
        f"QAbstractItemView::item {{ min-height: 24px; padding: 2px 6px; }}"
        f"QAbstractItemView::item:selected {{ background-color: {pp['selected']}; color: {pp['text']}; }}"
    )


def _fresh_bill_header_style(p: dict | None = None) -> str:
    p = p or palette()
    # 12px == TYPE_TABLE_HEADER (numeric literal so source-typography guards
    # recognise the header floor; runtime value equals the shared scale).
    return (
        f"QHeaderView::section {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: none; border-bottom: 2px solid {p['accent']};"
        f"  padding: 5px 6px; font-weight: bold;"
        f"  font-size: {TYPE_TABLE_HEADER}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
    )


def _fresh_bill_table_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QTableWidget {{"
        f"  background-color: {p['bg']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; gridline-color: {p['border']};"
        f"  font-size: {TYPE_TABLE_DATA}px; font-family: {FONT_FAMILY};"
        f"  selection-background-color: {p['selected']};"
        f"  selection-color: {p['selected_text']};"
        f"}}"
        f"QTableWidget::item {{ padding: 3px 6px; }}"
    )


def _fresh_history_header_style(p: dict | None = None) -> str:
    p = p or palette()
    # 12px == TYPE_TABLE_HEADER (numeric literal for source-typography guards).
    return (
        f"QHeaderView::section {{"
        f"  background-color: {p['surface']}; color: {p['text']};"
        f"  border: none; border-bottom: 2px solid {p['accent']};"
        f"  padding: 5px 6px; font-weight: bold;"
        f"  font-size: {TYPE_TABLE_HEADER}px;"
        f"  font-family: {FONT_FAMILY};"
        f"}}"
    )


def _fresh_history_table_style(p: dict | None = None) -> str:
    p = p or palette()
    return (
        f"QTableWidget {{"
        f"  background-color: {p['bg']}; color: {p['text']};"
        f"  border: 1px solid {p['border']}; gridline-color: {p['border']};"
        f"  font-size: {TYPE_TABLE_DATA}px; font-family: {FONT_FAMILY};"
        f"  selection-background-color: {p['accent']};"
        f"  selection-color: white;"
        f"}}"
        f"QTableWidget::item {{ padding: 3px 5px; }}"
    )


def _fresh_radio_style(p: dict | None = None) -> str:
    """Item Wise / Bill Wise radios: text plus the live indicator glyph.

    The previous version set only ``width``/``height`` on the indicator.
    Naming the ``::indicator`` sub-control is enough to stop Qt drawing the
    native radio dot, so a checked mode looked exactly like an unchecked
    one — and in Night Mode both were a black square.

    The button itself stays borderless (no outer rectangle around the
    indicator + label in any state); only the small circular ::indicator
    carries a border + dot, so checked stays unmistakable in Day and Night
    Mode.
    """
    p = p or palette()
    return (
        f"QRadioButton {{ color: {p['text']}; font-size: {TYPE_FORM_LABEL}px;"
        f"  background: transparent; border: none; outline: none;"
        f"  spacing: 5px; font-family: {FONT_FAMILY}; }}"
        "QRadioButton:focus { background: transparent;"
        "  border: none; outline: none; }"
        "QRadioButton:hover { background: transparent; border: none; }"
        + indicator_style(checkbox=False)
    )


def _refresh_completer_popup(combo) -> None:
    """Re-apply the live popup colours to a _KeyboardCombo's list."""
    try:
        completer = combo.completer()
        popup = completer.popup() if completer is not None else None
        if popup is not None:
            popup.setStyleSheet(_fresh_completer_popup_style())
            popup.update()
    except Exception:
        pass


def _fresh_button_for_text(text: str, p: dict) -> str | None:
    """Fresh button style for a Counter Sale caption (None if unknown).

    Button texts in this screen are fixed, so the caption identifies the
    variant without guessing from stale hex values (dark ``#141414`` faces
    persisting in Day Mode is a black-rectangle source).  Every colour comes
    from the live palette.
    """
    t = (text or "").strip()
    if t in ("Save Sale", "New Sale"):
        return _fresh_btn_style(p["accent"], p)
    if t == "+ Add":
        return _fresh_btn_style(p["accent"], p, padding="4px 10px", radius="4px")
    if t == "Delete":
        # Panel Delete (full-width) vs row Delete (56x22, 11 px) share the
        # caption; the caller distinguishes by size via cs_btn_kind.
        return None
    if t in ("Cancel", "Edit", "Print", "Reprint", "Print / PDF", "All Dates", "Refresh",
             "Sales History", "Patient Bill History"):
        return _fresh_btn_style(p["text_dim"], p)
    return None


def refresh_cs_tree(root) -> int:
    """In-place Day/Night refresh for Counter Sale widget subtrees.

    Re-applies live centralized colours to group boxes, tables + headers,
    combos/edits/dates (via ``cs_style`` tags), completer popups, buttons
    (via fixed captions) and transparent labels — preserving layout, focus,
    selection, drafts and scroll state.  Returns widgets updated.
    """
    try:
        from PySide6.QtWidgets import (
            QComboBox, QDateEdit, QGroupBox, QLabel, QLineEdit,
            QPushButton, QTableWidget, QWidget,
        )
    except Exception:
        return 0
    try:
        p = palette()
    except Exception:
        return 0
    updated = 0
    try:
        widgets = [root] + list(root.findChildren(QWidget))
    except Exception:
        return 0
    # Known text/dim hexes across BOTH modes to infer label roles.
    try:
        from ui.theme import _PALETTES as _PALS
        text_hexes = {str(_PALS[m].get("text", "")).lower() for m in _PALS}
        dim_hexes = {str(_PALS[m].get("text_dim", "")).lower() for m in _PALS}
    except Exception:
        text_hexes, dim_hexes = set(), set()
    for w in widgets:
        try:
            if isinstance(w, QGroupBox):
                w.setStyleSheet(_group_box_style(p))
                updated += 1
                continue
            if isinstance(w, _KeyboardCombo):
                try:
                    w.refresh_theme()
                except Exception:
                    _refresh_completer_popup(w)
                updated += 1
                continue
            if isinstance(w, QComboBox):
                try:
                    kind = w.property("cs_style")
                except Exception:
                    kind = None
                ss = w.styleSheet() if hasattr(w, "styleSheet") else ""
                try:
                    if kind == "compact_combo" or "2px 5px" in ss:
                        w.setStyleSheet(_fresh_compact_combo_style(p))
                    elif kind == "entry_combo":
                        w.setStyleSheet(_fresh_entry_combo_style(p))
                    elif "QComboBox" in ss:
                        w.setStyleSheet(_fresh_combo_style(p))
                    else:
                        continue
                    updated += 1
                except Exception:
                    pass
                _refresh_completer_popup(w)
                continue
            if isinstance(w, QLineEdit):
                # Skip combo-internal line edits (transparent, borderless).
                try:
                    parent = w.parent()
                    from PySide6.QtWidgets import QComboBox as _CB
                    if parent is not None and isinstance(parent, _CB):
                        continue
                except Exception:
                    pass
                try:
                    kind = w.property("cs_style")
                except Exception:
                    kind = None
                ss = w.styleSheet() if hasattr(w, "styleSheet") else ""
                try:
                    if kind == "compact_edit" or "2px 5px" in ss:
                        w.setStyleSheet(_fresh_compact_edit_style(p))
                    elif kind == "entry_edit":
                        w.setStyleSheet(_fresh_entry_edit_style(p))
                    elif "QLineEdit" in ss:
                        w.setStyleSheet(_fresh_edit_style(p))
                    else:
                        continue
                    updated += 1
                except Exception:
                    pass
                continue
            if isinstance(w, QDateEdit):
                try:
                    kind = w.property("cs_style")
                except Exception:
                    kind = None
                ss = w.styleSheet() if hasattr(w, "styleSheet") else ""
                try:
                    if kind == "compact_date" or "2px 5px" in ss:
                        w.setStyleSheet(_fresh_compact_date_style(p))
                    elif "QDateEdit" in ss:
                        w.setStyleSheet(_fresh_date_style(p))
                    else:
                        continue
                    updated += 1
                except Exception:
                    pass
                continue
            if isinstance(w, QPushButton):
                try:
                    kind = w.property("cs_btn_kind")
                except Exception:
                    kind = None
                txt = w.text() if hasattr(w, "text") else ""
                ss = w.styleSheet() if hasattr(w, "styleSheet") else ""
                if "QPushButton" not in ss:
                    continue
                try:
                    if kind == "row_delete" or (
                        txt.strip() == "Delete"
                        and w.maximumWidth() <= 60
                        and "11px" in ss
                    ):
                        w.setStyleSheet(_fresh_row_action_style(p))
                        updated += 1
                    elif txt.strip() == "Delete":
                        w.setStyleSheet(_fresh_btn_style(p.get("danger", "#c0392b"), p,
                                                         padding="3px 8px", radius="4px"))
                        updated += 1
                    else:
                        fresh = _fresh_button_for_text(txt, p)
                        if fresh is not None:
                            w.setStyleSheet(fresh)
                            updated += 1
                except Exception:
                    pass
                continue
            if isinstance(w, QLabel):
                ss = w.styleSheet() if hasattr(w, "styleSheet") else ""
                if not ss or "background: transparent" not in ss:
                    continue
                # Preserve size/weight; only the colour role refreshes.
                import re as _re
                m = _re.search(r"color:\s*(#[0-9a-fA-F]{6}|white|black)", ss)
                if not m:
                    continue
                col = m.group(1).lower()
                try:
                    if col in dim_hexes:
                        new_col = p["text_dim"]
                    elif col in text_hexes or col in ("#000000", "#ffffff", "black", "white"):
                        # White/black alone is ambiguous; transparent labels
                        # in this screen are always text or dim.  Dim labels
                        # declare 11 px without bold in _LABEL_DIM; bold 11 px
                        # captions are text.  Fall back to text.
                        if "font-size: 12px" in ss and "font-weight: bold" not in ss:
                            new_col = p["text_dim"]
                        else:
                            new_col = p["text"]
                    else:
                        # Danger/warning accents (red/amber) are identical in
                        # both modes — leave them.
                        continue
                    new_ss = ss[:m.start()] + f"color: {new_col}" + ss[m.end():]
                    # Radio buttons are handled via _fresh_radio_style.
                    w.setStyleSheet(new_ss)
                    updated += 1
                except Exception:
                    pass
                continue
        except Exception:
            continue
    # Tables + headers via stored structure (bill vs history by header text).
    for w in widgets:
        try:
            if isinstance(w, QTableWidget):
                try:
                    headers = [
                        w.horizontalHeaderItem(c).text()
                        if w.horizontalHeaderItem(c) is not None else ""
                        for c in range(w.columnCount())
                    ]
                except Exception:
                    headers = []
                is_bill = "Del" in headers or "Item Name" in headers and "Disc Amt" in headers and len(headers) == 11
                try:
                    if is_bill:
                        w.setStyleSheet(_fresh_bill_table_style(p))
                        hv = w.horizontalHeader()
                        hv.setStyleSheet(_fresh_bill_header_style(p))
                    else:
                        w.setStyleSheet(_fresh_history_table_style(p))
                        hv = w.horizontalHeader()
                        hv.setStyleSheet(_fresh_history_header_style(p))
                    updated += 1
                except Exception:
                    pass
        except Exception:
            continue
    # Radio indicators follow text; ensure transparent bg (no black box).
    for w in widgets:
        try:
            from PySide6.QtWidgets import QRadioButton
            if isinstance(w, QRadioButton):
                w.setStyleSheet(_fresh_radio_style(p))
                updated += 1
        except Exception:
            continue
    # Plain container chrome (header strip, history filter bar, the
    # right-side Bill / Current Bill panel) is styled from baked module
    # constants and is reached by none of the branches above — without this
    # it kept the Day Mode light-blue surface in Night Mode.
    try:
        updated += refresh_containers(root)
    except Exception:
        pass
    return updated


# Keep transient Qt widgets alive long enough for their Python wrappers to
# remain usable during tests and when a page is re-created without an explicit
# parent.  This prevents PySide from deleting the underlying C++ object while
# the Python code still holds a reference to the widget.
_LIVE_WIDGETS: list[object] = []


def _keep_alive(widget: object) -> None:
    _LIVE_WIDGETS.append(widget)


def _safe_float(text: str, default: float = 0.0) -> float:
    try:
        return float(text.strip()) if text.strip() else default
    except ValueError:
        return default


def _d(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _round2(value) -> float:
    return float(_d(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _compute_bill_round_off(unrounded_net: float | Decimal) -> tuple[float, float]:
    """Calculate nearest whole rupee payable and round-off adjustment.

    Uses Decimal ROUND_HALF_UP so that:
      100.16 -> round-off -0.16 -> payable 100.00
      100.49 -> round-off -0.49 -> payable 100.00
      100.50 -> round-off +0.50 -> payable 101.00
      137.16 -> round-off -0.16 -> payable 137.00
      11.25  -> round-off -0.25 -> payable 11.00

    Returns:
      (round_off, final_payable)
    """
    d_net = _d(unrounded_net).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    d_rounded = d_net.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    d_round_off = d_rounded - d_net
    return float(d_round_off), float(d_rounded)


def _mark_cs(widget, kind: str) -> None:
    """Tag a Counter Sale widget with its style kind for refresh_theme()."""
    try:
        widget.setProperty("cs_style", kind)
    except Exception:
        pass


def _make_edit(placeholder: str = "", width: int | None = None) -> QLineEdit:
    e = QLineEdit()
    e.setPlaceholderText(placeholder)
    e.setStyleSheet(_EDIT_STYLE)
    _mark_cs(e, "edit")
    e.setFont(readable_font(TYPE_INPUT))
    if width:
        e.setMaximumWidth(width)
    return e


def _make_compact_edit(placeholder: str = "", *,
                       height: int = _TOTALS_CONTROL_HEIGHT) -> QLineEdit:
    """Shorter-boxed line edit for the fixed bottom billing block."""
    e = QLineEdit()
    e.setPlaceholderText(placeholder)
    e.setStyleSheet(_COMPACT_EDIT_STYLE)
    _mark_cs(e, "compact_edit")
    e.setFont(readable_font(TYPE_INPUT_COMPACT))
    e.setFixedHeight(height)
    return e


def _make_compact_combo() -> QComboBox:
    """Shorter-boxed combo for the fixed bottom billing block.

    Built on ``_KeyboardCombo`` so the popup styling and keyboard contract
    stay identical to the entry bar; only the box height differs.
    """
    c = _KeyboardCombo()
    c.setStyleSheet(_COMPACT_COMBO_STYLE)
    _mark_cs(c, "compact_combo")
    c.setFixedHeight(_METADATA_CONTROL_HEIGHT)
    c.lineEdit().setFixedHeight(_METADATA_CONTROL_HEIGHT - 2)
    _keep_alive(c)
    return c


PREFIX = "+91 "
PREFIX_LEN = len(PREFIX)  # 4


class MobileNumberLineEdit(QLineEdit):
    """Line edit with fixed '+91 ' Indian country code prefix for 10-digit mobile."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(_EDIT_STYLE)
        _mark_cs(self, "edit")
        self.setFont(readable_font(TYPE_INPUT))
        self.setText(PREFIX)
        self.setPlaceholderText("+91 9876543210")

    def get_digits(self) -> str:
        raw = self.text()
        if raw.startswith(PREFIX):
            digits = "".join(c for c in raw[PREFIX_LEN:] if c.isdigit())
        else:
            digits = "".join(c for c in raw if c.isdigit())
            if digits.startswith("91") and len(digits) > 10:
                digits = digits[2:]
        return digits[:10]

    def set_mobile_number(self, val: str):
        if not val:
            self.setText(PREFIX)
            return
        cleaned = "".join(c for c in str(val) if c.isdigit())
        if cleaned.startswith("91") and len(cleaned) == 12:
            cleaned = cleaned[2:]
        elif cleaned.startswith("0") and len(cleaned) == 11:
            cleaned = cleaned[1:]
        digits = cleaned[:10]
        self.setText(f"{PREFIX}{digits}" if digits else PREFIX)

    def clean_mobile_for_db(self) -> str:
        digits = self.get_digits()
        return f"+91 {digits}" if digits else ""

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        text = event.text()

        # Select all (Ctrl+A)
        if event.matches(QKeySequence.SelectAll):
            super().keyPressEvent(event)
            return

        # Copy (Ctrl+C)
        if event.matches(QKeySequence.Copy):
            super().keyPressEvent(event)
            return

        # Paste (Ctrl+V)
        if event.matches(QKeySequence.Paste):
            clipboard = QApplication.clipboard().text()
            self._paste_digits(clipboard)
            return

        # Navigation / action keys
        if key in (
            Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down,
            Qt.Key_Home, Qt.Key_End, Qt.Key_Tab, Qt.Key_Backtab,
            Qt.Key_Return, Qt.Key_Enter, Qt.Key_Escape,
        ):
            super().keyPressEvent(event)
            if self.cursorPosition() < PREFIX_LEN:
                self.setCursorPosition(PREFIX_LEN)
            return

        # Backspace handling
        if key == Qt.Key_Backspace:
            if self.hasSelectedText():
                start = self.selectionStart()
                if start < PREFIX_LEN:
                    self.deselect()
                    self.setText(PREFIX)
                    self.setCursorPosition(PREFIX_LEN)
                    return
            elif self.cursorPosition() <= PREFIX_LEN:
                return
            super().keyPressEvent(event)
            self._ensure_prefix()
            return

        # Delete handling
        if key == Qt.Key_Delete:
            if self.hasSelectedText():
                start = self.selectionStart()
                if start < PREFIX_LEN:
                    self.deselect()
                    self.setText(PREFIX)
                    self.setCursorPosition(PREFIX_LEN)
                    return
            elif self.cursorPosition() < PREFIX_LEN:
                self.setCursorPosition(PREFIX_LEN)
                return
            super().keyPressEvent(event)
            self._ensure_prefix()
            return

        # Regular typing: digits only
        if text and text.isdigit():
            if self.hasSelectedText():
                start = self.selectionStart()
                if start < PREFIX_LEN:
                    self.deselect()
                    self.set_mobile_number(text)
                    self.setCursorPosition(len(self.text()))
                    return
            current_digits = self.get_digits()
            if len(current_digits) >= 10 and not self.hasSelectedText():
                return
            if self.cursorPosition() < PREFIX_LEN:
                self.setCursorPosition(PREFIX_LEN)
            super().keyPressEvent(event)
            self._ensure_prefix()
            return

        # Block any non-digit typing
        event.ignore()

    def _ensure_prefix(self):
        curr = self.text()
        if not curr.startswith(PREFIX):
            digits = "".join(c for c in curr if c.isdigit())
            if digits.startswith("91") and len(digits) > 10:
                digits = digits[2:]
            self.setText(f"{PREFIX}{digits[:10]}")
            self.setCursorPosition(len(self.text()))

    def _paste_digits(self, text: str):
        cleaned = "".join(c for c in str(text or "") if c.isdigit())
        if cleaned.startswith("91") and len(cleaned) == 12:
            cleaned = cleaned[2:]
        elif cleaned.startswith("0") and len(cleaned) == 11:
            cleaned = cleaned[1:]
        self.set_mobile_number(cleaned)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if self.cursorPosition() < PREFIX_LEN:
            self.setCursorPosition(PREFIX_LEN)




def _make_compact_date() -> QDateEdit:
    d = QDateEdit()
    d.setCalendarPopup(True)
    d.setStyleSheet(_COMPACT_DATE_STYLE)
    _mark_cs(d, "compact_date")
    d.setFixedHeight(_METADATA_CONTROL_HEIGHT)
    return d


class _KeyboardCombo(QComboBox):
    """Editable combo with a local, predictable completion keyboard contract."""

    completionAccepted = Signal()

    def __init__(self, filter_mode: Qt.MatchFlag = Qt.MatchStartsWith):
        super().__init__()
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setFocusPolicy(Qt.StrongFocus)
        completer = self.completer()
        if not isinstance(completer, QCompleter):
            completer = QCompleter(self.model(), self)
            self.setCompleter(completer)
        if isinstance(completer, QCompleter):
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(filter_mode)
            completer.setCompletionMode(QCompleter.PopupCompletion)
            completer.setMaxVisibleItems(10)
            if completer.popup():
                completer.popup().setFocusPolicy(Qt.NoFocus)
                completer.popup().setSelectionMode(QAbstractItemView.SingleSelection)
                completer.popup().setStyleSheet(_fresh_completer_popup_style())
        _mark_cs(self, "combo")
        self.setFocusPolicy(Qt.StrongFocus)
        self._show_all_on_click = False
        self.lineEdit().installEventFilter(self)
        # An editable QComboBox redirects keyboard focus to the combo itself
        # (the line edit's focus proxy), so a physical keyboard sends its key
        # events to *this* widget, not to the line edit.  Filtering both
        # targets keeps one predictable keyboard contract: completer keys are
        # handled by this class whether they arrive on the combo, on its line
        # edit, or on the completion popup.
        self.installEventFilter(self)
        completer.popup().installEventFilter(self)
        completer.activated[QModelIndex].connect(self._on_activated_index)
        completer.activated[str].connect(self._on_activated)

    def _resolve_unique_text_index(self, text: str) -> tuple[int, bool]:
        """Return (index, is_ambiguous) for text against combo entries."""
        clean = (text or "").strip().casefold()
        if not clean:
            return (-1, False)
        exact_hits: list[int] = []
        base_hits: list[int] = []
        for i in range(self.count()):
            t = self.itemText(i).strip()
            t_fold = t.casefold()
            b_no = t.split(" | ")[0].strip().casefold() if " | " in t else t_fold
            if clean in (t_fold, b_no):
                exact_hits.append(i)
            elif "(" in t_fold:
                base = t_fold.rsplit("(", 1)[0].strip()
                if base == clean:
                    base_hits.append(i)
        if len(exact_hits) == 1:
            return (exact_hits[0], False)
        if len(exact_hits) > 1:
            return (-1, True)
        if len(base_hits) == 1:
            return (base_hits[0], False)
        if len(base_hits) > 1:
            return (-1, True)
        return (-1, False)

    def findText(self, text: str, flags: Qt.MatchFlag = Qt.MatchExactly) -> int:
        idx = super().findText(text, flags)
        if idx >= 0:
            return idx
        matched_idx, _is_ambig = self._resolve_unique_text_index(text)
        return matched_idx

    def _on_activated_index(self, index: QModelIndex):
        if index.isValid():
            user_data = index.data(Qt.UserRole)
            if user_data is not None:
                data_idx = self.findData(user_data)
                if isinstance(user_data, PatientOption):
                    if data_idx >= 0:
                        self.blockSignals(True)
                        self.setCurrentIndex(data_idx)
                        self.blockSignals(False)
                    self.setEditText(user_data.name)
                    self._selected_item_data = user_data
                    self.completionAccepted.emit()
                    try:
                        self.completer().popup().hide()
                        self._restore_owner_activation()
                    except Exception:
                        pass
                    return
                elif data_idx >= 0:
                    self.setCurrentIndex(data_idx)
                    self.completionAccepted.emit()
                    try:
                        self.completer().popup().hide()
                        self._restore_owner_activation()
                    except Exception:
                        pass
                    return
        display = index.data(Qt.DisplayRole)
        if display is not None:
            self._on_activated(str(display))

    def set_completion_model(self, model, role=Qt.DisplayRole, filter_mode=None):
        self.completer().setModel(model)
        self.completer().setCompletionRole(role)
        if filter_mode is not None:
            self.completer().setFilterMode(filter_mode)

    def show_all_completions_on_click(self, enabled=True):
        self._show_all_on_click = enabled

    def isReadOnly(self) -> bool:
        """Read-only state of the editable text (the QLineEdit contract).

        Auto-filled entry fields are read-only line edits while the searchable
        ones are editable combos; reporting one uniform flag keeps every
        entry-bar field checkable the same way.
        """
        line_edit = self.lineEdit()
        return bool(line_edit is not None and line_edit.isReadOnly())

    def _restore_owner_activation(self) -> None:
        """Hand window activation back to the owner after the list closes.

        The completion list is its own top-level window. When it closes, some
        platforms (notably the offscreen test platform, but also a driver or a
        remote session) leave it as the active window, and focus then cannot
        move inside the page at all - so "Enter on a batch" would never reach
        Qty. Reactivating the owner restores the normal keyboard chain and is
        a no-op when the owner is already active.
        """
        owner = self.window()
        if owner is None:
            return
        active = QApplication.activeWindow()
        if active is not None and active is not owner:
            owner.activateWindow()

    def eventFilter(self, watched, event):
        popup = self.completer().popup()
        if watched is self.lineEdit() and event.type() == QEvent.MouseButtonPress:
            if self._show_all_on_click:
                QTimer.singleShot(0, self._show_completion_popup)
        elif watched is popup and event.type() == QEvent.Show:
            QTimer.singleShot(0, self._position_completion_popup)

        if event.type() != QEvent.KeyPress:
            return super().eventFilter(watched, event)

        key = event.key()
        if watched not in (self, self.lineEdit(), popup):
            return super().eventFilter(watched, event)

        if key in (Qt.Key_Down, Qt.Key_Up):
            if popup.isVisible():
                self._move_popup_selection(1 if key == Qt.Key_Down else -1)
                return True
            # Popup closed: open the list with a row already highlighted so
            # TYPE -> Down -> Enter always lands on a real entry instead of
            # being swallowed by QComboBox's own dropdown handling.
            self._open_popup_from_keyboard(key == Qt.Key_Down)
            return True

        if key in (Qt.Key_Return, Qt.Key_Enter):
            if popup.isVisible():
                self._accept_popup_selection()
                return True
            text = self.currentText().strip()
            if text and self.currentData() is None:
                matched_idx, is_ambig = self._resolve_unique_text_index(text)
                if is_ambig:
                    self._open_popup_from_keyboard(True)
                    return True
                if matched_idx >= 0:
                    self.setCurrentIndex(matched_idx)
            if self.currentData() is not None:
                self.completionAccepted.emit()
            # Always consumed: falling through would let QComboBox swallow
            # Enter instead of advancing the keyboard chain.
            return True

        if key == Qt.Key_Escape:
            popup.hide()
            self._restore_owner_activation()
            self.setFocus()
            return True

        if key == Qt.Key_Tab:
            if popup.isVisible():
                if self._accept_popup_selection():
                    return True
                self.focusNextChild()
                return True
            else:
                text = self.currentText().strip()
                if text and self.currentData() is None:
                    matched_idx, is_ambig = self._resolve_unique_text_index(text)
                    if is_ambig:
                        self._open_popup_from_keyboard(True)
                        return True
                    if matched_idx >= 0:
                        self.setCurrentIndex(matched_idx)
                if text and self.currentData() is not None:
                    self.completionAccepted.emit()
                if self.hasFocus() or (self.lineEdit() and self.lineEdit().hasFocus()):
                    self.focusNextChild()
                return True

        return super().eventFilter(watched, event)

    def _completion_source_has_data(self) -> bool:
        """True when the completion source stores a role value per row.

        Placeholder rows (``-- Select --``, ``-- Select Batch --``,
        ``No products found``) store ``None`` in ``Qt.UserRole`` and are
        never selectable.  Plain choice lists (sale type) never store a role
        value, so every row of those counts as selectable.
        """
        model = self.completer().model()
        if model is None:
            return False
        for row in range(model.rowCount()):
            if model.index(row, 0).data(Qt.UserRole) is not None:
                return True
        return False

    def _selectable_index(self, start: int, step: int):
        """Walk the completion rows from ``start`` for a selectable one."""
        completer = self.completer()
        count = completer.completionCount()
        row = start
        while 0 <= row < count:
            index = completer.completionModel().index(row, 0)
            if index.data(Qt.UserRole) is not None:
                return index
            row += step
        if count and not self._completion_source_has_data():
            row = min(max(start, 0), count - 1)
            return completer.completionModel().index(row, 0)
        return QModelIndex()

    def _highlight_row(self, index) -> bool:
        if not index.isValid():
            return False
        popup = self.completer().popup()
        popup.setCurrentIndex(index)
        popup.scrollTo(index)
        return True

    def _move_popup_selection(self, step: int) -> bool:
        row = self.completer().popup().currentIndex().row()
        if row < 0:
            start = 0 if step > 0 else self.completer().completionCount() - 1
        else:
            start = row + step
        return self._highlight_row(self._selectable_index(start, step))

    def _open_popup_from_keyboard(self, from_top: bool) -> None:
        """Open the completion list from the keyboard with a row selected."""
        text = self.currentText()
        # An exact entry match would only filter the list down to itself;
        # listing every row keeps Down useful after a previous selection.
        if text and self.findText(text, Qt.MatchFixedString) >= 0:
            text = ""
        completer = self.completer()
        completer.setCompletionPrefix(text)
        if completer.completionCount() == 0:
            return
        completer.complete()
        self._position_completion_popup()
        if not completer.popup().isVisible():
            return
        start = 0 if from_top else completer.completionCount() - 1
        step = 1 if from_top else -1
        self._highlight_row(self._selectable_index(start, step))

    def _show_completion_popup(self):
        self.completer().setCompletionPrefix("")
        self.completer().complete()
        self._position_completion_popup()

    def _position_completion_popup(self):
        popup = self.completer().popup()
        if not popup.isVisible():
            return
        screen = self.screen() or QApplication.primaryScreen()
        bounds = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        count = max(1, self.completer().completionCount())
        row_height = max(24, popup.sizeHintForRow(0))
        height = min(row_height * min(count, 7) + 4, 190)
        width = min(max(self.width(), popup.sizeHintForColumn(0) + 28), bounds.width())
        below = self.mapToGlobal(QPoint(0, self.height())).y() + 2
        x = min(max(bounds.left(), self.mapToGlobal(QPoint(0, 0)).x()),
                bounds.right() - width + 1)
        space_below = bounds.bottom() - below
        top_of_widget = self.mapToGlobal(QPoint(0, 0)).y()
        space_above = top_of_widget - bounds.top()

        if space_below >= height or space_below >= space_above:
            y = below
            height = min(height, max(space_below - 4, 50))
        else:
            y = max(bounds.top() + 2, top_of_widget - height - 2)
            height = min(height, top_of_widget - y - 2)

        popup.setGeometry(x, y, width, max(height, 40))

    def _accept_text(self, text: str):
        index = self.findText(text, Qt.MatchFixedString)
        if index >= 0:
            # Show the row's display label, never its hidden role value (an
            # item id).  Keep signals enabled: currentIndexChanged is what
            # loads the selected item's batches and fills batch details.
            self.setCurrentIndex(index)
            return True
        return False

    def _on_activated(self, text: str):
        if self._accept_text(text):
            self.completionAccepted.emit()
        try:
            self.completer().popup().hide()
            self._restore_owner_activation()
        except Exception:
            pass

    def _accept_popup_selection(self) -> bool:
        completer = self.completer()
        popup = completer.popup()
        index = popup.currentIndex()
        if index.isValid() and index.data(Qt.UserRole) is not None:
            accepted = True
        elif index.isValid() and not self._completion_source_has_data():
            # Plain choice list (sale type): rows carry no role value, so
            # the row the keyboard highlighted is the selection.
            accepted = True
        else:
            # Status rows ("-- Select --", "No products found") are shown in
            # the list but are never selectable; take the first real row.
            index = self._selectable_index(0, 1)
            accepted = index.isValid()
        if accepted:
            display = index.data(Qt.DisplayRole)
            user_data = index.data(Qt.UserRole)
            if user_data is not None:
                data_idx = self.findData(user_data)
                if isinstance(user_data, PatientOption):
                    if data_idx >= 0:
                        self.blockSignals(True)
                        self.setCurrentIndex(data_idx)
                        self.blockSignals(False)
                    self.setEditText(user_data.name)
                    self._selected_item_data = user_data
                elif data_idx >= 0:
                    self.setCurrentIndex(data_idx)
                elif display is not None:
                    self._accept_text(str(display))
            elif display is not None:
                self._accept_text(str(display))
        popup.hide()
        self._restore_owner_activation()
        if accepted:
            self.completionAccepted.emit()
        return accepted

    def close_popup(self) -> None:
        """Close any open completion popup or dropdown."""
        try:
            completer = self.completer()
            if completer is not None:
                popup = completer.popup()
                if popup is not None and popup.isVisible():
                    popup.hide()
        except Exception:
            pass
        try:
            self.hidePopup()
        except Exception:
            pass

    def refresh_theme(self) -> None:
        """Re-apply live Day/Night colours to the combo box + its popup.

        The completer popup is a separate top-level window with an explicit
        stylesheet baked at construction; without this it keeps the stale
        mode's background (black list in Day Mode, white-on-white in Night
        Mode).  The box style is chosen by the ``cs_style`` tag so entry,
        regular and compact combos each keep their own metrics.
        """
        try:
            kind = self.property("cs_style")
        except Exception:
            kind = None
        try:
            p = palette()
            if kind == "compact_combo":
                self.setStyleSheet(_fresh_compact_combo_style(p))
            elif kind == "entry_combo":
                self.setStyleSheet(_fresh_entry_combo_style(p))
            else:
                self.setStyleSheet(_fresh_combo_style(p))
        except Exception:
            pass
        _refresh_completer_popup(self)
        try:
            self.update()
        except Exception:
            pass


def _make_combo(filter_mode: Qt.MatchFlag = Qt.MatchStartsWith) -> QComboBox:
    c = _KeyboardCombo(filter_mode=filter_mode)
    c.setStyleSheet(_COMBO_STYLE)
    _mark_cs(c, "combo")
    _keep_alive(c)
    return c


def _make_date() -> QDateEdit:
    d = QDateEdit()
    d.setCalendarPopup(True)
    d.setStyleSheet(_DATE_STYLE)
    _mark_cs(d, "date")
    return d


# ======================================================================
# Database-backed lookup fields (Sales Bill popup only)
# ======================================================================

# Cap on how many suggestions one lookup shows.  Patient names come from a
# large history table, so the list is a filtered window rather than the whole
# column â€” enough to browse, small enough to stay instant while typing.
_DB_LOOKUP_LIMIT = 60


def _patient_name_options(query: str) -> list[PatientOption]:
    """Distinct patient names already recorded in the database.

    Searches across patient_addresses, customers, and sales_invoices.
    """
    return CustomerDAO.get_matching_patients(query, limit=_DB_LOOKUP_LIMIT)


def _address_options(query: str) -> list[tuple[str, str]]:
    """Distinct addresses already stored against customers or patients."""
    return CustomerDAO.get_distinct_addresses(query)


class _DBLookupCombo(_KeyboardCombo):
    """Editable combo whose suggestions come from the live database.

    Behaves exactly like the existing item autocomplete: a click opens the
    list, typing filters it case-insensitively on a partial match, and
    Arrow Up / Arrow Down / Enter / Escape / Tab and mouse selection all
    work through the shared ``_KeyboardCombo`` contract.  Only the source of
    the rows differs — the values are queried on demand instead of held in
    memory, so a large patient history stays responsive.

    The ``text()`` / ``setText()`` / ``clear()`` trio mirrors the plain line
    edit it replaces, so the surrounding save logic is unchanged.
    """

    def __init__(self, option_provider, *, placeholder: str = "",
                 width: int | None = None):
        super().__init__()
        self._lookup_model = QStandardItemModel(self)
        self.setModel(self._lookup_model)
        self._option_provider = option_provider
        self._patient_addresses: list[str] | None = None
        self.setStyleSheet(_COMBO_STYLE)
        if placeholder:
            self.lineEdit().setPlaceholderText(placeholder)
        if width:
            # A floor, not a fixed size: the field may grow into whatever
            # space the strip has spare, so the row never shows a gap.
            self.setMinimumWidth(width)
        self.show_all_completions_on_click()
        # The shared upper-casing hook is attached first, so this combo's own
        # receiver always sees the final spelling and the query it sends to
        # the database matches what the operator sees in the box.
        attach_uppercase(self)
        self.lineEdit().textEdited.connect(self._on_text_edited)
        self._on_text_edited("")

    def set_patient_addresses(self, addresses: list[str] | None):
        self._patient_addresses = list(addresses) if addresses is not None else None
        typed = self.lineEdit().text()
        self._reload(typed)

    def show_dropdown(self):
        """Display the dropdown directly below the Address field."""
        if self.count() == 0:
            return
        self._show_completion_popup()

    def _on_text_edited(self, _text: str):
        """Re-query the database for what the user has typed so far.

        Reads the field's live text instead of the signal argument: the
        upper-casing hook is connected first, so the argument still holds the
        pre-conversion spelling while the box already holds the final text.
        """
        # User is typing manually in Address: unlock patient restriction so full DB is searched
        self._patient_addresses = None
        self._reload(self.lineEdit().text())
        typed = self.lineEdit().text().strip()
        if typed and self.count() > 0:
            self.show_dropdown()
        elif not typed or self.count() == 0:
            self.completer().popup().hide()

    def _reload(self, query: str):
        """Replace the suggestion rows, keeping the typed text intact."""
        typed = self.lineEdit().text()
        try:
            if self._patient_addresses is not None:
                q = (query or "").strip().upper()
                if q:
                    options = [a for a in self._patient_addresses if a.upper().startswith(q)]
                else:
                    options = list(self._patient_addresses)
            else:
                options = self._option_provider(query)
        except Exception:
            # A lookup failure must never block typing in the bill.
            options = []
        self.blockSignals(True)
        if hasattr(self, "lineEdit") and self.lineEdit():
            self.lineEdit().blockSignals(True)
        try:
            QComboBox.clear(self)
            for option in options:
                if isinstance(option, PatientOption):
                    self.addItem(option.display_text, option)
                elif isinstance(option, (tuple, list)) and len(option) >= 2:
                    self.addItem(str(option[1]), option[0])
                else:
                    self.addItem(str(option), option)
            # The completer reads the combo's own model, so a selected row
            # can always be matched back by text.
            self.set_completion_model(self._lookup_model)
            self.setEditText(typed)
        finally:
            if hasattr(self, "lineEdit") and self.lineEdit():
                self.lineEdit().blockSignals(False)
            self.blockSignals(False)

    def _apply_patient_selection(self, user_data, display: str = "") -> bool:
        data = user_data
        if data is None and display:
            idx = self.findText(display, Qt.MatchFixedString)
            if idx >= 0:
                data = self.itemData(idx)
        if isinstance(data, PatientOption):
            idx = self.findData(data)
            if idx >= 0:
                self.blockSignals(True)
                self.setCurrentIndex(idx)
                self.blockSignals(False)
            self.setEditText(data.name)
            self._selected_item_data = data
            return True
        elif isinstance(data, dict):
            clean = data.get("patient_name") or data.get("clean_text") or display
            idx = self.findData(data)
            if idx >= 0:
                self.blockSignals(True)
                self.setCurrentIndex(idx)
                self.blockSignals(False)
            self.setEditText(clean)
            self._selected_item_data = data
            return True
        elif data is not None:
            idx = self.findData(data)
            if idx >= 0:
                self.blockSignals(True)
                self.setCurrentIndex(idx)
                self.blockSignals(False)
            self.setEditText(str(data))
            self._selected_item_data = data
            return True
        elif display:
            clean = display
            import re
            m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", display.strip())
            if m and m.group(1).strip():
                clean = m.group(1).strip()
            self.setEditText(clean)
            return True
        return False

    def _on_activated_index(self, index: QModelIndex):
        if index.isValid():
            user_data = index.data(Qt.UserRole)
            display = index.data(Qt.DisplayRole)
            if self._apply_patient_selection(user_data, str(display) if display is not None else ""):
                self.completionAccepted.emit()
                try:
                    self.completer().popup().hide()
                    self._restore_owner_activation()
                except Exception:
                    pass
                return
        super()._on_activated_index(index)

    def _accept_popup_selection(self) -> bool:
        completer = self.completer()
        popup = completer.popup()
        index = popup.currentIndex()
        if index.isValid() and index.data(Qt.UserRole) is not None:
            accepted = True
        elif index.isValid() and not self._completion_source_has_data():
            accepted = True
        else:
            index = self._selectable_index(0, 1)
            accepted = index.isValid()
        if accepted:
            display = index.data(Qt.DisplayRole)
            user_data = index.data(Qt.UserRole)
            if not self._apply_patient_selection(user_data, str(display) if display is not None else ""):
                if user_data is not None:
                    data_idx = self.findData(user_data)
                    if data_idx >= 0:
                        self.setCurrentIndex(data_idx)
                    elif display is not None:
                        self._accept_text(str(display))
                elif display is not None:
                    self._accept_text(str(display))
        popup.hide()
        self._restore_owner_activation()
        if accepted:
            self.completionAccepted.emit()
        return accepted

    def _accept_text(self, text: str) -> bool:
        index = self.findText(text, Qt.MatchFixedString)
        if index >= 0:
            data = self.itemData(index)
            if self._apply_patient_selection(data, text):
                return True
            self.setCurrentIndex(index)
            return True
        import re
        m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", (text or "").strip())
        if m:
            clean = m.group(1).strip()
            if clean:
                idx = self.findText(clean, Qt.MatchFixedString)
                if idx >= 0:
                    data = self.itemData(idx)
                    if self._apply_patient_selection(data, clean):
                        return True
                self.setEditText(clean)
                return True
        return False

    def reload(self, query: str = ""):
        """Public refresh used when the popup opens."""
        self._reload(query)

    def text(self) -> str:
        return self.lineEdit().text()

    def setText(self, value: str):
        self.setEditText(value or "")

    def clear(self):
        """Clear the typed value only — the suggestion rows stay."""
        self.lineEdit().clear()


# ======================================================================
# Bill line item data class
# ======================================================================

def is_schedule_h1(scheduled_val: object) -> bool:
    """Return True if classification represents Schedule H1 (e.g. '2' or 'H1')."""
    if not scheduled_val:
        return False
    s = str(scheduled_val).strip().upper()
    return s in ("2", "H1") or "H1" in s


def is_schedule_nrx(scheduled_val: object) -> bool:
    """Return True if classification represents NRX (e.g. '4' or 'NRX')."""
    if not scheduled_val:
        return False
    s = str(scheduled_val).strip().upper()
    return s in ("4", "NRX") or "NRX" in s


def is_schedule_h1_or_nrx(scheduled_val: object) -> bool:
    """Return True if classification represents Schedule H1 or NRX."""
    return is_schedule_h1(scheduled_val) or is_schedule_nrx(scheduled_val)


class _BillItemRow:
    """One line item in the current bill."""

    def __init__(self, item_id: int, item_name: str, stock_batch_id: int,
                 pack_size: str, location: str, batch_no: str, expiry: str,
                 mrp: float, sale_qty: float, discount_amount: float,
                 amount: float, net_rate: float = 0.0, purchase_rate: float = 0.0,
                 scheduled: str = "", gst_percent: float = 0.0,
                 taxable_amount: float = 0.0, cgst_amount: float = 0.0,
                 sgst_amount: float = 0.0, igst_amount: float = 0.0,
                 gst_amount: float = 0.0, tax_missing: bool = False,
                 hsn_code: str = "",
                 base_gst_percent: float | None = None,
                 header_discount_share: float = 0.0):
        self.item_id = item_id
        self.item_name = item_name
        self.scheduled = scheduled
        self.stock_batch_id = stock_batch_id
        self.pack_size = pack_size
        self.location = location
        self.batch_no = batch_no
        self.expiry = expiry
        self.mrp = mrp
        self.sale_qty = sale_qty
        self.discount_amount = discount_amount
        self.header_discount_share = float(header_discount_share or 0.0)
        self.amount = amount
        self.net_rate = net_rate
        self.purchase_rate = purchase_rate
        self.gst_percent = float(gst_percent or 0.0)
        self._base_gst_percent = (
            float(base_gst_percent)
            if base_gst_percent is not None
            else float(gst_percent or 0.0)
        )
        self.taxable_amount = float(taxable_amount or 0.0)
        self.cgst_amount = float(cgst_amount or 0.0)
        self.sgst_amount = float(sgst_amount or 0.0)
        self.igst_amount = float(igst_amount or 0.0)
        self.gst_amount = float(gst_amount or 0.0)
        self.tax_missing = bool(tax_missing)
        self.hsn_code = normalize_hsn_code(hsn_code)

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id,
            "stock_batch_id": self.stock_batch_id,
            "pack_size": self.pack_size,
            "location": self.location,
            "batch_no": self.batch_no,
            "expiry": self.expiry,
            "mrp": self.mrp,
            "sale_qty": self.sale_qty,
            "discount_amount": self.discount_amount,
            "amount": self.amount,
            "net_rate": self.net_rate,
            "purchase_rate": self.purchase_rate,
            "hsn_code": self.hsn_code,
            "gst_percent": self.gst_percent,
            "header_discount_share": self.header_discount_share,
            "taxable_amount": self.taxable_amount,
            "cgst_amount": self.cgst_amount,
            "sgst_amount": self.sgst_amount,
            "igst_amount": self.igst_amount,
        }


_UNKNOWN_COST_DISPLAY = "\u2014"
_UNKNOWN_COST_TOOLTIP = "Cost rate not available"


def _compute_line_profit(row: _BillItemRow) -> tuple[float, float]:
    """Calculate (customer_saving, yours_gross_profit) for a single bill line item.

    Customer Saving:
      mrp_gross = sale_qty * (mrp / pack_factor)
      customer_saving = max(0.0, mrp_gross - amount)

    Yours (Gross Margin / Profit):
      cost_rate = net_rate if net_rate > 0 else purchase_rate
      unit_cost = cost_rate / pack_factor
      line_cost = sale_qty * unit_cost
      profit = amount - line_cost
    When both net_rate and purchase_rate are 0 / unavailable, yours_profit is 0.0
    and ``row._cost_unknown`` is set to True so UI can show ``—`` with tooltip.
    """
    ps_str = str(getattr(row, "pack_size", "1") or "1").strip()
    pack_factor = 1
    if ps_str.isdigit():
        pack_factor = max(1, int(ps_str))

    mrp = float(getattr(row, "mrp", 0.0) or 0.0)
    sale_qty = float(getattr(row, "sale_qty", 0.0) or 0.0)
    amount = float(getattr(row, "amount", 0.0) or 0.0)

    # Customer saving = MRP gross - line selling amount
    mrp_gross = _round2(sale_qty * (mrp / pack_factor))
    customer_saving = max(0.0, _round2(mrp_gross - amount))

    # Yours (Gross Profit) = line selling amount - line cost
    net_rate = float(getattr(row, "net_rate", 0.0) or 0.0)
    purchase_rate = float(getattr(row, "purchase_rate", 0.0) or 0.0)
    if net_rate <= 0.0 and purchase_rate <= 0.0:
        s_batch_id = getattr(row, "stock_batch_id", None)
        if s_batch_id:
            try:
                batch = SalesDAO.get_batch_by_id(s_batch_id)
                if batch:
                    net_rate = float(batch.get("net_rate") or 0.0)
                    purchase_rate = float(batch.get("purchase_rate") or 0.0)
                    row.net_rate = net_rate
                    row.purchase_rate = purchase_rate
            except Exception:
                pass

    cost_rate = net_rate if net_rate > 0.0 else purchase_rate
    if cost_rate > 0.0:
        line_cost = _round2(sale_qty * (cost_rate / pack_factor))
        yours_profit = _round2(amount - line_cost)
        row._cost_unknown = False
    else:
        # Cost rate is unavailable/0: never treat full sale amount as profit
        yours_profit = 0.0
        row._cost_unknown = True

    return customer_saving, yours_profit


def _compute_bill_profit_summary(
    item_rows, bill_discount: float
) -> tuple[float, float, bool, int]:
    """Return (total_customer_saving, total_yours_profit, has_unknown_cost, unknown_count)."""
    total_savings = 0.0
    total_profit = 0.0
    unknown_count = 0
    for r in item_rows:
        sav, prof = _compute_line_profit(r)
        total_savings += sav
        total_profit += prof
        if getattr(r, "_cost_unknown", False):
            unknown_count += 1
    total_savings = _round2(total_savings + bill_discount)
    has_unknown = unknown_count > 0
    if item_rows and unknown_count == len(item_rows):
        total_profit = 0.0
    else:
        total_profit = _round2(total_profit - bill_discount)
    return total_savings, total_profit, has_unknown, unknown_count


def _compute_bill_savings_and_profit(item_rows, bill_discount: float) -> tuple[float, float]:
    """Calculate (total_customer_saving, total_yours_profit) for the bill."""
    total_savings, total_profit, _has_unknown, _unknown_count = _compute_bill_profit_summary(
        item_rows, bill_discount
    )
    return total_savings, total_profit


# ======================================================================
# Item Entry Bar (top of sale form)
# ======================================================================

class _ItemEntryBar(QWidget):
    """Single horizontal row for selecting item, batch and sale quantity.

    All twelve controls (CNo, Item, Batch, Pack, Loc, Exp, MRP, Avail, Qty,
    Disc, Amount, + Add) live on ONE row in that order â€” there is no second
    detail row, so the bar costs one line of vertical space instead of two.

    Kept at a fixed compact height so the active sale-entry region can never
    drift or grow when items/history rows are added.
    """

    def __init__(self, parent=None, *, two_row=False):
        super().__init__(parent)
        _keep_alive(self)
        # Own deferred focus callbacks with this widget. Static
        # QTimer.singleShot callbacks can outlive a short-lived test/dialog
        # instance and otherwise call into deleted Qt controls.
        self._focus_batch_timer = QTimer(self)
        self._focus_batch_timer.setSingleShot(True)
        self._focus_batch_timer.timeout.connect(self._focus_batch)
        self._focus_quantity_timer = QTimer(self)
        self._focus_quantity_timer.setSingleShot(True)
        self.setObjectName("ItemEntryBar")
        # Single-row only: the legacy two_row flag is accepted for
        # backwards compatibility but ignored so MRP/Avail/Qty/Disc/Amt
        # stay on the same horizontal line as Item/Batch.
        self._two_row = False
        self._draft_reserved_qty = lambda _batch_id: 0.0
        # The row sizes itself (see _refit_to_bar).  Off until the row has
        # been built and measured, then on for good; the Sales Bill popup
        # turns it off because it measures and pins its own widths.
        self._auto_fit = False
        self._in_refit = False
        # Batch's real floor: _ENTRY_FLOOR_WIDTHS, raised by
        # _reserve_batch_number_width when a batch number needs more room.
        self._batch_floor = _ENTRY_FLOOR_WIDTHS["batch_combo"]
        # One single horizontal row -- the target billing-bar order:
        #   CNo | Item | Batch | Pack | Loc | Exp | MRP | Avail | Qty |
        #   Disc | Amount | + Add
        #
        # There is deliberately NO second row.
        self.setFixedHeight(_ENTRY_BAR_HEIGHT)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 3, 4, 3)
        layout.setSpacing(1)

        # CNo (counter / current bill number — display only)
        layout.addWidget(self._lbl("CNo"))
        self.cno_label = QLabel("--")
        self.cno_label.setFixedWidth(48)
        self.cno_label.setAlignment(Qt.AlignCenter)
        self.cno_label.setStyleSheet(_LABEL_STYLE)
        self.cno_label.setFixedHeight(_ENTRY_BAR_HEIGHT - 8)
        layout.addWidget(self.cno_label)

        # Item — proportional share (~24%), never turns into a banner
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Item"))
        self.item_combo = _make_combo(filter_mode=Qt.MatchStartsWith)
        self.item_combo.setStyleSheet(_ENTRY_COMBO_STYLE)
        self.item_combo.setFont(readable_font(TYPE_HINT))
        _mark_cs(self.item_combo, "entry_combo")
        self._fit(self.item_combo, _ENTRY_FLOOR_WIDTHS["item_combo"],
                  _ENTRY_PREFERRED_WIDTHS["item_combo"])
        self.item_combo.setSizePolicy(QSizePolicy.Expanding,
                                      QSizePolicy.Fixed)
        self.item_combo.setToolTip("Search and select an item")
        self.item_combo.show_all_completions_on_click()
        self._item_completion_model = QStandardItemModel(self)
        self.item_combo.set_completion_model(
            self._item_completion_model, Qt.UserRole + 1, filter_mode=Qt.MatchStartsWith
        )
        self._item_search_values: list[str] = []
        self._items_by_id: dict[int, dict] = {}
        self._has_no_match_row = False
        # Shared upper-casing hook first, so this receiver (and the
        # completion prefix it sets) always reflects the final spelling.
        attach_uppercase(self.item_combo)
        self.item_combo.lineEdit().textEdited.connect(
            self._on_item_search_text_changed
        )
        self._opening_new_item = False
        self._last_loaded_version = None
        self.item_combo.installEventFilter(self)
        if self.item_combo.lineEdit() is not None:
            self.item_combo.lineEdit().installEventFilter(self)
        layout.addWidget(self.item_combo, 24)

        # Hist. button — opens purchase history dialog for selected item matching Pharma-WINNER
        self.hist_btn = QPushButton("Hist.")
        self.hist_btn.setAutoDefault(False)
        self.hist_btn.setFixedSize(32, _ENTRY_BAR_HEIGHT - 8)
        self.hist_btn.setToolTip("View item purchase history")
        self.hist_btn.setFocusPolicy(Qt.NoFocus)
        self.hist_btn.setCursor(Qt.PointingHandCursor)
        self.hist_btn.setStyleSheet(
            "QPushButton {"
            "  background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #4f86c6, stop:1 #2563eb);"
            "  border: 1px solid #1d4ed8; border-radius: 2px;"
            "  color: #ffffff; font-size: 11px; font-weight: bold; padding: 1px 2px;"
            "}"
            "QPushButton:hover { background: #3b82f6; }"
            "QPushButton:pressed { background: #1d4ed8; }"
        )
        self.hist_btn.clicked.connect(self._on_item_hist)
        layout.addWidget(self.hist_btn, 0, Qt.AlignVCenter)

        # Batch — proportional width (~12%) so full batch number stays readable
        layout.addSpacing(_ENTRY_ITEM_BATCH_GAP)
        layout.addWidget(self._lbl("Batch"))
        self.batch_combo = TableComboBox(placeholder="Select batch", min_width=_ENTRY_BATCH_MIN_WIDTH)
        self.batch_combo.setStyleSheet(_ENTRY_COMBO_STYLE)
        self.batch_combo.setFont(readable_font(TYPE_HINT))
        _mark_cs(self.batch_combo, "entry_combo")
        self._fit(self.batch_combo, _ENTRY_BATCH_MIN_WIDTH, _ENTRY_MAX_WIDTHS["batch_combo"])
        self.batch_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.batch_combo.setToolTip("Select a batch for the chosen item")
        self.batch_combo.show_all_completions_on_click()
        layout.addWidget(self.batch_combo, 12)

        def _entry_edit(placeholder: str = "") -> QLineEdit:
            ed = _make_edit(placeholder)
            ed.setStyleSheet(_ENTRY_EDIT_STYLE)
            ed.setFont(readable_font(TYPE_HINT))
            _mark_cs(ed, "entry_edit")
            return ed

        # Pack size (auto-filled)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Pack"))
        self.pack_edit = _entry_edit("")
        self.pack_edit.setToolTip("Pack size")
        self._fit(self.pack_edit, _ENTRY_FLOOR_WIDTHS["pack_edit"],
                  _ENTRY_PREFERRED_WIDTHS["pack_edit"])
        self.pack_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.pack_edit.setReadOnly(True)
        layout.addWidget(self.pack_edit, 5)

        # Location (from item master)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Loc"))
        self.location_edit = _entry_edit("")
        self.location_edit.setToolTip("Item location")
        self._fit(self.location_edit, _ENTRY_FLOOR_WIDTHS["location_edit"],
                  _ENTRY_PREFERRED_WIDTHS["location_edit"])
        self.location_edit.setReadOnly(True)
        layout.addWidget(self.location_edit, 6)

        # Expiry (auto-filled)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Exp"))
        self.expiry_edit = _entry_edit("")
        self.expiry_edit.setToolTip("Batch expiry")
        self._fit(self.expiry_edit, _ENTRY_FLOOR_WIDTHS["expiry_edit"],
                  _ENTRY_PREFERRED_WIDTHS["expiry_edit"])
        self.expiry_edit.setAlignment(Qt.AlignCenter)
        self.expiry_edit.setReadOnly(True)
        layout.addWidget(self.expiry_edit, 10)

        # MRP (auto-filled)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("MRP"))
        self.mrp_edit = _entry_edit("")
        self.mrp_edit.setToolTip("Batch maximum retail price")
        self._fit(self.mrp_edit, _ENTRY_FLOOR_WIDTHS["mrp_edit"],
                  _ENTRY_PREFERRED_WIDTHS["mrp_edit"])
        self.mrp_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.mrp_edit.setReadOnly(True)
        layout.addWidget(self.mrp_edit, 8)

        # Batch stock (auto-filled)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Avail"))
        self.stock_edit = _entry_edit("")
        self.stock_edit.setToolTip("Available batch quantity")
        self._fit(self.stock_edit, _ENTRY_FLOOR_WIDTHS["stock_edit"],
                  _ENTRY_PREFERRED_WIDTHS["stock_edit"])
        self.stock_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.stock_edit.setReadOnly(True)
        layout.addWidget(self.stock_edit, 6)

        # Sale Qty
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Qty"))
        self.qty_edit = _entry_edit("1")
        self.qty_edit.setToolTip("Sale quantity")
        self._focus_quantity_timer.timeout.connect(self._ensure_quantity_focus)
        self._fit(self.qty_edit, _ENTRY_FLOOR_WIDTHS["qty_edit"],
                  _ENTRY_PREFERRED_WIDTHS["qty_edit"])
        self.qty_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        layout.addWidget(self.qty_edit, 5)

        # Discount
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Disc"))
        self.discount_edit = _entry_edit("0.00")
        self.discount_edit.setToolTip("Line discount amount")
        self._fit(self.discount_edit, _ENTRY_FLOOR_WIDTHS["discount_edit"],
                  _ENTRY_PREFERRED_WIDTHS["discount_edit"])
        self.discount_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        layout.addWidget(self.discount_edit, 6)

        # Calculated line amount (auto-filled)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        layout.addWidget(self._lbl("Amt"))
        self.amount_edit = _entry_edit("")
        self.amount_edit.setToolTip("Calculated line amount")
        self._fit(self.amount_edit, _ENTRY_FLOOR_WIDTHS["amount_edit"],
                  _ENTRY_PREFERRED_WIDTHS["amount_edit"])
        self.amount_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.amount_edit.setReadOnly(True)
        layout.addWidget(self.amount_edit, 8)

        # Add button — fixed compact button flush at right edge (zero empty stretch gap)
        layout.addSpacing(_ENTRY_GROUP_GAP)
        self.add_btn = QPushButton("+ Add")
        self.add_btn.setAutoDefault(False)
        self.add_btn.setStyleSheet(_btn_style(_p["accent"], padding="4px 6px", radius="4px"))
        self.add_btn.setFixedWidth(_ENTRY_ADD_WIDTH)
        self.add_btn.setMinimumHeight(_ENTRY_BAR_HEIGHT - 8)
        layout.addWidget(self.add_btn)

        # All entry controls share one box height, whatever the platform's
        # native control metrics turn out to be (a Windows combo renders
        # one pixel taller than a styled line edit).
        self._unify_control_heights()

        # Read-only fields must never steal the keyboard chain, but they need
        # Qt.StrongFocus so the user can TAB through:
        # Pack -> Loc -> Exp -> MRP -> Avail -> Qty -> Disc -> Amt -> Add
        self.cno_label.setFocusPolicy(Qt.NoFocus)

        for widget in (self.pack_edit, self.location_edit, self.expiry_edit,
                       self.mrp_edit, self.stock_edit, self.qty_edit,
                       self.discount_edit, self.amount_edit):
            widget.setFocusPolicy(Qt.StrongFocus)
            widget.installEventFilter(self)

        self.item_combo.completionAccepted.connect(self._focus_batch)
        self.batch_combo.completionAccepted.connect(self._focus_quantity)
        for w in (self.pack_edit, self.location_edit, self.expiry_edit,
                  self.mrp_edit, self.stock_edit):
            w.returnPressed.connect(self.focusNextChild)
        self.qty_edit.returnPressed.connect(self._activate_add)
        self.discount_edit.returnPressed.connect(self._activate_add)
        self.amount_edit.returnPressed.connect(self._activate_add)
        self._focus_order = (
            self.item_combo, self.batch_combo, self.pack_edit, self.location_edit,
            self.expiry_edit, self.mrp_edit, self.stock_edit, self.qty_edit,
            self.discount_edit, self.amount_edit, self.add_btn,
        )
        # Tab order is declared on the combo widgets (the real focus
        # targets).  Their line edits are focus proxies and are skipped by
        # focus traversal, so naming them here would drop the batch combo
        # out of the chain entirely.
        safe_set_tab_order(self.item_combo, self.batch_combo)
        safe_set_tab_order(self.batch_combo, self.pack_edit)
        safe_set_tab_order(self.pack_edit, self.location_edit)
        safe_set_tab_order(self.location_edit, self.expiry_edit)
        safe_set_tab_order(self.expiry_edit, self.mrp_edit)
        safe_set_tab_order(self.mrp_edit, self.stock_edit)
        safe_set_tab_order(self.stock_edit, self.qty_edit)
        safe_set_tab_order(self.qty_edit, self.discount_edit)
        safe_set_tab_order(self.discount_edit, self.amount_edit)
        safe_set_tab_order(self.amount_edit, self.add_btn)

        # Wire signals
        self.item_combo.currentIndexChanged.connect(self._on_item_changed)
        self.batch_combo.currentIndexChanged.connect(self._on_batch_changed)
        self.qty_edit.textChanged.connect(self._refresh_amount_preview)
        self.discount_edit.textChanged.connect(self._refresh_amount_preview)
        self.pack_edit.textChanged.connect(self._refresh_amount_preview)
        self.mrp_edit.textChanged.connect(self._refresh_amount_preview)

        # The row is built and measured: from here on it keeps itself fitting
        # the bar.  Enabled last so the first fit sees the finished row.
        self._auto_fit = True
        self._refit_to_bar()

    # ------------------------------------------------------------------
    # Responsive width fitting
    # ------------------------------------------------------------------

    def set_auto_fit(self, enabled: bool) -> None:
        """Turn the row's own width fitting on or off.

        The Sales Bill popup measures and pins its entry widths itself, so it
        turns this off to keep them.  The Counter Sale screen leaves it on,
        which is what keeps its row inside the bar at every window size.
        """
        self._auto_fit = enabled

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "_auto_fit", False):
            self._refit_to_bar()


    def minimumSizeHint(self) -> QSize:
        """The bar may be squeezed: the row re-fits itself on every resize.

        The fields are pinned to a partition of the bar's current width,
        which is what keeps them on one line.  Left at that, the bar's own
        minimum size would equal its current size and the window could never
        be made narrower.  Reporting a small minimum keeps the window
        resizable, and ``_refit_to_bar`` recomputes the partition for
        whatever width the bar is actually given.
        """
        width = max(_ENTRY_MIN_BAR_WIDTH, self._fixed_chrome_width())
        return QSize(width, _ENTRY_BAR_HEIGHT)

    def _flexible_fields(self) -> dict:
        """The ten fields the fitter shares width across, in row order."""
        return {
            "item_combo": self.item_combo,
            "batch_combo": self.batch_combo,
            "pack_edit": self.pack_edit,
            "location_edit": self.location_edit,
            "expiry_edit": self.expiry_edit,
            "mrp_edit": self.mrp_edit,
            "stock_edit": self.stock_edit,
            "qty_edit": self.qty_edit,
            "discount_edit": self.discount_edit,
            "amount_edit": self.amount_edit,
        }

    def _fixed_chrome_width(self) -> int:
        """Width the row spends before a flexible field is given a pixel.

        The CNo read-out and the "+ Add" button are pinned and every caption
        is a fixed-width label, so all of them are constant.  Only the seams
        and the layout's own spacing have to be added on top of them.  The
        captions are measured, never guessed, so the same arithmetic holds on
        any platform font.
        """
        layout = self.layout()
        if layout is None:
            return 0
        flexible = set(self._flexible_fields().values())
        margins = layout.contentsMargins()
        total = (layout.spacing() * max(layout.count() - 1, 0)
                 + margins.left() + margins.right())
        for index in range(layout.count()):
            item = layout.itemAt(index)
            spacer = item.spacerItem()
            if spacer is not None:
                total += spacer.sizeHint().width()
                continue
            widget = item.widget()
            if widget is None or widget in flexible or not widget.isVisible():
                continue
            total += widget.minimumWidth()
        return total

    def _share_row_width(self, room: int) -> dict:
        """Partition 100% of ``room`` px proportionally across the 10 fields.

        Zero unallocated stretch gap: every field starts at its readable
        floor (so Exp/Batch/MRP/Amt never cut even at 1366x768) and any
        surplus fills out toward the owner's relative proportions (Item 24,
        Batch 12, Pack 5, Loc 6, Exp 10, MRP 8, Avail 6, Qty 5, Disc 6,
        Amt 8). Any leftover beyond maxes is shared evenly with Item/Batch
        only if needed so the bar fills wall-to-wall with + Add on the right.
        """
        floors = dict(_ENTRY_FLOOR_WIDTHS)
        floors["batch_combo"] = max(floors["batch_combo"], self._batch_floor)
        caps = {name: max(_ENTRY_MAX_WIDTHS[name], floors[name]) for name in floors}
        names = list(floors)
        total_floor = sum(floors.values())
        if room <= total_floor:
            return self._shrink_to_fit(room, floors)

        # 1) Proportional targets clamped within [floor, cap]
        total_weight = sum(_ENTRY_PROPORTIONS[n] for n in names) or 1
        targets = {
            n: max(floors[n], min(caps[n], round(room * _ENTRY_PROPORTIONS[n] / total_weight)))
            for n in names
        }
        widths = dict(floors)
        surplus = room - total_floor

        # 2) Move toward proportional targets (Exp/Batch/MRP/Amt first so critical data stays unclipped)
        want = {n: max(0, targets[n] - widths[n]) for n in names}
        total_want = sum(want.values())
        if total_want > 0 and surplus > 0:
            if surplus <= total_want:
                handed = 0
                for n in names:
                    share = surplus * want[n] // total_want
                    widths[n] += share
                    handed += share
                rem = surplus - handed
                for n in ("expiry_edit", "batch_combo", "mrp_edit", "amount_edit", "item_combo"):
                    if rem <= 0:
                        break
                    if want[n] > 0:
                        widths[n] += 1
                        rem -= 1
                surplus = 0
            else:
                for n in names:
                    widths[n] += want[n]
                surplus -= total_want

        # 3) Share any remaining surplus proportionally up to field caps so zero empty gap remains
        if surplus > 0:
            headroom = {n: max(0, caps[n] - widths[n]) for n in names}
            total_hr = sum(headroom.values())
            if total_hr > 0:
                give = min(surplus, total_hr)
                handed = 0
                for n in names:
                    share = give * headroom[n] // total_hr
                    widths[n] += share
                    handed += share
                rem = give - handed
                for n in names:
                    if rem <= 0:
                        break
                    if widths[n] < caps[n]:
                        widths[n] += 1
                        rem -= 1
                surplus -= give

        # 4) On ultra-wide widths (> Sum of caps), spill proportionally across all fields so Item stays widest and zero blank gap remains
        if surplus > 0:
            handed = 0
            for n in names:
                share = surplus * _ENTRY_PROPORTIONS[n] // total_weight
                widths[n] += share
                handed += share
            rem = surplus - handed
            for n in ("item_combo", "batch_combo", "expiry_edit", "mrp_edit", "amount_edit"):
                if rem <= 0:
                    break
                widths[n] += 1
                rem -= 1
        return widths

    @staticmethod
    def _shrink_to_fit(room: int, floors: dict) -> dict:
        """Shrink every field together when even the floors do not fit.

        The floors are what each field wants before it takes width from its
        neighbours.  If the bar is narrower than all of them together the row
        would otherwise print past its own right edge, so the fields shrink in
        proportion and stop at the size below which they could show nothing.
        """
        total = sum(floors.values())
        if total <= 0:
            return dict(floors)
        widths = {name: max(_ENTRY_MIN_DRAWABLE, floor * room // total)
                  for name, floor in floors.items()}
        # Clamping at the absolute floor can leave the partition a few pixels
        # long on a very narrow bar; take the remainder off the widest field
        # so the row still lands inside its own edge.
        overflow = sum(widths.values()) - room
        while overflow > 0:
            widest = max(widths, key=lambda name: widths[name])
            if widths[widest] <= _ENTRY_MIN_DRAWABLE:
                break
            taken = min(overflow, widths[widest] - _ENTRY_MIN_DRAWABLE)
            widths[widest] -= taken
            overflow -= taken
        under = room - sum(widths.values())
        give_order = ("batch_combo", "expiry_edit", "amount_edit", "mrp_edit", "item_combo")
        idx = 0
        while under > 0:
            widths[give_order[idx % len(give_order)]] += 1
            under -= 1
            idx += 1
        return widths

    def _refit_to_bar(self) -> None:
        """Share the bar's real width across the row whenever it changes."""
        if self._in_refit or self.layout() is None or self.width() <= 0:
            return
        self._in_refit = True
        try:
            room = self.width() - self._fixed_chrome_width()
            widths = self._share_row_width(room)
            for name, widget in self._flexible_fields().items():
                width = widths[name]
                if (widget.minimumWidth() == width
                        and widget.maximumWidth() == width):
                    continue
                self._fit(widget, width, width)
        finally:
            self._in_refit = False

    def _unify_control_heights(self) -> None:
        """Pin every entry-bar control to one shared box height.

        A styled ``QComboBox`` reports a different natural height from a
        styled ``QLineEdit`` on some platforms (Windows renders the combo
        one pixel taller).  Rather than hard-coding a number that would be
        wrong on another machine, take the tallest natural height the
        widgets ask for and pin them all to it, so the bar reads as a
        single straight row.
        """
        widgets = (
            self.cno_label, self.item_combo, self.hist_btn,
            self.batch_combo, self.pack_edit, self.location_edit, self.expiry_edit,
            self.mrp_edit, self.stock_edit, self.qty_edit,
            self.discount_edit, self.amount_edit, self.add_btn,
        )
        height = max(widget.sizeHint().height() for widget in widgets)
        for widget in widgets:
            widget.setFixedHeight(height)

    @staticmethod
    def _lbl(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(_ENTRY_CAPTION_STYLE)
        # The caption box is exactly its own text plus the gap that keeps it
        # clear of the field it names, measured from the real font.  The old
        # box reserved ``advance + 3`` and then ate 10 px of it back as a
        # content margin, which clipped "Batch" / "Avail" / "MRP" and left
        # every caption looking welded to its box.  Nothing is reserved for
        # padding now, so the text always fits and the gap is always shown.
        font = readable_font(_ENTRY_CAPTION_SIZE, bold=True)
        lbl.setFont(font)
        width = min(QFontMetrics(font).horizontalAdvance(text)
                    + _ENTRY_LABEL_GAP,
                    _ENTRY_LABEL_MAX_WIDTH)
        lbl.setFixedWidth(width)
        lbl.setContentsMargins(0, 0, 0, 0)
        lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        return lbl

    @staticmethod
    def _fit(widget, minimum: int, maximum: int) -> None:
        """Clamp a field into ``[minimum, maximum]``.

        Every field of the single entry row is clamped instead of left free:
        the compact read-outs can never be squeezed out of existence, nothing
        is allowed to grow past its preferred width, and only *Item* keeps an
        open maximum so it is always the widest control and the first one to
        give up space at narrow window sizes.
        """
        widget.setMinimumWidth(minimum)
        widget.setMaximumWidth(maximum)

    def _reserve_batch_number_width(self, batch_numbers) -> None:
        """Keep the Batch field wide enough to show a whole batch number.

        The combo's caption is ``"<batch> | Exp: .. | MRP: .. | Avail: .."``,
        so the tail is elided on purpose and the popup carries the detail.  A
        narrower field than the batch number itself, though, hides part of
        the one value the field exists to show.  The floor is measured from
        the real entry font and the combo's own chrome rather than guessed,
        and only ever grows, so the row cannot twitch as the user moves from
        one item to the next.
        """
        metrics = QFontMetrics(readable_font(TYPE_HINT))
        widest = max((metrics.horizontalAdvance(str(number))
                      for number in batch_numbers), default=0)
        needed = widest + _ENTRY_BATCH_CHROME
        floor = min(max(needed, _ENTRY_BATCH_MIN_WIDTH), _ENTRY_BATCH_MAX_WIDTH)
        if floor > self._batch_floor:
            self._batch_floor = floor
            if self.batch_combo.minimumWidth() < floor:
                self.batch_combo.setMinimumWidth(floor)
            if self._auto_fit:
                self._refit_to_bar()

    def load_items(self, keep_selection: bool = False):
        curr_id = None
        curr_text = ""
        if keep_selection and hasattr(self, "item_combo"):
            curr_id = self.item_combo.currentData()
            line = self.item_combo.lineEdit()
            if line is not None:
                curr_text = line.text().strip()

        self.item_combo.blockSignals(True)
        self.item_combo.setUpdatesEnabled(False)
        comp_model = self._item_completion_model
        comp_model.blockSignals(True)
        try:
            self.item_combo.clear()
            comp_model.clear()
            self._item_search_values.clear()
            self._items_by_id.clear()
            self._has_no_match_row = False
            self.item_combo.addItem("-- Select --", None)
            items = ItemDAO.get_all()
            seen_ids = set()
            red_color = QColor(Qt.red)
            black_color = QColor(Qt.black)
            fg_role = Qt.ForegroundRole
            user_role = Qt.UserRole
            search_role = Qt.UserRole + 1
            search_vals = self._item_search_values
            items_by_id = self._items_by_id
            combo_model = self.item_combo.model()
            if combo_model is not None and hasattr(combo_model, "blockSignals"):
                combo_model.blockSignals(True)
            else:
                combo_model = None
            try:
                for it in items:
                    item_id = it.get("id")
                    if item_id is None or item_id in seen_ids:
                        continue
                    seen_ids.add(item_id)
                    item_name = (it.get("item_name") or "").strip()
                    unit_name = (it.get("unit_name") or "").strip()
                    display_name = f"{item_name} ({unit_name})" if unit_name else item_name
                    self.item_combo.addItem(display_name, item_id)
                    items_by_id[item_id] = it
                    idx = self.item_combo.count() - 1
                    sched_color = red_color if is_schedule_h1_or_nrx(it.get("scheduled")) else black_color
                    self.item_combo.setItemData(idx, sched_color, fg_role)

                    completion_item = QStandardItem(display_name)
                    completion_item.setData(item_id, user_role)
                    generic_name = (it.get("generic_name") or "").strip()
                    search_key = f"{display_name} {generic_name}".strip() if generic_name else display_name
                    completion_item.setData(search_key, search_role)
                    completion_item.setForeground(sched_color)
                    comp_model.appendRow(completion_item)
                    search_vals.append(item_name.casefold())
                    if unit_name:
                        search_vals.append(display_name.casefold())
                        search_vals.append(f"{item_name} {unit_name}".casefold())
                    if generic_name:
                        search_vals.append(generic_name.casefold())
            finally:
                if combo_model is not None:
                    combo_model.blockSignals(False)
        finally:
            comp_model.blockSignals(False)
            if self.item_combo.completer() is not None:
                self.item_combo.completer().setModel(comp_model)
            self.item_combo.setUpdatesEnabled(True)
            self.item_combo.blockSignals(False)

        try:
            self._last_loaded_version = ItemDAO.get_version_key()
        except Exception:
            self._last_loaded_version = None

        if keep_selection and curr_id is not None:
            idx = self.item_combo.findData(curr_id)
            if idx >= 0:
                self.item_combo.setCurrentIndex(idx)
                if curr_text and self.item_combo.lineEdit() is not None:
                    self.item_combo.lineEdit().setText(curr_text)
            else:
                self.item_combo.setCurrentIndex(0)
                if curr_text and self.item_combo.lineEdit() is not None:
                    self.item_combo.lineEdit().setText(curr_text)
                elif self.item_combo.lineEdit() is not None:
                    self.item_combo.lineEdit().clear()
        elif keep_selection and curr_text:
            self.item_combo.setCurrentIndex(0)
            if self.item_combo.lineEdit() is not None:
                self.item_combo.lineEdit().setText(curr_text)
        else:
            self.item_combo.setCurrentIndex(0)
            if self.item_combo.lineEdit() is not None:
                self.item_combo.lineEdit().clear()

        if self.item_combo.lineEdit() is not None:
            self.item_combo.lineEdit().setPlaceholderText("Search products")
        if not keep_selection or not curr_id:
            self._update_item_text_color("")

    def reload_items_if_needed(self, keep_selection: bool = True) -> bool:
        """Reload items if Item Master records have changed in the database."""
        try:
            current_version = ItemDAO.get_version_key()
        except Exception:
            return False
        if current_version != getattr(self, "_last_loaded_version", None):
            self.load_items(keep_selection=keep_selection)
            return True
        return False

    def eventFilter(self, watched, event) -> bool:
        combo = getattr(self, "item_combo", None)
        if combo is not None:
            line = combo.lineEdit()
            if watched is combo or (line is not None and watched is line):
                if event.type() == QEvent.FocusIn:
                    self.reload_items_if_needed(keep_selection=True)
                elif event.type() == QEvent.KeyPress:
                    if event.key() == Qt.Key.Key_Tab and not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                        return self._on_item_field_tab_pressed()
        if watched in (
            getattr(self, "pack_edit", None),
            getattr(self, "location_edit", None),
            getattr(self, "expiry_edit", None),
            getattr(self, "mrp_edit", None),
            getattr(self, "stock_edit", None),
            getattr(self, "qty_edit", None),
            getattr(self, "discount_edit", None),
            getattr(self, "amount_edit", None),
        ):
            if event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
                if not event.isAutoRepeat():
                    watched.returnPressed.emit()
                return True
        return super().eventFilter(watched, event)

    def _on_item_field_tab_pressed(self) -> bool:
        """Handle Tab key in item field for Counter Sale:
        - If empty or spaces or placeholder: ignore (allow normal tab traversal).
        - If matches an existing item: select it and advance to batch_combo.
        - If new item: open the existing New Item dialog from Item Master.
        """
        if getattr(self, "_opening_new_item", False):
            return True

        line = self.item_combo.lineEdit()
        raw_text = line.text() if line is not None else self.item_combo.currentText()
        text = raw_text.strip()

        # Ignore empty input, placeholder, or default selection
        if not text or text in ("-- Select --", "No products found", "Search products"):
            return False

        popup = self.item_combo.completer().popup() if self.item_combo.completer() else None

        def _commit_existing(item_id: int) -> bool:
            if popup and popup.isVisible():
                popup.hide()
            idx = self.item_combo.findData(item_id)
            if idx < 0:
                self.load_items(keep_selection=True)
                idx = self.item_combo.findData(item_id)
            if idx >= 0:
                if self.item_combo.currentIndex() != idx:
                    self.item_combo.setCurrentIndex(idx)
                else:
                    self._on_item_changed(idx)
            self._focus_batch()
            return True

        # 1. If completer popup has an active valid selection, activate it
        if popup and popup.isVisible():
            cur_idx = popup.currentIndex()
            if cur_idx.isValid():
                target_id = cur_idx.data(Qt.UserRole)
                if target_id is not None:
                    popup.hide()
                    return _commit_existing(target_id)

        # 2. Check if currentData() is already selected and its text matches
        curr_id = self.item_combo.currentData()
        if curr_id is not None:
            curr_text = self.item_combo.currentText().strip()
            item = self._items_by_id.get(curr_id, {})
            expected_name = (item.get("item_name") or "").strip()
            if curr_text.casefold() == text.casefold():
                return _commit_existing(curr_id)
            if curr_text.casefold().startswith(text.casefold()) or expected_name.casefold().startswith(text.casefold()):
                prefix_hits = [
                    it for it in self._items_by_id.values()
                    if (it.get("item_name") or "").strip().casefold().startswith(text.casefold())
                    or f"{(it.get('item_name') or '').strip()} ({(it.get('unit_name') or '').strip()})".casefold().startswith(text.casefold())
                ]
                if len(prefix_hits) <= 1:
                    return _commit_existing(curr_id)

        # 3. Check if text matches an existing item in item_combo (display or unique base name)
        matched_idx, is_ambig_combo = self.item_combo._resolve_unique_text_index(text)
        if is_ambig_combo:
            self._on_item_search_text_changed(text)
            return True
        if matched_idx >= 0:
            it_id = self.item_combo.itemData(matched_idx)
            if it_id is not None:
                return _commit_existing(it_id)

        # 4. Check if text matches item(s) in database
        db_matches = ItemDAO.find_all_by_name(text)
        if len(db_matches) == 1:
            return _commit_existing(db_matches[0]["id"])
        if len(db_matches) > 1:
            self._on_item_search_text_changed(text)
            return True

        # 5. Check if text unambiguously matches exactly one item in _items_by_id
        matches = [
            it for it in self._items_by_id.values()
            if (it.get("item_name") or "").strip().casefold().startswith(text.casefold())
            or f"{(it.get('item_name') or '').strip()} ({(it.get('unit_name') or '').strip()})".casefold().startswith(text.casefold())
            or f"{(it.get('item_name') or '').strip()} {(it.get('unit_name') or '').strip()}".casefold().startswith(text.casefold())
        ]
        if len(matches) == 1:
            return _commit_existing(matches[0]["id"])
        if len(matches) > 1 and popup and popup.isVisible():
            return True

        # 6. Item does NOT exist in Item Master: open New Item popup
        if popup and popup.isVisible():
            popup.hide()

        self._open_new_item_popup(text)
        return True

    def _open_new_item_popup(self, item_name: str) -> None:
        self._opening_new_item = True
        try:
            _base_name, unit_hint = ItemDAO.parse_name_and_unit(item_name)
            parent_window = self.window() if self.window() is not None else self
            dlg = _ItemDialog(parent_window, initial_name=item_name, initial_unit=unit_hint)
            self._last_new_item_dialog = dlg
            dlg.exec()

            if dlg.was_saved:
                new_item_id = dlg.saved_item_id
                self.load_items(keep_selection=False)
                if new_item_id is not None:
                    idx = self.item_combo.findData(new_item_id)
                    if idx >= 0:
                        self.item_combo.setCurrentIndex(idx)
                        self._on_item_changed(idx)
                self._focus_batch()
            else:
                line = self.item_combo.lineEdit()
                if line is not None:
                    line.setText(item_name)
                    line.selectAll()
                    line.setFocus()
        finally:
            self._opening_new_item = False

    def _update_item_text_color(self, scheduled: object) -> None:
        is_red = is_schedule_h1_or_nrx(scheduled)
        line_edit = self.item_combo.lineEdit() if hasattr(self, "item_combo") else None
        if line_edit is not None:
            color = QColor(Qt.red) if is_red else QColor(Qt.black)
            pal = line_edit.palette()
            pal.setColor(QPalette.Text, color)
            line_edit.setPalette(pal)
            if is_red:
                line_edit.setStyleSheet("color: red; font-weight: bold;")
            else:
                line_edit.setStyleSheet("color: black;")

    def item_name_color(self) -> QColor:
        item = self.get_selected_item()
        if item and is_schedule_h1_or_nrx(item.get("scheduled")):
            return QColor(Qt.red)
        return QColor(Qt.black)

    def get_selected_item(self) -> dict | None:
        """Return the selected item dictionary from Item Master, or None if invalid/empty."""
        if not hasattr(self, "item_combo"):
            return None
        text = self.item_combo.currentText().strip()
        if not text or text == "-- Select --" or text == "No products found":
            return None
        items_by_id = getattr(self, "_items_by_id", {})
        clean_fold = text.casefold()

        def _disp(it: dict) -> str:
            nm = (it.get("item_name") or "").strip()
            un = (it.get("unit_name") or "").strip()
            return f"{nm} ({un})" if un else nm

        item_id = self.item_combo.currentData()
        if item_id is not None and item_id in items_by_id:
            item = items_by_id[item_id]
            expected_name = (item.get("item_name") or "").strip()
            disp_name = _disp(item)
            if clean_fold == disp_name.casefold():
                return item
            if clean_fold == expected_name.casefold():
                same_name_count = sum(
                    1 for it in items_by_id.values()
                    if (it.get("item_name") or "").strip().casefold() == clean_fold
                )
                if same_name_count <= 1:
                    return item

        exact_disp = [
            it for it in items_by_id.values()
            if _disp(it).casefold() == clean_fold
        ]
        if len(exact_disp) == 1:
            return exact_disp[0]
        if not exact_disp:
            base_matches = [
                it for it in items_by_id.values()
                if (it.get("item_name") or "").strip().casefold() == clean_fold
            ]
            if len(base_matches) == 1:
                return base_matches[0]
        return None

    def is_valid_medicine_selected(self) -> bool:
        return self.get_selected_item() is not None

    def _on_item_search_text_changed(self, _text: str):
        """Filter the item suggestions for what the operator has typed.

        Reads the field's live text instead of the signal argument: the
        shared upper-casing hook runs first, so the argument holds the
        pre-conversion spelling while the box already holds the final text.
        """
        text = self.item_combo.lineEdit().text()
        query = text.strip()
        if self._has_no_match_row:
            self._item_completion_model.removeRow(
                self._item_completion_model.rowCount() - 1
            )
            self._has_no_match_row = False
        completer = self.item_combo.completer()
        completer.setCompletionPrefix(query)

        if query and completer.completionCount() == 0:
            status = QStandardItem("No products found")
            status.setData(None, Qt.UserRole)
            status.setData(query, Qt.UserRole + 1)
            self._item_completion_model.appendRow(status)
            self._has_no_match_row = True
            completer.setCompletionPrefix(query)
        item = self.get_selected_item()
        if item:
            self._update_item_text_color(item.get("scheduled"))
        else:
            self._update_item_text_color("")
        if text:
            completer.complete()

    def set_draft_reservation_provider(self, provider):
        """Set ``provider(batch_id) -> reserved quantity`` for this draft."""
        self._draft_reserved_qty = provider or (lambda _batch_id: 0.0)

    def _availability(self, batch: dict) -> tuple[float, float]:
        stock = float(batch.get("stock_qty", 0.0) or 0.0)
        reserved = max(0.0, float(self._draft_reserved_qty(batch["id"]) or 0.0))
        return reserved, max(0.0, stock - reserved)

    def _refresh_amount_preview(self):
        if self.batch_combo.currentData() is None:
            self.amount_edit.clear()
            return
        quantity = _safe_float(self.qty_edit.text())
        mrp = _safe_float(self.mrp_edit.text())
        pack_text = self.pack_edit.text().strip()
        pack_size = int(pack_text) if pack_text.isdigit() else 1
        if quantity <= 0 or pack_size <= 0 or not math.isfinite(quantity):
            self.amount_edit.clear()
            return
        discount = _safe_float(self.discount_edit.text())
        amount = _round2(quantity * mrp / pack_size - discount)
        self.amount_edit.setText(f"{amount:.2f}")

    def _on_item_changed(self, idx: int, focus_batch: bool = True):
        item_id = self.item_combo.currentData()
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        self.pack_edit.clear()
        self.location_edit.clear()
        self.expiry_edit.clear()
        self.mrp_edit.clear()
        self.stock_edit.clear()
        self.amount_edit.clear()
        if item_id is None:
            self._update_item_text_color("")
            self.batch_combo.blockSignals(False)
            return
        item = self._items_by_id.get(item_id, {})
        self._update_item_text_color(item.get("scheduled"))
        self.location_edit.setText(item.get("location", "") or "")

        # Load available batches
        batches = SalesDAO.get_stock_batches_for_item(item_id)
        # A real batch number must never be elided by its own field.
        self._reserve_batch_number_width(b.get("batch_no", "") for b in batches)
        for b in batches:
            exp = b.get("expiry", "")
            reserved, available = self._availability(b)
            suffix = f" | Bill: {reserved:.0f}" if reserved else ""
            is_recalled = bool(b.get("is_recalled"))
            prefix = "[RECALLED] " if is_recalled else ""
            label = (
                f"{prefix}{b['batch_no']} | Exp: {exp} | MRP: {b.get('mrp', 0.0):.2f} "
                f"| Avail: {available:.0f}{suffix}"
            )
            b_row = dict(b)
            b_row["available"] = available
            b_row["stock_qty"] = available
            self.batch_combo.addItem(label, b["id"], raw_name=b.get("batch_no", ""), row_data=b_row)
            if is_recalled:
                row_idx = self.batch_combo.count() - 1
                self.batch_combo.setItemData(row_idx, QColor("#dc2626"), Qt.ForegroundRole)
        self.batch_combo.setCurrentIndex(-1)
        line_edit = self.batch_combo.lineEdit()
        if line_edit is not None:
            line_edit.clear()
            if self.batch_combo.count() == 0:
                line_edit.setPlaceholderText("No stock available")
            else:
                line_edit.setPlaceholderText("Select batch")
        self.batch_combo.blockSignals(False)
        if item_id is not None and focus_batch:
            self._focus_batch_timer.start(0)

    def _focus_batch(self):
        if hasattr(self, "_focus_batch_timer"):
            self._focus_batch_timer.stop()
        self.batch_combo.lineEdit().setFocus()
        if self.batch_combo.count() >= 1:
            self.batch_combo._show_completion_popup()

    def _focus_pack(self):
        self.pack_edit.setFocus()
        self.pack_edit.selectAll()

    def _focus_quantity(self):
        if hasattr(self, "_focus_batch_timer"):
            self._focus_batch_timer.stop()
        self.qty_edit.setFocus()
        self.qty_edit.selectAll()
        self._focus_quantity_timer.start(0)

    def _ensure_quantity_focus(self):
        if not self.qty_edit.hasFocus():
            self.qty_edit.setFocus()
            self.qty_edit.selectAll()

    def _activate_add(self):
        self.add_btn.click()

    def _on_batch_changed(self, idx: int):
        batch_id = self.batch_combo.currentData()
        if batch_id is None:
            self.pack_edit.clear()
            self.expiry_edit.clear()
            self.mrp_edit.clear()
            self.stock_edit.clear()
            return
        batch = SalesDAO.get_batch_by_id(batch_id)
        if not batch and hasattr(self.batch_combo, "_row_dicts"):
            cur_idx = self.batch_combo.currentIndex()
            if 0 <= cur_idx < len(self.batch_combo._row_dicts):
                batch = self.batch_combo._row_dicts[cur_idx]
        if batch:
            self.pack_edit.setText(str(batch.get("pack_size", "")))
            item = self._items_by_id.get(self.item_combo.currentData(), {})
            self.location_edit.setText(
                batch.get("location") or item.get("location", "") or ""
            )
            self.expiry_edit.setText(str(batch.get("expiry", "")))
            mrp_val = float(batch.get("mrp", 0.0) or 0.0)
            self.mrp_edit.setText(f"{mrp_val:.2f}")
            reserved, available = self._availability(batch)
            self.stock_edit.setText(f"{available:.0f}")
            self.stock_edit.setToolTip(
                f"Stored: {batch.get('stock_qty', 0.0):.0f} | "
                f"In bill: {reserved:.0f} | Available: {available:.0f}"
            )
            if batch.get("is_recalled"):
                reason = str(batch.get("recalled_reason") or "").strip() or "No reason specified"
                self.batch_combo.setToolTip(
                    f"[RECALLED] Batch {batch.get('batch_no', '')} is blocked from sale. Reason: {reason}"
                )
            else:
                self.batch_combo.setToolTip("Select a batch for the chosen item")
            self.batch_combo.lineEdit().setCursorPosition(0)

    def refresh_draft_availability(self):
        """Refresh selected batch details and batch-popup labels after a draft change."""
        item_id = self.item_combo.currentData()
        batch_id = self.batch_combo.currentData()
        if item_id is None:
            return
        self._on_item_changed(self.item_combo.currentIndex(), focus_batch=False)
        idx = self.batch_combo.findData(batch_id)
        if idx >= 0:
            self.batch_combo.setCurrentIndex(idx)

    def close_popups(self):
        """Close completion popups and combo popups on all entry combos."""
        if hasattr(self, "_focus_batch_timer"):
            self._focus_batch_timer.stop()
        if hasattr(self, "_focus_quantity_timer"):
            self._focus_quantity_timer.stop()
        for combo in (getattr(self, "item_combo", None), getattr(self, "batch_combo", None)):
            if combo is None:
                continue
            try:
                if hasattr(combo, "close_popup"):
                    combo.close_popup()
                else:
                    completer = combo.completer()
                    if completer is not None:
                        popup = completer.popup()
                        if popup is not None and popup.isVisible():
                            popup.hide()
                    combo.hidePopup()
            except Exception:
                pass

    def reset_batch(self):
        """Reset the Batch input to empty without clearing items if already loaded,
        clearing displayed text, resetting selection to none, and closing dropdown."""
        if hasattr(self, "_focus_batch_timer"):
            self._focus_batch_timer.stop()
        if hasattr(self, "_focus_quantity_timer"):
            self._focus_quantity_timer.stop()
        if hasattr(self, "batch_combo"):
            try:
                if hasattr(self.batch_combo, "close_popup"):
                    self.batch_combo.close_popup()
                else:
                    completer = self.batch_combo.completer()
                    if completer is not None:
                        popup = completer.popup()
                        if popup is not None and popup.isVisible():
                            popup.hide()
                    self.batch_combo.hidePopup()
            except Exception:
                pass
            self.batch_combo.blockSignals(True)
            self.batch_combo.setCurrentIndex(-1)
            line_edit = self.batch_combo.lineEdit()
            if line_edit is not None:
                line_edit.clear()
                if hasattr(self, "batch_combo") and self.batch_combo.count() > 0:
                    line_edit.setPlaceholderText("Select batch")
                else:
                    line_edit.setPlaceholderText("")
            self.batch_combo.blockSignals(False)
        self.pack_edit.clear()
        self.expiry_edit.clear()
        self.mrp_edit.clear()
        self.stock_edit.clear()
        self.stock_edit.setToolTip("")
        self.amount_edit.clear()
        item_id = self.item_combo.currentData() if hasattr(self, "item_combo") else None
        if item_id is not None and hasattr(self, "_items_by_id"):
            item = self._items_by_id.get(item_id, {})
            self.location_edit.setText(item.get("location", "") or "")
        else:
            self.location_edit.clear()

    def clear(self):
        if hasattr(self, "_focus_batch_timer"):
            self._focus_batch_timer.stop()
        if hasattr(self, "_focus_quantity_timer"):
            self._focus_quantity_timer.stop()
        self.close_popups()
        self.item_combo.blockSignals(True)
        self.item_combo.setCurrentIndex(0)
        item_line = self.item_combo.lineEdit()
        if item_line is not None:
            item_line.clear()
        self.item_combo.blockSignals(False)
        self.reset_batch()
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        self.batch_combo.setCurrentIndex(-1)
        b_line = self.batch_combo.lineEdit()
        if b_line is not None:
            b_line.clear()
        self.batch_combo.blockSignals(False)
        self.pack_edit.clear()
        self.location_edit.clear()
        self.expiry_edit.clear()
        self.mrp_edit.clear()
        self.stock_edit.clear()
        self.stock_edit.setToolTip("")
        self.amount_edit.clear()
        self.qty_edit.setText("1")
        self.discount_edit.setText("0.00")
        self._update_item_text_color("")

    def selected_item_id(self) -> int | None:
        """Return the currently selected item's database ID or None."""
        item = self.get_selected_item()
        return item["id"] if item else None

    def selected_batch_id(self) -> int | None:
        """Return the currently selected batch's database ID or None."""
        return self.batch_combo.currentData() if hasattr(self, "batch_combo") else None

    def reload_item_batches(self, keep_batch_id: int | None = None):
        """Reload batches for current item and refresh stock display."""
        item_id = self.selected_item_id()
        if item_id is None:
            return
        self._on_item_changed(self.item_combo.currentIndex(), focus_batch=False)
        if keep_batch_id is not None:
            idx = self.batch_combo.findData(keep_batch_id)
            if idx >= 0:
                self.batch_combo.setCurrentIndex(idx)

    def _on_item_hist(self):
        """Open Item Purchase History dialog for selected medicine, matching Pharma-WINNER."""
        item = self.get_selected_item()
        if not item:
            QMessageBox.information(self, "Item History", "Please select an item first.")
            return

        iid = item.get("id")
        item_text = item.get("item_name") or self.item_combo.currentText().strip()

        from screens.purchase_invoice import _ItemPurchaseHistoryDialog
        parent_window = self.window() if self.window() is not None else self
        dlg = _ItemPurchaseHistoryDialog(parent_window, item_id=iid, item_name=item_text)
        if dlg.exec():
            if getattr(dlg, "selected_batch", None):
                bno = (dlg.selected_batch.get("batch_no") or "").strip()
                if bno and hasattr(self, "batch_combo"):
                    for idx in range(self.batch_combo.count()):
                        text = self.batch_combo.itemText(idx)
                        if text.startswith(bno) or bno in text:
                            self.batch_combo.setCurrentIndex(idx)
                            if hasattr(self, "_on_batch_changed"):
                                self._on_batch_changed(idx)
                            break

    def set_cno(self, text: str):
        """Display preview for unsaved bills, number for saved viewing.

        Unsaved drafts show the next bill-number preview without FY prefix
        (e.g. 1912); flagged provisional, not consumed until Save succeeds.
        Saved viewing shows the actual number. Full value in tooltip.
        """
        try:
            parent = self.parentWidget()
        except Exception:
            parent = None
        try:
            is_draft = bool(getattr(parent, "_provisional_bill_no", True))
            is_saved = bool(getattr(parent, "_saved", False))
            has_invoice = getattr(parent, "_invoice", None) is not None
        except Exception:
            is_draft, is_saved, has_invoice = True, False, False
        if is_draft and not is_saved and not has_invoice:
            try:
                short = _display_bill_no(text) if (text or "").strip() else ""
            except Exception:
                short = (text or "").strip()
            full = f"{(text or short).strip()} (preview, assigned on Save)" if (text or "").strip() else ""
        else:
            try:
                short = _display_bill_no(text) if (text or "").strip() else ""
            except Exception:
                short = (text or "").strip()
            full = (text or "").strip() if short else ""
        try:
            fm = QFontMetrics(self.cno_label.font())
            needed = fm.horizontalAdvance(short) + 16
            compact = max(60, min(int(needed), 115))
            if self.cno_label.minimumWidth() != compact or self.cno_label.maximumWidth() != compact:
                self.cno_label.setFixedWidth(compact)
                try:
                    if getattr(self, "_auto_fit", False):
                        self._refit_to_bar()
                except Exception:
                    pass
            elided = fm.elidedText(short, Qt.ElideRight, max(40, self.cno_label.width()))
        except Exception:
            elided = short
        self.cno_label.setText(elided)
        self.cno_label.setToolTip(full)

    def get_current_data(self) -> dict | None:
        item = self.get_selected_item()
        if item is None:
            return None
        item_id = item["id"]
        batch_index = self.batch_combo.currentIndex()
        batch_id = self.batch_combo.currentData()
        if (batch_id is None or batch_index < 0 or
                self.batch_combo.currentText() != self.batch_combo.itemText(batch_index)):
            current_text = self.batch_combo.currentText().strip()
            resolved = False
            if current_text:
                for idx in range(self.batch_combo.count()):
                    item_text = self.batch_combo.itemText(idx)
                    b_no = item_text.split(" | ")[0].strip()
                    if b_no.upper().startswith("[RECALLED] "):
                        b_no = b_no[len("[RECALLED] "):].strip()
                    if current_text.upper() == b_no.upper() or current_text.upper() == item_text.upper():
                        self.batch_combo.setCurrentIndex(idx)
                        batch_index = idx
                        batch_id = self.batch_combo.itemData(idx)
                        resolved = True
                        break
            if not resolved and (batch_id is None or batch_index < 0 or
                    self.batch_combo.currentText() != self.batch_combo.itemText(batch_index)):
                return None
        batch = SalesDAO.get_batch_by_id(batch_id)
        if not batch or batch.get("item_id") != item_id:
            return None
        tax_structure = item.get("tax_structure", "")
        legacy_tax_id = item.get("legacy_tax_id")
        parsed_gst = parse_gst_percent(tax_structure, legacy_tax_id)
        return {
            "item_id": item_id,
            "item_name": item.get("item_name") or self.item_combo.currentText().split("(")[0].strip(),
            "scheduled": item.get("scheduled", ""),
            "hsn_code": normalize_hsn_code(item.get("hsn_code", "")),
            "tax_structure": tax_structure,
            "legacy_tax_id": legacy_tax_id,
            "gst_percent": float(parsed_gst) if parsed_gst is not None else 0.0,
            "tax_missing": is_item_tax_empty(tax_structure, legacy_tax_id),
            "stock_batch_id": batch_id,
            "pack_size": batch.get("pack_size", ""),
            "location": batch.get("location") or self.location_edit.text(),
            "batch_no": batch["batch_no"],
            "expiry": batch.get("expiry", ""),
            "mrp": batch.get("mrp", 0.0),
            "sale_qty": _safe_float(self.qty_edit.text(), 0.0),
            "discount_amount": _safe_float(self.discount_edit.text()),
            "batch_stock": batch.get("stock_qty", 0.0),
            "draft_qty": self._availability(batch)[0],
            "available_stock": self._availability(batch)[1],
        }

    def restore_row(self, row: _BillItemRow):
        """Restore an existing line item into the entry controls for editing."""
        item_index = self.item_combo.findData(row.item_id)
        if item_index >= 0:
            self.item_combo.blockSignals(True)
            self.item_combo.setCurrentIndex(item_index)
            if self.item_combo.lineEdit():
                self.item_combo.lineEdit().setText(self.item_combo.itemText(item_index))
            self.item_combo.blockSignals(False)

        # Load available batches for this item without focusing
        self._on_item_changed(item_index, focus_batch=False)

        # Restore exact batch
        batch_index = self.batch_combo.findData(row.stock_batch_id)
        if batch_index < 0:
            exp = row.expiry or ""
            label = f"{row.batch_no} | Exp: {exp} | MRP: {row.mrp:.2f}"
            self.batch_combo.addItem(label, row.stock_batch_id)
            batch_index = self.batch_combo.findData(row.stock_batch_id)

        if batch_index >= 0:
            self.batch_combo.setCurrentIndex(batch_index)

        self.pack_edit.setText(str(row.pack_size or ""))
        self.location_edit.setText(str(row.location or ""))
        self.expiry_edit.setText(str(row.expiry or ""))
        self.mrp_edit.setText(f"{row.mrp:.2f}")
        qty_str = f"{row.sale_qty:.0f}" if float(row.sale_qty).is_integer() else f"{row.sale_qty}"
        self.qty_edit.setText(qty_str)
        self.discount_edit.setText(f"{row.discount_amount:.2f}")
        self.amount_edit.setText(f"{row.amount:.2f}")
        self.qty_edit.setFocus()
        self.qty_edit.selectAll()

    def refresh_theme(self) -> None:
        """Re-apply live Day/Night colours in place (state preserved)."""
        try:
            p = palette()
        except Exception:
            return
        try:
            # Entry combos keep their entry metrics; edits keep theirs.
            self.item_combo.refresh_theme()
        except Exception:
            pass
        try:
            self.batch_combo.refresh_theme()
        except Exception:
            pass
        for edit in (self.pack_edit, self.location_edit, self.expiry_edit,
                     self.mrp_edit, self.stock_edit, self.qty_edit,
                     self.discount_edit, self.amount_edit):
            try:
                edit.setStyleSheet(_fresh_edit_style(p))
            except Exception:
                pass
        try:
            self.cno_label.setStyleSheet(
                f"color: {p['text']}; font-size: {TYPE_VALUE}px; font-weight: bold;"
                f"font-family: {FONT_FAMILY}; background: transparent;"
            )
        except Exception:
            pass
        try:
            self.add_btn.setStyleSheet(_fresh_btn_style(p["accent"], p,
                                                        padding="4px 10px", radius="4px"))
        except Exception:
            pass
        try:
            refresh_cs_tree(self)
        except Exception:
            pass
        try:
            self.update()
        except Exception:
            pass


# ======================================================================
# Multiple-bill provisional numbering
# ======================================================================
# Each open bill shows a unique provisional CNo preview in memory only:
# for the active financial year the simple sequential number (e.g. 1911),
# otherwise the legacy convention (e.g. CS-0007).  Provisionals never create
# invoice records and never consume permanent numbers.  The stable internal
# draft id (an int) is kept separately and is never shown in the billing UI.
# At Save the provisional is validated against the database; a conflicting
# preview is replaced by the next free number, so sequential saves can never
# share one permanent CNo.


def _display_bill_no(bill_no: str, patient_name: str | None = None) -> str:
    """Short CNo for the billing UI (display only, never saved).

    Returns numeric-only bill number.
    """
    try:
        return SalesDAO.display_bill_no(bill_no, patient_name=patient_name)
    except Exception:
        from core.doc_formatter import format_document_number
        return format_document_number(bill_no)


def _increment_bill_no(bill_no: str) -> str:
    """Next bill number after *bill_no*, same prefix/width convention."""
    text = (bill_no or '').strip() or 'CS-0000'
    # Plain sequential numbers increment numerically.
    if text.isdigit():
        try:
            return str(int(text) + 1)
        except ValueError:
            return "1"
    idx = text.rfind('-')
    if idx >= 0:
        prefix, num_part = text[:idx + 1], text[idx + 1:]
    else:
        prefix, num_part = 'CS-', text
    try:
        num = int(num_part) + 1
    except ValueError:
        num = 1
    if prefix.upper().startswith("CS-") or num_part.startswith("0"):
        width = max(4 if prefix.upper().startswith("CS-") else len(num_part), len(num_part) if num_part.isdigit() else 4)
        return f"{prefix}{num:0{width}d}"
    return f"{prefix}{num}"


def _resolve_bill_no_for_save(provisional: str) -> str:
    """Permanent CNo to commit for a draft showing *provisional*.

    If the provisional preview is still free in the database, keep it so that
    other open drafts' previews are not displaced.  If it is already taken
    (e.g. another session committed the same number), fall back to the next
    sequential number from committed invoices.
    """
    candidate = (provisional or '').strip()
    # Use the provisional when it is valid and not yet committed.
    if candidate and not SalesDAO.bill_no_exists(candidate):
        return candidate
    # Provisional is empty or already taken — allocate the next free number.
    candidate = SalesDAO.generate_next_bill_no()
    try:
        guard = 0
        while SalesDAO.bill_no_exists(candidate) and guard < 10000:
            candidate = _increment_bill_no(candidate)
            guard += 1
    except Exception:
        candidate = SalesDAO.generate_next_bill_no()
    return candidate


def _is_provisional_state(state: dict | None) -> bool:
    """True when a stored draft snapshot still carries a provisional CNo."""
    if not state:
        return True
    try:
        return bool(state.get('provisional_bill_no', False))
    except Exception:
        return False


# ======================================================================
# Bill Items Table & Qty Inline Editing Delegate
# ======================================================================

class _BillTableWidget(QTableWidget):
    """QTableWidget with keyboard navigation support for inline Qty editing."""

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_F2):
            if self.state() != QAbstractItemView.EditingState:
                row = self.currentRow()
                if 0 <= row < self.rowCount():
                    qty_item = self.item(row, 7)
                    if qty_item and (qty_item.flags() & Qt.ItemIsEditable):
                        self.setCurrentCell(row, 7)
                        self.editItem(qty_item)
                        event.accept()
                        return
        super().keyPressEvent(event)


class _BillQtyDelegate(QStyledItemDelegate):
    """Item delegate for inline editing of the Qty column in Bill Items."""

    def __init__(self, panel: _SalePanel):
        super().__init__(panel._table if hasattr(panel, "_table") else panel)
        self._panel = panel
        self._committing = False
        self.active_editor: QLineEdit | None = None

    def createEditor(self, parent, option, index):
        editor = QLineEdit(parent)
        self.active_editor = editor
        editor.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        editor.setFont(readable_font(TYPE_TABLE_DATA))
        try:
            p = palette()
            editor.setStyleSheet(
                f"QLineEdit {{"
                f"  background-color: {p['input_bg']}; color: {p['text']};"
                f"  border: 1px solid {p['accent']}; border-radius: 2px;"
                f"  padding: 1px 4px; font-size: {TYPE_TABLE_DATA}px; font-family: {FONT_FAMILY};"
                f"}}"
            )
        except Exception:
            pass
        editor.returnPressed.connect(lambda: self._on_return(editor))
        return editor

    def _on_return(self, editor: QLineEdit):
        self.commitData.emit(editor)
        self.closeEditor.emit(editor, QStyledItemDelegate.SubmitModelCache)

    def setEditorData(self, editor: QLineEdit, index):
        val = index.data(Qt.EditRole)
        if val is None:
            val = index.data(Qt.DisplayRole)
        editor.setText(str(val) if val is not None else "")
        # Requirement 3: Preselect current quantity when editing so user can type replacement easily
        QTimer.singleShot(0, editor.selectAll)

    def setModelData(self, editor: QLineEdit, model, index):
        if self._committing:
            return
        self._committing = True
        try:
            row_idx = index.row()
            if not (0 <= row_idx < len(self._panel._item_rows)):
                return
            new_text = editor.text().strip()
            self._panel._update_row_quantity(row_idx, new_text)
        finally:
            self._committing = False

    def destroyEditor(self, editor, index):
        if self.active_editor is editor:
            self.active_editor = None
        super().destroyEditor(editor, index)


# ======================================================================
# Sale Dialog
# ======================================================================

class _SalePanel(QWidget):
    """Inline counter-sale entry panel (Regions B + C of the page layout).

    Owns the same widgets, validation and DAO calls that previously lived
    inside the modal ``_SaleDialog``.  The only change is *who hosts the
    widgets*: the Counter Sale page now embeds this panel directly under
    the history region so the active sale area is always in a fixed
    position.  No transaction logic was changed.

    Layout (top â†’ bottom):
        item entry bar  â†’  current bill table  â†’  bill/customer details
        â†’  totals + actions
    """

    saved = Signal()
    cancelled = Signal()
    totals_changed = Signal(str, str, str)  # bill_no, amount, bill_total

    def __init__(self, parent: QWidget | None = None, *,
                 invoice: dict | None = None,
                 popup_mode: bool = False):
        super().__init__(parent)
        _keep_alive(self)
        self._invoice = invoice
        self._loaded_version: int | None = (
            int(invoice.get("version") or 1) if invoice else None
        )
        # Sales Bill popup layout only.  When true the sale header /
        # customer group are folded into one compact top strip so the popup
        # matches the reference arrangement; the inline Counter Sale panel
        # keeps its original footer layout untouched.
        self._popup_mode = popup_mode
        self._saved = False
        self._last_saved_invoice_id: int | None = None
        # The Sales Bill review popup embeds its own panel; inside it
        # "Save Sale" is already the final step, so it commits instead of
        # opening another popup.
        self._in_review_popup = False
        # Re-entrancy / double-submit guard: a committed panel never commits
        # a second time, so a double-click cannot create two sales.
        self._commit_locked = False
        self._item_rows: list[_BillItemRow] = []
        # An edit has already deducted its original lines from stored stock.
        # Keep that quantity as an allowance while validating the draft; the
        # DAO's existing edit transaction restores old stock then applies the
        # replacement lines atomically on Save.
        self._original_batch_qty: dict[int, float] = {}
        # Other open Counter Sale drafts reserve stock in memory as well.
        # The page supplies this callback; it never writes stock.
        self._other_draft_reserved_qty = lambda _batch_id: 0.0
        self._provisional_bill_no = False
        # Contact number / address / state / GSTIN of each loaded customer, used by the
        # popup's read-only Cnt No / Address fields and GST intra/inter-state split.
        self._customer_contacts: dict[int, str] = {}
        self._customer_addresses: dict[int, str] = {}
        self._customer_states: dict[int, str] = {}
        self._customer_gstins: dict[int, str] = {}
        self._customer_names: dict[int, str] = {}
        self._auto_filled_address_patient: str | None = None
        self._auto_filled_address_text: str | None = None
        self._user_edited_address: bool = False
        self._last_lookup_patient: str | None = None
        self._cn_amount: float = 0.0
        self._dr_amount: float = 0.0
        self._applied_cn_settlements: list[dict] = []
        self._split_manual_edited: bool = False
        self._paid_manual_edited: bool = False
        self._syncing_payment: bool = False
        self._payment_split_status_label: QLabel | None = None
        self._init_payment_split_controls()

        self.setObjectName("SalePanel")
        self.setStyleSheet(
            f"#SalePanel {{ background-color: {_DARK_BG}; }}"
            f"#SalePanel QLabel {{ {_LABEL_STYLE} }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        if self._popup_mode:
            # Reference arrangement for the Sales Bill popup: one compact
            # sale-header / customer strip at the top, then the existing
            # entry bar, bill table and totals below it.
            self._build_header(None)
            self._build_customer_bar(None)
            self._build_totals()
            top_strip = self._build_popup_top_strip()

        # -- Region B: active sale entry (directly below the history) --
        self._entry_bar = _ItemEntryBar(two_row=not self._popup_mode)
        self._entry_bar.set_draft_reservation_provider(self._reserved_for_entry)
        self._entry_bar.load_items()
        root.addWidget(self._entry_bar)

        if self._popup_mode:
            self.apply_popup_entry_widths()

        # -- Region C: current bill table (gets the remaining space) --
        self._build_bill_table()
        root.addWidget(self._table_group, 1)

        if self._popup_mode:
            root.insertWidget(0, top_strip)
            root.addWidget(self._totals_widget)
        else:
            # Compact metadata replaces the former tall Sale Header /
            # Customer panels; the same field objects and data bindings
            # are retained.
            self._build_compact_sale_metadata()
            # The strip's fields (Bill No / Date / Time / Type and
            # Customer / Patient / Doctor) are no longer shown.  Every
            # field and binding is still built exactly as before, so
            # save / load / hold logic is untouched; the strip itself is
            # simply not displayed.
            root.addWidget(self._metadata_strip)
            self._metadata_strip.setVisible(False)

            # -- Totals + actions --
            self._build_totals()
            self.customer_combo.currentIndexChanged.connect(self._recalc_totals)
            root.addWidget(self._totals_widget)

        # Wire add button
        self._entry_bar.add_btn.clicked.connect(self._on_add_item)

        # CNo display mirrors the current bill number (display only).
        self.bill_no_edit.textChanged.connect(self._entry_bar.set_cno)
        self.bill_no_edit.textChanged.connect(self._emit_totals)

        self._set_bill_no()
        self._set_current_datetime()
        self._entry_bar.set_cno(self.bill_no_edit.text())

        if self._popup_mode:
            self._refresh_customer_info()

        if invoice:
            self._populate_invoice(invoice)
        elif self._is_composition_mode():
            self._recalc_totals()

    # ------------------------------------------------------------------
    # Inline lifecycle helpers (reset / load)
    # ------------------------------------------------------------------

    def open_stock_adjustment(self):
        """Open the Stock Adjustment dialog matching Pharma-WINNER workflow."""
        if auth.session.user is not None and not auth.session.has_permission(auth.PERM_STOCK_ADJUSTMENT):
            QMessageBox.warning(self, "Permission denied", f"Permission required: {auth.PERM_STOCK_ADJUSTMENT}")
            return
        from screens.stock_adjustment_dialog import StockAdjustmentDialog
        item_id = self._entry_bar.selected_item_id()
        batch_id = self._entry_bar.selected_batch_id()

        dialog = StockAdjustmentDialog(parent=self, item_id=item_id, stock_batch_id=batch_id)
        dialog.adjustment_saved.connect(self._on_stock_adjustment_applied)
        dialog.exec()

    def _on_stock_adjustment_applied(self, item_id: int, batch_id: int, adj_qty: float, res_qty: float):
        """Handle stock adjustment applied from dialog: refresh entry bar and views."""
        cur_item_id = self._entry_bar.selected_item_id()
        if cur_item_id == item_id:
            self._entry_bar.reload_item_batches(keep_batch_id=batch_id)

    def reset_for_new(self):
        """Reset the form for a brand-new sale (New Sale / after a save)."""
        self._invoice = None
        self._loaded_version = None
        self._saved = False
        self._last_saved_invoice_id = None
        self._commit_locked = False
        self._cn_amount = 0.0
        self._dr_amount = 0.0
        self._applied_cn_settlements = []
        self._item_rows.clear()
        self._original_batch_qty.clear()
        self._refresh_table()
        self._set_bill_no()
        self._set_current_datetime()
        if self.sale_type_combo.count():
            self.sale_type_combo.setCurrentIndex(0)
        for index in range(self.customer_combo.count()):
            if self.customer_combo.itemText(index).strip().upper() in ("WALKIN", "WALKIN CUSTOMER"):
                self.customer_combo.setCurrentIndex(index)
                break
        self.patient_name_edit.clear()
        if hasattr(self, "mobile_edit"):
            self.mobile_edit.set_mobile_number("")
            self._user_edited_mobile = False
            self._auto_filled_mobile_patient = None
            self._auto_filled_mobile_digits = None
        if self.doctor_combo.count():
            self._select_default_doctor()
        self.bill_disc_edit.setText("0.00")
        self._syncing_payment = True
        try:
            self._split_manual_edited = False
            self._paid_manual_edited = False
            self.paid_edit.setText("0.00")
            for w in (self.cash_edit, self.upi_edit, self.card_edit, self.credit_edit):
                w.setText("0.00")
        finally:
            self._syncing_payment = False
        self._entry_bar.load_items()
        self._entry_bar.clear()
        self._recalc_totals()
        self._entry_bar.set_cno(self.bill_no_edit.text())

    def load_invoice(self, invoice: dict):
        """Load an existing sale into the inline area for editing."""
        self.reset_for_new()
        self._invoice = invoice
        self._loaded_version = int(invoice.get("version") or 1) if invoice else None
        self._populate_invoice(invoice)

    def focus_item_name(self):
        """Put the keyboard focus on the Item Name entry."""
        self._entry_bar.item_combo.lineEdit().setFocus()

    # ------------------------------------------------------------------
    # Live draft stock (display/validation only; never writes stock)
    # ------------------------------------------------------------------

    def _draft_qty_for_batch(self, batch_id: int) -> float:
        return sum(r.sale_qty for r in self._item_rows if r.stock_batch_id == batch_id)

    def _reserved_for_entry(self, batch_id: int) -> float:
        """Quantity reserved by this unsaved draft for a batch.

        Existing invoice lines are excluded up to their original quantity:
        their stock will be restored by the established edit workflow before
        the replacement rows are applied on Save.
        """
        return reserved_quantity(
            self._draft_qty_for_batch(batch_id),
            self._original_batch_qty.get(batch_id, 0.0),
        ) + max(0.0, float(self._other_draft_reserved_qty(batch_id) or 0.0))

    def _available_for_batch(self, batch_id: int, stored_stock: float) -> float:
        own_reserved = reserved_quantity(
            self._draft_qty_for_batch(batch_id),
            self._original_batch_qty.get(batch_id, 0.0),
        )
        return max(0.0, float(stored_stock or 0.0) - own_reserved - max(
            0.0, float(self._other_draft_reserved_qty(batch_id) or 0.0)
        ))

    def set_other_draft_reservation_provider(self, provider) -> None:
        """Set ``provider(batch_id)`` for quantities in *other* open drafts."""
        self._other_draft_reserved_qty = provider or (lambda _batch_id: 0.0)
        self._refresh_draft_availability()

    def set_provisional_bill_no(self, preview: str = "") -> None:
        """Set provisional preview (no consume; permanent only on Save).

        The preview uses the regular bill-number format but reserves
        nothing: no invoice record is written and the permanent
        sequence is untouched until Save (see
        :func:`_resolve_bill_no_for_save`).
        """
        # Provisional preview: displayed, never consumed until Save succeeds.
        # Empty preview falls back to a fresh read (recalculated safely).
        self._provisional_bill_no = True
        try:
            if not (preview or "").strip():
                preview = SalesDAO.generate_next_bill_no()
        except Exception:
            preview = preview or ""
        self._full_bill_no = preview
        disp = _display_bill_no(preview)
        try:
            self.bill_no_edit.blockSignals(True)
            self.bill_no_edit.setText(disp)
        finally:
            try:
                self.bill_no_edit.blockSignals(False)
            except Exception:
                pass
        try:
            self.bill_no_edit.setToolTip(f"{preview} (preview, assigned on Save)" if preview else "Unsaved draft")
        except Exception:
            pass
        self._entry_bar.set_cno(disp)

    def _refresh_draft_availability(self):
        self._entry_bar.refresh_draft_availability()

    # ------------------------------------------------------------------
    # Header
    # ------------------------------------------------------------------

    def _build_header(self, parent_layout):
        grp = QGroupBox("Sale Header")
        grp.setStyleSheet(_GROUP_BOX)
        grp.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        grp.setFixedHeight(54)
        grid = QGridLayout(grp)
        grid.setSpacing(10)
        grid.setContentsMargins(8, 14, 8, 4)

        row = 0
        grid.addWidget(self._lbl("Bill No"), row, 0)
        self.bill_no_edit = _make_edit()
        self.bill_no_edit.setReadOnly(True)
        grid.addWidget(self.bill_no_edit, row, 1)

        grid.addWidget(self._lbl("Date"), row, 2)
        self.sale_date = _make_date()
        self.sale_date.setMaximumWidth(130)
        grid.addWidget(self.sale_date, row, 3)

        grid.addWidget(self._lbl("Time"), row, 4)
        self.sale_time_edit = _make_edit()
        self.sale_time_edit.setMaximumWidth(80)
        grid.addWidget(self.sale_time_edit, row, 5)

        grid.addWidget(self._lbl("Type"), row, 6)
        self.sale_type_combo = _make_combo()
        self.sale_type_combo.addItems(["Cash", "Credit", "Credit Card", "UPI"])
        self.sale_type_combo.setMaximumWidth(110)
        self.sale_type_combo.currentIndexChanged.connect(self._on_sale_type_changed)
        grid.addWidget(self.sale_type_combo, row, 7)

        # A None parent layout builds the widgets without showing the group
        # box: the Sales Bill popup places these same widgets in its own top
        # strip instead of repeating the section at the bottom.
        if parent_layout is not None:
            parent_layout.addWidget(grp)
        else:
            # Popup mode: the group box is not shown, but it owns the Bill
            # No / Date / Time widgets, so it must stay referenced.
            self._sale_header_group = grp

    def _build_customer_bar(self, parent_layout):
        grp = QGroupBox("Customer / Doctor")
        grp.setStyleSheet(_GROUP_BOX)
        grp.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        grp.setFixedHeight(54)
        grid = QGridLayout(grp)
        grid.setSpacing(10)
        grid.setContentsMargins(8, 14, 8, 4)

        row = 0
        grid.addWidget(self._lbl("Customer *"), row, 0)
        self.customer_combo = _make_combo()
        self.customer_combo.setMinimumWidth(200)
        grid.addWidget(self.customer_combo, row, 1)

        grid.addWidget(self._lbl("Patient Name"), row, 2)
        self.patient_name_edit = _make_edit()
        grid.addWidget(self.patient_name_edit, row, 3)

        grid.addWidget(self._lbl("Doctor"), row, 4)
        self.doctor_combo = _make_combo()
        self.doctor_combo.setMinimumWidth(160)
        grid.addWidget(self.doctor_combo, row, 5)

        if parent_layout is not None:
            parent_layout.addWidget(grp)
        else:
            # Popup mode: Customer / Patient / Doctor are re-parented into
            # the top strip, so the hidden box only needs to stay alive.
            self._customer_group = grp
        if not hasattr(self, "mobile_edit"):
            self.mobile_edit = MobileNumberLineEdit()
            self.mobile_edit.textEdited.connect(self._on_mobile_edited)
        self._load_customers()
        self._load_doctors()


    def _build_popup_top_strip(self) -> QWidget:
        """Top sale-header strip of the Sales Bill popup.

        ROW 1 (Header): Voucher No | Date | Time
        ROW 2 (Three-column form):
          LEFT:   Cnt No / Type
          MIDDLE: Customer * / Patient Name / Address
          RIGHT:  Doctor / Discount / Paid Amount

        Uses QGridLayout for stable, responsive layout with proper spacing.
        """
        strip = QWidget()
        strip.setObjectName("SalesBillTopStrip")
        strip.setStyleSheet(
            f"#SalesBillTopStrip {{ background-color: {_SURFACE};"
            f"  border-bottom: 1px solid {_BORDER}; }}"
        )
        strip.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

        # Discount and Paid Amount are the panel's own bill-discount / paid
        # boxes. In the popup they are built here instead of in the totals
        # row, so each widget exists exactly once.
        self.bill_disc_edit = _make_edit("0.00")
        self.paid_edit = _make_edit("0.00")

        # Main vertical layout for the strip (compact: single voucher row +
        # compact customer form; freed blue-header space goes to the table).
        main_layout = QVBoxLayout(strip)
        main_layout.setContentsMargins(8, 3, 8, 3)
        main_layout.setSpacing(4)

        # ============================================================
        # ROW 1: Voucher No | Date | Time (compact single metadata row)
        # ============================================================
        header_row = QHBoxLayout()
        header_row.setSpacing(8)

        # Voucher No
        voucher_layout = QHBoxLayout()
        voucher_layout.setSpacing(6)
        voucher_layout.addWidget(self._lbl("Voucher No"))
        self.voucher_no_label = QLabel(self.bill_no_edit.text() or "")
        self.voucher_no_label.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        # Draft previews ("Draft 12 -- Assigned on Save") need room: 230 px
        # keeps the full identifier readable; tooltip carries it as well.
        self.voucher_no_label.setMinimumWidth(230)
        try:
            self.voucher_no_label.setToolTip(self.bill_no_edit.text() or "")
        except Exception:
            pass
        voucher_layout.addWidget(self.voucher_no_label)
        header_row.addLayout(voucher_layout)

        # Date
        date_layout = QHBoxLayout()
        date_layout.setSpacing(6)
        date_layout.addWidget(self._lbl("Date"))
        self.header_date_label = QLabel(self.sale_date.date().toString("dd-MM-yyyy"))
        self.header_date_label.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self.header_date_label.setMinimumWidth(100)
        date_layout.addWidget(self.header_date_label)
        header_row.addLayout(date_layout)

        # Time
        time_layout = QHBoxLayout()
        time_layout.setSpacing(6)
        time_layout.addWidget(self._lbl("Time"))
        self.header_time_label = QLabel(self.sale_time_edit.text() or "--")
        self.header_time_label.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        self.header_time_label.setMinimumWidth(80)
        time_layout.addWidget(self.header_time_label)
        header_row.addLayout(time_layout)

        header_row.addStretch(1)
        main_layout.addLayout(header_row)

        # ============================================================
        # ROW 2: Three-column form layout (proven three-grid structure)
        # ============================================================
        form_row = QHBoxLayout()
        form_row.setSpacing(10)  # Match original outer spacing

        # ---- LEFT COLUMN: Cnt No / Type ----
        left = QGridLayout()
        left.setHorizontalSpacing(10)
        left.setVerticalSpacing(2)
        left.addWidget(self._lbl("Cnt No"), 0, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.cnt_no_edit = _make_edit()
        self.cnt_no_edit.setReadOnly(True)
        _ItemEntryBar._fit(self.cnt_no_edit, 90, 125)
        left.addWidget(self.cnt_no_edit, 0, 1)
        left.addWidget(self._lbl("Type"), 1, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.sale_type_combo.setMinimumWidth(110)
        left.addWidget(self.sale_type_combo, 1, 1)
        form_row.addLayout(left)  # No stretch - fixed width

        # ---- MIDDLE COLUMN: Customer / Patient Name / Address ----
        centre = QGridLayout()
        centre.setHorizontalSpacing(10)
        centre.setVerticalSpacing(2)
        centre.addWidget(self._lbl("Customer *"), 0, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.customer_combo.setMinimumWidth(200)
        centre.addWidget(self.customer_combo, 0, 1)
        centre.addWidget(self._lbl("Patient Name"), 1, 0, Qt.AlignRight | Qt.AlignVCenter)
        plain_patient = self.patient_name_edit
        patient = _DBLookupCombo(
            _patient_name_options, placeholder="Search patient name", width=260,
        )
        self.patient_name_edit = patient
        plain_patient.setParent(None)
        plain_patient.deleteLater()
        centre.addWidget(patient, 1, 1)
        if hasattr(patient, "lineEdit") and patient.lineEdit():
            patient.lineEdit().textChanged.connect(self._on_patient_name_changed)
        patient.completionAccepted.connect(self._on_patient_completion_accepted)
        centre.addWidget(self._lbl("Address"), 2, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.address_edit = _DBLookupCombo(
            _address_options, placeholder="Search saved address", width=300,
        )
        if hasattr(self.address_edit, "lineEdit") and self.address_edit.lineEdit():
            self.address_edit.lineEdit().textEdited.connect(self._on_address_edited)
        self.address_edit.completionAccepted.connect(self._on_address_completion_accepted)
        centre.addWidget(self.address_edit, 2, 1)
        centre.addWidget(self._lbl("Mobile No"), 3, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.mobile_edit = MobileNumberLineEdit()
        self.mobile_edit.setMinimumWidth(200)
        self.mobile_edit.textEdited.connect(self._on_mobile_edited)
        centre.addWidget(self.mobile_edit, 3, 1)
        centre.setColumnStretch(1, 1)  # Stretch fields within centre grid

        # Wrap the middle section so it shares the available width evenly
        # with the right section. Keeping both sections at the same stretch
        # factor prevents a blank band between Address and Doctor.
        centre_container = QWidget()
        centre_container.setLayout(centre)
        form_row.addWidget(centre_container, 1)

        # ---- RIGHT COLUMN: Doctor / Discount / Paid Amount ----
        # All three captions share one fixed width (fits "Paid Amount" at
        # 14 px) so every gap to its box is the grid spacing only.
        right = QGridLayout()
        right.setHorizontalSpacing(10)
        right.setVerticalSpacing(2)
        doctor_label = self._lbl("Doctor")
        doctor_label.setFixedWidth(160)
        right.addWidget(doctor_label, 0, 0, Qt.AlignLeft | Qt.AlignVCenter)
        self._make_doctor_lookup()
        self.doctor_combo.setMinimumWidth(190)
        right.addWidget(self.doctor_combo, 0, 1)
        discount_label = self._lbl("Discount")
        discount_label.setFixedWidth(160)
        right.addWidget(discount_label, 1, 0, Qt.AlignLeft | Qt.AlignVCenter)
        self.bill_disc_edit.setMinimumWidth(100)
        self.bill_disc_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right.addWidget(self.bill_disc_edit, 1, 1)
        paid_label = self._lbl("Paid Amount")
        paid_label.setFixedWidth(160)
        right.addWidget(paid_label, 2, 0, Qt.AlignLeft | Qt.AlignVCenter)
        self.paid_edit.setMinimumWidth(100)
        self.paid_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        right.addWidget(self.paid_edit, 2, 1)
        right.setColumnStretch(1, 1)  # Stretch right fields
        form_row.addLayout(right, 1)

        main_layout.addLayout(form_row)

        # Explicit tab chain through the top strip (applied after form_row
        # is attached so left, centre_container and right share one window).
        safe_set_tab_order(self.sale_type_combo, self.customer_combo)
        safe_set_tab_order(self.customer_combo, self.patient_name_edit)
        safe_set_tab_order(self.patient_name_edit, self.address_edit)
        safe_set_tab_order(self.address_edit, self.mobile_edit)
        safe_set_tab_order(self.mobile_edit, self.doctor_combo)
        safe_set_tab_order(self.doctor_combo, self.bill_disc_edit)
        safe_set_tab_order(self.bill_disc_edit, self.paid_edit)

        saving_row = QHBoxLayout()
        saving_row.setContentsMargins(0, 2, 8, 2)
        saving_row.setSpacing(6)
        saving_row.addStretch(1)

        lbl_cs = QLabel("Customer Saving:")
        lbl_cs.setStyleSheet(f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold; background: transparent;")
        saving_row.addWidget(lbl_cs)

        self.strip_saving_label = QLabel("0.00")
        self.strip_saving_label.setFixedWidth(80)
        self.strip_saving_label.setAlignment(Qt.AlignCenter)
        self.strip_saving_label.setStyleSheet(
            f"background-color: {_SURFACE}; color: {_TEXT}; border: 1px solid {_BORDER}; "
            f"border-radius: 2px; font-size: {TYPE_VALUE}px; font-weight: bold; padding: 2px 4px;"
        )
        saving_row.addWidget(self.strip_saving_label)

        saving_row.addSpacing(12)

        lbl_yr = QLabel("Yours:")
        lbl_yr.setStyleSheet(f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold; background: transparent;")
        saving_row.addWidget(lbl_yr)

        self.strip_yours_label = QLabel("0.00")
        self.strip_yours_label.setFixedWidth(80)
        self.strip_yours_label.setAlignment(Qt.AlignCenter)
        self.strip_yours_label.setStyleSheet(
            f"background-color: {_SURFACE}; color: {_TEXT}; border: 1px solid {_BORDER}; "
            f"border-radius: 2px; font-size: {TYPE_VALUE}px; font-weight: bold; padding: 2px 4px;"
        )
        saving_row.addWidget(self.strip_yours_label)

        main_layout.addLayout(saving_row)

        # Discount / Paid recalculate through the same wiring as the panel.
        self.bill_disc_edit.textChanged.connect(self._recalc_totals)
        self.paid_edit.textChanged.connect(self._on_paid_edit_changed)
        self.paid_edit.textChanged.connect(self._recalc_totals)

        # Cnt No / Address / GST split follow the selected customer.
        self.customer_combo.currentIndexChanged.connect(self._refresh_customer_info)
        self.customer_combo.currentIndexChanged.connect(self._recalc_totals)
        self.customer_combo.currentIndexChanged.connect(self._update_payment_split_banner)

        # Keep voucher/date/time labels in sync with edits
        self.bill_no_edit.textChanged.connect(self._update_header_labels)
        self.sale_date.dateChanged.connect(self._update_header_labels)
        self.sale_time_edit.textChanged.connect(self._update_header_labels)

        return strip

    def _update_header_labels(self):
        """Keep the header row labels in sync with the editable fields."""
        if hasattr(self, 'voucher_no_label'):
            try:
                is_draft = bool(getattr(self, "_provisional_bill_no", True))
                is_saved = bool(getattr(self, "_saved", False))
                has_invoice = getattr(self, "_invoice", None) is not None
            except Exception:
                is_draft, is_saved, has_invoice = True, False, False
            if is_draft and not is_saved and not has_invoice:
                short, full = "Draft", "Unsaved draft (number assigned on Save)"
            else:
                try:
                    raw_bno = getattr(self, "_full_bill_no", None) or self.bill_no_edit.text()
                    patient_for_display = (
                        self.patient_name_edit.text()
                        if getattr(self, "_invoice", None) is not None else None
                    )
                    short = (
                        _display_bill_no(raw_bno, patient_name=patient_for_display)
                        if (raw_bno or "").strip() else ""
                    )
                except Exception:
                    short = self.bill_no_edit.text()
                    full = ""
                else:
                    full = raw_bno if short else ""
            self.voucher_no_label.setText(short)
            try:
                self.voucher_no_label.setToolTip(
                    f"Full Voucher: {full}" if full else ""
                )
            except Exception:
                pass
        if hasattr(self, 'header_date_label'):
            self.header_date_label.setText(self.sale_date.date().toString("dd-MM-yyyy"))
        if hasattr(self, 'header_time_label'):
            self.header_time_label.setText(self.sale_time_edit.text() or "--")

    def _popup_cno_slot_width(self) -> int:
        """Compact CNo slot measured from the actual bill number text.

        Simple numbers (1911) need only ~60 px; long FY numbers need more.
        Measuring keeps the complete number visible without clipping while
        leaving the maximum remainder for Item/Batch.  Clamped so one very
        long number can never starve the search fields.
        """
        try:
            # Mirror set_cno(): unsaved drafts show Draft, saved show number.
            # Measuring the displayed text keeps Draft compact while saved
            # numbers get the width they need (clamped so Item/Batch keep
            # their share).
            try:
                is_draft = bool(getattr(self, "_provisional_bill_no", True))
                is_saved = bool(getattr(self, "_saved", False))
                has_invoice = getattr(self, "_invoice", None) is not None
            except Exception:
                is_draft, is_saved, has_invoice = True, False, False
            try:
                if is_draft and not is_saved and not has_invoice:
                    short = "Draft"
                else:
                    raw = (self.bill_no_edit.text() or "").strip()
                    short = _display_bill_no(raw) if raw else ""
            except Exception:
                short = ""
            font = readable_font(TYPE_VALUE, bold=True)
            needed = QFontMetrics(font).horizontalAdvance(short) + 16
            return max(_POPUP_CNO_MIN_WIDTH, min(int(needed), _POPUP_CNO_MAX_WIDTH))
        except Exception:
            return _POPUP_CNO_WIDTH

    def apply_popup_entry_widths(self, available_width: int | None = None):
        """Size the popup's single Item Entry row so nothing overlaps.

        The row keeps its existing order, widgets, labels and behaviour —
        CNo, Item, Batch, Pack, Loc, Exp, MRP, Avail, Qty, Disc, Amt, + Add.
        Twelve fields plus their labels are simply wider than the popup, so
        instead of fixed guesses this measures what the row's labels, gaps
        and margins already consume and shares the rest across the fields in
        proportion to their comfortable sizes.  The sum is forced to the
        remaining space, so the row always lands on exactly one line with
        every field clear of its neighbour.

        Sizing stays inside Qt's layout system (minimum == maximum width on
        each field); no widget is positioned by coordinates.

        The Counter Sale screen is untouched: it keeps the entry bar's own
        widths because this runs only in popup mode.
        """
        bar = self._entry_bar
        # The popup measures and pins these widths itself, so the row must
        # stop re-fitting them the moment a resize would undo this work.
        bar.set_auto_fit(False)
        layout = bar.layout()
        if available_width is None:
            available_width = bar.width()

        # Compact spacers and captions for popup mode first
        for index in range(layout.count()):
            item = layout.itemAt(index)
            spacer = item.spacerItem()
            if spacer is not None:
                spacer.changeSize(2, 0, QSizePolicy.Fixed, QSizePolicy.Minimum)
        layout.invalidate()

        self._pin_popup_entry_captions()

        # What the row spends before any field: every label, every gap and
        # the bar's own margins.
        spent = (layout.spacing() * max(layout.count() - 1, 0)
                 + layout.contentsMargins().left()
                 + layout.contentsMargins().right())
        captions = 0
        for index in range(layout.count()):
            item = layout.itemAt(index)
            spacer = item.spacerItem()
            if spacer is not None:
                # The column seams are real spacer items.  The gap count
                # above only charges the layout's per-item spacing, so each
                # spacer's own width has to be measured too — otherwise the
                # fields would be sized as if the seams cost nothing.
                spent += spacer.sizeHint().width()
                continue
            widget = item.widget()
            if widget is None or widget.isHidden():
                continue
            if widget is bar.cno_label:
                # Compact measured slot (not the label's wide sizeHint).
                try:
                    cno_w = self._popup_cno_slot_width()
                except Exception:
                    cno_w = _POPUP_CNO_WIDTH
                bar.cno_label.setFixedWidth(cno_w)
                spent += cno_w
            elif isinstance(widget, QLabel):
                spent += widget.width()
                captions += 1
            elif isinstance(widget, QPushButton) and widget is not bar.add_btn:
                spent += widget.sizeHint().width()

        # Comfortable size per field: (attribute, preferred width, usable floor).
        # Item/Batch lead with wider targets now that CNo is compact and
        # the dialog itself is larger. Every field has a defined floor so none
        # can shrink to 4-6px and overlap.
        preferred = (
            ("item_combo", 280, 130),
            ("batch_combo", 150, 100),
            ("pack_edit", 58, 38),
            ("location_edit", 72, 40),
            ("expiry_edit", 115, 76),
            ("mrp_edit", 92, 54),
            ("stock_edit", 72, 40),
            ("qty_edit", 58, 38),
            ("discount_edit", 72, 42),
            ("amount_edit", 92, 62),
            ("add_btn", 70, 62),
        )
        floors = {a: f for a, _, f in preferred}
        floor_total = sum(floors.values())
        room = max(0, available_width - spent)

        if room <= floor_total:
            if floor_total > 0 and room < floor_total:
                widths = {a: max(_ENTRY_MIN_DRAWABLE, f * room // floor_total) for a, f in floors.items()}
            else:
                widths = dict(floors)
        else:
            widths = dict(floors)
            surplus = room - floor_total
            headroom = {a: max(0, w - floors[a]) for a, w, _ in preferred}
            total_headroom = sum(headroom.values())
            if surplus <= total_headroom and total_headroom > 0:
                allocated = 0
                for a in floors:
                    share = surplus * headroom[a] // total_headroom
                    widths[a] += share
                    allocated += share
                widths["item_combo"] += surplus - allocated
            else:
                for a, w, _ in preferred:
                    widths[a] = w
                widths["item_combo"] += surplus - total_headroom

        for attribute, comfortable, floor in preferred:
            widget = getattr(bar, attribute)
            width = widths[attribute]
            _ItemEntryBar._fit(widget, width, width)

        # Re-render CNo now that the slot has its final width (it may have
        # been elided against a zero width before layout).
        try:
            bar.set_cno(self.bill_no_edit.text())
        except Exception:
            pass
        self._fit_popup_entry_row_to_width(available_width, preferred)

    def _fit_popup_entry_row_to_width(self, available_width: int,
                                      preferred) -> None:
        """Trim the Item field if the row still does not fit the window.

        The widths above are computed from measured label and gap sizes, but
        Qt's own rounding can leave the row a pixel or two long.  Rather than
        let a caption or a field be squeezed, the Item field — which has the
        most room to give — absorbs the difference, never dropping below its
        usable minimum.
        """
        bar = self._entry_bar
        layout = bar.layout()

        def required_width() -> int:
            total = (layout.spacing() * max(layout.count() - 1, 0)
                     + layout.contentsMargins().left()
                     + layout.contentsMargins().right())
            for index in range(layout.count()):
                item = layout.itemAt(index)
                spacer = item.spacerItem()
                if spacer is not None:
                    # Same reasoning as apply_popup_entry_widths: a seam is a
                    # real width the row has to fit, not a free gap.
                    total += spacer.sizeHint().width()
                    continue
                widget = item.widget()
                if widget is None or widget.isHidden():
                    continue
                if widget is bar.cno_label:
                    try:
                        total += self._popup_cno_slot_width()
                    except Exception:
                        total += _POPUP_CNO_WIDTH
                elif isinstance(widget, QLabel):
                    total += widget.maximumWidth()
                else:
                    total += widget.maximumWidth()
            return total

        overflow = required_width() - available_width
        item = bar.item_combo
        floor = {attribute: smallest
                for attribute, _comfortable, smallest in preferred}["item_combo"]
        if overflow > 0:
            width = max(floor, item.maximumWidth() - overflow)
            _ItemEntryBar._fit(item, width, width)

    def _pin_popup_entry_captions(self):
        """Stop the row's captions being squeezed by the fields.

        Each caption is held at a compact width suitable for popup dialogs.
        """
        bar = self._entry_bar
        font = readable_font(TYPE_FORM_LABEL, bold=True)
        for index in range(bar.layout().count()):
            widget = bar.layout().itemAt(index).widget()
            if isinstance(widget, QLabel) and widget is not bar.cno_label:
                widget.setFont(font)
                txt = widget.text().strip()
                fm = widget.fontMetrics()
                width = min(max(18, fm.horizontalAdvance(txt) + 2), 36)
                widget.setMinimumWidth(width)
                widget.setMaximumWidth(width)
                widget.setContentsMargins(0, 0, 0, 0)


    def _make_doctor_lookup(self):
        """Doctor becomes a click-to-open database dropdown in the popup.

        The rows stay exactly the doctors loaded from the ``doctors`` table
        (same ids, same order, ``-- None --`` placeholder first).  The popup
        only appends the specialty the table already stores, so the list is
        readable at a glance, and enables the same click-to-open list the
        item and batch fields use.  Selection keeps storing ``doctor_id``, so
        the saved bill is unchanged.
        """
        self.doctor_combo.show_all_completions_on_click(True)
        for row, doctor in enumerate(DoctorDAO.get_all()):
            specialty = (doctor.get("specialty") or "").strip()
            if not specialty:
                continue
            index = row + 1  # row 0 is the "-- None --" placeholder
            if index < self.doctor_combo.count():
                self.doctor_combo.setItemText(
                    index, f"{doctor['doctor_name']} - {specialty}"
                )

    def _refresh_customer_info(self, *_args):
        """Mirror the selected customer's contact number and address.

        Setting the address only replaces the text; the saved-address
        suggestions stay loaded, so the user can still pick another one.
        Patient and Doctor are never touched here.
        """
        if not hasattr(self, "cnt_no_edit"):
            return
        cid = self.customer_combo.currentData()
        self.cnt_no_edit.setText(self._customer_contacts.get(cid, ""))
        if hasattr(self, "mobile_edit"):
            cust_cnt = self._customer_contacts.get(cid, "")
            if cust_cnt and not getattr(self, "_user_edited_mobile", False):
                self.mobile_edit.set_mobile_number(cust_cnt)
                self._auto_filled_mobile_patient = None
                self._auto_filled_mobile_digits = self.mobile_edit.get_digits()
        cust_addr = self._customer_addresses.get(cid, "")
        if cust_addr:
            self.address_edit.setText(cust_addr)
            self._auto_filled_address_patient = None
            self._auto_filled_address_text = None
        else:
            pat = self.patient_name_edit.text().strip() if hasattr(self, "patient_name_edit") else ""
            if pat:
                self._update_address_for_patient(pat)
            elif getattr(self, "_auto_filled_address_patient", None):
                self.address_edit.setText("")
                self._auto_filled_address_patient = None
                self._auto_filled_address_text = None

    def _remarks_text(self) -> str:
        """Bill remarks typed in the popup's Remarks box.

        Only the Sales Bill popup owns a Remarks box; everywhere else the
        stored remarks stay empty exactly as before.
        """
        box = getattr(self, "remarks_edit", None)
        if box is None:
            return ""
        if hasattr(box, "toPlainText"):
            return box.toPlainText().strip()
        return box.text().strip()


    def _build_compact_sale_metadata(self):
        """Small two-line metadata strip; no standalone Sale Header panel.

        Row 1 carries the bill identity (Bill No / Date / Time / Type) with
        balanced, content-sized widths and a trailing stretch.  Row 2 gives
        Customer / Patient / Doctor the full remaining width instead of
        forcing them through the same columns as row 1 â€” the two rows are
        independent, so neither row is squeezed by the other.
        """
        self._metadata_strip = QWidget()
        self._metadata_strip.setObjectName("CompactSaleMetadata")
        self._metadata_strip.setFixedHeight(_METADATA_STRIP_HEIGHT)
        self._metadata_strip.setStyleSheet(
            f"#CompactSaleMetadata {{ background-color: {_DARK_BG}; "
            f"border-top: 1px solid {_BORDER}; border-bottom: 1px solid {_BORDER}; }}"
        )
        outer = QVBoxLayout(self._metadata_strip)
        outer.setContentsMargins(8, 3, 8, 3)
        outer.setSpacing(2)

        # -- Row 1: bill identity ---------------------------------------
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(5)

        row1.addWidget(self._compact_lbl("Bill No"))
        self.bill_no_edit = _make_compact_edit(height=_METADATA_CONTROL_HEIGHT)
        self.bill_no_edit.setReadOnly(True)
        # Full FY bill numbers (e.g. "2026-2027-Cash-0015") and draft labels
        # ("Draft 12 — Assigned on Save") must read in full: a minimum width
        # (not fixed) lets the field grow with the row, and the tooltip always
        # carries the complete identifier.
        self.bill_no_edit.setMinimumWidth(250)
        self.bill_no_edit.setAlignment(Qt.AlignCenter)
        self.bill_no_edit.setToolTip(self.bill_no_edit.text())
        try:
            self.bill_no_edit.textChanged.connect(self.bill_no_edit.setToolTip)
        except Exception:
            pass
        row1.addWidget(self.bill_no_edit, 1)

        row1.addWidget(self._compact_lbl("Date"))
        self.sale_date = _make_compact_date()
        self.sale_date.setFixedWidth(112)
        row1.addWidget(self.sale_date)

        row1.addWidget(self._compact_lbl("Time"))
        self.sale_time_edit = _make_compact_edit(height=_METADATA_CONTROL_HEIGHT)
        self.sale_time_edit.setFixedWidth(70)
        self.sale_time_edit.setAlignment(Qt.AlignCenter)
        row1.addWidget(self.sale_time_edit)

        row1.addWidget(self._compact_lbl("Type"))
        self.sale_type_combo = _make_compact_combo()
        self.sale_type_combo.addItems(["Cash", "Credit", "Credit Card"])
        self.sale_type_combo.setFixedWidth(110)
        row1.addWidget(self.sale_type_combo)

        row1.addStretch(1)
        outer.addLayout(row1)

        # -- Row 2: customer / patient / doctor -------------------------
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(5)

        row2.addWidget(self._compact_lbl("Customer *"))
        self.customer_combo = _make_compact_combo()
        self.customer_combo.setMinimumWidth(200)
        row2.addWidget(self.customer_combo, 3)

        row2.addWidget(self._compact_lbl("Patient"))
        self.patient_name_edit = _make_compact_edit(height=_METADATA_CONTROL_HEIGHT)
        self.patient_name_edit.setMinimumWidth(150)
        self.patient_name_edit.textChanged.connect(self._on_patient_name_changed)
        row2.addWidget(self.patient_name_edit, 3)

        row2.addWidget(self._compact_lbl("Doctor"))
        self.doctor_combo = _make_compact_combo()
        self.doctor_combo.setMinimumWidth(160)
        row2.addWidget(self.doctor_combo, 2)

        outer.addLayout(row2)

        if not hasattr(self, "mobile_edit"):
            self.mobile_edit = MobileNumberLineEdit()
            self.mobile_edit.textEdited.connect(self._on_mobile_edited)
        self.customer_combo.currentIndexChanged.connect(self._refresh_customer_info)
        self._load_customers()
        self._load_doctors()

    def _on_mobile_edited(self, _text: str):
        self._user_edited_mobile = True
        self._auto_filled_mobile_patient = None
        self._auto_filled_mobile_digits = None

    def focus_patient_name(self):
        """Put keyboard focus on the Patient Name entry and select all text so typing replaces it."""
        try:
            combo = getattr(self, "patient_name_edit", None)
            if combo is not None and combo.isVisible():
                target = combo.lineEdit() if hasattr(combo, "lineEdit") and combo.lineEdit() else combo
                target.setFocus(Qt.OtherFocusReason)
                if hasattr(target, "selectAll") and hasattr(target, "text") and target.text():
                    target.selectAll()
                elif hasattr(target, "setCursorPosition"):
                    target.setCursorPosition(len(target.text() if hasattr(target, "text") else ""))
                return
            self.focus_item_name()
        except Exception:
            pass

    def _on_address_edited(self, text: str):
        self._user_edited_address = True
        self._auto_filled_address_patient = None
        self._auto_filled_address_text = None
        if hasattr(self.address_edit, "set_patient_addresses"):
            self.address_edit.set_patient_addresses(None)

    def _on_address_selected(self, index: int):
        if index >= 0:
            self._user_edited_address = True

    def _on_address_completion_accepted(self):
        self._user_edited_address = True
        self._auto_filled_address_patient = None
        self._auto_filled_address_text = None

    def _on_patient_completion_accepted(self):
        text = self.patient_name_edit.text() if hasattr(self, "patient_name_edit") else ""
        selected_data = getattr(self.patient_name_edit, "_selected_item_data", None)
        if selected_data and getattr(selected_data, "address", None):
            addr = selected_data.address
            if hasattr(self.address_edit, "set_patient_addresses"):
                self.address_edit.set_patient_addresses([addr])
            self.address_edit.setText(addr)
            self._auto_filled_address_patient = selected_data.name
            self._auto_filled_address_text = addr
            self._user_edited_address = False
        else:
            self._update_address_for_patient(text)

        if selected_data and getattr(selected_data, "contact_no", None) and not getattr(self, "_user_edited_mobile", False):
            mob = selected_data.contact_no
            if hasattr(self, "mobile_edit"):
                self.mobile_edit.set_mobile_number(mob)
                self._auto_filled_mobile_patient = getattr(selected_data, "name", text)
                self._auto_filled_mobile_digits = self.mobile_edit.get_digits()
                self._user_edited_mobile = False
        else:
            self._update_mobile_for_patient(text)

    def _on_patient_name_changed(self, text: str):
        import re
        m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", (text or "").strip())
        if m and m.group(1).strip() and m.group(2).strip():
            clean_name = m.group(1).strip()
            embedded_addr = m.group(2).strip()
            if hasattr(self, "patient_name_edit"):
                self.patient_name_edit.blockSignals(True)
                if hasattr(self.patient_name_edit, "setEditText"):
                    self.patient_name_edit.setEditText(clean_name)
                elif hasattr(self.patient_name_edit, "setText"):
                    self.patient_name_edit.setText(clean_name)
                self.patient_name_edit.blockSignals(False)
            text = clean_name
            if hasattr(self, "address_edit") and not getattr(self, "_user_edited_address", False):
                if hasattr(self.address_edit, "set_patient_addresses"):
                    self.address_edit.set_patient_addresses([embedded_addr])
                self.address_edit.setText(embedded_addr)
                self._auto_filled_address_patient = clean_name
                self._auto_filled_address_text = embedded_addr
                self._user_edited_address = False

        full_bno = getattr(self, "_full_bill_no", None)
        if full_bno and getattr(self, "_invoice", None) is not None:
            disp_pat = "" if is_walkin_name(text) else text
            disp = _display_bill_no(full_bno, patient_name=disp_pat)
            self.bill_no_edit.blockSignals(True)
            self.bill_no_edit.setText(disp)
            self.bill_no_edit.blockSignals(False)
            self.bill_no_edit.setToolTip(
                f"Full Bill No: {full_bno}" if disp and full_bno else ""
            )
            self._update_header_labels()
            try:
                self._entry_bar.set_cno(disp)
            except Exception:
                pass
        self._update_address_for_patient(text)
        self._update_mobile_for_patient(text)

    def _update_address_for_patient(self, text: str):
        if not hasattr(self, "address_edit"):
            return

        norm = " ".join((text or "").split()).strip()
        import re
        m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", norm)
        embedded_addr = ""
        if m and m.group(1).strip() and m.group(2).strip():
            clean_name = m.group(1).strip()
            embedded_addr = m.group(2).strip()
            if hasattr(self, "patient_name_edit"):
                curr = self.patient_name_edit.text().strip() if hasattr(self.patient_name_edit, "text") else ""
                if curr == norm:
                    self.patient_name_edit.blockSignals(True)
                    if hasattr(self.patient_name_edit, "setEditText"):
                        self.patient_name_edit.setEditText(clean_name)
                    elif hasattr(self.patient_name_edit, "setText"):
                        self.patient_name_edit.setText(clean_name)
                    self.patient_name_edit.blockSignals(False)
            norm = clean_name

        # If patient name is genuinely empty or whitespace or WALKIN:
        if not norm or norm.upper() in ("WALKIN", "WALKIN CUSTOMER"):
            if getattr(self, "_auto_filled_address_patient", None):
                self.address_edit.setText("")
                self._auto_filled_address_patient = None
                self._auto_filled_address_text = None
            if hasattr(self.address_edit, "set_patient_addresses"):
                self.address_edit.set_patient_addresses(None)
            self._last_lookup_patient = None
            return

        # When the patient name changes, refresh the address suggestions and
        # clear a previously auto-filled address if it belongs to a different patient.
        prev_patient = getattr(self, "_auto_filled_address_patient", None)
        if prev_patient and prev_patient.upper() != norm.upper():
            curr_addr = self.address_edit.text().strip()
            auto_text = getattr(self, "_auto_filled_address_text", "")
            if curr_addr == auto_text or not getattr(self, "_user_edited_address", False):
                self.address_edit.setText("")
                self._auto_filled_address_patient = None
                self._auto_filled_address_text = None
                self._user_edited_address = False

        if getattr(self, "_user_edited_address", False):
            # User manually edited/entered this address: do not overwrite it.
            return

        addresses = CustomerDAO.get_saved_addresses_for_patient(norm)
        if embedded_addr and not addresses:
            addresses = [embedded_addr]
        self._last_lookup_patient = norm

        if len(addresses) == 1:
            addr = addresses[0]
            if hasattr(self.address_edit, "set_patient_addresses"):
                self.address_edit.set_patient_addresses(addresses)
            self.address_edit.setText(addr)
            self._auto_filled_address_patient = norm
            self._auto_filled_address_text = addr
            self._user_edited_address = False
        elif len(addresses) > 1:
            if hasattr(self.address_edit, "set_patient_addresses"):
                self.address_edit.set_patient_addresses(addresses)
            if getattr(self, "_auto_filled_address_patient", None):
                self.address_edit.setText("")
                self._auto_filled_address_patient = None
                self._auto_filled_address_text = None
            if hasattr(self.address_edit, "show_dropdown"):
                self.address_edit.show_dropdown()
        else:
            if hasattr(self.address_edit, "set_patient_addresses"):
                self.address_edit.set_patient_addresses(None)
            if getattr(self, "_auto_filled_address_patient", None):
                self.address_edit.setText("")
                self._auto_filled_address_patient = None
                self._auto_filled_address_text = None

    def _update_mobile_for_patient(self, text: str):
        if not hasattr(self, "mobile_edit"):
            return

        norm = " ".join((text or "").split()).strip()
        import re
        m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", norm)
        if m and m.group(1).strip():
            norm = m.group(1).strip()

        # If patient name is genuinely empty or whitespace or WALKIN:
        if not norm or norm.upper() in ("WALKIN", "WALKIN CUSTOMER"):
            if getattr(self, "_auto_filled_mobile_patient", None):
                self.mobile_edit.set_mobile_number("")
                self._auto_filled_mobile_patient = None
                self._auto_filled_mobile_digits = None
            return

        # When the patient name changes, clear previously auto-filled mobile if it belongs to a different patient
        prev_patient = getattr(self, "_auto_filled_mobile_patient", None)
        if prev_patient and prev_patient.upper() != norm.upper():
            curr_digits = self.mobile_edit.get_digits()
            auto_digits = getattr(self, "_auto_filled_mobile_digits", "")
            if curr_digits == auto_digits or not getattr(self, "_user_edited_mobile", False):
                self.mobile_edit.set_mobile_number("")
                self._auto_filled_mobile_patient = None
                self._auto_filled_mobile_digits = None
                self._user_edited_mobile = False

        if getattr(self, "_user_edited_mobile", False):
            # User manually edited/entered this mobile: do not overwrite it.
            return

        saved_mobile = CustomerDAO.get_saved_mobile_for_patient(norm)
        if saved_mobile:
            self.mobile_edit.set_mobile_number(saved_mobile)
            self._auto_filled_mobile_patient = norm
            self._auto_filled_mobile_digits = self.mobile_edit.get_digits()
            self._user_edited_mobile = False
        else:
            if getattr(self, "_auto_filled_mobile_patient", None):
                self.mobile_edit.set_mobile_number("")
                self._auto_filled_mobile_patient = None
                self._auto_filled_mobile_digits = None

    def _load_customers(self):
        self._customer_contacts.clear()
        self._customer_addresses.clear()
        self._customer_states.clear()
        self._customer_gstins.clear()
        self._customer_names.clear()
        customers = CustomerDAO.get_all()
        self.customer_combo.addItem("-- Select Customer --", None)
        for c in customers:
            self.customer_combo.addItem(c["customer_name"], c["id"])
            # Kept for the popup's read-only Cnt No / Address display.  The
            # customer rows are already loaded here, so no extra query runs.
            self._customer_contacts[c["id"]] = c.get("contact_no") or ""
            self._customer_addresses[c["id"]] = c.get("address") or ""
            self._customer_states[c["id"]] = c.get("state") or ""
            self._customer_gstins[c["id"]] = (
                c.get("gstin") or c.get("ledger_tax_no") or ""
            )
            self._customer_names[c["id"]] = c.get("customer_name") or ""
        # Try to default to WALKIN
        for i in range(self.customer_combo.count()):
            if self.customer_combo.itemText(i).strip().upper() in ("WALKIN", "WALKIN CUSTOMER"):
                self.customer_combo.setCurrentIndex(i)
                break

    def _select_default_doctor(self):
        """Default to DR.K.N.GHORPADE if available in the doctors list,
        otherwise fall back to index 0 (-- None --).
        """
        for i in range(self.doctor_combo.count()):
            text = self.doctor_combo.itemText(i).upper()
            if "GHORPADE" in text:
                self.doctor_combo.setCurrentIndex(i)
                return
        if self.doctor_combo.count() > 0:
            self.doctor_combo.setCurrentIndex(0)

    def _load_doctors(self):
        doctors = DoctorDAO.get_all()
        self.doctor_combo.addItem("-- None --", None)
        for d in doctors:
            self.doctor_combo.addItem(d["doctor_name"], d["id"])
        self._select_default_doctor()

    def _set_bill_no(self):
        # Unsaved preview: next number without FY prefix, flagged provisional.
        # Read-only preview (no consume); permanent assigned transactionally
        # only when Save succeeds.
        if not self._invoice:
            self._provisional_bill_no = True
            try:
                preview = SalesDAO.generate_next_bill_no()
            except Exception:
                preview = ""
            self._full_bill_no = preview
            disp = _display_bill_no(preview)
            try:
                self.bill_no_edit.blockSignals(True)
                self.bill_no_edit.setText(disp)
            finally:
                try:
                    self.bill_no_edit.blockSignals(False)
                except Exception:
                    pass
            try:
                self.bill_no_edit.setToolTip(f"{preview} (preview, assigned on Save)" if preview else "Unsaved draft")
            except Exception:
                pass

    def _set_current_datetime(self):
        now = datetime.now()
        from PySide6.QtCore import QDate
        self.sale_date.setDate(QDate(now.year, now.month, now.day))
        self.sale_time_edit.setText(now.strftime("%H:%M"))

    # ------------------------------------------------------------------
    # Bill table
    # ------------------------------------------------------------------

    def _build_bill_table(self):
        self._table_group = QGroupBox("Bill Items")
        self._table_group.setStyleSheet(_GROUP_BOX)
        layout = QVBoxLayout(self._table_group)
        layout.setContentsMargins(8, 20, 8, 8)

        self._table = _BillTableWidget()
        self._table.setColumnCount(11)
        self._table.setHorizontalHeaderLabels([
            "#", "Item Name", "Pack Size", "Location", "Batch No",
            "Expiry", "MRP", "Qty", "Disc Amt", "Amount", "Del"
        ])
        self._table.setEditTriggers(
            QAbstractItemView.DoubleClicked |
            QAbstractItemView.SelectedClicked |
            QAbstractItemView.EditKeyPressed |
            QAbstractItemView.AnyKeyPressed
        )
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(True)
        self._table.setAlternatingRowColors(False)
        self._table.verticalHeader().setDefaultSectionSize(_BILL_ROW_HEIGHT)
        self._table.horizontalHeader().setStretchLastSection(False)
        self._table.horizontalHeader().setFixedHeight(_BILL_HEADER_HEIGHT)

        # Fixed bases meeting content ranges; Item Name is the lone Stretch
        # section, so the viewport fills with no blank strip while Batch No,
        # Amount and Expiry stay at their compact bases (never re-expand).
        # h-scroll appears when narrower than the total.
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        hv = self._table.horizontalHeader()
        for index, width in enumerate(_BILL_COLUMN_WIDTHS):
            hv.setSectionResizeMode(index, QHeaderView.Fixed)
            hv.resizeSection(index, width)
        hv.setSectionResizeMode(1, QHeaderView.Stretch)

        for index in _BILL_CENTERED_COLUMNS:
            item = self._table.horizontalHeaderItem(index)
            item.setTextAlignment(Qt.AlignCenter)
        for index in _BILL_RIGHT_COLUMNS:
            item = self._table.horizontalHeaderItem(index)
            item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)

        hv.setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: none; border-bottom: 2px solid {_ACCENT};"
            f"  padding: 4px 5px; font-weight: bold;"
            f"  font-size: {TYPE_TABLE_HEADER}px;"
            f"  font-family: {FONT_FAMILY};"
            f"}}"
        )
        hv.setFont(readable_font(TYPE_TABLE_HEADER, bold=True))
        self._table.setStyleSheet(
            f"QTableWidget {{"
            f"  background-color: {_DARK_BG}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; gridline-color: {_BORDER};"
            f"  font-size: {TYPE_TABLE_DATA}px; font-family: {FONT_FAMILY};"
            f"  selection-background-color: {_SELECTED};"
            f"  selection-color: {_SELECTED_TEXT};"
            f"}}"
            f"QTableWidget::item {{ padding: 3px 6px; }}"
        )
        self._table.setFont(readable_font(TYPE_TABLE_DATA))
        self._qty_delegate = _BillQtyDelegate(self)
        self._table.setItemDelegateForColumn(7, self._qty_delegate)
        self._table.cellClicked.connect(self._on_table_cell_clicked)
        self._table.doubleClicked.connect(self._on_table_double_clicked)
        layout.addWidget(self._table, 1)

        self._gst_info_row = QWidget()
        self._gst_info_row.setStyleSheet("background: transparent;")
        gst_info_layout = QHBoxLayout(self._gst_info_row)
        gst_info_layout.setContentsMargins(2, 2, 2, 0)
        gst_info_layout.setSpacing(12)

        self._tax_warning_label = QLabel("")
        self._tax_warning_label.setWordWrap(False)
        self._tax_warning_label.setStyleSheet(
            f"color: {_WARNING}; font-size: {TYPE_HINT}px; font-weight: bold;"
            f"font-family: {FONT_FAMILY}; background: transparent;"
        )
        self._tax_warning_label.setVisible(False)
        gst_info_layout.addWidget(self._tax_warning_label, 1)

        self._gst_summary_label = QLabel("")
        self._gst_summary_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._gst_summary_label.setStyleSheet(
            f"color: {_TEXT_DIM}; font-size: {TYPE_HINT}px; font-weight: bold;"
            f"font-family: {FONT_FAMILY}; background: transparent;"
        )
        gst_info_layout.addWidget(self._gst_summary_label, 0)
        self._gst_info_row.setVisible(False)
        layout.addWidget(self._gst_info_row)

    def _on_table_cell_clicked(self, row: int, col: int):
        if col == 7:
            if hasattr(self, "_commit_table_edits"):
                self._commit_table_edits()
            self._table.setCurrentCell(row, col)
            item = self._table.item(row, col)
            if item and (item.flags() & Qt.ItemIsEditable):
                self._table.editItem(item)

    def _on_table_double_clicked(self, index):
        col_idx = index.column() if hasattr(index, "column") else -1
        if col_idx == 7:
            return
        row_idx = index.row() if hasattr(index, "row") else int(index)
        self.edit_row(row_idx)

    def edit_row(self, idx: int):
        """Load an existing bill table row into the entry bar for editing."""
        self._commit_table_edits()
        if not (0 <= idx < len(self._item_rows)):
            return
        row = self._item_rows.pop(idx)
        self._refresh_table()
        self._recalc_totals()
        self._refresh_draft_availability()
        self._entry_bar.restore_row(row)

    def _update_row_quantity(self, row_idx: int, new_text: str) -> bool:
        """Validate and apply inline quantity change for a bill table row."""
        if not (0 <= row_idx < len(self._item_rows)):
            return False

        r = self._item_rows[row_idx]
        old_qty = r.sale_qty

        try:
            new_qty = float(new_text)
        except (TypeError, ValueError):
            new_qty = 0.0

        if not math.isfinite(new_qty) or new_qty <= 0:
            QMessageBox.warning(
                self, "Validation", "Sale Quantity must be a valid number greater than 0."
            )
            self._restore_table_qty_cell(row_idx, old_qty)
            return False

        if new_qty == old_qty:
            self._restore_table_qty_cell(row_idx, old_qty)
            return True

        batch = SalesDAO.get_batch_by_id(r.stock_batch_id)
        if not batch or batch.get("item_id") != r.item_id:
            QMessageBox.warning(
                self, "Validation", f"Batch {r.batch_no} is no longer available for this item."
            )
            self._restore_table_qty_cell(row_idx, old_qty)
            return False

        if SalesDAO.is_expired(batch.get("expiry", r.expiry)):
            QMessageBox.warning(
                self, "Expired Batch",
                f"Batch {batch.get('batch_no', r.batch_no)} is expired and cannot be sold."
            )
            self._restore_table_qty_cell(row_idx, old_qty)
            return False

        # Stock availability check
        other_rows_draft_qty = sum(
            row.sale_qty for idx, row in enumerate(self._item_rows)
            if idx != row_idx and row.stock_batch_id == r.stock_batch_id
        )
        stored_stock = float(batch.get("stock_qty", 0.0) or 0.0)
        original_qty = self._original_batch_qty.get(r.stock_batch_id, 0.0)
        other_draft_reserved = max(
            0.0, float(self._other_draft_reserved_qty(r.stock_batch_id) or 0.0)
        )

        draft_quantity = other_rows_draft_qty + new_qty
        own_reserved = reserved_quantity(draft_quantity, original_qty)
        if own_reserved + other_draft_reserved > stored_stock + 1e-9:
            max_allowed = max(
                0.0,
                stored_stock - other_draft_reserved + original_qty - other_rows_draft_qty
            )
            QMessageBox.warning(
                self, "Insufficient Stock",
                f"Only {max_allowed:.0f} units are available for this batch."
            )
            self._restore_table_qty_cell(row_idx, old_qty)
            return False

        # Pack-size & pricing calculation
        ps_str = r.pack_size
        pack_size_int = 1
        if ps_str and str(ps_str).strip().isdigit():
            try:
                pack_size_int = int(str(ps_str).strip())
            except (ValueError, TypeError):
                pack_size_int = 1
        if pack_size_int < 1:
            pack_size_int = 1

        unit_price = r.mrp / pack_size_int
        gross = _round2(new_qty * unit_price)
        if r.discount_amount > gross:
            QMessageBox.warning(
                self, "Validation", "Discount cannot exceed gross amount."
            )
            self._restore_table_qty_cell(row_idx, old_qty)
            return False

        # Update row model
        r.sale_qty = new_qty
        r.amount = _round2(gross - r.discount_amount)

        # Update table cells
        qty_str = f"{r.sale_qty:.0f}" if float(r.sale_qty).is_integer() else f"{r.sale_qty}"
        qty_item = self._table.item(row_idx, 7)
        if qty_item:
            qty_item.setText(qty_str)
        amt_item = self._table.item(row_idx, 9)
        if amt_item:
            amt_item.setText(f"{r.amount:.2f}")

        # Recalculate totals and refresh stock availability
        self._recalc_totals()
        self._refresh_draft_availability()
        self._table.selectRow(row_idx)
        return True

    def _restore_table_qty_cell(self, row_idx: int, qty: float):
        qty_str = f"{qty:.0f}" if float(qty).is_integer() else f"{qty}"
        qty_item = self._table.item(row_idx, 7)
        if qty_item:
            qty_item.setText(qty_str)
        self._table.selectRow(row_idx)

    def _commit_table_edits(self):
        """Ensure any in-flight table cell edit is committed."""
        if hasattr(self, "_qty_delegate") and self._qty_delegate.active_editor:
            ed = self._qty_delegate.active_editor
            self._qty_delegate.commitData.emit(ed)
            self._qty_delegate.closeEditor.emit(ed, QStyledItemDelegate.SubmitModelCache)

    def _on_add_item(self):
        if not self._entry_bar.is_valid_medicine_selected():
            self._entry_bar.item_combo.lineEdit().setFocus()
            QMessageBox.warning(self, "Validation", "Please select a medicine name before saving.")
            return

        data = self._entry_bar.get_current_data()
        if data is None:
            self._entry_bar.batch_combo.lineEdit().setFocus()
            QMessageBox.warning(self, "Validation", "Please select a batch.")
            return

        qty_text = self._entry_bar.qty_edit.text().strip()
        if not qty_text:
            self._entry_bar.qty_edit.setFocus()
            QMessageBox.warning(self, "Validation", "Sale Quantity is required.")
            return
        try:
            sale_qty = float(qty_text)
        except (TypeError, ValueError):
            sale_qty = 0.0
        if not math.isfinite(sale_qty) or sale_qty <= 0:
            self._entry_bar.qty_edit.setFocus()
            QMessageBox.warning(
                self, "Validation", "Sale Quantity must be a valid number greater than 0."
            )
            return
        data["sale_qty"] = sale_qty

        discount_text = self._entry_bar.discount_edit.text().strip()
        try:
            discount = float(discount_text) if discount_text else 0.0
        except (TypeError, ValueError):
            discount = float("nan")
        if not math.isfinite(discount) or discount < 0:
            self._entry_bar.discount_edit.setFocus()
            QMessageBox.warning(
                self, "Validation", "Discount must be a valid non-negative amount."
            )
            return
        data["discount_amount"] = discount

        batch = SalesDAO.get_batch_by_id(data["stock_batch_id"])
        if not batch or batch.get("item_id") != data["item_id"]:
            QMessageBox.warning(
                self, "Validation", "The selected batch does not belong to this item."
            )
            return

        if batch.get("is_recalled"):
            reason = str(batch.get("recalled_reason") or "").strip() or "No reason specified"
            self._entry_bar.batch_combo.lineEdit().setFocus()
            QMessageBox.warning(
                self,
                "Recalled Batch Blocked",
                f"Batch {data['batch_no']} of {data['item_name']} is marked RECALLED "
                f"and cannot be sold.\n\nReason: {reason}",
            )
            return

        available = self._available_for_batch(
            data["stock_batch_id"], data["batch_stock"]
        )
        if sale_qty > available:
            QMessageBox.warning(
                self, "Insufficient Stock",
                f"Only {available:.0f} units are available for this batch."
            )
            return

        if SalesDAO.is_expired(data["expiry"]):
            QMessageBox.warning(
                self, "Expired Batch",
                f"Batch {data['batch_no']} (Exp: {data['expiry']}) is expired. "
                f"Cannot sell expired stock."
            )
            return

        mrp = data["mrp"]
        discount = data["discount_amount"]
        ps_str = data["pack_size"]
        pack_size_int = 1
        if ps_str and str(ps_str).strip().isdigit():
            try:
                pack_size_int = int(str(ps_str).strip())
            except (ValueError, TypeError):
                pack_size_int = 1
        if pack_size_int < 1:
            pack_size_int = 1
        unit_price = mrp / pack_size_int
        gross = _round2(sale_qty * unit_price)
        if discount > gross:
            QMessageBox.warning(self, "Validation", "Discount cannot exceed gross amount.")
            return
        amount = _round2(gross - discount)

        net_rate = float(batch.get("net_rate") or 0.0) if batch else 0.0
        purchase_rate = float(batch.get("purchase_rate") or 0.0) if batch else 0.0

        existing = next(
            (r for r in self._item_rows
             if r.item_id == data["item_id"] and r.stock_batch_id == data["stock_batch_id"]),
            None,
        )
        if existing is not None:
            # Same item+batch is one bill line.  The per-add discount is
            # accumulated, matching the prior line-level discount semantics.
            existing.sale_qty += sale_qty
            existing.discount_amount = _round2(existing.discount_amount + discount)
            combined_gross = _round2(existing.sale_qty * unit_price)
            existing.amount = _round2(combined_gross - existing.discount_amount)
            existing.gst_percent = float(data.get("gst_percent", existing.gst_percent) or 0.0)
            existing._base_gst_percent = float(data.get("gst_percent", existing._base_gst_percent) or 0.0)
            existing.tax_missing = bool(data.get("tax_missing", existing.tax_missing))
            if data.get("hsn_code"):
                existing.hsn_code = normalize_hsn_code(data.get("hsn_code"))
            if not getattr(existing, "net_rate", 0.0) and not getattr(existing, "purchase_rate", 0.0):
                existing.net_rate = net_rate
                existing.purchase_rate = purchase_rate
        else:
            row = _BillItemRow(
                item_id=data["item_id"], item_name=data["item_name"],
                stock_batch_id=data["stock_batch_id"], pack_size=data["pack_size"],
                location=data["location"], batch_no=data["batch_no"],
                expiry=data["expiry"], mrp=mrp, sale_qty=sale_qty,
                discount_amount=discount, amount=amount,
                net_rate=net_rate, purchase_rate=purchase_rate,
                scheduled=data.get("scheduled", ""),
                gst_percent=float(data.get("gst_percent", 0.0) or 0.0),
                tax_missing=bool(data.get("tax_missing", False)),
                hsn_code=data.get("hsn_code", ""),
            )
            self._item_rows.append(row)
        self._refresh_table()
        self._recalc_totals()
        self._refresh_draft_availability()
        self._entry_bar.clear()
        self._entry_bar.reset_batch()
        if hasattr(self._entry_bar.item_combo, "lineEdit") and self._entry_bar.item_combo.lineEdit():
            self._entry_bar.item_combo.lineEdit().setFocus()
        else:
            self._entry_bar.item_combo.setFocus()

    def _refresh_table(self):
        self._table.setRowCount(len(self._item_rows))
        for i, r in enumerate(self._item_rows):
            self._table.setRowHeight(i, _BILL_ROW_HEIGHT)
            index_item = QTableWidgetItem(str(i + 1))
            index_item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
            index_item.setFlags(index_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 0, index_item)

            name_item = QTableWidgetItem(r.item_name)
            name_item.setFlags(name_item.flags() & ~Qt.ItemIsEditable)
            if self._is_item_scheduled_h1_or_nrx(r.item_id):
                name_item.setForeground(QColor(Qt.red))
                f = name_item.font()
                f.setBold(True)
                name_item.setFont(f)
            else:
                name_item.setForeground(QColor(Qt.black))
            if hasattr(self, "_entry_bar") and hasattr(self._entry_bar, "_items_by_id"):
                unit_str = self._entry_bar._items_by_id.get(r.item_id, {}).get("unit_name", "")
                if unit_str:
                    name_item.setToolTip(f"{r.item_name} ({unit_str})")
            self._table.setItem(i, 1, name_item)

            pack_item = QTableWidgetItem(r.pack_size)
            pack_item.setFlags(pack_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 2, pack_item)

            loc_item = QTableWidgetItem(r.location)
            loc_item.setFlags(loc_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 3, loc_item)

            batch_item = QTableWidgetItem(r.batch_no)
            batch_item.setFlags(batch_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 4, batch_item)

            expiry_item = QTableWidgetItem(r.expiry)
            expiry_item.setTextAlignment(Qt.AlignCenter | Qt.AlignVCenter)
            expiry_item.setFlags(expiry_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 5, expiry_item)

            mrp_item = QTableWidgetItem(f"{r.mrp:.2f}")
            mrp_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            mrp_item.setFlags(mrp_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 6, mrp_item)

            qty_str = f"{r.sale_qty:.0f}" if float(r.sale_qty).is_integer() else f"{r.sale_qty}"
            qty_item = QTableWidgetItem(qty_str)
            qty_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            qty_item.setFlags(qty_item.flags() | Qt.ItemIsEditable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            self._table.setItem(i, 7, qty_item)

            disc_item = QTableWidgetItem(f"{r.discount_amount:.2f}")
            disc_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            disc_item.setFlags(disc_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 8, disc_item)

            amt_item = QTableWidgetItem(f"{r.amount:.2f}")
            amt_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            amt_item.setFlags(amt_item.flags() & ~Qt.ItemIsEditable)
            self._table.setItem(i, 9, amt_item)

            self._make_row_delete_button(i)

    def _make_row_delete_button(self, index: int) -> QPushButton:
        """Compact Delete action, centred inside the fixed-width Del column.

        The button is wrapped in a filler cell so it is centred both ways and
        never stretches to the row height — a small table action instead of a
        standalone control dominating the row.  Delete behaviour is unchanged.
        """
        del_btn = QPushButton("\u00d7")
        del_btn.setStyleSheet(_BTN_ROW_ACTION)
        try:
            del_btn.setProperty("cs_btn_kind", "row_delete")
        except Exception:
            pass
        try:
            del_btn.setAccessibleName("Delete")
            del_btn.setAccessibleDescription("Remove item")
        except Exception:
            pass
        del_btn.setFixedSize(_BILL_DELETE_WIDTH, _BILL_DELETE_HEIGHT)
        del_btn.setToolTip("Remove item")
        del_btn.clicked.connect(lambda _, idx=index: self._delete_item(idx))

        cell = QWidget()
        cell.setStyleSheet("background: transparent;")
        cell_layout = QHBoxLayout(cell)
        cell_layout.setContentsMargins(0, 0, 0, 0)
        cell_layout.setSpacing(0)
        cell_layout.addStretch(1)
        cell_layout.addWidget(del_btn, 0, Qt.AlignVCenter)
        cell_layout.addStretch(1)
        _keep_alive(cell)
        self._table.setCellWidget(index, 10, cell)
        # QTableView sizes an index widget from its sizeHint, so pin the
        # filler to the full cell rect to guarantee the action is centred
        # both horizontally and vertically inside the Del column.
        column = self._table.columnWidth(10)
        cell.setFixedWidth(column)
        cell.setFixedHeight(_BILL_ROW_HEIGHT)
        return cell


    def _has_scheduled_h1_or_nrx_items(self) -> bool:
        """Return True if any item in the current bill is Schedule H1 or NRX."""
        for r in self._item_rows:
            sched = getattr(r, "scheduled", None)
            if sched and is_schedule_h1_or_nrx(sched):
                return True
            if self._is_item_scheduled_h1_or_nrx(r.item_id):
                return True
        return False

    def _is_item_scheduled_h1_or_nrx(self, item_id: int | None) -> bool:
        if not item_id:
            return False
        if hasattr(self, "_entry_bar") and hasattr(self._entry_bar, "_items_by_id"):
            it = self._entry_bar._items_by_id.get(item_id)
            if it is not None:
                return is_schedule_h1_or_nrx(it.get("scheduled"))
        it = ItemDAO.get_by_id(item_id)
        if it is not None:
            return is_schedule_h1_or_nrx(it.get("scheduled"))
        return False

    def is_item_scheduled_h1(self, item_id: int | None) -> bool:
        if not item_id:
            return False
        if hasattr(self, "_entry_bar") and hasattr(self._entry_bar, "_items_by_id"):
            it = self._entry_bar._items_by_id.get(item_id)
            if it is not None:
                return is_schedule_h1(it.get("scheduled"))
        it = ItemDAO.get_by_id(item_id)
        return is_schedule_h1(it.get("scheduled")) if it else False

    def is_item_scheduled_nrx(self, item_id: int | None) -> bool:
        if not item_id:
            return False
        if hasattr(self, "_entry_bar") and hasattr(self._entry_bar, "_items_by_id"):
            it = self._entry_bar._items_by_id.get(item_id)
            if it is not None:
                return is_schedule_nrx(it.get("scheduled"))
        it = ItemDAO.get_by_id(item_id)
        return is_schedule_nrx(it.get("scheduled")) if it else False

    def _selected_doctor_id(self) -> int | None:
        combo = getattr(self, "doctor_combo", None)
        if combo is None:
            return None
        text = combo.currentText().strip()
        if not text or text.upper() in ("-- NONE --", "NONE", "-- SELECT --"):
            return None
        idx = combo.currentIndex()
        if idx >= 0 and combo.itemText(idx).strip().casefold() == text.casefold():
            return combo.itemData(idx)
        matched = combo.findText(text, Qt.MatchFixedString)
        if matched >= 0:
            return combo.itemData(matched)
        name_matches = [
            combo.itemData(i)
            for i in range(combo.count())
            if combo.itemData(i) is not None
            and combo.itemText(i).split(" - ", 1)[0].strip().casefold() == text.casefold()
        ]
        if len(name_matches) == 1:
            return name_matches[0]
        return None

    def _focus_schedule_requirement_field(self, field: str) -> None:
        if field == "doctor":
            widget = getattr(self, "doctor_combo", None)
            if widget is not None:
                if hasattr(widget, "lineEdit") and widget.lineEdit():
                    widget.lineEdit().setFocus()
                else:
                    widget.setFocus()
            return
        widget = getattr(self, "patient_name_edit", None)
        if widget is not None:
            target = widget.lineEdit() if hasattr(widget, "lineEdit") and widget.lineEdit() else widget
            target.setFocus()
            if hasattr(target, "selectAll") and hasattr(target, "text") and target.text():
                target.selectAll()

    def _validate_h1_nrx_requirements(self) -> bool:
        pat_name = self.patient_name_edit.text() if hasattr(self, "patient_name_edit") else ""
        cid = self.customer_combo.currentData() if hasattr(self, "customer_combo") else None
        did = self._selected_doctor_id()
        try:
            validate_h1_nrx_sale_requirements(
                self._item_rows, cid, pat_name, did
            )
        except H1NrxValidationError as exc:
            self._focus_schedule_requirement_field(exc.field)
            QMessageBox.warning(self, "Validation", str(exc))
            self._focus_schedule_requirement_field(exc.field)
            return False
        return True

    def _delete_item(self, idx: int):
        self._commit_table_edits()
        if 0 <= idx < len(self._item_rows):
            self._item_rows.pop(idx)
            self._refresh_table()
            self._recalc_totals()
            self._refresh_draft_availability()

    # ------------------------------------------------------------------
    # Totals
    # ------------------------------------------------------------------

    def _build_totals(self):
        """One clean totals + actions row across the bottom of the page.

        LEFT  : Total Items, Total Amt, Customer Saving, Round Off, NET AMT
                and Paid, each with a content-sized box (Net Amt emphasised).
        RIGHT : Save Sale (primary), Cancel (secondary), all with the same
                box height as the entry bar.
        """
        self._totals_widget = QWidget()
        self._totals_widget.setFixedHeight(_TOTALS_FOOTER_HEIGHT)
        self._totals_widget.setStyleSheet(
            f"background-color: {_SURFACE}; border-top: 1px solid {_BORDER};"
        )
        layout = QHBoxLayout(self._totals_widget)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(10)

        if self._popup_mode:
            # Discount / Paid Amount live in the popup's top strip, so the
            # summary row keeps only the calculated values.  The same
            # widgets are created there - nothing is duplicated.
            self._add_total_field(layout, "Total Amt", "total_amount_label",
                                  width=125)
            self._add_total_field(layout, "Customer Saving", "customer_saving_label",
                                  width=180)
            self._add_total_field(layout, "Yours", "yours_label",
                                  width=100)
            self._add_total_field(layout, "Round Off", "round_off_label",
                                  width=110)
            self._add_total_field(layout, "NET AMT", "net_amt_label",
                                  width=145, emphasised=True)
            layout.addStretch()
            return

        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(10)

        self._add_total_field(layout, "Total Items", "total_items_label",
                              width=90, emphasised=False)
        self._add_total_field(layout, "Total Amt", "total_amount_label",
                              width=110, visible=False)
        self._add_total_field(layout, "Bill Disc", "bill_disc_edit",
                              width=90, visible=False)
        self._add_total_field(layout, "Customer Saving", "customer_saving_label",
                              width=135)
        self._add_total_field(layout, "Yours", "yours_label",
                              width=85)
        self._add_total_field(layout, "Round Off", "round_off_label",
                              width=90)
        self._add_total_field(layout, "NET AMT", "net_amt_label",
                              width=115, emphasised=True)
        self._add_total_field(layout, "Paid", "paid_edit", width=90, visible=False)

        # Wire recalc
        self.bill_disc_edit.textChanged.connect(self._recalc_totals)
        self.paid_edit.textChanged.connect(self._on_paid_edit_changed)
        self.paid_edit.textChanged.connect(self._recalc_totals)

        # -- Actions (one set only: the sale area owns Save/Cancel) --
        layout.addStretch()

        # -- All Open Bills summary (UI-only combined totals) --
        # Compact two-line block in the stretch zone: bill count + total
        # quantity on top, combined amount + net below.  Read-only labels;
        # never written to any invoice or accounting table.
        self._combined_box = QWidget()
        self._combined_box.setObjectName("CombinedSummary")
        self._combined_box.setStyleSheet(
            f"#CombinedSummary {{ background: transparent;"
            f"  border-left: 1px solid {_BORDER}; }}"
        )
        combined_layout = QVBoxLayout(self._combined_box)
        combined_layout.setContentsMargins(8, 0, 0, 0)
        combined_layout.setSpacing(0)
        self._combined_line1 = QLabel("All Bills (1)")
        self._combined_line1.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._combined_line1.setMinimumWidth(160)
        self._combined_line1.setMaximumWidth(230)
        self._combined_line1.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"font-family: {FONT_FAMILY}; background: transparent;"
        )
        self._combined_line2 = QLabel("Qty 0   Amt 0.00   Net 0.00")
        self._combined_line2.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._combined_line2.setMinimumWidth(160)
        self._combined_line2.setMaximumWidth(230)
        self._combined_line2.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
            f"font-family: {FONT_FAMILY}; background: transparent;"
        )
        combined_layout.addWidget(self._combined_line1)
        combined_layout.addWidget(self._combined_line2)
        layout.addWidget(self._combined_box)

        save_btn = QPushButton("Save Sale")
        save_btn.setStyleSheet(_BTN_SAVE)
        save_btn.setFixedSize(110, _ACTION_BUTTON_HEIGHT)
        save_btn.setToolTip("Save Sale (Alt+S)")
        save_btn.clicked.connect(self._on_save)
        layout.addWidget(save_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(_BTN_SECONDARY)
        cancel_btn.setFixedSize(90, _ACTION_BUTTON_HEIGHT)
        cancel_btn.clicked.connect(self.cancelled.emit)
        layout.addWidget(cancel_btn)

    def _add_total_field(self, layout: QHBoxLayout, title: str, attr_name: str,
                         *, width: int, emphasised: bool = False, visible: bool = True):
        """One caption-over-value block of a fixed width in the footer.

        Captions use the 14 px form-label size (bold) and values use
        15/17 px so the taller 70 px footer reads at a glance.
        """
        box = QWidget()
        box.setFixedWidth(width)
        container = QVBoxLayout(box)
        container.setSpacing(2)
        container.setContentsMargins(0, 0, 0, 0)
        lbl = QLabel(title)
        lbl.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"font-family: {FONT_FAMILY}; background: transparent;"
        )
        lbl.setAlignment(Qt.AlignCenter)
        lbl.setFixedWidth(width)
        lbl.setFixedHeight(20)
        container.addWidget(lbl)

        if attr_name.endswith("_label"):
            val_lbl = QLabel("0.00")
            val_lbl.setAlignment(Qt.AlignCenter)
            val_lbl.setFixedWidth(width)
            val_lbl.setFixedHeight(_TOTALS_CONTROL_HEIGHT)
            val_lbl.setStyleSheet(
                f"color: {_TEXT};"
                f"font-size: "
                f"{TYPE_VALUE_EMPHASIS if emphasised else TYPE_VALUE}px;"
                f"font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )
            container.addWidget(val_lbl)
            setattr(self, attr_name, val_lbl)
        else:
            edit = _make_compact_edit("0.00", height=_TOTALS_CONTROL_HEIGHT)
            edit.setFixedWidth(width)
            edit.setAlignment(Qt.AlignRight)
            container.addWidget(edit)
            setattr(self, attr_name, edit)
            if attr_name not in ("bill_disc_edit", "paid_edit"):
                edit.setReadOnly(True)

        layout.addWidget(box)
        if not visible:
            box.hide()

    def set_combined_totals(self, count: int, qty: float,
                              amount: float, net: float) -> None:
        """Show the UI-only All-Open-Bills summary (popup has none)."""
        if getattr(self, "_popup_mode", False):
            return
        line1 = getattr(self, "_combined_line1", None)
        line2 = getattr(self, "_combined_line2", None)
        if line1 is None or line2 is None:
            return
        try:
            qty_text = f"{qty:.0f}" if float(qty).is_integer() else f"{qty}"
        except Exception:
            qty_text = str(qty)
        bill_word = "bill" if int(count) == 1 else "bills"
        line1.setText(f"All Bills ({int(count)} {bill_word}) • Qty {qty_text}")
        line2.setText(f"Amt ₹{float(amount):.2f} • Net ₹{float(net):.2f}")
        try:
            tip = (f"{int(count)} open {bill_word} — total qty {qty_text}, "
                   f"combined amount {float(amount):.2f}, net {float(net):.2f}")
            line1.setToolTip(tip)
            line2.setToolTip(tip)
        except Exception:
            pass

    def _is_current_sale_inter_state(self) -> bool:
        cid = self.customer_combo.currentData() if hasattr(self, "customer_combo") else None
        if cid is None:
            return False
        p_state = self._customer_states.get(cid, "")
        p_gstin = self._customer_gstins.get(cid, "")
        cname = (self._customer_names.get(cid, "") or "").strip().upper()
        if cname in ("WALKIN", "WALKIN CUSTOMER") and not p_state.strip() and not extract_gstin_state_code(p_gstin):
            return False
        try:
            shop = SettingsDAO.get_shop_profile()
        except Exception:
            shop = {}
        return is_inter_state(
            party_state=p_state,
            party_gstin=p_gstin,
            shop_state=shop.get("shop_state", "MAHARASHTRA"),
            shop_gstin=shop.get("shop_gstin", ""),
        )

    def _is_composition_mode(self) -> bool:
        return False

    def _recompute_line_gsts(self) -> tuple[float, float, float, float, float, list[str]]:
        if self._is_composition_mode():
            sum_amt = Decimal("0.00")
            for r in self._item_rows:
                amt = float(_d(float(getattr(r, "amount", 0.0) or 0.0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                r.gst_percent = 0.0
                r.taxable_amount = amt
                r.cgst_amount = 0.0
                r.sgst_amount = 0.0
                r.igst_amount = 0.0
                r.gst_amount = 0.0
                sum_amt += _d(amt)
            bill_disc_val = 0.0
            if hasattr(self, "bill_disc_edit") and self.bill_disc_edit is not None:
                bill_disc_val = max(0.0, _safe_float(self.bill_disc_edit.text()))
            bill_disc = Decimal(str(bill_disc_val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            gross_dec = sum_amt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if bill_disc > Decimal("0.00") and gross_dec > Decimal("0.00"):
                hdr_taxable = max(Decimal("0.00"), (gross_dec - bill_disc).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            else:
                hdr_taxable = gross_dec
            return (float(hdr_taxable), 0.0, 0.0, 0.0, 0.0, [])

        inter_state = self._is_current_sale_inter_state()
        missing_names: list[str] = []
        seen_missing: set[str] = set()
        sum_taxable = Decimal("0.00")
        sum_cgst = Decimal("0.00")
        sum_sgst = Decimal("0.00")
        sum_igst = Decimal("0.00")

        bill_disc_val = 0.0
        if hasattr(self, "bill_disc_edit") and self.bill_disc_edit is not None:
            bill_disc_val = max(0.0, _safe_float(self.bill_disc_edit.text()))
        bill_disc = Decimal(str(bill_disc_val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        line_amts = [
            Decimal(str(float(getattr(r, "amount", 0.0) or 0.0))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            for r in self._item_rows
        ]
        if bill_disc > Decimal("0.00") and sum(line_amts, Decimal("0.00")) > Decimal("0.00"):
            shares = distribute_header_discount_decimal(
                line_amts, bill_disc, cap_to_total=True
            )
        else:
            shares = [Decimal("0.00")] * len(self._item_rows)

        for r, amt_dec, share in zip(self._item_rows, line_amts, shares):
            if getattr(r, "tax_missing", False):
                nm = (r.item_name or "").strip() or f"Item #{r.item_id}"
                if nm not in seen_missing:
                    seen_missing.add(nm)
                    missing_names.append(nm)
            gst_pct = float(getattr(r, "_base_gst_percent", getattr(r, "gst_percent", 0.0)) or 0.0)
            discounted_net = max(
                Decimal("0.00"),
                (amt_dec - share).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            )
            split = compute_gst_split(
                float(discounted_net),
                gst_pct,
                inclusive=True,
                inter_state=inter_state,
            )
            r.header_discount_share = float(share)
            r.gst_percent = gst_pct
            r.taxable_amount = split["taxable_amount"]
            r.cgst_amount = split["cgst_amount"]
            r.sgst_amount = split["sgst_amount"]
            r.igst_amount = split["igst_amount"]
            r.gst_amount = split["gst_amount"]

            sum_taxable += _d(r.taxable_amount)
            sum_cgst += _d(r.cgst_amount)
            sum_sgst += _d(r.sgst_amount)
            sum_igst += _d(r.igst_amount)

        hdr_taxable = sum_taxable.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        hdr_cgst = sum_cgst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        hdr_sgst = sum_sgst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        hdr_igst = sum_igst.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        hdr_gst = (hdr_cgst + hdr_sgst + hdr_igst).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        return (
            float(hdr_taxable),
            float(hdr_cgst),
            float(hdr_sgst),
            float(hdr_igst),
            float(hdr_gst),
            missing_names,
        )

    def _update_gst_banner(self, hdr_taxable: float, hdr_cgst: float,
                           hdr_sgst: float, hdr_igst: float,
                           hdr_gst: float, missing_names: list[str]) -> None:
        if not hasattr(self, "_gst_info_row"):
            return
        if self._is_composition_mode():
            self._tax_warning_label.clear()
            self._tax_warning_label.setToolTip("")
            self._tax_warning_label.setVisible(False)
            self._gst_summary_label.setText("Composition Mode — Bill of Supply (No GST)")
            self._gst_info_row.setVisible(True)
            return
        if not self._item_rows:
            self._tax_warning_label.clear()
            self._tax_warning_label.setVisible(False)
            self._gst_summary_label.clear()
            self._gst_info_row.setVisible(False)
            return

        if missing_names:
            warn_parts = [f"Tax not set for {nm}" for nm in missing_names]
            warn_text = "; ".join(warn_parts) + " (GST 0%)"
            self._tax_warning_label.setText(warn_text)
            self._tax_warning_label.setToolTip(warn_text)
            self._tax_warning_label.setVisible(True)
        else:
            self._tax_warning_label.clear()
            self._tax_warning_label.setToolTip("")
            self._tax_warning_label.setVisible(False)

        if hdr_igst > 0:
            sum_text = (
                f"Taxable: {hdr_taxable:.2f}  |  "
                f"IGST: {hdr_igst:.2f}  |  "
                f"Total GST: {hdr_gst:.2f}"
            )
        else:
            sum_text = (
                f"Taxable: {hdr_taxable:.2f}  |  "
                f"CGST: {hdr_cgst:.2f}  |  "
                f"SGST: {hdr_sgst:.2f}  |  "
                f"Total GST: {hdr_gst:.2f}"
            )
        self._gst_summary_label.setText(sum_text)
        self._gst_info_row.setVisible(True)

    def _recalc_totals(self):
        if not hasattr(self, "total_amount_label"):
            return
        hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst, missing_names = self._recompute_line_gsts()
        self._update_gst_banner(
            hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst, missing_names
        )

        total = sum(r.amount for r in self._item_rows)
        if getattr(self, "total_items_label", None) is not None:
            self.total_items_label.setText(str(len(self._item_rows)))
        self.total_amount_label.setText(f"{total:.2f}")

        bill_disc = _safe_float(self.bill_disc_edit.text())
        cn_amount = getattr(self, "_cn_amount", 0.0)
        dr_amount = getattr(self, "_dr_amount", 0.0)
        unrounded_net = _round2(total - bill_disc - cn_amount + dr_amount)
        round_off, net = _compute_bill_round_off(unrounded_net)

        if round_off > 0:
            ro_text = f"+{round_off:.2f}"
        elif round_off < 0:
            ro_text = f"{round_off:.2f}"
        else:
            ro_text = "0.00"

        self.round_off_label.setText(ro_text)
        self.net_amt_label.setText(f"{net:.2f}")

        # Compute Customer Saving and Yours (Gross Profit)
        savings, yours, has_unknown_cost, _unknown_count = _compute_bill_profit_summary(
            self._item_rows, bill_disc
        )
        yours_text = _UNKNOWN_COST_DISPLAY if has_unknown_cost else f"{yours:.2f}"
        yours_tip = _UNKNOWN_COST_TOOLTIP if has_unknown_cost else ""

        if hasattr(self, "customer_saving_label"):
            self.customer_saving_label.setText(f"{savings:.2f}")
        if hasattr(self, "yours_label"):
            self.yours_label.setText(yours_text)
            self.yours_label.setToolTip(yours_tip)

        if hasattr(self, "strip_saving_label"):
            self.strip_saving_label.setText(f"{savings:.2f}")
        if hasattr(self, "strip_yours_label"):
            self.strip_yours_label.setText(yours_text)
            self.strip_yours_label.setToolTip(yours_tip)

        if hasattr(self, "_table"):
            for i, r in enumerate(self._item_rows):
                amt_item = self._table.item(i, 9)
                if amt_item is not None:
                    amt_item.setToolTip(
                        _UNKNOWN_COST_TOOLTIP if getattr(r, "_cost_unknown", False) else ""
                    )

        self._emit_totals()
        self._sync_default_split_if_auto()

    def _init_payment_split_controls(self) -> None:
        """Create the Cash / UPI / Card / Credit split inputs owned by this panel."""
        self._split_backing = QWidget(self)
        self._split_backing.hide()
        for attr in ("cash_edit", "upi_edit", "card_edit", "credit_edit"):
            edit = _make_edit("0.00")
            edit.setParent(self._split_backing)
            edit.setFixedWidth(88)
            edit.setFixedHeight(26)
            edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            edit.textChanged.connect(self._on_split_edit_changed)
            setattr(self, attr, edit)

    def _panel_net_amount(self) -> float:
        """Return the current rounded Net Amount for the bill."""
        total = sum(r.amount for r in self._item_rows)
        bill_disc = _safe_float(self.bill_disc_edit.text()) if hasattr(self, "bill_disc_edit") else 0.0
        cn_amount = getattr(self, "_cn_amount", 0.0)
        dr_amount = getattr(self, "_dr_amount", 0.0)
        unrounded = _round2(total - bill_disc - cn_amount + dr_amount)
        _ro, net = _compute_bill_round_off(unrounded)
        return _split_round2(net)

    def _has_named_customer_selected(self) -> bool:
        """Return True when a non-WALKIN customer is selected in customer_combo."""
        if not hasattr(self, "customer_combo"):
            return False
        cid = self.customer_combo.currentData()
        if not cid:
            return False
        cname = self._customer_names.get(cid) or self.customer_combo.currentText()
        return not is_walkin_customer_name(cname)

    def _apply_split_to_edits(self, split: dict[str, float]) -> None:
        """Populate split line-edits cleanly without triggering manual-edit state."""
        prev = self._syncing_payment
        self._syncing_payment = True
        try:
            for attr, key in (
                ("cash_edit", "cash_amount"),
                ("upi_edit", "upi_amount"),
                ("card_edit", "card_amount"),
                ("credit_edit", "credit_amount"),
            ):
                widget = getattr(self, attr, None)
                if widget is not None:
                    widget.setText(f"{float(split.get(key) or 0.0):.2f}")
        finally:
            self._syncing_payment = prev

    def _read_split_edit_values(self) -> dict[str, float]:
        """Read numeric split edit values (raises PaymentSplitError if invalid)."""
        from database.payment_split import parse_non_negative_amount
        return {
            "cash_amount": parse_non_negative_amount(self.cash_edit.text(), label="Cash amount"),
            "upi_amount": parse_non_negative_amount(self.upi_edit.text(), label="UPI amount"),
            "card_amount": parse_non_negative_amount(self.card_edit.text(), label="Card amount"),
            "credit_amount": parse_non_negative_amount(self.credit_edit.text(), label="Credit amount"),
        }

    def _resolve_panel_payment_split(self) -> tuple[dict[str, float | None], float, str]:
        """Single-payment mode (Multi-Payment Split removed)."""
        st = self.sale_type_combo.currentText() if hasattr(self, "sale_type_combo") else "Cash"
        if st == "Split":
            st = "Cash"
        paid_val = _split_round2(max(0.0, _safe_float(self.paid_edit.text())))
        return (
            {"cash_amount": None, "upi_amount": None, "card_amount": None, "credit_amount": None},
            paid_val,
            st,
        )

    def _sync_default_split_if_auto(self) -> None:
        """Keep default single-payment paid_amount synced when user hasn't manually edited."""
        if self._syncing_payment or not hasattr(self, "cash_edit"):
            return
        net_r = self._panel_net_amount()
        st = self.sale_type_combo.currentText() if hasattr(self, "sale_type_combo") else "Cash"
        if not self._split_manual_edited:
            has_named = self._has_named_customer_selected()
            if self._paid_manual_edited and (
                has_named or st not in ("Cash", "UPI", "Credit Card", "Card")
            ):
                paid_val = _split_round2(max(0.0, _safe_float(self.paid_edit.text())))
                split = default_split_for_mode(st, net_r, paid_amount=paid_val)
            else:
                split = default_split_for_mode(st, net_r, paid_amount=None)
                if hasattr(self, "paid_edit"):
                    default_paid = 0.0 if st == "Credit" else net_r
                    prev = self._syncing_payment
                    self._syncing_payment = True
                    try:
                        self.paid_edit.setText(f"{default_paid:.2f}")
                    finally:
                        self._syncing_payment = prev
            self._apply_split_to_edits(split)
        self._update_payment_split_banner(net_r)

    def _on_sale_type_changed(self) -> None:
        if self._syncing_payment:
            return
        st = self.sale_type_combo.currentText() if hasattr(self, "sale_type_combo") else "Cash"
        if st != "Split":
            self._split_manual_edited = False
            self._paid_manual_edited = False
            self._sync_default_split_if_auto()
        else:
            self._update_payment_split_banner()

    def _on_paid_edit_changed(self) -> None:
        if self._syncing_payment:
            return
        self._paid_manual_edited = True
        self._split_manual_edited = False
        self._sync_default_split_if_auto()

    def _on_split_edit_changed(self) -> None:
        if self._syncing_payment:
            return
        self._split_manual_edited = True
        self._paid_manual_edited = False
        net_r = self._panel_net_amount()
        try:
            vals = self._read_split_edit_values()
        except PaymentSplitError:
            self._update_payment_split_banner(net_r)
            return
        tender = _split_round2(vals["cash_amount"] + vals["upi_amount"] + vals["card_amount"])
        derived = derive_sale_type(vals, fallback=self.sale_type_combo.currentText())
        self._syncing_payment = True
        try:
            self.paid_edit.setText(f"{tender:.2f}")
            idx = self.sale_type_combo.findText(derived)
            if idx >= 0 and self.sale_type_combo.currentIndex() != idx:
                self.sale_type_combo.setCurrentIndex(idx)
        finally:
            self._syncing_payment = False
        self._update_payment_split_banner(net_r)

    def _balance_remaining_to_credit(self) -> None:
        """Assign unallocated Net balance (Net - Cash - UPI - Card) into Credit."""
        net_r = self._panel_net_amount()
        try:
            vals = self._read_split_edit_values()
        except PaymentSplitError:
            vals = {"cash_amount": 0.0, "upi_amount": 0.0, "card_amount": 0.0, "credit_amount": 0.0}
        tender = _split_round2(vals["cash_amount"] + vals["upi_amount"] + vals["card_amount"])
        rem = _split_round2(max(0.0, net_r - tender))
        self.credit_edit.setText(f"{rem:.2f}")

    def _update_payment_split_banner(self, net_override: float | None = None) -> None:
        """Update the live split status indicator label inside the Payment Split group."""
        lbl = getattr(self, "_payment_split_status_label", None)
        if lbl is None:
            return
        try:
            p = palette()
            is_dark = str(p.get("mode", "")).lower() == "dark" or p.get("bg", "").lower() in ("#121212", "#1e1e1e", "#222222")
        except Exception:
            p = {"text": _TEXT}
            is_dark = False
        ok_color = "#4ade80" if is_dark else "#15803d"
        warn_color = "#fbbf24" if is_dark else _WARNING
        err_color = "#f87171" if is_dark else _ERROR

        net_r = self._panel_net_amount() if net_override is None else _split_round2(net_override)
        try:
            vals = self._read_split_edit_values()
        except PaymentSplitError as exc:
            lbl.setText(str(exc))
            lbl.setStyleSheet(
                f"color: {err_color}; font-size: {TYPE_HINT}px; font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )
            return

        total = _split_round2(
            vals["cash_amount"] + vals["upi_amount"] + vals["card_amount"] + vals["credit_amount"]
        )
        diff = _split_round2(net_r - total)
        credit_amt = vals["credit_amount"]
        has_named = self._has_named_customer_selected()

        if credit_amt > 0.005 and not has_named:
            msg = "Named Customer compulsory for Credit > 0"
            color = err_color
        elif net_r <= 0.0:
            msg = "Add bill items to allocate payment"
            color = p.get("text_dim", _TEXT_DIM)
        elif abs(diff) <= 0.01:
            msg = f"Total: ₹{total:,.2f} / ₹{net_r:,.2f}  •  Matched ✓"
            color = ok_color
        else:
            msg = f"Total: ₹{total:,.2f} / ₹{net_r:,.2f}  •  Remaining: {diff:+.2f}"
            color = warn_color

        lbl.setText(msg)
        lbl.setStyleSheet(
            f"color: {color}; font-size: {TYPE_HINT}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )

    def _emit_totals(self):
        """Publish the live bill figures for the right-side bill panel."""
        self.totals_changed.emit(
            self.bill_no_edit.text(),
            self.total_amount_label.text(),
            self.net_amt_label.text(),
        )

    def refresh_theme(self) -> None:
        """Re-apply live Day/Night colours in place (drafts preserved).

        Only stylesheet strings are recomputed from the live centralized
        palette; bill rows, entry text, focus, selection and layout are
        untouched, so an in-progress sale survives a theme switch.
        """
        try:
            p = palette()
        except Exception:
            return
        try:
            self.setStyleSheet(
                f"#SalePanel {{ background-color: {p['bg']}; }}"
                f"#SalePanel QLabel {{ color: {p['text']}; font-size: {TYPE_VALUE}px;"
                f" font-weight: bold; font-family: {FONT_FAMILY}; background: transparent; }}"
            )
        except Exception:
            pass
        # Entry bar (combos, edits, add button, captions, popups).
        try:
            if hasattr(self, "_entry_bar") and hasattr(self._entry_bar, "refresh_theme"):
                self._entry_bar.refresh_theme()
        except Exception:
            pass
        # Bill Items group + table + header (the reported black rectangle).
        try:
            if hasattr(self, "_table_group"):
                self._table_group.setStyleSheet(_group_box_style(p))
        except Exception:
            pass
        try:
            if hasattr(self, "_table"):
                self._table.setStyleSheet(_fresh_bill_table_style(p))
                self._table.horizontalHeader().setStyleSheet(_fresh_bill_header_style(p))
        except Exception:
            pass
        try:
            if hasattr(self, "_tax_warning_label"):
                self._tax_warning_label.setStyleSheet(
                    f"color: {_WARNING}; font-size: {TYPE_HINT}px; font-weight: bold;"
                    f"font-family: {FONT_FAMILY}; background: transparent;"
                )
            if hasattr(self, "_gst_summary_label"):
                self._gst_summary_label.setStyleSheet(
                    f"color: {p['text_dim']}; font-size: {TYPE_HINT}px; font-weight: bold;"
                    f"font-family: {FONT_FAMILY}; background: transparent;"
                )
        except Exception:
            pass
        # Row Delete buttons inside the bill grid.
        try:
            from PySide6.QtWidgets import QPushButton
            for btn in self.findChildren(QPushButton):
                try:
                    if btn.text().strip() == "Delete" and btn.maximumWidth() <= 60:
                        btn.setStyleSheet(_fresh_row_action_style(p))
                except Exception:
                    continue
        except Exception:
            pass
        # Compact metadata strip + totals footer.
        try:
            if hasattr(self, "_metadata_strip"):
                self._metadata_strip.setStyleSheet(
                    f"#CompactSaleMetadata {{ background-color: {p['bg']}; "
                    f"border-top: 1px solid {p['border']}; border-bottom: 1px solid {p['border']}; }}"
                )
        except Exception:
            pass
        try:
            if hasattr(self, "_totals_widget"):
                self._totals_widget.setStyleSheet(
                    f"background-color: {p['surface']}; border-top: 1px solid {p['border']};"
                )
        except Exception:
            pass
        # All-Open-Bills summary block (border + two label lines).
        try:
            box = getattr(self, "_combined_box", None)
            if box is not None:
                box.setStyleSheet(
                    f"#CombinedSummary {{ background: transparent;"
                    f"  border-left: 1px solid {p['border']}; }}"
                )
            line1 = getattr(self, "_combined_line1", None)
            if line1 is not None:
                line1.setStyleSheet(
                    f"color: {p['text']}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
                    f"font-family: {FONT_FAMILY}; background: transparent;"
                )
            line2 = getattr(self, "_combined_line2", None)
            if line2 is not None:
                line2.setStyleSheet(
                    f"color: {p['text']}; font-size: {TYPE_VALUE}px; font-weight: bold;"
                    f"font-family: {FONT_FAMILY}; background: transparent;"
                )
        except Exception:
            pass
        # Everything else (combos, edits, dates, buttons, labels, popups).
        try:
            refresh_cs_tree(self)
        except Exception:
            pass
        try:
            self.update()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Populate for edit
    # ------------------------------------------------------------------

    def _populate_invoice(self, inv: dict):
        self._loaded_version = int(inv.get("version") or 1)
        full_bno = inv.get("bill_no", "")
        self._full_bill_no = full_bno
        pat = inv.get("patient_name", "")
        self.patient_name_edit.setText(pat)
        disp_bno = _display_bill_no(full_bno, patient_name=pat)
        self.bill_no_edit.setText(disp_bno)
        self.bill_no_edit.setToolTip(
            f"Full Bill No: {full_bno}" if disp_bno and full_bno else ""
        )
        if hasattr(self, "address_edit"):
            addr = inv.get("address", "")
            if not addr and pat:
                saved = CustomerDAO.get_saved_addresses_for_patient(pat)
                if len(saved) == 1:
                    addr = saved[0]
            self.address_edit.setText(addr or "")
            if addr and pat:
                self._auto_filled_address_patient = pat
                self._auto_filled_address_text = addr

        cid = inv.get("customer_id")
        if hasattr(self, "mobile_edit"):
            mob = inv.get("contact_no") or inv.get("mobile") or ""
            if not mob and pat:
                mob = CustomerDAO.get_saved_mobile_for_patient(pat)
            if not mob and cid:
                mob = self._customer_contacts.get(cid, "")
            self.mobile_edit.set_mobile_number(mob)
            if mob and pat:
                self._auto_filled_mobile_patient = pat
                self._auto_filled_mobile_digits = self.mobile_edit.get_digits()

        from PySide6.QtCore import QDate
        sd = inv.get("sale_date", "")
        if sd:
            try:
                parts = sd.split("-")
                self.sale_date.setDate(QDate(int(parts[0]), int(parts[1]), int(parts[2])))
            except Exception:
                pass

        self.sale_time_edit.setText(inv.get("sale_time", ""))
        idx = self.sale_type_combo.findText(inv.get("sale_type", "Cash"))
        if idx >= 0:
            self.sale_type_combo.setCurrentIndex(idx)

        cid = inv.get("customer_id")
        if cid:
            idx = self.customer_combo.findData(cid)
            if idx >= 0:
                self.customer_combo.setCurrentIndex(idx)

        self.patient_name_edit.setText(inv.get("patient_name", ""))

        did = inv.get("doctor_id")
        if did:
            idx = self.doctor_combo.findData(did)
            if idx >= 0:
                self.doctor_combo.setCurrentIndex(idx)
        else:
            idx_none = self.doctor_combo.findData(None)
            if idx_none >= 0:
                self.doctor_combo.setCurrentIndex(idx_none)

        items = SalesDAO.get_invoice_items(inv["id"])
        items_by_id = getattr(getattr(self, "_entry_bar", None), "_items_by_id", {})
        for it in items:
            item_id = it["item_id"]
            item_info = items_by_id.get(item_id) or ItemDAO.get_by_id(item_id) or {}
            tax_struct = item_info.get("tax_structure")
            leg_tax = item_info.get("legacy_tax_id")
            master_missing = is_item_tax_empty(tax_struct, leg_tax) if item_info else (it.get("gst_percent") is None)
            master_pct = parse_gst_percent(tax_struct, leg_tax)
            stored_pct = it.get("gst_percent")
            if stored_pct is None:
                eff_pct = float(master_pct) if master_pct is not None else 0.0
            elif float(stored_pct or 0.0) == 0.0 and not master_missing and (master_pct or 0.0) > 0.0:
                eff_pct = float(master_pct)
            else:
                eff_pct = float(stored_pct or 0.0)

            stored_hsn = normalize_hsn_code(it.get("hsn_code", ""))
            eff_hsn = stored_hsn or normalize_hsn_code(item_info.get("hsn_code", ""))
            row = _BillItemRow(
                item_id=item_id,
                item_name=it.get("item_name", ""),
                stock_batch_id=it["stock_batch_id"],
                pack_size=it.get("pack_size", ""),
                location=it.get("location", ""),
                batch_no=it.get("batch_no", ""),
                expiry=it.get("expiry", ""),
                mrp=it.get("mrp", 0.0),
                sale_qty=it.get("sale_qty", 0.0),
                discount_amount=it.get("discount_amount", 0.0),
                header_discount_share=float(it.get("header_discount_share") or 0.0),
                amount=it.get("amount", 0.0),
                net_rate=float(it.get("net_rate") or 0.0),
                purchase_rate=float(it.get("purchase_rate") or 0.0),
                scheduled=item_info.get("scheduled", ""),
                gst_percent=eff_pct,
                tax_missing=master_missing,
                hsn_code=eff_hsn,
                base_gst_percent=(
                    float(master_pct)
                    if (inv.get("is_composition") and master_pct is not None)
                    else eff_pct
                ),
            )
            self._item_rows.append(row)
            self._original_batch_qty[row.stock_batch_id] = (
                self._original_batch_qty.get(row.stock_batch_id, 0.0) + row.sale_qty
            )
        self._refresh_table()

        self._syncing_payment = True
        try:
            self.bill_disc_edit.setText(str(inv.get("discount", 0.0)))
            self.paid_edit.setText(str(inv.get("paid_amount", 0.0)))
            if has_recorded_split(inv):
                split_vals = {
                    "cash_amount": float(inv.get("cash_amount") or 0.0),
                    "upi_amount": float(inv.get("upi_amount") or 0.0),
                    "card_amount": float(inv.get("card_amount") or 0.0),
                    "credit_amount": float(inv.get("credit_amount") or 0.0),
                }
                active_legs = sum(1 for v in split_vals.values() if v > 0.005)
                st_inv = str(inv.get("sale_type") or "Cash").strip()
                net_inv = float(inv.get("net_amount") or 0.0)
                is_single_default = (
                    st_inv != "Split"
                    and active_legs <= 1
                    and abs(sum(split_vals.values()) - net_inv) <= 0.02
                    and (
                        (st_inv == "Cash" and abs(split_vals["cash_amount"] - net_inv) <= 0.02)
                        or (st_inv == "UPI" and abs(split_vals["upi_amount"] - net_inv) <= 0.02)
                        or (st_inv in ("Credit Card", "Card") and abs(split_vals["card_amount"] - net_inv) <= 0.02)
                        or (st_inv == "Credit" and abs(split_vals["credit_amount"] - net_inv) <= 0.02)
                    )
                )
                if is_single_default:
                    self._split_manual_edited = False
                    self._paid_manual_edited = False
                else:
                    self._apply_split_to_edits(split_vals)
                    self._split_manual_edited = True
                    self._paid_manual_edited = False
            else:
                st_inv = str(inv.get("sale_type") or "Cash").strip()
                self._split_manual_edited = False
                self._paid_manual_edited = (st_inv == "Credit")
        finally:
            self._syncing_payment = False
        self._cn_amount = float(inv.get("cn_amount") or 0.0)
        self._dr_amount = float(inv.get("dr_amount") or 0.0)
        try:
            from database.credit_note_dao import CreditNoteDAO
            self._applied_cn_settlements = CreditNoteDAO.get_settlements_for_invoice(inv["id"])
        except Exception:
            self._applied_cn_settlements = []

        self._recalc_totals()
        self._refresh_draft_availability()
        if getattr(self, "_popup_mode", False):
            self._refresh_customer_info()
            self._update_header_labels()

    @staticmethod
    def _lbl(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(_HEADER_LABEL)
        return lbl

    @staticmethod
    def _compact_lbl(text: str) -> QLabel:
        """Small bold caption for the metadata strip.

        Measured from the real font so the caption hugs its text instead of
        reserving a wide box, and vertically centred against its field.
        """
        lbl = QLabel(text)
        lbl.setStyleSheet(_CAPTION_STYLE)
        font = readable_font(TYPE_HINT, bold=True)
        lbl.setFont(font)
        lbl.setFixedWidth(QFontMetrics(font).horizontalAdvance(text) + 4)
        lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        return lbl

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------

    def _focus_batch_for_row(self, row: _BillItemRow):
        item_index = self._entry_bar.item_combo.findData(row.item_id)
        if item_index >= 0:
            self._entry_bar.item_combo.setCurrentIndex(item_index)
        batch_index = self._entry_bar.batch_combo.findData(row.stock_batch_id)
        if batch_index >= 0:
            self._entry_bar.batch_combo.setCurrentIndex(batch_index)
        self._entry_bar.batch_combo.lineEdit().setFocus()

    def _validate_sale_items(self) -> bool:
        batches = {}
        for row in self._item_rows:
            if row.item_id is None or not (getattr(row, "item_name", "") or "").strip():
                self._entry_bar.item_combo.lineEdit().setFocus()
                QMessageBox.warning(self, "Validation", "Please select a medicine name before saving.")
                return False
            item_check = ItemDAO.get_by_id(row.item_id)
            if not item_check or not (item_check.get("item_name") or "").strip():
                self._entry_bar.item_combo.lineEdit().setFocus()
                QMessageBox.warning(self, "Validation", "Please select a medicine name before saving.")
                return False
            if row.stock_batch_id is None:
                self._entry_bar.batch_combo.lineEdit().setFocus()
                QMessageBox.warning(self, "Validation", "A batch is required for every bill row.")
                return False
            try:
                quantity = float(row.sale_qty)
            except (TypeError, ValueError):
                quantity = 0.0
            if not math.isfinite(quantity) or quantity <= 0:
                self._focus_batch_for_row(row)
                self._entry_bar.qty_edit.setFocus()
                QMessageBox.warning(
                    self, "Validation", "Sale Quantity must be a valid number greater than 0."
                )
                return False
            try:
                discount = float(row.discount_amount)
            except (TypeError, ValueError):
                discount = float("nan")
            if not math.isfinite(discount) or discount < 0 or not math.isfinite(float(row.amount)):
                self._focus_batch_for_row(row)
                self._entry_bar.discount_edit.setFocus()
                QMessageBox.warning(self, "Validation", "Bill row amounts must be valid and non-negative.")
                return False

            batch = SalesDAO.get_batch_by_id(row.stock_batch_id)
            if not batch or batch.get("item_id") != row.item_id:
                self._focus_batch_for_row(row)
                QMessageBox.warning(
                    self, "Validation", f"Batch {row.batch_no} is no longer available for this item."
                )
                return False
            if SalesDAO.is_expired(batch.get("expiry", row.expiry)):
                self._focus_batch_for_row(row)
                QMessageBox.warning(
                    self, "Expired Batch",
                    f"Batch {batch.get('batch_no', row.batch_no)} is expired and cannot be sold."
                )
                return False
            batches[row.stock_batch_id] = batch

        for batch_id, batch in batches.items():
            draft_quantity = self._draft_qty_for_batch(batch_id)
            original_quantity = self._original_batch_qty.get(batch_id, 0.0)
            stored_quantity = float(batch.get("stock_qty", 0.0) or 0.0)
            # Multi-bill safety: unsaved quantities in *other* open drafts
            # reserve the same stored stock, so the commit-time check must
            # include them.  `own_reserved` already nets the edit allowance;
            # `other_reserved` is the in-memory reservation from sibling
            # drafts (never persisted, never double-deducted).
            other_reserved = max(
                0.0, float(self._other_draft_reserved_qty(batch_id) or 0.0)
            )
            own_reserved = reserved_quantity(draft_quantity, original_quantity)
            if own_reserved + other_reserved > stored_quantity + 1e-9:
                available = self._available_for_batch(batch_id, stored_quantity)
                row = next(r for r in self._item_rows if r.stock_batch_id == batch_id)
                self._focus_batch_for_row(row)
                QMessageBox.warning(
                    self, "Insufficient Stock",
                    f"Only {available:.0f} units are available for this batch "
                    f"(other open bills reserve {other_reserved:.0f})."
                )
                return False
        return True

    def _on_save(self):
        """Entry point for the panel's Save Sale button.

        On the Counter Sale screen this only *validates* the draft and then
        opens the Sales Bill review popup.  Inside that popup the same button
        is the final step, so it validates and commits directly.  Either way
        validation runs first and nothing is committed until it passes.
        """
        if not self._validate_for_commit():
            return
        if self._in_review_popup:
            self._commit_sale()
            return
        self._open_review_dialog()

    def _open_review_dialog(self):
        """Show the compact, centred Sales Bill review/edit popup.

        ``show()`` (not ``exec()``) is used deliberately: the popup is modal
        and application-blocking for the user, but the call returns
        immediately so the save flow stays re-entrant and testable.
        """
        self._entry_bar.close_popups()
        dialog = SalesBillReviewDialog(self, self)
        self._review_dialog = dialog
        dialog.finished.connect(self._release_review_dialog)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.focus_patient_name()
        return dialog

    def _release_review_dialog(self, *_args):
        """Drop the popup handle once it is gone (Close, Escape or Save)."""
        if getattr(self, "_review_dialog", None) is not None:
            del self._review_dialog
        self._entry_bar.close_popups()

    def _validate_for_commit(self, check_patient: bool = None) -> bool:
        """Every business rule that must pass before a sale may be written.

        Used by both the Counter Sale Save Sale step and the popup's final
        Save, so the review popup can never be the step that skips a rule.
        """
        self._commit_table_edits()
        sale_date_str = self.sale_date.date().toString("yyyy-MM-dd")
        from database.date_lock import DateLockError, validate_transaction_date
        try:
            validate_transaction_date(
                sale_date_str,
                module="SALES",
                action="EDIT" if self._invoice else "NEW",
                old_date=self._invoice.get("sale_date") if self._invoice else None,
                actor=auth.session.user,
            )
        except (DateLockError, auth.PermissionDenied) as exc:
            self.sale_date.setFocus()
            QMessageBox.warning(self, "Date Lock", str(exc))
            return False

        if not fy_view.confirm_transaction_date(
            self,
            sale_date_str,
            action="sale",
        ):
            self.sale_date.setFocus()
            return False

        if not self.customer_combo.currentData():
            self.customer_combo.setFocus()
            QMessageBox.warning(self, "Validation", "Customer is required.")
            return False

        if hasattr(self, "mobile_edit"):
            mob_digits = self.mobile_edit.get_digits()
            if mob_digits and len(mob_digits) < 10:
                self.mobile_edit.setFocus()
                QMessageBox.warning(self, "Validation", "Mobile number must be a valid 10-digit number.")
                return False

        # Drafts carry no number until Save (assigned transactionally);
        # only edits of existing named invoices require a bill number here.
        # A sale created without a patient name legitimately has a blank
        # Bill No, so editing it must never be blocked by this check.
        existing_bno = getattr(self, "_full_bill_no", None) or (self._invoice.get("bill_no") if self._invoice else None)
        original_patient_empty = bool(
            self._invoice is not None
            and not str(self._invoice.get("patient_name") or "").strip()
        )
        # An existing invoice whose stored Bill No is already blank has
        # nothing to preserve and must stay editable without inventing one.
        stored_bno = (self._invoice.get("bill_no") or "").strip() if self._invoice else ""
        if (self._invoice and not original_patient_empty and stored_bno
                and not (existing_bno or self.bill_no_edit.text().strip())):
            self.bill_no_edit.setFocus()
            QMessageBox.warning(self, "Validation", "Bill number is required.")
            return False

        typed_text = self._entry_bar.item_combo.currentText().strip()
        if typed_text and typed_text != "-- Select --":
            if not self._entry_bar.is_valid_medicine_selected():
                self._entry_bar.item_combo.lineEdit().setFocus()
                QMessageBox.warning(self, "Validation", "Please select a medicine name before saving.")
                return False

        if not self._item_rows:
            self._entry_bar.item_combo.lineEdit().setFocus()
            QMessageBox.warning(self, "Validation", "Please select a medicine name before saving.")
            return False

        if not self._validate_sale_items():
            return False

        # Patient & Doctor validation: required on final save (inside review popup)
        # when the bill contains Schedule H1 or NRX medicines!
        # When only non-H1 / non-NRX medicines are in the bill, saving without name (WALKIN) is permitted.
        if check_patient is None:
            check_patient = bool(self._in_review_popup)

        if check_patient and not self._validate_h1_nrx_requirements():
            return False

        sale_time = self.sale_time_edit.text().strip()
        time_valid = False
        for fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M:%S %p"):
            try:
                datetime.strptime(sale_time, fmt)
                time_valid = True
                break
            except ValueError:
                continue
        if not time_valid:
            self.sale_time_edit.setFocus()
            QMessageBox.warning(self, "Validation", "Enter a valid sale time in HH:MM format.")
            return False

        self._recalc_totals()

        total_amount = _round2(float(_d(sum(r.amount for r in self._item_rows))))
        bill_discount_text = self.bill_disc_edit.text().strip()
        try:
            bill_discount = float(bill_discount_text) if bill_discount_text else 0.0
        except ValueError:
            bill_discount = float("nan")
        if (not math.isfinite(bill_discount) or bill_discount < 0 or
                bill_discount > total_amount):
            self.bill_disc_edit.setFocus()
            QMessageBox.warning(
                self, "Validation",
                "Bill discount must be a valid amount between 0 and the bill total."
            )
            return False

        paid_text = self.paid_edit.text().strip()
        try:
            paid = float(paid_text) if paid_text else 0.0
        except ValueError:
            paid = float("nan")
        if not math.isfinite(paid) or paid < 0:
            self.paid_edit.setFocus()
            QMessageBox.warning(
                self, "Validation", "Paid amount must be a valid non-negative amount."
            )
            return False

        # Single-payment mode (Multi-Payment Split removed).
        return True

    def _commit_sale(self):
        """Write the sale: one invoice, one stock deduction, one posting.

        Only reachable through the popup's final Save (or directly from a
        panel already inside that popup).  Stock and accounting are handled
        by the established SalesDAO transaction, so the review popup adds no
        accounting behaviour of its own.
        """
        if self._commit_locked:
            # Double-submit guard: a second click on Save cannot produce a
            # second invoice, deduction or posting set.
            return
        self._commit_locked = True

        try:
            self._recalc_totals()
            total_amount = _round2(float(_d(sum(r.amount for r in self._item_rows))))
            bill_discount = _safe_float(self.bill_disc_edit.text())
            split_amounts, paid, resolved_sale_type = self._resolve_panel_payment_split()
            cn_amount = getattr(self, "_cn_amount", 0.0)
            dr_amount = getattr(self, "_dr_amount", 0.0)
            settlements = getattr(self, "_applied_cn_settlements", None)
            unrounded_net = _round2(total_amount - bill_discount - cn_amount + dr_amount)
            round_off, net_amount = _compute_bill_round_off(unrounded_net)
            sale_date = self.sale_date.date().toString("yyyy-MM-dd")
            sale_time = self.sale_time_edit.text().strip()
            sale_type = resolved_sale_type
            if not self._validate_h1_nrx_requirements():
                self._commit_locked = False
                return

            pat_text = self.patient_name_edit.text().strip() if hasattr(self, "patient_name_edit") else ""
            patient_was_walkin = is_walkin_name(pat_text)
            patient_name = pat_text if pat_text else "WALKIN"
            cid = self.customer_combo.currentData()
            did = self._selected_doctor_id()
            if cid is None:
                cid = CustomerDAO.get_or_create_walkin()

            if self._invoice:
                if patient_was_walkin:
                    # Named bill reverted to WALKIN clears its bill_no in DAO
                    # and records a high-water mark so the number is not reused.
                    bill_no = ""
                else:
                    bill_no = (
                        getattr(self, "_full_bill_no", None)
                        or self._invoice.get("bill_no")
                        or ""
                    )
                    bill_no = str(bill_no).strip()
            elif patient_was_walkin:
                # An unnamed / WALKIN sale without H1/NRX keeps a blank Bill No
                bill_no = ""
            else:
                raw_cand = getattr(self, "_full_bill_no", None) or SalesDAO.generate_next_bill_no()
                try:
                    from database import financial_year as _fy
                    _active = _fy.get_active_financial_year()
                    _act_name = (_active.get("name") if _active else "") or ""
                except Exception:
                    _act_name = ""
                _act_name = (_act_name or "").strip()
                if _act_name and raw_cand and raw_cand.isdigit():
                    raw_cand = f"{_act_name}-{raw_cand}"
                bill_no = raw_cand
            remarks = self._remarks_text()
            items_data = [r.to_dict() for r in self._item_rows]

            if self._invoice:
                # Edit: update in place — stock is adjusted, bill_no transitions
                # atomically (blank->named assigns next sequence, named->walkin
                # clears to ""), and accounting is reversed + re-posted atomically.
                update_kwargs = dict(
                    invoice_id=self._invoice["id"],
                    bill_no=bill_no, sale_date=sale_date,
                    sale_time=sale_time, sale_type=sale_type,
                    customer_id=cid, patient_name=patient_name,
                    doctor_id=did, discount=bill_discount,
                    paid_amount=paid, total_amount=total_amount,
                    round_off=round_off, net_amount=net_amount,
                    remarks=remarks, items=items_data,
                    cn_amount=cn_amount, dr_amount=dr_amount,
                    settlements=settlements,
                    cash_amount=split_amounts["cash_amount"],
                    upi_amount=split_amounts["upi_amount"],
                    card_amount=split_amounts["card_amount"],
                    credit_amount=split_amounts["credit_amount"],
                    is_composition=self._is_composition_mode(),
                )
                loaded_ver = getattr(self, "_loaded_version", None)
                passed_expected_ver = (
                    loaded_ver is not None
                    and accepts_keyword_arg(SalesDAO.update_invoice, "expected_version")
                )
                if passed_expected_ver:
                    update_kwargs["expected_version"] = int(loaded_ver)

                ok, assigned_bno = call_with_db_lock_retry(
                    self,
                    lambda: SalesDAO.update_invoice(**update_kwargs),
                    action_label="save sale",
                )
                if not ok:
                    self._commit_locked = False
                    return
                if passed_expected_ver:
                    self._loaded_version = int(loaded_ver) + 1
                    if isinstance(self._invoice, dict):
                        self._invoice["version"] = self._loaded_version
                self._last_saved_invoice_id = int(self._invoice["id"])
                self._full_bill_no = assigned_bno or ""
                self._invoice["bill_no"] = assigned_bno or ""
                disp_bno = _display_bill_no(
                    assigned_bno or "",
                    patient_name="" if patient_was_walkin else patient_name,
                )
                self.bill_no_edit.blockSignals(True)
                self.bill_no_edit.setText(disp_bno)
                self.bill_no_edit.blockSignals(False)
                self.bill_no_edit.setToolTip(
                    f"Full Bill No: {assigned_bno}" if disp_bno and assigned_bno else ""
                )
            else:
                ok, inserted_id = call_with_db_lock_retry(
                    self,
                    lambda: SalesDAO.insert_invoice(
                        bill_no=bill_no, sale_date=sale_date, sale_time=sale_time,
                        sale_type=sale_type, customer_id=cid,
                        patient_name=patient_name, doctor_id=did,
                        discount=bill_discount, paid_amount=paid,
                        total_amount=total_amount, round_off=round_off,
                        net_amount=net_amount, remarks=remarks,
                        items=items_data,
                        cn_amount=cn_amount, dr_amount=dr_amount,
                        settlements=settlements,
                        cash_amount=split_amounts["cash_amount"],
                        upi_amount=split_amounts["upi_amount"],
                        card_amount=split_amounts["card_amount"],
                        credit_amount=split_amounts["credit_amount"],
                        is_composition=self._is_composition_mode(),
                    ),
                    action_label="save sale",
                )
                if not ok:
                    self._commit_locked = False
                    return
                self._last_saved_invoice_id = int(inserted_id)
            addr_text = self.address_edit.text().strip() if hasattr(self, "address_edit") else ""
            mobile_digits = self.mobile_edit.get_digits() if hasattr(self, "mobile_edit") else ""
            if addr_text or mobile_digits:
                try:
                    CustomerDAO.save_patient_address(
                        patient_name=patient_name,
                        address=addr_text,
                        customer_id=cid,
                        contact_no=mobile_digits,
                    )
                except Exception:
                    pass
            self._saved = True
            self._provisional_bill_no = False
            self.saved.emit()
        except RecalledBatchError as e:
            self._commit_locked = False
            QMessageBox.warning(self, "Recalled Batch Blocked", str(e))
        except Exception as e:
            self._commit_locked = False
            from database.gst_period_lock import GstPeriodLockedError
            if is_concurrent_edit_error(e):
                QMessageBox.warning(self, "Concurrent Edit", CONCURRENT_EDIT_MESSAGE)
            elif isinstance(e, GstPeriodLockedError):
                QMessageBox.warning(self, "GST Period Locked", str(e))
            else:
                QMessageBox.critical(self, "Error", f"Failed to save sale:\n{e}")

    # ------------------------------------------------------------------
    # Draft hand-off to / from the Sales Bill review popup
    # ------------------------------------------------------------------

    def draft_state(self) -> dict:
        """Snapshot of the unsaved draft, for the review popup to edit.

        Pure copy — nothing is written and no stock is reserved by taking
        this snapshot, which is what keeps the popup free of side effects.
        """
        self._commit_table_edits()
        return {
            "bill_no": getattr(self, "_full_bill_no", None) or self.bill_no_edit.text(),
            "provisional_bill_no": self._provisional_bill_no,
            "sale_date": self.sale_date.date(),
            "sale_time": self.sale_time_edit.text(),
            "sale_type": self.sale_type_combo.currentText(),
            "customer_id": self.customer_combo.currentData(),
            "patient_name": self.patient_name_edit.text(),
            "address": self.address_edit.text() if hasattr(self, "address_edit") else "",
            "mobile": self.mobile_edit.get_digits() if hasattr(self, "mobile_edit") else "",
            "doctor_id": self._selected_doctor_id(),
            "bill_discount": self.bill_disc_edit.text(),
            "paid_amount": self.paid_edit.text(),
            "cash_amount": self.cash_edit.text(),
            "upi_amount": self.upi_edit.text(),
            "card_amount": self.card_edit.text(),
            "credit_amount": self.credit_edit.text(),
            "split_manual_edited": self._split_manual_edited,
            "paid_manual_edited": self._paid_manual_edited,
            "cn_amount": getattr(self, "_cn_amount", 0.0),
            "dr_amount": getattr(self, "_dr_amount", 0.0),
            "applied_cn_settlements": list(getattr(self, "_applied_cn_settlements", []) or []),
            "invoice": self._invoice,
            "loaded_version": getattr(self, "_loaded_version", None),
            "original_batch_qty": dict(self._original_batch_qty),
            "rows": [
                {
                    "item_id": r.item_id,
                    "item_name": r.item_name,
                    "stock_batch_id": r.stock_batch_id,
                    "pack_size": r.pack_size,
                    "location": r.location,
                    "batch_no": r.batch_no,
                    "expiry": r.expiry,
                    "mrp": r.mrp,
                    "sale_qty": r.sale_qty,
                    "discount_amount": r.discount_amount,
                    "header_discount_share": getattr(r, "header_discount_share", 0.0),
                    "amount": r.amount,
                    "net_rate": getattr(r, "net_rate", 0.0),
                    "purchase_rate": getattr(r, "purchase_rate", 0.0),
                    "scheduled": getattr(r, "scheduled", ""),
                    "gst_percent": getattr(r, "gst_percent", 0.0),
                    "hsn_code": getattr(r, "hsn_code", ""),
                    "base_gst_percent": getattr(r, "_base_gst_percent", getattr(r, "gst_percent", 0.0)),
                    "taxable_amount": getattr(r, "taxable_amount", 0.0),
                    "cgst_amount": getattr(r, "cgst_amount", 0.0),
                    "sgst_amount": getattr(r, "sgst_amount", 0.0),
                    "igst_amount": getattr(r, "igst_amount", 0.0),
                    "gst_amount": getattr(r, "gst_amount", 0.0),
                    "tax_missing": getattr(r, "tax_missing", False),
                }
                for r in self._item_rows
            ],
        }

    def load_draft_state(self, state: dict):
        """Adopt a draft snapshot (used by the review popup to load the bill)."""
        self._invoice = state.get("invoice")
        _lv = state.get("loaded_version")
        if _lv is not None:
            self._loaded_version = int(_lv)
        elif self._invoice:
            self._loaded_version = int(self._invoice.get("version") or 1)
        else:
            self._loaded_version = None
        # A newly loaded workspace is committable: clear the previous
        # double-submit lock and saved flag so sequential multi-bill
        # saves cannot be swallowed by the prior bill's lock.
        self._commit_locked = False
        self._saved = False
        self._cn_amount = float(state.get("cn_amount") or 0.0)
        self._dr_amount = float(state.get("dr_amount") or 0.0)
        self._applied_cn_settlements = list(state.get("applied_cn_settlements") or [])
        self._provisional_bill_no = bool(state.get("provisional_bill_no", False))
        raw_bno = state.get("bill_no", "")
        self._full_bill_no = raw_bno
        self.bill_no_edit.setText(_display_bill_no(raw_bno))
        self.bill_no_edit.setToolTip(
            f"{raw_bno} (preview, assigned on Save)" if self._provisional_bill_no else (f"Full Bill No: {raw_bno}" if raw_bno else "")
        )

        date_value = state.get("sale_date")
        if date_value is not None:
            self.sale_date.setDate(date_value)

        self.sale_time_edit.setText(state.get("sale_time", ""))

        type_index = self.sale_type_combo.findText(state.get("sale_type", "Cash"))
        if type_index >= 0:
            self.sale_type_combo.setCurrentIndex(type_index)

        customer_index = self.customer_combo.findData(state.get("customer_id"))
        if customer_index >= 0:
            self.customer_combo.setCurrentIndex(customer_index)

        self.patient_name_edit.setText(state.get("patient_name", ""))

        if hasattr(self, "address_edit"):
            addr = state.get("address", "")
            if addr:
                self.address_edit.setText(addr)
                if state.get("patient_name"):
                    self._auto_filled_address_patient = state.get("patient_name")
                    self._auto_filled_address_text = addr
            else:
                pat = state.get("patient_name", "")
                if pat:
                    self._update_address_for_patient(pat)

        if hasattr(self, "mobile_edit"):
            mob = state.get("mobile", "")
            if mob:
                self.mobile_edit.set_mobile_number(mob)
                if state.get("patient_name"):
                    self._auto_filled_mobile_patient = state.get("patient_name")
                    self._auto_filled_mobile_digits = self.mobile_edit.get_digits()
            else:
                pat = state.get("patient_name", "")
                if pat:
                    self._update_mobile_for_patient(pat)
                else:
                    self.mobile_edit.set_mobile_number("")

        did = state.get("doctor_id")
        if did is not None:
            doctor_index = self.doctor_combo.findData(did)
            if doctor_index >= 0:
                self.doctor_combo.setCurrentIndex(doctor_index)
            else:
                self._select_default_doctor()
        else:
            self._select_default_doctor()

        self._syncing_payment = True
        try:
            self.bill_disc_edit.setText(state.get("bill_discount", "0.00"))
            self.paid_edit.setText(state.get("paid_amount", "0.00"))
            self._split_manual_edited = bool(state.get("split_manual_edited", False))
            self._paid_manual_edited = bool(state.get("paid_manual_edited", False))
            if self._split_manual_edited or any(
                k in state for k in ("cash_amount", "upi_amount", "card_amount", "credit_amount")
            ):
                self.cash_edit.setText(str(state.get("cash_amount", "0.00")))
                self.upi_edit.setText(str(state.get("upi_amount", "0.00")))
                self.card_edit.setText(str(state.get("card_amount", "0.00")))
                self.credit_edit.setText(str(state.get("credit_amount", "0.00")))
        finally:
            self._syncing_payment = False

        self._original_batch_qty = dict(state.get("original_batch_qty") or {})
        self._item_rows = [
            _BillItemRow(
                item_id=row["item_id"],
                item_name=row["item_name"],
                stock_batch_id=row["stock_batch_id"],
                pack_size=row["pack_size"],
                location=row["location"],
                batch_no=row["batch_no"],
                expiry=row["expiry"],
                mrp=row["mrp"],
                sale_qty=row["sale_qty"],
                discount_amount=row["discount_amount"],
                header_discount_share=float(row.get("header_discount_share") or 0.0),
                amount=row["amount"],
                net_rate=float(row.get("net_rate") or 0.0),
                purchase_rate=float(row.get("purchase_rate") or 0.0),
                scheduled=row.get("scheduled", ""),
                gst_percent=float(row.get("gst_percent") or 0.0),
                hsn_code=row.get("hsn_code", ""),
                base_gst_percent=float(row.get("base_gst_percent", row.get("gst_percent") or 0.0) or 0.0),
                taxable_amount=float(row.get("taxable_amount") or 0.0),
                cgst_amount=float(row.get("cgst_amount") or 0.0),
                sgst_amount=float(row.get("sgst_amount") or 0.0),
                igst_amount=float(row.get("igst_amount") or 0.0),
                gst_amount=float(row.get("gst_amount") or 0.0),
                tax_missing=bool(row.get("tax_missing", False)),
            )
            for row in state.get("rows") or []
        ]
        self._refresh_table()
        self._recalc_totals()
        self._refresh_draft_availability()
        self._entry_bar.set_cno(self.bill_no_edit.text())
        self._entry_bar.clear()
        self._entry_bar.reset_batch()

    def _focus_entry_on_first_row(self):
        """No-op: entry bar stays clean with Batch input empty on review/load."""
        pass

    @property
    def was_saved(self) -> bool:
        return self._saved

    @property
    def last_saved_invoice_id(self) -> int | None:
        return self._last_saved_invoice_id


class _SaleDialog(QDialog):
    """Modal wrapper around :class:`_SalePanel` (compatibility only).

    The Counter Sale page uses the panel inline; this wrapper is kept so
    the modal entry point keeps working for any external caller.  It adds
    no transaction behaviour of its own.
    """

    def __init__(self, parent: QWidget | None = None, *,
                 invoice: dict | None = None):
        super().__init__(parent)
        _keep_alive(self)
        self.setWindowTitle("Counter Sale")
        self.setMinimumWidth(1024)
        self.setMinimumHeight(620)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._panel = _SalePanel(self, invoice=invoice)
        layout.addWidget(self._panel)

        self._panel.saved.connect(self.accept)
        self._panel.cancelled.connect(self.reject)

    @property
    def was_saved(self) -> bool:
        return self._panel.was_saved


# ======================================================================
# Sales Bill â€” review / edit popup (compact, modal, classic layout)
# ======================================================================

# Sales Bill popup chrome.  The old solid blue banner was removed: the
# native window title bar already identifies the dialog, so the freed
# vertical space goes to the Bill Items table.  Voucher No / Date / Time
# live in one compact metadata row below the title bar (see
# _build_compact_voucher_row), using the live Day/Night palette.
_BILL_HEADER_BG = "#1f5c9e"  # kept for backwards-compat imports; unused
# Horizontal space the popup's own chrome takes from the item entry row:
# the body widget's margins and the vertical border either side.
_POPUP_BODY_CHROME = 16
# Default slot for the CNo mirror at the head of the popup's entry row.
# The actual width is measured from the bill number text (compact yet never
# clipped); this is only the fallback before the first measurement.
_POPUP_CNO_WIDTH = 56
# Bounds for the measured CNo slot: compact for simple numbers (1911),
# wide enough for long FY numbers without stealing Item/Batch space.
_POPUP_CNO_MIN_WIDTH = 44
_POPUP_CNO_MAX_WIDTH = 140
_BILL_DIALOG_STYLE = (
    f"QDialog#SalesBillDialog {{ background-color: {_SURFACE}; }}"
)


class SalesBillReviewDialog(QDialog):

    def focus_patient_name(self):
        """Put keyboard focus on Patient Name in review dialog."""
        if hasattr(self, "_panel") and hasattr(self._panel, "focus_patient_name"):
            self._panel.focus_patient_name()

    """Compact "Sales Bill" review/edit step for Counter Sale.

    Opened by the Counter Sale **Save Sale** button *after* the draft has
    been validated, or by the History **Edit** action to edit an existing bill.
    It shows the bill and lets the user correct the customer, patient,
    doctor, quantities, discounts and line items before committing.

    Transaction contract
    --------------------
    * Opening this popup writes nothing: no invoice, no stock deduction,
      no accounting entry.  It only takes a copy of the unsaved draft or
      loads the existing invoice.
    * **Save** runs the full validation again and then performs the commit
      (insert new or update existing via ``SalesDAO.update_invoice``).
    * **Close** / **Escape** discard the changes and leave the bill untouched.
    """

    saved = Signal()

    def __init__(
        self,
        panel: _SalePanel,
        parent: QWidget | None = None,
        *,
        invoice: dict | None = None,
        reservation_provider: object | None = None,
    ):
        super().__init__(parent)
        _keep_alive(self)
        self._initial_focus_done = False
        self._source_panel = panel
        self._invoice_to_edit = invoice
        self._is_editing = invoice is not None
        self.setObjectName("SalesBillDialog")
        self.setWindowTitle("Edit Sales Bill" if self._is_editing else "Sales Bill")
        self.setModal(True)
        self.setStyleSheet(_BILL_DIALOG_STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # No blue banner: the native window title bar already says
        # "Sales Bill".  Voucher No / Date / Time live in one compact row
        # inside the panel's top strip (see _build_popup_top_strip), so no
        # invoice identity is lost and the freed 56 px goes to the table.
        body = QWidget()
        body.setObjectName("SalesBillBody")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(8, 6, 8, 6)
        body_layout.setSpacing(6)

        # The editable copy of the draft or invoice.  Review mode makes its own
        # "Save Sale" behave as the final commit instead of opening a
        # second popup.
        self._panel = _SalePanel(body, popup_mode=True)
        self._panel._in_review_popup = True
        if self._is_editing:
            self._panel.load_invoice(invoice)
        else:
            self._panel.load_draft_state(panel.draft_state())
            if self._panel.doctor_combo.currentData() is None:
                self._panel._select_default_doctor()
        # A review copy must honour reservations made by the other open
        # Counter Sale drafts just like the inline panel does.
        if reservation_provider is not None:
            self._panel.set_other_draft_reservation_provider(reservation_provider)
        else:
            self._panel.set_other_draft_reservation_provider(
                panel._other_draft_reserved_qty
            )
        # Remove the duplicate upper totals summary: the panel's own
        # Total Amt / Round Off / NET AMT row would repeat the dialog's
        # single compact footer.  The hidden labels still exist so
        # _recalc_totals and the totals_changed signal keep working; they
        # simply take no vertical space.
        try:
            self._panel._totals_widget.setVisible(False)
        except Exception:
            pass

        body_layout.addWidget(self._panel, 1)
        root.addWidget(body, 1)

        root.addWidget(self._build_actions())

        # The popup's Remarks box is the bill's remarks source when the sale
        # is committed from here; an edited bill shows its stored remarks.
        self._panel.remarks_edit = self.remarks_edit
        inv_data = self._panel._invoice
        if inv_data:
            self.remarks_edit.setText(inv_data.get("remarks") or "")

        # A successful commit re-emits on the *source* panel so the Counter
        # Sale page performs its normal history refresh / form reset.
        # In edit mode, do not forward to _source_panel (which resets the active draft).
        # Instead, emit the dialog's own saved signal.
        if not self._is_editing:
            self._panel.saved.connect(self._source_panel.saved.emit)
        else:
            self._panel.saved.connect(self.saved.emit)
        # Cancel inside the popup means "discard", exactly like Close.
        self._panel.cancelled.connect(self.reject)

        self._resize_compact()
        # The popup's own width is only known now, so the Item Entry row is
        # measured and sized to fit exactly this window.
        self._panel.apply_popup_entry_widths(self.width() - _POPUP_BODY_CHROME)
        self._panel._entry_bar.close_popups()
        self._panel._entry_bar.reset_batch()
        self._panel._entry_bar.clear()
        self.focus_patient_name()

    def showEvent(self, event):
        super().showEvent(event)
        try:
            if hasattr(self, "_panel") and hasattr(self._panel, "_entry_bar"):
                self._panel._entry_bar.close_popups()
                self._panel._entry_bar.reset_batch()
                self._panel._entry_bar.reload_items_if_needed(keep_selection=True)
                self._panel.apply_popup_entry_widths(self.width() - _POPUP_BODY_CHROME)
            if not getattr(self, "_initial_focus_done", False):
                self._initial_focus_done = True
                self.focus_patient_name()
                QTimer.singleShot(0, self.focus_patient_name)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------


    def _build_blue_header(self, panel: _SalePanel) -> QWidget:
        """Compact Voucher No / Date / Time row (blue banner removed).

        Kept under the old name for backwards compatibility.  The native
        window title bar already says "Sales Bill", so this is a single
        compact metadata row using the live Day/Night palette — no large
        blue banner, no duplicated title.  The full invoice number, date
        and time are preserved here.
        """
        bar = QWidget()
        bar.setObjectName("SalesBillHeader")
        # Compact single row; the panel's own top strip carries the same
        # three values, so this row is intentionally small.
        bar.setFixedHeight(30)
        try:
            p = palette()
            bar.setStyleSheet(
                f"#SalesBillHeader {{ background-color: {p['surface']};"
                f"  border-bottom: 1px solid {p['border']}; }}"
            )
            cap_style = (
                f"color: {p['text_dim']}; font-size: {TYPE_FORM_LABEL}px;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )
            val_style = (
                f"color: {p['text']}; font-size: {TYPE_VALUE}px; font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )
        except Exception:
            cap_style = _CAPTION_STYLE
            val_style = _LABEL_STYLE
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 2, 12, 2)
        layout.setSpacing(12)

        def _pair(caption: str, value: str, min_w: int) -> None:
            cap = QLabel(caption)
            cap.setStyleSheet(cap_style)
            layout.addWidget(cap)
            val = QLabel("--" if value is None else str(value))
            val.setStyleSheet(val_style)
            val.setMinimumWidth(min_w)
            layout.addWidget(val)
            if caption == "Voucher No":
                self._header_voucher_label = val
            elif caption == "Date":
                self._header_date_label = val
            elif caption == "Time":
                self._header_time_label = val

        try:
            raw_bno = panel.bill_no_edit.text() or ""
            patient_for_display = (
                panel.patient_name_edit.text()
                if getattr(panel, "_invoice", None) is not None else None
            )
            display_bno = (
                _display_bill_no(raw_bno, patient_name=patient_for_display)
                if raw_bno.strip() else ""
            )
            _pair("Voucher No", display_bno, 140)
            if hasattr(self, "_header_voucher_label"):
                self._header_voucher_label.setToolTip(
                    f"Full Voucher: {raw_bno}" if display_bno and raw_bno else ""
                )
            _pair("Date", panel.sale_date.date().toString("dd-MM-yyyy"), 100)
            _pair("Time", panel.sale_time_edit.text() or "--", 70)
        except Exception:
            pass

        layout.addStretch(1)
        return bar

    def _compact_footer_block(self, row: QHBoxLayout, title: str,
                                attr: str, initial: str, width: int,
                                *, net: bool = False) -> None:
        """One caption-over-value block inside the single compact footer."""
        box = QVBoxLayout()
        box.setSpacing(1)
        box.setContentsMargins(0, 0, 0, 0)
        cap = QLabel(title)
        cap.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        cap.setAlignment(Qt.AlignCenter)
        cap.setFixedWidth(width)
        box.addWidget(cap)
        val = QLabel(initial)
        val.setAlignment(Qt.AlignCenter)
        val.setFixedWidth(width)
        # Compact value height so the whole footer stays one short band.
        val.setFixedHeight(26)
        if net:
            # Larger bold type identifies Net; no boxed border so Day/Night
            # refresh (which rewrites label `color:` only) can never leave
            # a stale light border in Night Mode.
            val.setStyleSheet(
                f"color: {_TEXT}; font-size: {TYPE_VALUE_EMPHASIS}px;"
                f"font-weight: bold; background: transparent;"
                f"font-family: {FONT_FAMILY};"
            )
        else:
            val.setStyleSheet(
                f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )
        box.addWidget(val)
        setattr(self, attr, val)
        row.addLayout(box)

    def _build_actions(self) -> QWidget:
        """Single compact totals/remarks footer matching Pharma-WINNER reference + Save/Close.

        Left side: Total Items count and multiline Remarks.
        Right side: 'Net Receivable' block with Total Amount, Less CN Amt + Credit Note button,
        Round off, Less Bill Discount, Add Dr Amt, and Net Amount.
        Bottom: Save and Close buttons.
        """
        bar = QWidget()
        bar.setObjectName("SalesBillActions")
        bar.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        bar.setStyleSheet(
            f"#SalesBillActions {{ background-color: {_SURFACE};"
            f"  border-top: 1px solid {_BORDER}; }}"
        )
        main_layout = QVBoxLayout(bar)
        main_layout.setContentsMargins(12, 4, 12, 4)
        main_layout.setSpacing(4)

        # Upper row: Left side (Total Items + Remarks) and Right side (Net Receivable group)
        content_row = QHBoxLayout()
        content_row.setContentsMargins(0, 0, 0, 0)
        content_row.setSpacing(16)

        # ---- Left: Total Items and Remarks ----
        left_box = QVBoxLayout()
        left_box.setSpacing(4)
        left_box.setContentsMargins(0, 0, 0, 0)

        # Total Items
        items_row = QHBoxLayout()
        items_row.setSpacing(6)
        lbl_ti = QLabel("Total Items")
        lbl_ti.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        items_row.addWidget(lbl_ti)

        self._total_items_label = QLabel(str(len(self._panel._item_rows)))
        self._total_items_label.setAlignment(Qt.AlignCenter)
        self._total_items_label.setFixedWidth(50)
        self._total_items_label.setFixedHeight(24)
        self._total_items_label.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
            f"background-color: {_SURFACE}; border: 1px solid {_BORDER}; font-family: {FONT_FAMILY};"
        )
        items_row.addWidget(self._total_items_label)
        items_row.addStretch(1)
        left_box.addLayout(items_row)

        # Remarks
        rem_row = QHBoxLayout()
        rem_row.setSpacing(6)
        lbl_rem = QLabel("Remarks")
        lbl_rem.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        rem_row.addWidget(lbl_rem, 0, Qt.AlignTop)

        self.remarks_edit = QTextEdit()
        self.remarks_edit.setStyleSheet(_EDIT_STYLE)
        self.remarks_edit.setMinimumWidth(180)
        self.remarks_edit.setMaximumWidth(280)
        self.remarks_edit.setFixedHeight(46)
        rem_row.addWidget(self.remarks_edit, 1)
        left_box.addLayout(rem_row)

        content_row.addLayout(left_box, 0)
        content_row.addStretch(1)

        # ---- Right: Net Receivable group (Matching Screenshot 2) ----
        nr_group = QGroupBox("Net Receivable")
        nr_group.setStyleSheet(
            f"QGroupBox {{ font-size: 11px; font-weight: bold; color: {_TEXT}; "
            f"border: 1px solid {_BORDER}; border-radius: 4px; margin-top: 6px; padding-top: 6px; }}"
            f"QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; color: #0284c7; }}"
        )
        nr_grid = QGridLayout(nr_group)
        nr_grid.setContentsMargins(10, 6, 10, 6)
        nr_grid.setHorizontalSpacing(10)
        nr_grid.setVerticalSpacing(4)

        def _cap_lbl(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setStyleSheet(
                f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px; font-weight: bold;"
                f"background: transparent; font-family: {FONT_FAMILY};"
            )
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            return lbl

        def _val_box(initial: str, width: int = 80, net: bool = False) -> QLabel:
            lbl = QLabel(initial)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            lbl.setFixedWidth(width)
            lbl.setFixedHeight(24)
            if net:
                lbl.setStyleSheet(
                    f"color: {_TEXT}; font-size: {TYPE_VALUE_EMPHASIS}px; font-weight: bold;"
                    f"background-color: {_SURFACE}; border: 1px solid {_BORDER}; padding-right: 4px; font-family: {FONT_FAMILY};"
                )
            else:
                lbl.setStyleSheet(
                    f"color: {_TEXT}; font-size: {TYPE_VALUE}px; font-weight: bold;"
                    f"background-color: {_SURFACE}; border: 1px solid {_BORDER}; padding-right: 4px; font-family: {FONT_FAMILY};"
                )
            return lbl

        # Row 0: Total Amount | Less CN Amt + [Credit Note] | Round off
        nr_grid.addWidget(_cap_lbl("Total Amount"), 0, 0)
        self._footer_total_amount = _val_box(self._panel.total_amount_label.text(), 85)
        nr_grid.addWidget(self._footer_total_amount, 0, 1)

        nr_grid.addWidget(_cap_lbl("Less CN Amt"), 0, 2)
        cn_box_layout = QHBoxLayout()
        cn_box_layout.setContentsMargins(0, 0, 0, 0)
        cn_box_layout.setSpacing(4)
        self._cn_amt_edit = _make_edit()
        self._cn_amt_edit.setFixedWidth(65)
        self._cn_amt_edit.setFixedHeight(24)
        self._cn_amt_edit.setAlignment(Qt.AlignRight)
        init_cn = getattr(self._panel, "_cn_amount", 0.0)
        if init_cn > 0:
            self._cn_amt_edit.setText(f"{init_cn:.2f}")
        self._cn_amt_edit.textEdited.connect(self._on_cn_amt_edited)
        cn_box_layout.addWidget(self._cn_amt_edit)

        self._credit_note_btn = QPushButton("Credit Note")
        self._credit_note_btn.setAutoDefault(False)
        self._credit_note_btn.setToolTip("Select or issue customer credit notes (Ctrl+C)")
        self._credit_note_btn.setFixedHeight(24)
        self._credit_note_btn.setStyleSheet(
            "QPushButton { background-color: #0284c7; color: white; font-weight: bold; "
            "padding: 2px 8px; border: none; border-radius: 3px; font-size: 11px; }"
            "QPushButton:hover { background-color: #0369a1; }"
        )
        self._credit_note_btn.clicked.connect(self._open_credit_note_dialog)
        cn_box_layout.addWidget(self._credit_note_btn)
        nr_grid.addLayout(cn_box_layout, 0, 3)

        nr_grid.addWidget(_cap_lbl("Round off"), 0, 4)
        self._footer_round_off = _val_box(self._panel.round_off_label.text(), 55)
        nr_grid.addWidget(self._footer_round_off, 0, 5)

        # Row 1: Less Bill Discount | Add Dr Amt | Net Amount
        nr_grid.addWidget(_cap_lbl("Less Bill Discount"), 1, 0)
        self._footer_bill_discount = _val_box(f"{_safe_float(self._panel.bill_disc_edit.text()):.2f}", 85)
        nr_grid.addWidget(self._footer_bill_discount, 1, 1)

        nr_grid.addWidget(_cap_lbl("Add Dr Amt"), 1, 2)
        self._dr_amt_edit = _make_edit()
        self._dr_amt_edit.setFixedWidth(65)
        self._dr_amt_edit.setFixedHeight(24)
        self._dr_amt_edit.setAlignment(Qt.AlignRight)
        init_dr = getattr(self._panel, "_dr_amount", 0.0)
        if init_dr > 0:
            self._dr_amt_edit.setText(f"{init_dr:.2f}")
        self._dr_amt_edit.textEdited.connect(self._on_dr_amt_edited)
        nr_grid.addWidget(self._dr_amt_edit, 1, 3)

        nr_grid.addWidget(_cap_lbl("Net Amount"), 1, 4)
        self._footer_net_amount = _val_box(self._panel.net_amt_label.text(), 75, net=True)
        nr_grid.addWidget(self._footer_net_amount, 1, 5)

        content_row.addWidget(nr_group, 0)
        main_layout.addLayout(content_row)

        # ---- Middle row: Payment Split (Cash + UPI + Card + Credit = Net Amount) ----
        self._payment_split_group = QGroupBox("Payment Split (Cash + UPI + Card + Credit)")
        self._payment_split_group.setObjectName("PaymentSplitGroup")
        self._payment_split_group.setStyleSheet(
            f"QGroupBox {{ font-size: 11px; font-weight: bold; color: {_TEXT}; "
            f"border: 1px solid {_BORDER}; border-radius: 4px; margin-top: 4px; padding-top: 4px; }}"
            f"QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; color: #0284c7; }}"
        )
        split_row = QHBoxLayout(self._payment_split_group)
        split_row.setContentsMargins(10, 6, 10, 6)
        split_row.setSpacing(10)

        for caption, widget in (
            ("Cash", self._panel.cash_edit),
            ("UPI", self._panel.upi_edit),
            ("Card", self._panel.card_edit),
            ("Credit", self._panel.credit_edit),
        ):
            split_row.addWidget(_cap_lbl(caption))
            widget.setParent(self._payment_split_group)
            widget.setStyleSheet(_EDIT_STYLE)
            widget.setFixedWidth(92)
            widget.setFixedHeight(26)
            widget.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            widget.show()
            split_row.addWidget(widget)

        self._bal_credit_btn = QPushButton("Bal -> Credit")
        self._bal_credit_btn.setAutoDefault(False)
        self._bal_credit_btn.setFixedHeight(26)
        self._bal_credit_btn.setToolTip("Assign remaining Net - (Cash + UPI + Card) balance to Credit")
        self._bal_credit_btn.setStyleSheet(_BTN_SECONDARY)
        self._bal_credit_btn.clicked.connect(self._panel._balance_remaining_to_credit)
        split_row.addWidget(self._bal_credit_btn)

        split_row.addStretch(1)
        self._payment_split_status = QLabel("")
        self._panel._payment_split_status_label = self._payment_split_status
        split_row.addWidget(self._payment_split_status)
        self._payment_split_group.hide()
        self._panel._sync_default_split_if_auto()

        # Hidden fallback attributes for backwards compatibility
        self._footer_cn_amount = self._cn_amt_edit
        self._footer_dr_amount = self._dr_amt_edit
        self._footer_credit_note = QLabel("0.00")
        self._footer_customer_saving = QLabel("0.00")
        self._footer_yours = QLabel("0.00")

        # ---- Bottom row: Save and Close (aligned right) ----
        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 2, 0, 0)
        bottom_row.setSpacing(8)
        bottom_row.addStretch(1)

        self._final_save_print_btn = QPushButton("Save & Print")
        self._final_save_print_btn.setStyleSheet(_BTN_SECONDARY)
        self._final_save_print_btn.setFixedWidth(115)
        self._final_save_print_btn.setFixedHeight(30)
        self._final_save_print_btn.setAutoDefault(False)
        self._final_save_print_btn.setToolTip("Save bill first, then print A6 Cash Memo (offline-safe)")
        self._final_save_print_btn.clicked.connect(lambda: self._on_final_save(print_after_save=True))
        bottom_row.addWidget(self._final_save_print_btn)

        self._final_save_btn = QPushButton("Save")
        self._final_save_btn.setStyleSheet(_BTN_SAVE)
        self._final_save_btn.setFixedWidth(100)
        self._final_save_btn.setFixedHeight(30)
        self._final_save_btn.setDefault(True)
        self._final_save_btn.setToolTip("Commit this bill: save the sale, deduct stock and post accounting (Alt+S)")
        self._final_save_btn.clicked.connect(self._on_final_save)
        bottom_row.addWidget(self._final_save_btn)

        from PySide6.QtGui import QShortcut, QKeySequence
        QShortcut(QKeySequence("Alt+S"), self).activated.connect(self._on_final_save)

        close_btn = QPushButton("Close")
        close_btn.setStyleSheet(_BTN_SECONDARY)
        close_btn.setFixedWidth(100)
        close_btn.setFixedHeight(30)
        close_btn.setAutoDefault(False)
        close_btn.clicked.connect(self.reject)
        bottom_row.addWidget(close_btn)

        main_layout.addLayout(bottom_row)

        # Signals
        self._panel.totals_changed.connect(self._on_totals_changed)
        self._panel.bill_disc_edit.textChanged.connect(self._update_footer_totals)

        return bar

    def _on_cn_amt_edited(self, text: str):
        self._panel._cn_amount = _safe_float(text)
        self._panel._recalc_totals()
        self._update_footer_totals()

    def _on_dr_amt_edited(self, text: str):
        self._panel._dr_amount = _safe_float(text)
        self._panel._recalc_totals()
        self._update_footer_totals()

    def _open_credit_note_dialog(self):
        from screens.credit_note import PendingCreditNotesDialog
        cid = self._panel.customer_combo.currentData()
        cname = self._panel.customer_combo.currentText()
        if not cname or is_walkin_name(cname):
            pat = self._panel.patient_name_edit.text().strip()
            cname = pat if pat else "WALKIN"

        bill_total = _safe_float(self._panel.total_amount_label.text())
        dlg = PendingCreditNotesDialog(
            self,
            customer_id=cid,
            customer_name=cname,
            max_adjustment_needed=bill_total,
            already_applied_settlements=getattr(self._panel, "_applied_cn_settlements", []),
        )
        if (dlg.exec() if hasattr(dlg, "exec") else dlg.exec_()) == QDialog.Accepted:
            settlements = dlg.get_settlements()
            applied_total = dlg.get_total_credit_applied()
            self._panel._applied_cn_settlements = settlements
            self._panel._cn_amount = applied_total
            if hasattr(self, "_cn_amt_edit"):
                self._cn_amt_edit.blockSignals(True)
                self._cn_amt_edit.setText(f"{applied_total:.2f}" if applied_total > 0 else "")
                self._cn_amt_edit.blockSignals(False)
            self._panel._recalc_totals()
            self._update_footer_totals()

    def _update_footer_totals(self):
        """Update footer total labels when bill discount or amounts change."""
        if hasattr(self, '_footer_bill_discount'):
            self._footer_bill_discount.setText(f"{_safe_float(self._panel.bill_disc_edit.text()):.2f}")
        if hasattr(self, '_footer_total_amount'):
            self._footer_total_amount.setText(self._panel.total_amount_label.text())
        if hasattr(self, '_footer_round_off'):
            self._footer_round_off.setText(self._panel.round_off_label.text())
        if hasattr(self, '_footer_net_amount'):
            self._footer_net_amount.setText(self._panel.net_amt_label.text())
        if hasattr(self, '_total_items_label'):
            self._total_items_label.setText(str(len(self._panel._item_rows)))
        if hasattr(self, '_cn_amt_edit') and not self._cn_amt_edit.hasFocus():
            cn_amt = getattr(self._panel, "_cn_amount", 0.0)
            self._cn_amt_edit.blockSignals(True)
            self._cn_amt_edit.setText(f"{cn_amt:.2f}" if cn_amt > 0 else "")
            self._cn_amt_edit.blockSignals(False)
        if hasattr(self, '_dr_amt_edit') and not self._dr_amt_edit.hasFocus():
            dr_amt = getattr(self._panel, "_dr_amount", 0.0)
            self._dr_amt_edit.blockSignals(True)
            self._dr_amt_edit.setText(f"{dr_amt:.2f}" if dr_amt > 0 else "")
            self._dr_amt_edit.blockSignals(False)

    def _on_totals_changed(self, bill_no: str, amount: str, bill_total: str):
        if hasattr(self, '_header_voucher_label'):
            self._header_voucher_label.setText(bill_no or "")
        self._update_footer_totals()

    # Sales Bill window: spacious yet screen-aware.  Approximately 85-90%
    # of the available width and 80-85% of the available height, so several
    # Bill Items rows are visible at once.  The dialog stays resizable and
    # centred; on smaller displays it clamps to the available geometry
    # instead of forcing controls off-screen.  The table owns the stretch,
    # so extra height goes to item rows while Save/Close stay visible.
    MIN_WIDTH, MAX_WIDTH = 1080, 16777215
    MIN_HEIGHT, MAX_HEIGHT = 600, 16777215

    @classmethod
    def target_size(cls, available_w: int, available_h: int) -> tuple[int, int]:
        """Popup size for a screen of ``available_w`` x ``available_h``.

        Approximately 87% of the width and 82% of the height. Ensures
        at least MIN_WIDTH / MIN_HEIGHT so entry row controls never overlap.
        """
        try:
            aw = max(1, int(available_w or 0))
            ah = max(1, int(available_h or 0))
        except Exception:
            aw, ah = 1366, 768
        width = int(round(aw * 0.87))
        height = int(round(ah * 0.82))
        width = max(cls.MIN_WIDTH, min(width, max(aw, cls.MIN_WIDTH)))
        height = max(cls.MIN_HEIGHT, min(height, max(ah, cls.MIN_HEIGHT)))
        return width, height

    def _resize_compact(self):
        """Open large, resizable and centred on the available screen."""
        try:
            screen = self.screen() if self.screen() else None
            available = (screen.availableSize() if screen is not None
                         else QSize(1366, 768))
        except Exception:
            available = QSize(1366, 768)
        # Offscreen/headless screens report a tiny available size while the
        # parent Counter Sale page is 1366x768. Size from the larger of the
        # two so the entry row keeps its readable widths in tests; on a real
        # small display the parent is itself small, so this still fits.
        try:
            host = self.parentWidget()
            anchor = host.window() if host is not None else None
            if anchor is not None:
                pw = anchor.width() or 0
                ph = anchor.height() or 0
                if pw > available.width() or ph > available.height():
                    available = QSize(max(available.width(), pw),
                                      max(available.height(), ph))
        except Exception:
            pass
        if available.width() < self.MIN_WIDTH or available.height() < self.MIN_HEIGHT:
            available = QSize(max(available.width(), self.MIN_WIDTH),
                              max(available.height(), self.MIN_HEIGHT))
        width, height = self.target_size(available.width(), available.height())
        try:
            self.setMinimumSize(self.MIN_WIDTH, self.MIN_HEIGHT)
        except Exception:
            pass
        # Resizable: no fixed size and no tight maximum. Clamp the maximum
        # to the available screen so the window can never open off-screen.
        try:
            self.setMaximumSize(max(available.width(), self.MIN_WIDTH),
                                max(available.height(), self.MIN_HEIGHT))
        except Exception:
            pass
        try:
            self.resize(width, height)
        except Exception:
            pass
        self._center_over_host()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        """Re-fit the single-line entry row after a manual resize."""
        try:
            super().resizeEvent(event)
        except Exception:
            pass
        try:
            if hasattr(self, "_panel") and hasattr(self._panel, "apply_popup_entry_widths"):
                self._panel.apply_popup_entry_widths(self.width() - _POPUP_BODY_CHROME)
        except Exception:
            pass

    def _center_over_host(self):
        """Centre the popup on the Counter Sale screen behind it.

        Qt centres a dialog on its immediate parent, which here is the sale
        panel, so the position is set explicitly against the whole page to
        keep the window visually centred over Counter Sale.
        """
        host = self.parentWidget()
        anchor = host.window() if host is not None else None
        if anchor is None:
            return
        area = anchor.geometry()
        self.move(
            area.x() + max(0, (area.width() - self.width()) // 2),
            area.y() + max(0, (area.height() - self.height()) // 2),
        )

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _on_final_save(self, *, print_after_save: bool = False):
        """The only place the sale is actually written.

        ``was_saved`` is checked before and after so a second click (or a
        double-click) on Save can never produce a second invoice, stock
        deduction or posting set. When ``print_after_save=True``, the bill is
        committed FIRST and printing runs after — any print failure leaves the
        saved bill intact and offers one-click Reprint marked ``DUPLICATE``.
        """
        if self._panel.was_saved:
            return
        self._final_save_btn.setEnabled(False)
        if hasattr(self, "_final_save_print_btn"):
            self._final_save_print_btn.setEnabled(False)
        # Runs the same full validation as the Counter Sale Save Sale step,
        # then commits.  Re-enables Save if validation or the write failed.
        self._panel._on_save()
        if not self._panel.was_saved:
            self._final_save_btn.setEnabled(True)
            if hasattr(self, "_final_save_print_btn"):
                self._final_save_print_btn.setEnabled(True)
            return
        inv_id = self._panel.last_saved_invoice_id
        if hasattr(self._source_panel, "_last_saved_invoice_id"):
            self._source_panel._last_saved_invoice_id = inv_id
        # Committed: the page has already refreshed history via the `saved`
        # signal, so close the popup.
        self.accept()
        if print_after_save and inv_id:
            parent_host = self._source_panel.window() or self.parentWidget()
            print_saved_bill_safely(inv_id, parent=parent_host, is_duplicate=None)
        if hasattr(self._source_panel, "focus_patient_name"):
            QTimer.singleShot(0, self._source_panel.focus_patient_name)

    def refresh_theme(self) -> None:
        """Re-apply live Day/Night colours to the open Sales Bill popup."""
        try:
            p = palette()
        except Exception:
            return
        try:
            self.setStyleSheet(
                f"QDialog#SalesBillDialog {{ background-color: {p['surface']}; }}"
            )
            if hasattr(self, "_payment_split_group"):
                self._payment_split_group.setStyleSheet(
                    f"QGroupBox {{ font-size: 11px; font-weight: bold; color: {p['text']}; "
                    f"border: 1px solid {p['border']}; border-radius: 4px; margin-top: 4px; padding-top: 4px; }}"
                    f"QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; color: {p['accent']}; }}"
                )
        except Exception:
            pass
        try:
            if hasattr(self, "_panel") and hasattr(self._panel, "refresh_theme"):
                self._panel.refresh_theme()
                self._panel._update_payment_split_banner()
        except Exception:
            pass
        try:
            refresh_cs_tree(self)
        except Exception:
            pass
        try:
            self.update()
        except Exception:
            pass


# ======================================================================
# Counter Sale PAGE (History | inline active sale area | bill panel)
# ======================================================================

# ----------------------------------------------------------------------
# Bill-history view modes (read-only views of existing sales)
# ----------------------------------------------------------------------
# "item" -> one row per sale item, the bill number repeated on each item
#           row (the pre-existing grid, unchanged).
# "bill" -> exactly one row per bill using bill-level fields only.
# The first column is always Bill No in both modes and always carries the
# invoice id in Qt.UserRole, so Edit / Delete / Print behave identically.
HISTORY_MODE_ITEM = "item"
HISTORY_MODE_BILL = "bill"

# How the history grid is being narrowed.  All three are display-only.
HISTORY_FILTER_ALL = "all"       # every bill, no date narrowing
HISTORY_FILTER_DATE = "date"     # the single Date control's exact day
HISTORY_FILTER_FY = "fy"         # the chosen financial year's start..end

_HISTORY_COLUMNS = {
    HISTORY_MODE_ITEM: [
        "Bill No", "Type", "Item Name", "MRP", "Qty", "Amount",
        "Patient", "Pack Size", "Batch No", "Expiry", "Time",
        "Disc Amt", "Bill Amount",
    ],
    HISTORY_MODE_BILL: [
        "Bill No", "Type", "Patient", "Date", "Time", "Items",
        "Total Amount", "Disc Amt", "Paid Amount", "Net Amount",
    ],
}

_HISTORY_COLUMN_WIDTHS = {
    HISTORY_MODE_ITEM: (85, 55, 140, 96, 45, 80, 145, 70, 150, 110, 82, 75, 100),
    HISTORY_MODE_BILL: (85, 60, 270, 115, 95, 65, 112, 80, 105, 140),
}

# Stretch map (kept for backwards-compat imports; _apply_history_columns
# uses controlled stretch below, not this map directly).
_HISTORY_STRETCH_COLUMN = {
    HISTORY_MODE_ITEM: 2,
    HISTORY_MODE_BILL: 2,
}

# Item Wise / Bill Wise radios are styled at construction (and refreshed on
# every Day/Night switch) rather than from a baked module constant: the
# indicator style carries a generated check/dot glyph, which can only be
# produced once a QGuiApplication exists.
_HISTORY_FILTER_BAR_HEIGHT = 34
_HISTORY_VISIBLE_ROWS = 10
_HISTORY_HEADER_HEIGHT = 40


class _OpenBillCard(QPushButton):
    """Two-line open-bill selector with readable identity and amount.

    A plain ``QPushButton`` reports a multi-line ``sizeHint`` that is too
    short for its own text, so a layout shrinks the card to that hint
    and the last line clips or paints over the next card.  Pinning the
    hints to the measured two-line height (14-15 px type) keeps every
    line inside its own card even if an explicit fixed height is later
    cleared by style changes.
    """

    CARD_HEIGHT = 72

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 3, 6, 3)
        layout.setSpacing(1)
        self.identity_label = QLabel(self)
        self.amount_label = QLabel(self)
        for label in (self.identity_label, self.amount_label):
            label.setAlignment(Qt.AlignCenter)
            label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            layout.addWidget(label)

    def set_bill_text(self, text: str, color: str) -> None:
        identity, _, amount = text.partition("\n")
        self.identity_label.setText(identity)
        self.amount_label.setText(amount)
        self.identity_label.setStyleSheet(
            f"color: {color}; background: transparent;"
        )
        self.amount_label.setStyleSheet(
            f"color: {color}; background: transparent; font-weight: bold;"
        )

    def display_text(self) -> str:
        return f"{self.identity_label.text()}\n{self.amount_label.text()}"

    def sizeHint(self):  # noqa: N802 (Qt override)
        hint = super().sizeHint()
        return QSize(max(hint.width(), 180), self.CARD_HEIGHT)

    def minimumSizeHint(self):  # noqa: N802 (Qt override)
        hint = super().minimumSizeHint()
        return QSize(max(hint.width(), 180), self.CARD_HEIGHT)

    def pin_height(self) -> None:
        """Lock this card to the readable compact height.

        ``setText``/stylesheet/font updates reset the explicit minimum
        height back to the style hint (~34 px), letting the scroll layout
        compress the card and clip its last lines.  Clearing the explicit
        minimum (max stays pinned) hands sizing back to the pinned size
        hints above, which the layout cannot compress.
        """
        try:
            self.setMaximumHeight(self.CARD_HEIGHT)
        except Exception:
            pass
        try:
            self.setMinimumSize(QSize(0, 0))
        except Exception:
            pass
        try:
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        except Exception:
            pass

    def changeEvent(self, event) -> None:  # noqa: N802 (Qt override)
        """Re-pin after deferred font/style changes.

        Making the active card bold posts an async FontChange whose style
        re-polish resets the explicit minimum height again (the inactive
        cards keep their pin because their font never changes).  Re-pinning
        here keeps every card at full height in both modes.
        """
        try:
            super().changeEvent(event)
        except Exception:
            pass
        try:
            if event is not None and event.type() in (
                QEvent.FontChange,
                QEvent.StyleChange,
            ):
                self.pin_height()
        except Exception:
            pass


class CounterSalePage(QWidget):

    def focus_patient_name(self):
        """Put keyboard focus on Patient Name of active sale panel."""
        if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "focus_patient_name"):
            self._sale_panel.focus_patient_name()

    """Counter Sale screen.

    Fixed three-region desktop layout (Phase 6E — Counter Sale Layout Fix):

        Region A  page header + controlled-height Bill History table
        Region B  active sale entry, directly below the history table
        Region C  current bill table (takes the remaining space)
        Right     fixed "Bill" panel with actions and live bill totals

    The sale area is embedded inline (via ``_SalePanel``), so adding items
    or history rows never moves or vertically centers the entry region.

    The history region is read-only: a date filter and the Item Wise /
    Bill Wise mode selector only change which existing rows are displayed.
    They never touch the active draft sale or any business record.
    """

    HISTORY_PAGE_SIZE = 200

    # Second entry point to the dedicated Sales History screen.  Emitted by
    # the "Sales History" toolbar button next to Refresh; the main window
    # routes it through the exact same "Sales > Sales History" action the
    # top menu uses, so both entries open the same page/view.
    sales_history_requested = Signal()
    pur_invoice_requested = Signal()
    challan_requested = Signal()
    debit_note_requested = Signal()
    credit_note_requested = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        _keep_alive(self)
        self.setStyleSheet(f"background-color: {_DARK_BG};")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Region A (top): page header strip
        self._header_strip = self._build_header_strip()
        root.addWidget(self._header_strip)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        history_region = QWidget()
        history_layout = QVBoxLayout(history_region)
        history_layout.setContentsMargins(0, 0, 0, 0)
        history_layout.setSpacing(4)
        self._history_mode = HISTORY_MODE_ITEM
        self._history_filter = HISTORY_FILTER_DATE
        self._history_financial_year: dict | None = None
        self._history_filter_bar = self._build_history_filter_bar()
        history_layout.addWidget(self._history_filter_bar)

        self._hist_table = self._build_history_table()
        self._history_offset = 0
        self._history_has_more = True
        self._history_loading = False
        self._hist_table.verticalScrollBar().valueChanged.connect(
            self._on_history_scroll
        )
        history_layout.addWidget(self._hist_table, 1)

        # Regions B + C: inline active sale area.  Only the bill table
        # inside the panel expands, so the entry region stays pinned.
        self._sale_panel = _SalePanel()
        self._sale_panel.bill_no_edit.textChanged.connect(
            self._set_current_bill_label
        )
        self._set_current_bill_label(self._sale_panel.bill_no_edit.text())
        # Open bills are in-memory workspaces only.  Their snapshots never
        # create invoices, reserve rows in the database, or alter stock.
        self._open_bills: dict[int, dict] = {}
        self._last_saved_bill_state: dict | None = None
        self._active_open_bill_id = 1
        self._next_open_bill_id = 2
        self._sale_panel.set_other_draft_reservation_provider(
            self._reserved_by_other_open_bills
        )
        self._sale_panel.saved.connect(self._on_sale_saved)
        self._sale_panel.cancelled.connect(self._on_sale_cancelled)
        self._history_splitter = QSplitter(Qt.Vertical)
        self._history_splitter.setHandleWidth(6)
        self._history_splitter.setChildrenCollapsible(False)
        self._history_splitter.addWidget(history_region)
        self._history_splitter.addWidget(self._sale_panel)
        self._history_splitter.setStretchFactor(0, 0)
        self._history_splitter.setStretchFactor(1, 1)
        self._history_region = history_region
        self._history_splitter_initialized = False

        body.addWidget(self._history_splitter, 1)
        self._bill_panel = self._build_bill_panel()
        body.addWidget(self._bill_panel)

        # The first workspace is an unassigned draft: it shows its stable
        # draft label, never a proposed permanent number.
        self._assign_new_provisional_bill_no()
        self._open_bills[self._active_open_bill_id] = self._sale_panel.draft_state()
        self._refresh_open_bill_cards()

        root.addLayout(body, 1)

        self._status_bar = self._build_bottom_status_bar()
        root.addWidget(self._status_bar)

        self._editing_invoice_id: int | None = None
        self._refresh_history()
        self._refresh_status_bar()
        self._bind_shop_profile_listener()
        from PySide6.QtGui import QShortcut, QKeySequence
        QShortcut(QKeySequence("Alt+S"), self).activated.connect(self._on_alt_s_pressed)
        QShortcut(QKeySequence("Ctrl+B"), self).activated.connect(self._on_ctrl_b_pressed)
        QShortcut(QKeySequence("Ctrl+H"), self).activated.connect(self._open_challan)
        QShortcut(QKeySequence("Ctrl+I"), self).activated.connect(self._open_pur_invoice)
        QShortcut(QKeySequence("Ctrl+A"), self).activated.connect(self._on_ctrl_a_pressed)
        QShortcut(QKeySequence("Ctrl+O"), self).activated.connect(self._open_debit_note)
        fy_view.subscribe_active_fy(self, self.refresh_active_financial_year)
        self.refresh_permissions()

    def refresh_active_financial_year(self, fy: dict | None = None) -> None:
        """Update provisional bill number and active-FY history when FY switches."""
        if getattr(self, "_editing_invoice_id", None) is None:
            self._sync_provisional_bill_numbers()
        if getattr(self, "_history_financial_year", None) is None:
            self._refresh_history()
        self._refresh_status_bar()

    def _on_ctrl_a_pressed(self) -> None:
        if not self._require_shortcut_perm(auth.PERM_STOCK_ADJUSTMENT):
            return
        if hasattr(self, "_sale_panel"):
            self._sale_panel.open_stock_adjustment()

    def _on_alt_s_pressed(self) -> None:
        if hasattr(self, "_sale_panel"):
            self._sale_panel._on_save()

    def _on_ctrl_b_pressed(self) -> None:
        if hasattr(self, "_sale_panel"):
            if self._sale_panel._item_rows:
                self._sale_panel._on_save()
            else:
                self.focus_entry()

    def focus_entry(self) -> None:
        if hasattr(self, "_sale_panel"):
            if not getattr(self._sale_panel, "_item_rows", None):
                self._sale_panel.focus_patient_name()
                QTimer.singleShot(0, self._sale_panel.focus_patient_name)
            else:
                self._sale_panel.focus_item_name()

    def _require_shortcut_perm(self, permission: str) -> bool:
        if auth.session.user is None or auth.session.has_permission(permission):
            return True
        QMessageBox.warning(self, "Permission denied", f"Permission required: {permission}")
        return False

    def _open_pur_invoice(self) -> None:
        """Open the New Purchase Invoice dialog directly as a popup."""
        if not self._require_shortcut_perm(auth.PERM_PURCHASE):
            return
        from screens.purchase_invoice import _InvoiceDialog
        self.pur_invoice_requested.emit()
        dlg = _InvoiceDialog(self)
        self._purchase_invoice_dialog = dlg
        dlg.exec()
        if getattr(dlg, "was_saved", False):
            if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "_entry_bar"):
                cur_item_id = self._sale_panel._entry_bar.selected_item_id()
                if cur_item_id:
                    self._sale_panel._entry_bar.reload_item_batches()
                self._sale_panel._refresh_draft_availability()

    def _open_challan(self) -> None:
        if not self._require_shortcut_perm(auth.PERM_REPORTS):
            return
        self.challan_requested.emit()
        win = self.window()
        if win is not None and hasattr(win, "_on_menu_action"):
            if getattr(win, "_stack", None) and getattr(win._stack, "currentWidget", None):
                if win._stack.currentWidget() != self:
                    return
            win._on_menu_action("Reports", "Supplierwise Itemwise Purchase (Challan)")

    def _open_debit_note(self) -> None:
        if not self._require_shortcut_perm(auth.PERM_DEBIT_NOTE):
            return
        self.debit_note_requested.emit()
        win = self.window()
        if win is not None and hasattr(win, "_on_menu_action"):
            if getattr(win, "_stack", None) and getattr(win._stack, "currentWidget", None):
                if win._stack.currentWidget() != self:
                    return
            win._on_menu_action("Purchase", "Debit Note (Return to Supplier)")

    def _open_credit_note(self) -> None:
        if not self._require_shortcut_perm(auth.PERM_CREDIT_NOTE):
            return
        self.credit_note_requested.emit()
        win = self.window()
        if win is not None and hasattr(win, "_on_menu_action"):
            if getattr(win, "_stack", None) and getattr(win._stack, "currentWidget", None):
                if win._stack.currentWidget() != self:
                    return
            win._on_menu_action("Purchase", "Credit Note (Return from Customer)")

    def _on_ctrl_c_pressed(self) -> None:
        from PySide6.QtWidgets import QApplication, QLineEdit, QTextEdit, QPlainTextEdit, QTableWidget
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit)):
            if fw.hasSelectedText():
                fw.copy()
                return
        elif isinstance(fw, QTableWidget):
            return
        self._open_credit_note()

    # ------------------------------------------------------------------
    # Layout construction
    # ------------------------------------------------------------------

    def _build_header_strip(self) -> QWidget:
        """Region A header: page title + New Sale (history actions live in
        the right-side bill panel)."""
        header = QWidget()
        header.setFixedHeight(34)
        header.setStyleSheet(
            f"background-color: {_SURFACE}; border-bottom: 1px solid {_BORDER};"
        )
        hl = QHBoxLayout(header)
        hl.setContentsMargins(10, 0, 10, 0)
        hl.setSpacing(8)

        title = QLabel("Sales / Counter Sale")
        title.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_PAGE_TITLE}px;"
            f"font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        hl.addWidget(title)

        subtitle = QLabel("Bill History")
        subtitle.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_SECTION_HEADER}px;"
            f"font-weight: bold;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        hl.addWidget(subtitle)
        hl.addStretch()

        self._current_bill_no_label = QLabel("Bill: --")
        self._current_bill_no_label.setMinimumWidth(0)
        self._current_bill_no_label.setMaximumWidth(0)
        self._current_bill_no_label.setVisible(False)
        self._current_bill_no_label.setStyleSheet(
            f"color: {_TEXT}; font-size: {TYPE_FORM_LABEL}px;"
            f"font-weight: bold; background: transparent;"
            f"font-family: {FONT_FAMILY};"
        )
        hl.addWidget(self._current_bill_no_label)

        # Quick action buttons in top-right area (matching Pharma-WINNER reference)
        p_now = palette()
        self._btn_supplier_balance = QPushButton("Supplier Balance")
        self._btn_customer_balance = QPushButton("Customer Balance")
        self._btn_demand_order = QPushButton("Demand Order")
        self._btn_drug_substitute = QPushButton("Drug Substitute")
        self._btn_stock_adjustment = QPushButton("Stock Adjustment")

        for btn in (
            self._btn_supplier_balance,
            self._btn_customer_balance,
            self._btn_demand_order,
            self._btn_drug_substitute,
            self._btn_stock_adjustment,
        ):
            btn.setFixedHeight(28)
            btn.setStyleSheet(_fresh_btn_style(p_now["text_dim"], p_now))
            btn.setCursor(Qt.PointingHandCursor)
            hl.addWidget(btn)

        self._btn_supplier_balance.setToolTip("View supplier balances and sundry creditors")
        self._btn_customer_balance.setToolTip("View customer balances and sundry debtors")
        self._btn_demand_order.setToolTip("View items requiring reorder with supplier contacts")
        self._btn_drug_substitute.setToolTip("Find alternative products matching drug / ingredient")
        self._btn_stock_adjustment.setToolTip("Stock Adjustment (Ctrl+A)")

        self._btn_supplier_balance.clicked.connect(self._open_supplier_balance)
        self._btn_customer_balance.clicked.connect(self._open_customer_balance)
        self._btn_demand_order.clicked.connect(self._open_demand_order)
        self._btn_drug_substitute.clicked.connect(self._open_drug_substitute)
        self._btn_stock_adjustment.clicked.connect(self._open_stock_adjustment)

        self._new_btn = QPushButton("New Sale")
        self._new_btn.setFixedWidth(110)
        self._new_btn.setStyleSheet(_BTN_SAVE)
        self._new_btn.setToolTip(
            "Start a new sale in the active sale area below"
        )
        self._new_btn.clicked.connect(self._on_new)
        hl.addWidget(self._new_btn)

        return header

    def _set_current_bill_label(self, bill_no: str = "") -> None:
        label = getattr(self, "_current_bill_no_label", None)
        if label is None:
            return
        try:
            panel = getattr(self, "_sale_panel", None)
            has_invoice = getattr(panel, "_invoice", None) is not None
            is_saved = bool(getattr(panel, "_saved", False))
        except Exception:
            has_invoice, is_saved = False, False
        if has_invoice or is_saved:
            try:
                short = _display_bill_no(bill_no) if (bill_no or "").strip() else ""
            except Exception:
                short = (bill_no or "").strip()
            full = (bill_no or "").strip() if short else ""
            label.setText(f"Bill: {short}")
            label.setToolTip(full)
        else:
            try:
                short = _display_bill_no(bill_no) if (bill_no or "").strip() else ""
            except Exception:
                short = (bill_no or "").strip()
            full = f"{(bill_no or short).strip()} (preview, assigned on Save)" if (bill_no or "").strip() else "Unsaved draft"
            label.setText(f"Next Bill: {short} (Unsaved)")
            label.setToolTip(full)

    # ------------------------------------------------------------------
    # Bill-history filter bar (single Date + Item Wise / Bill Wise)
    # ------------------------------------------------------------------

    def _build_history_filter_bar(self) -> QWidget:
        """Read-only controls for the history grid.

        One compact Date selector (calendar popup opens directly below it)
        plus the two existing view modes.  Nothing here writes to the
        database; every handler just re-reads existing sales.
        """
        bar = QWidget()
        bar.setObjectName("HistoryFilterBar")
        bar.setFixedHeight(_HISTORY_FILTER_BAR_HEIGHT)
        bar.setStyleSheet(
            f"#HistoryFilterBar {{ background-color: {_SURFACE};"
            f"  border-bottom: 1px solid {_BORDER}; }}"
        )
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(6)

        self._hist_date = _make_compact_date()
        self._hist_date.setCalendarPopup(True)
        self._hist_date.setFixedWidth(118)
        # A bare QDateEdit starts on 01/01/2000, which is what the history
        # filter used to show.  It opens on today's live system date instead.
        # Set here, before dateChanged is connected below, so this stays a
        # display default: it never selects the date filter and never
        # overrides a date the user picks afterwards.
        self._hist_date.setDate(QDate.currentDate())
        self._hist_date.setToolTip(
            "Show Counter Sale history for this date only"
        )

        self._hist_item_mode = QRadioButton("Item Wise")
        self._hist_bill_mode = QRadioButton("Bill Wise")
        _radio_style = _fresh_radio_style()
        self._hist_item_mode.setStyleSheet(_radio_style)
        self._hist_bill_mode.setStyleSheet(_radio_style)
        self._hist_item_mode.setChecked(True)          # default mode
        self._hist_item_mode.setToolTip(
            "One row per sale item, with the bill number repeated"
        )
        self._hist_bill_mode.setToolTip(
            "One row per bill using bill-level totals only"
        )

        self._hist_today_btn = QPushButton("Today")
        self._hist_today_btn.setStyleSheet(_BTN_SECONDARY)
        self._hist_today_btn.setFixedHeight(_METADATA_CONTROL_HEIGHT)
        self._hist_today_btn.setMinimumWidth(max(70, self._hist_today_btn.sizeHint().width() + 16))
        self._hist_today_btn.setToolTip("Show today's sales")

        self._hist_all_btn = QPushButton("All Dates")
        self._hist_all_btn.setVisible(False)
        self._hist_all_btn.setFixedWidth(1)
        self._hist_all_btn.setStyleSheet(_BTN_SECONDARY)
        self._hist_all_btn.setToolTip("Show every bill regardless of date")
        self._hist_all_btn.clicked.connect(self._on_show_all_history)

        self._hist_refresh_btn = QPushButton("Refresh")
        self._hist_refresh_btn.setFixedWidth(84)
        self._hist_refresh_btn.setFixedHeight(_METADATA_CONTROL_HEIGHT)
        self._hist_refresh_btn.setStyleSheet(_BTN_SECONDARY)
        self._hist_refresh_btn.setToolTip("Reload the selected day's results")

        # Second entry point to the dedicated Sales History screen, placed
        # beside Refresh.  Navigation only: it reads and writes nothing
        # here — the target screen owns all history loading/filters.
        self._hist_sales_history_btn = QPushButton("Patient Bill History")
        self._hist_sales_history_btn.setStyleSheet(_BTN_SECONDARY)
        self._hist_sales_history_btn.setFixedHeight(_METADATA_CONTROL_HEIGHT)
        self._hist_sales_history_btn.setMinimumWidth(
            max(130, self._hist_sales_history_btn.sizeHint().width() + 16)
        )
        self._hist_sales_history_btn.setToolTip(
            "Open Patient Bill History"
        )

        self._hist_new_purchase_btn = QPushButton("New Purchase")
        self._hist_new_purchase_btn.setStyleSheet(_BTN_SECONDARY)
        self._hist_new_purchase_btn.setFixedHeight(_METADATA_CONTROL_HEIGHT)
        self._hist_new_purchase_btn.setMinimumWidth(
            max(110, self._hist_new_purchase_btn.sizeHint().width() + 16)
        )
        self._hist_new_purchase_btn.setToolTip(
            "Open New Purchase (Ctrl+I)"
        )

        layout.addWidget(self._flbl("Daily Sales:"))
        layout.addWidget(self._flbl("Date"))
        layout.addWidget(self._hist_date)
        layout.addSpacing(4)
        layout.addWidget(self._hist_today_btn)
        layout.addSpacing(4)
        layout.addWidget(self._hist_refresh_btn)
        layout.addSpacing(4)
        layout.addWidget(self._hist_sales_history_btn)
        layout.addSpacing(4)
        layout.addWidget(self._hist_new_purchase_btn)
        layout.addStretch()
        layout.addWidget(self._flbl("View"))
        layout.addWidget(self._hist_item_mode)
        layout.addWidget(self._hist_bill_mode)

        # A committed date change or a mode switch refreshes the grid
        # immediately.  Neither path touches the active sale area.
        self._hist_date.dateChanged.connect(self._on_history_date_changed)
        self._hist_today_btn.clicked.connect(self._on_show_today_history)
        self._hist_item_mode.toggled.connect(self._on_history_mode_toggled)
        self._hist_bill_mode.toggled.connect(self._on_history_mode_toggled)
        self._hist_refresh_btn.clicked.connect(self._on_hist_refresh_clicked)
        self._hist_sales_history_btn.clicked.connect(
            self._on_open_sales_history
        )
        self._hist_new_purchase_btn.clicked.connect(
            self._open_pur_invoice
        )
        return bar

    def _on_show_today_history(self):
        """Show today's sales."""
        self._hist_date.blockSignals(True)
        self._hist_date.setDate(QDate.currentDate())
        self._hist_date.blockSignals(False)
        self._history_filter = HISTORY_FILTER_DATE
        self._history_financial_year = None
        self._refresh_history()

    def _on_show_all_history(self):
        """Compatibility hook: no visible All Dates control in the toolbar."""
        self._history_filter = HISTORY_FILTER_ALL
        self._history_financial_year = None
        self._refresh_history()

    def _on_open_sales_history(self):
        """Open the dedicated Sales History screen.

        The toolbar button only requests navigation: the main window
        receives ``sales_history_requested`` and runs the same
        "Sales > Sales History" action as the top menu (same page lookup,
        title and status text), so there is a single navigation path.
        """
        self.sales_history_requested.emit()

    def _open_drug_substitute(self) -> None:
        """Open the Drug Substitute dialog to find database alternatives."""
        current_item_id = None
        try:
            if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "_entry_bar"):
                current_item_id = self._sale_panel._entry_bar.item_combo.currentData()
        except Exception:
            pass
        dlg = DrugSubstituteDialog(self, initial_item_id=current_item_id)
        if dlg.exec() == QDialog.Accepted and dlg.selected_item_id:
            self._select_substitute_item(dlg.selected_item_id)

    def _select_substitute_item(self, item_id: int) -> None:
        """Select the substitute item in Counter Sale without disturbing current sale items."""
        try:
            if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "_entry_bar"):
                bar = self._sale_panel._entry_bar
                idx = bar.item_combo.findData(item_id)
                if idx >= 0:
                    bar.item_combo.setCurrentIndex(idx)
                    bar._on_item_changed(idx)
                    bar.qty_edit.setFocus()
        except Exception:
            pass

    def _open_stock_adjustment(self) -> None:
        """Open the Stock Adjustment dialog matching Pharma-WINNER workflow."""
        if not self._require_shortcut_perm(auth.PERM_STOCK_ADJUSTMENT):
            return
        if hasattr(self, "_sale_panel"):
            self._sale_panel.open_stock_adjustment()

    def _open_demand_order(self) -> None:
        """Open the Demand Order dialog showing items at or below reorder level."""
        if auth.session.user is not None and not (
            auth.session.has_permission(auth.PERM_PURCHASE)
            or auth.session.has_permission(auth.PERM_REPORTS)
        ):
            QMessageBox.warning(self, "Permission denied", f"Permission required: {auth.PERM_PURCHASE}")
            return
        dlg = DemandOrderDialog(self)
        dlg.exec()

    def _open_customer_balance(self) -> None:
        """Open the Customer Balance report dialog."""
        if auth.session.user is not None and not (
            auth.session.has_permission(auth.PERM_ACCOUNT_VOUCHERS)
            or auth.session.has_permission(auth.PERM_REPORTS)
        ):
            QMessageBox.warning(self, "Permission denied", f"Permission required: {auth.PERM_ACCOUNT_VOUCHERS}")
            return
        dlg = CustomerBalanceDialog(self)
        dlg.exec()

    def _open_supplier_balance(self) -> None:
        """Open the Supplier Balance report dialog."""
        if auth.session.user is not None and not (
            auth.session.has_permission(auth.PERM_ACCOUNT_VOUCHERS)
            or auth.session.has_permission(auth.PERM_REPORTS)
        ):
            QMessageBox.warning(self, "Permission denied", f"Permission required: {auth.PERM_ACCOUNT_VOUCHERS}")
            return
        dlg = SupplierBalanceDialog(self)
        dlg.exec()

    def refresh_permissions(self) -> None:
        """Sync Delete button, quick-action buttons, and footer shortcuts for the active user."""
        can_del = auth.session.can_delete()
        del_btn = getattr(self, "_bill_delete_btn", None)
        if del_btn is not None:
            del_btn.setEnabled(can_del)
            del_btn.setToolTip("" if can_del else "Requires Delete permission")

        signed_in = auth.session.user is not None
        can_purchase = (not signed_in) or auth.session.has_permission(auth.PERM_PURCHASE)
        can_stock_adj = (not signed_in) or auth.session.has_permission(auth.PERM_STOCK_ADJUSTMENT)
        can_acct = (not signed_in) or auth.session.has_permission(auth.PERM_ACCOUNT_VOUCHERS)
        can_reports = (not signed_in) or auth.session.has_permission(auth.PERM_REPORTS)
        can_dn = (not signed_in) or auth.session.has_permission(auth.PERM_DEBIT_NOTE)
        can_cn = (not signed_in) or auth.session.has_permission(auth.PERM_CREDIT_NOTE)
        can_sp = (not signed_in) or auth.session.has_permission(auth.PERM_SUPPLIER_PAYMENT)
        can_cr = (not signed_in) or auth.session.has_permission(auth.PERM_CUSTOMER_RECEIPT)
        can_cs = (not signed_in) or auth.session.has_permission(auth.PERM_COUNTER_SALE)

        for attr, allowed in (
            ("_btn_stock_adjustment", can_stock_adj),
            ("_btn_supplier_balance", can_acct or can_reports),
            ("_btn_customer_balance", can_acct or can_reports),
            ("_btn_demand_order", can_purchase or can_reports),
            ("_hist_new_purchase_btn", can_purchase),
        ):
            w = getattr(self, attr, None)
            if w is not None:
                w.setVisible(allowed)
                w.setEnabled(allowed)

        if hasattr(self, "_shortcuts_label") and self._shortcuts_label is not None:
            items = [
                ("Pur. Invoice: [Ctrl+I]", can_purchase),
                ("Challan: [Ctrl+H]", can_reports),
                ("Adjust: [Ctrl+A]", can_stock_adj),
                ("DebitNote: [Ctrl+D]", can_dn),
                ("CreditNote: [Ctrl+C]", can_cn),
                ("Supp. Payment: [Ctrl+P]", can_sp),
                ("Cust. Receipt: [Ctrl+R]", can_cr),
                ("Counter Sales: [Ctrl+S]", can_cs),
            ]
            self._shortcuts_label.setText("   •   ".join(text for text, ok in items if ok))

    # ------------------------------------------------------------------
    # History view filtering (date / financial year / all)
    # ------------------------------------------------------------------

    def _history_filter_dates(self) -> tuple[str, str]:
        """Return the (start, end) YYYY-MM-DD bounds for the active day view."""
        if self._history_filter == HISTORY_FILTER_ALL:
            return "", ""
        if self._history_filter == HISTORY_FILTER_FY:
            year = self._history_financial_year or {}
            return year.get("start_date", ""), year.get("end_date", "")
        date = self._hist_date.date()
        if not date.isValid():
            date = QDate.currentDate()
            self._hist_date.blockSignals(True)
            self._hist_date.setDate(date)
            self._hist_date.blockSignals(False)
        day = date.toString("yyyy-MM-dd")
        return day, day

    def _on_history_date_changed(self, _date):
        """A date picked from the calendar is a single-date history filter."""
        if _date is None or not _date.isValid():
            _date = QDate.currentDate()
            self._hist_date.blockSignals(True)
            self._hist_date.setDate(_date)
            self._hist_date.blockSignals(False)
        self._history_filter = HISTORY_FILTER_DATE
        self._history_financial_year = None
        self._refresh_history()

    def set_history_financial_year(self, year: dict | None):
        """View Counter Sale history for a whole financial year.

        Called by the top navigation's FY button.  This is a VIEW filter:
        the active financial year is never changed, no year is created,
        and nothing is written to the database.  The Date control is moved
        to 31 March of that year so the header shows where the view ends.
        """
        if not year or not year.get("start_date") or not year.get("end_date"):
            self._history_filter = HISTORY_FILTER_ALL
            self._history_financial_year = None
            self._refresh_history()
            return
        self._history_financial_year = dict(year)
        self._history_filter = HISTORY_FILTER_FY
        self._set_history_date_text(year["end_date"])
        self._refresh_history()

    def _set_history_date_text(self, iso_date: str):
        """Show an ISO date in the history control without re-filtering."""
        parsed = QDate.fromString(iso_date, "yyyy-MM-dd")
        if not parsed.isValid():
            return
        self._hist_date.blockSignals(True)
        self._hist_date.setDate(parsed)
        self._hist_date.blockSignals(False)

    def _viewed_financial_year(self) -> dict | None:
        """The FY currently chosen for viewing, or None."""
        if self._history_filter != HISTORY_FILTER_FY:
            return None
        return self._history_financial_year

    def _viewing_historical_financial_year(self) -> bool:
        """True when an old/expired FY is being viewed instead of the active one."""
        year = self._viewed_financial_year()
        if not year:
            return False
        active = financial_year.get_active_financial_year()
        return bool(active) and year.get("id") != active.get("id")

    def _confirm_new_sale_under_historical_fy(self) -> bool:
        """Warn before New Sale while an old FY is open.  True = go ahead.

        The history date and the viewed financial year are display state
        only, so the bill that is started still gets the live date and the
        active financial year from the existing sale logic.
        """
        if not self._viewing_historical_financial_year():
            return True
        year = self._viewed_financial_year()
        active = financial_year.get_active_financial_year()
        active_name = active["name"] if active else ""
        message = QMessageBox(self)
        message.setWindowTitle("Historical Financial Year")
        message.setIcon(QMessageBox.Information)
        message.setText(
            "Historical Financial Year selected.\n\n"
            f"You are viewing FY {year['name']}.\n\n"
            "New bills cannot be saved in this expired Financial Year.\n"
            "The new bill will be created using the current date\n"
            f"and current active Financial Year {active_name}."
        )
        continue_btn = message.addButton(
            "Continue", QMessageBox.ButtonRole.AcceptRole
        )
        cancel_btn = message.addButton(
            "Cancel", QMessageBox.ButtonRole.RejectRole
        )
        message.setDefaultButton(cancel_btn)
        message.exec()
        return message.clickedButton() is continue_btn

    def _on_history_mode_toggled(self, _checked: bool):
        if self._hist_bill_mode.isChecked():
            self._set_history_mode(HISTORY_MODE_BILL)
        elif self._hist_item_mode.isChecked():
            self._set_history_mode(HISTORY_MODE_ITEM)

    def _set_history_mode(self, mode: str):
        """Switch the grid between item-wise and bill-wise rows."""
        if mode not in _HISTORY_COLUMNS or mode == self._history_mode:
            return
        self._history_mode = mode
        self._apply_history_columns()
        self._refresh_history()

    def _history_mode_is_bill(self) -> bool:
        return self._history_mode == HISTORY_MODE_BILL

    def _apply_history_columns(self):
        """Re-label the history grid for the active mode."""
        labels = _HISTORY_COLUMNS[self._history_mode]
        table = self._hist_table
        table.setSortingEnabled(False)
        table.clearContents()
        table.setRowCount(0)
        table.setColumnCount(len(labels))
        table.setHorizontalHeaderLabels(labels)
        hv = table.horizontalHeader()
        if self._history_mode == HISTORY_MODE_ITEM:
            # Target ranges; Batch 150 / Expiry 110 stay compact and only
            # Patient widens with the viewport (no blank strip, no Batch
            # re-expansion). Item/Bill Fixed (never re-expand); others
            # Interactive (user-resizable, previous behavior). h-scroll
            # when narrower than the total.
            for col, width in enumerate(_HISTORY_COLUMN_WIDTHS[HISTORY_MODE_ITEM]):
                table.setColumnWidth(col, width)
            hv.setSectionResizeMode(QHeaderView.Interactive)
            for col in (2, 12):
                hv.setSectionResizeMode(col, QHeaderView.Fixed)
            # Patient is the single fill column (long names benefit);
            # Item/Bill stay Fixed moderate, Time/Expiry stay Interactive
            # moderate (never hundreds px), Batch/Amount never re-expand.
            hv.setSectionResizeMode(6, QHeaderView.Stretch)
            hv.setStretchLastSection(False)
        else:
            # Bill mode: Patient base 270 px (250-280 px range) widens with the
            # viewport so longer patient names are easier to read; Net Amount is
            # compact (130-150 px range) and right-aligned; Date (115 px) and
            # Time (95 px) stay fully visible. The table stretches across the
            # window without trailing empty space.
            hv.setSectionResizeMode(QHeaderView.Interactive)
            for col, width in enumerate(_HISTORY_COLUMN_WIDTHS[HISTORY_MODE_BILL]):
                table.setColumnWidth(col, width)
            hv.setSectionResizeMode(2, QHeaderView.Stretch)
            hv.setStretchLastSection(False)
        table.setSortingEnabled(True)

    def _build_history_table(self) -> QTableWidget:
        """Region A table â€” height is controlled by _apply_history_height()."""
        table = QTableWidget()
        table.setColumnCount(13)
        table.setHorizontalHeaderLabels([
            "Bill No", "Type", "Item Name", "MRP", "Qty", "Amount",
            "Patient", "Pack Size", "Batch No", "Expiry", "Time",
            "Disc Amt", "Bill Amount"
        ])
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(28)
        table.setShowGrid(True)
        table.setAlternatingRowColors(False)
        table.setSortingEnabled(True)
        table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        for col, width in enumerate(_HISTORY_COLUMN_WIDTHS[HISTORY_MODE_ITEM]):
            table.setColumnWidth(col, width)

        hv = table.horizontalHeader()
        hv.setStretchLastSection(False)
        hv.setFixedHeight(_HISTORY_HEADER_HEIGHT)
        hv.setSectionResizeMode(QHeaderView.Interactive)
        for col in (2, 12):
            hv.setSectionResizeMode(col, QHeaderView.Fixed)
        # Patient is the only Stretch section; Batch No/Expiry keep their
        # compact widths (see _apply_history_columns).
        hv.setSectionResizeMode(6, QHeaderView.Stretch)
        hv.setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: none; border-bottom: 2px solid {_ACCENT};"
            f"  padding: 4px 6px; font-weight: bold;"
            f"  font-size: {TYPE_TABLE_HEADER}px;"
            f"  font-family: {FONT_FAMILY};"
            f"}}"
        )
        hv.setFont(readable_font(TYPE_TABLE_HEADER, bold=True))
        table.setStyleSheet(
            f"QTableWidget {{"
            f"  background-color: {_DARK_BG}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; gridline-color: {_BORDER};"
            f"  font-size: {TYPE_TABLE_DATA}px; font-family: {FONT_FAMILY};"
            f"  selection-background-color: {_ACCENT};"
            f"  selection-color: white;"
            f"}}"
            f"QTableWidget::item {{ padding: 3px 5px; }}"
        )
        table.setFont(readable_font(TYPE_TABLE_DATA))
        minimum_height = (
            max(hv.minimumHeight(), hv.sizeHint().height())
            + _HISTORY_VISIBLE_ROWS * table.verticalHeader().defaultSectionSize()
            + 2 * table.frameWidth()
            + table.horizontalScrollBar().sizeHint().height()
            + 2
        )
        table.setMinimumHeight(minimum_height)
        table.doubleClicked.connect(lambda _idx: self._on_edit())
        return table

    def _build_bill_panel(self) -> QWidget:
        """Fixed right-side 'Bill' panel: actions + live bill totals."""
        panel = QWidget()
        panel.setObjectName("BillPanel")
        panel.setFixedWidth(196)
        panel.setStyleSheet(
            f"#BillPanel {{ background-color: {_SURFACE};"
            f"  border-left: 1px solid {_BORDER}; }}"
        )
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # Bill actions group
        actions = QGroupBox("Bill")
        self._bill_actions_group = actions
        actions.setStyleSheet(_GROUP_BOX)
        al = QVBoxLayout(actions)
        al.setContentsMargins(10, 18, 10, 10)
        al.setSpacing(6)
        for text, style, handler in (
            ("Edit", _BTN_SECONDARY, self._on_edit),
            ("Delete", _BTN_DANGER, self._on_delete),
            ("Print", _BTN_SECONDARY, self._on_direct_print),
            ("Print / PDF", _BTN_SECONDARY, self._on_print),
        ):
            btn = QPushButton(text)
            btn.setStyleSheet(style)
            btn.setFixedHeight(_ACTION_BUTTON_HEIGHT)
            btn.clicked.connect(handler)
            al.addWidget(btn)
            if text == "Delete":
                self._bill_delete_btn = btn
        paper_label = QLabel(f"Paper: {a6_profile().size_label}")
        paper_label.setStyleSheet(
            f"color: {_TEXT_DIM}; font-size: {TYPE_HINT}px;"
            f"font-family: {FONT_FAMILY};"
            "background: transparent;"
        )
        paper_label.setAlignment(Qt.AlignCenter)
        al.addWidget(paper_label)
        layout.addWidget(actions)

        # + Add Bill button near the top, immediately above Open Bills section
        self._add_bill_btn = QPushButton("+ Add Bill")
        self._add_bill_btn.setStyleSheet(_BTN_SAVE)
        self._add_bill_btn.setFixedHeight(_ACTION_BUTTON_HEIGHT)
        self._add_bill_btn.setToolTip("Keep this draft open and start another independent bill")
        self._add_bill_btn.clicked.connect(self._on_add_bill)
        layout.addWidget(self._add_bill_btn)

        # Open Bills section - expands to use available space
        self._open_bills_group = QGroupBox("Open Bills")
        self._open_bills_group.setStyleSheet(_GROUP_BOX)
        open_bills = self._open_bills_group
        open_layout = QVBoxLayout(open_bills)
        # Tight top margin so the first card sits directly below the
        # heading (the group-box frame already reserves title space).
        open_layout.setContentsMargins(6, 6, 6, 6)
        open_layout.setSpacing(4)

        self._open_bills_scroll = QScrollArea()
        self._open_bills_scroll.setWidgetResizable(True)
        self._open_bills_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # REMOVED: setMaximumHeight(215) - was preventing cards from using available space
        self._open_bills_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # Theme-safe viewport
        try:
            _p_live = palette()
            self._open_bills_scroll.setStyleSheet(
                f"QScrollArea {{ background-color: {_p_live['bg']}; border: none; }}"
                f"QScrollArea > QWidget > QWidget {{ background-color: {_p_live['bg']}; }}"
            )
        except Exception:
            pass
        self._open_bills_host = QWidget()
        try:
            self._open_bills_host.setStyleSheet("background: transparent;")
        except Exception:
            pass
        self._open_bills_layout = QVBoxLayout(self._open_bills_host)
        self._open_bills_layout.setContentsMargins(0, 0, 0, 0)
        self._open_bills_layout.setSpacing(4)
        self._open_bills_scroll.setWidget(self._open_bills_host)
        # Scroll area expands to fill the group box
        open_layout.addWidget(self._open_bills_scroll, 1)

        # Close Bill anchored at the bottom of the Open Bills section,
        # inside the group so it stays visually attached to the bill list
        # with the same group margins and spacing.
        self._close_bill_btn = QPushButton("Close Bill")
        self._close_bill_btn.setStyleSheet(_BTN_SECONDARY)
        self._close_bill_btn.setFixedHeight(_ACTION_BUTTON_HEIGHT)
        self._close_bill_btn.setToolTip("Discard the selected open bill (confirmed when it has items)")
        self._close_bill_btn.clicked.connect(self._cancel_active_open_bill)
        open_layout.addWidget(self._close_bill_btn)

        layout.addWidget(open_bills, 1)  # Open Bills group expands to fill panel

        # Live display only -- no logic attached.  The Open Bills cards and
        # the footer All-Bills summary refresh on every totals change.
        self._sale_panel.totals_changed.connect(lambda *_args: self._refresh_open_bill_cards())
        self._sale_panel.totals_changed.connect(lambda *_args: self._refresh_combined_summary())
        self._sale_panel.totals_changed.connect(lambda *_args: self._refresh_status_bar())
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self._refresh_status_bar()
        return panel

    # ------------------------------------------------------------------
    # Multiple in-memory Counter Sale drafts
    # ------------------------------------------------------------------

    def _store_active_open_bill(self) -> None:
        """Snapshot the active workspace without touching the database."""
        if getattr(self, "_active_open_bill_id", None) is not None:
            self._open_bills[self._active_open_bill_id] = self._sale_panel.draft_state()

    def _next_provisional_bill_no(self) -> str:
        """Next preview from committed records (read-only, never consumed)."""
        try:
            return SalesDAO.generate_next_bill_no()
        except Exception:
            return ""

    def _sync_provisional_bill_numbers(self) -> None:
        """Recalculate previews safely (stable IDs; no consume)."""
        try:
            preview = SalesDAO.generate_next_bill_no()
        except Exception:
            preview = ""
        for did in sorted(self._open_bills.keys()):
            draft = self._open_bills[did]
            if draft.get("invoice") is not None:
                continue
            draft["bill_no"] = preview
            draft["provisional_bill_no"] = True
            if did == self._active_open_bill_id:
                try:
                    self._sale_panel.set_provisional_bill_no(preview)
                except Exception:
                    pass
                try:
                    self._set_current_bill_label(preview)
                except Exception:
                    pass

    def _assign_new_provisional_bill_no(self) -> None:
        """Show next preview on active workspace (read-only, no consume)."""
        try:
            preview = SalesDAO.generate_next_bill_no()
        except Exception:
            preview = ""
        try:
            self._sale_panel.set_provisional_bill_no(preview)
        except Exception:
            pass
        try:
            self._set_current_bill_label(preview)
        except Exception:
            pass

    def _fix_conflicting_provisional_numbers(self) -> None:
        """No-op in Draft mode (no previews to collide)."""
        return

    def _combined_open_bill_totals(self) -> tuple:
        """(bill count, total qty, combined amount, combined net) over open bills.

        The active bill contributes its live panel figures; every other
        bill contributes its stored snapshot, each exactly once.  Paid
        amounts are never part of the combined figures.  UI-only: nothing
        here is written to any invoice or accounting table.
        """
        count = len(self._open_bills)
        qty = 0.0
        amount = 0.0
        net = 0.0
        for did, state in self._open_bills.items():
            try:
                if did == self._active_open_bill_id:
                    panel = self._sale_panel
                    rows = list(getattr(panel, '_item_rows', []) or [])
                    qty += sum(float(getattr(r, 'sale_qty', 0.0) or 0.0) for r in rows)
                    total = sum(float(getattr(r, 'amount', 0.0) or 0.0) for r in rows)
                    try:
                        disc = float(str(panel.bill_disc_edit.text()).strip() or 0.0)
                    except Exception:
                        disc = 0.0
                    amount += total
                    _, bill_net = _compute_bill_round_off(total - disc)
                    net += bill_net
                else:
                    rows = state.get('rows') or []
                    qty += sum(float(r.get('sale_qty', 0.0) or 0.0) for r in rows)
                    total = sum(float(r.get('amount', 0.0) or 0.0) for r in rows)
                    try:
                        disc = float(str(state.get('bill_discount') or '0.00').strip() or 0.0)
                    except Exception:
                        disc = 0.0
                    amount += total
                    _, bill_net = _compute_bill_round_off(total - disc)
                    net += bill_net
            except Exception:
                continue
        return count, qty, amount, net

    def _refresh_combined_summary(self, *_args) -> None:
        """Push the All-Open-Bills summary into the footer (UI-only)."""
        try:
            count, qty, amount, net = self._combined_open_bill_totals()
        except Exception:
            return
        try:
            self._sale_panel.set_combined_totals(count, qty, amount, net)
        except Exception:
            pass
        self._refresh_status_bar()

    def _build_bottom_status_bar(self) -> QWidget:
        """Bottom status bar matching legacy Pharma-WINNER Counter Sale footer."""
        bar = QWidget()
        bar.setObjectName("CounterSaleStatusBar")
        bar.setFixedHeight(26)
        bar.setStyleSheet(
            f"#CounterSaleStatusBar {{ background-color: {_SURFACE};"
            f"  border-top: 1px solid {_BORDER}; }}"
        )
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(8, 2, 8, 2)
        layout.setSpacing(10)

        # Retain references to legacy status labels for backwards compatibility and test stability
        self._status_cnt_label = QLabel("CntNo=1")
        self._status_items_label = QLabel("Total Items: 0")
        self._status_saving_label = QLabel("Customer Saving: 0.00")
        self._status_yours_label = QLabel("Yours: 0.00")
        self._status_bills_total_label = QLabel("Bill(s) Total: 0.00")

        shortcuts_text = (
            "Pur. Invoice: [Ctrl+I]   •   Challan: [Ctrl+H]   •   Adjust: [Ctrl+A]   •   "
            "DebitNote: [Ctrl+D]   •   CreditNote: [Ctrl+C]   •   Supp. Payment: [Ctrl+P]   •   "
            "Cust. Receipt: [Ctrl+R]   •   Counter Sales: [Ctrl+S]"
        )
        self._shortcuts_label = QLabel(shortcuts_text)
        self._shortcuts_label.setObjectName("CounterSaleShortcutsLabel")
        self._shortcuts_label.setMinimumWidth(0)
        self._shortcuts_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._shortcuts_label.setToolTip(shortcuts_text)
        self._shortcuts_label.setStyleSheet(
            f"color: {_TEXT}; font-size: 11px; font-weight: normal;"
            f"background: transparent; font-family: {FONT_FAMILY};"
        )
        layout.addWidget(self._shortcuts_label, 1)

        p = palette()
        is_night = p.get("bg") == "#1a2530" or p.get("bg") != "#ffffff"
        if is_night:
            badge_style = (
                f"color: {p['text']}; font-size: 11px; font-weight: bold;"
                f"background-color: {p['surface']};"
                f"border: 1px solid {p['border']}; border-radius: 2px; padding: 1px 8px;"
                f"font-family: {FONT_FAMILY};"
            )
        else:
            badge_style = (
                "color: #000000; font-size: 11px; font-weight: bold;"
                "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:0.4 #eaf2fb, stop:1 #d4e5f7);"
                "border: 1px solid #9db6cc; border-radius: 2px; padding: 1px 8px;"
                f"font-family: {FONT_FAMILY};"
            )

        self._license_badge = QLabel(self._format_license_badge_text())
        self._license_badge.setObjectName("SoftwareLicenseBadge")
        self._license_badge.setMinimumWidth(0)
        self._license_badge.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self._license_badge.setStyleSheet(badge_style)
        layout.addWidget(self._license_badge)

        return bar

    @staticmethod
    def _format_license_badge_text() -> str:
        try:
            from database.settings_dao import PLACEHOLDER_SHOP_NAME, SettingsDAO
            prof = SettingsDAO.get_display_shop_profile()
            name = str(prof.get("name") or PLACEHOLDER_SHOP_NAME).strip() or PLACEHOLDER_SHOP_NAME
            addr = str(prof.get("address") or "").strip()
        except Exception:
            name = "YOUR MEDICAL NAME"
            addr = ""
        return f"Software Licenced to: {name}, {addr}" if addr else f"Software Licenced to: {name}"

    def _bind_shop_profile_listener(self) -> None:
        import weakref
        from database.settings_dao import SettingsDAO

        self_ref = weakref.ref(self)

        def _on_profile_changed() -> None:
            page = self_ref()
            if page is not None:
                page._refresh_license_badge()
                if hasattr(page, "_sale_panel") and page._sale_panel is not None:
                    page._sale_panel._recalc_totals()
                for dlg_attr in ("_edit_dialog",):
                    dlg = getattr(page, dlg_attr, None)
                    if dlg is not None and hasattr(dlg, "_panel"):
                        dlg._panel._recalc_totals()
                rev_dlg = getattr(getattr(page, "_sale_panel", None), "_review_dialog", None)
                if rev_dlg is not None and hasattr(rev_dlg, "_panel"):
                    rev_dlg._panel._recalc_totals()

        self._shop_profile_cb = _on_profile_changed
        SettingsDAO.register_shop_profile_listener(_on_profile_changed)

        def _cleanup(*_args) -> None:
            SettingsDAO.unregister_shop_profile_listener(_on_profile_changed)

        self.destroyed.connect(_cleanup)

    def _refresh_license_badge(self, *_args) -> None:
        if hasattr(self, "_license_badge") and self._license_badge is not None:
            self._license_badge.setText(self._format_license_badge_text())

    def _refresh_status_bar(self, *_args) -> None:
        if not hasattr(self, "_status_cnt_label"):
            return
        cno = self._sale_panel.bill_no_edit.text().strip()
        self._status_cnt_label.setText(f"CntNo={cno}")
        items_cnt = len(self._sale_panel._item_rows)
        self._status_items_label.setText(f"Total Items: {items_cnt}")
        savings = self._sale_panel.customer_saving_label.text() if hasattr(self._sale_panel, "customer_saving_label") else "0.00"
        self._status_saving_label.setText(f"Customer Saving: {savings}")
        yours_lbl = getattr(self._sale_panel, "yours_label", None)
        yours = yours_lbl.text() if yours_lbl is not None else "0.00"
        self._status_yours_label.setText(f"Yours: {yours}")
        self._status_yours_label.setToolTip(yours_lbl.toolTip() if yours_lbl is not None else "")

        _, _, _, net = self._combined_open_bill_totals()
        self._status_bills_total_label.setText(f"Bill(s) Total: {net:.2f}")

    def _reserved_by_other_open_bills(self, batch_id: int) -> float:
        """Total unsaved reservation for *batch_id* outside the active bill."""
        total = 0.0
        for draft_id, state in self._open_bills.items():
            if draft_id == self._active_open_bill_id:
                continue
            original = state.get("original_batch_qty") or {}
            qty = sum(
                float(row.get("sale_qty", 0.0) or 0.0)
                for row in state.get("rows") or []
                if row.get("stock_batch_id") == batch_id
            )
            total += reserved_quantity(qty, original.get(batch_id, 0.0))
        return total

    def _reserved_by_all_open_bills(self, batch_id: int) -> float:
        """Total unsaved reservation for *batch_id* across all open drafts."""
        total = 0.0
        for draft_id, state in self._open_bills.items():
            original = state.get("original_batch_qty") or {}
            qty = sum(
                float(row.get("sale_qty", 0.0) or 0.0)
                for row in state.get("rows") or []
                if row.get("stock_batch_id") == batch_id
            )
            total += reserved_quantity(qty, original.get(batch_id, 0.0))
        return total

    def _open_bill_net_total(self, state: dict) -> str:
        """Net (Bill Total) for a stored draft snapshot, matching _recalc."""
        try:
            total = sum(float(row.get("amount", 0.0) or 0.0) for row in state.get("rows") or [])
        except Exception:
            total = 0.0
        try:
            discount = float(str(state.get("bill_discount") or "0.00").strip() or 0.0)
        except Exception:
            discount = 0.0
        try:
            _, net = _compute_bill_round_off(total - discount)
        except Exception:
            net = total - discount
        return f"{net:.2f}"

    def _open_bill_card_text(self, draft_id: int | None, state: dict) -> str:
        """Draft shows Draft+amount; saved viewing shows number+amount."""
        invoice = state.get("invoice")
        if invoice is None:
            identity = "Draft"
        else:
            try:
                raw = str(state.get("bill_no") or invoice.get("bill_no") or "").strip()
                identity = raw
            except Exception:
                identity = str(state.get("bill_no") or invoice.get("bill_no") or "").strip()
        if state.get("saved_total") is not None:
            bill_total = state["saved_total"]
        elif draft_id == self._active_open_bill_id:
            bill_total = self._sale_panel.net_amt_label.text()
        else:
            bill_total = self._open_bill_net_total(state)
        try:
            amount = float(str(bill_total).strip() or 0.0)
            amount_line = f"₹{amount:.2f}"
        except Exception:
            amount_line = f"₹{bill_total}"
        return f"{identity}\n{amount_line}"

    def _refresh_open_bill_cards(self) -> None:
        """Rebuild the Open Bills card list, reusing card widgets.

        Cards are updated in place (text, highlight, tooltip) and only
        created or destroyed when the draft set itself changes.  Recreating
        every button on each keystroke left ``deleteLater``-pending cards
        painting over the new ones, which read as clipped/overlapping
        draft labels.  The draft snapshot stays the source of truth.
        """
        if not hasattr(self, "_open_bills_layout"):
            return
        # Detach live cards for reuse, keyed by stable draft id. Saved bills
        # never appear here (they live in Daily Sales history); only unsaved
        # drafts (+ invoice being edited) are listed.
        reusable: dict[int, object] = {}
        reusable_saved = None
        while self._open_bills_layout.count():
            item = self._open_bills_layout.takeAt(0)
            widget = item.widget()
            if widget is None:
                continue
            try:
                did = widget.property("draft_id")
            except Exception:
                did = None
            try:
                is_card = isinstance(widget, _OpenBillCard)
            except Exception:
                is_card = False
            try:
                is_saved_card = bool(widget.property("saved_bill_card"))
            except Exception:
                is_saved_card = False
            if is_saved_card:
                try:
                    widget.deleteLater()
                except Exception:
                    pass
                continue
            if is_card and isinstance(did, int) and did in self._open_bills:
                reusable[did] = widget
            else:
                try:
                    widget.deleteLater()
                except Exception:
                    pass
        # Never show saved bills here; discard any lingering saved state
        # without deleting invoice records (list filtering only).
        try:
            self._last_saved_bill_state = None
        except Exception:
            pass
        p = palette()
        card_specs = []
        card_specs.extend(
            (draft_id, self._open_bills[draft_id], False)
            for draft_id in sorted(self._open_bills)
        )
        for draft_id, state, is_saved_card in card_specs:
            selected = not is_saved_card and draft_id == self._active_open_bill_id
            button = reusable_saved if is_saved_card else reusable.pop(draft_id, None)
            if button is None:
                button = _OpenBillCard()
                button.setObjectName(
                    "RecentSavedBillCard" if is_saved_card else "OpenBillCard"
                )
                button.setCursor(
                    Qt.ArrowCursor if is_saved_card else Qt.PointingHandCursor
                )
                # Three compact lines (CNo / name / total): CARD_HEIGHT keeps
                # every line inside its own card; shorter clipped the last
                # lines so they painted over the next card.
                button.pin_height()
                button.setProperty("saved_bill_card", is_saved_card)
                if not is_saved_card:
                    button.setProperty("draft_id", draft_id)
                    button.clicked.connect(
                        lambda _checked=False, did=draft_id:
                        self._select_open_bill(did)
                    )
            elif is_saved_card:
                reusable_saved = None
            card_text = self._open_bill_card_text(draft_id, state)
            button.set_bill_text(card_text, p["text"])
            button.setStyleSheet(
                "QPushButton { padding: 3px 4px;"
                f" background-color: {p['selected'] if selected else p['surface_alt']};"
                f" color: {p['text']};"
                f" border: {'2px' if selected else '1px'} solid {p['accent'] if selected else p['border']};"
                f" border-radius: 4px; font-size: {TYPE_VALUE}px; font-weight: bold;"
                f" font-family: {FONT_FAMILY}; }}"
                f"QPushButton:hover {{ border: 2px solid {p['accent']}; }}"
            )
            # Bold the active card without rebuilding on every keystroke.
            try:
                font = button.font()
                font.setBold(selected)
                button.setFont(font)
            except Exception:
                pass
            _tip_head = card_text.replace("\n", " -- ")
            button.setToolTip(
                f"Bill {_tip_head} -- click to switch "
                "(items and totals restored exactly)"
            )
                        # Re-pin LAST (see pin_height): the updates above reset the
            # explicit minimum, which would let the scroll layout compress
            # the card and clip its last two lines.
            button.pin_height()
            self._open_bills_layout.addWidget(button)
        for stale in reusable.values():
            try:
                stale.deleteLater()
            except Exception:
                pass
        if reusable_saved is not None:
            reusable_saved.deleteLater()
        # One stretch only: leftovers from a previous build were detached
        # above (the stretch is a spacer, not a widget, so it is gone).
        self._open_bills_layout.addStretch()
        # Guarantee vertical room for every full-height card: the scroll
        # host keeps at least N * CARD_HEIGHT so the layout never has to
        # compress cards into its viewport (compression clipped the last
        # two lines).  Taller viewports simply leave the extra room to the
        # stretch above; shorter ones scroll.
        try:
            n = len(self._open_bills)
            spacing = self._open_bills_layout.spacing()
            self._open_bills_host.setMinimumHeight(
                n * _OpenBillCard.CARD_HEIGHT + max(0, n - 1) * spacing
            )
        except Exception:
            pass
        # Final sweep: re-pin every live card and re-run the layout so no
        # card keeps a style-reset minimum (~34 px) that would compress it
        # to ~49 px and clip its last two lines.
        try:
            for idx in range(self._open_bills_layout.count()):
                w = self._open_bills_layout.itemAt(idx).widget()
                if w is not None and isinstance(w, _OpenBillCard):
                    w.pin_height()
        except Exception:
            pass
        try:
            self._open_bills_layout.invalidate()
            self._open_bills_layout.activate()
        except Exception:
            pass
        self._refresh_status_bar()

    def _select_open_bill(self, draft_id: int) -> None:
        if draft_id not in self._open_bills or draft_id == self._active_open_bill_id:
            return
        self._store_active_open_bill()
        self._active_open_bill_id = draft_id
        self._sale_panel.load_draft_state(self._open_bills[draft_id])
        self._sale_panel.set_other_draft_reservation_provider(self._reserved_by_other_open_bills)
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self.focus_entry()

    def _on_add_bill(self) -> None:
        if not self._confirm_new_sale_under_historical_fy():
            return
        self._store_active_open_bill()
        draft_id = self._next_open_bill_id
        self._next_open_bill_id += 1
        self._active_open_bill_id = draft_id
        self._sale_panel.reset_for_new()
        # Unique in-memory CNo preview: no invoice record is written and the
        # permanent sequence is untouched until Save.
        self._assign_new_provisional_bill_no()
        self._open_bills[draft_id] = self._sale_panel.draft_state()
        self._sync_provisional_bill_numbers()
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self.focus_entry()

    def _remove_active_open_bill(self) -> None:
        self._open_bills.pop(self._active_open_bill_id, None)
        if self._open_bills:
            self._active_open_bill_id = next(iter(self._open_bills))
            self._sale_panel.load_draft_state(self._open_bills[self._active_open_bill_id])
        else:
            self._active_open_bill_id = self._next_open_bill_id
            self._next_open_bill_id += 1
            self._sale_panel.reset_for_new()
            self._assign_new_provisional_bill_no()
            self._open_bills[self._active_open_bill_id] = self._sale_panel.draft_state()
        self._sync_provisional_bill_numbers()
        self._sale_panel.set_other_draft_reservation_provider(self._reserved_by_other_open_bills)
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self.focus_entry()

    def _cancel_active_open_bill(self) -> None:
        state = self._sale_panel.draft_state()
        if state.get("rows"):
            answer = QMessageBox.question(
                self, "Close Bill", "Discard this open bill and its items? Other open bills are unchanged.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        self._remove_active_open_bill()

    def _apply_history_height(self):
        """Set the initial ten-row split once; later resizes preserve it."""
        if not self._history_splitter_initialized:
            history_height = self._history_region.minimumSizeHint().height()
            self._history_splitter.setSizes([history_height, 1])
            self._history_splitter_initialized = True
        self._sale_panel._entry_bar._refit_to_bar()

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_history_height()
        if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "_entry_bar"):
            self._sale_panel._entry_bar.reload_items_if_needed(keep_selection=True)

    def _on_hist_refresh_clicked(self):
        self._refresh_history()
        if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "_entry_bar"):
            self._sale_panel._entry_bar.load_items(keep_selection=True)

    def _flbl(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(_HEADER_LABEL)
        return lbl

    def refresh_theme(self) -> None:
        """Re-apply live Day/Night colours in place (state preserved).

        Refreshes the header strip, history filter bar + history table, the
        embedded sale panel (entry bar, Bill Items grid, totals) and the
        right-side Bill panel — without rebuilding, so bill drafts, history
        scroll position and focus survive the switch.
        """
        try:
            p = palette()
        except Exception:
            return
        try:
            self.setStyleSheet(f"background-color: {p['bg']};")
        except Exception:
            pass
        # Sale panel first (entry bar, Bill Items, totals).
        try:
            if hasattr(self, "_sale_panel") and hasattr(self._sale_panel, "refresh_theme"):
                self._sale_panel.refresh_theme()
        except Exception:
            pass
        # History table + header (controlled-height region above Bill Items).
        try:
            if hasattr(self, "_hist_table"):
                self._hist_table.setStyleSheet(_fresh_history_table_style(p))
                self._hist_table.horizontalHeader().setStyleSheet(
                    _fresh_history_header_style(p)
                )
        except Exception:
            pass
        # Radios, filter buttons, New Sale.
        try:
            if hasattr(self, "_hist_item_mode"):
                self._hist_item_mode.setStyleSheet(_fresh_radio_style(p))
            if hasattr(self, "_hist_bill_mode"):
                self._hist_bill_mode.setStyleSheet(_fresh_radio_style(p))
        except Exception:
            pass
        try:
            if hasattr(self, "_new_btn"):
                self._new_btn.setStyleSheet(_fresh_btn_style(p["accent"], p))
            for attr in (
                "_hist_all_btn", "_hist_today_btn", "_hist_refresh_btn",
                "_hist_sales_history_btn", "_hist_new_purchase_btn",
                "_btn_supplier_balance", "_btn_customer_balance",
                "_btn_demand_order", "_btn_drug_substitute",
            ):
                btn = getattr(self, attr, None)
                if btn is not None:
                    btn.setStyleSheet(_fresh_btn_style(p["text_dim"], p))
        except Exception:
            pass
        # Right-side Bill panel: + Add Bill, Open Bills group, scroll
        # viewport/host and Close Bill — all live palette so no stale
        # Day/Night surface or black rectangle survives a switch.
        try:
            if hasattr(self, "_bill_panel"):
                self._bill_panel.setStyleSheet(
                    f"#BillPanel {{ background-color: {p['surface']};"
                    f"  border-left: 1px solid {p['border']}; }}"
                )
            for grp_attr in ("_bill_actions_group", "_open_bills_group"):
                grp = getattr(self, grp_attr, None)
                if grp is not None:
                    grp.setStyleSheet(_group_box_style(p))
            if hasattr(self, "_add_bill_btn"):
                self._add_bill_btn.setStyleSheet(_fresh_btn_style(p["accent"], p))
            if hasattr(self, "_close_bill_btn"):
                self._close_bill_btn.setStyleSheet(_fresh_btn_style(p["text_dim"], p))
            if hasattr(self, "_open_bills_scroll"):
                self._open_bills_scroll.setStyleSheet(
                    f"QScrollArea {{ background-color: {p['bg']}; border: none; }}"
                    f"QScrollArea > QWidget > QWidget {{ background-color: {p['bg']}; }}"
                )
            if hasattr(self, "_open_bills_host"):
                self._open_bills_host.setStyleSheet("background: transparent;")
        except Exception:
            pass
        try:
            self._refresh_open_bill_cards()
        except Exception:
            pass
        try:
            refresh_cs_tree(self)
        except Exception:
            pass
        try:
            if getattr(self, "_edit_dialog", None) is not None:
                self._edit_dialog.refresh_theme()
        except Exception:
            pass
        try:
            if hasattr(self, "_status_bar") and self._status_bar is not None:
                self._status_bar.setStyleSheet(
                    f"#CounterSaleStatusBar {{ background-color: {p['surface']};"
                    f"  border-top: 1px solid {p['border']}; }}"
                )
            if hasattr(self, "_shortcuts_label") and self._shortcuts_label is not None:
                self._shortcuts_label.setStyleSheet(
                    f"color: {p['text']}; font-size: 11px; font-weight: normal;"
                    f"background: transparent; font-family: {FONT_FAMILY};"
                )
            if hasattr(self, "_license_badge") and self._license_badge is not None:
                self._refresh_license_badge()
                is_night = p.get("bg") == "#1a2530" or p.get("bg") != "#ffffff"
                if is_night:
                    self._license_badge.setStyleSheet(
                        f"color: {p['text']}; font-size: 11px; font-weight: bold;"
                        f"background-color: {p['surface']};"
                        f"border: 1px solid {p['border']}; border-radius: 2px; padding: 1px 8px;"
                        f"font-family: {FONT_FAMILY};"
                    )
                else:
                    self._license_badge.setStyleSheet(
                        "color: #000000; font-size: 11px; font-weight: bold;"
                        "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:0.4 #eaf2fb, stop:1 #d4e5f7);"
                        "border: 1px solid #9db6cc; border-radius: 2px; padding: 1px 8px;"
                        f"font-family: {FONT_FAMILY};"
                    )
        except Exception:
            pass
        try:
            self.update()
        except Exception:
            pass

    def _refresh_history(self):
        self._history_offset = 0
        self._history_has_more = True
        self._history_loading = False
        self._hist_table.setRowCount(0)
        self._load_more_history()

    def _on_history_scroll(self, value: int):
        scrollbar = self._hist_table.verticalScrollBar()
        if (self._hist_table.rowCount() and self._history_has_more and
                not self._history_loading and value >= scrollbar.maximum()):
            self._load_more_history()

    def _load_more_history(self):
        if self._history_loading or not self._history_has_more:
            return
        self._history_loading = True
        sorting_enabled = self._hist_table.isSortingEnabled()
        bill_wise = self._history_mode_is_bill()
        start_date, end_date = self._history_filter_dates()
        try:
            if bill_wise:
                rows = SalesDAO.get_bill_history_page(
                    limit=self.HISTORY_PAGE_SIZE, offset=self._history_offset,
                    start_date=start_date, end_date=end_date,
                )
            else:
                rows = SalesDAO.get_history_page(
                    limit=self.HISTORY_PAGE_SIZE, offset=self._history_offset,
                    start_date=start_date, end_date=end_date,
                )
            if not rows:
                self._history_has_more = False
                return
            page_invoice_count = len({row["invoice_id"] for row in rows})
            self._history_has_more = page_invoice_count == self.HISTORY_PAGE_SIZE
            self._history_offset += self.HISTORY_PAGE_SIZE

            table = self._hist_table
            table.setSortingEnabled(False)
            first_row = table.rowCount()
            table.setRowCount(first_row + len(rows))
            for row_index, row in enumerate(rows, first_row):
                if bill_wise:
                    self._fill_bill_history_row(table, row_index, row)
                else:
                    self._fill_item_history_row(table, row_index, row)
            table.setSortingEnabled(sorting_enabled)
        finally:
            self._history_loading = False

    @staticmethod
    def _money_cell(value) -> QTableWidgetItem:
        cell = QTableWidgetItem(f"{float(value or 0):.2f}")
        cell.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        return cell

    def _fill_item_history_row(self, table: QTableWidget, row_index: int,
                               row: dict):
        """One row per sale item; the bill number repeats on each item row.

        Active-FY bills show the simple number (1911); older FY bills keep
        the full stored number so years stay distinguishable.  The full
        stored number is kept in the tooltip.
        """
        stored = row.get("bill_no") or ""
        raw_pat = row.get("patient_name") or ""
        pat_display = raw_pat.strip() or "WALKIN"
        # Use the *stored* patient name: a historical empty marker hides the
        # legacy number, while a named row keeps it.  The WALKIN fallback is
        # for the Patient cell only and must never feed the bill-number rule.
        display_bno = _display_bill_no(stored, patient_name=raw_pat)
        cell = QTableWidgetItem(display_bno)
        cell.setToolTip(
            f"Full Bill No: {stored}" if display_bno and stored else ""
        )
        table.setItem(row_index, 0, cell)
        table.setItem(row_index, 1, QTableWidgetItem(row.get("sale_type") or ""))
        table.setItem(row_index, 2, QTableWidgetItem(row.get("item_name") or ""))
        table.setItem(row_index, 3, self._money_cell(row.get("mrp")))

        qty_item = QTableWidgetItem(f"{float(row.get('sale_qty') or 0):.0f}")
        qty_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        table.setItem(row_index, 4, qty_item)

        table.setItem(row_index, 5, self._money_cell(row.get("amount")))
        table.setItem(row_index, 6, QTableWidgetItem(pat_display))
        table.setItem(row_index, 7, QTableWidgetItem(row.get("pack_size") or ""))
        table.setItem(row_index, 8, QTableWidgetItem(row.get("batch_no") or ""))
        table.setItem(row_index, 9, QTableWidgetItem(row.get("expiry") or ""))
        table.setItem(row_index, 10, QTableWidgetItem(row.get("sale_time") or ""))
        table.setItem(row_index, 11,
                      self._money_cell(row.get("discount_amount")))
        table.setItem(row_index, 12, self._money_cell(row.get("net_amount")))
        table.item(row_index, 0).setData(Qt.UserRole, row["invoice_id"])

    def _fill_bill_history_row(self, table: QTableWidget, row_index: int,
                               row: dict):
        """Exactly one row per bill, from bill-level columns only.

        Active-FY bills show the simple number; older FY bills keep the full
        stored number.  The full stored number is kept in the tooltip.
        """
        stored = row.get("bill_no") or ""
        raw_pat = row.get("patient_name") or ""
        patient_name = raw_pat.strip() or "WALKIN"
        # The stored empty patient marker (historical unnamed sale) hides the
        # legacy Bill No; the WALKIN fallback is display-only.
        display_bno = _display_bill_no(stored, patient_name=raw_pat)
        cell = QTableWidgetItem(display_bno)
        cell.setToolTip(
            f"Full Bill No: {stored}" if display_bno and stored else ""
        )
        table.setItem(row_index, 0, cell)
        table.setItem(row_index, 1, QTableWidgetItem(row.get("sale_type") or ""))

        pat_cell = QTableWidgetItem(patient_name)
        pat_cell.setToolTip(patient_name)
        table.setItem(row_index, 2, pat_cell)

        sale_date = row.get("sale_date") or ""
        date_cell = QTableWidgetItem(sale_date)
        if sale_date:
            date_cell.setToolTip(sale_date)
        table.setItem(row_index, 3, date_cell)

        sale_time = row.get("sale_time") or ""
        time_cell = QTableWidgetItem(sale_time)
        if sale_time:
            time_cell.setToolTip(sale_time)
        table.setItem(row_index, 4, time_cell)

        table.setItem(row_index, 5,
                      QTableWidgetItem(str(row.get("item_count") or 0)))
        table.setItem(row_index, 6, self._money_cell(row.get("total_amount")))
        table.setItem(row_index, 7, self._money_cell(row.get("discount")))
        table.setItem(row_index, 8, self._money_cell(row.get("paid_amount")))
        table.setItem(row_index, 9, self._money_cell(row.get("net_amount")))
        table.item(row_index, 0).setData(Qt.UserRole, row["invoice_id"])

    def _selected_history_id(self) -> int | None:
        rows = self._hist_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        item = self._hist_table.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def _on_new(self):
        """Start a new sale inline: reset the form, focus Item Name."""
        if not self._confirm_new_sale_under_historical_fy():
            return
        self._start_new_sale()

    def _start_new_sale(self):
        """The single New Sale path, shared by the button and the guard."""
        # Multi-bill safety: New Sale clears the *active* draft only.  Other
        # open bills are untouched, but silently discarding the active bill's
        # items would lose data, so confirm first when it is non-empty.
        try:
            if self._sale_panel.draft_state().get("rows"):
                answer = QMessageBox.question(
                    self, "New Sale",
                    "Clear the active bill and start a new one? "
                    "Other open bills are unchanged.",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if answer != QMessageBox.Yes:
                    return
        except Exception:
            pass
        self._editing_invoice_id = None
        self._sale_panel.reset_for_new()
        # The new bill always carries the live date.  The history date and
        # the viewed financial year are display state only and must never
        # reach the new bill, so the live date is re-stamped here.
        self._sale_panel._set_current_datetime()
        self._assign_new_provisional_bill_no()
        self._open_bills[self._active_open_bill_id] = self._sale_panel.draft_state()
        self._sync_provisional_bill_numbers()
        self._sale_panel.set_other_draft_reservation_provider(self._reserved_by_other_open_bills)
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self.focus_entry()

    def _on_edit(self) -> SalesBillReviewDialog | None:
        try:
            auth.session.require(auth.PERM_EDIT_TRANSACTIONS)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc))
            return None
        inv_id = self._selected_history_id()
        if not inv_id:
            QMessageBox.information(self, "Edit Sale", "Please select a bill to edit.")
            return None
        inv = SalesDAO.get_by_id(inv_id)
        if not inv:
            QMessageBox.warning(self, "Edit Sale", "Could not load bill data.")
            return None
        from database.date_lock import is_date_closed
        if is_date_closed(inv.get("sale_date")):
            QMessageBox.warning(
                self,
                "Day End Closed",
                f"Day End is closed for {inv.get('sale_date')}. "
                "Editing this sale is blocked until an Admin unlocks that date in Day End.",
            )
            return None
        from database.gst_period_lock import GstPeriodLockedError, assert_period_not_filed
        try:
            assert_period_not_filed(inv.get("sale_date"), action="edit")
        except GstPeriodLockedError as exc:
            QMessageBox.warning(self, "GST Period Locked", str(exc))
            return None

        # Snapshot current active draft so reservations stay up to date
        try:
            self._store_active_open_bill()
        except Exception:
            pass

        dlg = SalesBillReviewDialog(
            self._sale_panel,
            parent=self,
            invoice=inv,
            reservation_provider=self._reserved_by_all_open_bills,
        )
        self._edit_dialog = dlg
        dlg.saved.connect(self._on_edit_saved)
        dlg.finished.connect(self._release_edit_dialog)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _on_edit_saved(self):
        """Refresh history and totals when an existing invoice was edited."""
        self._refresh_history()
        self._refresh_combined_summary()

    def _release_edit_dialog(self, *_args):
        if getattr(self, "_edit_dialog", None) is not None:
            self._edit_dialog = None

    def _on_delete(self):
        try:
            auth.session.require(auth.PERM_DELETE_TRANSACTIONS)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc)); return
        inv_id = self._selected_history_id()
        if not inv_id:
            QMessageBox.information(self, "Delete Sale", "Please select a bill to delete.")
            return
        inv = SalesDAO.get_by_id(inv_id)
        if not inv:
            QMessageBox.warning(self, "Delete Sale", "This bill no longer exists.")
            self._refresh_history()
            return
        from database.date_lock import is_date_closed
        if is_date_closed(inv.get("sale_date")):
            QMessageBox.warning(
                self,
                "Day End Closed",
                f"Day End is closed for {inv.get('sale_date')}. "
                "Deleting this sale is blocked until an Admin unlocks that date in Day End.",
            )
            return
        from database.gst_period_lock import GstPeriodLockedError, assert_period_not_filed
        try:
            assert_period_not_filed(inv.get("sale_date"), action="delete")
        except GstPeriodLockedError as exc:
            QMessageBox.warning(self, "GST Period Locked", str(exc))
            return
        bill_label = (inv.get("bill_no") or "").strip() or f"WALKIN (#{inv_id})"
        patient_label = (inv.get("patient_name") or "").strip() or "WALKIN"
        summary = (
            f"Bill No: {bill_label}\n"
            f"Date: {inv.get('sale_date', '')}\n"
            f"Patient: {patient_label}\n"
            f"Net Amount: {float(inv.get('net_amount') or 0.0):.2f}\n\n"
            "Are you sure you want to delete this sale? Stock will be restored, "
            "accounting entries reversed, and this deletion logged in the audit log."
        )
        from screens.audit_log_report import DeleteReasonDialog
        dlg = DeleteReasonDialog(
            self,
            title="Confirm Delete Sale",
            summary=summary,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        reason = dlg.reason()
        if not reason:
            QMessageBox.warning(self, "Delete Reason Required", "Please enter a non-empty reason.")
            return
        try:
            SalesDAO.delete_invoice(inv_id, reason=reason)
            self._refresh_history()
            self._refresh_combined_summary()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to delete sale:\n{e}")

    def _history_is_duplicate_flag(self, inv_id: int) -> bool:
        """Old bills (prior date) or already-printed bills are marked DUPLICATE."""
        inv = SalesDAO.get_by_id(inv_id) or {}
        if int(inv.get("print_count") or 0) >= 1:
            return True
        sale_date = str(inv.get("sale_date") or "").strip()[:10]
        today = QDate.currentDate().toString("yyyy-MM-dd")
        return bool(sale_date and sale_date < today)

    def _on_print(self):
        inv_id = self._selected_history_id()
        if not inv_id:
            QMessageBox.information(self, "Print Sale", "Please select a bill to print.")
            return
        default_name = f"sales_bill_A6_{inv_id}.pdf"
        path, _ = QFileDialog.getSaveFileName(self, "Save A6 Sales Bill PDF", default_name, "PDF (*.pdf)")
        if not path:
            return
        try:
            is_dup = self._history_is_duplicate_flag(inv_id)
            output = generate_counter_sale_pdf(inv_id, path, is_duplicate=is_dup)
            QMessageBox.information(self, "PDF Saved", f"A6 Cash Memo PDF saved to:\n{output}")
            try:
                import os
                import subprocess
                import sys
                if sys.platform.startswith("win"):
                    os.startfile(output)
                elif sys.platform.startswith("darwin"):
                    subprocess.Popen(["open", output])
                else:
                    subprocess.Popen(["xdg-open", output])
            except Exception:
                pass
        except Exception as exc:
            QMessageBox.critical(self, "Print Sale", f"Failed to save PDF:\n{exc}")

    def _on_direct_print(self):
        """Open the Crystal Report preview dialog for the selected bill."""
        inv_id = self._selected_history_id()
        if not inv_id:
            QMessageBox.information(self, "Print Sale", "Please select a bill to print.")
            return
        try:
            is_dup = self._history_is_duplicate_flag(inv_id)
            dlg = CounterSaleBillA6PreviewDialog(inv_id, parent=self, is_duplicate=is_dup)
            dlg.exec()
        except Exception as exc:
            QMessageBox.critical(self, "Print Sale", f"Failed to preview/print A6 bill:\n{exc}")

    def _on_reprint(self):
        """Reprint the selected saved bill stamped as DUPLICATE without re-billing."""
        inv_id = self._selected_history_id()
        if not inv_id:
            QMessageBox.information(self, "Reprint Sale", "Please select a bill to reprint.")
            return
        print_saved_bill_safely(inv_id, parent=self, is_duplicate=True)

    def _open_sale_dialog(self, invoice: dict | None = None):
        """Backwards-compatible entry point â€” the sale area is inline now.

        Kept so existing callers keep working; no dialog is opened and no
        transaction logic is duplicated.
        """
        # Editing an invoice must never silently discard the active
        # multi-bill draft.  If the active workspace holds unsaved items,
        # keep it and open the invoice in a fresh draft slot instead.
        try:
            active_has_rows = bool(self._sale_panel.draft_state().get("rows"))
        except Exception:
            active_has_rows = False
        if invoice is not None and active_has_rows:
            try:
                self._store_active_open_bill()
            except Exception:
                pass
            try:
                draft_id = self._next_open_bill_id
                self._next_open_bill_id += 1
                self._active_open_bill_id = draft_id
            except Exception:
                pass
        if invoice is not None:
            self._sale_panel.load_invoice(invoice)
        else:
            self._sale_panel.reset_for_new()
            self._assign_new_provisional_bill_no()
        self._open_bills[self._active_open_bill_id] = self._sale_panel.draft_state()
        self._sale_panel.set_other_draft_reservation_provider(self._reserved_by_other_open_bills)
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self.focus_entry()

    # ------------------------------------------------------------------
    # Inline sale-area lifecycle
    # ------------------------------------------------------------------

    def _on_sale_saved(self):
        # Save succeeded (panel already committed transactionally and emitted
        # saved). Remove the saved draft from Open Bills; its permanent
        # number/amount live in Daily Sales history. Other drafts untouched.
        # No invoice records deleted here (list filtering only).
        try:
            self._last_saved_bill_state = None
        except Exception:
            pass
        self._editing_invoice_id = None
        self._refresh_history()
        self._open_bills.pop(self._active_open_bill_id, None)
        if self._open_bills:
            self._active_open_bill_id = next(iter(self._open_bills))
            self._sale_panel.load_draft_state(self._open_bills[self._active_open_bill_id])
        else:
            self._active_open_bill_id = self._next_open_bill_id
            self._next_open_bill_id += 1
            self._sale_panel.reset_for_new()
            self._assign_new_provisional_bill_no()
            self._open_bills[self._active_open_bill_id] = self._sale_panel.draft_state()
        self._sale_panel.set_other_draft_reservation_provider(self._reserved_by_other_open_bills)
        self._refresh_open_bill_cards()
        self._refresh_combined_summary()
        self.focus_entry()

    def _on_sale_cancelled(self):
        self._cancel_active_open_bill()
