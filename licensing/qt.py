"""UI integration only. Networking is off the Qt thread; locks never exit the app."""
from PySide6.QtCore import QObject, QThread, QTimer, Signal, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from database.sync_events import register_sync_listener, unregister_sync_listener
from licensing.gate import OperationGate, install_gate
from licensing.mobile_sync import (
    POLL_INTERVAL_SECONDS,
    SYNC_DEBOUNCE_SECONDS,
    SYNC_INTERVAL_SECONDS,
    MobileSyncClient,
)
from licensing.storage import StorageError


class MobileSyncThread(QThread):
    synced = Signal(object)

    def __init__(self, mobile_sync, *, force: bool = False, today=None, parent=None):
        super().__init__(parent)
        self.mobile_sync = mobile_sync
        self.force = force
        self.today = today

    def run(self):
        result = self.mobile_sync.push_snapshot(today=self.today, force=self.force)
        self.synced.emit(result)


class MobilePollThread(QThread):
    polled = Signal(object)

    def __init__(self, mobile_sync, parent=None):
        super().__init__(parent)
        self.mobile_sync = mobile_sync

    def run(self):
        result = self.mobile_sync.fetch_pending_mobiles()
        self.polled.emit(result)


class MobileDeviceActionThread(QThread):
    completed = Signal(object)

    def __init__(self, mobile_sync, action: str, mobile_id: str, parent=None):
        super().__init__(parent)
        self.mobile_sync = mobile_sync
        self.action = action
        self.mobile_id = mobile_id

    def run(self):
        if self.action == "allow":
            result = self.mobile_sync.allow_mobile(self.mobile_id)
        elif self.action == "deny":
            result = self.mobile_sync.deny_mobile(self.mobile_id)
        elif self.action == "revoke":
            result = self.mobile_sync.revoke_mobile(self.mobile_id)
        else:
            result = {"ok": False, "action": self.action, "mobile_id": self.mobile_id, "error": "Unsupported action."}
        self.completed.emit(result)


