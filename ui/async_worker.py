"""Shared Qt background task runner and fast bulk table layout helpers."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QHeaderView, QTableWidget, QWidget


class BackgroundTaskThread(QThread):
    """Execute a pure Python / DB / file callable off the Qt UI thread."""

    succeeded = Signal(object)
    failed = Signal(object)

    def __init__(self, fn: Callable[[], Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn()
        except Exception as exc:
            self.failed.emit(exc)
        else:
            self.succeeded.emit(result)


def run_in_background(
    parent: QWidget,
    fn: Callable[[], Any],
    *,
    on_success: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
    on_finished: Callable[[], None] | None = None,
) -> BackgroundTaskThread:
    """Launch ``fn`` on a managed ``QThread`` owned by ``parent``.

    Keeps a live reference on ``parent._active_bg_workers`` until finished so
    Python garbage collection cannot reap a running ``QThread``.
    """
    workers: list[BackgroundTaskThread] = getattr(parent, "_active_bg_workers", None)
    if workers is None:
        workers = []
        setattr(parent, "_active_bg_workers", workers)

    worker = BackgroundTaskThread(fn, parent=parent)
    workers.append(worker)

    if on_success is not None:
        worker.succeeded.connect(on_success)
    if on_error is not None:
        worker.failed.connect(on_error)

    def _cleanup() -> None:
        try:
            workers.remove(worker)
        except ValueError:
            pass
        if on_finished is not None:
            on_finished()
        worker.deleteLater()

    worker.finished.connect(_cleanup)
    worker.start()
    return worker


@contextmanager
def suspend_table_layout(table: QTableWidget):
    """Batch QTableWidget updates so large tables populate in O(N) instead of O(N^2).

    Temporarily disables repaints, sorting, and per-cell ``ResizeToContents``
    recalculation, then restores the exact original configuration in one pass.
    """
    was_updates_enabled = table.updatesEnabled()
    was_sorting = table.isSortingEnabled()
    header = table.horizontalHeader()
    col_count = table.columnCount()
    saved_modes = [header.sectionResizeMode(col) for col in range(col_count)]

    table.setUpdatesEnabled(False)
    if was_sorting:
        table.setSortingEnabled(False)
    for col, mode in enumerate(saved_modes):
        if mode == QHeaderView.ResizeToContents:
            header.setSectionResizeMode(col, QHeaderView.Interactive)
    try:
        yield
    finally:
        for col, mode in enumerate(saved_modes):
            if col < table.columnCount():
                header.setSectionResizeMode(col, mode)
        if was_sorting:
            table.setSortingEnabled(True)
        table.setUpdatesEnabled(was_updates_enabled)
