from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from PySide6.QtCore import Qt, QDate, QEvent, QTimer
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QFrame,
)

from database.credit_note_dao import CreditNoteDAO
from database import auth, financial_year
from database.document_printing import DocumentPrintError, generate_credit_note
from database.item_dao import ItemDAO, is_item_tax_empty
from database.purchase_dao import pack_factor
from database.sales_dao import SalesDAO
from database.settings_dao import SettingsDAO
from database.customer_dao import CustomerDAO
from database.tax_structures import (
    compute_gst_split,
    extract_gstin_state_code,
    is_inter_state,
    parse_gst_percent,
)
from core.doc_formatter import format_document_number

from ui.components import ConstrainedComboBox, SearchableComboBox, TableComboBox
from ui.db_retry import call_with_db_lock_retry
from ui.fy_view import confirm_transaction_date, resolve_voucher_no_for_new_date, subscribe_active_fy
from ui.input_rules import attach_uppercase
from ui.theme import combo_subcontrols, date_subcontrols, palette


def _get_palette():
    return palette()


def _safe_float(text: str, default: float = 0.0) -> float:
    try:
        t = str(text).strip()
        return float(t) if t else default
    except (ValueError, TypeError):
        return default


def _parse_header_less(text: str, subtotal: float) -> tuple[float, float]:
    """Parse header Less text into (less_amount, discount_pct).

    Supports percentage format (e.g. '5%', '5.0%') or flat amount (e.g. '10.00', '15').
    Returns (less_amount, discount_pct) rounded to 2 decimal places.
    """
    raw = (text or "").strip()
    if not raw:
        return 0.0, 0.0
    if "%" in raw:
        try:
            pct = float(raw.replace("%", "").strip())
        except ValueError:
            pct = 0.0
        pct = max(0.0, min(100.0, pct))
        less_amt = round(subtotal * (pct / 100.0), 2)
        return less_amt, pct
    else:
        try:
            amt = float(raw)
        except ValueError:
            amt = 0.0
        amt = max(0.0, amt)
        less_amt = min(amt, subtotal) if subtotal > 0 else amt
        return less_amt, 0.0


# ======================================================================
# Return Item line data class
# ======================================================================

class _ReturnItemRow:
    """One line item being returned by customer."""

    def __init__(
        self,
        item_id: int,
        item_name: str,
        stock_batch_id: int,
        batch_no: str,
        expiry: str,
        pack_size: str,
        rate: float,
        mrp: float,
        return_qty: float,
        less_amount: float,
        amount: float,
        return_reason: str,
        price_factor: str = "MRP",
        price_factor_num: float = 1.0,
        gst_percent: float = 0.0,
        taxable_amount: float = 0.0,
        cgst_amount: float = 0.0,
        sgst_amount: float = 0.0,
        igst_amount: float = 0.0,
        tax_empty: bool = False,
        is_quarantined: int = 0,
        refund_basis: str = "",
        net_rate: float = 0.0,
    ):
        self.item_id = item_id
        self.item_name = item_name
        self.stock_batch_id = stock_batch_id
        self.batch_no = batch_no
        self.expiry = expiry
        self.pack_size = pack_size
        self.rate = rate
        self.mrp = mrp
        self.return_qty = return_qty
        self.less_amount = less_amount
        self.amount = amount
        self.return_reason = return_reason
        self.price_factor = price_factor
        self.price_factor_num = price_factor_num
        self.gst_percent = float(gst_percent or 0.0)
        self.taxable_amount = float(taxable_amount or 0.0)
        self.cgst_amount = float(cgst_amount or 0.0)
        self.sgst_amount = float(sgst_amount or 0.0)
        self.igst_amount = float(igst_amount or 0.0)
        self.tax_empty = bool(tax_empty)
        self.is_quarantined = int(is_quarantined or 0)
        self.refund_basis = str(refund_basis or "")
        self.net_rate = float(net_rate or 0.0)

    def to_dict(self) -> dict:
        pf_mode = str(self.price_factor or "MRP").strip().upper()
        pf_num = 0.0 if pf_mode == "RATE" else (0.0 if pf_mode == "NET_RATE" else 1.0)
        return {
            "item_id": self.item_id,
            "stock_batch_id": self.stock_batch_id,
            "batch_no": self.batch_no,
            "expiry": self.expiry,
            "pack_size": self.pack_size,
            "rate": self.rate,
            "mrp": self.mrp,
            "return_qty": self.return_qty,
            "less_amount": self.less_amount,
            "amount": self.amount,
            "return_reason": self.return_reason,
            "price_factor": pf_num,
            "price_factor_num": pf_num,
            "price_factor_mode": pf_mode,
            "gst_percent": self.gst_percent,
            "taxable_amount": self.taxable_amount,
            "cgst_amount": self.cgst_amount,
            "sgst_amount": self.sgst_amount,
            "igst_amount": self.igst_amount,
            "is_quarantined": self.is_quarantined,
            "refund_basis": self.refund_basis,
        }


# ======================================================================
# Item Entry Bar for Credit Note
# ======================================================================

