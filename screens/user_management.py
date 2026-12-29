from __future__ import annotations

import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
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

from database import auth
from ui import components as ui
from ui.input_rules import set_uppercase
from ui.theme import palette
from licensing.mobile_sync import MobileSyncClient, format_sync_timestamp
from licensing.qt import (
    MobileDeviceActionThread,
    MobilePollThread,
    MobileSyncThread,
    get_active_controller,
    get_license_info,
)

_ID_ROLE = 32
_ACTIVE_ROLE = 33

ACTIVATE_TEXT = "Activate Selected"
DEACTIVATE_TEXT = "Deactivate Selected"

_COLUMNS = ["Username", "Role", "Active", "Created", "Last Login"]
_ROLE_COLUMN = 1
_ACTIVE_COLUMN = 2


class _PermissionCheckGrid(QGroupBox):
    """Reusable grid of the 8 granular staff permission ticks."""

    def __init__(self, initial: dict[str, bool] | None = None, parent=None):
        super().__init__("Permissions", parent)
        self.checkboxes: dict[str, QCheckBox] = {}
        grid = QGridLayout(self)
        grid.setContentsMargins(10, 10, 10, 10)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        defaults = initial if initial is not None else {
            key: False for key in auth.STAFF_PERMISSION_KEYS
        }
        for idx, (key, label, _perms) in enumerate(auth.STAFF_PERMISSION_TICKS):
            cb = QCheckBox(label)
            cb.setChecked(bool(defaults.get(key, False)))
            self.checkboxes[key] = cb
            grid.addWidget(cb, idx // 2, idx % 2)

    def selected_permissions(self) -> dict[str, bool]:
        return {key: cb.isChecked() for key, cb in self.checkboxes.items()}

    def set_admin_mode(self, is_admin: bool) -> None:
        for cb in self.checkboxes.values():
            if is_admin:
                cb.setChecked(True)
                cb.setEnabled(False)
            else:
                cb.setEnabled(True)


class _CreateUserDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Create User")
        self.setMinimumWidth(380)
        form = QFormLayout(self)
        self.username = QLineEdit()
        self.password = QLineEdit(); self.password.setEchoMode(QLineEdit.Password)
        self.confirm = QLineEdit(); self.confirm.setEchoMode(QLineEdit.Password)
        # An account name is an authentication identifier, stored and audited
        # exactly as typed — not business data (see ui/input_rules.py).
        set_uppercase(self.username, False)
        self.role = QComboBox(); self.role.addItems(list(auth.USER_ROLES))
        self.role.setCurrentText(auth.ROLE_PHARMACIST_STAFF)
        self.permission_grid = _PermissionCheckGrid(parent=self)
        self.role.currentTextChanged.connect(self._on_role_changed)
        form.addRow("Username", self.username)
        form.addRow("Password", self.password)
        form.addRow("Confirm", self.confirm)
        form.addRow("Role", self.role)
        form.addRow(self.permission_grid)
        self._on_role_changed(self.role.currentText())
        buttons = QHBoxLayout()
        create = ui.ActionButton("Create", "primary")
        create.clicked.connect(self.accept)
        cancel = ui.ActionButton("Cancel", "secondary")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(create); buttons.addWidget(cancel); form.addRow(buttons)

    def _on_role_changed(self, role_text: str):
        self.permission_grid.set_admin_mode(role_text == auth.ROLE_ADMIN)

    def selected_permissions(self) -> dict[str, bool] | None:
        if self.role.currentText() == auth.ROLE_ADMIN:
            return None
        return self.permission_grid.selected_permissions()


class _EditPermissionsDialog(QDialog):
    """ADMIN-only dialog to edit a staff user's granular permission ticks."""

    def __init__(self, user_id: int, username: str, role: str, parent=None):
        super().__init__(parent)
        self.user_id = user_id
        self.setWindowTitle(f"Permissions - {username}")
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)
        user = {"id": user_id, "username": username, "role": role, "is_active": 1}
        initial = auth.get_effective_permission_ticks(user)
        self.permission_grid = _PermissionCheckGrid(initial=initial, parent=self)
        self.permission_grid.set_admin_mode(role == auth.ROLE_ADMIN)
        layout.addWidget(self.permission_grid)
        note = QLabel(
            "ADMIN accounts always retain full access."
            if role == auth.ROLE_ADMIN
            else "Only ticked sections will be visible and allowed for this user."
        )
        note.setWordWrap(True)
        note.setStyleSheet(ui.label_style(dim=True, size=ui.TYPE_HINT))
        layout.addWidget(note)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        save_btn = ui.ActionButton("Save Permissions", "primary")
        save_btn.setEnabled(role != auth.ROLE_ADMIN)
        save_btn.clicked.connect(self.accept)
        cancel_btn = ui.ActionButton("Cancel", "secondary")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(save_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def selected_permissions(self) -> dict[str, bool]:
        return self.permission_grid.selected_permissions()


class ChangePasswordDialog(QDialog):
    """Dialog to change a user's password with credential verification."""

    def __init__(self, user_id: int, username: str, parent=None):
        super().__init__(parent)
        self.user_id = user_id
        self.username_text = username
        self.setWindowTitle("Change Password")
        self.setMinimumWidth(380)

        current_actor = auth.session.user or {}
        self.is_self = current_actor.get("id") == self.user_id

        form = QFormLayout(self)
        form.setContentsMargins(14, 14, 14, 14)
        form.setSpacing(10)

        self.username_field = QLineEdit(self.username_text)
        self.username_field.setReadOnly(True)
        set_uppercase(self.username_field, False)
        form.addRow("Username", self.username_field)

        self.current_password = QLineEdit()
        self.current_password.setEchoMode(QLineEdit.Password)
        set_uppercase(self.current_password, False)
        current_label = "Current Password" if self.is_self else "Admin Password"
        self.current_password.setPlaceholderText(
            "Enter your current password" if self.is_self else "Enter your administrator password"
        )
        form.addRow(current_label, self.current_password)

        self.new_password = QLineEdit()
        self.new_password.setEchoMode(QLineEdit.Password)
        self.new_password.setPlaceholderText("Minimum 8 characters")
        set_uppercase(self.new_password, False)
        form.addRow("New Password", self.new_password)

        self.confirm_password = QLineEdit()
        self.confirm_password.setEchoMode(QLineEdit.Password)
        self.confirm_password.setPlaceholderText("Re-type new password")
        set_uppercase(self.confirm_password, False)
        form.addRow("Confirm Password", self.confirm_password)

        self.show_passwords_cb = QCheckBox("Show Passwords")
        self.show_passwords_cb.toggled.connect(self._toggle_show_passwords)
        form.addRow("", self.show_passwords_cb)

        buttons = QHBoxLayout()
        self.save_btn = ui.ActionButton("Save Password", "primary")
        self.save_btn.clicked.connect(self._on_save)
        self.cancel_btn = ui.ActionButton("Cancel", "secondary")
        self.cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.cancel_btn)
        form.addRow(buttons)

    def _toggle_show_passwords(self, checked: bool):
        mode = QLineEdit.Normal if checked else QLineEdit.Password
        self.current_password.setEchoMode(mode)
        self.new_password.setEchoMode(mode)
        self.confirm_password.setEchoMode(mode)

    def _on_save(self):
        curr_pwd = self.current_password.text()
        new_pwd = self.new_password.text()
        confirm_pwd = self.confirm_password.text()

        if not curr_pwd:
            err_msg = "Please enter your current password." if self.is_self else "Please enter your administrator password."
            QMessageBox.warning(self, "Change Password", err_msg)
            return

        if not new_pwd:
            QMessageBox.warning(self, "Change Password", "Please enter a new password.")
            return

        if new_pwd != confirm_pwd:
            QMessageBox.warning(self, "Change Password", "New password and confirmation do not match.")
            return

        if len(new_pwd) < 8:
            QMessageBox.warning(self, "Change Password", "Password must contain at least 8 characters.")
            return

        if not new_pwd.strip():
            QMessageBox.warning(self, "Change Password", "Password cannot consist solely of whitespace.")
            return

        if self.is_self and new_pwd == curr_pwd:
            QMessageBox.warning(self, "Change Password", "New password must be different from current password.")
            return

        try:
            auth.change_password(
                actor=auth.session.user,
                user_id=self.user_id,
                current_password=curr_pwd,
                new_password=new_pwd,
            )
            QMessageBox.information(self, "Change Password", "Password changed successfully.")
            self.accept()
        except (auth.AuthenticationError, auth.PermissionDenied) as exc:
            QMessageBox.warning(self, "Change Password", str(exc))


