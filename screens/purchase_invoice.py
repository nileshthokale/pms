from __future__ import annotations

import calendar
import re
import weakref
from datetime import datetime, date
from decimal import Decimal, ROUND_HALF_UP

from PySide6.QtCore import Qt, QDate, QEvent, Signal, QModelIndex, QPoint, QSize
from PySide6.QtGui import QFont, QStandardItemModel, QStandardItem, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCalendarWidget,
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
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from database.supplier_dao import SupplierDAO
from database.ledger_dao import LedgerDAO
from database.debit_note_dao import DebitNoteDAO
from screens.debit_note import PendingDebitNotesDialog
from database.item_dao import ItemDAO
from database.settings_dao import SettingsDAO
from database.tax_structures import (
    extract_gstin_state_code,
    is_inter_state,
    normalize_hsn_code,
    parse_gst_percent,
    rate_percent,
)
from database.purchase_dao import PurchaseDAO
from database.discount_distribution import distribute_header_discount_decimal
from database import auth
from database import financial_year
from database.document_printing import DocumentPrintError, generate_purchase_invoice
from screens.item_master import _ItemDialog

from ui.components import ConstrainedComboBox, safe_set_tab_order, SearchableComboBox
from ui.db_retry import (
    CONCURRENT_EDIT_MESSAGE,
    accepts_keyword_arg,
    call_with_db_lock_retry,
    is_concurrent_edit_error,
)
from ui.fy_view import confirm_transaction_date, resolve_voucher_no_for_new_date, subscribe_active_fy
from ui.theme import combo_subcontrols, date_subcontrols, palette, _drop_arrow_path
_p = palette()
_DARK_BG = _p["bg"]
_SURFACE = _p["surface"]
_BORDER = _p["border"]
_ACCENT = _p["accent"]
_ACCENT_HOVER = _p["accent_hover"]
_TEXT = _p["text"]
_TEXT_DIM = _p["text_dim"]
_ERROR = "#c0392b"


def _combo_style(p: dict | None = None) -> str:
    p = p or palette()
    surface = p["surface"]
    text = p["text"]
    border = p["border"]
    accent = p["accent"]
    selected_bg = p.get("selected", accent)
    selected_text = p.get("selected_text", "#ffffff")
    return (
        f"QComboBox {{"
        f"  background-color: {surface}; color: {text};"
        f"  border: 1px solid {border}; border-radius: 2px;"
        f"  padding: 2px 6px; font-size: 15px; font-weight: bold; font-family: 'Segoe UI';"
        f"  min-height: 24px;"
        f"}}"
        f"QComboBox:hover {{ border: 1px solid {accent}; }}"
        + combo_subcontrols(p, width=24)
        + f"QComboBox QAbstractItemView {{"
        f"  background-color: {surface}; color: {text};"
        f"  border: 1px solid {border}; selection-background-color: {selected_bg};"
        f"  selection-color: {selected_text};"
        f"  font-size: 15px; font-family: 'Segoe UI';"
        f"  outline: none;"
        f"}}"
        f"QComboBox QAbstractItemView::item {{"
        f"  min-height: 26px; padding: 2px 8px;"
        f"}}"
        f"QComboBox QAbstractItemView::item:selected {{"
        f"  background-color: {selected_bg}; color: {selected_text};"
        f"}}"
    )


_COMBO_STYLE = _combo_style()


def _edit_style(p: dict | None = None) -> str:
    p = p or palette()
    surface = p["surface"]
    text = p["text"]
    border = p["border"]
    accent = p["accent"]
    return (
        f"QLineEdit {{"
        f"  background-color: {surface}; color: {text};"
        f"  border: 1px solid {border}; border-radius: 2px;"
        f"  padding: 2px 6px; font-size: 15px; font-weight: bold; font-family: 'Segoe UI';"
        f"  min-height: 24px;"
        f"}}"
        f"QLineEdit:focus {{ border: 1px solid {accent}; }}"
    )


_EDIT_STYLE = _edit_style()


def _searchable_lineedit_style(p: dict | None = None) -> str:
    p = p or palette()
    text = p["text"]
    return (
        f"QLineEdit {{"
        f"  background: transparent; color: {text};"
        f"  border: none; padding: 1px 4px;"
        f"  font-size: 14px; font-weight: bold; font-family: 'Segoe UI';"
        f"}}"
    )


def _display_voucher_no(voucher_no: str) -> str:
    """Return only the numeric / sequence part of a voucher number for display.
    e.g. '2026-2027-Credit-0251' -> '251', preserving the full compound key in the database.
    """
    from core.doc_formatter import format_purchase_voucher_number
    return format_purchase_voucher_number(voucher_no)


def _date_style(p: dict | None = None) -> str:
    p = p or palette()
    surface = p["surface"]
    text = p["text"]
    border = p["border"]
    accent = p["accent"]
    return (
        f"QDateEdit {{"
        f"  background-color: {surface}; color: {text};"
        f"  border: 1px solid {border}; border-radius: 2px;"
        f"  padding: 2px 6px; font-size: 15px; font-weight: bold; font-family: 'Segoe UI';"
        f"  min-height: 24px;"
        f"}}"
        f"QDateEdit:focus {{ border: 1px solid {accent}; }}"
        + date_subcontrols(p, width=24)
    )


_DATE_STYLE = _date_style()

_BTN_SAVE = (
    f"QPushButton {{ background-color: {_ACCENT}; color: white;"
    f"  border: none; border-radius: 2px; padding: 8px 20px;"
    f"  font-weight: bold; font-size: 15px; font-family: 'Segoe UI'; }}"
    f"QPushButton:hover {{ background-color: {_ACCENT_HOVER}; }}"
)

_BTN_SECONDARY = (
    f"QPushButton {{ background-color: {_BORDER}; color: {_TEXT};"
    f"  border: none; border-radius: 2px; padding: 8px 20px;"
    f"  font-size: 15px; font-family: 'Segoe UI'; }}"
    f"QPushButton:hover {{ background-color: #7d93a8; }}"
)

_BTN_DANGER = (
    f"QPushButton {{ background-color: {_ERROR}; color: white;"
    f"  border: none; border-radius: 3px; padding: 4px 8px;"
    f"  font-weight: bold; font-size: 15px; font-family: 'Segoe UI'; }}"
    f"QPushButton:hover {{ background-color: #d32f2f; }}"
)

_BTN_GREEN_SM = (
    f"QPushButton {{ background-color: {_ACCENT}; color: white;"
    f"  border: none; border-radius: 2px; padding: 6px 14px;"
    f"  font-weight: bold; font-size: 15px; font-family: 'Segoe UI'; }}"
    f"QPushButton:hover {{ background-color: {_ACCENT_HOVER}; }}"
)

_LABEL_STYLE = f"color: {_TEXT}; font-size: 15px; font-family: 'Segoe UI'; background: transparent;"
_LABEL_DIM = f"color: {_TEXT}; font-size: 15px; font-weight: bold; font-family: 'Segoe UI'; background: transparent;"
_HEADER_LABEL = f"color: {_TEXT}; font-size: 15px; font-family: 'Segoe UI'; background: transparent; font-weight: bold;"

_GROUP_BOX = (
    f"QGroupBox {{"
    f"  background-color: {_DARK_BG};"
    f"  color: {_TEXT}; font-weight: bold; font-size: 15px;"
    f"  border: 1px solid {_BORDER}; border-radius: 2px;"
    f"  margin-top: 10px; padding-top: 14px;"
    f"}}"
    f"QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 6px;"
    f"  color: {_TEXT}; background-color: {_DARK_BG}; }}"
)


def _make_edit(placeholder: str = "", width: int | None = None) -> QLineEdit:
    e = QLineEdit()
    e.setPlaceholderText(placeholder)
    e.setStyleSheet(_EDIT_STYLE)
    e.setFont(__import__("PySide6.QtGui", fromlist=["QFont"]).QFont("Segoe UI", 11))
    e.setFixedHeight(32)
    if width:
        e.setFixedWidth(width)
    return e


def _entry_edit_style(p: dict | None = None) -> str:
    p = p or palette()
    surface = p["surface"]
    text = p["text"]
    border = p["border"]
    accent = p["accent"]
    disabled_bg = p.get("disabled_bg", surface)
    return (
        f"QLineEdit {{"
        f"  background-color: {surface}; color: {text};"
        f"  border: 1px solid {border}; border-radius: 2px;"
        f"  padding: 2px 3px; font-size: 13px; font-weight: bold; font-family: 'Segoe UI';"
        f"  min-height: 22px;"
        f"}}"
        f"QLineEdit:focus {{ border: 1px solid {accent}; }}"
        f"QLineEdit:read-only {{"
        f"  background-color: {disabled_bg}; color: {text};"
        f"  border: 1px solid {border};"
        f"}}"
    )


def _make_entry_edit(
    placeholder: str = "",
    width: int | None = None,
    p: dict | None = None,
    min_width: int | None = None,
    max_width: int | None = None,
) -> QLineEdit:
    e = QLineEdit()
    e.setPlaceholderText(placeholder)
    e.setStyleSheet(_entry_edit_style(p))
    e.setFont(__import__("PySide6.QtGui", fromlist=["QFont"]).QFont("Segoe UI", 9))
    e.setFixedHeight(30)
    if width:
        e.setFixedWidth(width)
    else:
        if min_width:
            e.setMinimumWidth(min_width)
        if max_width:
            e.setMaximumWidth(max_width)
    return e


def _btn_add_item_style(p: dict | None = None) -> str:
    p = p or palette()
    accent = p.get("accent", _ACCENT)
    accent_hover = p.get("accent_hover", _ACCENT_HOVER)
    return (
        f"QPushButton {{ background-color: {accent}; color: white;"
        f"  border: none; border-radius: 2px; padding: 2px 6px;"
        f"  font-weight: bold; font-size: 13px; font-family: 'Segoe UI'; }}"
        f"QPushButton:hover {{ background-color: {accent_hover}; }}"
    )


def _make_combo(
    *,
    max_visible: int = 9,
    max_height: int = 270,
    max_width: int | None = None,
    min_width: int | None = None,
    allow_width_expansion: bool = True,
) -> ConstrainedComboBox:
    c = ConstrainedComboBox(
        max_visible_items=max_visible,
        max_popup_height=max_height,
        max_popup_width=max_width,
        min_popup_width=min_width,
        allow_width_expansion=allow_width_expansion,
    )
    c.setStyleSheet(_combo_style())
    c.setFixedHeight(32)
    return c


def _make_date(p: dict | None = None, parent: QWidget | None = None) -> QDateEdit:
    d = QDateEdit(parent)
    d.setCalendarPopup(True)
    d.setDisplayFormat("dd-MM-yyyy")
    d.setStyleSheet(_date_style(p))
    d.setFixedHeight(32)
    return d


# SearchableComboBox is defined in ui.components and imported above for use across all screens.


def _safe_float(text: str, default: float = 0.0) -> float:
    try:
        return float(text.strip()) if text.strip() else default
    except ValueError:
        return default