class MobileApprovalDialog(QDialog):
    """Non-blocking popup prompting the shop owner to allow or deny a mobile app request."""

    decision_made = Signal(str, str)

    def __init__(self, device: dict, parent=None):
        super().__init__(parent)
        self.mobile_id = str(device.get("id") or device.get("device_id") or "")
        device_name = str(device.get("device_name") or "Owner Mobile").strip()
        device_model = str(device.get("device_model") or "").strip()
        manufacturer = str(device.get("manufacturer") or "").strip()
        platform = str(device.get("platform") or "").strip()
        os_version = str(device.get("os_version") or "").strip()
        app_version = str(device.get("app_version") or "").strip()
        revoked_fp = bool(device.get("revoked_fingerprint"))

        if manufacturer and device_model:
            hw_label = (
                device_model
                if device_model.lower().startswith(manufacturer.lower())
                else f"{manufacturer} {device_model}"
            )
        else:
            hw_label = device_model or manufacturer

        self.setWindowTitle("Mobile App Connection Request")
        self.setWindowModality(Qt.NonModal)
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        header_text = (
            f"Mobile App Connection Request — {device_name} ({hw_label})"
            if hw_label
            else f"Mobile App Connection Request — {device_name}"
        )
        title = QLabel(header_text)
        title.setWordWrap(True)
        title.setStyleSheet("font-weight: bold; font-size: 13px;")
        layout.addWidget(title)

        meta_parts = []
        if manufacturer:
            meta_parts.append(f"Manufacturer: {manufacturer}")
        if device_model:
            meta_parts.append(f"Model: {device_model}")
        if platform:
            meta_parts.append(f"Platform: {platform}")
        if os_version:
            meta_parts.append(f"OS: {os_version}")
        if app_version:
            meta_parts.append(f"App: v{app_version}")
        ip_addr = str(device.get("ip_address") or "").strip()
        if ip_addr:
            meta_parts.append(f"IP: {ip_addr}")
        if meta_parts:
            meta = QLabel(" · ".join(meta_parts))
            meta.setWordWrap(True)
            meta.setStyleSheet("font-size: 11px; color: #555;")
            layout.addWidget(meta)

        if revoked_fp:
            warn = QLabel(
                "Security Notice: This phone matches a previously revoked device fingerprint. "
                "Verify carefully before allowing."
            )
            warn.setWordWrap(True)
            warn.setStyleSheet(
                "font-size: 11px; font-weight: bold; color: #991b1b; "
                "background-color: #fef2f2; border: 1px solid #fecaca; "
                "border-radius: 4px; padding: 6px 8px;"
            )
            layout.addWidget(warn)

        desc = QLabel(
            "Allowing grants this phone read-only access to shop summaries, "
            "stock, outstanding balances, and recent bills when Mobile App Sync is enabled."
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("font-size: 12px;")
        layout.addWidget(desc)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self.later_btn = QPushButton("Decide Later")
        self.later_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.later_btn)

        self.deny_btn = QPushButton("Deny")
        self.deny_btn.setStyleSheet("padding: 6px 14px; color: #b91c1c;")
        self.deny_btn.clicked.connect(self._on_deny)
        btn_row.addWidget(self.deny_btn)

        self.allow_btn = QPushButton("Allow")
        self.allow_btn.setStyleSheet(
            "font-weight: bold; padding: 6px 16px; background-color: #0f766e; color: white;"
        )
        self.allow_btn.clicked.connect(self._on_allow)
        btn_row.addWidget(self.allow_btn)

        layout.addLayout(btn_row)

    def _on_allow(self):
        self.allow_btn.setEnabled(False)
        self.deny_btn.setEnabled(False)
        self.decision_made.emit("allow", self.mobile_id)
        self.accept()

    def _on_deny(self):
        self.allow_btn.setEnabled(False)
        self.deny_btn.setEnabled(False)
        self.decision_made.emit("deny", self.mobile_id)
        self.accept()


class ValidationThread(QThread):
    checked = Signal(object)

    def __init__(self, client, gate, activation_key=None, parent=None):
        super().__init__(parent)
        self.client, self.gate, self.activation_key = client, gate, activation_key

    def run(self):
        try:
            decision = self.client.validate(activation_key=self.activation_key, heartbeat=True)
        except StorageError:
            from licensing.client import Decision
            decision = Decision(False, "STORAGE_ERROR", "Secure licensing storage is unavailable. Contact support.", "STORAGE_ERROR")
        self.gate.set_access(decision.allowed, decision.message)
        self.checked.emit(decision)