class _ActivateLicenseDialog(QDialog):
    """Modal dialog allowing Administrator to enter or renew a License ID."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Activate or Renew License")
        self.setMinimumWidth(480)
        p = palette()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        heading = QLabel("Enter License ID / Activation Key")
        heading.setStyleSheet(f"font-size: 14px; font-weight: bold; color: {p['text']};")
        layout.addWidget(heading)

        desc = QLabel(
            "Paste the License ID issued from Super Admin to renew your subscription\n"
            "or expand device capacity for this pharmacy installation."
        )
        desc.setStyleSheet(f"font-size: 12px; color: {p['text_dim']};")
        layout.addWidget(desc)

        self.key_field = QLineEdit()
        self.key_field.setPlaceholderText("e.g. 2994c8a1-d281-4ffc-a9df-f63523c86726")
        self.key_field.setStyleSheet(
            f"padding: 8px; font-family: Consolas, monospace; font-size: 13px; "
            f"border: 1px solid {p['border']}; border-radius: 4px; background: {p['bg']};"
        )
        set_uppercase(self.key_field, False)
        layout.addWidget(self.key_field)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel = ui.ActionButton("Cancel", "secondary")
        cancel.clicked.connect(self.reject)
        btn_row.addWidget(cancel)

        activate = ui.ActionButton("Activate & Verify", "primary")
        activate.clicked.connect(self.accept)
        btn_row.addWidget(activate)
        layout.addLayout(btn_row)


class LicenseValidityPanel(QWidget):
    """ADMIN dashboard panel displaying software license validity, remaining days, and renewal tools."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("LicenseValidityPanel")
        self._fallback_mobile_sync = None
        self._local_threads = []
        self._initial_mobile_fetch_done = False
        self._init_ui()
        self.refresh_details()

        ctrl = get_active_controller()
        if ctrl is not None:
            if hasattr(ctrl, "validation_updated"):
                try:
                    ctrl.validation_updated.connect(self._on_validation_updated)
                except Exception:
                    pass
            if hasattr(ctrl, "mobile_sync_updated"):
                try:
                    ctrl.mobile_sync_updated.connect(self._on_mobile_sync_updated)
                except Exception:
                    pass
            if hasattr(ctrl, "mobile_devices_updated"):
                try:
                    ctrl.mobile_devices_updated.connect(self._on_mobile_devices_updated)
                except Exception:
                    pass
            if hasattr(ctrl, "mobile_action_completed"):
                try:
                    ctrl.mobile_action_completed.connect(self._on_mobile_action_completed)
                except Exception:
                    pass

    def _on_validation_updated(self, _dec):
        self.refresh_details()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._initial_mobile_fetch_done:
            self._initial_mobile_fetch_done = True
            ctrl = get_active_controller()
            if (
                ctrl is not None
                and getattr(ctrl, "window", None) is not None
                and hasattr(ctrl, "_can_run_mobile_network")
                and ctrl._can_run_mobile_network()
            ):
                ctrl.poll_pending_mobiles()

    def _init_ui(self):
        p = palette()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)

        # Header Strip with Title and Status Pill
        header = ui.PageHeader("Software License & Subscription Validity")
        self._badge = QLabel("Checking validity...")
        self._badge.setStyleSheet(
            "padding: 3px 10px; border-radius: 10px; font-size: 11px; font-weight: bold;"
        )
        header.add_action(self._badge)
        layout.addWidget(header)

        # Card container
        self._container = QFrame()
        self._container.setObjectName("LicenseContainer")
        self._container.setStyleSheet(
            f"#LicenseContainer {{"
            f"  background-color: {p['surface_alt']};"
            f"  border: 1px solid {p['border']};"
            f"  border-radius: 4px;"
            f"}}"
        )
        cont_layout = QVBoxLayout(self._container)
        cont_layout.setContentsMargins(14, 12, 14, 12)
        cont_layout.setSpacing(10)

        # Hero Banner Card
        self._card = QFrame()
        self._card.setObjectName("LicenseHeroCard")
        card_layout = QHBoxLayout(self._card)
        card_layout.setContentsMargins(16, 12, 16, 12)
        card_layout.setSpacing(16)

        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(3)

        self._days_label = QLabel("0 Days Remaining")
        self._days_label.setStyleSheet("font-size: 22px; font-weight: 800;")
        left_col.addWidget(self._days_label)

        self._expires_label = QLabel("Valid until: ...")
        self._expires_label.setStyleSheet(f"font-size: 12px; color: {p['text_dim']};")
        left_col.addWidget(self._expires_label)
        card_layout.addLayout(left_col, 2)

        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(4)
        right_col.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._status_text = QLabel("Status: AUTHORIZED")
        self._status_text.setStyleSheet("font-size: 12px; font-weight: 600;")
        right_col.addWidget(self._status_text)

        self._conn_text = QLabel("Network: Online")
        self._conn_text.setStyleSheet(f"font-size: 11px; color: {p['text_dim']};")
        right_col.addWidget(self._conn_text)
        card_layout.addLayout(right_col, 1)

        cont_layout.addWidget(self._card)

        # Details Grid
        grid = QGridLayout()
        grid.setContentsMargins(4, 2, 4, 2)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)

        # Row 0: License ID
        lbl_lic = QLabel("License ID:")
        lbl_lic.setStyleSheet(f"font-weight: 600; font-size: 12px; color: {p['text']};")
        grid.addWidget(lbl_lic, 0, 0)

        lic_box = QHBoxLayout()
        lic_box.setSpacing(6)
        self._license_id = QLabel("—")
        self._license_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._license_id.setStyleSheet("font-family: Consolas, monospace; font-size: 12px;")
        lic_box.addWidget(self._license_id)

        self._copy_lic_btn = QPushButton("📋 Copy")
        self._copy_lic_btn.setFixedSize(60, 24)
        self._copy_lic_btn.setStyleSheet("font-size: 11px; padding: 2px;")
        self._copy_lic_btn.clicked.connect(self._copy_license_id)
        lic_box.addWidget(self._copy_lic_btn)
        lic_box.addStretch()
        grid.addLayout(lic_box, 0, 1)

        # Row 0: Device ID
        lbl_dev = QLabel("Registered Device ID:")
        lbl_dev.setStyleSheet(f"font-weight: 600; font-size: 12px; color: {p['text']};")
        grid.addWidget(lbl_dev, 0, 2)

        dev_box = QHBoxLayout()
        dev_box.setSpacing(6)
        self._device_id = QLabel("—")
        self._device_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._device_id.setStyleSheet("font-family: Consolas, monospace; font-size: 12px;")
        dev_box.addWidget(self._device_id)

        self._copy_dev_btn = QPushButton("📋 Copy")
        self._copy_dev_btn.setFixedSize(60, 24)
        self._copy_dev_btn.setStyleSheet("font-size: 11px; padding: 2px;")
        self._copy_dev_btn.clicked.connect(self._copy_device_id)
        dev_box.addWidget(self._copy_dev_btn)
        dev_box.addStretch()
        grid.addLayout(dev_box, 0, 3)

        # Row 1: Customer Account
        lbl_cust = QLabel("Customer Account:")
        lbl_cust.setStyleSheet(f"font-weight: 600; font-size: 12px; color: {p['text']};")
        grid.addWidget(lbl_cust, 1, 0)
        self._cust_id = QLabel("—")
        self._cust_id.setStyleSheet("font-size: 12px;")
        grid.addWidget(self._cust_id, 1, 1)

        # Row 1: Offline Grace
        lbl_off = QLabel("Offline Grace Lease:")
        lbl_off.setStyleSheet(f"font-weight: 600; font-size: 12px; color: {p['text']};")
        grid.addWidget(lbl_off, 1, 2)
        self._offline_lease = QLabel("48 Hours Allowance")
        self._offline_lease.setStyleSheet("font-size: 12px;")
        grid.addWidget(self._offline_lease, 1, 3)

        cont_layout.addLayout(grid)

        # Action Buttons Row
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 0)
        btn_row.setSpacing(10)

        self._refresh_btn = ui.ActionButton("Check / Verify Validity", "secondary")
        self._refresh_btn.clicked.connect(self._on_check_validity)
        btn_row.addWidget(self._refresh_btn)

        self._activate_btn = ui.ActionButton("Activate / Renew License", "primary")
        self._activate_btn.clicked.connect(self._on_activate_dialog)
        btn_row.addWidget(self._activate_btn)

        self._sync_status = QLabel("")
        self._sync_status.setStyleSheet(f"font-size: 11px; color: {p['text_dim']};")
        btn_row.addWidget(self._sync_status)

        btn_row.addStretch()
        cont_layout.addLayout(btn_row)

        layout.addWidget(self._container)

        # Mobile App Sync Card (opt-in read-only owner companion sync & approvals)
        self._mobile_card = QFrame()
        self._mobile_card.setObjectName("MobileSyncCard")
        self._mobile_card.setStyleSheet(
            f"#MobileSyncCard {{"
            f"  background-color: {p['surface_alt']};"
            f"  border: 1px solid {p['border']};"
            f"  border-radius: 4px;"
            f"}}"
        )
        mob_layout = QVBoxLayout(self._mobile_card)
        mob_layout.setContentsMargins(14, 10, 14, 10)
        mob_layout.setSpacing(8)

        mob_top = QHBoxLayout()
        mob_top.setSpacing(10)
        mob_title = QLabel("Mobile App Sync")
        mob_title.setStyleSheet(f"font-size: 13px; font-weight: bold; color: {p['text']};")
        mob_top.addWidget(mob_title)

        self._mobile_sync_toggle = QCheckBox(
            "Mobile app sync (send read-only shop summary to owner mobile app)"
        )
        self._mobile_sync_toggle.setStyleSheet(f"font-size: 12px; color: {p['text']};")
        self._mobile_sync_toggle.toggled.connect(self._on_mobile_sync_toggled)
        mob_top.addWidget(self._mobile_sync_toggle, 1)

        self._mobile_sync_now_btn = ui.ActionButton("Sync now", "primary")
        self._mobile_sync_now_btn.setEnabled(False)
        self._mobile_sync_now_btn.setToolTip(
            "Enable Mobile app sync first to upload a read-only summary."
        )
        self._mobile_sync_now_btn.clicked.connect(self._on_mobile_sync_now)
        mob_top.addWidget(self._mobile_sync_now_btn)

        self._mobile_refresh_btn = ui.ActionButton("Refresh", "secondary")
        self._mobile_refresh_btn.clicked.connect(self._on_mobile_refresh_devices)
        mob_top.addWidget(self._mobile_refresh_btn)
        mob_layout.addLayout(mob_top)

        mob_status_row = QHBoxLayout()
        mob_status_row.setSpacing(12)
        self._mobile_sync_status_label = QLabel("Last synced: Never")
        self._mobile_sync_status_label.setStyleSheet(f"font-size: 11px; color: {p['text_dim']};")
        mob_status_row.addWidget(self._mobile_sync_status_label, 1)

        self._mobile_limit_label = QLabel("")
        self._mobile_limit_label.setStyleSheet(f"font-size: 11px; color: {p['text_dim']};")
        mob_status_row.addWidget(self._mobile_limit_label)
        mob_layout.addLayout(mob_status_row)

        self._mobile_poll_status_label = QLabel("")
        self._mobile_poll_status_label.setWordWrap(True)
        self._mobile_poll_status_label.setStyleSheet(f"font-size: 11px; color: {p['text_dim']};")
        self._mobile_poll_status_label.setVisible(False)
        mob_layout.addWidget(self._mobile_poll_status_label)

        self._mobile_devices_table = QTableWidget(0, 5)
        self._mobile_devices_table.setHorizontalHeaderLabels(
            ["Device", "Model / Platform", "Status", "Last Seen", "Actions"]
        )
        ui.style_data_table(
            self._mobile_devices_table,
            stretch_columns=(0, 1),
            resize_to_contents=(2, 3),
        )
        self._mobile_devices_table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.Fixed
        )
        self._mobile_devices_table.setColumnWidth(4, 155)
        self._mobile_devices_table.verticalHeader().setDefaultSectionSize(34)
        self._mobile_devices_table.setMinimumHeight(96)
        self._mobile_devices_table.setMaximumHeight(140)
        mob_layout.addWidget(self._mobile_devices_table)

        self._mobile_empty_label = QLabel(
            "No connected or pending mobile devices. Click Refresh to check for requests."
        )
        self._mobile_empty_label.setStyleSheet(f"font-size: 11px; color: {p['text_dim']};")
        mob_layout.addWidget(self._mobile_empty_label)

        layout.addWidget(self._mobile_card)

    def _copy_license_id(self):
        text = self._license_id.text().strip()
        if text and text != "—":
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
            self._copy_lic_btn.setText("✓ Copied")
            QTimer.singleShot(2000, lambda: self._copy_lic_btn.setText("📋 Copy"))

    def _copy_device_id(self):
        text = self._device_id.text().strip()
        if text and text != "—":
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
            self._copy_dev_btn.setText("✓ Copied")
            QTimer.singleShot(2000, lambda: self._copy_dev_btn.setText("📋 Copy"))

    def _on_check_validity(self):
        self._refresh_btn.setEnabled(False)
        self._sync_status.setText("Checking validity with licensing server…")
        ctrl = get_active_controller()
        if ctrl is not None:
            ctrl.validate()
            QTimer.singleShot(1500, self._finish_manual_check)
        else:
            try:
                from licensing.client import desktop_client
                c = desktop_client()
                c.validate()
            except Exception:
                pass
            self.refresh_details()
            self._refresh_btn.setEnabled(True)

    def _finish_manual_check(self):
        self.refresh_details()
        self._refresh_btn.setEnabled(True)

    def _on_activate_dialog(self):
        dialog = _ActivateLicenseDialog(self)
        if dialog.exec() == QDialog.Accepted:
            key = dialog.key_field.text().strip()
            if key:
                self._sync_status.setText("Activating license…")
                ctrl = get_active_controller()
                if ctrl is not None:
                    ctrl.validate(activation_key=key)
                else:
                    try:
                        from licensing.client import desktop_client
                        c = desktop_client()
                        c.validate(activation_key=key)
                    except Exception:
                        pass
                QTimer.singleShot(1000, self.refresh_details)

    def refresh_details(self):
        info = get_license_info()
        p = palette()

        days = info.get("days_remaining", 0)
        status = info.get("status", "UNKNOWN")
        level = info.get("alert_level", "danger")

        self._days_label.setText(info.get("days_label", f"{days} Days Remaining"))
        self._expires_label.setText(f"Valid until: {info.get('expires_at_formatted', 'Unknown')}")

        if level == "success":
            card_bg = "#f0fdf4" if p["bg"] == "#ffffff" else "#0f291e"
            card_border = "#86efac" if p["bg"] == "#ffffff" else "#1b4d3e"
            accent_color = "#15803d" if p["bg"] == "#ffffff" else "#4ade80"
            badge_text = f"🟢 ACTIVE · {days} DAYS"
        elif level == "warning":
            card_bg = "#fffbeb" if p["bg"] == "#ffffff" else "#2a2216"
            card_border = "#fde68a" if p["bg"] == "#ffffff" else "#4a3b20"
            accent_color = "#b45309" if p["bg"] == "#ffffff" else "#fbbf24"
            badge_text = f"⚠️ EXPIRING SOON · {days} DAYS"
        else:
            card_bg = "#fef2f2" if p["bg"] == "#ffffff" else "#2e1212"
            card_border = "#fca5a5" if p["bg"] == "#ffffff" else "#5c2424"
            accent_color = "#b91c1c" if p["bg"] == "#ffffff" else "#f87171"
            badge_text = "❌ EXPIRED / INACTIVE"

        self._card.setStyleSheet(
            f"#LicenseHeroCard {{"
            f"  background-color: {card_bg};"
            f"  border: 1px solid {card_border};"
            f"  border-radius: 4px;"
            f"}}"
        )
        self._days_label.setStyleSheet(f"font-size: 22px; font-weight: 800; color: {accent_color};")
        self._badge.setText(badge_text)
        self._badge.setStyleSheet(
            f"background-color: {card_bg}; color: {accent_color}; border: 1px solid {card_border}; "
            f"padding: 3px 10px; border-radius: 10px; font-size: 11px; font-weight: bold;"
        )

        self._status_text.setText(f"Status: {status}")
        conn = info.get("connectivity", "NOT_CHECKED").replace("_", " ").title()
        self._conn_text.setText(f"Network: {conn}")

        self._license_id.setText(str(info.get("license_id") or "—"))
        self._device_id.setText(str(info.get("device_id") or "—"))
        self._cust_id.setText(str(info.get("customer_id") or "—"))
        self._offline_lease.setText(info.get("offline_until_formatted") or "48 Hours Allowance")

        import datetime
        now_str = datetime.datetime.now().strftime("%d-%b-%Y %I:%M %p")
        self._sync_status.setText(f"Last updated: {now_str}")
        self._refresh_mobile_sync_ui()

    def _get_mobile_sync(self, *, create_client: bool = False) -> MobileSyncClient | None:
        ctrl = get_active_controller()
        if ctrl is not None and hasattr(ctrl, "mobile_sync"):
            return ctrl.mobile_sync
        if self._fallback_mobile_sync is not None:
            return self._fallback_mobile_sync
        if not create_client:
            return None
        try:
            from licensing.client import desktop_client
            self._fallback_mobile_sync = MobileSyncClient(desktop_client())
            return self._fallback_mobile_sync
        except Exception:
            return None

    def _refresh_mobile_sync_ui(self):
        sync = self._get_mobile_sync(create_client=False)
        if sync is None:
            self._mobile_sync_toggle.blockSignals(True)
            self._mobile_sync_toggle.setChecked(False)
            self._mobile_sync_toggle.blockSignals(False)
            self._mobile_sync_now_btn.setEnabled(False)
            self._mobile_sync_status_label.setText("Last synced: Never")
            return

        settings = sync.get_settings()
        enabled = bool(settings.get("enabled", False))
        self._mobile_sync_toggle.blockSignals(True)
        self._mobile_sync_toggle.setChecked(enabled)
        self._mobile_sync_toggle.blockSignals(False)
        self._mobile_sync_now_btn.setEnabled(enabled)
        self._mobile_sync_now_btn.setToolTip(
            "Upload latest read-only shop summary to owner mobile app."
            if enabled
            else "Enable Mobile app sync first to upload a read-only summary."
        )
        self._update_mobile_status_label(settings)
        ctrl = get_active_controller()
        if ctrl is not None and getattr(ctrl, "_last_mobile_poll_result", None):
            self._on_mobile_devices_updated(ctrl._last_mobile_poll_result)

    def _update_mobile_status_label(self, settings: dict):
        p = palette()
        status = settings.get("last_sync_status", "never")
        ts_str = format_sync_timestamp(settings.get("last_sync_at"))
        msg = str(settings.get("last_sync_message") or "").strip()

        if status == "ok":
            self._mobile_sync_status_label.setText(f"Last synced: {ts_str} (OK)")
            self._mobile_sync_status_label.setStyleSheet(
                f"font-size: 11px; color: {p['success']};"
            )
        elif status == "error":
            note = f" — {msg}" if msg else ""
            if settings.get("last_sync_at"):
                text = f"Last synced: {ts_str} (Sync error{note})"
            else:
                text = f"Last synced: Failed{note}"
            self._mobile_sync_status_label.setText(text)
            self._mobile_sync_status_label.setStyleSheet(
                f"font-size: 11px; color: {p['danger']};"
            )
        else:
            self._mobile_sync_status_label.setText("Last synced: Never")
            self._mobile_sync_status_label.setStyleSheet(
                f"font-size: 11px; color: {p['text_dim']};"
            )

    def _on_mobile_sync_toggled(self, checked: bool):
        sync = self._get_mobile_sync(create_client=True)
        if sync is None:
            return
        settings = sync.set_enabled(checked)
        self._mobile_sync_now_btn.setEnabled(checked)
        self._mobile_sync_now_btn.setToolTip(
            "Upload latest read-only shop summary to owner mobile app."
            if checked
            else "Enable Mobile app sync first to upload a read-only summary."
        )
        self._update_mobile_status_label(settings)
        ctrl = get_active_controller()
        if ctrl is not None and getattr(ctrl, "_last_mobile_poll_result", None):
            self._on_mobile_devices_updated(ctrl._last_mobile_poll_result)
        if checked:
            ctrl = get_active_controller()
            if (
                ctrl is not None
                and getattr(ctrl, "window", None) is not None
                and hasattr(ctrl, "_can_run_mobile_network")
                and ctrl._can_run_mobile_network()
            ):
                ctrl.poll_pending_mobiles()
                ctrl.trigger_mobile_sync()

    def _start_local_thread(self, thread):
        self._local_threads.append(thread)

        def _cleanup():
            if thread in self._local_threads:
                self._local_threads.remove(thread)
            thread.deleteLater()

        thread.finished.connect(_cleanup)
        thread.start()

    def _on_mobile_sync_now(self):
        sync = self._get_mobile_sync(create_client=True)
        if sync is None:
            return
        if not sync.is_enabled():
            QMessageBox.information(
                self,
                "Mobile App Sync",
                "Please enable 'Mobile app sync' first to send read-only summaries.",
            )
            self._mobile_sync_now_btn.setEnabled(False)
            return

        self._mobile_sync_now_btn.setEnabled(False)
        self._mobile_sync_status_label.setText("Syncing read-only summary…")

        ctrl = get_active_controller()
        if ctrl is not None and hasattr(ctrl, "trigger_mobile_sync"):
            started = ctrl.trigger_mobile_sync()
            if not started:
                self._refresh_mobile_sync_ui()
                if not (ctrl.decision and ctrl.decision.allowed):
                    self._mobile_sync_status_label.setText(
                        "Sync paused: Active desktop license is required."
                    )
        else:
            worker = MobileSyncThread(sync, parent=self)
            worker.synced.connect(self._on_mobile_sync_updated)
            self._start_local_thread(worker)

    def _on_mobile_sync_updated(self, result):
        self._refresh_mobile_sync_ui()
        if isinstance(result, dict) and not result.get("ok") and not result.get("skipped"):
            msg = str(result.get("message") or "Sync failed.")
            p = palette()
            self._mobile_sync_status_label.setText(f"Sync note: {msg}")
            self._mobile_sync_status_label.setStyleSheet(
                f"font-size: 11px; color: {p['danger']};"
            )

    def _on_mobile_refresh_devices(self):
        self._mobile_refresh_btn.setEnabled(False)
        ctrl = get_active_controller()
        if ctrl is not None and hasattr(ctrl, "poll_pending_mobiles"):
            started = ctrl.poll_pending_mobiles()
            if not started:
                self._mobile_refresh_btn.setEnabled(True)
                p = palette()
                self._mobile_poll_status_label.setText(
                    "Mobile poll paused: active desktop license authorization is required."
                )
                self._mobile_poll_status_label.setStyleSheet(
                    f"font-size: 11px; color: {p['text_dim']};"
                )
                self._mobile_poll_status_label.setVisible(True)
        else:
            sync = self._get_mobile_sync(create_client=True)
            if sync is None:
                self._mobile_refresh_btn.setEnabled(True)
                return
            worker = MobilePollThread(sync, parent=self)
            worker.polled.connect(self._on_mobile_devices_updated)
            self._start_local_thread(worker)

    def _on_mobile_devices_updated(self, result):
        self._mobile_refresh_btn.setEnabled(True)
        if not isinstance(result, dict):
            return
        p = palette()
        if not result.get("ok"):
            err = str(result.get("error") or "Could not fetch mobile devices.")
            self._mobile_poll_status_label.setText(f"Mobile poll error: {err}")
            self._mobile_poll_status_label.setStyleSheet(
                f"font-size: 11px; color: {p['danger']};"
            )
            self._mobile_poll_status_label.setVisible(True)
            if self._mobile_devices_table.rowCount() == 0:
                self._mobile_empty_label.setText(f"Mobile device check: {err}")
                self._mobile_empty_label.setVisible(True)
            return

        pending = list(result.get("pending") or [])
        approved = list(result.get("approved") or [])
        limit = int(result.get("mobile_limit") or 0)
        approved_count = int(result.get("approved_count") or len(approved))
        import datetime
        checked_at = datetime.datetime.now().strftime("%I:%M %p")
        if pending:
            self._mobile_poll_status_label.setText(
                f"{len(pending)} pending mobile approval request(s) · Checked {checked_at}"
            )
            self._mobile_poll_status_label.setStyleSheet(
                f"font-size: 11px; font-weight: 600; color: {p['accent']};"
            )
        else:
            self._mobile_poll_status_label.setText(
                f"No pending mobile requests · Checked {checked_at}"
            )
            self._mobile_poll_status_label.setStyleSheet(
                f"font-size: 11px; color: {p['text_dim']};"
            )
        self._mobile_poll_status_label.setVisible(True)
        if limit > 0:
            self._mobile_limit_label.setText(
                f"Connected mobiles: {approved_count} / {limit}"
            )
        else:
            self._mobile_limit_label.setText("")

        rows = pending + approved
        self._mobile_devices_table.setRowCount(len(rows))
        if not rows:
            self._mobile_empty_label.setText(
                "No connected or pending mobile devices."
            )
            self._mobile_empty_label.setVisible(True)
        else:
            self._mobile_empty_label.setVisible(False)

        for idx, dev in enumerate(rows):
            mobile_id = str(dev.get("id") or dev.get("device_id") or "")
            name = str(dev.get("device_name") or "Owner Mobile")
            manufacturer = str(dev.get("manufacturer") or "").strip()
            model = str(dev.get("device_model") or "").strip()
            platform = str(dev.get("platform") or "").strip()
            model_plat = " · ".join(x for x in (manufacturer, model, platform) if x) or "—"
            status = str(dev.get("status") or "").lower()
            status_text = "Pending Approval" if status == "pending" else status.title()
            if dev.get("revoked_fingerprint"):
                status_text += " (Revoked FP)"
            last_seen = format_sync_timestamp(
                dev.get("last_seen") or dev.get("created_at")
            )

            self._mobile_devices_table.setItem(idx, 0, QTableWidgetItem(name))
            self._mobile_devices_table.setItem(idx, 1, QTableWidgetItem(model_plat))
            self._mobile_devices_table.setItem(idx, 2, QTableWidgetItem(status_text))
            self._mobile_devices_table.setItem(idx, 3, QTableWidgetItem(last_seen))

            action_cell = QWidget()
            action_layout = QHBoxLayout(action_cell)
            action_layout.setContentsMargins(4, 2, 4, 2)
            action_layout.setSpacing(6)

            if status == "pending":
                allow_btn = QPushButton("Allow")
                allow_btn.setFixedHeight(24)
                allow_btn.setStyleSheet(
                    "padding: 2px 8px; font-size: 11px; font-weight: bold; "
                    "background-color: #0f766e; color: white; border-radius: 3px;"
                )
                allow_btn.clicked.connect(
                    lambda _checked=False, mid=mobile_id, btn=allow_btn: self._trigger_mobile_action(
                        "allow", mid, btn
                    )
                )
                deny_btn = QPushButton("Deny")
                deny_btn.setFixedHeight(24)
                deny_btn.setStyleSheet(
                    "padding: 2px 8px; font-size: 11px; color: #b91c1c; border-radius: 3px;"
                )
                deny_btn.clicked.connect(
                    lambda _checked=False, mid=mobile_id, btn=deny_btn: self._trigger_mobile_action(
                        "deny", mid, btn
                    )
                )
                action_layout.addWidget(allow_btn)
                action_layout.addWidget(deny_btn)
            elif status == "approved":
                revoke_btn = QPushButton("Revoke")
                revoke_btn.setFixedHeight(24)
                revoke_btn.setStyleSheet(
                    "padding: 2px 8px; font-size: 11px; color: #b91c1c; border-radius: 3px;"
                )
                revoke_btn.clicked.connect(
                    lambda _checked=False, mid=mobile_id, btn=revoke_btn: self._trigger_mobile_action(
                        "revoke", mid, btn
                    )
                )
                action_layout.addWidget(revoke_btn)
            action_layout.addStretch()
            self._mobile_devices_table.setCellWidget(idx, 4, action_cell)

    def _trigger_mobile_action(self, action: str, mobile_id: str, button: QPushButton):
        if button is not None:
            button.setEnabled(False)
        ctrl = get_active_controller()
        if ctrl is not None and hasattr(ctrl, "perform_mobile_action"):
            started = ctrl.perform_mobile_action(action, mobile_id, from_popup=False)
            if not started and button is not None:
                button.setEnabled(True)
        else:
            sync = self._get_mobile_sync(create_client=True)
            if sync is None:
                if button is not None:
                    button.setEnabled(True)
                return
            worker = MobileDeviceActionThread(sync, action, mobile_id, parent=self)
            worker.completed.connect(self._on_mobile_action_completed)
            self._start_local_thread(worker)

    def _on_mobile_action_completed(self, result):
        if isinstance(result, dict) and not result.get("ok"):
            QMessageBox.warning(
                self,
                "Mobile App Sync",
                str(result.get("error") or "Could not complete mobile device action."),
            )
            self._on_mobile_refresh_devices()
        elif isinstance(result, dict) and result.get("ok"):
            ctrl = get_active_controller()
            if ctrl is None:
                self._on_mobile_refresh_devices()


