from PySide6.QtCore import Qt, QEvent, QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import os
import screens
from database import init_database
from database import auth
from database import financial_year
import version
from ui import theme
from ui.fy_view import subscribe_active_fy
from ui.input_rules import install_uppercase_input, ensure_caps_lock_on


def _get_window_title(action: str = "") -> str:
    """Return the application window title, ensuring staging mode branding is preserved."""
    base = version.APP_TITLE
    if os.environ.get("PHARMACY_STAGING_MODE") == "1":
        if "[STAGING / AUDIT MODE]" not in base:
            base = f"{version.APP_NAME} [STAGING / AUDIT MODE] v{version.APP_VERSION}"
    if action:
        return f"{base}  -  {action}"
    return base
from ui import components as ui
from ui.menu_data import MENUS
from ui.navigation_bar import NavigationBar


class PlaceholderPage(QWidget):
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(ui.PageHeader(title))
        body = QLabel(title)
        body.setAlignment(Qt.AlignCenter)
        body.setStyleSheet(ui.label_style(dim=True))
        layout.addWidget(body, 1)


class _DrugLicenceAlertBanner(QFrame):
    """Non-blocking, dismissible Drug Licence expiry alert bar in MainWindow."""

    open_settings_requested = Signal()
    dismiss_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("DrugLicenceAlertBanner")
        self.setFrameShape(QFrame.StyledPanel)
        self._alerts: list[dict] = []
        self._highest_severity = "NOTICE"

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(10)

        self.severity_badge = QLabel("DRUG LICENCE ALERT")
        self.severity_badge.setObjectName("DLAlertSeverityBadge")
        layout.addWidget(self.severity_badge)

        self.message_label = QLabel("")
        self.message_label.setObjectName("DLAlertMessageLabel")
        self.message_label.setWordWrap(True)
        self.message_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.message_label, 1)

        self.settings_btn = QPushButton("Update Expiry")
        self.settings_btn.setObjectName("DLAlertSettingsButton")
        self.settings_btn.setCursor(Qt.PointingHandCursor)
        self.settings_btn.clicked.connect(self.open_settings_requested.emit)
        layout.addWidget(self.settings_btn)

        self.dismiss_btn = QPushButton("Dismiss")
        self.dismiss_btn.setObjectName("DLAlertDismissButton")
        self.dismiss_btn.setCursor(Qt.PointingHandCursor)
        self.dismiss_btn.clicked.connect(self.dismiss_requested.emit)
        layout.addWidget(self.dismiss_btn)

        self.hide()
        self.refresh_theme()

    def set_can_open_settings(self, allowed: bool) -> None:
        self.settings_btn.setVisible(bool(allowed))

    def set_alerts(self, alerts: list[dict]) -> None:
        self._alerts = list(alerts or [])
        if not self._alerts:
            self.message_label.setText("")
            self.setToolTip("")
            self.hide()
            return

        top = self._alerts[0]
        sev = str(top.get("severity") or "NOTICE")
        bucket = str(top.get("bucket") or "90d")
        self._highest_severity = sev

        badge_map = {
            "expired": "DL EXPIRED",
            "7d": "DL URGENT (≤7d)",
            "30d": "DL WARNING (≤30d)",
            "90d": "DL NOTICE (≤90d)",
        }
        self.severity_badge.setText(badge_map.get(bucket, "DL ALERT"))

        summary_parts = [str(a.get("message") or "") for a in self._alerts if a.get("message")]
        self.message_label.setText(
            f"Drug Licence Alert: {'; '.join(summary_parts)}  (Non-blocking — billing remains active)"
        )
        tooltip_lines = [
            "Drug Licence Expiry Status (alerts only — billing is never blocked):"
        ] + [f"• {line}" for line in summary_parts]
        self.setToolTip("\n".join(tooltip_lines))
        self.refresh_theme()

    def refresh_theme(self) -> None:
        p = theme.theme_manager.palette()
        is_dark = p["bg"] == "#000000"
        sev = self._highest_severity

        if sev in ("CRITICAL", "URGENT"):
            bg = "#3b1111" if is_dark else "#fdecec"
            border = "#ef4444" if is_dark else "#dc2626"
            fg = "#fecaca" if is_dark else "#7f1d1d"
            badge_bg = "#dc2626" if is_dark else "#b91c1c"
        elif sev == "WARNING":
            bg = "#3b2508" if is_dark else "#fff3e0"
            border = "#f59e0b" if is_dark else "#d97706"
            fg = "#fde68a" if is_dark else "#78350f"
            badge_bg = "#d97706" if is_dark else "#b45309"
        else:
            bg = "#10243b" if is_dark else "#e8f2fc"
            border = "#3b82f6" if is_dark else "#2f6fb0"
            fg = "#bfdbfe" if is_dark else "#1e3a8a"
            badge_bg = "#2563eb" if is_dark else "#1d4ed8"

        self.setStyleSheet(
            f"QFrame#DrugLicenceAlertBanner {{ background-color: {bg}; "
            f"border-bottom: 1px solid {border}; border-top: 1px solid {border}; }}"
        )
        self.severity_badge.setStyleSheet(
            f"background-color: {badge_bg}; color: #ffffff; font-weight: bold; "
            f"font-size: 11px; border-radius: 3px; padding: 2px 8px; "
            f"font-family: {theme.FONT_FAMILY};"
        )
        self.message_label.setStyleSheet(
            f"color: {fg}; background: transparent; font-size: 12px; "
            f"font-weight: 600; font-family: {theme.FONT_FAMILY};"
        )
        btn_style = (
            f"QPushButton {{ background-color: {p['bg']}; color: {fg}; "
            f"border: 1px solid {border}; border-radius: 3px; "
            f"padding: 2px 10px; font-size: 11px; font-weight: bold; "
            f"font-family: {theme.FONT_FAMILY}; }}"
            f"QPushButton:hover {{ background-color: {p['surface']}; }}"
        )
        self.settings_btn.setStyleSheet(btn_style)
        self.dismiss_btn.setStyleSheet(btn_style)


