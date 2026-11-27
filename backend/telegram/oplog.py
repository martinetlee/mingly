"""Outcome logging for user-triggered Telegram operations (send, edit, admin…).

``@logged("send")`` wraps a coroutine whose first argument is a stored
conversation: a DEBUG line when it starts (so a call stuck inside Telethon is
visible), its outcome with the duration, and failures at INFO (expected:
domain errors, FloodWait) or WARNING with the traceback. Ids only — never the
text, captions, titles or names the operation carries. Exceptions propagate
unchanged.
"""

import asyncio
import functools
import logging
import time
from typing import Any, Awaitable, Callable, TypeVar

from telethon.errors import FloodWaitError

from backend.errors import DomainError

logger = logging.getLogger(__name__)

T = TypeVar("T")

SLOW_SECONDS = 10.0


def _conversation_id(args: tuple) -> Any:
    return getattr(args[0], "id", None) if args else None


def logged(op: str) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T]]]:
    def decorate(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            cid = _conversation_id(args)
            t0 = time.monotonic()
            logger.debug("telegram %s started (conversation %s)", op, cid)
            try:
                result = await fn(*args, **kwargs)
            except asyncio.CancelledError:
                logger.info("telegram %s cancelled after %.2fs (conversation %s)", op, time.monotonic() - t0, cid)
                raise
            except FloodWaitError as e:
                logger.info("telegram %s hit FloodWait %ss (conversation %s)", op, e.seconds, cid)
                raise
            except DomainError as e:
                logger.info("telegram %s failed after %.2fs (conversation %s): %s",
                            op, time.monotonic() - t0, cid, type(e).__name__)
                raise
            except Exception as e:
                logger.warning("telegram %s failed after %.2fs (conversation %s): %s",
                               op, time.monotonic() - t0, cid, type(e).__name__, exc_info=True)
                raise
            elapsed = time.monotonic() - t0
            log = logger.warning if elapsed >= SLOW_SECONDS else logger.debug
            log("telegram %s done in %.2fs (conversation %s)", op, elapsed, cid)
            return result

        return wrapper

    return decorate