def _d(value) -> Decimal:
    """Convert to Decimal for currency-safe arithmetic."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _round2(value) -> float:
    """Round to 2 decimal places using ROUND_HALF_UP."""
    return float(_d(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _split_gst(gst_amount: float, inter_state: bool) -> tuple[float, float, float]:
    """Split GST into (cgst, sgst, igst), putting 1-paisa remainder in SGST."""
    gst_dec = _d(gst_amount or 0.0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if gst_dec <= Decimal("0"):
        return (0.0, 0.0, 0.0)
    if inter_state:
        return (0.0, 0.0, float(gst_dec))
    cgst = float((gst_dec / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    sgst = _round2(float(gst_dec) - cgst)
    return (cgst, sgst, 0.0)


def _calc_pp_percent(mrp, purchase_rate) -> float:
    """Compute exact PP% = (MRP - PurRate) / PurRate * 100, or 0.0 when PurRate <= 0 / invalid."""
    if purchase_rate is None or purchase_rate == "":
        return 0.0
    try:
        pr = _d(purchase_rate)
        if not pr.is_finite() or pr <= Decimal("0"):
            return 0.0
        mrp_val = Decimal("0") if mrp in (None, "") else _d(mrp)
        if not mrp_val.is_finite():
            return 0.0
        return float(((mrp_val - pr) / pr * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0.0


def _format_pp_display(pp_val, purchase_rate) -> str:
    """Format PP% for table display; blank when PurRate is missing/zero/non-positive/invalid."""
    if purchase_rate is None or purchase_rate == "" or pp_val is None or pp_val == "":
        return ""
    try:
        pr = _d(purchase_rate)
        if not pr.is_finite() or pr <= Decimal("0"):
            return ""
        val_dec = _d(pp_val)
        if not val_dec.is_finite():
            return ""
        val = float(val_dec)
    except Exception:
        return ""
    return f"{int(val)}" if val == int(val) else f"{val:.2f}"


def parse_expiry_to_date(val: str | date | None) -> date | None:
    """Parse any stored or entered expiry string into a datetime.date."""
    if not val:
        return None
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if not s or s.upper() in ("DD-MM-YYYY", "MM/YY"):
        return None
    for fmt in (
        "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d",
        "%d.%m.%Y", "%d-%m-%y", "%d/%m/%y", "%d.%m.%y",
    ):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    parts = [p.strip() for p in re.split(r"[-/.]", s) if p.strip()]
    if len(parts) == 2:
        try:
            if len(parts[0]) == 4:
                y = int(parts[0])
                m = int(parts[1])
            else:
                m = int(parts[0])
                y = int(parts[1])
                if y < 100:
                    y += 2000
            if 1 <= m <= 12:
                last_day = calendar.monthrange(y, m)[1]
                return date(y, m, last_day)
        except Exception:
            pass
    if s.isdigit():
        try:
            if len(s) == 8:
                d, m, y = int(s[:2]), int(s[2:4]), int(s[4:])
                if 1 <= m <= 12 and 1 <= d <= 31 and 1900 <= y <= 2100:
                    return date(y, m, d)
                y, m, d = int(s[:4]), int(s[4:6]), int(s[6:])
                if 1 <= m <= 12 and 1 <= d <= 31 and 1900 <= y <= 2100:
                    return date(y, m, d)
            elif len(s) == 6:
                d, m, y = int(s[:2]), int(s[2:4]), int(s[4:]) + 2000
                if 1 <= m <= 12 and 1 <= d <= 31:
                    return date(y, m, d)
            elif len(s) == 4:
                m, y = int(s[:2]), int(s[2:]) + 2000
                if 1 <= m <= 12:
                    last_day = calendar.monthrange(y, m)[1]
                    return date(y, m, last_day)
        except Exception:
            pass
    return None


def format_expiry_display(val: str | date | None) -> str:
    """Format any expiry value to DD-MM-YYYY for UI display."""
    d = parse_expiry_to_date(val)
    return d.strftime("%d-%m-%Y") if d else (str(val).strip() if val else "")


def normalize_expiry_db(val: str | date | None) -> str:
    """Normalize any expiry value to YYYY-MM-DD for database storage."""
    d = parse_expiry_to_date(val)
    return d.strftime("%Y-%m-%d") if d else (str(val).strip() if val else "")


class BatchCompleter(QCompleter):
    """QCompleter that returns the batch number from UserRole data upon selection."""

    def pathFromIndex(self, index: QModelIndex) -> str:
        data = index.data(Qt.UserRole)
        if isinstance(data, dict):
            return data.get("batch_no", "")
        return super().pathFromIndex(index)


class BatchLineEdit(QLineEdit):
    """Line edit for batch number with dynamic autocomplete for existing saved batches."""

    batch_selected = Signal(dict)

    def __init__(
        self,
        placeholder: str = "Batch",
        width: int | None = None,
        min_width: int | None = 95,
        max_width: int | None = None,
        p: dict | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setPlaceholderText(placeholder)
        self.setFixedHeight(30)
        if width:
            self.setFixedWidth(width)
        else:
            if min_width:
                self.setMinimumWidth(min_width)
            if max_width:
                self.setMaximumWidth(max_width)
        self.setFont(QFont("Segoe UI", 9))
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.textChanged.connect(
            lambda t: self.setToolTip(f"Batch: {t}" if t else "Enter batch number")
        )

        self._model = QStandardItemModel(self)
        self._completer = BatchCompleter(self._model, self)
        self._completer.setCaseSensitivity(Qt.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchStartsWith)
        self._completer.setCompletionRole(Qt.UserRole + 1)
        self._completer.setCompletionMode(QCompleter.PopupCompletion)
        self._completer.setMaxVisibleItems(8)

        popup = self._completer.popup()
        if popup is not None:
            popup.setMinimumWidth(220)
            popup.setMaximumHeight(240)
            popup.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            popup.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.setCompleter(self._completer)
        self._completer.activated[QModelIndex].connect(self._on_completer_activated)
        self.textEdited.connect(self._on_text_edited)
        self.installEventFilter(self)
        self.refresh_theme(p)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if not self.isReadOnly() and self._model.rowCount() > 0:
            popup = self._completer.popup()
            if popup is not None and not popup.isVisible():
                self._completer.setCompletionPrefix(self.text().strip())
                self._completer.complete()
                popup.setCurrentIndex(QModelIndex())

    def refresh_theme(self, p: dict | None = None):
        p = p or palette()
        surface = p["surface"]
        text = p["text"]
        border = p["border"]
        accent = p["accent"]
        selected_bg = p.get("selected", accent)
        selected_fg = p.get("selected_text", "#ffffff")
        self.setStyleSheet(_entry_edit_style(p))
        popup = self._completer.popup()
        if popup is not None:
            popup.setStyleSheet(
                f"QAbstractItemView {{"
                f"  background-color: {surface}; color: {text};"
                f"  border: 1px solid {border};"
                f"  selection-background-color: {selected_bg}; selection-color: {selected_fg};"
                f"  font-size: 14px; font-family: 'Segoe UI'; outline: 0;"
                f"}}"
                f"QAbstractItemView::item {{ min-height: 26px; padding: 2px 8px; }}"
            )

    def set_batches(self, batches: list[dict], invoice_date: date | None = None):
        """Populate the completer model with saved batches for the current item displaying Batch No and supporting Expiry info."""
        self._model.clear()
        for b in batches:
            bno = (b.get("batch_no") or "").strip()
            if not bno:
                continue
            exp = (b.get("expiry") or "").strip()
            exp_disp = format_expiry_display(exp)
            if exp_disp:
                exp_d = parse_expiry_to_date(exp)
                if invoice_date and exp_d and exp_d < invoice_date:
                    label = f"{bno}  (Exp: {exp_disp} - Expired)"
                else:
                    label = f"{bno}  (Exp: {exp_disp})"
            else:
                label = bno

            item = QStandardItem(label)
            item.setData(bno, Qt.UserRole + 1)
            item.setData(b, Qt.UserRole)
            self._model.appendRow(item)

    def _on_text_edited(self, text: str):
        if not self._model.rowCount():
            return
        prefix = text.strip()
        if prefix:
            self._completer.setCompletionPrefix(prefix)
            if self._completer.completionCount() > 0:
                self._completer.complete()
            else:
                popup = self._completer.popup()
                if popup is not None and popup.isVisible():
                    popup.hide()
        else:
            popup = self._completer.popup()
            if popup is not None and popup.isVisible():
                popup.hide()

    def _on_completer_activated(self, index: QModelIndex):
        if not index.isValid():
            return
        data = index.data(Qt.UserRole)
        if isinstance(data, dict):
            self.setText(data.get("batch_no", ""))
            self.batch_selected.emit(data)


    def _resolve_typed_batch(self):
        """If current text matches a saved batch exactly, emit batch_selected."""
        typed = self.text().strip()
        if not typed:
            return
        for r in range(self._model.rowCount()):
            item = self._model.item(r)
            bno = item.data(Qt.UserRole + 1)
            if bno and str(bno).casefold() == typed.casefold():
                data = item.data(Qt.UserRole)
                if isinstance(data, dict):
                    self.setText(data.get("batch_no", ""))
                    self.batch_selected.emit(data)
                break

    def focusOutEvent(self, event):
        popup = self._completer.popup()
        if popup is not None and popup.isVisible():
            popup.hide()
        self._resolve_typed_batch()
        super().focusOutEvent(event)

    def eventFilter(self, obj, event):
        if obj == self and event.type() == QEvent.KeyPress:
            key = event.key()
            popup = self._completer.popup()
            if key == Qt.Key_Escape and popup is not None and popup.isVisible():
                popup.hide()
                return True
            if key in (Qt.Key_Down, Qt.Key_Up):
                if popup is not None and not popup.isVisible():
                    self._completer.setCompletionPrefix(self.text().strip())
                    self._completer.complete()
                    popup.setCurrentIndex(QModelIndex())
                count = self._completer.completionCount()
                if count and popup is not None:
                    current = popup.currentIndex().row()
                    if current < 0:
                        current = 0 if key == Qt.Key_Down else count - 1
                    elif key == Qt.Key_Down:
                        current = min(current + 1, count - 1)
                    else:
                        current = max(current - 1, 0)
                    self._completer.setCurrentRow(current)
                    popup.setCurrentIndex(self._completer.completionModel().index(current, 0))
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                if popup is not None and popup.isVisible():
                    cur = popup.currentIndex()
                    if cur.isValid() and cur.row() >= 0:
                        data = cur.data(Qt.UserRole)
                        if isinstance(data, dict):
                            self.setText(data.get("batch_no", ""))
                            self.batch_selected.emit(data)
                        popup.hide()
                        return True
                    else:
                        popup.hide()
                        self._resolve_typed_batch()
                        return False
                else:
                    self._resolve_typed_batch()
            if key == Qt.Key_Tab:
                if popup is not None and popup.isVisible():
                    cur = popup.currentIndex()
                    if cur.isValid() and cur.row() >= 0:
                        data = cur.data(Qt.UserRole)
                        if isinstance(data, dict):
                            self.setText(data.get("batch_no", ""))
                            self.batch_selected.emit(data)
                        popup.hide()
                        return True
                    popup.hide()
                self._resolve_typed_batch()
        return super().eventFilter(obj, event)


class ExpiryDateEdit(QWidget):
    """Date-picker / calendar control for Expiry Date with DD-MM-YYYY display,
    clear text entry, and calendar popup.
    """

    dateChanged = Signal(QDate)

    def __init__(self, parent: QWidget | None = None, width: int = 125, p: dict | None = None):
        super().__init__(parent)
        self.setObjectName("ExpiryDateEdit")
        self._current_date: QDate | None = None
        self._popup: QDialog | None = None
        self._cal: QCalendarWidget | None = None
        self._read_only: bool = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._line = QLineEdit(self)
        self._line.setPlaceholderText("DD-MM-YYYY")
        self._line.setAlignment(Qt.AlignCenter)
        self._line.setFont(QFont("Segoe UI", 9))
        self._line.editingFinished.connect(self._on_editing_finished)
        layout.addWidget(self._line, 1)

        self._btn = QToolButton(self)
        self._btn.setFocusPolicy(Qt.NoFocus)
        self._btn.setCursor(Qt.PointingHandCursor)
        self._btn.clicked.connect(self.show_popup)
        layout.addWidget(self._btn)

        self.setFixedHeight(30)
        if width:
            self.setFixedWidth(width)

        self._init_calendar()
        self.refresh_theme(p)

    def isReadOnly(self) -> bool:
        return self._read_only

    def setReadOnly(self, ro: bool):
        self._read_only = bool(ro)
        self._line.setReadOnly(self._read_only)
        self._btn.setEnabled(not self._read_only)
        self.refresh_theme()

    def _init_calendar(self):
        self._popup = QDialog(self, Qt.Popup | Qt.FramelessWindowHint)
        self._popup.setAttribute(Qt.WA_DeleteOnClose, False)
        pop_layout = QHBoxLayout(self._popup)
        pop_layout.setContentsMargins(2, 2, 2, 2)
        pop_layout.setSpacing(0)

        self._cal = QCalendarWidget(self._popup)
        self._cal.setGridVisible(True)
        self._cal.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
        self._cal.clicked.connect(self._on_date_picked)
        pop_layout.addWidget(self._cal)

        today = QDate.currentDate()
        self._cal.setCurrentPage(today.year() + 2, today.month())

    def show_popup(self):
        if self._read_only or not self._popup:
            return
        if self._current_date and self._current_date.isValid():
            self._cal.setSelectedDate(self._current_date)
            self._cal.setCurrentPage(self._current_date.year(), self._current_date.month())
        else:
            today = QDate.currentDate()
            self._cal.setCurrentPage(today.year() + 2, today.month())

        from PySide6.QtWidgets import QApplication
        p = self.mapToGlobal(QPoint(0, self.height()))
        pop_w = 260
        pop_h = 220
        if self._popup.sizeHint().isValid():
            pop_w = max(pop_w, self._popup.sizeHint().width())
            pop_h = max(pop_h, self._popup.sizeHint().height())

        screen = QApplication.screenAt(p) or QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            # If popup would extend below screen bottom, position above widget
            if p.y() + pop_h > geo.bottom():
                p_above = self.mapToGlobal(QPoint(0, -pop_h))
                if p_above.y() >= geo.top():
                    p = p_above
                else:
                    p.setY(max(geo.top(), geo.bottom() - pop_h))
            # If popup would extend past right edge, position within right edge
            if p.x() + pop_w > geo.right():
                p.setX(max(geo.left(), geo.right() - pop_w))

        self._popup.move(p)
        self._popup.show()

    def _on_date_picked(self, qdate: QDate):
        if self._read_only:
            return
        self.setDate(qdate)
        if self._popup:
            self._popup.hide()
        self._line.setFocus()

    def _on_editing_finished(self):
        if self._read_only:
            return
        raw = self._line.text().strip()
        if not raw or raw.upper() == "DD-MM-YYYY":
            self.clear()
            return
        d = parse_expiry_to_date(raw)
        if d:
            self.setDate(QDate(d.year, d.month, d.day))
        else:
            self._current_date = None

    def text(self) -> str:
        return self._line.text().strip()

    def iso_date(self) -> str:
        raw = self._line.text().strip()
        d = parse_expiry_to_date(raw)
        return d.strftime("%Y-%m-%d") if d else ""

    def date(self) -> QDate:
        return self._current_date if self._current_date else QDate(1900, 1, 1)

    def setDate(self, qdate: QDate):
        if qdate and qdate.isValid() and qdate > QDate(1900, 1, 1):
            self._current_date = qdate
            self._line.setText(qdate.toString("dd-MM-yyyy"))
            self.dateChanged.emit(qdate)
        else:
            self.clear()

    def setText(self, text: str):
        if not text:
            self.clear()
            return
        d = parse_expiry_to_date(text)
        if d:
            self.setDate(QDate(d.year, d.month, d.day))
        else:
            self._current_date = None
            self._line.setText(str(text).strip())

    def clear(self):
        self._current_date = None
        self._line.clear()
        if self._cal:
            today = QDate.currentDate()
            self._cal.setCurrentPage(today.year() + 2, today.month())

    def calendarPopup(self) -> bool:
        return True

    def setCalendarPopup(self, enable: bool):
        pass

    def displayFormat(self) -> str:
        return "dd-MM-yyyy"

    def setDisplayFormat(self, fmt: str):
        pass

    def setMinimumDate(self, min_date: QDate):
        pass

    def minimumDate(self) -> QDate:
        return QDate(1900, 1, 1)

    def setSpecialValueText(self, txt: str):
        pass

    def specialValueText(self) -> str:
        return "DD-MM-YYYY"

    def calendarWidget(self) -> QCalendarWidget | None:
        return self._cal

    def lineEdit(self) -> QLineEdit:
        return self._line

    def refresh_theme(self, p: dict | None = None):
        p = p or palette()
        surface = p["surface"]
        text = p["text"]
        border = p["border"]
        accent = p["accent"]
        disabled_bg = p.get("disabled_bg", surface)
        disabled_text = p.get("disabled_text", "#9aa7b4")
        header_bg = p.get("table_header", surface)
        cal_bg = p.get("bg", "#ffffff")
        self._line.setStyleSheet(
            f"QLineEdit {{"
            f"  background-color: {surface}; color: {text};"
            f"  border: 1px solid {border}; border-right: none;"
            f"  border-top-left-radius: 2px; border-bottom-left-radius: 2px;"
            f"  padding: 2px 2px; font-size: 13px; font-weight: bold; font-family: 'Segoe UI';"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {accent}; border-right: none; }}"
            f"QLineEdit:read-only {{"
            f"  background-color: {disabled_bg}; color: {text};"
            f"  border: 1px solid {border}; border-right: none;"
            f"}}"
        )
        btn_bg = disabled_bg if self._read_only else header_bg
        self._btn.setStyleSheet(
            f"QToolButton {{"
            f"  background-color: {btn_bg}; color: {text};"
            f"  border: 1px solid {border};"
            f"  border-top-right-radius: 2px; border-bottom-right-radius: 2px;"
            f"  width: 20px; font-weight: bold;"
            f"}}"
            f"QToolButton:hover {{ background-color: {accent}; color: white; }}"
            f"QToolButton:disabled {{ background-color: {disabled_bg}; color: {disabled_text}; }}"
        )
        glyph = _drop_arrow_path(disabled_text if self._read_only else text)
        if glyph:
            self._btn.setIcon(QIcon(glyph))
            self._btn.setIconSize(QSize(12, 12))
            self._btn.setText("")
        else:
            self._btn.setText("▼")
        if self._cal:
            self._cal.setStyleSheet(
                f"QCalendarWidget QWidget {{ background-color: {cal_bg}; color: {text}; font-size: 13px; font-family: 'Segoe UI'; }}"
                f"QCalendarWidget QTableView {{ alternate-background-color: {surface}; background-color: {cal_bg}; color: {text}; selection-background-color: {accent}; selection-color: white; }}"
                f"QCalendarWidget QToolButton {{ background-color: {header_bg}; color: {text}; font-weight: bold; border: 1px solid {border}; border-radius: 2px; }}"
                f"QCalendarWidget QSpinBox {{ background-color: {surface}; color: {text}; border: 1px solid {border}; }}"
            )


class _InvoiceItemRow:
    """Represents one item row in the invoice item table (used for data storage)."""

    def __init__(self, item_id: int, item_name: str, pack_size: str,
                 pay_qty: float, free_qty: float, batch_no: str,
                 expiry: str, rate: float, mrp: float, discount: float,
                 gst_percent: float, amount: float, gst_amount: float,
                 purchase_rate: float, net_rate: float, pp: float,
                 batch_id: int | None = None,
                 taxable_amount: float | None = None,
                 cgst_amount: float = 0.0,
                 sgst_amount: float = 0.0,
                 igst_amount: float = 0.0,
                 hsn_code: str = ""):
        self.item_id = item_id
        self.item_name = item_name
        self.pack_size = pack_size
        self.pay_qty = pay_qty
        self.free_qty = free_qty
        self.batch_no = batch_no
        self.expiry = expiry
        self.rate = rate
        self.mrp = mrp
        self.discount = discount
        self.gst_percent = gst_percent
        self.amount = amount
        self.taxable_amount = float(taxable_amount) if taxable_amount is not None else float(amount)
        self.gst_amount = gst_amount
        self.cgst_amount = float(cgst_amount or 0.0)
        self.sgst_amount = float(sgst_amount or 0.0)
        self.igst_amount = float(igst_amount or 0.0)
        self.purchase_rate = purchase_rate
        self.net_rate = net_rate
        self.pp = pp
        self.batch_id = batch_id
        self.hsn_code = normalize_hsn_code(hsn_code)

    def to_dict(self) -> dict:
        d = {
            "item_id": self.item_id,
            "pack_size": self.pack_size,
            "pay_qty": self.pay_qty,
            "free_qty": self.free_qty,
            "batch_no": self.batch_no,
            "expiry": normalize_expiry_db(self.expiry) if self.expiry else "",
            "rate": self.rate,
            "mrp": self.mrp,
            "discount": self.discount,
            "gst_percent": self.gst_percent,
            "hsn_code": self.hsn_code,
            "amount": self.amount,
            "taxable_amount": self.taxable_amount,
            "gst_amount": self.gst_amount,
            "cgst_amount": self.cgst_amount,
            "sgst_amount": self.sgst_amount,
            "igst_amount": self.igst_amount,
            "purchase_rate": self.purchase_rate,
            "net_rate": self.net_rate,
            "pp": self.pp,
        }
        if self.batch_id is not None:
            d["batch_id"] = self.batch_id
        return d



class _ItemPurchaseHistoryDialog(QDialog):
    """Modal dialog displaying recent purchase history for a selected item, matching Pharma-WINNER."""

    def __init__(self, parent: QWidget | None = None, *, item_id: int, item_name: str):
        super().__init__(parent)
        self.setWindowTitle(f"Item Purchase History [ {item_name} ]")
        self.setMinimumWidth(840)
        self.setMinimumHeight(400)
        self.resize(890, 440)
        self.setModal(True)

        self.selected_batch: dict | None = None
        self._history_data: list[dict] = []

        self.setStyleSheet(
            "QDialog { background-color: #f0f2f5; }"
            "QLabel { color: #111827; font-family: 'Segoe UI'; font-size: 13px; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # Table matching Image 3: Tran.No, Tran.Date, Tran.Type, BatchNo, PayQty, FreeQty, MRP, Rate, DiscAmt, Supplier
        self.table = QTableWidget()
        self.table.setColumnCount(10)
        self.table.setHorizontalHeaderLabels([
            "Tran.No", "Tran.Date", "Tran.Type", "BatchNo", "PayQty", "FreeQty",
            "MRP", "Rate", "DiscAmt", "Supplier"
        ])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(True)
        self.table.setAlternatingRowColors(True)

        # Pharma-WINNER styling: yellow/cream alternating rows, dark blue selection
        self.table.setStyleSheet(
            "QTableWidget {"
            "  background-color: #ffffff; color: #000000;"
            "  gridline-color: #cccccc; border: 1px solid #7eaadb;"
            "  alternate-background-color: #ffffeb; font-family: 'Segoe UI'; font-size: 12px;"
            "}"
            "QTableWidget::item:selected {"
            "  background-color: #0055aa; color: #ffffff;"
            "}"
            "QHeaderView::section {"
            "  background-color: #e2e8f0; color: #0f172a;"
            "  font-weight: bold; font-size: 12px; font-family: 'Segoe UI';"
            "  border: 1px solid #cbd5e1; padding: 4px;"
            "}"
        )

        hv = self.table.horizontalHeader()
        hv.setStretchLastSection(True)
        self.table.setColumnWidth(0, 75)   # Tran.No
        self.table.setColumnWidth(1, 95)   # Tran.Date
        self.table.setColumnWidth(2, 105)  # Tran.Type
        self.table.setColumnWidth(3, 105)  # BatchNo
        self.table.setColumnWidth(4, 65)   # PayQty
        self.table.setColumnWidth(5, 65)   # FreeQty
        self.table.setColumnWidth(6, 75)   # MRP
        self.table.setColumnWidth(7, 80)   # Rate
        self.table.setColumnWidth(8, 70)   # DiscAmt
        # Column 9 (Supplier) stretches

        layout.addWidget(self.table, 1)

        # Bottom bar with Ok button
        bottom_bar = QHBoxLayout()
        bottom_bar.setContentsMargins(0, 0, 0, 0)
        bottom_bar.addStretch()

        self.ok_btn = QPushButton("Ok")
        self.ok_btn.setFixedSize(80, 26)
        self.ok_btn.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #dbe7f5); border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; font-size: 12px; font-weight: bold; } QPushButton:hover { background: #cde2f8; } QPushButton:focus { border: 2px solid #0055aa; }"
        )
        self.ok_btn.clicked.connect(self._on_ok_clicked)
        bottom_bar.addWidget(self.ok_btn)
        layout.addLayout(bottom_bar)

        self.table.itemDoubleClicked.connect(self._on_double_clicked)

        self._load_data(item_id)
        self.ok_btn.setFocus()

    def _load_data(self, item_id: int):
        rows = PurchaseDAO.get_item_purchase_history(item_id)
        self._history_data = rows
        self.table.setRowCount(len(rows))
        for row_idx, r in enumerate(rows):
            # Tran.No - Supplier Invoice/Transaction number (fallback to voucher no or invoice id)
            raw_inv_no = str(r.get("invoice_no") or "").strip()
            raw_vno = str(r.get("voucher_no") or "").strip()
            vno_disp = raw_inv_no if raw_inv_no else (_display_voucher_no(raw_vno) if raw_vno else str(r.get("invoice_id") or ""))
            item_vno = QTableWidgetItem(vno_disp)
            item_vno.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            self.table.setItem(row_idx, 0, item_vno)

            # Tran.Date (DD-MM-YYYY) - Supplier Invoice date (fallback to voucher date)
            raw_inv_date = str(r.get("invoice_date") or "").strip()
            raw_vno_date = str(r.get("voucher_date") or "").strip()
            raw_date = raw_inv_date if raw_inv_date else raw_vno_date
            date_disp = ""
            if raw_date:
                try:
                    d_obj = datetime.strptime(raw_date[:10], "%Y-%m-%d")
                    date_disp = d_obj.strftime("%d-%m-%Y")
                except Exception:
                    date_disp = raw_date
            item_date = QTableWidgetItem(date_disp)
            item_date.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            self.table.setItem(row_idx, 1, item_date)

            # Tran.Type
            ptype = str(r.get("purchase_type") or "Credit").strip()
            type_disp = f"{ptype} Invoice" if not ptype.lower().endswith("invoice") else ptype
            item_type = QTableWidgetItem(type_disp)
            item_type.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            self.table.setItem(row_idx, 2, item_type)

            # BatchNo
            item_batch = QTableWidgetItem(str(r.get("batch_no") or ""))
            item_batch.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            self.table.setItem(row_idx, 3, item_batch)

            # PayQty
            pay_q = float(r.get("pay_qty") or 0.0)
            pay_disp = f"{int(pay_q)}" if pay_q == int(pay_q) else f"{pay_q:.2f}"
            item_pay = QTableWidgetItem(pay_disp)
            item_pay.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row_idx, 4, item_pay)

            # FreeQty
            free_q = float(r.get("free_qty") or 0.0)
            free_disp = f"{int(free_q)}" if free_q == int(free_q) else f"{free_q:.2f}"
            item_free = QTableWidgetItem(free_disp)
            item_free.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row_idx, 5, item_free)

            # MRP
            mrp_v = float(r.get("mrp") or 0.0)
            item_mrp = QTableWidgetItem(f"{mrp_v:.2f}")
            item_mrp.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row_idx, 6, item_mrp)

            # Rate
            rate_v = float(r.get("rate") or 0.0)
            item_rate = QTableWidgetItem(f"{rate_v:.2f}")
            item_rate.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row_idx, 7, item_rate)

            # DiscAmt
            disc_v = float(r.get("discount") or 0.0)
            item_disc = QTableWidgetItem(f"{disc_v:.2f}")
            item_disc.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row_idx, 8, item_disc)

            # Supplier
            sup_name = str(r.get("supplier_name") or "")
            item_sup = QTableWidgetItem(sup_name)
            item_sup.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            self.table.setItem(row_idx, 9, item_sup)

        if len(rows) > 0:
            self.table.selectRow(0)

    def _on_ok_clicked(self):
        curr_row = self.table.currentRow()
        if 0 <= curr_row < len(getattr(self, "_history_data", [])):
            self.selected_batch = self._history_data[curr_row]
        self.accept()

    def _on_double_clicked(self, item):
        self._on_ok_clicked()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._on_ok_clicked()
            return
        elif event.key() == Qt.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(event)

class _ItemEntryBar(QWidget):
    """Entry bar for adding a single item to the invoice on a single horizontal row."""

    _PROP_WEIGHTS = {
        "item_combo": 24,
        "pack_edit": 5,
        "pay_qty_edit": 6,
        "free_qty_edit": 5,
        "batch_edit": 14,
        "expiry_edit": 11,
        "rate_edit": 9,
        "mrp_edit": 9,
        "discount_edit": 6,
        "gst_edit": 5,
    }
    _FLOORS = {
        "item_combo": 200,
        "pack_edit": 50,
        "pay_qty_edit": 54,
        "free_qty_edit": 46,
        "batch_edit": 110,
        "expiry_edit": 125,
        "rate_edit": 76,
        "mrp_edit": 76,
        "discount_edit": 58,
        "gst_edit": 48,
    }
    _CAPS = {
        "item_combo": 420,
        "pack_edit": 90,
        "pay_qty_edit": 100,
        "free_qty_edit": 85,
        "batch_edit": 220,
        "expiry_edit": 145,
        "rate_edit": 135,
        "mrp_edit": 135,
        "discount_edit": 100,
        "gst_edit": 85,
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self._entry_labels: list[QLabel] = []
        self._selected_batch_no: str = ""
        self._selected_batch_id: int | None = None
        self._selected_batch_data: dict | None = None
        self.get_invoice_date_fn = None
        self._in_refit = False

        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(2, 2, 2, 2)
        main_layout.setSpacing(4)
        self.setFixedHeight(34)

        # Controls creation
        self.item_combo = SearchableComboBox(
            placeholder="Type item name...",
            max_visible=9,
            max_height=270,
            max_width=420,
            min_width=200,
            allow_width_expansion=True,
            prefix_only=True,
        )
        self.item_combo.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.item_combo.setMinimumWidth(200)
        self.item_combo.setMaximumWidth(420)
        self.item_combo.setFixedHeight(30)
        self.item_combo.setToolTip("Search and select medicine / item")

        self.pack_edit = _make_entry_edit("Pack", min_width=50)
        self.pack_edit.setReadOnly(True)
        self.pack_edit.setFocusPolicy(Qt.NoFocus)
        self.pack_edit.setAlignment(Qt.AlignCenter)
        self.pack_edit.setFixedHeight(30)
        self.pack_edit.setToolTip("Pack size (auto-filled)")

        self.pay_qty_edit = _make_entry_edit("0", min_width=55)
        self.pay_qty_edit.setFixedHeight(30)
        self.pay_qty_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.pay_qty_edit.setToolTip("Payable Quantity")

        self.free_qty_edit = _make_entry_edit("0", min_width=46)
        self.free_qty_edit.setFixedHeight(30)
        self.free_qty_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.free_qty_edit.setToolTip("Free Quantity")

        self.batch_edit = BatchLineEdit("Batch", min_width=115)
        self.batch_edit.setFixedHeight(30)
        self.batch_edit.batch_selected.connect(self._on_saved_batch_selected)
        self.batch_edit.textChanged.connect(self._on_batch_text_changed)

        self.expiry_edit = ExpiryDateEdit(width=120)
        self.expiry_edit.setFixedHeight(30)

        self.rate_edit = _make_entry_edit("0.00", min_width=76)
        self.rate_edit.setFixedHeight(30)
        self.rate_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.rate_edit.setToolTip("Purchase Rate")

        self.mrp_edit = _make_entry_edit("0.00", min_width=80)
        self.mrp_edit.setFixedHeight(30)
        self.mrp_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.mrp_edit.setToolTip("MRP")

        self.discount_edit = _make_entry_edit("0.00", min_width=58)
        self.discount_edit.setFixedHeight(30)
        self.discount_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.discount_edit.setToolTip("Discount (%)")

        self.gst_edit = _make_entry_edit("0", min_width=48)
        self.gst_edit.setReadOnly(True)
        self.gst_edit.setFocusPolicy(Qt.NoFocus)
        self.gst_edit.setAlignment(Qt.AlignCenter)
        self.gst_edit.setFixedHeight(30)
        self.gst_edit.setToolTip("GST (%)")

        self.btn_item_edit = QPushButton("Edit")
        self.btn_item_edit.setFixedSize(36, 26)
        self.btn_item_edit.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #dbe7f5); border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; font-size: 11px; font-weight: bold; padding: 1px 4px; } QPushButton:hover { background: #cde2f8; }"
        )
        self.btn_item_edit.setToolTip("Edit selected item master")
        self.btn_item_edit.setFocusPolicy(Qt.NoFocus)
        self.btn_item_edit.clicked.connect(self._on_edit_item)

        self.btn_item_hist = QPushButton("Hist")
        self.btn_item_hist.setFixedSize(36, 26)
        self.btn_item_hist.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #dbe7f5); border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; font-size: 11px; font-weight: bold; padding: 1px 4px; } QPushButton:hover { background: #cde2f8; }"
        )
        self.btn_item_hist.setToolTip("View item purchase history")
        self.btn_item_hist.setFocusPolicy(Qt.NoFocus)
        self.btn_item_hist.clicked.connect(self._on_item_hist)

        self.add_btn = QPushButton("+ Add Item")
        self.add_btn.setStyleSheet(_btn_add_item_style())
        self.add_btn.setFixedSize(86, 30)
        self.add_btn.setToolTip("Add item to invoice (Enter)")

        # Single horizontal row layout with responsive redistribution:
        # Item | Pack | Qty | Free | Batch | Exp | Rate | MRP | Disc | GST | + Add Item
        self.row_layout = main_layout
        self.row1_layout = main_layout  # alias for backward compatibility

        item_field = self._item_field()
        main_layout.addWidget(item_field, 24)
        main_layout.addWidget(self._field("Pack", self.pack_edit, stretch=1), 5)
        main_layout.addWidget(self._field("Qty", self.pay_qty_edit, stretch=1), 6)
        main_layout.addWidget(self._field("Free", self.free_qty_edit, stretch=1), 5)
        main_layout.addWidget(self._field("Batch", self.batch_edit, stretch=1), 14)
        main_layout.addWidget(self._field("Exp", self.expiry_edit, stretch=1), 11)
        main_layout.addWidget(self._field("Rate", self.rate_edit, stretch=1), 9)
        main_layout.addWidget(self._field("MRP", self.mrp_edit, stretch=1), 9)
        main_layout.addWidget(self._field("Disc", self.discount_edit, stretch=1), 6)
        main_layout.addWidget(self._field("GST", self.gst_edit, stretch=1), 5)
        main_layout.addWidget(self.add_btn, 0)

        self._refit_to_bar()

        # Set logical tab traversal
        safe_set_tab_order(self.item_combo, self.pay_qty_edit)
        safe_set_tab_order(self.pay_qty_edit, self.free_qty_edit)
        safe_set_tab_order(self.free_qty_edit, self.batch_edit)
        safe_set_tab_order(self.batch_edit, self.expiry_edit)
        safe_set_tab_order(self.expiry_edit, self.rate_edit)
        safe_set_tab_order(self.rate_edit, self.mrp_edit)
        safe_set_tab_order(self.mrp_edit, self.discount_edit)
        safe_set_tab_order(self.discount_edit, self.add_btn)

        self._opening_new_item = False
        if self.item_combo.lineEdit() is not None:
            self.item_combo.lineEdit().installEventFilter(self)
        self.item_combo.installEventFilter(self)

        self._load_items()

    def eventFilter(self, watched, event) -> bool:
        combo = getattr(self, "item_combo", None)
        if combo is not None:
            line = combo.lineEdit()
            if (watched is combo or (line is not None and watched is line)) and event.type() == QEvent.KeyPress:
                if event.key() == Qt.Key.Key_Tab and not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                    return self._on_item_field_tab_pressed()
        return super().eventFilter(watched, event)

    def _on_item_field_tab_pressed(self) -> bool:
        """Handle Tab key in item field:
        - If empty or spaces: ignore (allow normal tab traversal).
        - If matches an existing item: select it and advance to pay_qty.
        - If new item: open the existing New Item dialog from Item Master.
        """
        if getattr(self, "_opening_new_item", False):
            return True

        line = self.item_combo.lineEdit()
        raw_text = line.text() if line is not None else self.item_combo.currentText()
        text = raw_text.strip()
        placeholder = getattr(self.item_combo, "_placeholder", "")

        # Ignore empty input and prevent unnecessary popup openings when input contains only spaces
        if not text or text == placeholder:
            return False

        popup = self.item_combo.completer().popup() if self.item_combo.completer() else None

        def _commit_existing(item_id: int) -> bool:
            if popup and popup.isVisible():
                popup.hide()
            if self.item_combo.findData(item_id) < 0:
                self._load_items()
            self.item_combo.set_selected_id(item_id)
            inv_dialog = self.window()
            if hasattr(inv_dialog, "_on_item_changed"):
                inv_dialog._on_item_changed(self.item_combo.currentIndex())
            self.pay_qty_edit.setFocus()
            self.pay_qty_edit.selectAll()
            return True

        # 1. If completer popup has an active valid selection, activate it
        if popup and popup.isVisible():
            cur_idx = popup.currentIndex()
            if cur_idx.isValid() and cur_idx.data(Qt.UserRole) is not None:
                self.item_combo._on_completer_index_activated(cur_idx)
                popup.hide()
                inv_dialog = self.window()
                if hasattr(inv_dialog, "_on_item_changed"):
                    inv_dialog._on_item_changed(self.item_combo.currentIndex())
                self.pay_qty_edit.setFocus()
                self.pay_qty_edit.selectAll()
                return True

        # 2. Check if currentData() is already selected and its text matches
        curr_id = self.item_combo.currentData()
        if curr_id is not None:
            curr_text = self.item_combo.currentText().strip()
            if curr_text.casefold() == text.casefold():
                return _commit_existing(curr_id)

        # 3. Check if text matches an unambiguous existing item in item_combo
        match_idx = self.item_combo._find_matching_index(text)
        if match_idx >= 0 and self.item_combo.itemData(match_idx) is not None:
            return _commit_existing(self.item_combo.itemData(match_idx))

        if self.item_combo._is_ambiguous_text(text):
            self.item_combo._on_text_edited(text)
            return True

        # 4. Check if text matches item(s) in database
        db_matches = ItemDAO.find_all_by_name(text)
        if len(db_matches) == 1:
            return _commit_existing(db_matches[0]["id"])
        if len(db_matches) > 1:
            self.item_combo._on_text_edited(text)
            return True

        # 5. Check if text unambiguously matches exactly one item in items_data
        clean_text = text.casefold()
        if getattr(self.item_combo, "_prefix_only", False):
            matches = [
                it for it in getattr(self.item_combo, "_items_data", [])
                if (it[1] is not None or not it[0].startswith("--"))
                and (it[0].strip().casefold().startswith(clean_text) or it[2].strip().casefold().startswith(clean_text))
            ]
        else:
            matches = [
                it for it in getattr(self.item_combo, "_items_data", [])
                if (it[1] is not None or not it[0].startswith("--"))
                and (clean_text in it[0].casefold() or clean_text in it[2].casefold())
            ]
        if len(matches) == 1:
            cand_idx = matches[0][3] if len(matches[0]) >= 4 else self.item_combo._find_matching_index(matches[0][0])
            if cand_idx >= 0 and self.item_combo.itemData(cand_idx) is not None:
                return _commit_existing(self.item_combo.itemData(cand_idx))
        if len(matches) > 1 and popup and popup.isVisible():
            return True

        # 6. Item does NOT exist in Item Master: open New Item popup
        if popup and popup.isVisible():
            popup.hide()

        self._open_new_item_popup(text)
        return True

    def _open_new_item_popup(self, item_name: str) -> None:
        self._opening_new_item = True
        self.item_combo._block_filter = True
        try:
            parent_window = self.window() if self.window() is not None else self
            _base_name, unit_hint = ItemDAO.parse_name_and_unit(item_name)
            dlg = _ItemDialog(parent_window, initial_name=item_name, initial_unit=unit_hint)
            self._last_new_item_dialog = dlg
            dlg.exec()

            if dlg.was_saved:
                new_item_id = dlg.saved_item_id
                self._load_items()
                if new_item_id is not None:
                    self.item_combo.set_selected_id(new_item_id)
                    inv_dialog = self.window()
                    if hasattr(inv_dialog, "_on_item_changed"):
                        inv_dialog._on_item_changed(self.item_combo.currentIndex())
                self.pay_qty_edit.setFocus()
                self.pay_qty_edit.selectAll()
            else:
                line = self.item_combo.lineEdit()
                if line is not None:
                    line.setText(item_name)
                    line.selectAll()
                    line.setFocus()
        finally:
            self.item_combo._block_filter = False
            self._opening_new_item = False

    def set_batch_fields_readonly(self, ro: bool):
        self.expiry_edit.setReadOnly(ro)
        self.rate_edit.setReadOnly(ro)
        self.mrp_edit.setReadOnly(ro)

    def _on_batch_text_changed(self, text: str):
        curr_saved = getattr(self, "_selected_batch_no", "")
        clean = text.strip()
        if curr_saved and clean.casefold() != curr_saved.casefold():
            self._selected_batch_no = ""
            self._selected_batch_id = None
            self._selected_batch_data = None
            self.expiry_edit.clear()
            self.set_batch_fields_readonly(False)

    def _item_field(self) -> QWidget:
        container = QWidget()
        container.setMinimumWidth(260)
        h = QHBoxLayout(container)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(2)
        lbl = QLabel("Item")
        lbl.setFont(QFont("Segoe UI", 9, QFont.Bold))
        lbl.setStyleSheet(f"color: {_TEXT}; font-size: 11px; font-weight: bold; font-family: 'Segoe UI'; margin: 0; padding: 0; background: transparent;")
        self._entry_labels.append(lbl)
        h.addWidget(lbl)
        h.addWidget(self.item_combo, 1)
        h.addWidget(self.btn_item_edit)
        h.addWidget(self.btn_item_hist)
        return container

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refit_to_bar()

    def _refit_to_bar(self) -> None:
        """Share full bar width proportionally across controls with left labels intact."""
        if getattr(self, "_in_refit", False) or self.layout() is None or self.width() <= 0:
            return
        self._in_refit = True
        try:
            fields = {
                "item_combo": self.item_combo,
                "pack_edit": self.pack_edit,
                "pay_qty_edit": self.pay_qty_edit,
                "free_qty_edit": self.free_qty_edit,
                "batch_edit": self.batch_edit,
                "expiry_edit": self.expiry_edit,
                "rate_edit": self.rate_edit,
                "mrp_edit": self.mrp_edit,
                "discount_edit": self.discount_edit,
                "gst_edit": self.gst_edit,
            }
            layout = self.layout()
            margins = layout.contentsMargins()
            spent = (
                margins.left()
                + margins.right()
                + layout.spacing() * max(layout.count() - 1, 0)
                + self.add_btn.width()
                + self.btn_item_edit.width()
                + self.btn_item_hist.width()
                + 8   # _item_field inner padding
                + 36  # 9 * 4px (_field containers)
            )
            for lbl in self._entry_labels:
                spent += lbl.sizeHint().width()
            room = max(sum(self._FLOORS.values()), self.width() - spent)
            names = list(fields)
            total_w = sum(self._PROP_WEIGHTS[n] for n in names) or 1
            widths = dict(self._FLOORS)
            surplus = max(0, room - sum(self._FLOORS.values()))
            targets = {
                n: max(self._FLOORS[n], min(self._CAPS[n], round(room * self._PROP_WEIGHTS[n] / total_w)))
                for n in names
            }
            want = {n: max(0, targets[n] - widths[n]) for n in names}
            total_want = sum(want.values())
            if surplus > 0 and total_want > 0:
                give = min(surplus, total_want)
                handed = 0
                for n in names:
                    share = give * want[n] // total_want
                    widths[n] += share
                    handed += share
                rem = give - handed
                for n in ("batch_edit", "rate_edit", "mrp_edit", "expiry_edit", "item_combo"):
                    if rem <= 0:
                        break
                    if want[n] > 0:
                        widths[n] += 1
                        rem -= 1
                surplus -= give
            if surplus > 0:
                headroom = {n: max(0, self._CAPS[n] - widths[n]) for n in names}
                total_hr = sum(headroom.values())
                if total_hr > 0:
                    give = min(surplus, total_hr)
                    handed = 0
                    for n in names:
                        share = give * headroom[n] // total_hr
                        widths[n] += share
                        handed += share
                    widths["item_combo"] += give - handed
                    surplus -= give
            if surplus > 0:
                spill = ("batch_edit", "rate_edit", "mrp_edit", "expiry_edit")
                each = surplus // len(spill)
                rem = surplus % len(spill)
                for i, n in enumerate(spill):
                    widths[n] += each + (1 if i < rem else 0)
            for n, w in fields.items():
                px = widths[n]
                if n == "item_combo":
                    # Let item_combo take container stretch cleanly without clipping its dropdown arrow behind Edit
                    w.setMinimumWidth(min(px, 200))
                    w.setMaximumWidth(px)
                    item_lbl_w = self._entry_labels[0].sizeHint().width() if self._entry_labels else 28
                    container_w = px + item_lbl_w + self.btn_item_edit.width() + self.btn_item_hist.width() + 8
                    w.parentWidget().setMinimumWidth(container_w)
                    w.parentWidget().setMaximumWidth(container_w)
                else:
                    w.setMinimumWidth(px)
                    w.setMaximumWidth(px)
                    lbl_w = w.parentWidget().layout().itemAt(0).widget().sizeHint().width()
                    w.parentWidget().setMinimumWidth(px + lbl_w + 4)
                    w.parentWidget().setMaximumWidth(px + lbl_w + 4)
        finally:
            self._in_refit = False

    def _on_edit_item(self):
        iid = self.item_combo.currentData()
        if not iid:
            QMessageBox.information(self, "Edit Item", "Please select an item first.")
            return
        try:
            full_item = ItemDAO.get_by_id(iid)
            if not full_item:
                QMessageBox.warning(self, "Edit Item", "Could not load item data.")
                return
            from screens.item_master import _ItemDialog
            parent_window = self.window() if self.window() is not None else self
            dlg = _ItemDialog(parent_window, item=full_item)
            if dlg.exec():
                self._load_items()
                idx = self.item_combo.findData(iid)
                if idx >= 0:
                    self.item_combo.setCurrentIndex(idx)
                    inv_dialog = self.window()
                    if hasattr(inv_dialog, "_on_item_changed"):
                        inv_dialog._on_item_changed(idx)
        except Exception as exc:
            QMessageBox.warning(self, "Edit Item", f"Could not edit item: {exc}")

    def _on_item_hist(self):
        iid = self.item_combo.currentData()
        if not iid:
            QMessageBox.information(self, "Item History", "Please select an item first.")
            return
        item_text = self.item_combo.currentText().strip()
        parent_window = self.window() if self.window() is not None else self
        dlg = _ItemPurchaseHistoryDialog(parent_window, item_id=iid, item_name=item_text)
        dlg.exec()
        if dlg.selected_batch:
            b = dlg.selected_batch
            bno = (b.get("batch_no") or "").strip()
            if bno:
                self.batch_edit.setText(bno)
            exp = (b.get("expiry") or "").strip()
            if exp:
                try:
                    if len(exp) >= 10 and "-" in exp:
                        d = datetime.strptime(exp[:10], "%Y-%m-%d")
                        exp_fmt = d.strftime("%d-%m-%Y")
                    else:
                        exp_fmt = exp
                    self.expiry_edit.setText(exp_fmt)
                except Exception:
                    self.expiry_edit.setText(exp)
            rate_val = float(b.get("rate") or 0.0)
            if rate_val > 0:
                self.rate_edit.setText(f"{rate_val:.2f}")
            mrp_val = float(b.get("mrp") or 0.0)
            if mrp_val > 0:
                self.mrp_edit.setText(f"{mrp_val:.2f}")

    def _field(self, label_text: str, widget: QWidget, label_width: int | None = None, stretch: int = 0) -> QWidget:
        container = QWidget()
        h = QHBoxLayout(container)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(2)
        lbl = QLabel(label_text)
        lbl.setFont(QFont("Segoe UI", 9, QFont.Bold))
        lbl.setStyleSheet(f"color: {_TEXT}; font-size: 11px; font-weight: bold; font-family: 'Segoe UI'; margin: 0; padding: 0; background: transparent;")
        if label_width:
            lbl.setFixedWidth(label_width)
        self._entry_labels.append(lbl)
        h.addWidget(lbl)
        h.addWidget(widget, stretch)
        return container

    def get_invoice_date(self) -> date:
        if callable(getattr(self, "get_invoice_date_fn", None)):
            try:
                return self.get_invoice_date_fn()
            except Exception:
                pass
        return date.today()

    def _on_saved_batch_selected(self, data: dict):
        if not data:
            return
        bno = (data.get("batch_no") or "").strip()
        raw_exp = data.get("expiry")
        exp_d = parse_expiry_to_date(raw_exp)
        inv_d = self.get_invoice_date()

        if exp_d and inv_d and exp_d < inv_d:
            exp_disp = format_expiry_display(exp_d)
            inv_disp = inv_d.strftime("%d-%m-%Y")
            QMessageBox.warning(
                self,
                "Expired Batch",
                f"Batch '{bno}' is expired ({exp_disp}) on invoice date ({inv_disp}).\n\n"
                f"Expired batches cannot be entered in a new purchase invoice.\n"
                f"Please enter a new batch number and valid expiry date.",
            )
            self.batch_edit.clear()
            self.expiry_edit.clear()
            self._selected_batch_no = ""
            self._selected_batch_id = None
            self._selected_batch_data = None
            self.set_batch_fields_readonly(False)
            return

        self._selected_batch_no = bno
        self._selected_batch_id = data.get("id") or data.get("batch_id")
        self._selected_batch_data = data
        if bno:
            self.batch_edit.setText(bno)
        if raw_exp:
            self.expiry_edit.setText(format_expiry_display(raw_exp))
        else:
            self.expiry_edit.clear()
        if data.get("rate") is not None and float(data.get("rate") or 0.0) > 0:
            self.rate_edit.setText(f"{float(data['rate']):.2f}")
        if data.get("mrp") is not None and float(data.get("mrp") or 0.0) > 0:
            self.mrp_edit.setText(f"{float(data['mrp']):.2f}")
        if data.get("pack_size"):
            self.pack_edit.setText(str(data["pack_size"]).strip())
        if data.get("gst_percent") is not None and float(data.get("gst_percent") or 0.0) >= 0:
            self.gst_edit.setText(f"{float(data['gst_percent']):g}")
        self.set_batch_fields_readonly(True)

    def _load_items(self):
        try:
            items = ItemDAO.get_all()
        except Exception:
            items = []
        list_items = []
        seen_ids = set()
        for it in items:
            item_id = it.get("id")
            if item_id is None or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            uname = (it.get("unit_name") or "").strip()
            name_display = f"{it['item_name']} ({uname})" if uname else it["item_name"]
            list_items.append((name_display, item_id))
        self.item_combo.populate(list_items)

    def clear(self):
        self._selected_batch_no = ""
        self._selected_batch_id = None
        self._selected_batch_data = None
        self.item_combo.clear_selection()
        self.pack_edit.clear()
        self.pay_qty_edit.clear()
        self.free_qty_edit.clear()
        self.batch_edit.clear()
        self.batch_edit.set_batches([])
        self.expiry_edit.clear()
        self.rate_edit.clear()
        self.mrp_edit.clear()
        self.discount_edit.clear()
        self.gst_edit.clear()
        self.set_batch_fields_readonly(False)

    def refresh_theme(self, p: dict | None = None):
        p = p or palette()
        self.item_combo.refresh_theme(p)
        self.batch_edit.refresh_theme(p)
        self.expiry_edit.refresh_theme(p)
        edit_st = _entry_edit_style(p)
        for w in (self.pack_edit,
                  self.pay_qty_edit, self.free_qty_edit, self.rate_edit,
                  self.mrp_edit, self.discount_edit, self.gst_edit):
            w.setStyleSheet(edit_st)
        self.add_btn.setStyleSheet(_btn_add_item_style(p))
        lbl_st = f"color: {p['text']}; font-size: 12px; font-weight: bold; font-family: 'Segoe UI'; background: transparent;"
        for lbl in self._entry_labels:
            lbl.setStyleSheet(lbl_st)

    def get_current_item_data(self) -> dict | None:
        item_id = self.item_combo.currentData()
        if item_id is None:
            return None
        item_full = ItemDAO.get_by_id(item_id)
        if not item_full:
            return None
        item_name = item_full.get("item_name") or self.item_combo.currentText()
        expiry_val = self.expiry_edit.iso_date() or self.expiry_edit.text().strip()
        return {
            "item_id": item_id,
            "item_name": item_name,
            "pack_size": self.pack_edit.text().strip() or item_full.get("pack_size", ""),
            "pay_qty": _safe_float(self.pay_qty_edit.text()),
            "free_qty": _safe_float(self.free_qty_edit.text()),
            "batch_no": self.batch_edit.text().strip(),
            "batch_id": getattr(self, "_selected_batch_id", None),
            "expiry": expiry_val,
            "rate": _safe_float(self.rate_edit.text()),
            "mrp": _safe_float(self.mrp_edit.text()),
            "discount": _safe_float(self.discount_edit.text()),
            "gst_percent": _safe_float(self.gst_edit.text()),
            "hsn_code": normalize_hsn_code(item_full.get("hsn_code", "")),
            "item_full": item_full,
        }


class _InvoiceDialog(QDialog):
    """Modal dialog for entering / editing a purchase invoice."""

    def __init__(self, parent: QWidget | None = None, *, invoice: dict | None = None):
        super().__init__(parent)
        self._invoice = invoice
        self._loaded_version: int | None = (
            int(invoice.get("version") or 1) if invoice else None
        )
        self._saved = False
        self._item_rows: list[_InvoiceItemRow] = []
        self._debit_note_settlements: list[dict] = []
        self._suppliers_by_id: dict[int, dict] = {}
        self._loaded_legacy_unsplit: bool = False
        self._hdr_disc_applied: bool = False

        self.setWindowTitle("Edit Purchase Invoice" if invoice else "New Purchase Invoice")
        self.setMinimumWidth(1024)
        self.setMinimumHeight(620)
        self.setModal(True)

        from PySide6.QtWidgets import QApplication
        screen = QApplication.primaryScreen()
        if screen:
            sg = screen.availableGeometry()
            w = int(sg.width() * 0.90)
            h = int(sg.height() * 0.85)
            self.resize(min(sg.width(), max(w, 1024)), min(sg.height(), max(h, 620)))
            self.move(
                sg.x() + (sg.width() - self.width()) // 2,
                sg.y() + (sg.height() - self.height()) // 2,
            )

        self.setStyleSheet(
            f"QDialog {{ background-color: {_DARK_BG}; }}"
            f"QLabel {{ {_LABEL_STYLE} }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Cyan Blue Header Strip (#00c0fe)
        self._build_header_strip(root)

        # 2. Top area: Header form + item entry
        top = QWidget()
        top_layout = QVBoxLayout(top)
        top_layout.setContentsMargins(8, 6, 8, 2)
        top_layout.setSpacing(4)

        # Header fields
        self._build_header(top_layout)

        # Item entry bar
        self._entry_bar = _ItemEntryBar(self)
        self._entry_bar.get_invoice_date_fn = self.get_invoice_date
        self.btn_item_edit = self._entry_bar.btn_item_edit
        self.btn_item_hist = self._entry_bar.btn_item_hist
        top_layout.addWidget(self._entry_bar)

        root.addWidget(top)

        # 3. Item table (17 columns with #)
        self._build_item_table()
        root.addWidget(self._table_group, 1)

        # 4. Totals + action buttons (combined footer)
        self._build_totals()
        root.addWidget(self._totals_widget)

        # Wire entry bar add button
        self._entry_bar.item_combo.currentIndexChanged.connect(self._on_item_changed)
        self._entry_bar.rate_edit.textChanged.connect(self._recalc_current_line)
        self._entry_bar.mrp_edit.textChanged.connect(self._recalc_current_line)
        self._entry_bar.discount_edit.textChanged.connect(self._recalc_current_line)
        self._entry_bar.gst_edit.textChanged.connect(self._recalc_current_line)
        self._entry_bar.pay_qty_edit.textChanged.connect(self._recalc_current_line)
        self._entry_bar.free_qty_edit.textChanged.connect(self._recalc_current_line)

        # Wire add button inside entry bar
        if hasattr(self._entry_bar, "add_btn"):
            self._entry_bar.add_btn.clicked.connect(self._on_add_item)
        else:
            for child in self._entry_bar.findChildren(QPushButton):
                if "+ Add" in child.text():
                    child.clicked.connect(self._on_add_item)
                    break
        self._entry_bar.discount_edit.returnPressed.connect(self._on_add_item)
        self._entry_bar.gst_edit.returnPressed.connect(self._on_add_item)

        self._set_voucher_no()
        self._set_current_datetime()

        # Wire totals auto-recalc for all modes (new + edit)
        self._wire_totals_recalc()

        if self._invoice:
            self._populate_invoice(invoice)
        else:
            self._recalc_totals()
        subscribe_active_fy(self, self.refresh_active_financial_year)

        dlg_ref = weakref.ref(self)

        def _on_profile_changed() -> None:
            dlg = dlg_ref()
            if dlg is not None:
                if dlg._item_rows:
                    dlg._recalculate_all_row_gst()
                else:
                    dlg._recalc_totals()

        self._shop_profile_cb = _on_profile_changed
        SettingsDAO.register_shop_profile_listener(_on_profile_changed)

        def _cleanup_profile_cb(*_args) -> None:
            SettingsDAO.unregister_shop_profile_listener(_on_profile_changed)

        self.destroyed.connect(_cleanup_profile_cb)

    def refresh_active_financial_year(self, fy: dict | None = None):
        if not getattr(self, "_invoice", None):
            self._set_voucher_no()

    # ------------------------------------------------------------------
    # Header Strip (Cyan #00c0fe)
    # ------------------------------------------------------------------

    def _build_header_strip(self, parent_layout: QVBoxLayout):
        strip = QWidget()
        strip.setFixedHeight(34)
        strip.setStyleSheet("background-color: #00c0fe; border-top-left-radius: 4px; border-top-right-radius: 4px;")
        layout = QHBoxLayout(strip)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(10)

        self._header_title_lbl = QLabel("Edit Invoice" if self._invoice else "New Invoice")
        self._header_title_lbl.setStyleSheet("color: #000000; font-size: 15px; font-weight: bold; font-family: 'Segoe UI'; background: transparent;")
        layout.addWidget(self._header_title_lbl)

        layout.addStretch(1)

        # Voucher No
        lbl_v = QLabel("Voucher No")
        lbl_v.setStyleSheet("color: #000000; font-size: 13px; font-weight: bold; font-family: 'Segoe UI'; background: transparent;")
        layout.addWidget(lbl_v)
        self.voucher_no_edit = QLineEdit()
        self.voucher_no_edit.setReadOnly(True)
        self.voucher_no_edit.setFixedSize(65, 24)
        self.voucher_no_edit.setAlignment(Qt.AlignCenter)
        self.voucher_no_edit.setStyleSheet("background: #ffffff; color: #000000; border: 1px solid #7eaadb; font-size: 13px; font-weight: bold;")
        layout.addWidget(self.voucher_no_edit)

        # Date
        lbl_d = QLabel("Date")
        lbl_d.setStyleSheet("color: #000000; font-size: 13px; font-weight: bold; font-family: 'Segoe UI'; background: transparent;")
        layout.addWidget(lbl_d)
        self.voucher_date = _make_date()
        self.voucher_date.setFixedSize(130, 24)
        layout.addWidget(self.voucher_date)

        # Time
        lbl_t = QLabel("Time")
        lbl_t.setStyleSheet("color: #000000; font-size: 13px; font-weight: bold; font-family: 'Segoe UI'; background: transparent;")
        layout.addWidget(lbl_t)
        self.voucher_time_edit = QLineEdit()
        self.voucher_time_edit.setFixedSize(80, 24)
        self.voucher_time_edit.setAlignment(Qt.AlignCenter)
        self.voucher_time_edit.setStyleSheet("background: #ffffff; color: #000000; border: 1px solid #7eaadb; font-size: 13px;")
        layout.addWidget(self.voucher_time_edit)

        parent_layout.addWidget(strip)

    # ------------------------------------------------------------------
    # Header Form
    # ------------------------------------------------------------------

    def _build_header(self, parent_layout: QVBoxLayout):
        grp = QGroupBox("Invoice Header")
        grp.setStyleSheet(_GROUP_BOX)
        form_layout = QHBoxLayout(grp)
        form_layout.setContentsMargins(10, 10, 10, 8)
        form_layout.setSpacing(24)

        # Standard label width definitions for clean alignment
        LBL_LEFT_W = 55
        LBL_MID_W = 75
        LBL_RIGHT_W = 75

        # Left Column: Type, Date
        left_col = QWidget()
        left_grid = QGridLayout(left_col)
        left_grid.setContentsMargins(0, 0, 0, 0)
        left_grid.setSpacing(6)

        lbl_type = self._lbl("Type :")
        lbl_type.setFixedWidth(LBL_LEFT_W)
        self.purchase_type_combo = _make_combo(max_visible=5, max_height=160)
        self.purchase_type_combo.addItems(["Credit", "Cash", "Credit Card"])
        self.purchase_type_combo.setFixedWidth(112)
        self.purchase_type_combo.currentTextChanged.connect(self._on_purchase_type_changed)
        left_grid.addWidget(lbl_type, 0, 0, Qt.AlignRight | Qt.AlignVCenter)
        left_grid.addWidget(self.purchase_type_combo, 0, 1, Qt.AlignLeft | Qt.AlignVCenter)

        lbl_date = self._lbl("Date :")
        lbl_date.setFixedWidth(LBL_LEFT_W)
        self.invoice_date = _make_date()
        self.invoice_date.setFixedWidth(130)
        self.invoice_date.dateChanged.connect(self._on_invoice_date_changed)
        left_grid.addWidget(lbl_date, 1, 0, Qt.AlignRight | Qt.AlignVCenter)
        left_grid.addWidget(self.invoice_date, 1, 1, Qt.AlignLeft | Qt.AlignVCenter)
        form_layout.addWidget(left_col)

        # Middle Column: Supplier, Edit, Balance, Invoice #, Inv Net Amt
        mid_col = QWidget()
        mid_grid = QGridLayout(mid_col)
        mid_grid.setContentsMargins(0, 0, 0, 0)
        mid_grid.setSpacing(6)

        lbl_sup = self._lbl("Supplier :")
        lbl_sup.setFixedWidth(LBL_MID_W)
        mid_grid.addWidget(lbl_sup, 0, 0, Qt.AlignRight | Qt.AlignVCenter)

        sup_row = QHBoxLayout()
        sup_row.setContentsMargins(0, 0, 0, 0)
        sup_row.setSpacing(4)
        self.supplier_combo = SearchableComboBox(
            placeholder="Type supplier name...",
            max_visible=9,
            max_height=270,
            max_width=270,
            min_width=210,
            allow_width_expansion=True,
        )
        self.supplier_combo.setFixedWidth(230)
        sup_row.addWidget(self.supplier_combo)

        self.btn_supplier_edit = QPushButton("Edit")
        self.btn_supplier_edit.setFixedSize(46, 26)
        self.btn_supplier_edit.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #dbe7f5); border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; font-size: 11px; font-weight: bold; padding: 1px 4px; } QPushButton:hover { background: #cde2f8; }"
        )
        self.btn_supplier_edit.setToolTip("Edit selected supplier master")
        self.btn_supplier_edit.setFocusPolicy(Qt.NoFocus)
        self.btn_supplier_edit.clicked.connect(self._on_edit_supplier)
        sup_row.addWidget(self.btn_supplier_edit)

        self.sup_bal_prefix = QLabel("(Balance=")
        self.sup_bal_prefix.setStyleSheet(f"color: {_TEXT}; font-size: 12px; font-weight: bold; background: transparent; padding: 0; margin: 0;")
        sup_row.addWidget(self.sup_bal_prefix)

        self.supplier_bal_label = QLabel("0.00")
        self.supplier_bal_label.setStyleSheet(f"color: {_TEXT}; font-size: 12px; font-weight: bold; background: transparent; padding: 0; margin: 0;")
        sup_row.addWidget(self.supplier_bal_label)

        self.sup_bal_suffix = QLabel(")")
        self.sup_bal_suffix.setStyleSheet(f"color: {_TEXT}; font-size: 12px; font-weight: bold; background: transparent; padding: 0; margin: 0;")
        sup_row.addWidget(self.sup_bal_suffix)

        sup_row.addStretch(1)
        mid_grid.addLayout(sup_row, 0, 1)

        # Row 1 of Middle: Invoice # and Inv Net Amt
        lbl_inv_no = self._lbl("Invoice # :")
        lbl_inv_no.setFixedWidth(LBL_MID_W)
        mid_grid.addWidget(lbl_inv_no, 1, 0, Qt.AlignRight | Qt.AlignVCenter)

        inv_row = QHBoxLayout()
        inv_row.setContentsMargins(0, 0, 0, 0)
        inv_row.setSpacing(6)

        self.invoice_no_edit = _make_edit(width=100)
        inv_row.addWidget(self.invoice_no_edit)

        lbl_inv_amt = self._lbl("Inv Net Amt :")
        lbl_inv_amt.setFixedWidth(95)
        inv_row.addWidget(lbl_inv_amt)
        self.inv_net_amt_edit = _make_edit("0.00", width=95)
        self.inv_net_amt_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        inv_row.addWidget(self.inv_net_amt_edit)
        inv_row.addStretch(1)

        mid_grid.addLayout(inv_row, 1, 1)
        form_layout.addWidget(mid_col, 1)

        # Right Column: Discount, Due Date
        right_col = QWidget()
        right_grid = QGridLayout(right_col)
        right_grid.setContentsMargins(0, 0, 0, 0)
        right_grid.setSpacing(6)

        lbl_disc = self._lbl("Discount :")
        lbl_disc.setFixedWidth(LBL_RIGHT_W)
        right_grid.addWidget(lbl_disc, 0, 0, Qt.AlignRight | Qt.AlignVCenter)

        disc_row = QHBoxLayout()
        disc_row.setContentsMargins(0, 0, 0, 0)
        disc_row.setSpacing(4)
        self.bill_disc_type_combo = _make_combo()
        self.bill_disc_type_combo.addItems(["Rs", "%"])
        self.bill_disc_type_combo.setFixedSize(65, 26)
        self.bill_disc_type_combo.setStyleSheet(
            f"QComboBox {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  padding: 1px 2px 1px 6px; font-size: 13px; font-weight: bold; font-family: 'Segoe UI';"
            f"}}"
            f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
            + combo_subcontrols(palette(), width=18)
        )
        disc_row.addWidget(self.bill_disc_type_combo)
        self.bill_discount_edit = _make_edit("0.00", width=80)
        self.bill_discount_edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.bill_discount_edit.textChanged.connect(self._sync_header_to_footer_disc)
        disc_row.addWidget(self.bill_discount_edit)
        right_grid.addLayout(disc_row, 0, 1, Qt.AlignLeft | Qt.AlignVCenter)

        lbl_due = self._lbl("Due Date :")
        lbl_due.setFixedWidth(LBL_RIGHT_W)
        right_grid.addWidget(lbl_due, 1, 0, Qt.AlignRight | Qt.AlignVCenter)
        self.due_date = _make_date(parent=self)
        self.due_date.setFixedWidth(130)
        right_grid.addWidget(self.due_date, 1, 1, Qt.AlignLeft | Qt.AlignVCenter)
        form_layout.addWidget(right_col)

        parent_layout.addWidget(grp)
        self._load_suppliers()

    def _on_edit_supplier(self):
        sid = self.supplier_combo.currentData()
        if not sid:
            QMessageBox.information(self, "Edit Supplier", "Please select a supplier first.")
            return
        try:
            from screens.supplier_master import _SupplierDialog
            full_sup = SupplierDAO.get_by_id(sid)
            dlg = _SupplierDialog(
                self,
                supplier=full_sup if isinstance(full_sup, dict) else None,
                supplier_id=sid,
            )
            if dlg.exec():
                self._load_suppliers()
                idx = self.supplier_combo.findData(sid)
                if idx >= 0:
                    self.supplier_combo.setCurrentIndex(idx)
                self._update_supplier_balance(sid)
                self._recalculate_all_row_gst()
        except Exception as exc:
            QMessageBox.warning(self, "Edit Supplier", f"Could not edit supplier: {exc}")

    def _load_suppliers(self):
        try:
            suppliers = SupplierDAO.get_all()
        except Exception:
            suppliers = []
        self._suppliers_by_id = {}
        list_suppliers = []
        for s in suppliers:
            if isinstance(s, dict) and s.get("id") is not None:
                self._suppliers_by_id[s["id"]] = s
                list_suppliers.append((s["supplier_name"], s["id"]))
        self.supplier_combo.populate(list_suppliers)
        if not getattr(self, "_sup_signals_wired", False):
            self._sup_signals_wired = True
            self.supplier_combo.currentIndexChanged.connect(self._on_supplier_changed)
            line = self.supplier_combo.lineEdit()
            if line is not None:
                line.textChanged.connect(self._on_supplier_text_changed)

    def _on_supplier_text_changed(self, text: str):
        self._on_supplier_changed()

    def _on_supplier_changed(self, idx: int = -1):
        sid = self.supplier_combo.currentData()
        self._update_supplier_balance(sid)
        if sid:
            sup = SupplierDAO.get_by_id(sid)
            if isinstance(sup, dict) and sup.get("id") is not None:
                self._suppliers_by_id[sup["id"]] = sup
            if sup and not self._invoice:
                credit_days = sup.get("credit_period")
                try:
                    days = int(credit_days) if credit_days is not None else 0
                except (ValueError, TypeError):
                    days = 0
                inv_date = self.invoice_date.date()
                if days > 0:
                    self.due_date.setDate(inv_date.addDays(days))
                else:
                    self.due_date.setDate(inv_date.addDays(30))
        if self._item_rows:
            self._recalculate_all_row_gst()

    def _update_supplier_balance(self, sid: int | None):
        if not sid:
            self.supplier_bal_label.setText("0.00")
            self.supplier_bal_label.setToolTip("")
            p = palette()
            self.supplier_bal_label.setStyleSheet(
                f"color: {p.get('text_dim', _TEXT_DIM)}; font-size: 13px; font-weight: bold; background: transparent;"
                f"font-family: 'Segoe UI'; padding: 2px;"
            )
            return

        try:
            sup = SupplierDAO.get_by_id(sid)
            if not sup:
                self.supplier_bal_label.setText("Error")
                self.supplier_bal_label.setToolTip("Supplier record not found in database")
                p = palette()
                self.supplier_bal_label.setStyleSheet(
                    f"color: {p.get('danger', '#c62828')}; font-size: 13px; font-weight: bold; background: transparent;"
                    f"font-family: 'Segoe UI'; padding: 2px;"
                )
                return

            ledger_id = sup.get("ledger_id")
            if not ledger_id:
                ledger_id = SupplierDAO.get_ledger_id(sid)

            if not ledger_id:
                self.supplier_bal_label.setText("N/A")
                self.supplier_bal_label.setToolTip("No linked account ledger found for this supplier")
                p = palette()
                self.supplier_bal_label.setStyleSheet(
                    f"color: {p.get('danger', '#c62828')}; font-size: 13px; font-weight: bold; background: transparent;"
                    f"font-family: 'Segoe UI'; padding: 2px;"
                )
                return

            bal = LedgerDAO.get_balance(ledger_id)
            closing = float(bal.get("closing_balance", 0.0) or 0.0)
            closing_type = bal.get("closing_balance_type", "Credit")

            if abs(closing) < 1e-9:
                self.supplier_bal_label.setText("0.00")
            else:
                sign = 1.0 if closing_type == "Credit" else -1.0
                outstanding = closing * sign
                self.supplier_bal_label.setText(f"{outstanding:,.2f}")

            self.supplier_bal_label.setToolTip(f"Closing Balance: {closing:,.2f} ({closing_type})")
            p = palette()
            self.supplier_bal_label.setStyleSheet(
                f"color: {p.get('text_dim', _TEXT_DIM)}; font-size: 13px; font-weight: bold; background: transparent;"
                f"font-family: 'Segoe UI'; padding: 2px;"
            )
        except Exception as exc:
            self.supplier_bal_label.setText("Error")
            self.supplier_bal_label.setToolTip(f"Failed to retrieve ledger balance: {exc}")
            p = palette()
            self.supplier_bal_label.setStyleSheet(
                f"color: {p.get('danger', '#c62828')}; font-size: 13px; font-weight: bold; background: transparent;"
                f"font-family: 'Segoe UI'; padding: 2px;"
            )

    def get_invoice_date(self) -> date:
        try:
            qd = self.invoice_date.date()
            return date(qd.year(), qd.month(), qd.day())
        except Exception:
            return date.today()

    def _on_invoice_date_changed(self, new_date: QDate):
        if not self._invoice:
            sid = self.supplier_combo.currentData()
            days = 0
            if sid:
                sup = SupplierDAO.get_by_id(sid)
                if sup:
                    try:
                        days = int(sup.get("credit_period") or 0)
                    except (ValueError, TypeError):
                        days = 0
            if days > 0:
                self.due_date.setDate(new_date.addDays(days))
            else:
                self.due_date.setDate(new_date.addDays(30))

        item_id = self._entry_bar.item_combo.currentData()
        if item_id:
            try:
                batches = PurchaseDAO.get_saved_batches_for_item(item_id)
                if not isinstance(batches, list):
                    batches = []
            except Exception:
                batches = []
            self._entry_bar.batch_edit.set_batches(batches, invoice_date=self.get_invoice_date())

    def _sync_header_to_footer_disc(self, text: str):
        if hasattr(self, "bill_disc_edit") and self.bill_disc_edit.text() != text:
            self.bill_disc_edit.blockSignals(True)
            self.bill_disc_edit.setText(text)
            self.bill_disc_edit.blockSignals(False)
            self._recalc_totals()

    def _sync_footer_to_header_disc(self, text: str):
        if hasattr(self, "bill_discount_edit") and self.bill_discount_edit.text() != text:
            self.bill_discount_edit.blockSignals(True)
            self.bill_discount_edit.setText(text)
            self.bill_discount_edit.blockSignals(False)
            self._recalc_totals()

    def _on_purchase_type_changed(self, new_type: str):
        if not self._invoice:
            self._set_voucher_no()
        if hasattr(self, "info_banner") and self.info_banner:
            if new_type == "Credit":
                self.info_banner.setText("▶ The Credit Invoice amount will be added to supplier ledger.")
            else:
                self.info_banner.setText("▶ Cash Invoice - paid immediately.")

    def _set_voucher_no(self):
        if not self._invoice:
            ptype = self.purchase_type_combo.currentText() if hasattr(self, "purchase_type_combo") else "Credit"
            full = PurchaseDAO.generate_next_voucher_no(purchase_type=ptype)
            self._full_voucher_no = full
            self.voucher_no_edit.setText(_display_voucher_no(full))
            self.voucher_no_edit.setToolTip(f"Full Voucher: {full}")

    def _set_current_datetime(self):
        now = datetime.now()
        today = QDate(now.year, now.month, now.day)
        self.voucher_date.setDate(today)
        from core.doc_formatter import format_time_12hr
        self.voucher_time_edit.setText(format_time_12hr(now.strftime("%H:%M")))
        self.invoice_date.setDate(today)
        self.due_date.setDate(today.addDays(30))

    # ------------------------------------------------------------------
    # Item Table (17 columns with #)
    # ------------------------------------------------------------------

    def _build_item_table(self):
        self._table_group = QGroupBox("Items")
        self._table_group.setStyleSheet(_GROUP_BOX)
        layout = QVBoxLayout(self._table_group)
        layout.setContentsMargins(6, 12, 6, 6)

        self._table = QTableWidget()
        self._table.setColumnCount(17)
        self._table.setHorizontalHeaderLabels([
            "#", "Item Name", "Pack", "Pay Qty", "Free", "Batch",
            "Exp", "Rate", "MRP", "Disc", "Amount", "GST%",
            "GST Amt", "Pur Rate", "Net Rate", "PP", "Del"
        ])
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(True)
        self._table.setAlternatingRowColors(False)

        hv = self._table.horizontalHeader()
        hv.setStretchLastSection(False)
        hv.setSectionResizeMode(1, QHeaderView.Stretch)

        col_widths = {
            0: 34,   # #
            2: 48,   # Pack
            3: 70,   # Pay Qty
            4: 48,   # Free
            5: 105,  # Batch
            6: 85,   # Exp
            7: 80,   # Rate
            8: 80,   # MRP
            9: 52,   # Disc
            10: 95,  # Amount
            11: 52,  # GST%
            12: 80,  # GST Amt
            13: 80,  # Pur Rate
            14: 80,  # Net Rate
            15: 75,  # PP
            16: 45,  # Del
        }
        for col, width in col_widths.items():
            hv.setSectionResizeMode(col, QHeaderView.Interactive)
            self._table.setColumnWidth(col, width)

        hv.setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: none; border-bottom: 2px solid {_ACCENT};"
            f"  padding: 2px 5px; font-weight: bold; font-size: 15px;"
            f"  font-family: 'Segoe UI';"
            f"}}"
        )
        self._table.setStyleSheet(
            f"QTableWidget {{"
            f"  background-color: {_DARK_BG}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; gridline-color: {_BORDER};"
            f"  font-size: 15px; font-family: 'Segoe UI';"
            f"  selection-background-color: {_ACCENT};"
            f"  selection-color: white;"
            f"}}"
            f"QTableWidget::item {{ padding: 2px; }}"
        )
        layout.addWidget(self._table, 1)

    def _on_item_changed(self, idx: int):
        item_id = self._entry_bar.item_combo.currentData()
        if item_id is None:
            self._entry_bar._selected_batch_no = ""
            self._entry_bar._selected_batch_id = None
            self._entry_bar._selected_batch_data = None
            self._entry_bar.batch_edit.clear()
            self._entry_bar.batch_edit.set_batches([])
            self._entry_bar.expiry_edit.clear()
            self._entry_bar.pack_edit.clear()
            self._entry_bar.gst_edit.clear()
            self._entry_bar.pay_qty_edit.clear()
            self._entry_bar.free_qty_edit.clear()
            self._entry_bar.rate_edit.clear()
            self._entry_bar.mrp_edit.clear()
            self._entry_bar.discount_edit.clear()
            self._entry_bar.set_batch_fields_readonly(False)
            return
        item = ItemDAO.get_by_id(item_id)
        if item:
            self._entry_bar.pack_edit.setText(str(item.get("pack_size", "") or ""))
            tax = item.get("tax_structure", "")
            percent = parse_gst_percent(tax, item.get("legacy_tax_id"))
            self._entry_bar.gst_edit.setText(f"{percent:g}" if percent is not None else "0")

            self._entry_bar._selected_batch_no = ""
            self._entry_bar._selected_batch_id = None
            self._entry_bar._selected_batch_data = None
            self._entry_bar.mrp_edit.setText(f"{float(item.get('mrp', 0.0) or 0.0):.2f}")
            self._entry_bar.rate_edit.setText(f"{float(item.get('rate', 0.0) or 0.0):.2f}")
            self._entry_bar.batch_edit.clear()
            self._entry_bar.expiry_edit.clear()
            self._entry_bar.pay_qty_edit.clear()
            self._entry_bar.free_qty_edit.clear()
            self._entry_bar.discount_edit.clear()
            self._entry_bar.set_batch_fields_readonly(False)

            try:
                batches = PurchaseDAO.get_saved_batches_for_item(item_id)
                if not isinstance(batches, list):
                    batches = []
            except Exception:
                batches = []
            self._entry_bar.batch_edit.set_batches(batches, invoice_date=self.get_invoice_date())

    def _recalc_current_line(self):
        pass

    def _on_add_item(self):
        data = self._entry_bar.get_current_item_data()
        if data is None:
            QMessageBox.warning(self, "Validation", "Please select a valid item from the list.")
            return

        pay_qty = data["pay_qty"]
        free_qty = data["free_qty"]
        rate = data["rate"]
        discount = data["discount"]
        gst_pct = data["gst_percent"]

        if pay_qty <= 0:
            QMessageBox.warning(self, "Validation", "Pay Quantity must be greater than 0.")
            return

        batch_no = data["batch_no"]
        if not batch_no:
            QMessageBox.warning(self, "Validation", "Batch Number is required.")
            return

        inv_d = self.get_invoice_date()
        raw_expiry = self._entry_bar.expiry_edit.text().strip()
        if raw_expiry and raw_expiry.upper() != "DD-MM-YYYY":
            parsed_d = parse_expiry_to_date(raw_expiry)
            if not parsed_d:
                QMessageBox.warning(
                    self,
                    "Validation",
                    f"Invalid Expiry Date '{raw_expiry}'.\nPlease enter a valid date in DD-MM-YYYY or MM/YY format.",
                )
                return
            if parsed_d < inv_d:
                exp_disp = parsed_d.strftime("%d-%m-%Y")
                inv_disp = inv_d.strftime("%d-%m-%Y")
                QMessageBox.warning(
                    self,
                    "Expired Stock",
                    f"Batch '{batch_no}' is expired ({exp_disp}) on invoice date ({inv_disp}).\n\n"
                    f"Expired stock cannot be added to a new purchase invoice.",
                )
                return

        eff_expiry = data.get("expiry") or raw_expiry
        if eff_expiry and eff_expiry.upper() != "DD-MM-YYYY":
            parsed_d = parse_expiry_to_date(eff_expiry)
            if parsed_d and parsed_d < inv_d:
                exp_disp = parsed_d.strftime("%d-%m-%Y")
                inv_disp = inv_d.strftime("%d-%m-%Y")
                QMessageBox.warning(
                    self,
                    "Expired Stock",
                    f"Batch '{batch_no}' is expired ({exp_disp}) on invoice date ({inv_disp}).\n\n"
                    f"Expired stock cannot be added to a new purchase invoice.",
                )
                return

        if rate < 0:
            QMessageBox.warning(self, "Validation", "Rate cannot be negative.")
            return

        if data["mrp"] < 0:
            QMessageBox.warning(self, "Validation", "MRP cannot be negative.")
            return

        if gst_pct < 0:
            QMessageBox.warning(self, "Validation", "GST percentage cannot be negative.")
            return

        disc_pct = _d(discount)
        gross = _d(pay_qty) * _d(rate)
        disc_amt = gross * disc_pct / _d(100) if disc_pct else _d(0)
        amount = _round2(gross - disc_amt)

        gst_on_free = self._is_gst_on_free_qty_enabled()
        if gst_on_free and free_qty > 0:
            full_gross = _d(pay_qty + free_qty) * _d(rate)
            full_disc = full_gross * disc_pct / _d(100) if disc_pct else _d(0)
            taxable_amount = _round2(full_gross - full_disc)
        else:
            taxable_amount = amount

        gst_amount = _round2(taxable_amount * gst_pct / 100.0)
        cgst_amt, sgst_amt, igst_amt = _split_gst(gst_amount, self._is_current_inter_state())
        total_for_line = _round2(_d(amount) + _d(gst_amount))

        qty_total = pay_qty + free_qty
        purchase_rate = _round2(total_for_line / pay_qty) if pay_qty else 0.0
        net_rate = _round2(total_for_line / qty_total) if qty_total else 0.0

        mrp_val = float(data.get("mrp") or 0.0)
        pp = _calc_pp_percent(mrp_val, purchase_rate)

        row = _InvoiceItemRow(
            item_id=data["item_id"],
            item_name=data["item_name"],
            pack_size=data["pack_size"],
            pay_qty=pay_qty,
            free_qty=free_qty,
            batch_no=batch_no,
            expiry=normalize_expiry_db(data["expiry"]) if data["expiry"] else "",
            rate=rate,
            mrp=data["mrp"],
            discount=discount,
            gst_percent=gst_pct,
            amount=amount,
            gst_amount=gst_amount,
            purchase_rate=purchase_rate,
            net_rate=net_rate,
            pp=pp,
            batch_id=data.get("batch_id"),
            taxable_amount=taxable_amount,
            cgst_amount=cgst_amt,
            sgst_amount=sgst_amt,
            igst_amount=igst_amt,
            hsn_code=data.get("hsn_code", ""),
        )
        self._loaded_legacy_unsplit = False
        self._item_rows.append(row)
        self._refresh_table()
        self._recalc_totals()
        self._entry_bar.clear()

    def _refresh_table(self):
        self._table.setRowCount(len(self._item_rows))
        if hasattr(self, "_total_items_label") and self._total_items_label:
            self._total_items_label.setText(str(len(self._item_rows)))
        for i, r in enumerate(self._item_rows):
            def _item(text: str, align: Qt.AlignmentFlag = Qt.AlignLeft | Qt.AlignVCenter) -> QTableWidgetItem:
                it = QTableWidgetItem(text)
                it.setTextAlignment(align)
                return it

            self._table.setItem(i, 0, _item(str(i + 1), Qt.AlignCenter))
            item_w = _item(r.item_name, Qt.AlignLeft | Qt.AlignVCenter)
            item_w.setToolTip(r.item_name)
            self._table.setItem(i, 1, item_w)
            self._table.setItem(i, 2, _item(r.pack_size, Qt.AlignCenter))
            self._table.setItem(i, 3, _item(f"{r.pay_qty:g}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 4, _item(f"{r.free_qty:g}", Qt.AlignRight | Qt.AlignVCenter))
            batch_w = _item(r.batch_no, Qt.AlignCenter)
            batch_w.setToolTip(r.batch_no)
            self._table.setItem(i, 5, batch_w)
            self._table.setItem(i, 6, _item(format_expiry_display(r.expiry), Qt.AlignCenter))
            self._table.setItem(i, 7, _item(f"{r.rate:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 8, _item(f"{r.mrp:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 9, _item(f"{r.discount:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 10, _item(f"{r.amount:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 11, _item(f"{r.gst_percent:g}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 12, _item(f"{r.gst_amount:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 13, _item(f"{r.purchase_rate:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            self._table.setItem(i, 14, _item(f"{r.net_rate:.2f}", Qt.AlignRight | Qt.AlignVCenter))
            pp_disp = _format_pp_display(r.pp, r.purchase_rate)
            self._table.setItem(i, 15, _item(pp_disp, Qt.AlignRight | Qt.AlignVCenter))

            del_btn = QPushButton("×")
            del_btn.setStyleSheet(_BTN_DANGER)
            del_btn.setFixedSize(28, 24)
            del_btn.setToolTip("Remove item")
            del_btn.clicked.connect(lambda _, idx=i: self._delete_item(idx))

            cell = QWidget()
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setAlignment(Qt.AlignCenter)
            cell_layout.addWidget(del_btn)
            self._table.setCellWidget(i, 16, cell)

    def _delete_item(self, idx: int):
        if 0 <= idx < len(self._item_rows):
            self._item_rows.pop(idx)
            self._refresh_table()
            self._recalc_totals()
            self._entry_bar.clear()

    # ------------------------------------------------------------------
    # Totals (Combined Footer Bar)
    # ------------------------------------------------------------------

    def _build_totals(self):
        p = palette()
        self._totals_widget = QWidget()
        self._totals_widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self._totals_widget.setStyleSheet(
            f"background-color: {_SURFACE}; border-top: 1px solid {_BORDER};"
        )
        layout = QVBoxLayout(self._totals_widget)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(6)

        # Content Row: Left side (Total Items) and Right side (Net Payable GroupBox + Actions)
        content_row = QHBoxLayout()
        content_row.setContentsMargins(0, 0, 0, 0)
        content_row.setSpacing(12)

        # Left side: Total Items box (Pinned to top-left, matching Screenshot 2)
        left_box = QVBoxLayout()
        left_box.setSpacing(4)
        left_box.setContentsMargins(0, 4, 0, 0)

        ti_row = QHBoxLayout()
        ti_row.setSpacing(6)
        lbl_ti = QLabel("Total Items :")
        lbl_ti.setStyleSheet(
            f"color: {_TEXT}; font-size: 13px; font-weight: bold; background: transparent; font-family: 'Segoe UI';"
        )
        ti_row.addWidget(lbl_ti)

        self._total_items_label = QLabel(str(len(self._item_rows)))
        self._total_items_label.setAlignment(Qt.AlignCenter)
        self._total_items_label.setFixedWidth(50)
        self._total_items_label.setFixedHeight(24)
        self._total_items_label.setStyleSheet(
            f"color: {_TEXT}; font-size: 13px; font-weight: bold; "
            f"background-color: #ffffff; border: 1px solid {_BORDER}; font-family: 'Segoe UI';"
        )
        ti_row.addWidget(self._total_items_label)
        ti_row.addStretch(1)
        left_box.addLayout(ti_row)

        self.gst_split_label = QLabel("Intra-State | CGST: 0.00  SGST: 0.00")
        self.gst_split_label.setStyleSheet(
            f"color: {_TEXT}; font-size: 12px; font-weight: bold; background: transparent; font-family: 'Segoe UI';"
        )
        left_box.addWidget(self.gst_split_label)

        gst_ctrl_row = QHBoxLayout()
        gst_ctrl_row.setContentsMargins(0, 2, 0, 0)
        gst_ctrl_row.setSpacing(6)

        free_gst_enabled = False
        try:
            free_gst_enabled = SettingsDAO.is_gst_on_free_qty()
        except Exception:
            free_gst_enabled = False

        self.gst_free_qty_btn = QPushButton(
            "GST on Free Qty: Yes" if free_gst_enabled else "GST on Free Qty: No"
        )
        self.gst_free_qty_btn.setCheckable(True)
        self.gst_free_qty_btn.setChecked(free_gst_enabled)
        self.gst_free_qty_btn.setFixedHeight(26)
        self.gst_free_qty_btn.setToolTip(
            "Toggle whether GST is also charged on free/scheme quantity"
        )
        self.gst_free_qty_btn.setStyleSheet(
            "QPushButton { "
            "background: #ffffff; border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; "
            "font-size: 11px; font-weight: bold; padding: 2px 8px; font-family: 'Segoe UI'; "
            "} "
            "QPushButton:checked { background: #dbeeff; border: 1px solid #2f6fb0; }"
        )
        self.gst_free_qty_btn.toggled.connect(self._on_toggle_gst_free_qty)
        gst_ctrl_row.addWidget(self.gst_free_qty_btn)

        self.shop_gst_btn = QPushButton("Shop GST Settings")
        self.shop_gst_btn.setFixedHeight(26)
        self.shop_gst_btn.setToolTip("Configure Shop State, GSTIN, and GST options")
        self.shop_gst_btn.setStyleSheet(
            "QPushButton { "
            "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #dbe7f5); "
            "border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; "
            "font-size: 11px; font-weight: bold; padding: 2px 8px; font-family: 'Segoe UI'; "
            "} "
            "QPushButton:hover { background: #cde2f8; }"
        )
        self.shop_gst_btn.clicked.connect(self._on_open_shop_settings)
        gst_ctrl_row.addWidget(self.shop_gst_btn)
        gst_ctrl_row.addStretch(1)
        left_box.addLayout(gst_ctrl_row)

        left_box.addStretch(1)
        content_row.addLayout(left_box, 0)

        # Stretch space between left Total Items and right Net Payable block
        content_row.addStretch(1)

        # Right side: Container holding Net Payable GroupBox + (Banner & Save/Close) below it
        right_box = QVBoxLayout()
        right_box.setContentsMargins(0, 0, 0, 0)
        right_box.setSpacing(6)

        # Net Payable GroupBox (Matching Screenshot 2)
        np_group = QGroupBox("Net Payable")
        np_group.setStyleSheet(
            f"QGroupBox {{ font-size: 12px; font-weight: bold; color: {_ACCENT}; "
            f"border: 1px solid {_BORDER}; border-radius: 4px; margin-top: 6px; padding-top: 8px; font-family: 'Segoe UI'; background: transparent; }}"
            f"QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; color: {_ACCENT}; }}"
        )
        np_grid = QGridLayout(np_group)
        np_grid.setContentsMargins(10, 8, 10, 8)
        np_grid.setHorizontalSpacing(10)
        np_grid.setVerticalSpacing(4)

        def _cap_lbl(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setStyleSheet(
                f"color: {_TEXT}; font-size: 12px; font-weight: bold; background: transparent; font-family: 'Segoe UI';"
            )
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            return lbl

        def _val_lbl(initial: str = "0.00", width: int = 100, is_net: bool = False) -> QLabel:
            lbl = QLabel(initial)
            lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            lbl.setFixedWidth(width)
            lbl.setFixedHeight(24)
            if is_net:
                lbl.setStyleSheet(
                    f"color: {_TEXT}; font-size: 15px; font-weight: bold; "
                    f"background-color: #ffffff; border: 1px solid {_BORDER}; border-radius: 2px; padding-right: 6px; font-family: 'Segoe UI';"
                )
            else:
                lbl.setStyleSheet(
                    f"color: {_TEXT}; font-size: 13px; font-weight: bold; "
                    f"background-color: #ffffff; border: 1px solid {_BORDER}; border-radius: 2px; padding-right: 6px; font-family: 'Segoe UI';"
                )
            return lbl

        def _num_edit(placeholder: str = "", initial_text: str = "", width: int = 100) -> QLineEdit:
            e = QLineEdit()
            e.setPlaceholderText(placeholder)
            if initial_text:
                e.setText(initial_text)
            e.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            e.setFixedWidth(width)
            e.setFixedHeight(24)
            e.setStyleSheet(
                f"QLineEdit {{ background-color: #ffffff; color: {_TEXT}; "
                f"border: 1px solid {_BORDER}; border-radius: 2px; padding-right: 4px; "
                f"font-size: 13px; font-weight: bold; font-family: 'Segoe UI'; }}"
                f"QLineEdit:focus {{ border: 1px solid {_ACCENT}; }}"
            )
            return e

        # Left column of Net Payable
        # Row 0: Total Amount
        np_grid.addWidget(_cap_lbl("Total Amount :"), 0, 0)
        self.total_amount_label = _val_lbl("0.00", width=100)
        np_grid.addWidget(self.total_amount_label, 0, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 1: Add GST Tax
        np_grid.addWidget(_cap_lbl("Add GST Tax :"), 1, 0)
        self.gst_label = _val_lbl("0.00", width=100)
        np_grid.addWidget(self.gst_label, 1, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 2: Less Bill Discount
        np_grid.addWidget(_cap_lbl("Less Bill Discount :"), 2, 0)
        self.bill_disc_edit = _num_edit(placeholder="0.00", initial_text="0.00", width=100)
        np_grid.addWidget(self.bill_disc_edit, 2, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 3: Less DN Amt + [ Debit Note ]
        np_grid.addWidget(_cap_lbl("Less DN Amt :"), 3, 0)
        dn_row = QHBoxLayout()
        dn_row.setContentsMargins(0, 0, 0, 0)
        dn_row.setSpacing(4)
        self.dn_edit = _num_edit(placeholder="", initial_text="", width=100)
        dn_row.addWidget(self.dn_edit)

        self.dn_btn = QPushButton("Debit Note")
        self.dn_btn.setFixedSize(78, 24)
        self.dn_btn.setStyleSheet(
            "QPushButton { "
            "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #dbe7f5); "
            "border: 1px solid #7eaadb; border-radius: 2px; color: #0a3663; "
            "font-size: 11px; font-weight: bold; padding: 1px 4px; font-family: 'Segoe UI'; "
            "} "
            "QPushButton:hover { background: #cde2f8; }"
        )
        self.dn_btn.clicked.connect(self._open_debit_note_dialog)
        dn_row.addWidget(self.dn_btn)
        np_grid.addLayout(dn_row, 3, 1, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 4: Remarks (Column 1 ONLY, width 182 matches dn_edit + spacing + dn_btn)
        np_grid.addWidget(_cap_lbl("Remarks :"), 4, 0, Qt.AlignRight | Qt.AlignTop)
        self.remarks_edit = QTextEdit()
        self.remarks_edit.setFixedSize(182, 42)
        self.remarks_edit.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.remarks_edit.setStyleSheet(
            f"QTextEdit {{ background-color: #ffffff; color: {_TEXT}; "
            f"border: 1px solid {_BORDER}; border-radius: 2px; padding: 2px; "
            f"font-size: 12px; font-family: 'Segoe UI'; }}"
            f"QTextEdit:focus {{ border: 1px solid {_ACCENT}; }}"
        )
        np_grid.addWidget(self.remarks_edit, 4, 1, Qt.AlignLeft | Qt.AlignTop)

        # Right column of Net Payable
        # Row 0: Add Other Amt
        np_grid.addWidget(_cap_lbl("Add Other Amt :"), 0, 2)
        self.other_edit = _num_edit(placeholder="", initial_text="", width=100)
        np_grid.addWidget(self.other_edit, 0, 3, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 1: Paid Amount
        np_grid.addWidget(_cap_lbl("Paid Amount :"), 1, 2)
        self.paid_edit = _num_edit(placeholder="", initial_text="", width=100)
        np_grid.addWidget(self.paid_edit, 1, 3, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 2: Round off
        np_grid.addWidget(_cap_lbl("Round off :"), 2, 2)
        self.round_off_edit = _num_edit(placeholder="0.00", initial_text="0.00", width=100)
        np_grid.addWidget(self.round_off_edit, 2, 3, Qt.AlignLeft | Qt.AlignVCenter)

        # Row 3: Net Amount
        np_grid.addWidget(_cap_lbl("Net Amount :"), 3, 2)
        self.net_amt_label = _val_lbl("0", width=100, is_net=True)
        np_grid.addWidget(self.net_amt_label, 3, 3, Qt.AlignLeft | Qt.AlignVCenter)

        np_group.setFixedWidth(560)
        right_box.addWidget(np_group)

        # Bottom row directly beneath Net Payable (Banner + Save + Close)
        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(8)

        self.info_banner = QLabel("▶ The Credit Invoice amount will be added to supplier ledger.")
        self.info_banner.setFixedHeight(26)
        self.info_banner.setStyleSheet(
            "background-color: #fefee9; color: #554400; border: 1px solid #f6e27a; "
            "border-radius: 2px; padding: 2px 8px; font-size: 11px; font-weight: 500; font-family: 'Segoe UI';"
        )
        bottom_row.addWidget(self.info_banner, 1)

        self.save_btn = QPushButton("Save")
        self.save_btn.setFixedSize(65, 26)
        self.save_btn.setStyleSheet(
            "QPushButton { "
            "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #eae5d9); "
            "border: 1px solid #b8af9e; border-radius: 3px; color: #1f1b16; "
            "font-size: 12px; font-weight: bold; font-family: 'Segoe UI'; "
            "} "
            "QPushButton:hover { background: #ded7c8; }"
        )
        self.save_btn.clicked.connect(self._on_save)
        bottom_row.addWidget(self.save_btn, 0)

        self.cancel_btn = QPushButton("Close")
        self.cancel_btn.setFixedSize(65, 26)
        self.cancel_btn.setStyleSheet(
            "QPushButton { "
            "background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #eae5d9); "
            "border: 1px solid #b8af9e; border-radius: 3px; color: #1f1b16; "
            "font-size: 12px; font-weight: bold; font-family: 'Segoe UI'; "
            "} "
            "QPushButton:hover { background: #ded7c8; }"
        )
        self.cancel_btn.clicked.connect(self.reject)
        bottom_row.addWidget(self.cancel_btn, 0)

        right_box.addLayout(bottom_row)
        content_row.addLayout(right_box, 0)
        layout.addLayout(content_row)

        self.bill_disc_edit.textChanged.connect(self._sync_footer_to_header_disc)

    def _open_debit_note_dialog(self):
        sid = self.supplier_combo.currentData()
        if not sid:
            QMessageBox.warning(self, "Debit Note", "Please select a supplier first.")
            return

        supplier_name = self.supplier_combo.currentText().strip()
        total_amount = _round2(sum(r.amount for r in self._item_rows))
        total_gst = _round2(sum(r.gst_amount for r in self._item_rows))
        bill_disc = _safe_float(self.bill_disc_edit.text())
        other = _safe_float(self.other_edit.text())
        max_needed = max(0.0, float(_d(total_amount) + _d(total_gst) - _d(bill_disc) + _d(other)))

        dlg = PendingDebitNotesDialog(
            self,
            supplier_id=sid,
            supplier_name=supplier_name,
            max_adjustment_needed=max_needed,
            already_applied_settlements=self._debit_note_settlements,
        )
        if (dlg.exec() if hasattr(dlg, "exec") else dlg.exec_()) == QDialog.Accepted:
            self._debit_note_settlements = dlg.get_settlements()
            total_dn = dlg.get_total_debit_applied()
            self.dn_edit.setText(f"{total_dn:.2f}" if total_dn > 0 else "")
            self._recalc_totals()

    def _current_supplier_dict(self) -> dict:
        sid = self.supplier_combo.currentData()
        if not sid:
            return {}
        cached = self._suppliers_by_id.get(sid)
        if isinstance(cached, dict):
            return cached
        sup = SupplierDAO.get_by_id(sid)
        return sup if isinstance(sup, dict) else {}

    def _is_current_inter_state(self) -> bool:
        sup = self._current_supplier_dict()
        party_gstin = ""
        for cand in (
            sup.get("gstin"),
            sup.get("sales_tax_no"),
            sup.get("vat_tin"),
            sup.get("vat_or_tin"),
            sup.get("ledger_tax_no"),
        ):
            if extract_gstin_state_code(cand):
                party_gstin = str(cand).strip()
                break
        try:
            prof = SettingsDAO.get_shop_profile()
        except Exception:
            prof = {}
        return is_inter_state(
            party_state=sup.get("state", ""),
            party_gstin=party_gstin,
            shop_state=prof.get("shop_state", "MAHARASHTRA"),
            shop_gstin=prof.get("shop_gstin", ""),
        )

    def _is_composition_mode(self) -> bool:
        return False

    def _is_gst_on_free_qty_enabled(self) -> bool:
        if hasattr(self, "gst_free_qty_btn"):
            return bool(self.gst_free_qty_btn.isChecked())
        try:
            return bool(SettingsDAO.is_gst_on_free_qty())
        except Exception:
            return False

    def _on_toggle_gst_free_qty(self, checked: bool):
        self.gst_free_qty_btn.setText(
            "GST on Free Qty: Yes" if checked else "GST on Free Qty: No"
        )
        try:
            SettingsDAO.set_gst_on_free_qty(bool(checked))
        except Exception:
            pass
        if self._item_rows:
            self._recalculate_all_row_gst()
        else:
            self._recalc_totals()

    def _on_open_shop_settings(self):
        try:
            from screens.shop_settings import ShopSettingsDialog
            dlg = ShopSettingsDialog(self)
            if dlg.exec():
                enabled = SettingsDAO.is_gst_on_free_qty()
                self.gst_free_qty_btn.blockSignals(True)
                self.gst_free_qty_btn.setChecked(enabled)
                self.gst_free_qty_btn.setText(
                    "GST on Free Qty: Yes" if enabled else "GST on Free Qty: No"
                )
                self.gst_free_qty_btn.blockSignals(False)
                if self._item_rows:
                    self._recalculate_all_row_gst()
                else:
                    self._recalc_totals()
        except Exception as exc:
            QMessageBox.warning(self, "Shop Settings", f"Could not open settings: {exc}")

    def _recalculate_all_row_gst(self):
        inter_state = self._is_current_inter_state()
        gst_on_free = self._is_gst_on_free_qty_enabled()
        for r in self._item_rows:
            disc_pct = _d(r.discount)
            gross = _d(r.pay_qty) * _d(r.rate)
            disc_amt = gross * disc_pct / _d(100) if disc_pct else _d(0)
            r.amount = _round2(gross - disc_amt)
            if gst_on_free and r.free_qty > 0:
                full_gross = _d(r.pay_qty + r.free_qty) * _d(r.rate)
                full_disc = full_gross * disc_pct / _d(100) if disc_pct else _d(0)
                r.taxable_amount = _round2(full_gross - full_disc)
            else:
                r.taxable_amount = r.amount
            r.gst_amount = _round2(r.taxable_amount * r.gst_percent / 100.0)
            r.cgst_amount, r.sgst_amount, r.igst_amount = _split_gst(
                r.gst_amount, inter_state
            )
            total_for_line = _round2(_d(r.amount) + _d(r.gst_amount))
            qty_total = r.pay_qty + r.free_qty
            r.purchase_rate = _round2(total_for_line / r.pay_qty) if r.pay_qty else 0.0
            r.net_rate = _round2(total_for_line / qty_total) if qty_total else 0.0
            mrp_val = float(r.mrp or 0.0)
            r.pp = _calc_pp_percent(mrp_val, r.purchase_rate)
        self._loaded_legacy_unsplit = False
        self._refresh_table()
        self._recalc_totals()

    def _compute_effective_lines_and_totals(self) -> tuple[list[dict], float, float, float, float, float, float]:
        """Compute line amounts and post-header-discount taxable/GST/rates.

        When ``bill_disc == 0``, every line retains its exact pre-header-discount
        taxable, GST, CGST/SGST/IGST, PurRate, NetRate, and PP%.
        When ``bill_disc > 0``, ``bill_disc`` is distributed across lines by
        ``amount`` proportion and GST / PurRate / NetRate / PP% are computed on
        the post-header-discount taxable base.
        """
        total_amount = _round2(sum(r.amount for r in self._item_rows))
        raw_disc = _safe_float(self.bill_disc_edit.text())
        if (
            hasattr(self, "bill_disc_type_combo")
            and self.bill_disc_type_combo.currentText() == "%"
        ):
            bill_disc = _round2(total_amount * max(0.0, raw_disc) / 100.0)
        else:
            bill_disc = max(0.0, _round2(raw_disc))

        inter_state = self._is_current_inter_state()
        gst_on_free = self._is_gst_on_free_qty_enabled()

        if bill_disc > 0.0 and self._item_rows and total_amount > 0.0:
            shares = distribute_header_discount_decimal(
                [r.amount for r in self._item_rows],
                bill_disc,
                cap_to_total=True,
            )
        else:
            shares = [Decimal("0.00")] * len(self._item_rows)

        lines: list[dict] = []
        total_taxable = 0.0
        total_gst = 0.0
        total_cgst = 0.0
        total_sgst = 0.0
        total_igst = 0.0

        for r, share in zip(self._item_rows, shares):
            disc_pct = _d(r.discount)
            line_amount = _round2(r.amount)

            if gst_on_free and r.free_qty > 0:
                if r.rate > 0:
                    full_gross = _d(r.pay_qty + r.free_qty) * _d(r.rate)
                    full_disc = full_gross * disc_pct / _d(100) if disc_pct else _d(0)
                    base_taxable = _round2(full_gross - full_disc)
                elif r.pay_qty > 0:
                    base_taxable = _round2(_d(line_amount) * _d(r.pay_qty + r.free_qty) / _d(r.pay_qty))
                else:
                    base_taxable = line_amount
            else:
                base_taxable = line_amount

            share_f = float(share)
            eff_taxable = max(0.0, _round2(_d(base_taxable) - share))
            eff_amount_after_hdr = max(0.0, _round2(_d(line_amount) - share))
            eff_gst = _round2(_d(eff_taxable) * _d(r.gst_percent) / _d(100))
            eff_cgst, eff_sgst, eff_igst = _split_gst(eff_gst, inter_state)
            eff_total = _round2(_d(eff_amount_after_hdr) + _d(eff_gst))
            qty_total = r.pay_qty + r.free_qty
            eff_pur_rate = _round2(eff_total / r.pay_qty) if r.pay_qty else 0.0
            eff_net_rate = _round2(eff_total / qty_total) if qty_total else 0.0
            eff_pp = _calc_pp_percent(float(r.mrp or 0.0), eff_pur_rate)

            lines.append({
                "share": share_f,
                "taxable_amount": eff_taxable,
                "gst_amount": eff_gst,
                "cgst_amount": eff_cgst,
                "sgst_amount": eff_sgst,
                "igst_amount": eff_igst,
                "purchase_rate": eff_pur_rate,
                "net_rate": eff_net_rate,
                "pp": eff_pp,
            })
            total_taxable = _round2(_d(total_taxable) + _d(eff_taxable))
            total_gst = _round2(_d(total_gst) + _d(eff_gst))
            total_cgst = _round2(_d(total_cgst) + _d(eff_cgst))
            total_sgst = _round2(_d(total_sgst) + _d(eff_sgst))
            total_igst = _round2(_d(total_igst) + _d(eff_igst))

        return lines, total_amount, total_taxable, total_gst, total_cgst, total_sgst, total_igst, bill_disc

    def _recalc_totals(self):
        lines, total_amount, _total_taxable, total_gst, total_cgst, total_sgst, total_igst, bill_disc = (
            self._compute_effective_lines_and_totals()
        )
        if getattr(self, "_loaded_legacy_unsplit", False):
            total_gst = _round2(sum(r.gst_amount for r in self._item_rows))
            total_cgst = _round2(sum(r.cgst_amount for r in self._item_rows))
            total_sgst = _round2(sum(r.sgst_amount for r in self._item_rows))
            total_igst = _round2(sum(r.igst_amount for r in self._item_rows))
        elif bill_disc > 0.0 or getattr(self, "_hdr_disc_applied", False):
            self._hdr_disc_applied = bill_disc > 0.0
            changed = False
            for r, eff in zip(self._item_rows, lines):
                if (
                    r.taxable_amount != eff["taxable_amount"]
                    or r.gst_amount != eff["gst_amount"]
                    or r.purchase_rate != eff["purchase_rate"]
                    or r.net_rate != eff["net_rate"]
                    or r.pp != eff["pp"]
                ):
                    changed = True
                r.taxable_amount = eff["taxable_amount"]
                r.gst_amount = eff["gst_amount"]
                r.cgst_amount = eff["cgst_amount"]
                r.sgst_amount = eff["sgst_amount"]
                r.igst_amount = eff["igst_amount"]
                r.purchase_rate = eff["purchase_rate"]
                r.net_rate = eff["net_rate"]
                r.pp = eff["pp"]
            if changed and hasattr(self, "_table"):
                self._refresh_table()
        else:
            total_gst = _round2(sum(r.gst_amount for r in self._item_rows))
            total_cgst = _round2(sum(r.cgst_amount for r in self._item_rows))
            total_sgst = _round2(sum(r.sgst_amount for r in self._item_rows))
            total_igst = _round2(sum(r.igst_amount for r in self._item_rows))

        self.total_amount_label.setText(f"{total_amount:.2f}")
        self.gst_label.setText(f"{total_gst:.2f}")
        if hasattr(self, "gst_split_label"):
            if getattr(self, "_loaded_legacy_unsplit", False):
                self.gst_split_label.setText("GST Breakup: Legacy invoice (split not recorded)")
            elif self._is_current_inter_state() or total_igst > 0:
                self.gst_split_label.setText(f"Inter-State | IGST: {total_igst:.2f}")
            else:
                self.gst_split_label.setText(
                    f"Intra-State | CGST: {total_cgst:.2f}  SGST: {total_sgst:.2f}"
                )

        dn = _safe_float(self.dn_edit.text())
        other = _safe_float(self.other_edit.text())

        raw_net = _d(total_amount) + _d(total_gst) - _d(bill_disc) - _d(dn) + _d(other)
        rounded_net = int(raw_net.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        round_off = _round2(float(_d(rounded_net) - raw_net))
        net = float(rounded_net)

        self.round_off_edit.blockSignals(True)
        self.round_off_edit.setText(f"{round_off:.2f}")
        self.round_off_edit.blockSignals(False)
        self.net_amt_label.setText(f"{net:.2f}")

    def _wire_totals_recalc(self):
        for attr in ("bill_disc_edit", "dn_edit", "other_edit", "paid_edit", "round_off_edit"):
            w = getattr(self, attr, None)
            if w is not None:
                w.textChanged.connect(self._recalc_totals)
        if hasattr(self, "bill_disc_type_combo"):
            self.bill_disc_type_combo.currentTextChanged.connect(self._recalc_totals)

    def _populate_invoice(self, inv: dict):
        self._loaded_version = int(inv.get("version") or 1)
        full = inv.get("voucher_no", "")
        self._full_voucher_no = full
        self.voucher_no_edit.setText(_display_voucher_no(full))
        self.voucher_no_edit.setToolTip(f"Full Voucher: {full}")

        vd = inv.get("voucher_date", "")
        if vd:
            try:
                parts = vd.split("-")
                self.voucher_date.setDate(QDate(int(parts[0]), int(parts[1]), int(parts[2])))
            except Exception:
                pass

        from core.doc_formatter import format_time_12hr
        self.voucher_time_edit.setText(format_time_12hr(inv.get("voucher_time", "")))
        idx = self.purchase_type_combo.findText(inv.get("purchase_type", "Credit"))
        if idx >= 0:
            self.purchase_type_combo.setCurrentIndex(idx)

        sid = inv.get("supplier_id")
        if sid:
            idx = self.supplier_combo.findData(sid)
            if idx >= 0:
                self.supplier_combo.setCurrentIndex(idx)
            self._update_supplier_balance(sid)

        self.invoice_no_edit.setText(inv.get("invoice_no", ""))

        id_str = inv.get("invoice_date", "")
        if id_str:
            try:
                parts = id_str.split("-")
                self.invoice_date.setDate(QDate(int(parts[0]), int(parts[1]), int(parts[2])))
            except Exception:
                pass

        self.inv_net_amt_edit.setText(str(inv.get("invoice_net_amount", 0.0)))
        bd = str(inv.get("bill_discount", 0.0))
        self.bill_discount_edit.setText(bd)
        self.bill_disc_edit.setText(bd)

        dd = inv.get("due_date", "")
        if dd:
            try:
                parts = dd.split("-")
                self.due_date.setDate(QDate(int(parts[0]), int(parts[1]), int(parts[2])))
            except Exception:
                pass

        # Load items
        self._loaded_legacy_unsplit = (
            inv.get("cgst_amount") is None
            and inv.get("sgst_amount") is None
            and inv.get("igst_amount") is None
        )
        items = PurchaseDAO.get_invoice_items(inv["id"])
        for it in items:
            row = _InvoiceItemRow(
                item_id=it["item_id"],
                item_name=it.get("item_name", ""),
                pack_size=it.get("pack_size", ""),
                pay_qty=it.get("pay_qty", 0.0),
                free_qty=it.get("free_qty", 0.0),
                batch_no=it.get("batch_no", ""),
                expiry=it.get("expiry", ""),
                rate=it.get("rate", 0.0),
                mrp=it.get("mrp", 0.0),
                discount=it.get("discount", 0.0),
                gst_percent=it.get("gst_percent", 0.0),
                amount=it.get("amount", 0.0),
                gst_amount=it.get("gst_amount", 0.0),
                purchase_rate=it.get("purchase_rate", 0.0),
                net_rate=it.get("net_rate", 0.0),
                pp=_calc_pp_percent(it.get("mrp"), it.get("purchase_rate")),
                taxable_amount=it.get("taxable_amount"),
                cgst_amount=float(it.get("cgst_amount") or 0.0),
                sgst_amount=float(it.get("sgst_amount") or 0.0),
                igst_amount=float(it.get("igst_amount") or 0.0),
                hsn_code=it.get("hsn_code", ""),
            )
            self._item_rows.append(row)
        self._refresh_table()

        # Populate totals
        dn_amt = float(inv.get("debit_note_amount", 0.0) or 0.0)
        self.dn_edit.setText(f"{dn_amt:.2f}" if dn_amt > 0 else "")
        other_amt = float(inv.get("other_amount", 0.0) or 0.0)
        self.other_edit.setText(f"{other_amt:.2f}" if other_amt > 0 else "")
        paid_amt = float(inv.get("paid_amount", 0.0) or 0.0)
        self.paid_edit.setText(f"{paid_amt:.2f}" if paid_amt > 0 else "")
        self.round_off_edit.setText(f"{float(inv.get('round_off', 0.0) or 0.0):.2f}")
        if hasattr(self, "remarks_edit"):
            self.remarks_edit.setPlainText(inv.get("remarks") or "")
        self._debit_note_settlements = DebitNoteDAO.get_settlements_for_invoice(inv["id"])

        self._recalc_totals()

    @staticmethod
    def _lbl(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(_HEADER_LABEL)
        return lbl

    def _on_save(self):
        v_date_str = self.voucher_date.date().toString("yyyy-MM-dd")
        from database.date_lock import DateLockError, validate_transaction_date
        try:
            validate_transaction_date(
                v_date_str,
                module="PURCHASE",
                action="EDIT" if self._invoice else "NEW",
                old_date=self._invoice.get("voucher_date") if self._invoice else None,
                actor=auth.session.user,
            )
        except (DateLockError, auth.PermissionDenied) as exc:
            self.voucher_date.setFocus()
            QMessageBox.warning(self, "Date Lock", str(exc))
            return
        if not confirm_transaction_date(self, v_date_str, action="purchase invoice"):
            return
        sid = self.supplier_combo.currentData()
        if not sid:
            QMessageBox.warning(self, "Validation", "Please select a valid supplier from the list.")
            return

        if not self._item_rows:
            QMessageBox.warning(self, "Validation", "At least one item is required.")
            return

        inv_d = self.get_invoice_date()
        for r in self._item_rows:
            if not r.expiry or r.expiry.upper() == "DD-MM-YYYY":
                QMessageBox.warning(
                    self,
                    "Validation",
                    f"Item '{r.item_name}' (Batch '{r.batch_no}') requires a valid Expiry Date.",
                )
                return
            parsed_exp = parse_expiry_to_date(r.expiry)
            if not parsed_exp:
                QMessageBox.warning(
                    self,
                    "Validation",
                    f"Item '{r.item_name}' (Batch '{r.batch_no}') has an invalid Expiry Date '{r.expiry}'.",
                )
                return
            if parsed_exp < inv_d:
                exp_disp = parsed_exp.strftime("%d-%m-%Y")
                inv_disp = inv_d.strftime("%d-%m-%Y")
                QMessageBox.warning(
                    self,
                    "Expired Stock",
                    f"Cannot save invoice: Item '{r.item_name}' (Batch '{r.batch_no}') "
                    f"is expired ({exp_disp}) on invoice date ({inv_disp}).\n\n"
                    f"Expired stock cannot be entered in a new purchase invoice.",
                )
                return

        voucher_no = getattr(self, "_full_voucher_no", None) or self.voucher_no_edit.text().strip()
        if not voucher_no:
            QMessageBox.warning(self, "Validation", "Voucher number is required.")
            return

        self._recalc_totals()

        lines, total_amount, taxable_amount, gst_amount, cgst_amount, sgst_amount, igst_amount, bill_discount = (
            self._compute_effective_lines_and_totals()
        )
        if bill_discount <= 0.0:
            taxable_amount = _round2(float(_d(sum(r.taxable_amount for r in self._item_rows))))
            gst_amount = _round2(float(_d(sum(r.gst_amount for r in self._item_rows))))
            cgst_amount = _round2(float(_d(sum(r.cgst_amount for r in self._item_rows))))
            sgst_amount = _round2(float(_d(sum(r.sgst_amount for r in self._item_rows))))
            igst_amount = _round2(float(_d(sum(r.igst_amount for r in self._item_rows))))
        dn = _safe_float(self.dn_edit.text())
        other = _safe_float(self.other_edit.text())
        paid = _safe_float(self.paid_edit.text())
        round_off = _safe_float(self.round_off_edit.text())
        net_amount = _round2(total_amount + gst_amount - bill_discount - dn + other + round_off)

        inv_net_amount = _safe_float(self.inv_net_amt_edit.text())
        voucher_date = self.voucher_date.date().toString("yyyy-MM-dd")
        voucher_time = self.voucher_time_edit.text().strip()
        purchase_type = self.purchase_type_combo.currentText()
        invoice_no = self.invoice_no_edit.text().strip()
        invoice_date = self.invoice_date.date().toString("yyyy-MM-dd")
        due_date = self.due_date.date().toString("yyyy-MM-dd")
        remarks = self.remarks_edit.toPlainText().strip() if hasattr(self, "remarks_edit") else ""

        items_data = [r.to_dict() for r in self._item_rows]

        try:
            if self._invoice:
                update_kwargs = dict(
                    invoice_id=self._invoice["id"],
                    voucher_no=voucher_no, voucher_date=voucher_date,
                    voucher_time=voucher_time, purchase_type=purchase_type,
                    supplier_id=sid, invoice_no=invoice_no,
                    invoice_date=invoice_date, invoice_net_amount=inv_net_amount,
                    bill_discount=bill_discount, due_date=due_date,
                    total_amount=total_amount, gst_amount=gst_amount,
                    taxable_amount=taxable_amount, cgst_amount=cgst_amount,
                    sgst_amount=sgst_amount, igst_amount=igst_amount,
                    debit_note_amount=dn, other_amount=other,
                    paid_amount=paid, round_off=round_off,
                    net_amount=net_amount, remarks=remarks,
                    items=items_data,
                    settlements=self._debit_note_settlements,
                    is_composition=self._is_composition_mode(),
                )
                loaded_ver = getattr(self, "_loaded_version", None)
                passed_expected_ver = (
                    loaded_ver is not None
                    and accepts_keyword_arg(PurchaseDAO.update_invoice, "expected_version")
                )
                if passed_expected_ver:
                    update_kwargs["expected_version"] = int(loaded_ver)

                ok, _ = call_with_db_lock_retry(
                    self,
                    lambda: PurchaseDAO.update_invoice(**update_kwargs),
                    action_label="save purchase invoice",
                )
                if not ok:
                    return
                if passed_expected_ver:
                    self._loaded_version = int(loaded_ver) + 1
                    if isinstance(self._invoice, dict):
                        self._invoice["version"] = self._loaded_version
            else:
                voucher_no = resolve_voucher_no_for_new_date(voucher_no, voucher_date)
                ok, _ = call_with_db_lock_retry(
                    self,
                    lambda: PurchaseDAO.insert_invoice(
                        voucher_no=voucher_no, voucher_date=voucher_date,
                        voucher_time=voucher_time, purchase_type=purchase_type,
                        supplier_id=sid, invoice_no=invoice_no,
                        invoice_date=invoice_date, invoice_net_amount=inv_net_amount,
                        bill_discount=bill_discount, due_date=due_date,
                        total_amount=total_amount, gst_amount=gst_amount,
                        taxable_amount=taxable_amount, cgst_amount=cgst_amount,
                        sgst_amount=sgst_amount, igst_amount=igst_amount,
                        debit_note_amount=dn, other_amount=other,
                        paid_amount=paid, round_off=round_off,
                        net_amount=net_amount, remarks=remarks,
                        items=items_data,
                        settlements=self._debit_note_settlements,
                        is_composition=self._is_composition_mode(),
                    ),
                    action_label="save purchase invoice",
                )
                if not ok:
                    return
            self._saved = True
            self.accept()
        except Exception as e:
            from database.gst_period_lock import GstPeriodLockedError
            if is_concurrent_edit_error(e):
                QMessageBox.warning(self, "Concurrent Edit", CONCURRENT_EDIT_MESSAGE)
            elif isinstance(e, GstPeriodLockedError):
                QMessageBox.warning(self, "GST Period Locked", str(e))
            else:
                QMessageBox.critical(self, "Error", f"Failed to save invoice:\n{e}")

    @property
    def was_saved(self) -> bool:
        return self._saved

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.reject()
            return
        if event.modifiers() & Qt.ControlModifier and event.key() == Qt.Key_S:
            self._on_save()
            return
        super().keyPressEvent(event)

    def refresh_theme(self):
        p = palette()
        self.supplier_combo.refresh_theme(p)
        self.purchase_type_combo.setStyleSheet(_combo_style(p))
        if hasattr(self, "bill_disc_type_combo"):
            self.bill_disc_type_combo.setStyleSheet(
                f"QComboBox {{"
                f"  background-color: {p['surface']}; color: {p['text']};"
                f"  border: 1px solid {p['border']}; border-radius: 2px;"
                f"  padding: 1px 2px 1px 6px; font-size: 13px; font-weight: bold; font-family: 'Segoe UI';"
                f"}}"
                f"QComboBox:hover {{ border: 1px solid {p['accent']}; }}"
                + combo_subcontrols(p, width=18)
            )
        self._entry_bar.refresh_theme(p)
        date_st = _date_style(p)
        self.voucher_date.setStyleSheet(date_st)
        self.invoice_date.setStyleSheet(date_st)
        self.due_date.setStyleSheet(date_st)
        edit_st = _edit_style(p)
        self.voucher_no_edit.setStyleSheet(edit_st)
        self.voucher_time_edit.setStyleSheet(edit_st)
        self.invoice_no_edit.setStyleSheet(edit_st)
        self.inv_net_amt_edit.setStyleSheet(edit_st)
        self.bill_discount_edit.setStyleSheet(edit_st)
        self.supplier_bal_label.setStyleSheet(
            f"color: {p.get('text_dim', _TEXT_DIM)}; font-size: 13px; font-weight: bold; background: transparent;"
            f"font-family: 'Segoe UI'; padding: 2px;"
        )
        self.setStyleSheet(
            f"QDialog {{ background-color: {p['bg']}; }}"
            f"QLabel {{ color: {p['text']}; font-size: 15px; font-family: 'Segoe UI'; background: transparent; }}"
        )


# ======================================================================
# Purchase Invoice PAGE  (stacked: History view | New/Edit view)
# ======================================================================

class PurchaseInvoicePage(QWidget):
    """Purchase Invoice screen with history list and invoice entry."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(f"background-color: {_DARK_BG};")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stack = QStackedWidget()
        root.addWidget(self._stack)

        self._current_fy_id: int | None = None

        # Page 0: History list
        self._history_page = self._build_history_page()
        self._stack.addWidget(self._history_page)

        # Page 1: Invoice form (embedded widget wrapping the dialog content)
        self._invoice_page = self._build_invoice_page()
        self._stack.addWidget(self._invoice_page)

        self._editing_invoice_id: int | None = None
        self._init_filter_dates()
        self._refresh_history()
        subscribe_active_fy(self, self.refresh_active_financial_year)

    def refresh_active_financial_year(self, fy: dict | None = None):
        if not getattr(self, "_history_financial_year", None):
            self._init_filter_dates()
            self._refresh_history()

    # ------------------------------------------------------------------
    # History page
    # ------------------------------------------------------------------

    def set_history_financial_year(self, year: dict | None) -> None:
        """Apply the navbar's view-only financial-year selection to Purchase History."""
        self._history_financial_year = dict(year) if year else None
        if year and year.get("start_date") and year.get("end_date"):
            start = str(year["start_date"])
            end = str(year["end_date"])
            self._current_fy_id = year.get("id")
            from PySide6.QtCore import QDate
            q_start = QDate.fromString(start, "yyyy-MM-dd")
            q_end = QDate.fromString(end, "yyyy-MM-dd")
            if q_start.isValid() and q_end.isValid():
                self._filter_from.setDate(q_start)
                self._filter_to.setDate(q_end)
        else:
            self._history_financial_year = None
            self._init_filter_dates()
        self._refresh_history()

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, "_history_financial_year", None):
            return
        fy = financial_year.get_active_financial_year()
        fy_id = fy["id"] if fy else None
        if getattr(self, "_current_fy_id", None) != fy_id:
            self._init_filter_dates()
            self._refresh_history()

    def _init_filter_dates(self):
        """Set From/To date filter defaults from the active financial year."""
        from PySide6.QtCore import QDate
        fy = financial_year.get_active_financial_year()
        if fy:
            fy_start = fy["start_date"]  # "YYYY-MM-DD"
            fy_end = fy["end_date"]
            self._current_fy_id = fy["id"]
        else:
            fallback_fy = financial_year.financial_year_for_date()
            fy_start = fallback_fy["start_date"]
            fy_end = fallback_fy["end_date"]
            self._current_fy_id = None
        q_start = QDate.fromString(fy_start, "yyyy-MM-dd")
        if q_start.isValid():
            self._filter_from.setDate(q_start)
        now = datetime.now()
        today = QDate(now.year, now.month, now.day)
        q_end = QDate.fromString(fy_end, "yyyy-MM-dd")
        if q_end.isValid():
            self._filter_to.setDate(min(today, q_end) if today <= q_end else q_end)

    def _build_history_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Header
        header = QWidget()
        header.setFixedHeight(56)
        header.setStyleSheet(
            f"background-color: {_SURFACE}; border-bottom: 1px solid {_BORDER};"
        )
        hl = QHBoxLayout(header)
        hl.setContentsMargins(16, 0, 16, 0)
        hl.setSpacing(8)
        title = QLabel("Purchase History")
        title.setStyleSheet(
            f"color: {_TEXT}; font-size: 22px; font-weight: bold;"
            f"background: transparent; font-family: 'Segoe UI';"
        )
        hl.addWidget(title)
        hl.addStretch()

        # Consistent button height for the toolbar row
        _TOOLBAR_BTN_H = 36

        new_btn = QPushButton("New Purchase")
        new_btn.setFixedSize(140, _TOOLBAR_BTN_H)
        new_btn.setStyleSheet(_BTN_SAVE)
        new_btn.clicked.connect(self._on_new)
        hl.addWidget(new_btn)

        edit_btn = QPushButton("Edit")
        edit_btn.setFixedSize(85, _TOOLBAR_BTN_H)
        edit_btn.setStyleSheet(_BTN_SECONDARY)
        edit_btn.clicked.connect(self._on_edit)
        hl.addWidget(edit_btn)

        delete_btn = QPushButton("Delete")
        delete_btn.setFixedSize(85, _TOOLBAR_BTN_H)
        delete_btn.setStyleSheet(_BTN_DANGER)
        delete_btn.clicked.connect(self._on_delete)
        self._delete_btn = delete_btn
        hl.addWidget(delete_btn)
        self.refresh_permissions()

        print_btn = QPushButton("Print / PDF")
        print_btn.setFixedSize(115, _TOOLBAR_BTN_H)
        print_btn.setStyleSheet(_BTN_SECONDARY)
        print_btn.clicked.connect(self._on_print)
        hl.addWidget(print_btn)

        layout.addWidget(header)

        # Filter bar
        filter_bar = QWidget()
        filter_bar.setFixedHeight(48)
        filter_bar.setStyleSheet(
            f"background-color: {_SURFACE}; border-bottom: 1px solid {_BORDER};"
        )
        fl = QHBoxLayout(filter_bar)
        fl.setContentsMargins(16, 0, 16, 0)
        fl.setSpacing(8)

        fl.addWidget(self._flbl("From"))
        self._filter_from = _make_date()
        self._filter_from.setFixedWidth(145)
        fl.addWidget(self._filter_from)

        fl.addWidget(self._flbl("To"))
        self._filter_to = _make_date()
        self._filter_to.setFixedWidth(145)
        fl.addWidget(self._filter_to)

        fl.addWidget(self._flbl("Supplier"))
        self._filter_supplier = _make_combo(max_visible=9, max_height=270, max_width=380)
        self._filter_supplier.setMinimumWidth(160)
        self._filter_supplier.addItem("All Suppliers", None)
        for s in SupplierDAO.get_all():
            self._filter_supplier.addItem(s["supplier_name"], s["id"])
        fl.addWidget(self._filter_supplier)

        filter_btn = QPushButton("Filter")
        filter_btn.setFixedWidth(70)
        filter_btn.setStyleSheet(_BTN_GREEN_SM)
        filter_btn.clicked.connect(self._refresh_history)
        fl.addWidget(filter_btn)

        fl.addStretch()
        layout.addWidget(filter_bar)

        # Table
        self._hist_table = QTableWidget()
        self._hist_table.setColumnCount(8)
        self._hist_table.setHorizontalHeaderLabels([
            "Voucher Type", "Voucher No", "Voucher Date", "Time",
            "Invoice No", "Invoice Date", "Supplier", "Amount"
        ])
        self._hist_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._hist_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._hist_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._hist_table.verticalHeader().setVisible(False)
        self._hist_table.setShowGrid(True)
        self._hist_table.setAlternatingRowColors(False)
        self._hist_table.setSortingEnabled(True)

        hv = self._hist_table.horizontalHeader()
        hv.setStretchLastSection(True)
        hv.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(1, QHeaderView.Stretch)
        hv.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        hv.setSectionResizeMode(6, QHeaderView.Stretch)
        hv.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        hv.setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: none; border-bottom: 2px solid {_ACCENT};"
            f"  padding: 4px 8px; font-weight: bold; font-size: 15px;"
            f"  font-family: 'Segoe UI';"
            f"}}"
        )
        self._hist_table.setStyleSheet(
            f"QTableWidget {{"
            f"  background-color: {_DARK_BG}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; gridline-color: {_BORDER};"
            f"  font-size: 15px; font-family: 'Segoe UI';"
            f"  selection-background-color: {_ACCENT};"
            f"  selection-color: white;"
            f"}}"
            f"QTableWidget::item {{ padding: 2px 6px; }}"
        )
        layout.addWidget(self._hist_table, 1)

        return page

    def _flbl(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(_LABEL_DIM)
        return lbl

    def _refresh_history(self):
        from_date = self._filter_from.date().toString("yyyy-MM-dd")
        to_date = self._filter_to.date().toString("yyyy-MM-dd")
        sup_id = self._filter_supplier.currentData()

        invs = PurchaseDAO.get_all_filtered(
            start_date=from_date, end_date=to_date, supplier_id=sup_id
        )
        self._hist_table.setRowCount(len(invs))
        for i, inv in enumerate(invs):
            self._hist_table.setItem(i, 0, QTableWidgetItem(inv.get("purchase_type", "")))
            raw_vno = inv.get("voucher_no", "")
            vno_item = QTableWidgetItem(_display_voucher_no(raw_vno))
            vno_item.setToolTip(f"Full Voucher: {raw_vno}")
            self._hist_table.setItem(i, 1, vno_item)
            self._hist_table.setItem(i, 2, QTableWidgetItem(inv.get("voucher_date", "")))
            from core.doc_formatter import format_time_12hr
            raw_time = inv.get("voucher_time", "")
            self._hist_table.setItem(i, 3, QTableWidgetItem(format_time_12hr(raw_time)))
            self._hist_table.setItem(i, 4, QTableWidgetItem(inv.get("invoice_no", "")))
            self._hist_table.setItem(i, 5, QTableWidgetItem(inv.get("invoice_date", "")))
            self._hist_table.setItem(i, 6, QTableWidgetItem(inv.get("supplier_name", "") or ""))
            self._hist_table.setItem(i, 7, QTableWidgetItem(f"{inv.get('net_amount', 0.0):.2f}"))
            # Store id as data in first column
            self._hist_table.item(i, 0).setData(Qt.UserRole, inv["id"])

    def _selected_history_id(self) -> int | None:
        rows = self._hist_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        return self._hist_table.item(row, 0).data(Qt.UserRole)

    def _on_new(self):
        self._editing_invoice_id = None
        self._open_invoice_dialog()

    def _on_edit(self):
        try:
            auth.session.require(auth.PERM_EDIT_TRANSACTIONS)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc)); return
        inv_id = self._selected_history_id()
        if not inv_id:
            QMessageBox.information(self, "Edit Purchase", "Please select an invoice to edit.")
            return
        inv = PurchaseDAO.get_by_id(inv_id)
        if not inv:
            QMessageBox.warning(self, "Edit Purchase", "Could not load invoice data.")
            return
        from database.date_lock import is_date_closed
        if is_date_closed(inv.get("voucher_date")):
            QMessageBox.warning(
                self,
                "Day End Closed",
                f"Day End is closed for {inv.get('voucher_date')}. "
                "Editing this purchase is blocked until an Admin unlocks that date in Day End.",
            )
            return
        from database.gst_period_lock import GstPeriodLockedError, assert_period_not_filed
        try:
            assert_period_not_filed(inv.get("voucher_date"), action="edit")
        except GstPeriodLockedError as exc:
            QMessageBox.warning(self, "GST Period Locked", str(exc))
            return
        self._open_invoice_dialog(invoice=inv)

    def _on_print(self):
        invoice_id = self._selected_history_id()
        if not invoice_id:
            QMessageBox.information(self, "Print Purchase", "Please select an invoice to print.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save Purchase Invoice PDF", "purchase_invoice.pdf", "PDF (*.pdf)")
        if not path:
            return
        try:
            output = generate_purchase_invoice(invoice_id, path)
            QMessageBox.information(self, "PDF Saved", f"Purchase invoice saved to:\n{output}")
        except DocumentPrintError as exc:
            QMessageBox.warning(self, "Print Purchase", str(exc))

    def refresh_permissions(self):
        can_del = auth.session.can_delete()
        if hasattr(self, "_delete_btn"):
            self._delete_btn.setEnabled(can_del)
            self._delete_btn.setToolTip("" if can_del else "Requires Delete permission")

    def _on_delete(self):
        try:
            auth.session.require(auth.PERM_DELETE_TRANSACTIONS)
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc)); return
        invoice_id = self._selected_history_id()
        if not invoice_id:
            QMessageBox.information(self, "Delete Purchase", "Please select a purchase invoice to delete.")
            return
        invoice = PurchaseDAO.get_by_id(invoice_id)
        if not invoice:
            QMessageBox.warning(self, "Delete Purchase", "This purchase no longer exists.")
            self._refresh_history(); return
        from database.date_lock import is_date_closed
        if is_date_closed(invoice.get("voucher_date")):
            QMessageBox.warning(
                self,
                "Day End Closed",
                f"Day End is closed for {invoice.get('voucher_date')}. "
                "Deleting this purchase is blocked until an Admin unlocks that date in Day End.",
            )
            return
        from database.gst_period_lock import GstPeriodLockedError, assert_period_not_filed
        try:
            assert_period_not_filed(invoice.get("voucher_date"), action="delete")
        except GstPeriodLockedError as exc:
            QMessageBox.warning(self, "GST Period Locked", str(exc))
            return
        summary = (
            f"Voucher: {invoice.get('voucher_no', '')}\n"
            f"Supplier: {invoice.get('supplier_name', '')}\n"
            f"Net Amount: {invoice.get('net_amount', 0.0):.2f}\n\n"
            "Deleting this purchase will reverse its stock effect, reverse its "
            "accounting/ledger effect, remove the source transaction, and log "
            "this deletion in the audit log.\n\n"
            "This action cannot be undone. Continue?"
        )
        from screens.audit_log_report import DeleteReasonDialog
        dlg = DeleteReasonDialog(
            self,
            title="Confirm Purchase Delete",
            summary=summary,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        reason = dlg.reason()
        if not reason:
            QMessageBox.warning(self, "Delete Reason Required", "Please enter a non-empty reason.")
            return
        try:
            PurchaseDAO.delete_invoice(invoice_id, actor=auth.session.user, reason=reason)
        except (auth.PermissionDenied, Exception) as exc:
            QMessageBox.critical(self, "Delete Purchase Failed", str(exc)); return
        self._hist_table.clearSelection()
        self._refresh_history()
        QMessageBox.information(self, "Purchase Deleted", "Purchase invoice deleted and its effects reversed.")

    def _open_invoice_dialog(self, invoice: dict | None = None):
        dlg = _InvoiceDialog(self, invoice=invoice)
        dlg.exec()
        if dlg.was_saved:
            self._refresh_history()

    # ------------------------------------------------------------------
    # Invoice page (not used directly; dialog-based approach)
    # ------------------------------------------------------------------

    def _build_invoice_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        lbl = QLabel("Invoice entry opens via dialog.")
        lbl.setStyleSheet(f"color: {_TEXT}; font-size: 17px; font-family: 'Segoe UI';")
        lbl.setAlignment(Qt.AlignCenter)
        layout.addWidget(lbl)
        return page

    def refresh_theme(self):
        p = palette()
        self.setStyleSheet(f"background-color: {p['bg']};")
        if hasattr(self, "_filter_supplier"):
            self._filter_supplier.setStyleSheet(_combo_style(p))
        if hasattr(self, "_filter_from"):
            self._filter_from.setStyleSheet(_date_style(p))
        if hasattr(self, "_filter_to"):
            self._filter_to.setStyleSheet(_date_style(p))

