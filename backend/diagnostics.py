"""Runtime diagnostics written to the log (see backend/logs.py).

- Loop-lag probe (always on): the server event loop is everything — every
  connector, the API, the schedulers. A callback that blocks it stalls all
  of them silently. The probe sleeps 1 s at a time and warns when a wake-up
  arrives late, with an asyncio task dump on long blocks.
- Heartbeat (Developer Mode): every 5 minutes, one line per connector with
  its state, when its account last stored a message, and the connector's own
  ``diagnostics()`` (whether its loops still run, when it last heard from
  the server). A connector that says "ready" but has gone quiet is visible
  here instead of looking healthy for days.
"""

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select

from backend import logs
from backend.tasks import spawn

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 5 * 60
LAG_PROBE_SECONDS = 1.0
LAG_WARN_SECONDS = 1.0
LAG_DUMP_SECONDS = 10.0

_heartbeat_task: Optional[asyncio.Task] = None
_lag_task: Optional[asyncio.Task] = None


def start_diagnostics() -> None:
    """Start the lag probe, and the heartbeat when Developer Mode is on.
    Call from the server loop at startup."""
    global _lag_task
    if _lag_task is None or _lag_task.done():
        _lag_task = spawn(_lag_probe(), name="diag_loop_lag_probe")
    set_heartbeat(logs.developer_mode_enabled())


def set_heartbeat(enabled: bool) -> None:
    """Start or stop the heartbeat (follows the Developer Mode switch)."""
    global _heartbeat_task
    running = _heartbeat_task is not None and not _heartbeat_task.done()
    if enabled and not running:
        _heartbeat_task = spawn(_heartbeat_loop(), name="diag_heartbeat")
    elif not enabled and running:
        assert _heartbeat_task is not None
        _heartbeat_task.cancel()
        _heartbeat_task = None


async def _lag_probe() -> None:
    loop = asyncio.get_running_loop()
    while True:
        start = loop.time()
        await asyncio.sleep(LAG_PROBE_SECONDS)
        lag = loop.time() - start - LAG_PROBE_SECONDS
        if lag >= LAG_WARN_SECONDS:
            logger.warning("Event loop was blocked for %.1fs (a callback ran without yielding)", lag)
            if lag >= LAG_DUMP_SECONDS:
                logs.log_task_dump(f"event loop blocked {lag:.0f}s")


async def _heartbeat_loop() -> None:
    while True:
        try:
            await heartbeat()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Heartbeat failed", exc_info=True)
        await asyncio.sleep(HEARTBEAT_SECONDS)


async def _last_message_by_account() -> dict[int, tuple[Optional[datetime], int]]:
    """account_id → (newest stored message date, message count)."""
    from backend.db.database import AsyncSessionLocal
    from backend.db.models import Conversation, Message

    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(Conversation.account_id, func.max(Message.date), func.count(Message.id))
            .join(Message, Message.conversation_id == Conversation.id)
            .group_by(Conversation.account_id)
        )).all()
    return {acc: (newest, n) for acc, newest, n in rows}


def _age(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    seconds = max(0, int((datetime.utcnow() - dt.replace(tzinfo=None)).total_seconds()))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


async def heartbeat() -> list[dict[str, Any]]:
    """Log (and return) one snapshot line per connector."""
    from backend.connectors.manager import manager

    t0 = time.monotonic()
    try:
        last = await _last_message_by_account()
    except Exception:
        logger.warning("Heartbeat: reading last-message times failed", exc_info=True)
        last = {}
    snapshots = []
    for connector in manager.all():
        try:
            status = connector.status()
            snap: dict[str, Any] = {
                "account": connector.account_key,
                "state": status.state,
                "error": status.error,
            }
        except Exception as e:
            snap = {"account": connector.account_key, "state": "status() failed", "error": repr(e)}
        newest, count = last.get(connector.account_id, (None, 0)) if connector.account_id else (None, 0)
        snap["last_stored_message_age"] = _age(newest)
        snap["messages"] = count
        try:
            snap.update(connector.diagnostics())
        except Exception as e:
            snap["diagnostics_error"] = repr(e)
        snapshots.append(snap)
        logger.info("heartbeat %s", json.dumps(snap, default=str, sort_keys=True))
    logger.debug("heartbeat took %.2fs for %d connector(s)", time.monotonic() - t0, len(snapshots))
    return snapshots