class UserManagementPage(QWidget):
    """ADMIN-only account administration with the two supported roles."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._table = QTableWidget(0, len(_COLUMNS))
        self._table.setHorizontalHeaderLabels(_COLUMNS)
        self._create = ui.ActionButton("Create User", "primary")
        self._create.clicked.connect(self._create_user)
        self._refresh_button = ui.ActionButton("Refresh", "secondary")
        self._refresh_button.clicked.connect(self._refresh)
        self._toggle_active = ui.ActionButton(ACTIVATE_TEXT, "success")
        self._toggle_active.clicked.connect(self._toggle_active_user)
        self._change_password = ui.ActionButton("Change Password", "secondary")
        self._change_password.clicked.connect(self._change_password_clicked)
        self._change_password.setEnabled(False)
        self._permissions_btn = ui.ActionButton("Permissions", "secondary")
        self._permissions_btn.clicked.connect(self._edit_permissions_clicked)
        self._permissions_btn.setEnabled(False)
        self._role = ui.style_combo(QComboBox()); self._role.addItems(list(auth.USER_ROLES))
        self._change_role = ui.ActionButton("Change Role", "secondary")
        self._change_role.clicked.connect(self._change_selected_role)
        actions = ui.FilterBar()
        actions.add_widget(self._create)
        actions.add_widget(self._refresh_button)
        actions.add_widget(self._toggle_active)
        actions.add_widget(self._change_password)
        actions.add_widget(self._permissions_btn)
        actions.add_field("Role", self._role)
        actions.add_widget(self._change_role)
        actions.add_stretch()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(ui.PageHeader("Master / User Management"))
        layout.addWidget(actions)
        ui.style_data_table(self._table, stretch_columns=(0, 4), resize_to_contents=(1, 2, 3))
        layout.addWidget(self._table, 1)

        # Lower half: License Validity, Remaining Days & Mobile App Sync
        self._license_panel = LicenseValidityPanel(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(self._license_panel)
        layout.addWidget(scroll, 2)

        self._table.selectionModel().selectionChanged.connect(self._sync_action_button)
        self._refresh()

    def _guard(self) -> bool:
        try:
            auth.session.require(auth.PERM_USER_MANAGEMENT)
            return True
        except auth.PermissionDenied as exc:
            QMessageBox.warning(self, "Permission denied", str(exc))
            return False

    def _refresh(self):
        if not self._guard():
            return
        selected_id = self._selected_id()
        rows = auth.list_users()
        self._table.clearSelection()
        self._table.setRowCount(len(rows))
        restored = 0
        for index, row in enumerate(rows):
            self._table.setItem(index, 0, QTableWidgetItem(row["username"]))
            self._table.setItem(index, 1, QTableWidgetItem(row["role"]))
            self._table.setItem(index, 2, QTableWidgetItem("Yes" if row["is_active"] else "No"))
            self._table.setItem(index, 3, QTableWidgetItem(row.get("created_at") or ""))
            self._table.setItem(index, 4, QTableWidgetItem(row.get("last_login_at") or ""))
            self._table.item(index, 0).setData(_ID_ROLE, row["id"])
            self._table.item(index, 0).setData(_ACTIVE_ROLE, int(row["is_active"]))
            if selected_id is not None and row["id"] == selected_id:
                restored = index
        if restored:
            self._table.selectRow(restored)
        self._sync_action_button()
        if hasattr(self, "_license_panel"):
            self._license_panel.refresh_details()

    def _selected_row(self):
        rows = self._table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def _selected_id(self):
        row = self._selected_row()
        if row is None:
            return None
        item = self._table.item(row, 0)
        return item.data(_ID_ROLE) if item is not None else None

    def _selected_is_active(self):
        row = self._selected_row()
        if row is None:
            return None
        item = self._table.item(row, 0)
        return bool(item.data(_ACTIVE_ROLE)) if item is not None else None

    def _selected_username(self):
        row = self._selected_row()
        if row is None:
            return None
        item = self._table.item(row, 0)
        return item.text() if item is not None else None

    def _selected_role(self):
        row = self._selected_row()
        if row is None:
            return None
        item = self._table.item(row, _ROLE_COLUMN)
        return item.text() if item is not None else None

    def _sync_action_button(self, *_args):
        is_active = self._selected_is_active()
        user_id = self._selected_id()
        has_sel = user_id is not None
        if is_active is None:
            self._toggle_active.setText(ACTIVATE_TEXT)
            self._toggle_active.setEnabled(False)
        else:
            self._toggle_active.setText(DEACTIVATE_TEXT if is_active else ACTIVATE_TEXT)
            self._toggle_active.setEnabled(True)
        self._change_password.setEnabled(has_sel)
        if hasattr(self, "_permissions_btn"):
            self._permissions_btn.setEnabled(has_sel and self._selected_role() != auth.ROLE_ADMIN)

    def _create_user(self):
        if not self._guard(): return
        dialog = _CreateUserDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        if dialog.password.text() != dialog.confirm.text():
            QMessageBox.warning(self, "Create user", "Passwords do not match."); return
        try:
            auth.create_user(
                auth.session.user,
                dialog.username.text(),
                dialog.password.text(),
                dialog.role.currentText(),
                permissions=dialog.selected_permissions(),
            )
            self._refresh()
        except auth.AuthenticationError as exc:
            QMessageBox.warning(self, "Create user", str(exc))

    def _edit_permissions_clicked(self):
        if not self._guard():
            return
        user_id = self._selected_id()
        username = self._selected_username()
        role = self._selected_role() or auth.ROLE_PHARMACIST_STAFF
        if user_id is None or not username:
            return
        dialog = _EditPermissionsDialog(user_id=user_id, username=username, role=role, parent=self)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            auth.set_user_permissions(auth.session.user, user_id, dialog.selected_permissions())
            QMessageBox.information(self, "Permissions", f"Permissions updated for {username}.")
            self._refresh()
        except (auth.AuthenticationError, auth.PermissionDenied) as exc:
            QMessageBox.warning(self, "Permissions", str(exc))

    def _toggle_active_user(self):
        if not self._guard(): return
        user_id = self._selected_id()
        if user_id is None: return
        currently_active = bool(self._selected_is_active())
        target = not currently_active
        try:
            auth.set_user_active(auth.session.user, user_id, target)
            self._refresh()
        except auth.AuthenticationError as exc:
            QMessageBox.warning(self, "Activate user" if target else "Deactivate user", str(exc))

    def _change_selected_role(self):
        if not self._guard(): return
        user_id = self._selected_id()
        if user_id is None: return
        try:
            auth.change_role(auth.session.user, user_id, self._role.currentText()); self._refresh()
        except auth.AuthenticationError as exc:
            QMessageBox.warning(self, "Change role", str(exc))

    def _change_password_clicked(self):
        if not self._guard():
            return
        user_id = self._selected_id()
        username = self._selected_username()
        if user_id is None or not username:
            return
        dialog = ChangePasswordDialog(user_id=user_id, username=username, parent=self)
        dialog.exec()