class LicenseDialog(QDialog):
    retry_requested = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Pharmacy Management - License Activation")
        self.setWindowModality(Qt.ApplicationModal)
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)

        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setStyleSheet("font-weight: bold; font-size: 13px; color: #111; margin-bottom: 4px;")
        layout.addWidget(self.message)

        notice = QLabel("Your pharmacy records and backups are completely safe and preserved.")
        notice.setStyleSheet("color: #444; font-size: 11px;")
        layout.addWidget(notice)

        self.connection = QLabel()
        self.connection.setStyleSheet("font-size: 11px; color: #666; margin-bottom: 6px;")
        layout.addWidget(self.connection)

        self.device = QLabel()
        self.device.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.device.setStyleSheet("font-family: Consolas, monospace; font-size: 12px; background: #f4f4f4; padding: 6px 10px; border-radius: 4px; border: 1px solid #ddd;")
        layout.addWidget(self.device)

        self.copy_btn = QPushButton("📋 Copy Device ID")
        self.copy_btn.clicked.connect(self._copy_device_id)
        layout.addWidget(self.copy_btn)

        layout.addSpacing(10)
        layout.addWidget(QLabel("License Key / License ID (from Super Admin):"))
        self.key = QLineEdit()
        self.key.setPlaceholderText("Paste License ID (e.g. 2994c8a1-d281-4ffc-a9df-f63523c86726)")
        self.key.setStyleSheet("padding: 8px; font-size: 13px; font-family: Consolas, monospace;")
        layout.addWidget(self.key)

        hint = QLabel("How to activate:\n• Option 1: Paste License ID from Super Admin above and click 'Activate & Open'.\n• Option 2: Click 'Copy Device ID', give it to Admin to authorize in Super Admin, then click 'Check Status'.")
        hint.setStyleSheet("color: #555; font-size: 11px; margin-top: 4px; margin-bottom: 10px;")
        layout.addWidget(hint)

        btn_row = QHBoxLayout()
        self.retry = QPushButton("Activate & Open")
        self.retry.setStyleSheet("font-weight: bold; padding: 8px 16px; background-color: #2563eb; color: white;")
        self.retry.clicked.connect(self._retry)
        btn_row.addWidget(self.retry)

        self.check_status = QPushButton("Check Status")
        self.check_status.setStyleSheet("padding: 8px 16px;")
        self.check_status.clicked.connect(self._check_status)
        btn_row.addWidget(self.check_status)
        layout.addLayout(btn_row)

    def _copy_device_id(self):
        text = self.device.text().replace("Device ID: ", "").strip()
        if text:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
            self.copy_btn.setText("✓ Copied Device ID!")
            QTimer.singleShot(2000, lambda: self.copy_btn.setText("📋 Copy Device ID"))

    def _retry(self):
        value = self.key.text().strip() or None
        self.retry_requested.emit(value)

    def _check_status(self):
        self.retry_requested.emit(None)

    def reject(self):
        # Closing the lock leaves the running pharmacy application safely restricted.
        if self.parent() is None:
            super().reject()


_active_controller = None


def get_active_controller() -> "LicenseController | None":
    """Return the globally active LicenseController instance, if running."""
    return _active_controller


def get_license_info() -> dict:
    """Retrieve structured license validity details from the active controller or local client."""
    ctrl = get_active_controller()
    if ctrl is not None and hasattr(ctrl, "client") and hasattr(ctrl.client, "get_license_details"):
        return ctrl.client.get_license_details()
    try:
        from licensing.client import desktop_client
        return desktop_client().get_license_details()
    except Exception:
        return {
            "has_license": False,
            "status": "UNAVAILABLE",
            "device_id": "Unknown",
            "days_remaining": 0,
            "days_label": "0 Days Remaining",
            "expires_at_formatted": "Unavailable",
            "license_id": None,
            "customer_id": None,
            "connectivity": "UNKNOWN",
            "is_online": False,
            "offline_until_formatted": None,
            "alert_level": "danger",
            "message": "Licensing service is currently unavailable.",
        }


