"""UI integration only. Networking is off the Qt thread; locks never exit the app."""
from PySide6.QtCore import QObject, QThread, QTimer, Signal, Qt
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from licensing.gate import OperationGate, install_gate
from licensing.storage import StorageError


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

    def __init__(self, client, parent=None):
        super().__init__(parent)
        global _active_controller
        _active_controller = self
        self.client = client
        self.gate = OperationGate()
        install_gate(self.gate)
        self.window = None
        self.dialog = None
        self.worker = None
        self.decision = None
        self._shutting_down = False
        self._last_validate_ts = 0.0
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
            # Defer background validation slightly so the login dialog renders instantly
            QTimer.singleShot(250, self.validate)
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

    def shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        self.timer.stop()
        if hasattr(self.client, "abort_pending"):
            try:
                self.client.abort_pending()
            except Exception:
                pass
        if self.worker and self.worker.isRunning():
            self.worker.wait(350)
        try:
            self.client.close()
        except Exception:
            pass
