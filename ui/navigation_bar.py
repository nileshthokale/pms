"""Traditional desktop navigation bar for the Phase 6E light theme.

Layout (top → bottom):

    ┌──────────────────────────────────────────────────────────────┐
    │ Pharmacy Management System      FY 2026-2027  admin/ADMIN ...│  title strip
    ├──────────────────────────────────────────────────────────────┤
    │ Sales  Purchase  Account  Reports  Master                    │  menu strip
    └──────────────────────────────────────────────────────────────┘

The menu strip keeps the exact same five top-level menus and actions as
before, so every existing page still opens through the same signal.
Only the visual structure changed — no business logic or permissions were
modified.
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence

MENU_SHORTCUTS = {
    "New Bill": "Ctrl+S",
    "New Purchase": "Ctrl+I",
    "Stock Adjustment": "Ctrl+A",
    "Debit Note (Return to Supplier)": "Ctrl+D",
    "Credit Note (Return from Customer)": "Ctrl+C",
    "Supplier Payment Voucher": "Ctrl+P",
    "Customer Receipt Voucher": "Ctrl+R",
    "GST Report": "Ctrl+G",
    "Daily Itemwise Sales": "Ctrl+T",
    "Daily Profit Calculation": "Ctrl+O",
    "Sales Report": "Ctrl+F1",
    "Duplicate Sales Bill": "Ctrl+Shift+F1",
}
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ui import theme
from ui import components as ui
from ui.menu_data import MENUS
from ui.theme import TYPE_FORM_LABEL, TYPE_HINT, TYPE_TABLE_DATA
from version import APP_TITLE
from database import auth
from database import financial_year
from ui.fy_view import subscribe_active_fy

# The brand strip shows the application title, so it uses the page-title
# weight of the shared type scale (a touch below the 20 px in-page title so
# it fits the 34 px chrome strip without crowding the right-hand buttons).
NAV_BRAND_PX = 20


class FinancialYearPickerDialog(QDialog):
    """Small popup for choosing which financial year to VIEW.

    Read-only by construction: it only returns the chosen row from the
    existing ``financial_years`` table.  It never activates a year, never
    creates one and never writes anything.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Financial Year")
        self.setModal(True)
        self.setFixedWidth(300)
        self._years: list[dict] = financial_year.get_financial_years()
        self._choice: dict | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        caption = QLabel("View history for financial year")
        caption.setStyleSheet(ui.label_style(dim=True, size=ui.TYPE_HINT))
        root.addWidget(caption)

        self.combo = QComboBox()
        ui.style_combo(self.combo)
        active = financial_year.get_active_financial_year()
        active_id = active["id"] if active else None
        for year in self._years:
            label = year["name"]
            if year["id"] == active_id:
                label = f"{label}  (active)"
            self.combo.addItem(label, year["id"])
        if self._years:
            index = self.combo.findData(active_id)
            self.combo.setCurrentIndex(index if index >= 0 else 0)
        root.addWidget(self.combo)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addStretch()
        self.cancel_btn = ui.ActionButton("Cancel", "secondary")
        self.cancel_btn.clicked.connect(self.reject)
        self.ok_btn = ui.ActionButton("Select", "primary")
        self.ok_btn.clicked.connect(self._accept)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.ok_btn)
        root.addLayout(buttons)

    def _accept(self):
        data = self.combo.currentData()
        self._choice = next(
            (y for y in self._years if y["id"] == data), None
        )
        self.accept()

    def selected_year(self) -> dict | None:
        """The financial year the user chose, or None if cancelled."""
        return self._choice


