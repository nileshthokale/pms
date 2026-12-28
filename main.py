import os
import sys
import threading
import traceback
from datetime import datetime

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from database.connection import get_app_data_dir, init_database
from database.financial_year import ensure_default_financial_year
from screens.login import run_login
from ui import theme
from ui.input_rules import install_uppercase_input

_in_excepthook = False


def _error_log_path() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.join(get_app_data_dir(), "logs")
    else:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    return os.path.join(base, "pms_errors.log")


def _log_unhandled_exception(exc_type, exc_value, exc_tb, context: str = "main") -> str:
    log_path = _error_log_path()
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"\n[{stamp}] Unhandled exception ({context})\n{tb_text}"
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(entry)
    except OSError:
        pass
    try:
        if sys.__stderr__ is not None:
            sys.__stderr__.write(entry)
            sys.__stderr__.flush()
    except Exception:
        pass
    return log_path


def _show_error_dialog(exc_type, exc_value, log_path: str) -> None:
    app = QApplication.instance()
    if app is None:
        return
    msg = str(exc_value).strip() or exc_type.__name__
    parent = app.activeWindow()
    QMessageBox.critical(
        parent,
        "Unexpected Error",
        f"An unexpected error occurred:\n\n{exc_type.__name__}: {msg}\n\n"
        f"Details have been logged to:\n{log_path}",
    )


def install_global_exception_handler() -> None:
    """Catch unhandled exceptions, log full tracebacks, and show an error dialog."""

    def _sys_excepthook(exc_type, exc_value, exc_tb):
        global _in_excepthook
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        if _in_excepthook:
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        _in_excepthook = True
        try:
            log_path = _log_unhandled_exception(exc_type, exc_value, exc_tb, context="ui")
            _show_error_dialog(exc_type, exc_value, log_path)
        finally:
            _in_excepthook = False

    def _threading_excepthook(args: threading.ExceptHookArgs):
        if issubclass(args.exc_type, (KeyboardInterrupt, SystemExit)):
            return
        thread_name = args.thread.name if args.thread is not None else "unknown"
        log_path = _log_unhandled_exception(
            args.exc_type, args.exc_value, args.exc_traceback,
            context=f"thread:{thread_name}",
        )
        app = QApplication.instance()
        if app is not None:
            exc_type, exc_value = args.exc_type, args.exc_value
            QTimer.singleShot(
                0,
                app,
                lambda: _show_error_dialog(exc_type, exc_value, log_path),
            )

    sys.excepthook = _sys_excepthook
    threading.excepthook = _threading_excepthook


def main():
    install_global_exception_handler()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    # Light, traditional desktop theme is the application default; the
    # centralized palette + application-wide stylesheet also cover the
    # login dialog and every unstyled surface (no hardcoded colours).
    theme.apply_to_app(app)
    # Business-data text is upper-cased as it is typed, everywhere.  The
    # watcher is installed here — before the login dialog and before any
    # screen exists — so every field in the application is covered without
    # each screen having to opt in.  Password fields, read-only fields,
    # file dialogs and numeric spin boxes exclude themselves (see
    # ui/input_rules.py).
    install_uppercase_input(app)

    # Validate before database initialization/login. Licensing owns no business tables.
    from licensing.client import desktop_client
    from licensing.qt import LicenseController
    from licensing.storage import StorageError
    try:
        licensing = LicenseController(desktop_client(), app)
    except (StorageError, ValueError, OSError) as exc:
        QMessageBox.warning(None, "License validation required", str(exc))
        return
    if not licensing.startup():
        licensing.shutdown()
        return

    init_database()
    ensure_default_financial_year()
    if not run_login():
        licensing.shutdown()
        return

    # Import main window after login so the login dialog opens immediately.
    # run_login() performs the required auth-schema assurance. The main
    # window skips its standalone initialization because startup has already
    # prepared the database and financial year for this application flow.
    from ui import PharmacyMainWindow
    window = PharmacyMainWindow(initialize_database=False)
    licensing.attach(window)
    # The application starts maximized on a normal Windows desktop
    # (standard maximize: title bar and min/max/close controls stay).
    window.showMaximized()
    window.prompt_initial_shop_settings_if_needed()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