class _SystemDateDriftBanner(QFrame):
    """Non-blocking, dismissible warning banner when PC date differs from last bill date."""

    dismiss_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SystemDateDriftBanner")
        self.setFrameShape(QFrame.StyledPanel)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(10)

        self.badge_label = QLabel("SYSTEM DATE CHECK")
        self.badge_label.setObjectName("DateDriftBadge")
        layout.addWidget(self.badge_label)

        self.message_label = QLabel("")
        self.message_label.setObjectName("DateDriftMessageLabel")
        self.message_label.setWordWrap(True)
        self.message_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.message_label, 1)

        self.dismiss_btn = QPushButton("Dismiss")
        self.dismiss_btn.setObjectName("DateDriftDismissButton")
        self.dismiss_btn.setCursor(Qt.PointingHandCursor)
        self.dismiss_btn.clicked.connect(self.dismiss_requested.emit)
        layout.addWidget(self.dismiss_btn)

        self.hide()
        self.refresh_theme()

    def set_drift(self, drift: dict | None) -> None:
        if not drift or not drift.get("has_drift"):
            self.message_label.setText("")
            self.setToolTip("")
            self.hide()
            return
        msg = str(drift.get("message") or "").strip()
        self.message_label.setText(msg)
        self.setToolTip(msg)
        self.refresh_theme()

    def refresh_theme(self) -> None:
        p = theme.theme_manager.palette()
        is_dark = p["bg"] == "#000000"
        bg = "#3b2508" if is_dark else "#fff3e0"
        border = "#f59e0b" if is_dark else "#d97706"
        fg = "#fde68a" if is_dark else "#78350f"
        badge_bg = "#d97706" if is_dark else "#b45309"

        self.setStyleSheet(
            f"QFrame#SystemDateDriftBanner {{ background-color: {bg}; "
            f"border-bottom: 1px solid {border}; border-top: 1px solid {border}; }}"
        )
        self.badge_label.setStyleSheet(
            f"background-color: {badge_bg}; color: #ffffff; font-weight: bold; "
            f"font-size: 11px; border-radius: 3px; padding: 2px 8px; "
            f"font-family: {theme.FONT_FAMILY};"
        )
        self.message_label.setStyleSheet(
            f"color: {fg}; background: transparent; font-size: 12px; "
            f"font-weight: 600; font-family: {theme.FONT_FAMILY};"
        )
        self.dismiss_btn.setStyleSheet(
            f"QPushButton {{ background-color: {p['bg']}; color: {fg}; "
            f"border: 1px solid {border}; border-radius: 3px; "
            f"padding: 2px 10px; font-size: 11px; font-weight: bold; "
            f"font-family: {theme.FONT_FAMILY}; }}"
            f"QPushButton:hover {{ background-color: {p['surface']}; }}"
        )


class MainWindowShortcutFilter(QObject):
    """Application-wide hotkey filter for PMS navigation shortcuts."""

    def __init__(self, main_win: "PharmacyMainWindow"):
        super().__init__(main_win)
        self.main_win = main_win

    def eventFilter(self, watched, event):
        if event.type() != QEvent.KeyPress:
            return False
        from licensing.gate import current_gate
        gate = current_gate()
        if gate is not None and not gate.allowed:
            return False  # Keep lock-screen input available without pharmacy hotkeys.
        mods = event.modifiers()
        key = event.key()

        # Alt+S: in Counter Sale -> open Save Bill popup; in popup -> save bill directly.
        if (mods & Qt.AltModifier) and key == Qt.Key_S:
            if not auth.session.can_access_menu("Sales", "New Bill"):
                return True
            active_dlg = QApplication.activeModalWidget() or QApplication.activeWindow()
            if active_dlg is not None and hasattr(active_dlg, "_on_final_save"):
                active_dlg._on_final_save()
                return True
            curr = self.main_win._stack.currentWidget()
            if self.main_win._is_route_current("Sales:New Bill"):
                if hasattr(curr, "_sale_panel"):
                    curr._sale_panel._on_save()
                return True

        if mods == Qt.ControlModifier:
            # Ctrl+S: Counter Sale page
            if key == Qt.Key_S:
                self.main_win._open_counter_sale()
                return True

            # Ctrl+B: Sales Bill
            elif key == Qt.Key_B:
                self.main_win._open_sales_bill()
                return True

            # Ctrl+I: New Purchase page
            elif key == Qt.Key_I:
                self.main_win._on_menu_action("Purchase", "New Purchase")
                return True

            # Ctrl+A: Stock Adjustment
            elif key == Qt.Key_A:
                from PySide6.QtWidgets import QLineEdit, QTextEdit, QPlainTextEdit
                fw = QApplication.focusWidget()
                if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit)) and fw.text() and not fw.hasSelectedText():
                    return False  # Let editor Select All
                self.main_win._open_stock_adjustment()
                return True

            # Ctrl+C: Credit Note (Return from Customer)
            elif key == Qt.Key_C:
                from PySide6.QtWidgets import QLineEdit, QTextEdit, QPlainTextEdit
                fw = QApplication.focusWidget()
                if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit)) and fw.hasSelectedText():
                    return False  # Let editor Copy
                self.main_win._on_menu_action("Purchase", "Credit Note (Return from Customer)")
                return True

            # Ctrl+D: Debit Note (Return to Supplier)
            elif key == Qt.Key_D:
                self.main_win._on_menu_action("Purchase", "Debit Note (Return to Supplier)")
                return True

            # Ctrl+P: Supplier Payment Voucher
            elif key == Qt.Key_P:
                self.main_win._on_menu_action("Account", "Supplier Payment Voucher")
                return True

            # Ctrl+R: Customer Receipt / Payment Voucher
            elif key == Qt.Key_R:
                self.main_win._on_menu_action("Account", "Customer Receipt Voucher")
                return True

            # Ctrl+G: GST Report
            elif key == Qt.Key_G:
                self.main_win._on_menu_action("Reports", "GST Report")
                return True

            # Ctrl+T: Daily Itemwise Sales
            elif key == Qt.Key_T:
                self.main_win._on_menu_action("Reports", "Daily Itemwise Sales")
                return True

        return False


