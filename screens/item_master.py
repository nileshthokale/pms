from __future__ import annotations

from PySide6.QtCore import QPointF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCompleter,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database.item_dao import ItemDAO
from database.name_normalize import normalize_master_name
from database.unit_dao import UnitDAO
from database.company_dao import CompanyDAO
from database.drug_dao import DrugDAO
from database.tax_structures import (
    DEFAULT_TAX_VALUE,
    GST_TAX_STRUCTURES,
    VALID_TAX_VALUES,
    is_gst_rate,
    legacy_display,
    normalize_hsn_code,
    resolve_gst_rate,
    resolve_tax_display,
    validate_hsn_code,
)

from ui.components import SearchableComboBox, setup_form_navigation
from ui.input_rules import attach_uppercase
from ui.theme import combo_subcontrols, palette
_p = palette()
_DARK_BG = _p["bg"]
_SURFACE = _p["surface"]
_BORDER = _p["border"]
_ACCENT = _p["accent"]
_ACCENT_HOVER = _p["accent_hover"]
_TEXT = _p["text"]
_TEXT_DIM = _p["text_dim"]
_ERROR = "#c0392b"
# Ingredient-row remove button.  Hover and pressed are *darker* than the
# resting fill (the previous #d32f2f was visibly lighter, so the state change
# read backwards).
_ERROR_HOVER = "#a3281c"
_ERROR_PRESSED = "#8c2118"
# Focus deepens the fill as well as drawing a white ring: the dialog behind
# the button is white, so a white ring on its own is close to invisible.
_ERROR_FOCUS = "#9c2b1e"

# Geometry of that button, in px.  The square is deliberately the same height
# as the Drug and Power controls beside it, so the row lines up.
_REMOVE_BTN_PX = 30
_REMOVE_GLYPH_PX = 14
_REMOVE_GLYPH_STROKE = 2.4
_REMOVE_TOOLTIP = "Remove ingredient"


def _tax_cell_text(item: dict) -> str:
    """Grid text for an item row using its verified GST mapping."""
    return resolve_tax_display(item.get("tax_structure"), item.get("legacy_tax_id"))


_DRUG_POPUP_MAX_ROWS = 12
"""Rows the drug selector shows at once.

Twelve rows at the dialog's 13 px font stand roughly 280 px tall, so the
popup stays a compact list.  Before this cap the combo opened one row per
drug in the master, tall enough to cover most of the dialog.
"""

_DRUG_POPUP_MAX_WIDTH = 640
"""Hard ceiling for the drug popup, so no single name can span the screen.

640 px still fits the longest real drug names (45 chars at the dialog's
13 px font need ~590 px) inside a 1366 px window with room to spare.
"""


def _drug_combo_style() -> str:
    """Styling shared by the drug selector and the popup it opens."""
    return (
        f"QComboBox {{"
        f"  background-color: {_SURFACE}; color: {_TEXT};"
        f"  border: 1px solid {_BORDER}; border-radius: 2px;"
        f"  padding: 6px; font-size: 15px; font-family: 'Segoe UI';"
        f"}}"
        f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
        + combo_subcontrols(_p, width=24)
        + f"QComboBox QLineEdit {{"
        f"  background: transparent; border: none; padding: 0px;"
        f"  color: {_TEXT}; font-size: 15px; font-family: 'Segoe UI';"
        f"}}"
    )


def _drug_popup_style(selector: str = "QAbstractItemView") -> str:
    """Dark list styling for the combo and completer popups."""
    return (
        f"{selector} {{"
        f"  background-color: {_SURFACE}; color: {_TEXT};"
        f"  border: 1px solid {_BORDER}; selection-background-color: {_ACCENT};"
        f"  selection-color: white; outline: none;"
        f"  font-size: 15px; font-family: 'Segoe UI';"
        f"}}"
    )