class _ItemEntryBar(QWidget):
    """Horizontal bar matching Pharma-WINNER customer return item entry row."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._customer_id: int | None = None
        self._build_ui()

    def _build_ui(self):
        p = _get_palette()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(4)

        # Labels row
        lbl_row = QHBoxLayout()
        lbl_row.setContentsMargins(0, 0, 0, 0)
        lbl_row.setSpacing(4)

        def _make_lbl(text: str, width: int | None = None, bold: bool = False):
            l = QLabel(text)
            f = "bold" if bold else "normal"
            l.setStyleSheet(f"color: {p['text']}; font-size: 13px; font-weight: {f}; font-family: 'Segoe UI';")
            if width:
                l.setFixedWidth(width)
            return l

        lbl_item = _make_lbl("* Item Name", bold=True)
        lbl_item.setMinimumWidth(240)
        lbl_row.addWidget(lbl_item, 1)
        lbl_row.addWidget(_make_lbl("Batch #", 180))
        lbl_row.addWidget(_make_lbl("Expiry", 82))
        lbl_row.addWidget(_make_lbl("Pack Size", 70))
        lbl_row.addWidget(_make_lbl("Rate", 75))
        lbl_row.addWidget(_make_lbl("MRP", 75))
        lbl_row.addWidget(_make_lbl("Return Qty", 75))
        lbl_row.addWidget(_make_lbl("Less", 70))
        lbl_row.addWidget(_make_lbl("Return Reason", 135))
        lbl_row.addWidget(_make_lbl("Price Factor", 88))
        lbl_row.addWidget(_make_lbl("", 46))
        layout.addLayout(lbl_row)

        # Controls row (full width: Item Name stretches to fill available width)
        ctrl_row = QHBoxLayout()
        ctrl_row.setContentsMargins(0, 0, 0, 0)
        ctrl_row.setSpacing(4)

        self.item_combo = SearchableComboBox(placeholder="Type medicine name to search...")
        self.item_combo.setMinimumWidth(240)
        attach_uppercase(self.item_combo)
        ctrl_row.addWidget(self.item_combo, 1)

        self.batch_combo = TableComboBox(placeholder="-- Select Batch --", min_width=320)
        self.batch_combo.setFixedWidth(180)
        self.batch_combo.currentIndexChanged.connect(self._on_batch_changed)
        ctrl_row.addWidget(self.batch_combo)

        self.expiry_edit = QLineEdit()
        self.expiry_edit.setFixedWidth(82)
        self.expiry_edit.setReadOnly(True)
        self.expiry_edit.setFocusPolicy(Qt.NoFocus)
        self.expiry_edit.setAlignment(Qt.AlignCenter)
        ctrl_row.addWidget(self.expiry_edit)

        self.pack_edit = QLineEdit()
        self.pack_edit.setFixedWidth(70)
        self.pack_edit.setReadOnly(True)
        self.pack_edit.setFocusPolicy(Qt.NoFocus)
        self.pack_edit.setAlignment(Qt.AlignCenter)
        ctrl_row.addWidget(self.pack_edit)

        self.rate_edit = QLineEdit("0.00")
        self.rate_edit.setFixedWidth(75)
        self.rate_edit.setAlignment(Qt.AlignRight)
        ctrl_row.addWidget(self.rate_edit)

        self.mrp_edit = QLineEdit("0.00")
        self.mrp_edit.setFixedWidth(75)
        self.mrp_edit.setReadOnly(True)
        self.mrp_edit.setFocusPolicy(Qt.NoFocus)
        self.mrp_edit.setAlignment(Qt.AlignRight)
        ctrl_row.addWidget(self.mrp_edit)

        self.qty_edit = QLineEdit("1")
        self.qty_edit.setFixedWidth(75)
        self.qty_edit.setAlignment(Qt.AlignCenter)
        ctrl_row.addWidget(self.qty_edit)

        self.less_edit = QLineEdit("0.00")
        self.less_edit.setFixedWidth(70)
        self.less_edit.setAlignment(Qt.AlignRight)
        self.less_edit.setToolTip("Flat less amount deducted from line total: Qty × (MRP or Rate) / Pack - Less")
        ctrl_row.addWidget(self.less_edit)

        self.reason_combo = ConstrainedComboBox()
        self.reason_combo.setFixedWidth(135)
        self.reason_combo.addItems([
            "Sales Return",
            "Damaged",
            "Expired",
            "Expiry Return",
            "Breakage/Damage",
            "Customer Exchange",
            "Other",
        ])
        ctrl_row.addWidget(self.reason_combo)

        self.price_factor_combo = ConstrainedComboBox()
        self.price_factor_combo.setFixedWidth(88)
        self.price_factor_combo.addItems(["MRP", "RATE"])
        ctrl_row.addWidget(self.price_factor_combo)

        self.add_btn = QPushButton("Add")
        self.add_btn.setToolTip("Add item to return list")
        self.add_btn.setFixedWidth(46)
        self.add_btn.setFixedHeight(30)
        self.add_btn.setAutoDefault(False)
        self.add_btn.setDefault(False)
        self.add_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['accent']}; color: white; "
            f"font-weight: bold; font-size: 13px; border: none; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: {p['accent_hover']}; }}"
        )
        ctrl_row.addWidget(self.add_btn)

        layout.addLayout(ctrl_row)

        self.item_combo.selection_changed.connect(self._on_item_selected)
        if self.item_combo.lineEdit():
            self.item_combo.lineEdit().textEdited.connect(self._on_item_text_edited)
            self.item_combo.lineEdit().installEventFilter(self)
        self.item_combo.installEventFilter(self)

        if self.batch_combo.lineEdit():
            self.batch_combo.lineEdit().installEventFilter(self)
        self.batch_combo.installEventFilter(self)

        # Wire keyboard chain across entry row: Item -> Batch -> Qty -> Rate -> Add -> next item
        self.item_combo.completionAccepted.connect(self._focus_batch)
        self.item_combo.returnPressed.connect(self._focus_batch)
        self.batch_combo.completionAccepted.connect(self._focus_qty)
        self.batch_combo.returnPressed.connect(self._focus_qty)
        self.qty_edit.returnPressed.connect(self._focus_rate)
        self.rate_edit.returnPressed.connect(self.add_btn.click)
        self.less_edit.returnPressed.connect(self.add_btn.click)
        self.qty_edit.installEventFilter(self)
        self.rate_edit.installEventFilter(self)
        self.less_edit.installEventFilter(self)

    def _focus_batch(self):
        line = self.batch_combo.lineEdit()
        if line is not None:
            line.setFocus()
            line.selectAll()
        else:
            self.batch_combo.setFocus()

    def _focus_qty(self):
        self.qty_edit.setFocus()
        self.qty_edit.selectAll()

    def _focus_rate(self):
        self.rate_edit.setFocus()
        self.rate_edit.selectAll()

    def _commit_batch_and_focus_qty(self):
        if hasattr(self.batch_combo, "_popup_frame") and self.batch_combo._popup_frame.isVisible():
            idx = self.batch_combo.table_view.currentIndex()
            if not idx.isValid():
                start = 1 if (self.batch_combo._table_model.rowCount() > 1 and self.batch_combo.itemData(0) is None and self.batch_combo.itemText(0).startswith("--")) else 0
                for r in range(start, self.batch_combo._table_model.rowCount()):
                    if not self.batch_combo.table_view.isRowHidden(r):
                        idx = self.batch_combo._table_model.index(r, 0)
                        break
            if idx.isValid():
                self.batch_combo._commit_row(idx.row(), emit_completion=True)
            self.batch_combo.hidePopup()
        self._focus_qty()

    def eventFilter(self, watched, event):
        if hasattr(self, "item_combo") and (watched is self.item_combo or (self.item_combo.lineEdit() and watched is self.item_combo.lineEdit())):
            if event.type() == QEvent.MouseButtonPress:
                line = self.item_combo.lineEdit()
                if line:
                    QTimer.singleShot(0, line.selectAll)
                if not self.item_combo.completer().popup().isVisible():
                    QTimer.singleShot(50, self.item_combo.show_all_suggestions)
            elif event.type() == QEvent.KeyPress:
                key = event.key()
                if key in (Qt.Key_Return, Qt.Key_Enter):
                    self._commit_item_and_focus_batch()
                    return True
                elif key == Qt.Key_Tab and not (event.modifiers() & Qt.ShiftModifier):
                    self._commit_item_and_focus_batch()
                    return True
        elif hasattr(self, "batch_combo") and (watched is self.batch_combo or (self.batch_combo.lineEdit() and watched is self.batch_combo.lineEdit())):
            if event.type() == QEvent.MouseButtonPress:
                line = self.batch_combo.lineEdit()
                if line:
                    QTimer.singleShot(0, line.selectAll)
                if self.batch_combo.count() > 1 and not getattr(self.batch_combo, "_popup_frame", None):
                    QTimer.singleShot(50, self.batch_combo.showPopup)
            elif event.type() == QEvent.KeyPress:
                key = event.key()
                if key in (Qt.Key_Return, Qt.Key_Enter):
                    self._commit_batch_and_focus_qty()
                    return True
                elif key == Qt.Key_Tab and not (event.modifiers() & Qt.ShiftModifier):
                    self._commit_batch_and_focus_qty()
                    return True
                elif key == Qt.Key_Backtab or (key == Qt.Key_Tab and (event.modifiers() & Qt.ShiftModifier)):
                    if hasattr(self.batch_combo, "_popup_frame") and self.batch_combo._popup_frame.isVisible():
                        self.batch_combo.hidePopup()
                    if self.item_combo.lineEdit():
                        self.item_combo.lineEdit().setFocus()
                        self.item_combo.lineEdit().selectAll()
                    else:
                        self.item_combo.setFocus()
                    return True
        elif hasattr(self, "qty_edit") and watched is self.qty_edit:
            if event.type() == QEvent.KeyPress:
                key = event.key()
                if key == Qt.Key_Backtab or (key == Qt.Key_Tab and (event.modifiers() & Qt.ShiftModifier)):
                    if self.batch_combo.lineEdit():
                        self.batch_combo.lineEdit().setFocus()
                        self.batch_combo.lineEdit().selectAll()
                    else:
                        self.batch_combo.setFocus()
                    return True
        elif hasattr(self, "rate_edit") and watched is self.rate_edit:
            if event.type() == QEvent.KeyPress:
                key = event.key()
                if key == Qt.Key_Backtab or (key == Qt.Key_Tab and (event.modifiers() & Qt.ShiftModifier)):
                    self.qty_edit.setFocus()
                    self.qty_edit.selectAll()
                    return True
        elif hasattr(self, "less_edit") and watched is self.less_edit:
            if event.type() == QEvent.KeyPress:
                key = event.key()
                if key == Qt.Key_Backtab or (key == Qt.Key_Tab and (event.modifiers() & Qt.ShiftModifier)):
                    self.rate_edit.setFocus()
                    self.rate_edit.selectAll()
                    return True
        return super().eventFilter(watched, event)

    def _on_item_text_edited(self, text: str):
        # As soon as user modifies item search text, clear batch combo and batch fields
        # so previous item's batches never linger!
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        self.batch_combo.blockSignals(False)
        self._clear_batch_fields()
        line = self.batch_combo.lineEdit()
        if line:
            line.setPlaceholderText("Select item first")

    def _commit_item_and_focus_batch(self):
        completer = self.item_combo.completer()
        popup = completer.popup() if completer else None
        committed = False
        if popup and popup.isVisible():
            cur_idx = popup.currentIndex()
            if cur_idx.isValid() and cur_idx.data(Qt.UserRole) is not None:
                self.item_combo._on_completer_index_activated(cur_idx)
                committed = True
            elif self.item_combo._completer_model.rowCount() > 0:
                first_idx = self.item_combo._completer_model.index(0, 0)
                if first_idx.isValid() and first_idx.data(Qt.UserRole) is not None:
                    self.item_combo._on_completer_index_activated(first_idx)
                    committed = True
            popup.hide()

        if not committed:
            self.item_combo.resolve_text()

        item_id = self.item_combo.currentData()
        if item_id:
            self._reload_batches(int(item_id))
            self.batch_combo.lineEdit().setFocus()
            if self.batch_combo.count() > 1:
                QTimer.singleShot(50, self.batch_combo.show_all_suggestions)

    def set_customer_id(self, customer_id: int | None):
        self._customer_id = customer_id
        item_id = self.item_combo.currentData()
        if item_id:
            self._reload_batches(int(item_id))

    def load_items(self):
        items = ItemDAO.get_items_for_selector()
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

    def _on_item_selected(self, item_id: object):
        if not item_id:
            self.batch_combo.blockSignals(True)
            self.batch_combo.clear()
            self.batch_combo.blockSignals(False)
            self._clear_batch_fields()
            line = self.batch_combo.lineEdit()
            if line:
                line.setPlaceholderText("Select item first")
            return
        self._reload_batches(int(item_id))

    def _reload_batches(self, item_id: int):
        self.batch_combo.blockSignals(True)
        self.batch_combo.clear()
        self._clear_batch_fields()

        batches = CreditNoteDAO.get_batches_for_customer_item(self._customer_id, item_id)
        if not batches:
            batches = SalesDAO.get_stock_batches_for_item(item_id)

        # Sort so active unexpired stock batches (same as Counter Sale) come first,
        # followed by other batches for this item
        def _batch_sort_key(b):
            stock = float(b.get("stock_qty", 0.0) or 0.0)
            is_exp = bool(b.get("is_expired"))
            exp = b.get("expiry", "") or ""
            if stock > 0 and not is_exp:
                return (0, exp, b.get("batch_no", ""))
            elif stock > 0:
                return (1, exp, b.get("batch_no", ""))
            else:
                return (2, exp, b.get("batch_no", ""))

        batches.sort(key=_batch_sort_key)

        self.batch_combo.addItem("-- Select Batch --", None)
        for b in batches:
            b_no = b.get("batch_no", "")
            self.batch_combo.addItem(b_no, b, raw_name=b_no, row_data=b)

        self.batch_combo.blockSignals(False)

        line_edit = self.batch_combo.lineEdit()
        if len(batches) == 1:
            self.batch_combo.setCurrentIndex(1)
            self._on_batch_selected(batches[0])
        else:
            self.batch_combo.setCurrentIndex(0)
            if line_edit:
                line_edit.clear()
                if len(batches) == 0:
                    line_edit.setPlaceholderText("No batches available")
                else:
                    line_edit.setPlaceholderText("Select batch")

    def _on_batch_selected(self, batch_data: object):
        if not batch_data or not isinstance(batch_data, dict):
            self._clear_batch_fields()
            return
        b = batch_data
        self.expiry_edit.setText(b.get("expiry", "") or "")
        self.pack_edit.setText(str(b.get("pack_size") or "1"))
        self.rate_edit.setText(f"{b.get('purchase_rate', 0.0):.2f}")
        self.mrp_edit.setText(f"{b.get('mrp', 0.0):.2f}")
        line_edit = self.batch_combo.lineEdit()
        if line_edit:
            line_edit.setCursorPosition(0)

    def _on_batch_changed(self, idx: int):
        b = self.batch_combo.currentData()
        self._on_batch_selected(b)

    def _clear_batch_fields(self):
        self.expiry_edit.clear()
        self.pack_edit.clear()
        self.rate_edit.setText("0.00")
        self.mrp_edit.setText("0.00")
        self.qty_edit.setText("1")
        self.less_edit.setText("0.00")

    def clear(self):
        self.item_combo.clear_selection()
        self.batch_combo.clear()
        self._clear_batch_fields()
        self.qty_edit.setText("1")
        self.rate_edit.setText("0.00")
        self.less_edit.setText("0.00")
        if self.reason_combo.count() > 0:
            self.reason_combo.setCurrentIndex(0)
        idx_mrp = self.price_factor_combo.findText("MRP")
        if idx_mrp >= 0:
            self.price_factor_combo.setCurrentIndex(idx_mrp)
        line = self.batch_combo.lineEdit()
        if line:
            line.setPlaceholderText("Select item first")

    def get_current_data(self) -> dict | None:
        item_id = self.item_combo.currentData()
        batch_data = self.batch_combo.currentData()
        if not item_id or not batch_data:
            return None

        return {
            "item_id": int(item_id),
            "item_name": self.item_combo.currentText(),
            "stock_batch_id": batch_data["id"],
            "batch_no": batch_data["batch_no"],
            "expiry": self.expiry_edit.text().strip(),
            "pack_size": self.pack_edit.text().strip() or "1",
            "rate": _safe_float(self.rate_edit.text(), 0.0),
            "mrp": _safe_float(self.mrp_edit.text(), 0.0),
            "return_qty": _safe_float(self.qty_edit.text(), 0.0),
            "less_amount": max(0.0, _safe_float(self.less_edit.text(), 0.0)),
            "return_reason": self.reason_combo.currentText(),
            "price_factor": self.price_factor_combo.currentText(),
            "available_stock": float(batch_data.get("stock_qty", 0.0)),
            "net_rate": float(batch_data.get("net_rate", 0.0) or 0.0),
        }


# ======================================================================
# Credit Note Entry Dialog (Modal Form)
# ======================================================================

class _CreditNoteEntryDialog(QDialog):
    """Modal dialog for creating / editing a credit note."""

    def __init__(self, parent: QWidget | None = None, *, cn: dict | None = None):
        super().__init__(parent)
        self._cn = cn
        self._saved = False
        self._item_rows: list[_ReturnItemRow] = []

        title_text = "Edit Credit Note" if cn else "New Credit Note"
        self.setWindowTitle(f"Credit Note - {title_text}")
        self.setMinimumWidth(1024)
        self.setMinimumHeight(600)
        self.setModal(True)

        p = _get_palette()
        self.setStyleSheet(
            f"QDialog {{ background-color: {p['surface']}; color: {p['text']}; }}"
            f"QLineEdit, QDateEdit, QComboBox {{ background-color: {p['surface']}; color: {p['text']}; "
            f"border: 1px solid {p['border']}; border-radius: 2px; padding: 4px; font-size: 13px; font-family: 'Segoe UI'; }}"
            f"QLineEdit:focus, QDateEdit:focus, QComboBox:focus {{ border: 1px solid {p['accent']}; }}"
            + date_subcontrols(p, width=22)
            + combo_subcontrols(p, width=22)
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # 1. Top banner strip (Pharma-WINNER style)
        self._build_top_banner(root, title_text)

        # 2. Header row (Type, Date, Customer, Less)
        self._build_header_row(root)

        # 2b. Return Rules row (Original Bill / No-Bill Reason / Mode indicator)
        self._build_return_rules_row(root)

        # 3. Item Entry Bar
        self._entry_bar = _ItemEntryBar(self)
        self._entry_bar.add_btn.clicked.connect(self._on_add_item)
        root.addWidget(self._entry_bar)

        # 4. Items table + GST warning/summary strip
        self._build_items_table(root)

        self._gst_info_row = QWidget()
        self._gst_info_row.setStyleSheet("background: transparent;")
        gst_info_layout = QHBoxLayout(self._gst_info_row)
        gst_info_layout.setContentsMargins(2, 2, 2, 0)
        gst_info_layout.setSpacing(12)

        self._tax_warning_label = QLabel("")
        self._tax_warning_label.setWordWrap(False)
        self._tax_warning_label.setStyleSheet(
            f"color: {p['warning']}; font-size: 12px; font-weight: bold;"
            f"font-family: 'Segoe UI'; background: transparent;"
        )
        self._tax_warning_label.setVisible(False)
        gst_info_layout.addWidget(self._tax_warning_label, 1)

        self._gst_summary_label = QLabel("")
        self._gst_summary_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._gst_summary_label.setStyleSheet(
            f"color: {p['text_dim']}; font-size: 12px; font-weight: bold;"
            f"font-family: 'Segoe UI'; background: transparent;"
        )
        gst_info_layout.addWidget(self._gst_summary_label, 0)
        self._gst_info_row.setVisible(False)
        root.addWidget(self._gst_info_row)

        # 4b. Exchange Price Difference row (optional)
        self._build_exchange_row(root)

        # 5. Bottom summary bar
        self._build_bottom_bar(root)

        # Load initial data with cascade suppression
        self._populating = True
        try:
            self._item_tax_cache = ItemDAO.get_tax_lookup()
            self._load_customers()
            self._entry_bar.load_items()

            if cn:
                self._populate_cn(cn)
            else:
                self._init_new_cn()
        finally:
            self._populating = False
        self._recalc_totals()
        subscribe_active_fy(self, self.refresh_active_financial_year)

    def refresh_active_financial_year(self, fy: dict | None = None):
        if not getattr(self, "_cn", None):
            self._refresh_voucher_no()

    def _refresh_voucher_no(self):
        from core.doc_formatter import format_document_number

        full_vno = CreditNoteDAO.generate_next_voucher_no()
        self._full_voucher_no = full_vno
        self.voucher_no_lbl.setText(format_document_number(full_vno))
        self.voucher_no_lbl.setToolTip(f"Full Voucher: {full_vno}")

    def _build_top_banner(self, parent_layout: QVBoxLayout, title_text: str):
        p = _get_palette()
        banner = QFrame()
        banner.setFixedHeight(42)
        banner.setStyleSheet(
            f"background-color: {p['accent']}; border-radius: 3px; color: white;"
        )
        bl = QHBoxLayout(banner)
        bl.setContentsMargins(12, 0, 12, 0)
        bl.setSpacing(16)

        self.title_lbl = QLabel(title_text)
        self.title_lbl.setStyleSheet("font-size: 16px; font-weight: bold; color: white; background: transparent;")
        bl.addWidget(self.title_lbl)

        bl.addStretch()

        bl.addWidget(self._banner_lbl("Voucher No"))
        self.voucher_no_lbl = QLabel("")
        self.voucher_no_lbl.setStyleSheet("font-size: 15px; font-weight: bold; color: white; background: transparent;")
        bl.addWidget(self.voucher_no_lbl)

        bl.addWidget(self._banner_lbl("Date"))
        self.banner_date_lbl = QLabel("")
        self.banner_date_lbl.setStyleSheet("font-size: 14px; font-weight: bold; color: white; background: transparent;")
        bl.addWidget(self.banner_date_lbl)

        bl.addWidget(self._banner_lbl("Time"))
        self.banner_time_lbl = QLabel("")
        self.banner_time_lbl.setStyleSheet("font-size: 14px; font-weight: bold; color: white; background: transparent;")
        bl.addWidget(self.banner_time_lbl)

        parent_layout.addWidget(banner)

    def _banner_lbl(self, text: str) -> QLabel:
        lbl = QLabel(text + ":")
        lbl.setStyleSheet("color: #e0f2fe; font-size: 13px; font-weight: bold; background: transparent;")
        return lbl

    def _build_header_row(self, parent_layout: QVBoxLayout):
        p = _get_palette()
        frame = QFrame()
        frame.setObjectName("cnHeaderFrame")
        frame.setStyleSheet(
            f"QFrame#cnHeaderFrame {{ background-color: {p['surface']}; border: 1px solid {p['border']}; border-radius: 3px; }}"
        )
        hl = QHBoxLayout(frame)
        hl.setContentsMargins(10, 8, 10, 8)
        hl.setSpacing(12)

        def _hdr_lbl(text: str):
            l = QLabel(text)
            l.setStyleSheet(f"color: {p['text']}; font-size: 13px; font-weight: bold; background: transparent;")
            return l

        hl.addWidget(_hdr_lbl("Type :"))
        self.type_combo = ConstrainedComboBox()
        self.type_combo.addItems(["Customer"])
        self.type_combo.setFixedWidth(110)
        hl.addWidget(self.type_combo)

        hl.addWidget(_hdr_lbl("Date :"))
        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat("dd/MM/yyyy")
        self.date_edit.setFixedWidth(120)
        self.date_edit.dateChanged.connect(self._on_date_changed)
        hl.addWidget(self.date_edit)

        hl.addWidget(_hdr_lbl("Customer :"))
        self.customer_combo = SearchableComboBox(placeholder="-- Select Customer --")
        self.customer_combo.setMinimumWidth(320)
        self.customer_combo.selection_changed.connect(self._on_customer_changed)
        self.customer_combo.returnPressed.connect(self._focus_entry_item)
        hl.addWidget(self.customer_combo, 1)

        hl.addWidget(_hdr_lbl("Less :"))
        self.header_less_edit = QLineEdit("0%")
        self.header_less_edit.setFixedWidth(80)
        self.header_less_edit.setAlignment(Qt.AlignRight)
        self.header_less_edit.setToolTip("Discount percentage (e.g. 5%) or flat amount (e.g. 10.00)")
        self.header_less_edit.textChanged.connect(self._on_header_less_changed)
        self.header_less_edit.returnPressed.connect(self._focus_entry_item)
        hl.addWidget(self.header_less_edit)

        parent_layout.addWidget(frame)

    def _build_return_rules_row(self, parent_layout: QVBoxLayout):
        p = _get_palette()
        frame = QFrame()
        frame.setObjectName("cnRulesFrame")
        frame.setStyleSheet(
            f"QFrame#cnRulesFrame {{ background-color: {p['surface']}; border: 1px solid {p['border']}; border-radius: 3px; }}"
        )
        rl = QHBoxLayout(frame)
        rl.setContentsMargins(10, 5, 10, 5)
        rl.setSpacing(10)

        def _lbl(text: str):
            l = QLabel(text)
            l.setStyleSheet(
                f"color: {p['text']}; font-size: 12px; font-weight: bold; background: transparent;"
            )
            return l

        self._orig_bill_id: int | None = None
        rl.addWidget(_lbl("Orig Bill No :"))
        self.orig_bill_no_edit = QLineEdit()
        self.orig_bill_no_edit.setFixedWidth(180)
        self.orig_bill_no_edit.setPlaceholderText("Optional bill no.")
        self.orig_bill_no_edit.setToolTip("Link original sales bill number (leave blank for No-Bill return)")
        self.orig_bill_no_edit.textChanged.connect(self._on_return_rule_inputs_changed)
        rl.addWidget(self.orig_bill_no_edit)

        self.no_bill_cb = QCheckBox("No-Bill Return (NetRate · Admin)")
        self.no_bill_cb.setStyleSheet(
            f"color: {p['text']}; font-size: 12px; font-weight: bold; background: transparent;"
        )
        self.no_bill_cb.toggled.connect(self._on_return_rule_inputs_changed)
        rl.addWidget(self.no_bill_cb)

        rl.addWidget(_lbl("No-Bill Reason :"))
        self.no_bill_reason_edit = QLineEdit()
        self.no_bill_reason_edit.setPlaceholderText("Mandatory when no original bill is linked")
        self.no_bill_reason_edit.textChanged.connect(self._on_return_rule_inputs_changed)
        rl.addWidget(self.no_bill_reason_edit, 1)

        self.refund_basis_badge = QLabel("BILL RATE")
        self.refund_basis_badge.setStyleSheet(
            f"color: {p['accent']}; font-size: 11px; font-weight: bold; "
            f"border: 1px solid {p['accent']}; border-radius: 3px; padding: 2px 6px; background: transparent;"
        )
        rl.addWidget(self.refund_basis_badge)

        parent_layout.addWidget(frame)

    def _build_exchange_row(self, parent_layout: QVBoxLayout):
        p = _get_palette()
        frame = QFrame()
        frame.setObjectName("cnExchangeFrame")
        frame.setStyleSheet(
            f"QFrame#cnExchangeFrame {{ background-color: {p['surface']}; border: 1px solid {p['border']}; border-radius: 3px; }}"
        )
        el = QHBoxLayout(frame)
        el.setContentsMargins(10, 5, 10, 5)
        el.setSpacing(10)

        def _lbl(text: str):
            l = QLabel(text)
            l.setStyleSheet(
                f"color: {p['text']}; font-size: 12px; font-weight: bold; background: transparent;"
            )
            return l

        self._exchange_sale_id: int | None = None
        el.addWidget(_lbl("Exchange Sale Amt :"))
        self.exchange_sale_amt_edit = QLineEdit("0.00")
        self.exchange_sale_amt_edit.setFixedWidth(100)
        self.exchange_sale_amt_edit.setAlignment(Qt.AlignRight)
        self.exchange_sale_amt_edit.setToolTip("Replacement sale invoice total (0.00 if not an exchange)")
        self.exchange_sale_amt_edit.textChanged.connect(self._update_exchange_diff)
        el.addWidget(self.exchange_sale_amt_edit)

        el.addWidget(_lbl("Price Diff :"))
        self.exchange_diff_edit = QLineEdit("0.00")
        self.exchange_diff_edit.setReadOnly(True)
        self.exchange_diff_edit.setFixedWidth(100)
        self.exchange_diff_edit.setAlignment(Qt.AlignRight)
        self.exchange_diff_edit.setToolTip("Exchange Sale Amount - Return Total Amount")
        el.addWidget(self.exchange_diff_edit)

        self.exchange_diff_hint = QLabel("")
        self.exchange_diff_hint.setStyleSheet(
            f"color: {p['text_dim']}; font-size: 12px; font-weight: bold; background: transparent;"
        )
        el.addWidget(self.exchange_diff_hint)

        el.addStretch()

        el.addWidget(_lbl("Diff Mode :"))
        self.exchange_diff_mode_combo = ConstrainedComboBox()
        self.exchange_diff_mode_combo.setFixedWidth(110)
        self.exchange_diff_mode_combo.addItems(["", "Cash", "UPI", "Card", "Credit"])
        el.addWidget(self.exchange_diff_mode_combo)

        parent_layout.addWidget(frame)

    def _on_return_rule_inputs_changed(self):
        if getattr(self, "_populating", False):
            return
        p = _get_palette()
        bill_no = self.orig_bill_no_edit.text().strip() if hasattr(self, "orig_bill_no_edit") else ""
        if bill_no:
            if hasattr(self, "no_bill_cb") and self.no_bill_cb.isChecked():
                self.no_bill_cb.blockSignals(True)
                self.no_bill_cb.setChecked(False)
                self.no_bill_cb.blockSignals(False)
            self.no_bill_reason_edit.setEnabled(False)
            self.refund_basis_badge.setText("BILL RATE")
            self.refund_basis_badge.setStyleSheet(
                f"color: {p['accent']}; font-size: 11px; font-weight: bold; "
                f"border: 1px solid {p['accent']}; border-radius: 3px; padding: 2px 6px; background: transparent;"
            )
        else:
            self.no_bill_reason_edit.setEnabled(True)
            is_explicit_nb = hasattr(self, "no_bill_cb") and self.no_bill_cb.isChecked()
            if is_explicit_nb or self.no_bill_reason_edit.text().strip():
                self.refund_basis_badge.setText("NET RATE (ADMIN)")
                self.refund_basis_badge.setStyleSheet(
                    f"color: {p['warning']}; font-size: 11px; font-weight: bold; "
                    f"border: 1px solid {p['warning']}; border-radius: 3px; padding: 2px 6px; background: transparent;"
                )
            else:
                self.refund_basis_badge.setText("NO BILL -> NET RATE")
                self.refund_basis_badge.setStyleSheet(
                    f"color: {p['text_dim']}; font-size: 11px; font-weight: bold; "
                    f"border: 1px solid {p['border']}; border-radius: 3px; padding: 2px 6px; background: transparent;"
                )

    def _update_exchange_diff(self):
        if not hasattr(self, "exchange_sale_amt_edit"):
            return
        ex_amt = max(0.0, _safe_float(self.exchange_sale_amt_edit.text(), 0.0))
        ret_total = _safe_float(self.total_amount_val.text(), 0.0) if hasattr(self, "total_amount_val") else 0.0
        if ex_amt <= 0 and not getattr(self, "_exchange_sale_id", None):
            self.exchange_diff_edit.setText("0.00")
            self.exchange_diff_hint.setText("")
            return
        diff = CreditNoteDAO.compute_exchange_difference(ex_amt, ret_total)
        self.exchange_diff_edit.setText(f"{diff:.2f}")
        if diff > 0:
            self.exchange_diff_hint.setText("Customer Pays Extra")
        elif diff < 0:
            self.exchange_diff_hint.setText("Shop Refunds Balance")
        else:
            self.exchange_diff_hint.setText("Even Exchange")

    def _focus_entry_item(self):
        if hasattr(self, "_entry_bar"):
            if hasattr(self._entry_bar.item_combo, "lineEdit") and self._entry_bar.item_combo.lineEdit():
                self._entry_bar.item_combo.lineEdit().setFocus()
                self._entry_bar.item_combo.lineEdit().selectAll()
            else:
                self._entry_bar.item_combo.setFocus()

    def _build_items_table(self, parent_layout: QVBoxLayout):
        p = _get_palette()
        self._table = QTableWidget()
        self._table.setColumnCount(12)
        self._table.setHorizontalHeaderLabels([
            "ItemName", "PackSize", "BatchNo", "Expiry", "Rate", "MRP",
            "Qty", "DiscAmt", "Amount", "Reason", "Factor", "Del"
        ])
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(True)
        self._table.setAlternatingRowColors(False)

        hv = self._table.horizontalHeader()
        hv.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 12):
            hv.setSectionResizeMode(i, QHeaderView.ResizeToContents)

        hv.setStyleSheet(
            f"QHeaderView::section {{ background-color: {p['surface']}; color: {p['text']}; "
            f"border: 1px solid {p['border']}; border-bottom: 2px solid {p['accent']}; "
            f"padding: 4px; font-weight: bold; font-size: 13px; font-family: 'Segoe UI'; }}"
        )
        self._table.setStyleSheet(
            f"QTableWidget {{ background-color: {p['surface']}; color: {p['text']}; "
            f"border: 1px solid {p['border']}; gridline-color: {p['border']}; "
            f"selection-background-color: {p['accent']}; selection-color: white; font-size: 13px; }}"
            f"QTableWidget::item {{ padding: 3px 6px; }}"
        )
        parent_layout.addWidget(self._table, 1)

    def _build_bottom_bar(self, parent_layout: QVBoxLayout):
        p = _get_palette()
        bar = QFrame()
        bar.setStyleSheet(f"background-color: {p['surface']}; border-top: 1px solid {p['border']};")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(10, 8, 10, 4)
        bl.setSpacing(16)

        def _bot_lbl(text: str):
            l = QLabel(text)
            l.setStyleSheet(f"color: {p['text']}; font-size: 13px; font-weight: bold; background: transparent;")
            return l

        bl.addWidget(_bot_lbl("Total Items :"))
        self.total_items_val = QLineEdit("0")
        self.total_items_val.setReadOnly(True)
        self.total_items_val.setFixedWidth(70)
        self.total_items_val.setAlignment(Qt.AlignCenter)
        bl.addWidget(self.total_items_val)

        bl.addWidget(_bot_lbl("Total Amount :"))
        self.total_amount_val = QLineEdit("0.00")
        self.total_amount_val.setReadOnly(True)
        self.total_amount_val.setFixedWidth(110)
        self.total_amount_val.setAlignment(Qt.AlignRight)
        self.total_amount_val.setStyleSheet(f"font-weight: bold; color: {p['accent']}; font-size: 14px;")
        bl.addWidget(self.total_amount_val)

        self.add_to_ledger_cb = QCheckBox("Amount Add to Ledger")
        self.add_to_ledger_cb.setStyleSheet(f"color: {p['text']}; font-size: 13px; font-weight: bold;")
        bl.addWidget(self.add_to_ledger_cb)

        bl.addStretch()

        self.save_btn = QPushButton("Save")
        self.save_btn.setFixedWidth(100)
        self.save_btn.setFixedHeight(32)
        self.save_btn.setAutoDefault(False)
        self.save_btn.setDefault(False)
        self.save_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['accent']}; color: white; "
            f"font-weight: bold; font-size: 14px; border: none; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: {p['accent_hover']}; }}"
        )
        self.save_btn.clicked.connect(self._on_save)
        bl.addWidget(self.save_btn)

        self.close_btn = QPushButton("Close")
        self.close_btn.setFixedWidth(100)
        self.close_btn.setFixedHeight(32)
        self.close_btn.setAutoDefault(False)
        self.close_btn.setDefault(False)
        self.close_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['border']}; color: {p['text']}; "
            f"font-size: 14px; border: none; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: #94a3b8; }}"
        )
        self.close_btn.clicked.connect(self.reject)
        bl.addWidget(self.close_btn)

        parent_layout.addWidget(bar)

    def _load_customers(self):
        customers = CustomerDAO.get_all()
        self._customer_cache = {c["id"]: c for c in customers}
        items = [(c["customer_name"], c["id"]) for c in customers]
        self.customer_combo.populate(items)

        # Default to WALKIN as seen in Pharma-WINNER reference
        walkin_id = next(
            (c["id"] for c in customers if (c.get("customer_name") or "").strip().upper() in ("WALKIN", "WALKIN CUSTOMER") or (c.get("customer_name") or "").strip().upper().startswith("WALKIN")),
            None
        )
        if walkin_id is not None and not self._cn:
            self.customer_combo.set_selected_id(walkin_id)

    def _on_customer_changed(self, customer_id: object):
        cid = int(customer_id) if customer_id else None
        self._entry_bar.set_customer_id(cid)
        if getattr(self, "_populating", False):
            return
        self._loaded_unmodified = False
        if cid:
            cust = getattr(self, "_customer_cache", {}).get(cid) or CustomerDAO.get_by_id(cid)
            disc = float(cust.get("discount") or 0.0) if cust else 0.0
            if disc > 0:
                self.header_less_edit.setText(f"{disc:g}%")
            else:
                self.header_less_edit.setText("0%")
        else:
            self.header_less_edit.setText("0%")
        self._recalc_totals()

    def _on_date_changed(self, qdate: QDate):
        self.banner_date_lbl.setText(qdate.toString("dd-MM-yyyy"))

    def _init_new_cn(self):
        from core.doc_formatter import format_document_number
        now = datetime.now()
        qdate = QDate(now.year, now.month, now.day)
        self.date_edit.setDate(qdate)
        self.banner_date_lbl.setText(now.strftime("%d-%m-%Y"))
        self.banner_time_lbl.setText(now.strftime("%I:%M %p"))

        self._refresh_voucher_no()

        # Ledger posting is checked by default for active accounting flow
        self.add_to_ledger_cb.setChecked(True)

        cid = self.customer_combo.currentData()
        if cid:
            cust = getattr(self, "_customer_cache", {}).get(int(cid)) or CustomerDAO.get_by_id(int(cid))
            disc = float(cust.get("discount") or 0.0) if cust else 0.0
            if disc > 0:
                self.header_less_edit.setText(f"{disc:g}%")
            else:
                self.header_less_edit.setText("0%")
        else:
            self.header_less_edit.setText("0%")
        self._recalc_totals()

    def _populate_cn(self, cn: dict):
        self._populating = True
        try:
            from core.doc_formatter import format_document_number
            full_vno = cn.get("voucher_no", "")
            self._full_voucher_no = full_vno
            self.voucher_no_lbl.setText(format_document_number(full_vno))
            self.voucher_no_lbl.setToolTip(f"Full Voucher: {full_vno}")

            vd = cn.get("voucher_date", "")
            if vd:
                parts = vd.split("-")
                self.date_edit.setDate(QDate(int(parts[0]), int(parts[1]), int(parts[2])))
            self.banner_time_lbl.setText(cn.get("voucher_time", ""))

            cid = cn.get("customer_id")
            if cid:
                self.customer_combo.set_selected_id(cid)
            elif (cn.get("customer_name") or "").strip().upper() in ("WALKIN", "WALKIN CUSTOMER") or (cn.get("customer_name") or "").strip().upper().startswith("WALKIN"):
                walkin_id = next(
                    (c["id"] for c in CustomerDAO.get_all() if (c.get("customer_name") or "").strip().upper() in ("WALKIN", "WALKIN CUSTOMER") or (c.get("customer_name") or "").strip().upper().startswith("WALKIN")),
                    None
                )
                if walkin_id:
                    self.customer_combo.set_selected_id(walkin_id)

            # Checkbox state
            is_posted = cn.get("added_to_ledger") == "Y"
            self.add_to_ledger_cb.setChecked(is_posted)

            # Header Less / Discount restoration
            disc_pct = float(cn.get("discount_pct") or 0.0)
            less_amt = float(cn.get("less_amount") or 0.0)
            if disc_pct > 0:
                self.header_less_edit.setText(f"{disc_pct:g}%")
            elif less_amt > 0:
                self.header_less_edit.setText(f"{less_amt:.2f}")
            else:
                self.header_less_edit.setText("0%")

            # Return rules & Exchange restoration
            self._orig_bill_id = cn.get("original_bill_id")
            self.orig_bill_no_edit.setText(str(cn.get("original_bill_no") or ""))
            self.no_bill_cb.setChecked(bool(cn.get("is_no_bill_return")))
            self.no_bill_reason_edit.setText(str(cn.get("no_bill_reason") or ""))
            self._exchange_sale_id = cn.get("exchange_sale_id")
            self.exchange_sale_amt_edit.setText(f"{float(cn.get('exchange_sale_amount') or 0.0):.2f}")
            mode_val = str(cn.get("exchange_diff_mode") or "")
            idx_mode = self.exchange_diff_mode_combo.findText(mode_val)
            self.exchange_diff_mode_combo.setCurrentIndex(idx_mode if idx_mode >= 0 else 0)

            # Load items verbatim (no recalc on open!)
            items = CreditNoteDAO.get_items(cn["id"])
            self._item_rows.clear()
            for it in items:
                raw_mode = str(it.get("price_factor_mode") or "").strip().upper()
                if raw_mode in ("RATE", "MRP", "NET_RATE"):
                    pf_mode = raw_mode
                else:
                    pf_mode = "RATE" if float(it.get("price_factor", 1.0) or 0.0) == 0.0 else "MRP"
                pf_num = 0.0 if pf_mode in ("RATE", "NET_RATE") else 1.0
                self._item_rows.append(
                    _ReturnItemRow(
                        item_id=it["item_id"],
                        item_name=it.get("item_name", ""),
                        stock_batch_id=it["stock_batch_id"],
                        batch_no=it.get("batch_no", ""),
                        expiry=it.get("expiry", ""),
                        pack_size=str(it.get("pack_size") or "1"),
                        rate=float(it.get("rate", 0.0)),
                        mrp=float(it.get("mrp", 0.0)),
                        return_qty=float(it.get("return_qty", 0.0)),
                        less_amount=float(it.get("less_amount", 0.0)),
                        amount=float(it.get("amount", 0.0)),
                        return_reason=it.get("return_reason", "Sales Return"),
                        price_factor=pf_mode,
                        price_factor_num=pf_num,
                        gst_percent=float(it.get("gst_percent") or 0.0),
                        taxable_amount=float(it.get("taxable_amount") or 0.0),
                        cgst_amount=float(it.get("cgst_amount") or 0.0),
                        sgst_amount=float(it.get("sgst_amount") or 0.0),
                        igst_amount=float(it.get("igst_amount") or 0.0),
                        is_quarantined=int(it.get("is_quarantined", 0) or 0),
                        refund_basis=str(it.get("refund_basis") or ""),
                    )
                )
            self._stored_total_amount = float(cn.get("total_amount") or 0.0)
            self._stored_gst = (
                float(cn.get("taxable_amount") or 0.0),
                float(cn.get("cgst_amount") or 0.0),
                float(cn.get("sgst_amount") or 0.0),
                float(cn.get("igst_amount") or 0.0),
                float(cn.get("total_gst_amount") or 0.0),
            )
            self._loaded_unmodified = True
            self._refresh_table()
            self._recalc_totals()
        finally:
            self._populating = False
        self._on_return_rule_inputs_changed()
        self._update_exchange_diff()

    def _on_add_item(self):
        data = self._entry_bar.get_current_data()
        if not data:
            QMessageBox.warning(self, "Validation", "Please select an item and batch.")
            return

        cid = self.customer_combo.currentData()
        if not cid:
            QMessageBox.warning(self, "Validation", "Please select a customer first.")
            return

        ret_qty = data["return_qty"]
        if ret_qty <= 0:
            QMessageBox.warning(self, "Validation", "Return quantity must be greater than 0.")
            return

        p_factor = pack_factor(data["pack_size"])

        # Customer return calculates loose unit price from either NetRate (no-bill) or MRP/Rate:
        is_explicit_no_bill = (
            hasattr(self, "no_bill_cb")
            and self.no_bill_cb.isChecked()
            and not self.orig_bill_no_edit.text().strip()
        )
        if is_explicit_no_bill:
            base_rate = float(data.get("net_rate", 0.0) or 0.0) or data["rate"]
            unit_price = base_rate / p_factor
        elif data["price_factor"] == "RATE":
            unit_price = data["rate"] / p_factor
        else:
            unit_price = data["mrp"] / p_factor

        gross = round(ret_qty * unit_price, 2)
        less_amt = round(max(0.0, float(data.get("less_amount", 0.0) or 0.0)), 2)
        if less_amt > gross:
            less_amt = gross
        disc_amt = less_amt
        amount = round(max(0.0, gross - disc_amt), 2)

        # Inventory check for expired, near-expiry (<= threshold days), or damaged items
        v_date_str = self.date_edit.date().toString("yyyy-MM-dd")
        exp_q, exp_reason = CreditNoteDAO.classify_return_expiry(
            data["expiry"], return_date=v_date_str
        )
        is_exp = SalesDAO.is_expired(data["expiry"])
        reason_lower = data["return_reason"].lower()
        is_dmg = any(w in reason_lower for w in ["damage", "breakage", "defect", "expired", "waste", "quarantine"])
        is_quar = 1 if (exp_q or is_exp or is_dmg) else 0

        if is_quar:
            if exp_reason == "EXPIRED" or is_exp:
                status_text = "EXPIRED"
            elif exp_reason == "NEAR_EXPIRY":
                days = CreditNoteDAO.get_near_expiry_quarantine_days()
                status_text = f"NEAR-EXPIRY (≤{days} DAYS)"
            else:
                status_text = "DAMAGED/BREAKAGE"
            QMessageBox.information(
                self,
                "Quarantine Stock Notice",
                f"Item '{data['item_name']}' is marked as {status_text}.\n\n"
                "According to pharmacy safety rules, this returned stock will be "
                "placed in QUARANTINE and will NOT be added back into sellable inventory.",
            )

        selected_factor = "NET_RATE" if is_explicit_no_bill else str(data["price_factor"] or "MRP").strip().upper()
        selected_factor_num = 0.0 if selected_factor in ("RATE", "NET_RATE") else 1.0
        row = _ReturnItemRow(
            item_id=data["item_id"],
            item_name=data["item_name"],
            stock_batch_id=data["stock_batch_id"],
            batch_no=data["batch_no"],
            expiry=data["expiry"],
            pack_size=data["pack_size"],
            rate=data["rate"],
            mrp=data["mrp"],
            return_qty=ret_qty,
            less_amount=disc_amt,
            amount=amount,
            return_reason=data["return_reason"],
            price_factor=selected_factor,
            price_factor_num=selected_factor_num,
            is_quarantined=is_quar,
            refund_basis="NET_RATE" if is_explicit_no_bill else "BILL_RATE",
            net_rate=float(data.get("net_rate", 0.0) or 0.0),
        )
        self._loaded_unmodified = False
        self._item_rows.append(row)
        self._refresh_table()
        self._recalc_totals()
        self._entry_bar.clear()
        if hasattr(self._entry_bar.item_combo, "lineEdit") and self._entry_bar.item_combo.lineEdit():
            self._entry_bar.item_combo.lineEdit().setFocus()
        else:
            self._entry_bar.item_combo.setFocus()
        if self._entry_bar.item_combo.lineEdit():
            self._entry_bar.item_combo.lineEdit().setFocus()
        else:
            self._entry_bar.item_combo.setFocus()

    def _refresh_table(self):
        p = _get_palette()
        self._table.setUpdatesEnabled(False)
        self._table.blockSignals(True)
        try:
            self._table.setRowCount(len(self._item_rows))
            btn_style = (
                "QPushButton { background-color: #ef4444; color: white; border: none; "
                "border-radius: 2px; font-weight: bold; font-size: 11px; padding: 2px; }"
                "QPushButton:hover { background-color: #dc2626; }"
            )
            for i, r in enumerate(self._item_rows):
                self._table.setItem(i, 0, QTableWidgetItem(r.item_name))
                self._table.setItem(i, 1, QTableWidgetItem(r.pack_size))
                self._table.setItem(i, 2, QTableWidgetItem(r.batch_no))
                self._table.setItem(i, 3, QTableWidgetItem(r.expiry))

                rate_item = QTableWidgetItem(f"{r.rate:.2f}")
                rate_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self._table.setItem(i, 4, rate_item)

                mrp_item = QTableWidgetItem(f"{r.mrp:.2f}")
                mrp_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self._table.setItem(i, 5, mrp_item)

                qty_item = QTableWidgetItem(f"{r.return_qty:g}")
                qty_item.setTextAlignment(Qt.AlignCenter)
                self._table.setItem(i, 6, qty_item)

                disc_item = QTableWidgetItem(f"{r.less_amount:.2f}")
                disc_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self._table.setItem(i, 7, disc_item)

                amt_item = QTableWidgetItem(f"{r.amount:.2f}")
                amt_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self._table.setItem(i, 8, amt_item)

                self._table.setItem(i, 9, QTableWidgetItem(r.return_reason))
                self._table.setItem(i, 10, QTableWidgetItem(r.price_factor))

                del_btn = QPushButton("Del")
                del_btn.setStyleSheet(btn_style)
                del_btn.setFixedWidth(44)
                del_btn.clicked.connect(lambda _, idx=i: self._delete_row(idx))
                self._table.setCellWidget(i, 11, del_btn)
        finally:
            self._table.blockSignals(False)
            self._table.setUpdatesEnabled(True)

    def _delete_row(self, idx: int):
        if 0 <= idx < len(self._item_rows):
            self._loaded_unmodified = False
            self._item_rows.pop(idx)
            self._refresh_table()
            self._recalc_totals()

    def _is_inter_state_party(self) -> bool:
        cid = self.customer_combo.currentData()
        if not cid:
            return False
        cust = getattr(self, "_customer_cache", {}).get(int(cid)) or CustomerDAO.get_by_id(int(cid))
        if not cust:
            return False
        party_gstin = ""
        for cand in (cust.get("gstin"), cust.get("ledger_tax_no")):
            if extract_gstin_state_code(cand):
                party_gstin = str(cand).strip()
                break
        cust_name = (cust.get("customer_name") or "").strip().upper()
        if cust_name in ("WALKIN", "WALKIN CUSTOMER") and not (cust.get("state") or "").strip() and not party_gstin:
            return False
        shop = SettingsDAO.get_shop_profile()
        return is_inter_state(
            party_state=cust.get("state") or "",
            party_gstin=party_gstin,
            shop_state=shop.get("shop_state", "MAHARASHTRA"),
            shop_gstin=shop.get("shop_gstin", ""),
        )

    def _recompute_line_gsts(self) -> tuple[float, float, float, float, float, list[str]]:
        inter_state = self._is_inter_state_party()
        subtotal = sum(r.amount for r in self._item_rows)
        less_amt, _ = _parse_header_less(self.header_less_edit.text(), subtotal)
        total_amount = max(0.0, round(subtotal - less_amt, 2))

        sum_taxable = Decimal("0.00")
        sum_cgst = Decimal("0.00")
        sum_sgst = Decimal("0.00")
        sum_igst = Decimal("0.00")
        missing_names: list[str] = []
        seen_missing: set[str] = set()

        for r in self._item_rows:
            meta = getattr(self, "_item_tax_cache", {}).get(int(r.item_id))
            if meta is None:
                meta = ItemDAO.get_by_id(int(r.item_id)) or {}
            tax_struct = meta.get("tax_structure")
            leg_tax = meta.get("legacy_tax_id")
            r.tax_empty = is_item_tax_empty(tax_struct, leg_tax)
            if r.tax_empty:
                gst_pct = 0.0
                disp_name = (meta.get("item_name") or r.item_name or f"Item #{r.item_id}").strip()
                if disp_name and disp_name not in seen_missing:
                    seen_missing.add(disp_name)
                    missing_names.append(disp_name)
            else:
                parsed = parse_gst_percent(tax_struct, leg_tax)
                gst_pct = float(parsed or 0.0)

            split = compute_gst_split(r.amount, gst_pct, inclusive=True, inter_state=inter_state)
            r.gst_percent = float(gst_pct)
            r.taxable_amount = split["taxable_amount"]
            r.cgst_amount = split["cgst_amount"]
            r.sgst_amount = split["sgst_amount"]
            r.igst_amount = split["igst_amount"]

            sum_taxable += Decimal(str(r.taxable_amount))
            sum_cgst += Decimal(str(r.cgst_amount))
            sum_sgst += Decimal(str(r.sgst_amount))
            sum_igst += Decimal(str(r.igst_amount))

        def _q2(d: Decimal) -> Decimal:
            return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        hdr_total_dec = _q2(Decimal(str(total_amount)))
        sum_line_dec = _q2(Decimal(str(subtotal)))
        orig_gst = _q2(sum_cgst + sum_sgst + sum_igst)

        if hdr_total_dec <= Decimal("0.00"):
            hdr_taxable = Decimal("0.00")
            hdr_cgst = Decimal("0.00")
            hdr_sgst = Decimal("0.00")
            hdr_igst = Decimal("0.00")
            hdr_gst = Decimal("0.00")
        elif sum_line_dec > Decimal("0.00") and abs(hdr_total_dec - sum_line_dec) > Decimal("0.00"):
            if orig_gst > Decimal("0.00"):
                scaled_gst = _q2(orig_gst * hdr_total_dec / sum_line_dec)
                if inter_state:
                    hdr_cgst = Decimal("0.00")
                    hdr_sgst = Decimal("0.00")
                    hdr_igst = scaled_gst
                else:
                    hdr_cgst = _q2(scaled_gst / Decimal("2"))
                    hdr_sgst = _q2(scaled_gst - hdr_cgst)
                    hdr_igst = Decimal("0.00")
                hdr_gst = scaled_gst
                hdr_taxable = max(Decimal("0.00"), _q2(hdr_total_dec - scaled_gst))
            else:
                hdr_taxable = hdr_total_dec
                hdr_cgst = Decimal("0.00")
                hdr_sgst = Decimal("0.00")
                hdr_igst = Decimal("0.00")
                hdr_gst = Decimal("0.00")
        else:
            hdr_taxable = _q2(sum_taxable)
            hdr_cgst = _q2(sum_cgst)
            hdr_sgst = _q2(sum_sgst)
            hdr_igst = _q2(sum_igst)
            hdr_gst = orig_gst

        return (
            float(hdr_taxable),
            float(hdr_cgst),
            float(hdr_sgst),
            float(hdr_igst),
            float(hdr_gst),
            missing_names,
        )

    def _update_gst_banner(
        self,
        hdr_taxable: float,
        hdr_cgst: float,
        hdr_sgst: float,
        hdr_igst: float,
        hdr_gst: float,
        missing_names: list[str],
    ) -> None:
        if not hasattr(self, "_gst_info_row"):
            return
        if not self._item_rows:
            self._tax_warning_label.clear()
            self._tax_warning_label.setToolTip("")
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

    def _on_header_less_changed(self):
        if not getattr(self, "_populating", False):
            self._loaded_unmodified = False
        self._recalc_totals()

    def _recalc_totals(self):
        if getattr(self, "_loaded_unmodified", False) and self._cn is not None:
            hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst = getattr(
                self, "_stored_gst", (0.0, 0.0, 0.0, 0.0, 0.0)
            )
            self._update_gst_banner(hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst, [])
            self.total_items_val.setText(str(len(self._item_rows)))
            self.total_amount_val.setText(f"{float(getattr(self, '_stored_total_amount', 0.0)):.2f}")
            self._update_exchange_diff()
            return

        hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst, missing_names = self._recompute_line_gsts()
        self._update_gst_banner(
            hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst, missing_names
        )

        total_items = len(self._item_rows)
        subtotal = sum(r.amount for r in self._item_rows)
        less_amt, _ = _parse_header_less(self.header_less_edit.text(), subtotal)
        total_amount = max(0.0, round(subtotal - less_amt, 2))

        self.total_items_val.setText(str(total_items))
        self.total_amount_val.setText(f"{total_amount:.2f}")
        self._update_exchange_diff()

    def _on_save(self):
        v_date_str = self.date_edit.date().toString("yyyy-MM-dd")
        if not confirm_transaction_date(self, v_date_str, action="credit note"):
            return

        cid = self.customer_combo.currentData()
        if not cid:
            QMessageBox.warning(self, "Validation", "Customer is required.")
            return

        if not self._item_rows:
            QMessageBox.warning(self, "Validation", "At least one item is required.")
            return

        self._recalc_totals()
        if getattr(self, "_loaded_unmodified", False) and self._cn is not None:
            hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst = getattr(
                self, "_stored_gst", (0.0, 0.0, 0.0, 0.0, 0.0)
            )
            total_amount = float(getattr(self, "_stored_total_amount", 0.0))
            disc_pct = float(self._cn.get("discount_pct") or 0.0)
            less_amt = float(self._cn.get("less_amount") or 0.0)
        else:
            hdr_taxable, hdr_cgst, hdr_sgst, hdr_igst, hdr_gst, _ = self._recompute_line_gsts()
            subtotal = sum(r.amount for r in self._item_rows)
            less_amt, disc_pct = _parse_header_less(self.header_less_edit.text(), subtotal)
            total_amount = max(0.0, round(subtotal - less_amt, 2))
        add_to_ledger = self.add_to_ledger_cb.isChecked()

        voucher_date = self.date_edit.date().toString("yyyy-MM-dd")
        voucher_time = self.banner_time_lbl.text() or datetime.now().strftime("%I:%M %p")
        cn_date = voucher_date

        orig_bill_no = self.orig_bill_no_edit.text().strip() if hasattr(self, "orig_bill_no_edit") else ""
        orig_bill_id = getattr(self, "_orig_bill_id", None) if orig_bill_no else None
        no_bill_reason = self.no_bill_reason_edit.text().strip() if hasattr(self, "no_bill_reason_edit") else ""
        no_bill_checked = bool(hasattr(self, "no_bill_cb") and self.no_bill_cb.isChecked())
        is_explicit_no_bill = (not orig_bill_id and not orig_bill_no) and (no_bill_checked or bool(no_bill_reason))
        is_no_bill = 1 if is_explicit_no_bill else 0
        ex_sale_amt = max(0.0, _safe_float(self.exchange_sale_amt_edit.text(), 0.0)) if hasattr(self, "exchange_sale_amt_edit") else 0.0
        ex_sale_id = getattr(self, "_exchange_sale_id", None)
        ex_diff_mode = self.exchange_diff_mode_combo.currentText().strip() if hasattr(self, "exchange_diff_mode_combo") else ""
        ex_diff_amt = (
            CreditNoteDAO.compute_exchange_difference(ex_sale_amt, total_amount)
            if (ex_sale_id or ex_sale_amt > 0)
            else 0.0
        )

        header = {
            "voucher_no": (
                getattr(self, "_full_voucher_no", "")
                if self._cn
                else resolve_voucher_no_for_new_date(getattr(self, "_full_voucher_no", ""), voucher_date)
            ),
            "voucher_date": voucher_date,
            "voucher_time": voucher_time,
            "cn_date": cn_date,
            "cn_type": self.type_combo.currentText() or "Customer",
            "customer_id": int(cid),
            "total_amount": total_amount,
            "ledger_amount": total_amount if add_to_ledger else 0.0,
            "add_to_ledger": add_to_ledger,
            "discount_pct": disc_pct,
            "less_amount": less_amt,
            "taxable_amount": hdr_taxable,
            "cgst_amount": hdr_cgst,
            "sgst_amount": hdr_sgst,
            "igst_amount": hdr_igst,
            "total_gst_amount": hdr_gst,
            "remarks": (self._cn.get("remarks", "") if self._cn else ""),
            "exchange_sale_id": ex_sale_id,
            "exchange_sale_amount": ex_sale_amt,
            "exchange_diff_amount": ex_diff_amt,
            "exchange_diff_mode": ex_diff_mode,
        }
        if orig_bill_id or orig_bill_no or is_explicit_no_bill:
            header.update({
                "original_bill_id": orig_bill_id,
                "original_bill_no": orig_bill_no,
                "no_bill_reason": no_bill_reason,
                "is_no_bill_return": is_no_bill,
            })
        items_data = [r.to_dict() for r in self._item_rows]

        try:
            def _do_save():
                if self._cn:
                    CreditNoteDAO.update_credit_note(self._cn["id"], header, items_data)
                else:
                    CreditNoteDAO.insert_credit_note(header, items_data)

            ok, _ = call_with_db_lock_retry(self, _do_save, action_label="save credit note")
            if not ok:
                return
            self._saved = True
            QMessageBox.information(self, "Success", "Credit Note saved successfully.")
            self.accept()
        except auth.PermissionDenied as e:
            QMessageBox.warning(self, "Permission Denied", str(e))
        except ValueError as e:
            QMessageBox.warning(self, "Validation", str(e))
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to save credit note:\n{e}")

    @property
    def was_saved(self) -> bool:
        return self._saved


# ======================================================================
# Credit Note PAGE (List Screen)
# ======================================================================

class CreditNotePage(QWidget):
    """Credit Note screen with history list matching Pharma-WINNER reference."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        p = _get_palette()
        self.setStyleSheet(f"background-color: {p['bg']};")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stack = QStackedWidget()
        root.addWidget(self._stack)

        self._history_page = self._build_history_page()
        self._stack.addWidget(self._history_page)

        self._refresh_history()

    def _build_history_page(self) -> QWidget:
        p = _get_palette()
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 1. Top cyan banner: Credit Note List
        banner = QFrame()
        banner.setFixedHeight(46)
        banner.setStyleSheet(
            f"background-color: {p['accent']}; color: white; border-bottom: 2px solid {p['accent_hover']};"
        )
        bl = QHBoxLayout(banner)
        bl.setContentsMargins(16, 0, 16, 0)

        # Actions at top left: New, Edit, Print, Delete
        new_btn = QPushButton("New")
        new_btn.setToolTip("Create New Credit Note (Return from Customer)")
        new_btn.setFixedWidth(75)
        new_btn.setFixedHeight(30)
        new_btn.setStyleSheet(
            "QPushButton { background-color: #0284c7; color: white; font-weight: bold; "
            "border: none; border-radius: 3px; font-size: 13px; }"
            "QPushButton:hover { background-color: #0369a1; }"
        )
        new_btn.clicked.connect(self._on_new)
        bl.addWidget(new_btn)

        edit_btn = QPushButton("Edit")
        edit_btn.setToolTip("Edit Selected Credit Note")
        edit_btn.setFixedWidth(75)
        edit_btn.setFixedHeight(30)
        edit_btn.setStyleSheet(
            "QPushButton { background-color: #0284c7; color: white; font-weight: bold; "
            "border: none; border-radius: 3px; font-size: 13px; }"
            "QPushButton:hover { background-color: #0369a1; }"
        )
        edit_btn.clicked.connect(self._on_edit)
        bl.addWidget(edit_btn)

        print_btn = QPushButton("Print")
        print_btn.setToolTip("Print / Export Credit Note PDF")
        print_btn.setFixedWidth(75)
        print_btn.setFixedHeight(30)
        print_btn.setStyleSheet(
            "QPushButton { background-color: #0284c7; color: white; font-weight: bold; "
            "border: none; border-radius: 3px; font-size: 13px; }"
            "QPushButton:hover { background-color: #0369a1; }"
        )
        print_btn.clicked.connect(self._on_print)
        bl.addWidget(print_btn)

        del_btn = QPushButton("Delete")
        del_btn.setToolTip("Delete Selected Credit Note and Reverse Stock/Ledger")
        del_btn.setFixedWidth(75)
        del_btn.setFixedHeight(30)
        del_btn.setStyleSheet(
            "QPushButton { background-color: #dc2626; color: white; font-weight: bold; "
            "border: none; border-radius: 3px; font-size: 13px; }"
            "QPushButton:hover { background-color: #b91c1c; }"
        )
        del_btn.clicked.connect(self._on_delete)
        self._delete_btn = del_btn
        bl.addWidget(del_btn)
        self.refresh_permissions()

        bl.addStretch()

        title_lbl = QLabel("Credit Note List")
        title_lbl.setStyleSheet("font-size: 18px; font-weight: bold; color: white; background: transparent;")
        bl.addWidget(title_lbl)

        bl.addStretch()
        layout.addWidget(banner)

        # 2. Filter row: Date range + Customer search
        filter_bar = QFrame()
        filter_bar.setFixedHeight(46)
        filter_bar.setStyleSheet(f"background-color: {p['surface']}; border-bottom: 1px solid {p['border']};")
        fl = QHBoxLayout(filter_bar)
        fl.setContentsMargins(12, 0, 12, 0)
        fl.setSpacing(10)

        def _flbl(text: str):
            l = QLabel(text)
            l.setStyleSheet(f"color: {p['text']}; font-size: 13px; font-weight: bold; background: transparent;")
            return l

        self._filter_from = QDateEdit()
        self._filter_from.setCalendarPopup(True)
        self._filter_from.setDisplayFormat("dd/MM/yyyy")
        self._filter_from.setFixedWidth(115)

        self._filter_to = QDateEdit()
        self._filter_to.setCalendarPopup(True)
        self._filter_to.setDisplayFormat("dd/MM/yyyy")
        self._filter_to.setFixedWidth(115)

        fy = financial_year.get_active_financial_year()
        if fy:
            s_parts = fy["start_date"].split("-")
            e_parts = fy["end_date"].split("-")
            self._filter_from.setDate(QDate(int(s_parts[0]), int(s_parts[1]), int(s_parts[2])))
            self._filter_to.setDate(QDate(int(e_parts[0]), int(e_parts[1]), int(e_parts[2])))
        else:
            now = datetime.now()
            self._filter_from.setDate(QDate(now.year, 1, 1))
            self._filter_to.setDate(QDate(now.year, 12, 31))

        fl.addWidget(self._filter_from)
        fl.addWidget(_flbl("VhDate"))
        fl.addWidget(self._filter_to)

        go_btn = QPushButton("Go")
        go_btn.setFixedWidth(50)
        go_btn.setFixedHeight(28)
        go_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['accent']}; color: white; "
            f"font-weight: bold; font-size: 13px; border: none; border-radius: 2px; }}"
            f"QPushButton:hover {{ background-color: {p['accent_hover']}; }}"
        )
        go_btn.clicked.connect(self._refresh_history)
        fl.addWidget(go_btn)

        fl.addStretch()

        fl.addWidget(_flbl("Customer"))
        self._filter_customer = SearchableComboBox(placeholder="[Search Customer]")
        self._filter_customer.setFixedWidth(240)
        cust_items = [("All Customers", None)] + [(c["customer_name"], c["id"]) for c in CustomerDAO.get_all()]
        self._filter_customer.populate(cust_items)
        self._filter_customer.setCurrentIndex(0)
        fl.addWidget(self._filter_customer)

        filter_btn = QPushButton("Filter")
        filter_btn.setFixedWidth(65)
        filter_btn.setFixedHeight(28)
        filter_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['accent']}; color: white; "
            f"font-weight: bold; font-size: 13px; border: none; border-radius: 2px; }}"
            f"QPushButton:hover {{ background-color: {p['accent_hover']}; }}"
        )
        filter_btn.clicked.connect(self._refresh_history)
        fl.addWidget(filter_btn)

        layout.addWidget(filter_bar)

        # 3. History table: VhType | VhNo | VhDate | VhTime | CNDate | CNType | Name | Amount
        self._hist_table = QTableWidget()
        self._hist_table.setColumnCount(8)
        self._hist_table.setHorizontalHeaderLabels([
            "VhType", "VhNo", "VhDate", "VhTime", "CNDate", "CNType", "Name", "Amount"
        ])
        self._hist_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._hist_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._hist_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._hist_table.verticalHeader().setVisible(False)
        self._hist_table.setShowGrid(True)
        self._hist_table.setAlternatingRowColors(False)
        self._hist_table.setSortingEnabled(True)
        self._hist_table.cellDoubleClicked.connect(lambda row, col: self._on_edit())

        hv = self._hist_table.horizontalHeader()
        hv.setSectionResizeMode(6, QHeaderView.Stretch)
        for c in [0, 1, 2, 3, 4, 5, 7]:
            hv.setSectionResizeMode(c, QHeaderView.ResizeToContents)

        hv.setStyleSheet(
            f"QHeaderView::section {{ background-color: {p['surface']}; color: {p['text']}; "
            f"border: 1px solid {p['border']}; border-bottom: 2px solid {p['accent']}; "
            f"padding: 5px; font-weight: bold; font-size: 13px; font-family: 'Segoe UI'; }}"
        )
        self._hist_table.setStyleSheet(
            f"QTableWidget {{ background-color: {p['surface']}; color: {p['text']}; "
            f"border: 1px solid {p['border']}; gridline-color: {p['border']}; "
            f"selection-background-color: {p['accent']}; selection-color: white; font-size: 13px; }}"
            f"QTableWidget::item {{ padding: 3px 6px; }}"
        )
        layout.addWidget(self._hist_table, 1)

        return page

    def _refresh_history(self):
        from_date = self._filter_from.date().toString("yyyy-MM-dd")
        to_date = self._filter_to.date().toString("yyyy-MM-dd")
        cust_id = self._filter_customer.currentData()
        cid = int(cust_id) if cust_id else None

        cns = CreditNoteDAO.get_all_filtered(
            voucher_from=from_date,
            voucher_to=to_date,
            customer_id=cid,
        )

        self._hist_table.setUpdatesEnabled(False)
        self._hist_table.setSortingEnabled(False)
        try:
            self._hist_table.setRowCount(len(cns))

            for i, cn in enumerate(cns):
                raw_vno = cn.get("voucher_no", "")
                disp_no = format_document_number(raw_vno)

                item_type = QTableWidgetItem("Credit Note")
                item_type.setData(Qt.UserRole, cn["id"])
                self._hist_table.setItem(i, 0, item_type)

                no_item = QTableWidgetItem(disp_no)
                no_item.setToolTip(f"Full Voucher: {raw_vno}")
                self._hist_table.setItem(i, 1, no_item)

                vd = cn.get("voucher_date", "")
                if vd and "-" in vd:
                    p_date = vd.split("-")
                    vd_disp = f"{p_date[2]}/{p_date[1]}/{p_date[0]}"
                else:
                    vd_disp = vd
                self._hist_table.setItem(i, 2, QTableWidgetItem(vd_disp))

                self._hist_table.setItem(i, 3, QTableWidgetItem(cn.get("voucher_time", "")))

                cd = cn.get("cn_date", "")
                if cd and "-" in cd:
                    p_date = cd.split("-")
                    cd_disp = f"{p_date[2]}/{p_date[1]}/{p_date[0]}"
                else:
                    cd_disp = cd
                self._hist_table.setItem(i, 4, QTableWidgetItem(cd_disp))

                self._hist_table.setItem(i, 5, QTableWidgetItem(cn.get("cn_type", "Customer")))
                self._hist_table.setItem(i, 6, QTableWidgetItem(cn.get("customer_name", "")))

                tot_val = float(cn.get('total_amount', 0.0) or 0.0)
                amt_item = QTableWidgetItem(f"{tot_val:.2f}")
                amt_item.setData(Qt.EditRole, tot_val)
                amt_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self._hist_table.setItem(i, 7, amt_item)
        finally:
            self._hist_table.setSortingEnabled(True)
            self._hist_table.setUpdatesEnabled(True)

    def _selected_id(self) -> int | None:
        rows = self._hist_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        item = self._hist_table.item(row, 0)
        return item.data(Qt.UserRole) if item else None

    def _on_new(self):
        dlg = _CreditNoteEntryDialog(self)
        if dlg.exec() == QDialog.Accepted and dlg.was_saved:
            self._refresh_history()

    def _on_edit(self):
        cn_id = self._selected_id()
        if not cn_id:
            QMessageBox.information(self, "Edit Credit Note", "Please select a credit note from the list.")
            return

        cn = CreditNoteDAO.get_by_id(cn_id)
        if not cn:
            QMessageBox.warning(self, "Error", f"Credit note #{cn_id} not found.")
            return
        from database.gst_period_lock import GstPeriodLockedError, assert_period_not_filed
        try:
            assert_period_not_filed(cn.get("voucher_date"), action="edit")
            assert_period_not_filed(cn.get("cn_date"), action="edit")
        except GstPeriodLockedError as exc:
            QMessageBox.warning(self, "GST Period Locked", str(exc))
            return

        dlg = _CreditNoteEntryDialog(self, cn=cn)
        if dlg.exec() == QDialog.Accepted and dlg.was_saved:
            self._refresh_history()

    def refresh_permissions(self):
        can_del = auth.session.can_delete()
        if hasattr(self, "_delete_btn"):
            self._delete_btn.setEnabled(can_del)
            self._delete_btn.setToolTip(
                "Delete Selected Credit Note and Reverse Stock/Ledger"
                if can_del else "Requires Delete permission"
            )

    def _on_delete(self):
        if auth.session.user is not None:
            try:
                auth.session.require(auth.PERM_DELETE_TRANSACTIONS)
            except auth.PermissionDenied as exc:
                QMessageBox.warning(self, "Permission denied", str(exc))
                return
        cn_id = self._selected_id()
        if not cn_id:
            QMessageBox.information(self, "Delete Credit Note", "Please select a credit note to delete.")
            return

        cn = CreditNoteDAO.get_by_id(cn_id)
        if not cn:
            return
        from database.gst_period_lock import GstPeriodLockedError, assert_period_not_filed
        try:
            assert_period_not_filed(cn.get("voucher_date"), action="delete")
            assert_period_not_filed(cn.get("cn_date"), action="delete")
        except GstPeriodLockedError as exc:
            QMessageBox.warning(self, "GST Period Locked", str(exc))
            return

        msg = (
            f"Are you sure you want to delete Credit Note {cn['voucher_no']}?\n\n"
            f"Customer: {cn.get('customer_name', '')}\n"
            f"Amount: {cn.get('total_amount', 0.0):.2f}\n\n"
            "This will reverse stock restorations and any ledger accounting entries, "
            "and log this deletion in the audit log."
        )
        from screens.audit_log_report import DeleteReasonDialog
        dlg = DeleteReasonDialog(
            self,
            title="Confirm Delete Credit Note",
            summary=msg,
        )
        if dlg.exec() == QDialog.Accepted:
            reason = dlg.reason()
            if not reason:
                QMessageBox.warning(self, "Delete Reason Required", "Please enter a non-empty reason.")
                return
            try:
                CreditNoteDAO.delete_credit_note(cn_id, reason=reason)
                QMessageBox.information(self, "Deleted", f"Credit Note {cn['voucher_no']} deleted successfully.")
                self._refresh_history()
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to delete credit note:\n{e}")

    def _on_print(self):
        cn_id = self._selected_id()
        if not cn_id:
            QMessageBox.information(self, "Print Credit Note", "Please select a credit note from the list.")
            return

        cn = CreditNoteDAO.get_by_id(cn_id)
        if not cn:
            return

        default_name = f"{cn['voucher_no']}.pdf".replace("/", "-")
        pdf_path, _ = QFileDialog.getSaveFileName(
            self, "Save Credit Note PDF", default_name, "PDF Files (*.pdf)"
        )
        if not pdf_path:
            return

        try:
            generate_credit_note(cn_id, pdf_path)
            QMessageBox.information(self, "Success", f"Credit Note PDF generated at:\n{pdf_path}")
        except DocumentPrintError as e:
            QMessageBox.warning(self, "Print Error", str(e))
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to generate PDF:\n{e}")