class PharmacyMainWindow(QMainWindow):
    active_financial_year_changed = Signal(dict)

    def __init__(self, initialize_database: bool = True):
        super().__init__()
        install_uppercase_input(QApplication.instance())
        ensure_caps_lock_on()
        if initialize_database:
            init_database()
            auth.ensure_auth_schema()
            financial_year.ensure_default_financial_year()
        self.setWindowTitle(_get_window_title())
        # Desktop-first: comfortable at 1366x768 and scales up to 1920x1080.
        self.resize(1366, 760)
        self.setMinimumSize(1024, 640)

        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self._nav = NavigationBar()
        self._nav.menu_action_triggered.connect(self._on_menu_action)
        self._nav.logout_requested.connect(self._on_logout)
        self._nav.financial_year_view_requested.connect(
            self._on_financial_year_view
        )
        root_layout.addWidget(self._nav)

        self._dl_banner_dismissed = False
        self._last_dl_signature: tuple[str, str, str] | None = None
        self._dl_banner = _DrugLicenceAlertBanner(self)
        self._dl_banner.open_settings_requested.connect(self._open_shop_settings_from_dl_banner)
        self._dl_banner.dismiss_requested.connect(self._on_dismiss_dl_banner)
        root_layout.addWidget(self._dl_banner)

        self._date_drift_dismissed = False
        self._date_drift_banner = _SystemDateDriftBanner(self)
        self._date_drift_banner.dismiss_requested.connect(self._on_dismiss_date_drift_banner)
        root_layout.addWidget(self._date_drift_banner)

        self._stack = QStackedWidget()
        root_layout.addWidget(self._stack, 1)

        self._viewing_financial_year: dict | None = None
        self._build_pages()

        for act in self._nav.shortcut_actions:
            self.addAction(act)
        self._shortcut_filter = MainWindowShortcutFilter(self)
        QApplication.instance().installEventFilter(self._shortcut_filter)
        self._restricted_page = PlaceholderPage("Access Restricted")
        self._stack.addWidget(self._restricted_page)
        theme.theme_manager.on_changed(self._on_theme_changed)
        self._apply_theme()
        subscribe_active_fy(self, self._on_active_financial_year_changed)
        self._bind_dl_profile_listener()
        self._show_pending_fy_notifications()
        self.refresh_permissions()
        self.refresh_drug_licence_banner()
        self.refresh_system_date_drift_banner()

    def _show_pending_fy_notifications(self):
        for err in financial_year.consume_rollover_errors():
            QMessageBox.critical(self, "Financial Year Rollover Aborted", err)
        for msg in financial_year.consume_rollover_notifications():
            QMessageBox.information(self, "New Financial Year", msg)

    def _open_counter_sale(self):
        if not auth.session.can_access_menu("Sales", "New Bill"):
            self._on_menu_action("Sales", "New Bill")
            return
        self._on_menu_action("Sales", "New Bill")
        curr = self._stack.currentWidget()
        if hasattr(curr, "focus_entry"):
            curr.focus_entry()
        elif hasattr(curr, "_sale_panel"):
            curr._sale_panel.focus_patient_name()

    def _open_sales_bill(self):
        if not auth.session.can_access_menu("Sales", "New Bill"):
            self._on_menu_action("Sales", "New Bill")
            return
        curr = self._stack.currentWidget()
        if self._is_route_current("Sales:New Bill"):
            if hasattr(curr, "_sale_panel") and curr._sale_panel._item_rows:
                curr._sale_panel._on_save()
            elif hasattr(curr, "focus_entry"):
                curr.focus_entry()
        else:
            self._on_menu_action("Sales", "New Bill")
            curr = self._stack.currentWidget()
            if hasattr(curr, "focus_entry"):
                curr.focus_entry()

    def _open_stock_adjustment(self):
        if not auth.session.can_access_menu("Purchase", "Stock Adjustment"):
            self._on_menu_action("Purchase", "Stock Adjustment")
            return
        curr = self._stack.currentWidget()
        if self._is_route_current("Purchase:Stock Adjustment") or self._is_route_current("Purchase:Adjusted Stock"):
            if hasattr(curr, "_on_new"):
                curr._on_new()
        else:
            self._on_menu_action("Purchase", "Stock Adjustment")

    @classmethod
    def _flatten_menu_items(cls, items, parent_path: str = ""):
        for item in items:
            if isinstance(item, dict):
                for sub_title, sub_items in item.items():
                    current_path = f"{parent_path} > {sub_title}" if parent_path else sub_title
                    if isinstance(sub_items, (list, tuple)):
                        yield from cls._flatten_menu_items(sub_items, current_path)
                    else:
                        yield sub_items, current_path
            elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], (list, tuple)):
                sub_title, sub_items = item
                current_path = f"{parent_path} > {sub_title}" if parent_path else sub_title
                yield from cls._flatten_menu_items(sub_items, current_path)
            else:
                if item == "---" or (isinstance(item, str) and item.startswith("---")):
                    continue
                yield item, (parent_path if parent_path else None)

    def _build_pages(self):
        """Register cheap route placeholders; page widgets are built on demand."""
        page_index = 0
        self._page_factories: dict[int, object] = {}
        self._page_instances: dict[int, QWidget] = {}
        self._page_map: dict[str, int] = {}
        self._page_routes: dict[int, tuple[str, str]] = {}

        for menu_name, items in MENUS.items():
            for item_name, sub_title in self._flatten_menu_items(items):
                self._page_factories[page_index] = (
                    lambda menu=menu_name, item=item_name, section=sub_title:
                    self._create_page(menu, item, section)
                )
                self._stack.addWidget(QWidget(self._stack))
                self._page_routes[page_index] = (menu_name, item_name)
                self._page_map[f"{menu_name}:{item_name}"] = page_index
                if sub_title:
                    self._page_map[f"{menu_name}:{sub_title}:{item_name}"] = page_index
                    self._page_map[f"{menu_name}:{sub_title} > {item_name}"] = page_index
                page_index += 1

        if "Reports:Sales Report" not in self._page_map:
            self._page_factories[page_index] = (
                lambda: self._create_page("Reports", "Sales Report", None)
            )
            self._stack.addWidget(QWidget(self._stack))
            self._page_map["Reports:Sales Report"] = page_index
            page_index += 1
        if "Reports:Daily Sales Report" not in self._page_map and "Reports:Sales Report" in self._page_map:
            self._page_map["Reports:Daily Sales Report"] = self._page_map["Reports:Sales Report"]
        if "Reports:Purchase Report" not in self._page_map:
            self._page_factories[page_index] = (
                lambda: self._create_page("Reports", "Purchase Report", None)
            )
            self._stack.addWidget(QWidget(self._stack))
            self._page_map["Reports:Purchase Report"] = page_index
            page_index += 1
        if "Reports:Doctor's Reports" not in self._page_map and "Reports:Doctorwise Item Sale" in self._page_map:
            self._page_map["Reports:Doctor's Reports"] = self._page_map["Reports:Doctorwise Item Sale"]
        if "Purchase:Debit Note (Return to Supplier)" in self._page_map:
            self._page_map["Account:Debit Note (Return to Supplier)"] = self._page_map["Purchase:Debit Note (Return to Supplier)"]
            self._page_map["Account:Debit Note"] = self._page_map["Purchase:Debit Note (Return to Supplier)"]
            self._page_map["Purchase:Debit Note"] = self._page_map["Purchase:Debit Note (Return to Supplier)"]
        if "Purchase:Credit Note (Return from Customer)" in self._page_map:
            self._page_map["Account:Credit Note (Return from Customer)"] = self._page_map["Purchase:Credit Note (Return from Customer)"]
            self._page_map["Account:Credit Note"] = self._page_map["Purchase:Credit Note (Return from Customer)"]
            self._page_map["Purchase:Credit Note"] = self._page_map["Purchase:Credit Note (Return from Customer)"]
        if "Sales:New Bill" in self._page_map:
            self._page_map["Sales:Counter Sale"] = self._page_map["Sales:New Bill"]
            self._page_map["Sales:Sales Bill"] = self._page_map["Sales:New Bill"]
        if "Purchase:New Purchase" in self._page_map:
            self._page_map["Purchase:Purchase History"] = self._page_map["Purchase:New Purchase"]
        if "Account:Customer Receipt Voucher" in self._page_map:
            self._page_map["Account:Customer Payment Voucher"] = self._page_map["Account:Customer Receipt Voucher"]
            self._page_map["Account:Customer Payment"] = self._page_map["Account:Customer Receipt Voucher"]
        if "Reports:Today's Edits & Deletes" in self._page_map:
            self._page_map["Master:Today's Edits & Deletes"] = self._page_map["Reports:Today's Edits & Deletes"]

        # The first route was the application's initial visible page before
        # lazy loading. Materialize just that route to preserve startup UX.
        if page_index:
            self._ensure_page(0)

    def _create_page(self, menu_name: str, item_name: str, sub_title: str | None):
        """Build one route on first use, preserving its original wiring."""
        if menu_name == "Master" and item_name == "Company Master":
            page = screens.CompanyMasterPage()
        elif menu_name == "Master" and item_name == "Unit Master":
            page = screens.UnitMasterPage()
        elif menu_name == "Master" and item_name == "Drug Master":
            page = screens.DrugMasterPage()
        elif menu_name == "Master" and item_name == "Supplier Master":
            page = screens.SupplierMasterPage()
        elif menu_name == "Master" and item_name == "Customer Master":
            page = screens.CustomerMasterPage()
        elif menu_name == "Master" and item_name == "Doctor Master":
            page = screens.DoctorMasterPage()
        elif menu_name == "Master" and item_name == "Item Master":
            page = screens.ItemMasterPage()
        elif menu_name == "Master" and item_name == "Category Master":
            page = screens.CategoryMasterPage()
        elif menu_name == "Master" and item_name == "Duplicate Master Merge":
            page = screens.MasterMergePage()
        elif menu_name == "Master" and item_name == "Backup & Restore":
            page = screens.BackupRestorePage()
        elif menu_name == "Master" and item_name == "Import Data":
            page = screens.ImportDataPage()
        elif menu_name == "Master" and item_name == "User Master":
            page = screens.UserManagementPage()
        elif menu_name == "Master" and item_name == "Account Group":
            page = screens.AccountGroupMasterPage()
        elif menu_name == "Master" and item_name == "Financial Year":
            page = screens.FinancialYearPage()
        elif menu_name == "Master" and item_name == "Shop & GST Settings":
            page = screens.ShopSettingsPage()
            page.settings_saved.connect(self._on_shop_settings_saved)
        elif menu_name == "Purchase" and item_name in ("New Purchase", "Purchase History"):
            page = screens.PurchaseInvoicePage()
        elif menu_name == "Purchase" and item_name in ("Stock Adjustment", "Adjusted Stock"):
            page = screens.AdjustedStockListPage()
        elif menu_name == "Purchase" and item_name in (
            "Debit Note (Return to Supplier)", "Debit Note"
        ):
            page = screens.DebitNotePage()
        elif menu_name == "Purchase" and item_name in (
            "Credit Note (Return from Customer)", "Credit Note"
        ):
            page = screens.CreditNotePage()
        elif menu_name == "Reports" and item_name == "Items (All) Stock":
            page = screens.ItemsAllStockPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Companywise Item Stock":
            page = screens.CompanywiseItemStockPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Expired Item List":
            page = screens.ExpiredItemListPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Item List":
            page = screens.ItemListPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Daily Billwise Sales":
            page = screens.DailyBillwiseSalesPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Daily Itemwise Sales":
            page = screens.DailyItemwiseSalesPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Companywise Sales":
            page = screens.CompanywiseSalesPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Itemwise Sales":
            page = screens.ItemwiseSalesPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Profit Calculation":
            page = screens.DailyProfitCalculationPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Daily Profit Calculation":
            page = screens.DailyProfitCalculationReportPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Daily Profit Itemwise":
            page = screens.DailyProfitItemwisePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name in ("Sales Report", "Daily Sales Report"):
            page = screens.SalesReportPage()
        elif menu_name == "Reports" and item_name == "Duplicate Sales Bill":
            page = screens.DuplicateSalesBillListPage()

        elif menu_name == "Reports" and item_name == "Purchase Report":
            page = screens.PurchaseReportPage()
        elif menu_name == "Reports" and item_name == "Companywise Itemwise Purchase":
            page = screens.CompanywiseItemwisePurchasePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Companywise Supplierwise Purchase":
            page = screens.CompanywiseSupplierwisePurchasePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Supplierwise Itemwise Purchase (Invoice)":
            page = screens.SupplierwiseItemwiseInvoicePurchasePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Supplierwise Itemwise Purchase (Challan)":
            page = screens.SupplierwiseItemwiseChallanPurchasePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Itemwise Purchase":
            page = screens.ItemwisePurchasePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Itemwise Batchwise Purchase":
            page = screens.ItemwiseBatchwisePurchasePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Expiry Report":
            page = screens.ExpiryReportPage()
        elif menu_name == "Reports" and item_name == "Medicine Recall Report":
            page = screens.RecallReportPage()
        elif menu_name == "Reports" and item_name == "Party Wise Report":
            page = screens.PartyWiseReportPage()
        elif menu_name == "Reports" and item_name == "GST Report":
            page = screens.GSTReportPage()
        elif menu_name == "Reports" and item_name == "Today's Edits & Deletes":
            page = screens.AuditLogReportPage()
        elif menu_name == "Reports" and item_name == "Supplier Ledger":
            page = screens.SupplierLedgerPage()
        elif menu_name == "Reports" and item_name == "Customer Ledger":
            page = screens.CustomerLedgerPage()
        elif menu_name == "Reports" and item_name == "Itemwise Ledger":
            page = screens.ItemwiseLedgerPage()
        elif menu_name == "Reports" and item_name == "Doctorwise Item Sale":
            page = screens.DoctorwiseItemSalePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Reports" and item_name == "Doctorwise Item Sale Details":
            page = screens.DoctorwiseItemSaleDetailsPage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Sales" and item_name == "New Bill":
            page = screens.CounterSalePage()
            # The Counter Sale toolbar's patient bill history button is
            # a second entry point: route it through the identical
            # menu action so both open the same page, view and
            # status text (one navigation path, no duplicate
            # handlers or routes).
            page.sales_history_requested.connect(
                lambda: self._on_menu_action("Sales", "Patient Bill History")
            )
            page.challan_requested.connect(
                lambda: self._on_menu_action("Reports", "Supplierwise Itemwise Purchase (Challan)")
            )
            page.debit_note_requested.connect(
                lambda: self._on_menu_action("Purchase", "Debit Note (Return to Supplier)")
            )
            page.credit_note_requested.connect(
                lambda: self._on_menu_action("Purchase", "Credit Note (Return from Customer)")
            )
        elif menu_name == "Sales" and item_name == "Day End":
            page = screens.DayEndPage()
        elif menu_name == "Sales" and item_name == "Patient Bill History":
            page = screens.SalesHistoryPage()
        elif menu_name == "Sales" and item_name in (
            "Patient History – Bill Number Wise",
            "Patient History - Bill Number Wise",
        ):
            page = screens.PatientHistoryBillWisePage()
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )
        elif menu_name == "Account" and item_name in (
            "Supplier Payment Voucher", "Supplier Payment"
        ):
            page = screens.SupplierPaymentPage()
        elif menu_name == "Account" and item_name in (
            "Customer Receipt Voucher", "Customer Receipt"
        ):
            page = screens.CustomerReceiptPage()
        elif menu_name == "Account" and item_name == "Cash Book":
            page = screens.CashBookPage()
        elif menu_name == "Account" and item_name == "Bank Book":
            page = screens.BankBookPage()
        elif menu_name == "Account" and item_name == "Ledger":
            page = screens.AccountLedgerPage()
        elif menu_name == "Account" and item_name == "Journal Entry":
            page = screens.JournalEntryPage()
        elif menu_name == "Account" and item_name == "Account Roles":
            page = screens.AccountRolesPage()
        elif menu_name == "Account" and item_name == "Trial Balance":
            page = screens.TrialBalancePage()
        elif menu_name == "Account" and item_name == "Profit & Loss":
            page = screens.ProfitLossPage()
        elif menu_name == "Account" and item_name == "Balance Sheet":
            page = screens.BalanceSheetPage()
        elif menu_name == "Schedule":
            st = "NRX" if (sub_title and "NRX" in sub_title) else "H1"
            is_sales = bool(sub_title and "Sales" in sub_title)
            if is_sales:
                if item_name == "Datewise Schedule":
                    page = screens.ScheduleSalesDatewisePage(schedule_type=st)
                elif item_name == "Itemwise Schedule":
                    page = screens.ScheduleSalesItemwisePage(schedule_type=st)
                elif item_name == "All Items Schedule":
                    page = screens.ScheduleSalesAllItemsPage(schedule_type=st)
                else:
                    page = PlaceholderPage(f"{menu_name}  >  {sub_title}  >  {item_name}")
            else:
                if item_name == "Datewise Schedule":
                    page = screens.SchedulePurchaseDatewisePage(schedule_type=st)
                elif item_name == "Itemwise Schedule":
                    page = screens.SchedulePurchaseItemwisePage(schedule_type=st)
                elif item_name == "All Items Schedule":
                    page = screens.SchedulePurchaseAllItemsPage(schedule_type=st)
                else:
                    page = PlaceholderPage(f"{menu_name}  >  {sub_title}  >  {item_name}")
            page.close_requested.connect(
                lambda: self._on_menu_action("Sales", "New Bill")
            )

        else:
            page = PlaceholderPage(f"{menu_name}  >  {item_name}")
        ui.polish_page(page)
        return page

    def _ensure_page(self, index: int) -> QWidget:
        """Construct and cache a route the first time it is selected."""
        existing = self._page_instances.get(index)
        if existing is not None:
            return existing
        factory = self._page_factories.get(index)
        if factory is None:
            raise KeyError(f"No page factory registered for route index {index}")

        page = factory()
        placeholder = self._stack.widget(index)
        was_current = self._stack.currentIndex() == index
        self._stack.removeWidget(placeholder)
        self._stack.insertWidget(index, page)
        placeholder.deleteLater()
        self._page_instances[index] = page

        if self._viewing_financial_year is not None:
            apply_view = getattr(page, "set_history_financial_year", None)
            if callable(apply_view):
                apply_view(self._viewing_financial_year)
        if was_current:
            self._stack.setCurrentWidget(page)
        return page

    def _is_route_current(self, route_key: str) -> bool:
        index = self._page_map.get(route_key)
        return index is not None and self._page_instances.get(index) is self._stack.currentWidget()

    def _on_menu_action(self, menu: str, action: str):
        from licensing.gate import current_gate
        gate = current_gate()
        if gate is not None and not gate.allowed:
            self.statusBar().showMessage(gate.message)
            return
        _LEGACY_REDIRECTS = {
            ("Purchase", "Purchase History"): ("Purchase", "New Purchase"),
            ("Sales", "Return Bill"): ("Purchase", "Credit Note (Return from Customer)"),
            ("Purchase", "Purchase Return"): ("Purchase", "Debit Note (Return to Supplier)"),
            ("Purchase", "Supplier Payment"): ("Account", "Supplier Payment Voucher"),
            ("Reports", "Stock Report"): ("Reports", "Items (All) Stock"),
            ("Account", "Debit Note (Return to Supplier)"): ("Purchase", "Debit Note (Return to Supplier)"),
            ("Account", "Credit Note (Return from Customer)"): ("Purchase", "Credit Note (Return from Customer)"),
            ("Account", "Debit Note"): ("Purchase", "Debit Note (Return to Supplier)"),
            ("Account", "Credit Note"): ("Purchase", "Credit Note (Return from Customer)"),
            ("Sales", "Counter Sale"): ("Sales", "New Bill"),
            ("Sales", "Sales Bill"): ("Sales", "New Bill"),
            ("Account", "Supplier Payment"): ("Account", "Supplier Payment Voucher"),
            ("Account", "Customer Payment"): ("Account", "Customer Receipt Voucher"),
            ("Account", "Customer Payment Voucher"): ("Account", "Customer Receipt Voucher"),
            ("Account", "Customer Receipt"): ("Account", "Customer Receipt Voucher"),
        }
        if (menu, action) in _LEGACY_REDIRECTS:
            menu, action = _LEGACY_REDIRECTS[(menu, action)]
        # Enforce permissions on ALL routes when logged in, and always enforce
        # admin-only MENU_PERMISSIONS even when no user is signed in.
        permission = auth.get_menu_permission(menu, action)
        if permission:
            enforce = auth.session.user is not None or action in auth.MENU_PERMISSIONS
            if enforce:
                try:
                    auth.session.require(permission)
                except auth.PermissionDenied as exc:
                    from PySide6.QtWidgets import QMessageBox
                    QMessageBox.warning(self, "Permission denied", str(exc))
                    return
        key = f"{menu}:{action}"
        target_index = None
        if key in self._page_map:
            target_index = self._page_map[key]
        elif f"Reports:{action}" in self._page_map:
            target_index = self._page_map[f"Reports:{action}"]
        elif f"Schedule:{action}" in self._page_map:
            target_index = self._page_map[f"Schedule:{action}"]

        if target_index is not None:
            widget = self._ensure_page(target_index)
            if hasattr(widget, "refresh_permissions"):
                widget.refresh_permissions()
            self._stack.setCurrentWidget(widget)
            win_title = getattr(widget, "window_title_text", None) or action
            self.setWindowTitle(_get_window_title(win_title))
            self._nav.status_label.setText(f"{menu} / {action}")
            if hasattr(widget, "focus_entry"):
                widget.focus_entry()

    def refresh_permissions(self):
        """Sync navigation visibility, page action buttons, and landing route for the active user."""
        if hasattr(self, "_nav"):
            self._nav.refresh_permissions()
        for page in getattr(self, "_page_instances", {}).values():
            refresher = getattr(page, "refresh_permissions", None)
            if callable(refresher):
                try:
                    refresher()
                except Exception:
                    pass
        if auth.session.user is None:
            return
        # Ensure the currently displayed widget is permitted for the signed-in user.
        curr = self._stack.currentWidget()
        curr_idx = self._stack.currentIndex()
        curr_route = self._page_routes.get(curr_idx)
        if curr is self._restricted_page or (
            curr_route is not None and not auth.session.can_access_menu(*curr_route)
        ):
            first_allowed = next(
                (
                    (idx, m, a)
                    for idx, (m, a) in sorted(self._page_routes.items())
                    if auth.session.can_access_menu(m, a)
                ),
                None,
            )
            if first_allowed is not None:
                idx, m, a = first_allowed
                widget = self._ensure_page(idx)
                if hasattr(widget, "refresh_permissions"):
                    widget.refresh_permissions()
                self._stack.setCurrentWidget(widget)
                self._nav.status_label.setText(f"{m} / {a}")
            else:
                self._stack.setCurrentWidget(self._restricted_page)
                self._nav.status_label.setText("No sections permitted")
        if hasattr(self, "_dl_banner"):
            self._dl_banner.set_can_open_settings(
                auth.session.can_access_menu("Master", "Shop & GST Settings")
            )

    # ── financial-year viewing ──────────────────────────────────
    def _on_financial_year_view(self, year: dict):
        """Show every report for a chosen financial year.

        This is a VIEW filter only.  The active financial year is never
        changed and nothing is written; each page that defines
        ``set_history_financial_year`` scopes its own date filter to the
        chosen year (period reports use 1 April–31 March, position
        reports use the 31 March closing date).
        """
        self._viewing_financial_year = dict(year) if year else None
        for page in self._page_instances.values():
            apply_view = getattr(page, "set_history_financial_year", None)
            if callable(apply_view):
                apply_view(self._viewing_financial_year)
        self._nav.set_viewing_financial_year(year)

    def _on_active_financial_year_changed(self, fy: dict):
        """Propagate an active-FY change to the navbar, open pages, and listeners."""
        self._viewing_financial_year = None
        if hasattr(self, "_nav"):
            self._nav.refresh_active_financial_year(fy)
        for page in self._page_instances.values():
            refresh_active = getattr(page, "refresh_active_financial_year", None)
            if callable(refresh_active):
                refresh_active(fy)
                continue
            apply_view = getattr(page, "set_history_financial_year", None)
            if callable(apply_view):
                apply_view(None)
        self.active_financial_year_changed.emit(dict(fy) if fy else {})

    # ── shop settings / welcome ──────────────────────────────────
    def _bind_dl_profile_listener(self) -> None:
        import weakref
        from database.settings_dao import SettingsDAO

        self_ref = weakref.ref(self)

        def _on_profile_changed() -> None:
            win = self_ref()
            if win is None:
                return
            if QThread.currentThread() == win.thread():
                win.refresh_drug_licence_banner()
            else:
                QTimer.singleShot(0, win.refresh_drug_licence_banner)

        self._dl_profile_cb = _on_profile_changed
        SettingsDAO.register_shop_profile_listener(_on_profile_changed)

        def _cleanup(*_args) -> None:
            SettingsDAO.unregister_shop_profile_listener(_on_profile_changed)

        self.destroyed.connect(_cleanup)

    def refresh_drug_licence_banner(self, *, force_show: bool = False) -> None:
        """Re-evaluate DL expiry alerts and update the non-blocking MainWindow banner."""
        if not hasattr(self, "_dl_banner"):
            return
        from database.settings_dao import SettingsDAO

        try:
            prof = SettingsDAO.get_shop_profile()
            alerts = SettingsDAO.get_drug_licence_alerts(profile=prof)
        except Exception:
            prof = {}
            alerts = []

        sig = (
            str(prof.get("dl_20_expiry") or ""),
            str(prof.get("dl_21_expiry") or ""),
            str(prof.get("dl_20c_expiry") or ""),
        )
        if force_show or (self._last_dl_signature is not None and sig != self._last_dl_signature):
            self._dl_banner_dismissed = False
        self._last_dl_signature = sig

        can_open_settings = (
            auth.session.can_access_menu("Master", "Shop & GST Settings")
            if auth.session.user is not None
            else True
        )
        self._dl_banner.set_can_open_settings(can_open_settings)

        if alerts and not self._dl_banner_dismissed:
            self._dl_banner.set_alerts(alerts)
            self._dl_banner.show()
        else:
            self._dl_banner.set_alerts(alerts)
            self._dl_banner.hide()

    def _on_dismiss_dl_banner(self) -> None:
        self._dl_banner_dismissed = True
        if hasattr(self, "_dl_banner"):
            self._dl_banner.hide()

    def refresh_system_date_drift_banner(
        self,
        *,
        force_show: bool = False,
        today=None,
    ) -> dict:
        """Check PC date vs latest bill date and show a non-blocking banner if > 1 day."""
        if not hasattr(self, "_date_drift_banner"):
            return {"has_drift": False}
        from database.date_lock import check_system_date_drift

        try:
            drift = check_system_date_drift(today=today)
        except Exception:
            drift = {"has_drift": False}

        if force_show:
            self._date_drift_dismissed = False

        if drift.get("has_drift") and not self._date_drift_dismissed:
            self._date_drift_banner.set_drift(drift)
            self._date_drift_banner.show()
        else:
            self._date_drift_banner.set_drift(drift)
            self._date_drift_banner.hide()
        return drift

    def _on_dismiss_date_drift_banner(self) -> None:
        self._date_drift_dismissed = True
        if hasattr(self, "_date_drift_banner"):
            self._date_drift_banner.hide()

    def _open_shop_settings_from_dl_banner(self) -> None:
        self._on_menu_action("Master", "Shop & GST Settings")

    def _on_shop_settings_saved(self, _profile: dict | None = None):
        for page in getattr(self, "_page_instances", {}).values():
            refresher = getattr(page, "_refresh_license_badge", None)
            if callable(refresher):
                try:
                    refresher()
                except Exception:
                    pass
        self.refresh_drug_licence_banner(force_show=True)

    def prompt_initial_shop_settings_if_needed(self) -> bool:
        """Open Shop Settings welcome dialog once on a fresh empty database."""
        from database.settings_dao import SettingsDAO

        if not SettingsDAO.needs_initial_shop_setup():
            return False
        from screens.shop_settings import ShopSettingsDialog

        dlg = ShopSettingsDialog(self, welcome_mode=True)
        dlg.exec()
        if dlg.was_saved:
            self._on_shop_settings_saved()
        return bool(dlg.was_saved)

    # ── logout ───────────────────────────────────────────────────────
    def _on_logout(self):
        from PySide6.QtWidgets import QMessageBox
        answer = QMessageBox.question(
            self, "Logout", "Sign out of the application?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        auth.session.logout()
        from screens.login import run_login
        if not run_login(self):
            self.close()
            return
        self._nav.refresh_user()
        self._dl_banner_dismissed = False
        self._date_drift_dismissed = False
        self.refresh_permissions()
        self.refresh_drug_licence_banner()
        self.refresh_system_date_drift_banner()
        self.setWindowTitle(_get_window_title())
        self.prompt_initial_shop_settings_if_needed()

    # ── theme ────────────────────────────────────────────────────────
    def _apply_theme(self):
        # Centralized palette + application stylesheet so dialogs, message
        # boxes, menus, tooltips, combo dropdowns, completer popups and
        # calendar popups follow the Day/Night mode immediately.
        theme.apply_to_app()
        p = theme.theme_manager.palette()
        self.setStyleSheet(
            f"QMainWindow, QStackedWidget, QWidget#CentralWorkspace"
            f" {{ background-color: {p['bg']}; }}"
        )
        if hasattr(self, "_dl_banner"):
            self._dl_banner.refresh_theme()
        if hasattr(self, "_date_drift_banner"):
            self._date_drift_banner.refresh_theme()

    def _on_theme_changed(self, mode: str):
        # In-place refresh: every existing page keeps its state (bill
        # drafts, form inputs, selection, scroll position) and only its
        # colours are recomputed from the live centralized palette.  The
        # previous destroy-and-rebuild approach wiped in-progress drafts
        # on every Day/Night switch.
        self._apply_theme()
        # Only refresh actually materialized pages (skip empty lazy placeholders)
        pages = list(self._page_instances.values()) if getattr(self, "_page_instances", None) else [
            self._stack.widget(i) for i in range(self._stack.count())
        ]
        for page in pages:
            if page is None:
                continue
            self._refresh_widget_tree(page)
        self._refresh_open_dialogs()
        try:
            theme.repolish_all()
        except Exception:
            pass

    def _refresh_widget_tree(self, root):
        """Re-apply the live theme to an existing widget tree, in place.

        The page's own ``refresh_theme()`` has full role knowledge but is
        written per screen and, on Counter Sale, never reached the plain
        container chrome (the page title strip, the history filter bar and
        the right-side Bill panel).  The shared passes are therefore run as
        well: ``refresh_tree`` only touches components-tagged widgets and
        ``refresh_containers`` only rewrites baked background/border roles,
        so neither can disturb a screen's own styling.  State (drafts,
        selection, scroll) is preserved — nothing is rebuilt.
        """
        refreshed = False
        refresh = getattr(root, "refresh_theme", None)
        if callable(refresh):
            try:
                refresh()
                refreshed = True
            except Exception:
                refreshed = False
        # The shared passes always run.  They are disjoint by construction:
        # ``refresh_tree`` only touches components-tagged widgets and
        # ``refresh_containers`` skips exactly those (and any widget whose
        # style the screen owner already refreshed), so one can never undo
        # the other.
        try:
            ui.refresh_tree(root)
        except Exception:
            pass
        try:
            ui.refresh_containers(root)
        except Exception:
            pass
        if not refreshed:
            # Fallback for pages without an explicit refresh_theme():
            # components widgets, generic baked screen patterns (group
            # boxes, tables, inputs, buttons, labels, popups), then
            # repaint.
            try:
                ui.refresh_generic_screen(root)
            except Exception:
                pass
            try:
                ui.refresh_popups(root)
            except Exception:
                pass
        try:
            style = root.style()
            if style is not None:
                style.unpolish(root)
                style.polish(root)
            root.update()
        except Exception:
            pass

    def _refresh_open_dialogs(self):
        """Refresh visible dialogs owned by this window (in place).

        An open Sales Bill review popup (or any other modal) is not part of
        the page stack, so without this it kept its baked colours until it
        was closed and reopened.
        """
        try:
            from PySide6.QtWidgets import QApplication, QDialog
        except Exception:
            return
        try:
            widgets = list(QApplication.topLevelWidgets())
        except Exception:
            return
        for widget in widgets:
            try:
                if widget is self or not isinstance(widget, QDialog):
                    continue
                if not widget.isVisible() or not self.isAncestorOf(widget):
                    continue
            except Exception:
                continue
            self._refresh_widget_tree(widget)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.ActivationChange, QEvent.Type.WindowStateChange):
            if self.isActiveWindow():
                ensure_caps_lock_on()