class _DrugComboBox(QComboBox):
    """Compact, searchable drug selector.

    A plain combo box holding the whole drug master opens a popup tall
    enough to cover the dialog.  This one is editable and carries a
    case-insensitive "contains" completer, so typing ``PARACET`` narrows the
    list to the matching drugs.  Both popups — the combo's own and the
    completer's — are capped at :data:`_DRUG_POPUP_MAX_ROWS` visible rows and
    are only as wide as the longest drug name they have to show.
    """

    drug_picked = Signal()
    """A drug was chosen from the popup, by mouse or by keyboard.

    Deliberately *not* ``currentIndexChanged``: that also fires for the
    programmatic ``setCurrentIndex`` in :meth:`select_drug`, which would make
    the dialog's drug-choice refresh re-enter itself.
    """

    def __init__(self, drugs: list[dict], parent=None):
        super().__init__(parent)
        self._drugs: list[dict] = []

        self.setMinimumWidth(200)
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setMaxVisibleItems(_DRUG_POPUP_MAX_ROWS)
        self.setPlaceholderText("-- Select Drug --")
        if self.lineEdit() is not None:
            self.lineEdit().setPlaceholderText("-- Select Drug --")
            # Enter and focus-out must leave a real drug behind, never a
            # half-typed name that no longer matches the selected index.
            self.lineEdit().editingFinished.connect(self._sync_selection_to_text)
            # Shared upper-casing hook first, so the filter receiver below
            # always sees the final spelling when it sets the prefix.
            attach_uppercase(self)
            self.lineEdit().textEdited.connect(self._filter_as_typed)
            # Navigation keys are handled in eventFilter(): the line edit
            # consumes Up/Down/Return itself, so they never reach the combo's
            # keyPressEvent via propagation.
            self.lineEdit().installEventFilter(self)

        # One model instance for the combo *and* the completer: the filter
        # and the selection therefore can never disagree.
        self._model = QStandardItemModel(self)
        self.setModel(self._model)

        completer = QCompleter(self._model, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchStartsWith)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        completer.setMaxVisibleItems(_DRUG_POPUP_MAX_ROWS)
        self.setCompleter(completer)

        # Either popup can produce the pick — the combo's own list when the
        # arrow is clicked, the completer's when the user types.
        self.activated.connect(self._on_pick)
        completer.activated.connect(self._on_pick)

        self.setStyleSheet(
            _drug_combo_style() + _drug_popup_style("QComboBox QAbstractItemView")
        )
        popup = completer.popup()
        if popup is not None:
            popup.setStyleSheet(_drug_popup_style())
            popup.setObjectName("drug_completer_popup")

        self.set_drugs(drugs)

    # -- population ---------------------------------------------------

    def set_drugs(self, drugs: list[dict]) -> None:
        """Replace the offered drugs, keeping the current choice selected."""
        previous = self.currentData()
        self.dismiss_popup()
        self._drugs = list(drugs)
        self._model.clear()
        for drug in drugs:
            entry = QStandardItem(drug["drug_name"])
            entry.setData(drug["id"], Qt.ItemDataRole.UserRole)
            self._model.appendRow(entry)
        self._fit_popup_width()
        self.select_drug(previous)

    def select_drug(self, drug_id: int | None) -> None:
        """Show ``drug_id`` as the chosen drug, or clear the field."""
        index = -1
        if drug_id is not None:
            index = self.findData(drug_id, Qt.ItemDataRole.UserRole)
        if index >= 0:
            self.setCurrentIndex(index)
        else:
            # No selection: the greyed placeholder stands in for a drug.
            self.setCurrentIndex(-1)
            self.setEditText("")

    def drug_id(self) -> int | None:
        """The chosen drug's id, or ``None`` while nothing is chosen."""
        return self.currentData()

    def chosen_name(self) -> str:
        """The chosen drug's name, or ``""`` while nothing is chosen."""
        return self.currentText() if self.currentData() is not None else ""

    # -- popup behaviour ----------------------------------------------

    def _on_pick(self, *_args) -> None:
        """Relay a mouse or keyboard pick from either popup."""
        self.drug_picked.emit()

    def dismiss_popup(self) -> None:
        """Close the combo popup and the completer popup."""
        self.hidePopup()
        popup = self.completer().popup()
        if popup is not None:
            popup.hide()

    def _fit_popup_width(self) -> None:
        """Size the popup for the longest name it can show, and no wider."""
        metrics = self.fontMetrics()
        widest = max(
            (metrics.horizontalAdvance(drug["drug_name"]) for drug in self._drugs),
            default=0,
        )
        # Room for the selection highlight and the scrollbar gutter.
        width = min(widest + 40, _DRUG_POPUP_MAX_WIDTH)
        popup = self.completer().popup()
        if popup is not None:
            popup.setMinimumWidth(width)

    def _filter_as_typed(self, _text: str = "") -> None:
        """Narrow the list as the user types, without losing the selection.

        Keeps the previously chosen drug selected while the filter is being
        edited; :meth:`_sync_selection_to_text` reconciles the index once the
        user commits the text with Enter or by leaving the field.

        The live field text is read rather than the signal argument: the
        shared upper-casing hook is connected first, so by the time this runs
        the box already holds the final spelling while the argument still
        carries the pre-conversion text.
        """
        line = self.lineEdit()
        text = (line.text() if line is not None and line.text() else _text) or self.currentText()
        completer = self.completer()
        completer.setCompletionPrefix(text)
        if text:
            completer.complete()
        else:
            popup = completer.popup()
            if popup is not None:
                popup.hide()

    def _sync_selection_to_text(self) -> None:
        """Commit typed text onto an exactly-named drug, or clear the field.

        Matched manually and case-insensitively: Qt offers no
        case-insensitive fixed-string flag for ``findText``.
        """
        typed = self.currentText().strip().casefold()
        index = -1
        for row in range(self.count()):
            if self.itemText(row).strip().casefold() == typed:
                index = row
                break
        self.setCurrentIndex(index)
        if index < 0:
            self.setEditText("")

    def eventFilter(self, watched, event) -> bool:
        """Steer popup navigation keys pressed inside the line edit."""
        from PySide6.QtCore import QEvent

        if (watched is self.lineEdit()
                and event.type() == QEvent.Type.KeyPress
                and self._popup_key(event.key())):
            return True
        return super().eventFilter(watched, event)

    def _popup_key(self, key: int) -> bool:
        """Handle one navigation key against the visible popup, if any."""
        popup = self.completer().popup()
        if popup is None or not popup.isVisible():
            return False
        if key == Qt.Key.Key_Escape:
            self.dismiss_popup()
            return True
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            model = popup.model()
            count = model.rowCount() if model is not None else 0
            if count:
                step = 1 if key == Qt.Key.Key_Down else -1
                row = (popup.currentIndex().row() + step) % count
                popup.setCurrentIndex(model.index(row, 0))
            return True
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            index = popup.currentIndex()
            if index.isValid():
                self._commit_model_row(index)
                return True
        return False

    def keyPressEvent(self, event):
        """Keyboard-friendly popup: navigate, commit, or dismiss explicitly.

        Covers keys pressed while the combo itself (rather than its line
        edit) has focus; line-edit keys go through eventFilter instead.
        """
        if self._popup_key(event.key()):
            event.accept()
            return
        super().keyPressEvent(event)

    def _commit_model_row(self, proxy_index) -> None:
        """Commit a completion-list entry as the chosen drug.

        ``proxy_index`` belongs to the completer's (filtered proxy) model,
        so the drug id is read from the index itself — proxy row numbers do
        not match the full drug list.
        """
        drug_id = proxy_index.data(Qt.ItemDataRole.UserRole)
        self.dismiss_popup()
        self.select_drug(drug_id)
        self._on_pick()


def _remove_icon(size: int = _REMOVE_GLYPH_PX,
                 stroke: float = _REMOVE_GLYPH_STROKE,
                 colour: str = "#ffffff") -> QIcon:
    """The white ✕ for the ingredient remove button, painted into an icon.

    The glyph is *drawn* rather than set as the button caption on purpose.  A
    caption is laid out inside the button's contents rect, and the
    application stylesheet's global ``QPushButton { padding: 6px 14px; }``
    collapses that rect to zero width on a 30 px square: the red fill
    rendered, the "X" never did.  A painted icon is immune both to that
    inherited padding and to whether the platform's UI font happens to carry
    U+2715 MULTIPLICATION X.
    """
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(colour))
    pen.setWidthF(stroke)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    # Inset by half the stroke so the round caps stay inside the pixmap.
    inset = stroke / 2.0 + 0.5
    far = size - inset
    painter.drawLine(QPointF(inset, inset), QPointF(far, far))
    painter.drawLine(QPointF(far, inset), QPointF(inset, far))
    painter.end()
    return QIcon(pixmap)


def _remove_button_style() -> str:
    """Stylesheet for the ingredient remove button."""
    return (
        f"QPushButton {{"
        f"  background-color: {_ERROR};"
        f"  border: none; border-radius: 3px;"
        # Pinned to zero: the global QPushButton rule would otherwise reserve
        # 6px x 14px of a 30 px square for a caption that no longer exists.
        f"  padding: 0px; margin: 0px;"
        f"}}"
        f"QPushButton:hover {{ background-color: {_ERROR_HOVER}; }}"
        f"QPushButton:pressed {{ background-color: {_ERROR_PRESSED}; }}"
        f"QPushButton:focus {{"
        f"  background-color: {_ERROR_FOCUS};"
        f"  border: 2px solid #ffffff;"
        f"}}"
    )


