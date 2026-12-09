"""Closing the window minimizes it; quitting still quits (backend/window_close.py)."""

import importlib.util
import re
from pathlib import Path
from unittest.mock import MagicMock

from backend.window_close import QUIT_DELEGATE_METHOD, minimize_on_close


def _close_window(handler):
    # What pywebview's windowShouldClose_ does: call the closing handlers.
    def windowShouldClose_():
        return handler()
    return windowShouldClose_()


def _quit_app(handler):
    # What pywebview's applicationShouldTerminate_ does, via should_close.
    def should_close():
        return handler()

    def applicationShouldTerminate_():
        return should_close()
    assert applicationShouldTerminate_.__name__ == QUIT_DELEGATE_METHOD
    return applicationShouldTerminate_()


def test_closing_the_window_minimizes_and_cancels_the_close():
    window = MagicMock()
    assert _close_window(minimize_on_close(window)) is False
    window.minimize.assert_called_once_with()


def test_quitting_lets_the_window_close():
    window = MagicMock()
    assert _quit_app(minimize_on_close(window)) is None
    window.minimize.assert_not_called()


def _pywebview_source(relative: str) -> str:
    spec = importlib.util.find_spec("webview")
    assert spec and spec.origin
    return (Path(spec.origin).parent / relative).read_text()


def _method_body(source: str, name: str) -> str:
    m = re.search(rf"def {name}\(.*?\n(.*?)(?=\n        def |\n    class |\Z)", source, re.S)
    assert m, f"pywebview cocoa no longer defines {name}"
    return m.group(1)


def test_pywebview_routes_quit_and_close_through_the_closing_event():
    """The handler tells quit from close by the delegate method on the stack;
    if a pywebview upgrade renames or reroutes these, this fails first."""
    src = _pywebview_source("platforms/cocoa.py")
    assert "should_close" in _method_body(src, QUIT_DELEGATE_METHOD)
    assert "should_close" in _method_body(src, "windowShouldClose_")
    assert "events.closing.set()" in _method_body(src, "should_close")
    # closing handlers must run synchronously (on the delegate's stack).
    assert "self.events.closing = Event(self, True)" in _pywebview_source("window.py")
