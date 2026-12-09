"""Closing the window minimizes it; only quitting stops Mingly.

The way macOS apps usually behave: Cmd+W or the red close button put the
window away, and the app keeps running (and syncing) in the Dock. Clicking
the Dock icon brings the window back, which macOS does for a minimized window
without any help from us. Cmd+Q, Quit in the Dock menu, and logging out or
shutting down still quit.

pywebview (Cocoa) fires the same ``closing`` event for both cases: from
``windowShouldClose_`` when the window is closed, and from
``applicationShouldTerminate_`` (once per window) when the app is quitting.
The handler runs synchronously on the main thread inside that delegate call,
so the delegate method's frame is on the stack and tells the two apart.
``tests/test_window_close.py`` checks that pywebview still routes both
through ``closing`` the way this relies on.
"""

import logging
import sys
from types import FrameType
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# The Cocoa app delegate method pywebview runs when the app is asked to quit.
QUIT_DELEGATE_METHOD = "applicationShouldTerminate_"


def _quitting(frame: Optional[FrameType]) -> bool:
    while frame is not None:
        if frame.f_code.co_name == QUIT_DELEGATE_METHOD:
            return True
        frame = frame.f_back
    return False


def minimize_on_close(window: Any) -> Callable[[], Optional[bool]]:
    """A ``window.events.closing`` handler: minimize instead of closing,
    unless the app is quitting. Returning False cancels the close."""

    def on_closing() -> Optional[bool]:
        if _quitting(sys._getframe(1)):
            return None  # quitting: let the window close and the app exit
        logger.debug("Window close requested: minimizing instead")
        window.minimize()
        return False

    return on_closing
