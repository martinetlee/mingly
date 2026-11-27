"""Per-request diagnostic logging (pure ASGI, so streaming responses and
WebSockets pass through untouched).

Logs method, route template (``/api/conversations/{conversation_id}``, or the
raw path without its query string when no route matched), status and
duration. Never query strings, headers or bodies: they carry session tokens
and user content.
"""

import logging
import time
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

SLOW_REQUEST_MS = 2000.0

# Polled often by the UI; their successful DEBUG lines would drown the log.
_QUIET_PATHS = frozenset({"/api/health", "/api/health/ready", "/api/session/validate"})


def route_label(scope: Mapping[str, Any]) -> str:
    """The matched route's path template, else the request path (no query)."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return str(scope.get("path") or "?")


class RequestLogMiddleware:
    def __init__(self, app: Callable[..., Any]) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        start = time.monotonic()
        status: Optional[int] = None

        async def send_wrapper(message: dict) -> None:
            nonlocal status
            if message.get("type") == "http.response.start":
                status = int(message.get("status") or 0)
            await send(message)

        failed = False
        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            failed = True
            raise
        finally:
            self._log(scope, status, (time.monotonic() - start) * 1000.0, failed)

    @staticmethod
    def _log(scope: dict, status: Optional[int], ms: float, failed: bool) -> None:
        method = scope.get("method", "?")
        route = route_label(scope)
        shown = status if status is not None else (500 if failed else 0)
        if shown >= 500:
            logger.warning("HTTP %s %s -> %s in %.0fms", method, route, shown, ms)
        elif ms >= SLOW_REQUEST_MS:
            logger.warning("Slow request: HTTP %s %s -> %s in %.0fms", method, route, shown, ms)
        elif scope.get("path") not in _QUIET_PATHS or shown >= 400:
            logger.debug("HTTP %s %s -> %s in %.0fms", method, route, shown, ms)