class _IngredientRow(QWidget):
    """A single ingredient row with drug selector, power field, and delete button."""

    drug_changed = Signal()

    def __init__(self, drugs: list[dict], parent=None):
        super().__init__(parent)
        self._drugs = drugs

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.drug_combo = _DrugComboBox(drugs)
        self.drug_combo.drug_picked.connect(self._on_drug_activated)
        layout.addWidget(self.drug_combo)

        self.power_edit = QLineEdit()
        self.power_edit.setPlaceholderText("Power")
        self.power_edit.setMaximumWidth(120)
        self.power_edit.setStyleSheet(
            f"QLineEdit {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  padding: 6px; font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {_ACCENT}; }}"
        )
        layout.addWidget(self.power_edit)

        self.delete_btn = QPushButton()
        self.delete_btn.setIcon(_remove_icon())
        self.delete_btn.setIconSize(QSize(_REMOVE_GLYPH_PX, _REMOVE_GLYPH_PX))
        self.delete_btn.setFixedSize(_REMOVE_BTN_PX, _REMOVE_BTN_PX)
        self.delete_btn.setToolTip(_REMOVE_TOOLTIP)
        self.delete_btn.setAccessibleName(_REMOVE_TOOLTIP)
        self.delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.delete_btn.setStyleSheet(_remove_button_style())
        layout.addWidget(self.delete_btn)

        layout.addStretch()

    def _on_drug_activated(self) -> None:
        """A drug was picked from the popup, by mouse or by keyboard."""
        self.drug_changed.emit()

    def set_drug_choices(self, drugs: list[dict]) -> None:
        """Offer ``drugs`` in this row, keeping its chosen drug selected."""
        self._drugs = drugs
        self.drug_combo.set_drugs(drugs)

    def get_data(self) -> dict | None:
        drug_id = self.drug_combo.drug_id()
        if drug_id is None:
            return None
        return {
            "drug_id": drug_id,
            "drug_name": self.drug_combo.chosen_name(),
            "power": self.power_edit.text().strip(),
        }


_COMPANY_POPUP_MAX_ROWS = 11
_COMPANY_POPUP_MAX_HEIGHT = 320
_COMPANY_POPUP_MIN_WIDTH = 320


class _CompanyComboBox(SearchableComboBox):
    """Searchable company selector with case-insensitive filtering.

    Limits popup height to ~300-350 px (target: 320 px), shows a vertical scrollbar,
    stays within screen area directly below the input field, preserves company database IDs,
    and prevents accidental creation of duplicate companies.
    """

    def __init__(self, parent=None):
        super().__init__(
            parent,
            placeholder="Search or select company...",
            max_visible=_COMPANY_POPUP_MAX_ROWS,
            max_height=_COMPANY_POPUP_MAX_HEIGHT,
            min_width=_COMPANY_POPUP_MIN_WIDTH,
        )
        self.setFixedHeight(38)
        attach_uppercase(self)
        combo_style = (
            f"QComboBox {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  padding: 8px; font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
            f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
            + combo_subcontrols(_p, width=24)
            + f"QComboBox QAbstractItemView {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; selection-background-color: {_ACCENT};"
            f"  font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
        )
        self.setStyleSheet(combo_style)
        line = self.lineEdit()
        if line is not None:
            line.setStyleSheet(
                f"QLineEdit {{"
                f"  background: transparent; color: {_TEXT};"
                f"  border: none; padding: 0px;"
                f"  font-size: 15px; font-family: 'Segoe UI';"
                f"}}"
            )
        popup = self._completer.popup()
        if popup is not None:
            popup.setStyleSheet(
                f"QAbstractItemView {{"
                f"  background-color: {_SURFACE}; color: {_TEXT};"
                f"  border: 1px solid {_BORDER};"
                f"  selection-background-color: {_ACCENT}; selection-color: #ffffff;"
                f"  font-size: 15px; font-family: 'Segoe UI'; outline: 0;"
                f"}}"
                f"QAbstractItemView::item {{ min-height: 26px; padding: 2px 8px; }}"
                f"QAbstractItemView::item:disabled {{ color: {_TEXT_DIM}; font-style: italic; background-color: transparent; }}"
                f"QAbstractItemView::item:selected {{ background-color: {_ACCENT}; color: #ffffff; }}"
            )