# ======================================================================
# Pending Credit Notes Selection Dialog (Pharma-WINNER Screenshot 3)
# ======================================================================

class PendingCreditNotesDialog(QDialog):
    """Dialog allowing selection and partial/full adjustment of pending credit notes."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        customer_id: int | None = None,
        customer_name: str | None = None,
        max_adjustment_needed: float = 0.0,
        already_applied_settlements: list[dict] | None = None,
    ):
        super().__init__(parent)
        self._customer_id = customer_id
        if customer_name is not None and customer_name.strip():
            self._customer_name = customer_name.strip()
        elif customer_id:
            try:
                cust = CustomerDAO.get_by_id(customer_id)
                self._customer_name = (cust.get("customer_name") or "").strip() if cust else ""
            except Exception:
                self._customer_name = ""
        else:
            self._customer_name = "WALKIN"
        self._max_needed = max_adjustment_needed
        self._already_applied = {s["credit_note_id"]: s for s in (already_applied_settlements or [])}
        self._settlements_result: list[dict] = []
        self._row_edits: list[dict] = []

        self.setWindowTitle(f"Pending Credit Note(s) For {self._customer_name}")
        self.setMinimumWidth(980)
        self.setMinimumHeight(440)
        self.resize(1020, 480)
        self.setModal(True)

        p = _get_palette()
        input_bg = p.get("bg", "#ffffff")
        input_text = p.get("text", "#000000")
        input_border = p.get("border", "#9db6cc")
        input_focus = p.get("accent", "#2f6fb0")
        sel_bg = p.get("selected", "#cfe2f3")
        sel_text = p.get("selected_text", "#000000")
        dis_bg = p.get("disabled_bg", "#e9eef3")
        dis_text = p.get("disabled_text", "#9aa7b4")

        self.setStyleSheet(
            f"QDialog {{ background-color: {p['surface']}; color: {p['text']}; }}"
            f"QTableWidget {{ background-color: {p['surface']}; color: {p['text']}; "
            f"gridline-color: {p['border']}; border: 1px solid {p['border']}; }}"
            f"QHeaderView::section {{ background-color: {p['accent']}; color: white; font-weight: bold; padding: 4px; border: none; }}"
            f"QLineEdit {{ background-color: {input_bg}; color: {input_text}; border: 1px solid {input_border}; "
            f"border-radius: 2px; padding: 3px 5px; font-weight: bold; font-size: 13px; "
            f"selection-background-color: {sel_bg}; selection-color: {sel_text}; }}"
            f"QLineEdit:focus {{ border: 1.5px solid {input_focus}; background-color: {input_bg}; color: {input_text}; }}"
            f"QLineEdit:read-only, QLineEdit:disabled {{ background-color: {dis_bg}; color: {dis_text}; border: 1px solid {input_border}; }}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        # Table
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels([
            "VhType", "VhNo", "VhDate", "VhAmount", "UnSettled", "CreditAmt", "DiscAmt"
        ])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table, 1)

        # Bottom buttons row
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(10)

        self.new_cn_btn = QPushButton("New Credit Note")
        self.new_cn_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['accent']}; color: white; font-weight: bold; padding: 6px 14px; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: {p['accent_hover']}; }}"
        )
        self.new_cn_btn.clicked.connect(self._on_new_credit_note)
        btn_row.addWidget(self.new_cn_btn)

        btn_row.addStretch()

        self.done_btn = QPushButton("Done")
        self.done_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['accent']}; color: white; font-weight: bold; padding: 6px 20px; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: {p['accent_hover']}; }}"
        )
        self.done_btn.clicked.connect(self._on_done)
        btn_row.addWidget(self.done_btn)

        self.close_btn = QPushButton("Close")
        self.close_btn.setStyleSheet(
            f"QPushButton {{ background-color: transparent; color: {p['text']}; border: 1px solid {p['border']}; padding: 6px 20px; border-radius: 3px; }}"
            f"QPushButton:hover {{ background-color: {p['border']}; }}"
        )
        self.close_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.close_btn)

        layout.addLayout(btn_row)

        self._load_pending_notes()

    def _load_pending_notes(self):
        p = _get_palette()
        input_bg = p.get("bg", "#ffffff")
        input_text = p.get("text", "#000000")
        input_border = p.get("border", "#9db6cc")
        input_focus = p.get("accent", "#2f6fb0")
        sel_bg = p.get("selected", "#cfe2f3")
        sel_text = p.get("selected_text", "#000000")
        dis_bg = p.get("disabled_bg", "#e9eef3")
        dis_text = p.get("disabled_text", "#9aa7b4")

        edit_style = (
            f"QLineEdit {{ background-color: {input_bg}; color: {input_text}; "
            f"border: 1px solid {input_border}; border-radius: 2px; padding: 3px 5px; "
            f"font-weight: bold; font-size: 13px; "
            f"selection-background-color: {sel_bg}; selection-color: {sel_text}; }}"
            f"QLineEdit:focus {{ border: 1.5px solid {input_focus}; background-color: {input_bg}; color: {input_text}; }}"
            f"QLineEdit:read-only, QLineEdit:disabled {{ background-color: {dis_bg}; color: {dis_text}; border: 1px solid {input_border}; }}"
        )

        notes = CreditNoteDAO.get_unsettled_by_customer(
            self._customer_id, self._customer_name
        )
        self.table.setUpdatesEnabled(False)
        self.table.setSortingEnabled(False)
        try:
            self.table.setRowCount(len(notes))
            self._row_edits = []

            remaining_needed = self._max_needed

            for row, n in enumerate(notes):
                cn_id = n["id"]
                vh_no = str(n.get("voucher_no", ""))
                vh_date = str(n.get("voucher_date", ""))
                vh_amt = float(n.get("total_amount", 0.0))
                unsettled = float(n.get("unsettled_amount", 0.0))

                # Prior adjustment if already opened
                prior_credit = 0.0
                prior_disc = 0.0
                if cn_id in self._already_applied:
                    prior_credit = float(self._already_applied[cn_id].get("credit_amount", 0.0))
                    prior_disc = float(self._already_applied[cn_id].get("discount_amount", 0.0))

                # If opening fresh and needed > 0, we can auto-fill up to remaining needed
                if prior_credit <= 0 and remaining_needed > 0 and unsettled > 0:
                    suggested = min(unsettled, remaining_needed)
                    prior_credit = suggested
                    remaining_needed -= suggested

                date_disp = vh_date
                if vh_date and len(vh_date) >= 10 and vh_date[4] == "-" and vh_date[7] == "-":
                    date_disp = f"{vh_date[8:10]}/{vh_date[5:7]}/{vh_date[:4]}"

                item_type = QTableWidgetItem("Credit Note")
                item_type.setToolTip("Credit Note")
                item_type.setFlags(item_type.flags() & ~Qt.ItemIsEditable)

                item_no = QTableWidgetItem(vh_no)
                item_no.setToolTip(vh_no)
                item_no.setFlags(item_no.flags() & ~Qt.ItemIsEditable)

                item_date = QTableWidgetItem(date_disp)
                item_date.setTextAlignment(Qt.AlignCenter)
                item_date.setToolTip(f"{date_disp} ({vh_date})" if date_disp != vh_date else vh_date)
                item_date.setFlags(item_date.flags() & ~Qt.ItemIsEditable)

                item_amt = QTableWidgetItem(f"{vh_amt:.2f}")
                item_amt.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                item_amt.setToolTip(f"{vh_amt:.2f}")
                item_amt.setFlags(item_amt.flags() & ~Qt.ItemIsEditable)

                item_unsettled = QTableWidgetItem(f"{unsettled:.2f}")
                item_unsettled.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                item_unsettled.setToolTip(f"{unsettled:.2f}")
                item_unsettled.setFlags(item_unsettled.flags() & ~Qt.ItemIsEditable)

                credit_edit = QLineEdit(f"{prior_credit:.2f}" if prior_credit > 0 else "0.0")
                credit_edit.setAlignment(Qt.AlignRight)

                disc_edit = QLineEdit(f"{prior_disc:.2f}" if prior_disc > 0 else "0.0")
                disc_edit.setAlignment(Qt.AlignRight)

                for ed in (credit_edit, disc_edit):
                    ed.setStyleSheet(edit_style)
                    ed_pal = ed.palette()
                    ed_pal.setColor(QPalette.Base, QColor(input_bg))
                    ed_pal.setColor(QPalette.Text, QColor(input_text))
                    ed.setPalette(ed_pal)

                self.table.setItem(row, 0, item_type)
                self.table.setItem(row, 1, item_no)
                self.table.setItem(row, 2, item_date)
                self.table.setItem(row, 3, item_amt)
                self.table.setItem(row, 4, item_unsettled)
                self.table.setCellWidget(row, 5, credit_edit)
                self.table.setCellWidget(row, 6, disc_edit)

                self._row_edits.append({
                    "credit_note_id": cn_id,
                    "voucher_no": vh_no,
                    "voucher_date": vh_date,
                    "total_amount": vh_amt,
                    "unsettled": unsettled,
                    "credit_edit": credit_edit,
                    "disc_edit": disc_edit,
                })

            # Ensure columns fit full text without truncation
            self.table.resizeColumnToContents(0)
            self.table.resizeColumnToContents(1)
            self.table.resizeColumnToContents(2)
            self.table.setColumnWidth(0, max(130, self.table.columnWidth(0) + 16))
            self.table.setColumnWidth(1, max(260, self.table.columnWidth(1) + 16))
            self.table.setColumnWidth(2, max(120, self.table.columnWidth(2) + 16))
            self.table.setColumnWidth(3, 95)
            self.table.setColumnWidth(4, 95)
            self.table.setColumnWidth(5, 110)
            self.table.setColumnWidth(6, 95)
        finally:
            self.table.setUpdatesEnabled(True)

    def _on_new_credit_note(self):
        dlg = _CreditNoteEntryDialog(self)
        if self._customer_id and hasattr(dlg, "customer_combo"):
            if hasattr(dlg.customer_combo, "set_selected_id"):
                dlg.customer_combo.set_selected_id(self._customer_id)
            elif hasattr(dlg.customer_combo, "findData"):
                idx = dlg.customer_combo.findData(self._customer_id)
                if idx >= 0:
                    dlg.customer_combo.setCurrentIndex(idx)
        if (dlg.exec() if hasattr(dlg, "exec") else dlg.exec_()) == QDialog.Accepted or dlg._saved:
            self._load_pending_notes()

    def _on_done(self):
        settlements = []
        for r in self._row_edits:
            try:
                credit_amt = round(float(r["credit_edit"].text() or 0.0), 2)
            except ValueError:
                credit_amt = 0.0
            try:
                disc_amt = round(float(r["disc_edit"].text() or 0.0), 2)
            except ValueError:
                disc_amt = 0.0

            if credit_amt > r["unsettled"] + 0.001:
                QMessageBox.warning(
                    self,
                    "Invalid Amount",
                    f"Credit amount ({credit_amt:.2f}) for Voucher #{r['voucher_no']} "
                    f"cannot exceed unsettled amount ({r['unsettled']:.2f})."
                )
                return

            if credit_amt < 0 or disc_amt < 0:
                QMessageBox.warning(self, "Invalid Amount", "Credit and Discount amounts cannot be negative.")
                return

            if credit_amt > 0:
                settlements.append({
                    "credit_note_id": r["credit_note_id"],
                    "voucher_no": r["voucher_no"],
                    "credit_amount": credit_amt,
                    "discount_amount": disc_amt,
                })

        self._settlements_result = settlements
        self.accept()

    def get_settlements(self) -> list[dict]:
        return self._settlements_result

    def get_total_credit_applied(self) -> float:
        return round(sum(s["credit_amount"] for s in self._settlements_result), 2)