class LicenseController(QObject):
    validation_updated = Signal(object)
    mobile_sync_updated = Signal(object)
    mobile_devices_updated = Signal(object)
    mobile_action_completed = Signal(object)
    data_changed = Signal(str)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        global _active_controller
        _active_controller = self
        self.client = client
        self.gate = OperationGate()
        install_gate(self.gate)
        self.mobile_sync = MobileSyncClient(client)
        self.window = None
        self.dialog = None
        self.worker = None
        self._mobile_sync_worker = None
        self._mobile_poll_worker = None
        self._mobile_action_workers = []
        self._seen_pending_mobile_ids = set()
        self._last_mobile_poll_result = None
        self._pending_mobile_dialog = None
        self.decision = None
        self._shutting_down = False
        self._last_validate_ts = 0.0
        self._resync_after_current = False
        self._sync_debounce_ms = int(SYNC_DEBOUNCE_SECONDS * 1000)
        self._debounced_sync_timer = QTimer(self)
        self._debounced_sync_timer.setSingleShot(True)
        self._debounced_sync_timer.timeout.connect(self._on_debounced_sync_timeout)
        self.data_changed.connect(self._schedule_debounced_sync, Qt.QueuedConnection)
        register_sync_listener(self._on_db_data_changed)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(1000)
        self.ticks = 0
        self.period = max(60, min(int(client.config.get("heartbeat_seconds", 120)), 600))
        if parent is not None and hasattr(parent, "aboutToQuit"):
            try:
                parent.aboutToQuit.connect(self.shutdown)
            except Exception:
                pass

    def startup(self):
        try:
            decision = self.client.decision()
        except StorageError:
            decision = None

        if decision and decision.allowed:
            self.decision = decision
            self.gate.set_access(True, decision.message)
            # Defer background validation slightly so the login dialog renders cleanly
            QTimer.singleShot(1200, self.validate)
            return True

        self.dialog = LicenseDialog()
        self.dialog.retry_requested.connect(self.validate)
        self.validate()
        self.dialog.exec()
        result = self.gate.allowed
        if not result and self.worker and self.worker.isRunning():
            if hasattr(self.client, "abort_pending"):
                self.client.abort_pending()
            self.worker.wait(500)
        self.dialog.deleteLater()
        self.dialog = None
        return result

    def attach(self, window):
        self.window = window
        if self.decision and self.decision.allowed:
            try:
                self.window.statusBar().showMessage(self.decision.message)
            except Exception:
                pass
        import time
        if not (self.worker and self.worker.isRunning()) and (time.monotonic() - self._last_validate_ts) >= 30.0:
            self.validate()
        if not self._shutting_down:
            QTimer.singleShot(2500, self._on_attached_mobile_check)

    def _on_attached_mobile_check(self):
        if self._shutting_down or self.window is None or not self._can_run_mobile_network():
            return
        self.poll_pending_mobiles()
        if self.mobile_sync.is_enabled():
            self.trigger_mobile_sync()

    def validate(self, activation_key=None):
        if self._shutting_down:
            return
        if self.worker and self.worker.isRunning():
            return
        import time
        self._last_validate_ts = time.monotonic()
        if self.dialog:
            self.dialog.retry.setEnabled(False)
            self.dialog.check_status.setEnabled(False)
            self.dialog.message.setText("Connecting to licensing server over internet…")
        self.worker = ValidationThread(self.client, self.gate, activation_key, self)
        self.worker.checked.connect(self._checked)
        self.worker.finished.connect(self._worker_finished)
        self.worker.start()

    def _worker_finished(self):
        worker = self.sender()
        if self.worker is worker:
            self.worker = None
        worker.deleteLater()

    def _checked(self, decision):
        self.decision = decision
        self.gate.set_access(decision.allowed, decision.message)
        self._present()
        try:
            self.validation_updated.emit(decision)
        except Exception:
            pass
        if (
            decision is not None
            and decision.allowed
            and self.window is not None
            and self._last_mobile_poll_result is None
            and self._can_run_mobile_network()
        ):
            self.poll_pending_mobiles()

    def _present(self):
        if not self.decision:
            return
        if self.decision.allowed:
            if self.dialog:
                self.dialog.accept()
                if self.window:
                    self.dialog.deleteLater()
                    self.dialog = None
            if self.window:
                self.window.statusBar().showMessage(self.decision.message)
            return
        if not self.gate.ready_to_lock:
            if self.window:
                self.window.statusBar().showMessage("License restriction pending; the current database operation is finishing.")
            return
        if self.window and self.dialog is None:
            self.dialog = LicenseDialog(self.window)
            self.dialog.retry_requested.connect(self.validate)
        if self.dialog:
            self.dialog.message.setText(self.decision.message)
            self.dialog.connection.setText("Validation status: " + self.decision.connectivity.replace("_", " ").lower())
            self.dialog.device.setText("Device ID: " + self.client.state["device_id"])
            self.dialog.retry.setEnabled(True)
            self.dialog.check_status.setEnabled(True)
            self.dialog.show()
            self.dialog.raise_()

    def _can_run_mobile_network(self) -> bool:
        return (
            not self._shutting_down
            and bool(self.gate.allowed)
            and self.decision is not None
            and bool(self.decision.allowed)
        )

    def trigger_mobile_sync(self, *, force: bool = False) -> bool:
        if not self._can_run_mobile_network():
            return False
        if not force and not self.mobile_sync.is_enabled():
            return False
        if self._mobile_sync_worker and self._mobile_sync_worker.isRunning():
            return False
        worker = MobileSyncThread(self.mobile_sync, force=force, parent=self)
        worker.synced.connect(self._on_mobile_synced)
        worker.finished.connect(self._mobile_sync_finished)
        self._mobile_sync_worker = worker
        worker.start()
        return True

    def _mobile_sync_finished(self):
        worker = self.sender()
        if self._mobile_sync_worker is worker:
            self._mobile_sync_worker = None
        if worker is not None:
            worker.deleteLater()
        if (
            self._resync_after_current
            and not self._shutting_down
            and self.window is not None
            and self._can_run_mobile_network()
            and self.mobile_sync.is_enabled()
        ):
            self._resync_after_current = False
            self._debounced_sync_timer.start(500)

    def _on_db_data_changed(self, reason: str = "db_commit") -> None:
        if self._shutting_down:
            return
        try:
            self.data_changed.emit(str(reason or "db_commit"))
        except RuntimeError:
            pass

    def _schedule_debounced_sync(self, _reason: str = "db_commit") -> None:
        if (
            self._shutting_down
            or self.window is None
            or not self._can_run_mobile_network()
            or not self.mobile_sync.is_enabled()
        ):
            return
        if self._mobile_sync_worker and self._mobile_sync_worker.isRunning():
            self._resync_after_current = True
            return
        self._debounced_sync_timer.start(self._sync_debounce_ms)

    def _on_debounced_sync_timeout(self) -> None:
        if self._shutting_down or self.window is None:
            return
        self.trigger_mobile_sync()

    def _on_mobile_synced(self, result):
        try:
            self.mobile_sync_updated.emit(result)
        except Exception:
            pass

    def poll_pending_mobiles(self) -> bool:
        if not self._can_run_mobile_network():
            return False
        if self._mobile_poll_worker and self._mobile_poll_worker.isRunning():
            return False
        worker = MobilePollThread(self.mobile_sync, parent=self)
        worker.polled.connect(self._on_mobile_polled)
        worker.finished.connect(self._mobile_poll_finished)
        self._mobile_poll_worker = worker
        worker.start()
        return True

    def _mobile_poll_finished(self):
        worker = self.sender()
        if self._mobile_poll_worker is worker:
            self._mobile_poll_worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_mobile_polled(self, result):
        if isinstance(result, dict):
            self._last_mobile_poll_result = result
        try:
            self.mobile_devices_updated.emit(result)
        except Exception:
            pass
        if (
            self._shutting_down
            or self.window is None
            or not self._can_run_mobile_network()
            or not isinstance(result, dict)
            or not result.get("ok")
        ):
            return
        pending_items = list(result.get("pending") or [])
        active_keys = {
            (str(it.get("id") or it.get("device_id") or "").strip(), int(it.get("connect_count") or 1))
            for it in pending_items
            if str(it.get("id") or it.get("device_id") or "").strip()
        }
        # Prune pending keys no longer pending so subsequent reconnects pop up reliably.
        self._seen_pending_mobile_ids = {
            entry
            for entry in self._seen_pending_mobile_ids
            if isinstance(entry, tuple) and entry in active_keys
        }
        if self._pending_mobile_dialog is not None and self._pending_mobile_dialog.isVisible():
            return
        for item in pending_items:
            mobile_id = str(item.get("id") or item.get("device_id") or "").strip()
            seen_key = (mobile_id, int(item.get("connect_count") or 1))
            if not mobile_id or seen_key in self._seen_pending_mobile_ids:
                continue
            self._seen_pending_mobile_ids.add(seen_key)
            dlg = MobileApprovalDialog(item, parent=self.window)
            dlg.decision_made.connect(self._on_popup_mobile_decision)
            dlg.finished.connect(self._on_popup_dialog_closed)
            self._pending_mobile_dialog = dlg
            dlg.show()
            dlg.raise_()
            break

    def _on_popup_dialog_closed(self, _code):
        dlg = self.sender()
        if self._pending_mobile_dialog is dlg:
            self._pending_mobile_dialog = None
        if dlg is not None:
            dlg.deleteLater()

    def _on_popup_mobile_decision(self, action: str, mobile_id: str):
        self.perform_mobile_action(action, mobile_id, from_popup=True)

    def perform_mobile_action(self, action: str, mobile_id: str, *, from_popup: bool = False) -> bool:
        if not self._can_run_mobile_network():
            return False
        worker = MobileDeviceActionThread(self.mobile_sync, action, mobile_id, parent=self)
        worker._from_popup = from_popup
        worker.completed.connect(self._on_mobile_action_completed)
        worker.finished.connect(self._mobile_action_finished)
        self._mobile_action_workers.append(worker)
        worker.start()
        return True

    def _mobile_action_finished(self):
        worker = self.sender()
        if worker in self._mobile_action_workers:
            self._mobile_action_workers.remove(worker)
        if worker is not None:
            worker.deleteLater()

    def _on_mobile_action_completed(self, result):
        sender = self.sender()
        from_popup = bool(getattr(sender, "_from_popup", False))
        try:
            self.mobile_action_completed.emit(result)
        except Exception:
            pass
        if isinstance(result, dict) and result.get("ok"):
            if result.get("action") == "allow" and self.mobile_sync.is_enabled():
                self.trigger_mobile_sync()
            self.poll_pending_mobiles()
        elif from_popup and isinstance(result, dict) and self.window is not None and not self._shutting_down:
            QMessageBox.warning(
                self.window,
                "Mobile Device Approval",
                str(result.get("error") or "Could not update mobile device."),
            )

    def _tick(self):
        if self._shutting_down:
            return
        self.ticks += 1
        if self.ticks % 30 == 0 and not (self.worker and self.worker.isRunning()):
            try:
                self._checked(self.client.decision())
            except StorageError:
                from licensing.client import Decision
                self._checked(Decision(False, "STORAGE_ERROR", "Secure licensing storage is unavailable. Contact support.", "STORAGE_ERROR"))
        elif self.decision and not self.decision.allowed:
            self._present()
        if self.ticks % self.period == 0:
            self.validate()
        if self.window is not None and self._can_run_mobile_network():
            if self.ticks % POLL_INTERVAL_SECONDS == 0:
                self.poll_pending_mobiles()
            if self.ticks % SYNC_INTERVAL_SECONDS == 0 and self.mobile_sync.is_enabled():
                self.trigger_mobile_sync()

    def shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        unregister_sync_listener(self._on_db_data_changed)
        self._debounced_sync_timer.stop()
        self.timer.stop()
        if self._pending_mobile_dialog is not None:
            try:
                self._pending_mobile_dialog.close()
                self._pending_mobile_dialog.deleteLater()
            except Exception:
                pass
            self._pending_mobile_dialog = None
        if hasattr(self.client, "abort_pending"):
            try:
                self.client.abort_pending()
            except Exception:
                pass
        if self.worker and self.worker.isRunning():
            self.worker.wait(350)
        for mobile_worker in [self._mobile_sync_worker, self._mobile_poll_worker, *list(self._mobile_action_workers)]:
            if mobile_worker is not None and mobile_worker.isRunning():
                mobile_worker.wait(350)
        try:
            self.client.close()
        except Exception:
            pass