class _ItemDialog(QDialog):
    """Modal dialog for adding or editing an item."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        item: dict | None = None,
        initial_name: str = "",
        initial_unit: str = "",
    ):
        super().__init__(parent)
        self._item = item
        self._saved = False
        self._saved_item_id: int | None = None
        self._ingredient_rows: list[_IngredientRow] = []
        # One read of the drug master for the whole dialog: the rows only
        # ever narrow this list, they never re-query it.
        self._all_drugs: list[dict] = DrugDAO.get_all()
        # Index of the extra "legacy tax code" entry, when one was added for
        # an imported item.  See _select_tax_structure.
        self._legacy_tax_index: int | None = None

        self.setWindowTitle("Edit Item" if item else "Add New Item")
        self.setMinimumWidth(600)
        self.setMinimumHeight(650)
        self.setModal(True)
        self.setStyleSheet(
            f"QDialog {{ background-color: {_DARK_BG}; }}"
            f"QLabel {{ color: {_TEXT}; font-family: 'Segoe UI'; font-size: 15px; }}"
            f"QLineEdit {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  padding: 8px; font-size: 15px;"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {_ACCENT}; }}"
            f"QScrollArea {{ border: none; background: transparent; }}"
            f"QGroupBox {{"
            f"  color: {_TEXT}; font-weight: bold; font-size: 15px;"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  margin-top: 12px; padding-top: 16px;"
            f"}}"
            f"QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 6px; }}"
        )

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        container = QWidget()
        main_layout = QVBoxLayout(container)
        main_layout.setSpacing(12)
        main_layout.setContentsMargins(24, 24, 24, 24)

        # -- Item Details --
        details_group = QGroupBox("Item Details")
        form = QFormLayout(details_group)
        form.setSpacing(10)
        form.setContentsMargins(12, 20, 12, 12)

        self._item_name_edit = QLineEdit()
        self._item_name_edit.setPlaceholderText("Enter item name")
        if not item and initial_name:
            self._item_name_edit.setText(initial_name)

        combo_style = (
            f"QComboBox {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; border-radius: 2px;"
            f"  padding: 8px; font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
            f"QComboBox:hover {{ border: 1px solid {_ACCENT}; }}"
            + combo_subcontrols(_p, width=24)
            + f"QComboBox QAbstractItemView {{"
            f"  background-color: {_SURFACE}; color: {_TEXT};"
            f"  border: 1px solid {_BORDER}; selection-background-color: {_ACCENT};"
            f"  font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
        )

        self._unit_combo = QComboBox()
        self._unit_combo.setStyleSheet(combo_style)
        self._load_units()

        if not item and (initial_name or initial_unit):
            unit_hint = (initial_unit or "").strip()
            base_name = (initial_name or "").strip()
            if not unit_hint and base_name:
                parsed_base, parsed_unit = ItemDAO.parse_name_and_unit(base_name)
                if parsed_unit:
                    for u_idx in range(self._unit_combo.count()):
                        if self._unit_combo.itemData(u_idx) is not None and self._unit_combo.itemText(u_idx).strip().casefold() == parsed_unit.casefold():
                            base_name = parsed_base
                            unit_hint = parsed_unit
                            break
            elif unit_hint and base_name:
                parsed_base, parsed_unit = ItemDAO.parse_name_and_unit(base_name)
                if parsed_unit.casefold() == unit_hint.casefold():
                    base_name = parsed_base
            self._item_name_edit.setText(base_name)
            if unit_hint:
                for u_idx in range(self._unit_combo.count()):
                    if self._unit_combo.itemData(u_idx) is not None and self._unit_combo.itemText(u_idx).strip().casefold() == unit_hint.casefold():
                        self._unit_combo.setCurrentIndex(u_idx)
                        break

        name_unit_row = QHBoxLayout()
        name_unit_row.setContentsMargins(0, 0, 0, 0)
        name_unit_row.setSpacing(10)
        name_unit_row.addWidget(self._item_name_edit, 3)
        unit_lbl = QLabel("Unit *:")
        unit_lbl.setStyleSheet(f"color: {_TEXT}; font-size: 15px; font-weight: bold; font-family: 'Segoe UI';")
        name_unit_row.addWidget(unit_lbl)
        name_unit_row.addWidget(self._unit_combo, 2)

        form.addRow("Item Name *:", name_unit_row)

        self._company_combo = _CompanyComboBox(self)
        self._load_companies()
        form.addRow("Company:", self._company_combo)

        self._pack_size_edit = QLineEdit()
        self._pack_size_edit.setPlaceholderText("e.g. 10x10, 30ml")
        form.addRow("Pack Size:", self._pack_size_edit)

        self._tax_structure_combo = QComboBox()
        self._tax_structure_combo.setStyleSheet(
            self._company_combo.styleSheet())
        # Exactly the five GST options for a new item, in dropdown order,
        # carrying the bare rate as the internal value.
        for text, value in GST_TAX_STRUCTURES:
            self._tax_structure_combo.addItem(text, value)
        # A new item defaults to ZERO GST: no non-zero rate is ever
        # pre-selected, so creating an item cannot imply a tax liability.
        self._tax_structure_combo.setCurrentIndex(
            self._tax_structure_combo.findData(DEFAULT_TAX_VALUE))
        form.addRow("Tax Structure:", self._tax_structure_combo)

        self._hsn_code_edit = QLineEdit()
        self._hsn_code_edit.setPlaceholderText("e.g. 3004 or 30049099 (optional)")
        self._hsn_code_edit.setMaxLength(8)
        form.addRow("HSN Code:", self._hsn_code_edit)

        self._discount_edit = QLineEdit()
        self._discount_edit.setPlaceholderText("0.0")
        form.addRow("Discount (%):", self._discount_edit)

        self._mrp_edit = QLineEdit()
        self._mrp_edit.setPlaceholderText("0.00")
        form.addRow("MRP:", self._mrp_edit)

        self._rate_edit = QLineEdit()
        self._rate_edit.setPlaceholderText("0.00")
        form.addRow("Rate:", self._rate_edit)

        self._reorder_edit = QLineEdit()
        self._reorder_edit.setPlaceholderText("0")
        form.addRow("Reorder Stock Level:", self._reorder_edit)

        self._scheduled_edit = QLineEdit()
        self._scheduled_edit.setPlaceholderText("e.g. H1, H2, Schedule X")
        form.addRow("Scheduled:", self._scheduled_edit)

        self._location_edit = QLineEdit()
        self._location_edit.setPlaceholderText("e.g. Shelf A3, Rack 2")
        form.addRow("Location:", self._location_edit)

        self._pathy_edit = QLineEdit()
        self._pathy_edit.setPlaceholderText("e.g. Allopathy, Ayurvedic")
        form.addRow("Pathy:", self._pathy_edit)

        self._dpco_edit = QLineEdit()
        self._dpco_edit.setPlaceholderText("e.g. Yes, No")
        form.addRow("DPCO:", self._dpco_edit)

        main_layout.addWidget(details_group)

        # -- Ingredients Section --
        ingredients_group = QGroupBox("Ingredients")
        ing_layout = QVBoxLayout(ingredients_group)
        ing_layout.setSpacing(8)
        ing_layout.setContentsMargins(12, 20, 12, 12)

        self._ingredients_container = QWidget()
        self._ingredients_layout = QVBoxLayout(self._ingredients_container)
        self._ingredients_layout.setContentsMargins(0, 0, 0, 0)
        self._ingredients_layout.setSpacing(6)
        ing_layout.addWidget(self._ingredients_container)

        add_ing_btn = QPushButton("+ Add Ingredient")
        add_ing_btn.setStyleSheet(
            f"QPushButton {{"
            f"  background-color: {_ACCENT}; color: white;"
            f"  border: none; border-radius: 2px; padding: 8px 16px;"
            f"  font-weight: bold; font-size: 15px;"
            f"}}"
            f"QPushButton:hover {{ background-color: {_ACCENT_HOVER}; }}"
        )
        add_ing_btn.clicked.connect(self._add_ingredient_row)
        ing_layout.addWidget(add_ing_btn)

        main_layout.addWidget(ingredients_group)
        main_layout.addStretch()

        scroll.setWidget(container)

        # -- Main Layout --
        dlg_layout = QVBoxLayout(self)
        dlg_layout.setContentsMargins(0, 0, 0, 0)
        dlg_layout.addWidget(scroll)

        # -- Button Bar --
        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(24, 12, 24, 24)
        btn_layout.addStretch()

        save_btn = QPushButton("Save")
        save_btn.setFixedWidth(90)
        save_btn.setStyleSheet(
            f"QPushButton {{ background-color: {_ACCENT}; color: white;"
            f"  border: none; border-radius: 2px; padding: 4px 8px; font-weight: bold; }}"
            f"QPushButton:hover {{ background-color: {_ACCENT_HOVER}; }}"
        )
        save_btn.clicked.connect(self._on_save)
        btn_layout.addWidget(save_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setFixedWidth(90)
        cancel_btn.setStyleSheet(
            f"QPushButton {{ background-color: {_BORDER}; color: {_TEXT};"
            f"  border: none; border-radius: 2px; padding: 8px; }}"
            f"QPushButton:hover {{ background-color: #7d93a8; }}"
        )
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)

        setup_form_navigation(
            fields=[
                self._item_name_edit,
                self._unit_combo,
                self._company_combo,
                self._pack_size_edit,
                self._tax_structure_combo,
                self._hsn_code_edit,
                self._discount_edit,
                self._mrp_edit,
                self._rate_edit,
                self._reorder_edit,
                self._scheduled_edit,
                self._location_edit,
                self._pathy_edit,
                self._dpco_edit,
            ],
            save_btn=save_btn,
            cancel_btn=cancel_btn,
        )

        dlg_layout.addLayout(btn_layout)

        # -- Load existing data for edit --
        if item:
            self._populate(item)
        elif initial_name:
            self._unit_combo.setFocus()

        # Whether the user touched the tax dropdown since the dialog opened.
        # An untouched edit must preserve an EMPTY tax value (and provenance)
        # verbatim instead of falling through to the GST default selection.
        self._tax_touched = False
        self._tax_structure_combo.currentIndexChanged.connect(self._mark_tax_touched)

    def _mark_tax_touched(self, _index: int) -> None:
        self._tax_touched = True

    def _load_units(self):
        units = UnitDAO.get_all()
        self._unit_combo.addItem("-- Select Unit --", None)
        for u in units:
            self._unit_combo.addItem(u["unit_name"], u["id"])

    def _load_companies(self):
        raw_companies = CompanyDAO.get_all()
        companies = sorted(
            raw_companies,
            key=lambda c: (c.get("company_name") or "").strip().casefold()
        )
        items = [("-- Select Company --", None)]
        for c in companies:
            name = (c.get("company_name") or "").strip()
            cid = c.get("id")
            if name and cid is not None:
                items.append((name, cid))
        self._company_combo.populate(items)

    def _add_ingredient_row(self, drugs: list[dict] | None = None, power: str = ""):
        row = _IngredientRow(self._all_drugs)
        if power:
            row.power_edit.setText(power)
        if drugs:
            for d in drugs:
                row.drug_combo.select_drug(d["id"])
        row.drug_changed.connect(self._refresh_drug_choices)
        row.delete_btn.clicked.connect(lambda: self._remove_ingredient_row(row))
        self._ingredient_rows.append(row)
        self._ingredients_layout.addWidget(row)
        self._refresh_drug_choices()

    def _refresh_drug_choices(self):
        """Offer each row only the drugs no other row has taken.

        A drug can only be added to an item once, so a drug chosen in one row
        disappears from every other row's list.  A row's own current drug is
        always kept on offer: an item whose stored ingredients already
        contain a duplicate keeps showing — and keeps saving — exactly what
        is in the database, so editing an unrelated field cannot silently
        drop a stored ingredient.
        """
        chosen = []
        for row in self._ingredient_rows:
            data = row.get_data()
            chosen.append(data["drug_id"] if data else None)

        for index, row in enumerate(self._ingredient_rows):
            taken = {
                drug_id
                for position, drug_id in enumerate(chosen)
                if position != index and drug_id is not None
            }
            offer = [d for d in self._all_drugs if d["id"] not in taken]
            own = chosen[index]
            if own is not None and all(d["id"] != own for d in offer):
                offer.extend(d for d in self._all_drugs if d["id"] == own)
            row.set_drug_choices(offer)

    def _remove_ingredient_row(self, row: _IngredientRow):
        if row in self._ingredient_rows:
            self._ingredient_rows.remove(row)
            self._ingredients_layout.removeWidget(row)
            row.deleteLater()
            self._refresh_drug_choices()

    def _populate(self, item: dict):
        self._item_name_edit.setText(item.get("item_name", ""))

        unit_id = item.get("unit_id")
        if unit_id:
            idx = self._unit_combo.findData(unit_id)
            if idx >= 0:
                self._unit_combo.setCurrentIndex(idx)

        company_id = item.get("company_id")
        if company_id is not None:
            idx = self._company_combo.findData(company_id)
            if idx >= 0:
                self._company_combo.setCurrentIndex(idx)
            else:
                self._company_combo.setCurrentIndex(-1)
        else:
            self._company_combo.setCurrentIndex(-1)

        self._pack_size_edit.setText(item.get("pack_size", ""))
        self._select_tax_structure(item)
        self._hsn_code_edit.setText(normalize_hsn_code(item.get("hsn_code", "")))
        self._discount_edit.setText(str(item.get("discount", 0.0)))
        self._mrp_edit.setText(str(item.get("mrp", 0.0)))
        self._rate_edit.setText(str(item.get("rate", 0.0)))
        self._reorder_edit.setText(str(item.get("reorder_stock_level", 0)))
        self._scheduled_edit.setText(item.get("scheduled", ""))
        self._location_edit.setText(item.get("location", ""))
        self._pathy_edit.setText(item.get("pathy", ""))
        self._dpco_edit.setText(item.get("dpco", ""))

        # Load existing ingredients
        if item.get("id"):
            ingredients = ItemDAO.get_ingredients(item["id"])
            for ing in ingredients:
                drug_data = [{"id": ing["drug_id"], "drug_name": ing["drug_name"]}] if ing.get("drug_id") else None
                self._add_ingredient_row(drugs=drug_data, power=ing.get("power", ""))

    def _select_tax_structure(self, item: dict) -> None:
        """Select item's tax structure, matching its verified GST rate or displaying unmapped legacy flag."""
        self._tax_touched = False
        value = "" if item.get("tax_structure") is None else str(item.get("tax_structure")).strip()
        legacy_id = item.get("legacy_tax_id")

        # 1. Check if the value is directly a valid GST rate
        if is_gst_rate(value):
            index = self._tax_structure_combo.findData(value)
            if index >= 0:
                self._tax_structure_combo.setCurrentIndex(index)
                return

        # 2. Check if the value or legacy_tax_id resolves to a verified GST rate
        resolved_rate = resolve_gst_rate(value, legacy_id)
        if resolved_rate is not None:
            index = self._tax_structure_combo.findData(resolved_rate)
            if index >= 0:
                self._tax_structure_combo.setCurrentIndex(index)
                return

        # 3. If empty, select default
        if not value:
            self._tax_structure_combo.setCurrentIndex(
                self._tax_structure_combo.findData(DEFAULT_TAX_VALUE))
            return

        # 4. Truly unmapped legacy tax code (e.g. 1, 4, 15): append flagged entry
        self._tax_structure_combo.addItem(legacy_display(value), value)
        index = self._tax_structure_combo.count() - 1
        self._legacy_tax_index = index
        self._tax_structure_combo.setCurrentIndex(index)

    def _current_tax_value(self) -> str:
        """The internal tax value currently selected in the dropdown."""
        value = self._tax_structure_combo.currentData()
        return "" if value is None else str(value).strip()

    def _safe_float(self, text: str, default: float = 0.0) -> float:
        try:
            return float(text.strip()) if text.strip() else default
        except ValueError:
            return default

    def _safe_int(self, text: str, default: int = 0) -> int:
        try:
            return int(float(text.strip())) if text.strip() else default
        except ValueError:
            return default

    def _on_save(self):
        name = self._item_name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Validation", "Item Name is required.")
            return

        exclude_id = self._item["id"] if self._item else None
        unit_id = self._unit_combo.currentData()
        identity_changed = (
            self._item is None
            or normalize_master_name(name)
            != normalize_master_name(self._item.get("item_name", ""))
            or unit_id != self._item.get("unit_id")
        )
        if identity_changed:
            dup = ItemDAO.find_duplicate_name(name, unit_id, exclude_id)
            if dup is not None:
                QMessageBox.warning(
                    self,
                    "Duplicate Item",
                    f"Duplicate item name: '{dup['item_name']}' already exists for this unit.",
                )
                return

        self._company_combo.resolve_text()
        company_id = self._company_combo.currentData()

        # Tax validation.  A NEW item may only be saved with one of the five
        # GST rates.  When EDITING an imported item, the original stored value
        # stays acceptable even though it is a legacy code, so opening an old
        # item and saving an unrelated field cannot fail or silently rewrite
        # its tax history.  Only an explicit choice of a different option
        # changes the value.
        tax_value = self._current_tax_value()
        original_tax = ""
        original_legacy = None
        if self._item:
            original_tax = str(self._item.get("tax_structure") or "").strip()
            original_legacy = self._item.get("legacy_tax_id")
        if self._item and not self._tax_touched:
            # Untouched edit: keep EMPTY tax values that display the GST default
            if not original_tax:
                tax_value = ""
                new_legacy_tax_id = original_legacy
            else:
                resolved = resolve_gst_rate(original_tax, original_legacy)
                if resolved is not None:
                    tax_value = resolved
                    new_legacy_tax_id = original_legacy if original_legacy is not None else (
                        int(original_tax) if original_tax.isdigit() and original_tax not in VALID_TAX_VALUES else None
                    )
                else:
                    tax_value = original_tax
                    new_legacy_tax_id = original_legacy
        else:
            is_new_selection = (
                not self._item
                or tax_value != original_tax
                or is_gst_rate(original_tax)
            )
            if is_new_selection and tax_value not in VALID_TAX_VALUES:
                QMessageBox.warning(
                    self,
                    "Validation",
                    "Please select one of the supported GST tax structures "
                    "(GST 5%, 12%, 18%, 28% or ZERO GST).",
                )
                return

            if not self._item:
                new_legacy_tax_id = None
            elif tax_value != original_tax and tax_value != resolve_gst_rate(original_tax, original_legacy):
                # Deliberate conversion to a different GST value: provenance is cleared.
                new_legacy_tax_id = None
            else:
                new_legacy_tax_id = original_legacy

        try:
            hsn_code = validate_hsn_code(self._hsn_code_edit.text())
        except ValueError as exc:
            self._hsn_code_edit.setFocus()
            QMessageBox.warning(self, "Validation", str(exc))
            return

        kwargs = {
            "item_name": name,
            "unit_id": unit_id,
            "company_id": company_id,
            # Item Master no longer edits Category, but ItemDAO.update always
            # writes the column.  Carry the stored value straight through, so
            # saving any other field leaves an existing item's category
            # exactly as it was; only a brand new item starts out blank.
            "category_id": self._item.get("category_id") if self._item else None,
            "pack_size": self._pack_size_edit.text().strip(),
            "tax_structure": tax_value,
            "hsn_code": hsn_code,
            "discount": self._safe_float(self._discount_edit.text()),
            "mrp": self._safe_float(self._mrp_edit.text()),
            "rate": self._safe_float(self._rate_edit.text()),
            "reorder_stock_level": self._safe_int(self._reorder_edit.text()),
            "scheduled": self._scheduled_edit.text().strip(),
            "location": self._location_edit.text().strip(),
            "pathy": self._pathy_edit.text().strip(),
            "dpco": self._dpco_edit.text().strip(),
            "legacy_tax_id": new_legacy_tax_id,
        }

        # Gather ingredients
        ingredients = []
        for row in self._ingredient_rows:
            data = row.get_data()
            if data and data["drug_id"] is not None:
                ingredients.append(data)

        try:
            if self._item:
                ItemDAO.update(self._item["id"], **kwargs)
                ItemDAO.save_ingredients(self._item["id"], ingredients)
                self._saved_item_id = self._item["id"]
            else:
                item_id = ItemDAO.insert(**kwargs)
                ItemDAO.save_ingredients(item_id, ingredients)
                self._saved_item_id = item_id

            self._saved = True
            self.accept()
        except ValueError as exc:
            self._saved = False
            self._saved_item_id = None
            title = "Duplicate Item" if "duplicate" in str(exc).lower() else "Validation"
            QMessageBox.warning(self, title, str(exc))
        except Exception as exc:
            self._saved = False
            self._saved_item_id = None
            QMessageBox.critical(self, "Error Saving Item", f"Failed to save item: {exc}")

    @property
    def was_saved(self) -> bool:
        return self._saved

    @property
    def saved_item_id(self) -> int | None:
        return self._saved_item_id