class NavigationBar(QWidget):
    """Top application chrome: title strip + classic menu strip."""

    menu_action_triggered = Signal(str, str)
    logout_requested = Signal()
    financial_year_view_requested = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("NavigationBar")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Row 1: title strip ───────────────────────────────────────
        title_bar = QFrame()
        title_bar.setObjectName("TitleBar")
        title_bar.setFixedHeight(34)
        tl = QHBoxLayout(title_bar)
        tl.setContentsMargins(10, 0, 8, 0)
        tl.setSpacing(8)

        import os
        is_staging = os.environ.get("PHARMACY_STAGING_MODE") == "1"
        brand_text = f"{APP_TITLE} [STAGING]" if is_staging else APP_TITLE
        self._brand_label = QLabel(brand_text)
        self._brand_label.setObjectName("BrandLabel")
        tl.addWidget(self._brand_label)

        if is_staging:
            self.staging_badge = QLabel("STAGING / AUDIT MODE")
            self.staging_badge.setObjectName("StagingBadge")
            self.staging_badge.setStyleSheet(
                "background-color: #b45309; color: #ffffff; font-weight: bold; "
                "font-size: 11px; border-radius: 3px; padding: 2px 8px; margin-left: 6px;"
            )
            tl.addWidget(self.staging_badge)

        self._menu_hint = QLabel("")
        self._menu_hint.setObjectName("NavMenuHint")
        tl.addWidget(self._menu_hint)
        tl.addStretch()

        # The navigation button is intentionally stateful: it shows the
        # year currently being viewed for reports, while the underlying
        # database active FY stays separate and is never mutated here.
        self._viewing_year: dict | None = None
        self.fy_button = QPushButton()
        self.fy_button.setObjectName("FinancialYearButton")
        self.fy_button.setFlat(True)
        self.fy_button.setCursor(Qt.PointingHandCursor)
        self.fy_button.clicked.connect(self._on_financial_year_clicked)
        tl.addWidget(self.fy_button)

        self.user_label = QLabel()
        self.user_label.setObjectName("NavUserLabel")
        self.user_label.setToolTip("Signed-in user and role")
        tl.addWidget(self.user_label)

        self.theme_btn = QPushButton()
        self.theme_btn.setObjectName("ThemeButton")
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setToolTip("Switch between day and night mode")
        self.theme_btn.clicked.connect(self._on_toggle_theme)
        tl.addWidget(self.theme_btn)

        self.logout_btn = QPushButton("Logout")
        self.logout_btn.setObjectName("LogoutButton")
        self.logout_btn.setCursor(Qt.PointingHandCursor)
        self.logout_btn.setToolTip("Sign out of the application")
        self.logout_btn.clicked.connect(self.logout_requested.emit)
        tl.addWidget(self.logout_btn)

        root.addWidget(title_bar)

        # ── Row 2: menu strip ────────────────────────────────────────
        menu_bar = QFrame()
        menu_bar.setObjectName("MenuBar")
        menu_bar.setFixedHeight(34)
        ml = QHBoxLayout(menu_bar)
        ml.setContentsMargins(4, 0, 8, 0)
        ml.setSpacing(0)

        self._menus: list[QMenu] = []
        self._top_nav_buttons: dict[str, QPushButton] = {}
        self._top_nav_menus: dict[str, QMenu] = {}
        self._action_routes: list[tuple[object, str, str]] = []

        def _populate_menu_items(parent_menu: QMenu, menu_items: list, top_label: str, path_prefix: str = ""):
            for item in menu_items:
                if isinstance(item, dict):
                    for sub_title, sub_items in item.items():
                        sub_menu = parent_menu.addMenu(sub_title)
                        sub_menu.setObjectName(f"NavSubMenu_{sub_title}")
                        new_prefix = f"{path_prefix} > {sub_title}" if path_prefix else sub_title
                        if sub_title in MENU_SHORTCUTS:
                            sub_menu.menuAction().setShortcut(QKeySequence(MENU_SHORTCUTS[sub_title]))
                            sub_menu.menuAction().triggered.connect(
                                lambda checked=False, m=top_label, a=new_prefix: self.menu_action_triggered.emit(m, a)
                            )
                            self._action_routes.append((sub_menu.menuAction(), top_label, new_prefix))
                        self._menus.append(sub_menu)
                        if isinstance(sub_items, (list, tuple)):
                            _populate_menu_items(sub_menu, sub_items, top_label, new_prefix)
                elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], (list, tuple)):
                    sub_title, sub_items = item
                    sub_menu = parent_menu.addMenu(sub_title)
                    sub_menu.setObjectName(f"NavSubMenu_{sub_title}")
                    new_prefix = f"{path_prefix} > {sub_title}" if path_prefix else sub_title
                    self._menus.append(sub_menu)
                    _populate_menu_items(sub_menu, sub_items, top_label, new_prefix)
                else:
                    item_text = item
                    if item_text == "---" or (isinstance(item_text, str) and item_text.startswith("---")):
                        parent_menu.addSeparator()
                    else:
                        action = parent_menu.addAction(item_text)
                        if item_text in MENU_SHORTCUTS:
                            action.setShortcut(QKeySequence(MENU_SHORTCUTS[item_text]))
                        if top_label == "Schedule":
                            action_arg = f"{path_prefix} > {item_text}" if path_prefix else item_text
                        else:
                            action_arg = item_text

                        self._action_routes.append((action, top_label, action_arg))
                        action.triggered.connect(
                            lambda checked=False, m=top_label, a=action_arg: self.menu_action_triggered.emit(m, a)
                        )

        for label, items in MENUS.items():
            btn = QPushButton(label)
            btn.setObjectName("NavButton")
            btn.setFlat(True)

            menu = QMenu(btn)
            menu.setObjectName(f"NavMenu_{label}")
            _populate_menu_items(menu, items, label, "")
            btn.setMenu(menu)
            self._menus.append(menu)
            self._top_nav_buttons[label] = btn
            self._top_nav_menus[label] = menu
            ml.addWidget(btn)

        ml.addStretch()

        self.status_label = QLabel("")
        self.status_label.setObjectName("NavStatus")
        ml.addWidget(self.status_label)

        root.addWidget(menu_bar)

        self._viewing_year: dict | None = None
        theme.theme_manager.on_changed(self._apply_theme)
        self._apply_theme()
        subscribe_active_fy(self, self.refresh_active_financial_year)

    @property
    def shortcut_actions(self) -> list:
        actions = []
        for menu in self._menus:
            for act in menu.actions():
                if not act.isSeparator() and not act.shortcut().isEmpty():
                    actions.append(act)
        return actions

    # ── data ─────────────────────────────────────────────────────────
    def set_viewing_financial_year(self, year: dict | None):
        """Display the year currently being viewed for reports.

        This is separate from the active financial year stored in the
        database.  The label reads "Viewing FY ..." while the tooltip keeps
        the active FY visible as a secondary fact.
        """
        self._viewing_year = dict(year) if year else None
        active = financial_year.get_active_financial_year() or financial_year.ensure_default_financial_year(auto_rollover=False)
        viewed = self._viewing_year or active
        if not viewed:
            self.fy_button.setText("Viewing FY")
            self.fy_button.setToolTip("No financial year selected")
            return

        viewing_name = str(viewed.get("name") or "")
        active_name = str(active.get("name") or "") if active else "unknown"
        self.fy_button.setText(f"Viewing FY {viewing_name}")
        if viewing_name == active_name:
            self.fy_button.setToolTip(
                f"Viewing FY {viewing_name}. Active financial year is FY {active_name}."
            )
        else:
            self.fy_button.setToolTip(
                f"Viewing FY {viewing_name}. Active financial year is FY {active_name}. "
                "Click to choose a different year for report view."
            )

    def refresh_financial_year(self):
        active = financial_year.ensure_default_financial_year(auto_rollover=False)
        if self._viewing_year is not None:
            self.set_viewing_financial_year(self._viewing_year)
        else:
            self.set_viewing_financial_year(active)

    def refresh_active_financial_year(self, fy: dict | None = None):
        """Synchronize navbar indicator and tooltip immediately on active FY switch."""
        active = fy or financial_year.ensure_default_financial_year(auto_rollover=False)
        self._viewing_year = None
        self.set_viewing_financial_year(active)

    def _on_financial_year_clicked(self):
        """Open the small financial-year picker and report the choice.

        The picker is a view-only helper: it returns the row the user
        picked and nothing is written to the database here.
        """
        dialog = FinancialYearPickerDialog(self)
        dialog.exec()
        year = dialog.selected_year()
        if year:
            self.financial_year_view_requested.emit(year)

    def refresh_user(self):
        user = getattr(auth.session, "user", None)
        if user:
            self.user_label.setText(
                f"{user.get('username', '')} / {user.get('role', '')}"
            )
        else:
            self.user_label.setText("Not signed in")
        self.refresh_permissions()

    def refresh_permissions(self):
        """Show/hide and enable/disable menus, items, and shortcuts for the active user."""
        user = getattr(auth.session, "user", None)
        enforce = user is not None

        def _sync_menu(menu: QMenu) -> bool:
            any_visible = False
            for act in menu.actions():
                if act.isSeparator():
                    continue
                sub = act.menu()
                if sub is not None:
                    sub_visible = _sync_menu(sub)
                    act.setVisible(sub_visible)
                    act.setEnabled(sub_visible)
                    if sub_visible:
                        any_visible = True
                else:
                    allowed = True
                    if enforce:
                        # Look up route tuple for this action
                        route = next(
                            ((m, a) for obj, m, a in self._action_routes if obj is act),
                            None,
                        )
                        if route is not None:
                            allowed = auth.session.can_access_menu(route[0], route[1])
                    act.setVisible(allowed)
                    act.setEnabled(allowed)
                    if allowed:
                        any_visible = True
            return any_visible

        for label, btn in self._top_nav_buttons.items():
            menu = self._top_nav_menus[label]
            visible = _sync_menu(menu)
            btn.setVisible(visible if enforce else True)
            btn.setEnabled(visible if enforce else True)

        # Also sync submenu shortcut actions explicitly
        for act, top_label, action_arg in self._action_routes:
            sub = act.menu()
            if sub is not None:
                allowed = auth.session.can_access_menu(top_label, action_arg) if enforce else True
                act.setEnabled(allowed and act.isVisible())

    def refresh_indicators(self):
        self.refresh_financial_year()
        self.refresh_user()

    # ── theme ────────────────────────────────────────────────────────
    def _apply_theme(self, mode: str | None = None):
        p = theme.theme_manager.palette()
        nav = theme.nav_palette()

        # ``#TitleBar > QLabel`` (child, not descendant) is deliberate.
        # Qt's tooltip widget (``QTipLabel``) is a QLabel whose QObject
        # parent is the widget that owns the tooltip, so a *descendant*
        # ``QLabel`` rule here also matched the tooltip and — because a
        # widget-level rule outranks the application stylesheet — replaced
        # the readable tooltip note with ``background: transparent`` and
        # the strip's text colour, which rendered as a black box.
        # ``theme.tooltip_rule()`` is appended for the same reason.
        self.setStyleSheet(
            f"#NavigationBar {{ background-color: {nav['bg']}; }}"
            f"#TitleBar {{"
            f"  background-color: {nav['bg']};"
            f"  border-bottom: 1px solid {nav['border']};"
            f"}}"
            f"#MenuBar {{"
            f"  background-color: {p['surface_alt']};"
            f"  border-bottom: 1px solid {p['border']};"
            f"}}"
            f"#TitleBar > QLabel {{"
            f"  color: {nav['text']}; background: transparent;"
            f"  font-size: {TYPE_FORM_LABEL}px; font-family: {ui.FONT_FAMILY};"
            f"}}"
            f"#TitleBar > QLabel#BrandLabel {{"
            f"  color: {nav['text']}; font-size: {NAV_BRAND_PX}px;"
            f"  font-weight: bold;"
            f"}}"
            + theme.tooltip_rule()
        )
        self._brand_label.setStyleSheet(
            f"#BrandLabel {{"
            f"  color: {nav['text']}; font-size: {NAV_BRAND_PX}px;"
            f"  font-weight: bold;"
            f"  font-family: {ui.FONT_FAMILY}; background: transparent;"
            f"}}"
        )
        self.fy_button.setStyleSheet(
            "#FinancialYearButton {"
            f"  color: {nav['text']}; background: transparent;"
            "  border: 1px solid transparent; border-radius: 2px;"
            f"  padding: 1px 6px; font-size: {TYPE_FORM_LABEL}px;"
            "  font-weight: bold;"
            f"  font-family: {ui.FONT_FAMILY};"
            "}"
            "#FinancialYearButton:hover {"
            f"  background-color: {p['selected']};"
            f"  color: {p['selected_text']};"
            "}"
            "#FinancialYearButton:pressed {"
            f"  background-color: {p['surface']};"
            "}"
        )
        # Scoped by object name rather than left as a bare declaration
        # block.  A selector-less block only ever applies to the widget it
        # is set on, so this is hygiene rather than a fix, but it keeps
        # every rule in this strip explicitly bounded to its own widget.
        self.user_label.setStyleSheet(
            "#NavUserLabel {"
            f"  color: {nav['text']}; background: transparent;"
            f"  font-size: {TYPE_FORM_LABEL}px; padding: 0 6px;"
            f"  font-family: {ui.FONT_FAMILY};"
            "}"
        )
        self._menu_hint.setStyleSheet(
            "#NavMenuHint {"
            f"  color: {nav['text']}; background: transparent;"
            f"  font-size: {TYPE_HINT}px; font-style: italic; padding-left: 8px;"
            f"  font-family: {ui.FONT_FAMILY};"
            "}"
        )
        self.status_label.setStyleSheet(
            "#NavStatus {"
            f"  color: {p['text_dim']}; background: transparent;"
            f"  font-size: {TYPE_HINT}px; padding-right: 6px;"
            f"  font-family: {ui.FONT_FAMILY};"
            "}"
        )

        for btn in self.findChildren(QPushButton):
            if btn.objectName() == "NavButton":
                btn.setStyleSheet(
                    "#NavButton {"
                    f"  color: {p['text']};"
                    "  background: transparent;"
                    "  border: none;"
                    "  padding: 4px 14px;"
                    f"  font-size: {TYPE_TABLE_DATA}px;"
                    "  font-weight: bold;"
                    f"  font-family: {ui.FONT_FAMILY};"
                    "}"
                    "#NavButton:hover {"
                    f"  background-color: {p['selected']};"
                    f"  color: {p['selected_text']};"
                    "}"
                    "#NavButton:pressed {"
                    f"  background-color: {p['surface']};"
                    "}"
                    "#NavButton::menu-indicator { image: none; width: 0; }"
                )
        for menu in self._menus:
            menu.setStyleSheet(
                "QMenu {"
                f"  background-color: {p['bg']};"
                f"  color: {p['text']};"
                f"  border: 1px solid {p['border']};"
                "  padding: 2px 0;"
                "}"
                "QMenu::item {"
                "  padding: 4px 22px;"
                f"  font-size: {TYPE_TABLE_DATA}px;"
                "  font-weight: bold;"
                f"  font-family: {ui.FONT_FAMILY};"
                "}"
                "QMenu::item:selected {"
                f"  background-color: {p['selected']};"
                f"  color: {p['selected_text']};"
                "}"
            )

        self.logout_btn.setStyleSheet(
            "#LogoutButton {"
            "  color: #ffffff;"
            f"  background-color: {p['danger']};"
            "  border: 1px solid " + nav['border'] + ";"
            "  border-radius: 2px;"
            "  padding: 2px 10px;"
            f"  font-size: {TYPE_FORM_LABEL}px; font-family: {ui.FONT_FAMILY};"
            "}"
            "#LogoutButton:hover {"
            f"  background-color: {p['danger_hover']};"
            "}"
        )
        self.theme_btn.setText(
            "\u263E  Night Mode" if theme.theme_manager.is_dark()
            else "\u2600  Day Mode"
        )
        self.theme_btn.setStyleSheet(
            "#ThemeButton {"
            f"  color: {nav['theme_btn_text']};"
            f"  background-color: {nav['theme_btn_bg']};"
            "  border: none;"
            "  border-radius: 2px;"
            "  padding: 2px 10px;"
            f"  font-size: {TYPE_FORM_LABEL}px; font-family: {ui.FONT_FAMILY};"
            "}"
            "#ThemeButton:hover {"
            f"  background-color: {nav['theme_btn_hover']};"
            "}"
        )
        self.refresh_indicators()

    def _on_toggle_theme(self):
        theme.theme_manager.toggle()
