"""Shop Profile & GST Settings screen and modal dialog."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from database.settings_dao import (
    GST_MODE_COMPOSITION,
    GST_MODE_REGULAR,
    SettingsDAO,
)
from database.tax_structures import (
    GST_STATE_CODES,
    extract_gstin_state_code,
    normalize_gstin,
    state_to_code,
)
from ui import components as ui
from ui.theme import FONT_FAMILY, palette


class ShopSettingsPage(QWidget):
    """Settings page for Shop Identity, GSTIN, State, and GST Billing Rules."""

    settings_saved = Signal(dict)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._state_items: list[tuple[str, str]] = sorted(
            GST_STATE_CODES.items(), key=lambda kv: kv[0]
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._header = ui.PageHeader("Shop & GST Settings")
        root.addWidget(self._header)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        container = QWidget()
        body = QVBoxLayout(container)
        body.setContentsMargins(20, 16, 20, 20)
        body.setSpacing(14)

        # -- Section 1: Shop Profile & Tax Identity --
        self._profile_section = ui.FormSection("Shop Profile & GST Identity")
        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.shop_name_edit = ui.style_edit(QLineEdit())
        self.shop_name_edit.setPlaceholderText("Enter your medical store name")
        self.shop_name_edit.setMinimumWidth(360)
        form.addRow(ui.style_label(QLabel("Shop Name *:")), self.shop_name_edit)

        self.shop_address_edit = ui.style_edit(QLineEdit())
        self.shop_address_edit.setPlaceholderText("Enter medical address / city (printed on bills & footer)")
        self.shop_address_edit.setMinimumWidth(360)
        form.addRow(ui.style_label(QLabel("Address:")), self.shop_address_edit)

        self.shop_phone_edit = ui.style_edit(QLineEdit())
        self.shop_phone_edit.setPlaceholderText("Enter contact number")
        self.shop_phone_edit.setFixedWidth(220)
        form.addRow(ui.style_label(QLabel("Phone / Contact:")), self.shop_phone_edit)

        gst_row = QHBoxLayout()
        gst_row.setContentsMargins(0, 0, 0, 0)
        gst_row.setSpacing(10)
        self.shop_gstin_edit = ui.style_edit(QLineEdit())
        self.shop_gstin_edit.setPlaceholderText("Optional 15-char GSTIN (e.g. 27AABCU9603R1ZM)")
        self.shop_gstin_edit.setMaxLength(25)
        self.shop_gstin_edit.setFixedWidth(250)
        self.shop_gstin_edit.textChanged.connect(self._on_gstin_changed)
        gst_row.addWidget(self.shop_gstin_edit)

        self._gst_code_badge = ui.style_label(QLabel("State Code: --"), dim=True)
        gst_row.addWidget(self._gst_code_badge)
        gst_row.addStretch(1)
        form.addRow(ui.style_label(QLabel("Shop GSTIN:")), gst_row)

        self.shop_state_combo = ui.style_combo(QComboBox())
        self.shop_state_combo.setFixedWidth(300)
        for code, state_name in self._state_items:
            self.shop_state_combo.addItem(f"{code} - {state_name}", state_name)
        self.shop_state_combo.currentIndexChanged.connect(self._on_state_changed)
        form.addRow(ui.style_label(QLabel("Shop State:")), self.shop_state_combo)

        self.shop_licence_edit = ui.style_edit(QLineEdit())
        self.shop_licence_edit.setPlaceholderText("Drug Licence No(s)")
        self.shop_licence_edit.setMinimumWidth(360)
        form.addRow(ui.style_label(QLabel("Drug Licence:")), self.shop_licence_edit)

        self.shop_jurisdiction_edit = ui.style_edit(QLineEdit())
        self.shop_jurisdiction_edit.setPlaceholderText("Jurisdiction city for bills (optional)")
        self.shop_jurisdiction_edit.setFixedWidth(240)
        form.addRow(ui.style_label(QLabel("Jurisdiction:")), self.shop_jurisdiction_edit)

        self._profile_section.add_row(form)
        body.addWidget(self._profile_section)

        # -- Section 2: GST Calculation Rules --
        self._rules_section = ui.FormSection("Purchase & Sales GST Behavior")
        rules_form = QFormLayout()
        rules_form.setSpacing(10)
        rules_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.gst_mode_combo = ui.style_combo(QComboBox())
        self.gst_mode_combo.setFixedWidth(360)
        self.gst_mode_combo.addItem("Regular Scheme (Default)", GST_MODE_REGULAR)
        self.gst_mode_combo.addItem("Composition Scheme", GST_MODE_COMPOSITION)
        self.gst_mode_combo.currentIndexChanged.connect(self._update_gst_mode_hint)
        rules_form.addRow(
            ui.style_label(QLabel("GST Registration Mode:")),
            self.gst_mode_combo,
        )

        self._gst_mode_hint = ui.style_label(
            QLabel(""),
            dim=True,
            bold=False,
        )
        self._gst_mode_hint.setWordWrap(True)
        rules_form.addRow(QLabel(""), self._gst_mode_hint)

        self.gst_on_free_qty_combo = ui.style_combo(QComboBox())
        self.gst_on_free_qty_combo.setFixedWidth(360)
        self.gst_on_free_qty_combo.addItem("No - GST on Paid Qty only (Default)", False)
        self.gst_on_free_qty_combo.addItem("Yes - Charge GST on (Paid + Free Qty)", True)
        rules_form.addRow(
            ui.style_label(QLabel("GST on free quantity:")),
            self.gst_on_free_qty_combo,
        )

        self._free_qty_hint = ui.style_label(
            QLabel(
                "Note: Default 'No' calculates GST on Paid Qty only (Amount = Paid Qty x Rate), "
                "matching existing shop billing. Choose 'Yes' when a supplier charges GST on "
                "scheme/free strips as well."
            ),
            dim=True,
            bold=False,
        )
        self._free_qty_hint.setWordWrap(True)
        rules_form.addRow(QLabel(""), self._free_qty_hint)

        self._rules_section.add_row(rules_form)
        body.addWidget(self._rules_section)

        # -- Section 3: GST Mode Switch Audit History --
        self._mode_history_section = ui.FormSection("GST Mode Switch History (Audit Log)")
        hist_hdr = QHBoxLayout()
        hist_hdr.setSpacing(8)
        self._mode_history_hint = ui.style_label(
            QLabel("Every switch between Regular and Composition mode is permanently logged."),
            dim=True,
            bold=False,
        )
        hist_hdr.addWidget(self._mode_history_hint, 1)
        self.refresh_history_btn = ui.ActionButton("Refresh History", "secondary")
        self.refresh_history_btn.clicked.connect(self.load_mode_history)
        hist_hdr.addWidget(self.refresh_history_btn)
        self._mode_history_section.add_row(hist_hdr)

        self.mode_history_table = QTableWidget(0, 4)
        self.mode_history_table.setHorizontalHeaderLabels(
            ["Switched At", "User", "Old Mode", "New Mode"]
        )
        ui.style_data_table(
            self.mode_history_table,
            stretch_columns=(0,),
            resize_to_contents=(1, 2, 3),
        )
        self.mode_history_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.mode_history_table.setMinimumHeight(110)
        self.mode_history_table.setMaximumHeight(160)
        self._mode_history_section.add_widget(self.mode_history_table)
        body.addWidget(self._mode_history_section)

        # -- Actions + Status --
        action_row = QHBoxLayout()
        action_row.setSpacing(10)

        self._status_label = ui.style_label(QLabel(""), bold=False, dim=True)
        action_row.addWidget(self._status_label, 1)

        self.reset_btn = ui.ActionButton("Reload Saved", "secondary")
        self.reset_btn.clicked.connect(self.load_settings)
        action_row.addWidget(self.reset_btn)

        self.save_btn = ui.ActionButton("Save Settings", "primary")
        self.save_btn.clicked.connect(self._on_save)
        action_row.addWidget(self.save_btn)

        body.addLayout(action_row)
        body.addStretch(1)

        self._scroll.setWidget(container)
        root.addWidget(self._scroll, 1)

        ui.setup_form_navigation(
            fields=[
                self.shop_name_edit,
                self.shop_address_edit,
                self.shop_phone_edit,
                self.shop_gstin_edit,
                self.shop_state_combo,
                self.shop_licence_edit,
                self.shop_jurisdiction_edit,
                self.gst_mode_combo,
                self.gst_on_free_qty_combo,
            ],
            save_btn=self.save_btn,
        )

        self.refresh_theme()
        self.load_settings()

    def load_settings(self) -> None:
        prof = SettingsDAO.get_shop_profile()
        self.shop_name_edit.setText(prof.get("shop_name", ""))
        self.shop_address_edit.setText(prof.get("shop_address", ""))
        self.shop_phone_edit.setText(prof.get("shop_phone", ""))
        self.shop_gstin_edit.setText(prof.get("shop_gstin", ""))
        self.shop_licence_edit.setText(prof.get("shop_licence", ""))
        self.shop_jurisdiction_edit.setText(prof.get("shop_jurisdiction", ""))

        target_state = (prof.get("shop_state") or "MAHARASHTRA").strip().upper()
        target_code = prof.get("shop_state_code") or state_to_code(target_state) or "27"
        idx = self.shop_state_combo.findData(target_state)
        if idx < 0 and target_code in GST_STATE_CODES:
            idx = self.shop_state_combo.findData(GST_STATE_CODES[target_code])
        if idx >= 0:
            self.shop_state_combo.setCurrentIndex(idx)
        self._update_code_badge()

        gst_mode = SettingsDAO.get_gst_mode()
        m_idx = self.gst_mode_combo.findData(gst_mode)
        if m_idx >= 0:
            self.gst_mode_combo.setCurrentIndex(m_idx)
        self._update_gst_mode_hint()

        gst_on_free = SettingsDAO.is_gst_on_free_qty()
        f_idx = self.gst_on_free_qty_combo.findData(gst_on_free)
        if f_idx >= 0:
            self.gst_on_free_qty_combo.setCurrentIndex(f_idx)
        self.load_mode_history()
        self._status_label.setText("")

    def _update_gst_mode_hint(self) -> None:
        mode = self.gst_mode_combo.currentData() if hasattr(self, "gst_mode_combo") else GST_MODE_REGULAR
        if mode == GST_MODE_COMPOSITION:
            self._gst_mode_hint.setText(
                "Composition Scheme: Sales issue a 'Bill of Supply' with 0% GST (no tax charged to "
                "customers). Purchase GST paid to suppliers is added to item cost/NetRate with no "
                "Input Tax Credit (ITC) claimed."
            )
        else:
            self._gst_mode_hint.setText(
                "Regular Scheme (Default): Sales charge applicable GST with CGST/SGST/IGST breakup "
                "and Purchases claim Input Tax Credit (ITC) per supplier invoice."
            )

    def load_mode_history(self) -> None:
        if not hasattr(self, "mode_history_table"):
            return
        logs = SettingsDAO.get_gst_mode_logs(limit=100)
        self.mode_history_table.setRowCount(len(logs))
        for r_idx, row in enumerate(logs):
            vals = (
                str(row.get("switched_at") or ""),
                str(row.get("user_name") or ""),
                str(row.get("old_mode") or ""),
                str(row.get("new_mode") or ""),
            )
            for c_idx, txt in enumerate(vals):
                item = QTableWidgetItem(txt)
                if c_idx >= 2:
                    item.setTextAlignment(Qt.AlignCenter)
                self.mode_history_table.setItem(r_idx, c_idx, item)

    def _on_gstin_changed(self, text: str) -> None:
        code = extract_gstin_state_code(text)
        if code and code in GST_STATE_CODES:
            idx = self.shop_state_combo.findData(GST_STATE_CODES[code])
            if idx >= 0 and self.shop_state_combo.currentIndex() != idx:
                self.shop_state_combo.setCurrentIndex(idx)
        self._update_code_badge()

    def _on_state_changed(self, _idx: int) -> None:
        self._update_code_badge()

    def _update_code_badge(self) -> None:
        state_name = self.shop_state_combo.currentData() or ""
        gst_code = extract_gstin_state_code(self.shop_gstin_edit.text())
        code = gst_code or state_to_code(state_name) or "--"
        self._gst_code_badge.setText(f"State Code: {code}")

    def _on_save(self) -> bool:
        shop_name = self.shop_name_edit.text().strip()
        if not shop_name:
            QMessageBox.warning(self, "Validation", "Shop Name is required.")
            self.shop_name_edit.setFocus()
            return False

        gstin_norm = normalize_gstin(self.shop_gstin_edit.text())
        if gstin_norm:
            if len(gstin_norm) != 15 or not extract_gstin_state_code(gstin_norm):
                QMessageBox.warning(
                    self,
                    "Invalid GSTIN",
                    "Shop GSTIN must be a valid 15-character GSTIN starting with a 2-digit "
                    "Indian state code (or leave blank if unregistered).",
                )
                self.shop_gstin_edit.setFocus()
                self.shop_gstin_edit.selectAll()
                return False

        state_name = str(self.shop_state_combo.currentData() or "MAHARASHTRA").strip().upper()
        state_code = extract_gstin_state_code(gstin_norm) or state_to_code(state_name) or "27"

        selected_mode = str(self.gst_mode_combo.currentData() or GST_MODE_REGULAR)
        saved_profile = SettingsDAO.save_shop_profile(
            shop_name=shop_name,
            shop_address=self.shop_address_edit.text().strip(),
            shop_phone=self.shop_phone_edit.text().strip(),
            shop_gstin=gstin_norm,
            shop_state=state_name,
            shop_state_code=state_code,
            shop_licence=self.shop_licence_edit.text().strip(),
            shop_jurisdiction=self.shop_jurisdiction_edit.text().strip(),
            gst_mode=selected_mode,
        )
        SettingsDAO.set_gst_on_free_qty(bool(self.gst_on_free_qty_combo.currentData()))
        self.shop_gstin_edit.setText(gstin_norm)
        self.load_mode_history()
        self._status_label.setText("Settings saved.")
        self.settings_saved.emit(saved_profile)
        return True

    def refresh_theme(self) -> None:
        p = palette()
        self.setStyleSheet(
            f"QWidget {{ background-color: {p['bg']}; font-family: {FONT_FAMILY}; }}"
        )
        ui.refresh_tree(self)


class ShopSettingsDialog(QDialog):
    """Modal dialog wrapper for editing Shop & GST Settings from transaction screens."""

    def __init__(self, parent: QWidget | None = None, *, welcome_mode: bool = False):
        super().__init__(parent)
        self._welcome_mode = bool(welcome_mode)
        self.setWindowTitle(
            "Welcome — fill your medical details" if self._welcome_mode else "Shop & GST Settings"
        )
        self.setMinimumWidth(680)
        self.setMinimumHeight(600 if self._welcome_mode else 560)
        self.setModal(True)

        self._saved = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._welcome_banner: QLabel | None = None
        if self._welcome_mode:
            p = palette()
            banner = QLabel(
                "Welcome! Please fill in your medical store details below. "
                "They appear immediately on bills, reports, and the software licence footer."
            )
            banner.setWordWrap(True)
            banner.setStyleSheet(
                f"background-color: {p['surface']}; color: {p['accent']};"
                f"border-bottom: 1px solid {p['border']}; padding: 10px 18px;"
                f"font-size: 14px; font-weight: bold; font-family: {FONT_FAMILY};"
            )
            self._welcome_banner = banner
            layout.addWidget(banner)

        self.page = ShopSettingsPage(self)
        # Re-purpose bottom Save button to accept modal on valid save
        self.page.save_btn.clicked.disconnect()
        self.page.save_btn.clicked.connect(self._on_save_and_close)

        cancel_btn = ui.ActionButton(
            "Skip for now" if self._welcome_mode else "Close", "secondary"
        )
        cancel_btn.clicked.connect(self.reject)
        btn_bar = self.page.save_btn.parentWidget().layout()
        if btn_bar is not None:
            btn_bar.addWidget(cancel_btn)

        layout.addWidget(self.page, 1)
        if self._welcome_mode:
            self.page.shop_name_edit.setFocus()

    def _on_save_and_close(self) -> None:
        if self.page._on_save():
            self._saved = True
            self.accept()

    @property
    def was_saved(self) -> bool:
        return self._saved