class ItemMasterPage(QWidget):
    """Item Master screen with search bar, empty-tax filter, and bulk tax assignment."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._checked_item_ids: set[int] = set()
        self._populating_table = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # -- Header bar --
        self._header = QWidget()
        self._header.setFixedHeight(56)
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(16, 0, 16, 0)

        self._title_label = QLabel("Item Master")
        header_layout.addWidget(self._title_label)
        header_layout.addStretch()

        self._new_btn = QPushButton("New")
        self._new_btn.setFixedWidth(90)
        self._new_btn.clicked.connect(self._on_new)
        header_layout.addWidget(self._new_btn)

        self._edit_btn = QPushButton("Edit")
        self._edit_btn.setFixedWidth(90)
        self._edit_btn.clicked.connect(self._on_edit)
        header_layout.addWidget(self._edit_btn)

        root.addWidget(self._header)

        # -- Search & Empty Tax Filter bar --
        self._search_bar = QWidget()
        self._search_bar.setFixedHeight(48)
        search_layout = QHBoxLayout(self._search_bar)
        search_layout.setContentsMargins(16, 0, 16, 0)
        search_layout.setSpacing(10)

        self._search_label = QLabel("Item Name:")
        search_layout.addWidget(self._search_label)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText("Enter item name to search")
        self._search_edit.setFixedWidth(280)
        self._search_edit.returnPressed.connect(self._on_search)
        search_layout.addWidget(self._search_edit)

        self._search_btn = QPushButton("Search")
        self._search_btn.setFixedWidth(90)
        self._search_btn.clicked.connect(self._on_search)
        search_layout.addWidget(self._search_btn)

        self._empty_tax_btn = QPushButton("Empty Tax Items (0)")
        self._empty_tax_btn.setCheckable(True)
        self._empty_tax_btn.setToolTip(
            "Show only items with empty or unmapped GST tax structures"
        )
        self._empty_tax_btn.toggled.connect(self._on_empty_tax_toggled)
        search_layout.addWidget(self._empty_tax_btn)

        search_layout.addStretch()
        root.addWidget(self._search_bar)

        # -- Bulk Tax Assignment bar --
        self._bulk_bar = QWidget()
        self._bulk_bar.setFixedHeight(48)
        bulk_layout = QHBoxLayout(self._bulk_bar)
        bulk_layout.setContentsMargins(16, 0, 16, 0)
        bulk_layout.setSpacing(10)

        self._select_all_btn = QPushButton("Select All")
        self._select_all_btn.clicked.connect(self._on_select_all)
        bulk_layout.addWidget(self._select_all_btn)

        self._clear_sel_btn = QPushButton("Clear Selection")
        self._clear_sel_btn.clicked.connect(self._on_clear_selection)
        bulk_layout.addWidget(self._clear_sel_btn)

        self._selected_count_lbl = QLabel("0 selected")
        bulk_layout.addWidget(self._selected_count_lbl)

        bulk_layout.addStretch()

        self._bulk_tax_label = QLabel("Bulk Assign Tax:")
        bulk_layout.addWidget(self._bulk_tax_label)

        self._bulk_tax_combo = QComboBox()
        self._bulk_tax_combo.setMinimumWidth(270)
        self._bulk_tax_combo.addItem("-- Select GST Rate --", None)
        for text, value in GST_TAX_STRUCTURES:
            self._bulk_tax_combo.addItem(text, value)
        bulk_layout.addWidget(self._bulk_tax_combo)

        self._assign_tax_btn = QPushButton("Assign Tax")
        self._assign_tax_btn.clicked.connect(self._on_bulk_assign_tax)
        bulk_layout.addWidget(self._assign_tax_btn)

        self._bulk_hsn_label = QLabel("Bulk HSN:")
        bulk_layout.addWidget(self._bulk_hsn_label)

        self._bulk_hsn_edit = QLineEdit()
        self._bulk_hsn_edit.setPlaceholderText("4-8 digits (blank clears)")
        self._bulk_hsn_edit.setMaxLength(8)
        self._bulk_hsn_edit.setFixedWidth(165)
        self._bulk_hsn_edit.returnPressed.connect(self._on_bulk_assign_hsn)
        bulk_layout.addWidget(self._bulk_hsn_edit)

        self._assign_hsn_btn = QPushButton("Assign HSN")
        self._assign_hsn_btn.clicked.connect(self._on_bulk_assign_hsn)
        bulk_layout.addWidget(self._assign_hsn_btn)

        root.addWidget(self._bulk_bar)

        # -- Table --
        self._table = QTableWidget()
        self._table.setColumnCount(10)
        self._table.setHorizontalHeaderLabels([
            "ID", "Item Name", "Unit", "Category", "Pack Size", "Company", "Pathy", "Tax Structure", "Reorder Level", "HSN Code"
        ])
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(True)
        self._table.setAlternatingRowColors(False)
        self._table.setSortingEnabled(True)
        self._table.itemChanged.connect(self._on_table_item_changed)

        header_view = self._table.horizontalHeader()
        header_view.setStretchLastSection(True)
        header_view.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(1, QHeaderView.Stretch)
        header_view.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(8, QHeaderView.ResizeToContents)
        header_view.setSectionResizeMode(9, QHeaderView.ResizeToContents)

        root.addWidget(self._table, 1)
        self.refresh_theme()
        self._refresh()

    def refresh_theme(self, p: dict | None = None) -> None:
        """Apply live Day/Night palette styles across all Item Master controls."""
        p = p or palette()
        bg = p["bg"]
        surface = p["surface"]
        surface_alt = p.get("surface_alt", bg)
        border = p["border"]
        accent = p["accent"]
        accent_hover = p["accent_hover"]
        text = p["text"]
        selected = p.get("selected", surface)
        grid = p.get("grid", border)

        self.setStyleSheet(f"background-color: {bg};")
        self._header.setStyleSheet(
            f"background-color: {surface}; border-bottom: 1px solid {border};"
        )
        self._title_label.setStyleSheet(
            f"color: {text}; font-size: 22px; font-weight: bold;"
            f"background: transparent; font-family: 'Segoe UI';"
        )

        primary_btn_style = (
            f"QPushButton {{ background-color: {accent}; color: white;"
            f"  border: none; border-radius: 2px; padding: 7px 14px;"
            f"  font-weight: bold; font-size: 15px; font-family: 'Segoe UI'; }}"
            f"QPushButton:hover {{ background-color: {accent_hover}; }}"
        )
        secondary_btn_style = (
            f"QPushButton {{ background-color: {surface_alt}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px; padding: 6px 14px;"
            f"  font-size: 15px; font-family: 'Segoe UI'; }}"
            f"QPushButton:hover {{ background-color: {selected}; }}"
        )
        toggle_btn_style = (
            f"QPushButton {{ background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px; padding: 6px 14px;"
            f"  font-weight: bold; font-size: 15px; font-family: 'Segoe UI'; }}"
            f"QPushButton:hover {{ background-color: {selected}; }}"
            f"QPushButton:checked {{ background-color: {accent}; color: white;"
            f"  border: 1px solid {accent_hover}; }}"
            f"QPushButton:checked:hover {{ background-color: {accent_hover}; }}"
        )
        label_style = (
            f"color: {text}; font-size: 15px;"
            f"background: transparent; font-family: 'Segoe UI';"
        )

        self._new_btn.setStyleSheet(primary_btn_style)
        self._edit_btn.setStyleSheet(secondary_btn_style)
        self._search_bar.setStyleSheet(
            f"background-color: {surface}; border-bottom: 1px solid {border};"
        )
        self._search_label.setStyleSheet(label_style)
        self._search_edit.setStyleSheet(
            f"QLineEdit {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px;"
            f"  padding: 6px 10px; font-size: 15px;"
            f"  font-family: 'Segoe UI';"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {accent}; }}"
        )
        self._search_btn.setStyleSheet(primary_btn_style)
        self._empty_tax_btn.setStyleSheet(toggle_btn_style)

        self._bulk_bar.setStyleSheet(
            f"background-color: {surface}; border-bottom: 1px solid {border};"
        )
        self._select_all_btn.setStyleSheet(secondary_btn_style)
        self._clear_sel_btn.setStyleSheet(secondary_btn_style)
        self._selected_count_lbl.setStyleSheet(
            f"color: {text}; font-size: 15px; font-weight: bold;"
            f"background: transparent; font-family: 'Segoe UI';"
        )
        self._bulk_tax_label.setStyleSheet(label_style)
        self._bulk_tax_combo.setStyleSheet(
            f"QComboBox {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px;"
            f"  padding: 6px 8px; font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
            f"QComboBox:hover {{ border: 1px solid {accent}; }}"
            + combo_subcontrols(p, width=24)
            + f"QComboBox QAbstractItemView {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; selection-background-color: {accent};"
            f"  selection-color: white; font-size: 15px; font-family: 'Segoe UI';"
            f"}}"
        )
        self._assign_tax_btn.setStyleSheet(primary_btn_style)
        self._bulk_hsn_label.setStyleSheet(label_style)
        self._bulk_hsn_edit.setStyleSheet(
            f"QLineEdit {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; border-radius: 2px;"
            f"  padding: 5px 8px; font-size: 15px;"
            f"  font-family: 'Segoe UI';"
            f"}}"
            f"QLineEdit:focus {{ border: 1px solid {accent}; }}"
        )
        self._assign_hsn_btn.setStyleSheet(primary_btn_style)

        self._table.horizontalHeader().setStyleSheet(
            f"QHeaderView::section {{"
            f"  background-color: {surface}; color: {text};"
            f"  border: none; border-bottom: 2px solid {accent};"
            f"  padding: 4px 8px; font-weight: bold; font-size: 15px;"
            f"  font-family: 'Segoe UI';"
            f"}}"
        )
        self._table.setStyleSheet(
            f"QTableWidget {{"
            f"  background-color: {bg}; color: {text};"
            f"  border: 1px solid {border}; gridline-color: {grid};"
            f"  font-size: 15px; font-family: 'Segoe UI';"
            f"  selection-background-color: {accent};"
            f"  selection-color: white;"
            f"}}"
            f"QTableWidget::item {{ padding: 2px 6px; }}"
        )

    def _update_empty_tax_count(self) -> int:
        count = ItemDAO.count_empty_tax_items()
        self._empty_tax_btn.setText(f"Empty Tax Items ({count})")
        return count

    def _checked_item_ids_in_table(self) -> list[int]:
        ids: list[int] = []
        for row in range(self._table.rowCount()):
            id_item = self._table.item(row, 0)
            if id_item is not None and id_item.checkState() == Qt.Checked:
                try:
                    ids.append(int(id_item.text()))
                except ValueError:
                    pass
        return ids

    def _sync_checked_from_table(self) -> list[int]:
        ids = self._checked_item_ids_in_table()
        self._checked_item_ids = set(ids)
        self._selected_count_lbl.setText(f"{len(ids)} selected")
        return ids

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_table or item is None or item.column() != 0:
            return
        self._sync_checked_from_table()

    def _refresh(self, items: list[dict] | None = None):
        if items is None:
            if self._empty_tax_btn.isChecked():
                items = ItemDAO.get_empty_tax_items()
            else:
                items = ItemDAO.get_all()
        visible_ids = {int(it["id"]) for it in items if it.get("id") is not None}
        self._checked_item_ids.intersection_update(visible_ids)

        table = self._table
        sorting_enabled = table.isSortingEnabled()
        header = table.horizontalHeader()
        sort_column = header.sortIndicatorSection()
        sort_order = header.sortIndicatorOrder()
        resize_modes = [
            (column, header.sectionResizeMode(column))
            for column in range(table.columnCount())
        ]
        updates_enabled = table.updatesEnabled()

        # The table is sortable for interactive use. Keep it from sorting and
        # repainting or measuring ResizeToContents columns after every cell
        # while a full result set is populated. Restore the view settings once
        # the batch is complete.
        self._populating_table = True
        table.setUpdatesEnabled(False)
        if sorting_enabled:
            table.setSortingEnabled(False)
        for column, mode in resize_modes:
            if mode == QHeaderView.ResizeToContents:
                header.setSectionResizeMode(column, QHeaderView.Interactive)
        try:
            table.setRowCount(len(items))
            for row, item in enumerate(items):
                id_item = QTableWidgetItem(str(item["id"]))
                id_item.setFlags(
                    Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable
                )
                id_item.setCheckState(
                    Qt.Checked
                    if item["id"] in self._checked_item_ids
                    else Qt.Unchecked
                )
                if item.get("legacy_id"):
                    id_item.setToolTip(
                        f"Target Database ID: {item['id']}\nLegacy Source ID: {item['legacy_id']}"
                    )
                table.setItem(row, 0, id_item)
                table.setItem(row, 1, QTableWidgetItem(item["item_name"]))
                table.setItem(row, 2, QTableWidgetItem(item.get("unit_name", "") or ""))
                table.setItem(row, 3, QTableWidgetItem(item.get("category_name", "") or ""))
                table.setItem(row, 4, QTableWidgetItem(item.get("pack_size", "")))
                table.setItem(row, 5, QTableWidgetItem(item.get("company_name", "") or ""))
                table.setItem(row, 6, QTableWidgetItem(item.get("pathy", "")))
                table.setItem(row, 7, QTableWidgetItem(_tax_cell_text(item)))
                table.setItem(
                    row, 8, QTableWidgetItem(str(item.get("reorder_stock_level", 0)))
                )
                table.setItem(
                    row, 9, QTableWidgetItem(normalize_hsn_code(item.get("hsn_code", "")))
                )
        finally:
            for column, mode in resize_modes:
                header.setSectionResizeMode(column, mode)
            if sorting_enabled:
                table.setSortingEnabled(True)
                if sort_column >= 0:
                    table.sortItems(sort_column, sort_order)
            table.setUpdatesEnabled(updates_enabled)
            self._populating_table = False

        self._sync_checked_from_table()
        self._update_empty_tax_count()

    def _reload_items(self) -> None:
        search_text = self._search_edit.text().strip()
        empty_only = self._empty_tax_btn.isChecked()
        if not search_text and not empty_only:
            self._refresh()
        else:
            items = ItemDAO.search(search_text, empty_tax_only=empty_only)
            self._refresh(items)

    def _selected_item(self) -> dict | None:
        rows = self._table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        return {
            "id": int(self._table.item(row, 0).text()),
            "item_name": self._table.item(row, 1).text(),
        }

    def _on_new(self):
        dlg = _ItemDialog(self)
        dlg.exec()
        if dlg.was_saved:
            self._reload_items()

    def _on_edit(self):
        item = self._selected_item()
        if not item:
            QMessageBox.information(
                self, "Edit Item", "Please select an item to edit."
            )
            return
        full_item = ItemDAO.get_by_id(item["id"])
        if not full_item:
            QMessageBox.warning(
                self, "Edit Item", "Could not load item data."
            )
            return
        dlg = _ItemDialog(self, item=full_item)
        dlg.exec()
        if dlg.was_saved:
            self._reload_items()

    def _on_search(self):
        self._reload_items()

    def _on_empty_tax_toggled(self, _checked: bool):
        self._reload_items()

    def _set_all_visible_checked(self, checked: bool) -> None:
        state = Qt.Checked if checked else Qt.Unchecked
        self._populating_table = True
        try:
            for row in range(self._table.rowCount()):
                id_item = self._table.item(row, 0)
                if id_item is not None:
                    id_item.setCheckState(state)
        finally:
            self._populating_table = False
        self._sync_checked_from_table()

    def _on_select_all(self):
        self._set_all_visible_checked(True)

    def _on_clear_selection(self):
        self._set_all_visible_checked(False)

    def _on_bulk_assign_tax(self):
        checked_ids = self._checked_item_ids_in_table()
        if not checked_ids:
            QMessageBox.information(
                self,
                "Bulk Assign Tax",
                "Please check one or more items before assigning a tax structure.",
            )
            return

        tax_value = self._bulk_tax_combo.currentData()
        if tax_value is None or str(tax_value).strip() not in VALID_TAX_VALUES:
            QMessageBox.warning(
                self,
                "Bulk Assign Tax",
                "Please select a GST tax structure from the dropdown first.",
            )
            return

        tax_value_str = str(tax_value).strip()
        tax_label = self._bulk_tax_combo.currentText()
        reply = QMessageBox.question(
            self,
            "Confirm Bulk Tax Assignment",
            f"Assign '{tax_label}' to {len(checked_ids)} selected item(s)?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        try:
            updated = ItemDAO.bulk_update_tax_structure(checked_ids, tax_value_str)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Bulk Assign Tax",
                f"Failed to update tax structure: {exc}",
            )
            return

        self._checked_item_ids.difference_update(checked_ids)
        self._reload_items()
        QMessageBox.information(
            self,
            "Bulk Assign Tax",
            f"Assigned '{tax_label}' to {updated} item(s).",
        )

    def _on_bulk_assign_hsn(self):
        checked_ids = self._checked_item_ids_in_table()
        if not checked_ids:
            QMessageBox.information(
                self,
                "Bulk Edit HSN",
                "Please check one or more items before assigning an HSN Code.",
            )
            return

        try:
            clean_hsn = validate_hsn_code(self._bulk_hsn_edit.text())
        except ValueError as exc:
            self._bulk_hsn_edit.setFocus()
            QMessageBox.warning(self, "Bulk Edit HSN", str(exc))
            return

        action_desc = (
            f"Assign HSN '{clean_hsn}' to {len(checked_ids)} selected item(s)?"
            if clean_hsn
            else f"Clear HSN Code on {len(checked_ids)} selected item(s)?"
        )
        reply = QMessageBox.question(
            self,
            "Confirm Bulk HSN Update",
            action_desc,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        try:
            updated = ItemDAO.bulk_update_hsn_code(checked_ids, clean_hsn)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Bulk Edit HSN",
                f"Failed to update HSN Code: {exc}",
            )
            return

        self._checked_item_ids.difference_update(checked_ids)
        self._reload_items()
        done_msg = (
            f"Assigned HSN '{clean_hsn}' to {updated} item(s)."
            if clean_hsn
            else f"Cleared HSN Code on {updated} item(s)."
        )
        QMessageBox.information(self, "Bulk Edit HSN", done_msg)


ItemDialog = _ItemDialog
