"""Telethon client storage and access.

Only ``backend.telegram.runtime`` creates or replaces the client (under its
lock). Everything else obtains a connected client through
``connected_client(require=True)``, which raises ``TelegramUnavailable``
(an HTTP 503) or, with ``require=False``, returns None.
"""

import logging
import time
from typing import Optional, Tuple

from telethon import TelegramClient
from telethon.sessions import StringSession

from backend.aio import LoopLock
from backend.config import TG_API_ID, TG_API_HASH
from backend.errors import ServiceUnavailable
from backend.secrets import get_secret, save_secret

logger = logging.getLogger(__name__)

_client: Optional[TelegramClient] = None


class TelegramUnavailable(ServiceUnavailable):
    """No connected Telegram client (the API answers 503)."""

    default_message = "Telegram client not connected"


def get_client() -> Optional[TelegramClient]:
    """Peek at the current client without connecting (status checks only).
    Use ``connected_client()`` to get a usable, connected client."""
    return _client


# Serializes (re)connects of the current client: request paths and the
# runtime's reconnect watchdog share it. Built on the server loop at first use.
connect_lock = LoopLock()


async def connected_client(require: bool = True) -> Optional[TelegramClient]:
    """Return the connected client, reconnecting a dropped link first.

    require=True raises TelegramUnavailable (HTTP 503) when there is no
    client or the reconnect fails; require=False returns None instead.
    Never creates a client — that happens only under the runtime lock.
    """
    c = get_client()
    if c is None:
        if require:
            raise TelegramUnavailable()
        return None
    if not c.is_connected():
        logger.info("connected_client: client is disconnected; reconnecting (require=%s)", require)
        t0 = time.monotonic()
        async with connect_lock:
            if not c.is_connected():
                try:
                    await c.connect()
                except Exception as e:
                    logger.warning("Telegram reconnect failed after %.2fs: %s: %s",
                                   time.monotonic() - t0, type(e).__name__, e, exc_info=True)
                    if require:
                        raise TelegramUnavailable(f"Telegram reconnect failed: {e}") from e
                    return None
                logger.info("connected_client: reconnected in %.2fs", time.monotonic() - t0)
            else:
                logger.info("connected_client: reconnected by another caller while waiting (%.2fs)",
                            time.monotonic() - t0)
    return c


def _get_api_credentials() -> Tuple[int, str]:
    """Return (api_id, api_hash). Vault values take priority over env/.env."""
    api_id_str = get_secret("tg_api_id")
    api_hash = get_secret("tg_api_hash")
    if api_id_str and api_hash:
        return int(api_id_str), api_hash
    return TG_API_ID, TG_API_HASH


def has_credentials() -> bool:
    """Return True if TG API credentials are available from any source."""
    api_id, api_hash = _get_api_credentials()
    return bool(api_id and api_hash)


async def _create_client() -> bool:
    """Replace the client with a fresh, connected one. Returns whether the
    stored session is authorized. Call only from the runtime, under its lock:
    two live clients on one auth key duplicate every update and risk
    AUTH_KEY_DUPLICATED."""
    global _client
    old, _client = _client, None
    if old is not None:
        logger.info("Disconnecting previous Telegram client before creating a new one")
        try:
            await old.disconnect()
        except Exception:
            logger.warning("Disconnecting previous Telegram client failed", exc_info=True)
    api_id, api_hash = _get_api_credentials()
    session_string = get_secret("telegram_session") or ""
    logger.info("Creating Telegram client (stored session=%s)", bool(session_string))
    client = TelegramClient(StringSession(session_string), api_id, api_hash, receive_updates=True)
    _client = client
    t0 = time.monotonic()
    try:
        await client.connect()
    except Exception as e:
        logger.warning("Telegram client connect failed after %.2fs (%s)", time.monotonic() - t0,
                       type(e).__name__, exc_info=True)
        raise
    authorized = await client.is_user_authorized()
    logger.info("Telegram client connected in %.2fs (authorized=%s)", time.monotonic() - t0, authorized)
    return authorized


async def persist_session() -> None:
    """Save the current session string to the vault."""
    save_secret("telegram_session", _client.session.save())
    logger.info("Persisted Telegram session to the vault")


async def get_me():
    return await _client.get_me()


async def log_out() -> None:
    """Terminate the Telegram session server-side (removes it from Active
    Sessions) and drop the client. Falls back to a plain disconnect."""
    global _client
    client, _client = _client, None
    if client is None:
        logger.info("Telegram log_out: no client")
        return
    try:
        if not client.is_connected():
            await client.connect()
        ok = await client.log_out()
        logger.info("Telegram log_out completed (server ack=%s)", ok)
    except Exception:
        logger.warning("Telegram log_out failed; disconnecting only", exc_info=True)
        try:
            await client.disconnect()
        except Exception:
            logger.warning("Telegram disconnect after failed log_out also failed", exc_info=True)


async def disconnect() -> None:
    global _client
    client, _client = _client, None
    if client is None:
        logger.debug("Telegram disconnect: no client")
        return
    t0 = time.monotonic()
    try:
        await client.disconnect()
    except Exception:
        logger.warning("Telegram disconnect failed after %.2fs", time.monotonic() - t0, exc_info=True)
        raise
    logger.info("Telegram client disconnected in %.2fs", time.monotonic() - t0)
