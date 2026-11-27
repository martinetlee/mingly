import asyncio
import concurrent.futures
import json
import logging
from typing import Dict, Optional

from fastapi import WebSocket

from backend import sessions
from backend.tasks import spawn

logger = logging.getLogger(__name__)

# Close code the frontend treats as "session ended — re-authenticate".
SESSION_ENDED_CODE = 4001


class WebSocketManager:
    """Tracks open sockets and the session token each one authenticated with,
    so revoking or expiring a token also disconnects its sockets."""

    def __init__(self):
        self._tokens: Dict[WebSocket, str] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def connections(self) -> "list[WebSocket]":
        return list(self._tokens)

    async def connect(self, ws: WebSocket, token: str = ""):
        await ws.accept()
        self._loop = asyncio.get_running_loop()
        self._tokens[ws] = token
        logger.info("WebSocket connected (%d open)", len(self._tokens))

    def disconnect(self, ws: WebSocket):
        if self._tokens.pop(ws, None) is not None:
            logger.info("WebSocket disconnected (%d open)", len(self._tokens))

    async def _close(self, ws: WebSocket, code: int, reason: str) -> None:
        self.disconnect(ws)
        try:
            await ws.close(code=code, reason=reason)
        except Exception:
            logger.debug("WebSocket close failed (already closed by the peer?)", exc_info=True)

    async def evict_invalid(self) -> int:
        """Close sockets whose session token was revoked or has expired."""
        stale = [ws for ws, tok in list(self._tokens.items()) if not sessions.is_valid_session_token(tok)]
        for ws in stale:
            await self._close(ws, SESSION_ENDED_CODE, "Session ended")
        if stale:
            logger.info("Evicted %d WebSocket(s) with an ended session", len(stale))
        return len(stale)

    async def close_all(self, code: int = SESSION_ENDED_CODE, reason: str = "Session ended") -> None:
        if self._tokens:
            logger.info("Closing all %d WebSocket(s) (code %d)", len(self._tokens), code)
        for ws in list(self._tokens):
            await self._close(ws, code, reason)

    async def broadcast(self, data: dict):
        await self.evict_invalid()
        msg = json.dumps(data, default=str)
        targets = list(self._tokens)
        dropped = 0
        for ws in targets:
            try:
                await ws.send_text(msg)
            except Exception as exc:
                dropped += 1
                logger.debug("WebSocket send failed: %s", type(exc).__name__)
                self.disconnect(ws)
        if dropped:
            logger.warning(
                "Broadcast %r: dropped %d of %d client(s) after send failure", data.get("type"), dropped, len(targets),
            )

    def broadcast_threadsafe(self, data: dict) -> Optional[concurrent.futures.Future]:
        """Broadcast from a non-server thread (e.g. the Cocoa main thread).

        Schedules onto the server loop that owns the sockets. Returns None if
        no socket has connected yet (nothing to deliver to).
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.debug("Threadsafe broadcast %r skipped: no server loop yet", data.get("type"))
            return None
        return asyncio.run_coroutine_threadsafe(self.broadcast(data), loop)


ws_manager = WebSocketManager()


def _evict_on_revocation() -> None:
    """Session tokens were dropped: close their sockets (sync callers and
    tests have no loop; sockets are rechecked on the next broadcast)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("Session revoked outside the event loop; sockets rechecked on next broadcast")
        return
    spawn(ws_manager.evict_invalid(), name="ws_evict_invalid")


sessions.add_revocation_listener(_evict_on_revocation)
