"""Standalone Qt window launcher for the ``online_books`` sidecar module.

Lives under ``online_books/ui/`` so the non-UI plugin modules and
``sidecar_entry.py`` remain strictly Qt-free.
"""

from __future__ import annotations

import sys
from typing import Any, Callable

from minireader.qt import QApplication, exec_app

from .online_books_dialog import OnlineBooksDialog


def run_standalone_qt(
    plugin: Any,
    *,
    show_dialog: bool = True,
    app_factory: Callable[[], Any] | None = None,
    dialog_cls: Any = None,
    exec_fn: Callable[[Any], int] | None = None,
) -> int:
    """Create a QApplication, open ``OnlineBooksDialog`` and run the event loop."""
    app = app_factory() if app_factory is not None else (
        QApplication.instance() or QApplication(sys.argv)
    )
    cls = dialog_cls if dialog_cls is not None else OnlineBooksDialog
    dialog = cls(plugin)
    if show_dialog and hasattr(dialog, "show"):
        dialog.show()
    runner = exec_fn if exec_fn is not None else exec_app
    try:
        return int(runner(app))
    finally:
        try:
            shutdown = getattr(dialog, "shutdown", None)
            if callable(shutdown):
                shutdown()
        except Exception:  # noqa: BLE001
            pass
