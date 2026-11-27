"""signal-cli's ``jsonRpc`` mode: JSON-RPC 2.0 over the child's stdio.

Requests and responses are single JSON lines; incoming messages arrive as
``receive`` notifications (``{"method": "receive", "params": {"envelope":
…, "account": …}}``). One ``JsonRpcProcess`` is one child process; the
connector's supervisor creates a new one after a crash.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Optional

from backend.connectors.signal.cli import STREAM_LIMIT, child_env

logger = logging.getLogger(__name__)

CALL_TIMEOUT = 120

# signal-cli's own log lines name accounts and contacts by phone number or
# ACI/PNI uuid; the log keeps neither.
_PHONE = re.compile(r"\+\d{6,15}")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
# Lines that could carry message content (signal-cli prints envelopes on
# some errors); dropped from the log, still kept in ``stderr_tail``.
_CONTENT_HINTS = ("body", "message:", "text:", "quote", "sticker", "attachment:")


def scrub_line(line: str) -> Optional[str]:
    """A signal-cli output line safe for the log: numbers and uuids masked;
    None for a line that might carry message content."""
    lower = line.lower()
    if any(h in lower for h in _CONTENT_HINTS):
        return None
    return _UUID.sub("<uuid>", _PHONE.sub("<number>", line))[:500]


class RpcError(Exception):
    """signal-cli answered a request with an error."""

    def __init__(self, message: str, code: Optional[int] = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class ProcessGone(RpcError):
    """The child exited before answering."""


Notification = Callable[[str, dict], Awaitable[None]]


class JsonRpcProcess:
    def __init__(self, argv: list[str], on_notification: Notification) -> None:
        self._argv = argv
        self._on_notification = on_notification
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._pending: dict[str, asyncio.Future] = {}
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._readers: list[asyncio.Task] = []
        self.stderr_tail: collections.deque = collections.deque(maxlen=20)
        self.last_notification_at: Optional[float] = None  # monotonic
        self.calls = 0
        self.call_errors = 0

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc else None

    @property
    def returncode(self) -> Optional[int]:
        return self._proc.returncode if self._proc else None

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_env(),
            limit=STREAM_LIMIT,
        )
        logger.info("signal-cli jsonRpc process spawned (pid %s)", self._proc.pid)
        self._readers = [
            asyncio.ensure_future(self._read_stdout()),
            asyncio.ensure_future(self._read_stderr()),
        ]

    async def wait(self) -> int:
        """Until the child exited and its output is consumed; the exit code."""
        assert self._proc is not None
        code = await self._proc.wait()
        await asyncio.gather(*self._readers, return_exceptions=True)
        if self._pending:
            logger.info("signal-cli (pid %s) exited with %d request(s) pending", self._proc.pid, len(self._pending))
        self._fail_pending(ProcessGone(f"signal-cli exited with code {code}"))
        logger.info("signal-cli (pid %s) exited with code %s", self._proc.pid, code)
        return code

    def last_error(self) -> Optional[str]:
        lines = [line for line in self.stderr_tail if line.strip()]
        return lines[-1] if lines else None

    async def call(self, method: str, params: Optional[dict] = None, timeout: float = CALL_TIMEOUT) -> Any:
        if self._proc is None or self._proc.returncode is not None or self._proc.stdin is None:
            logger.debug("signal-cli RPC %s refused: process not running", method)
            raise ProcessGone("signal-cli is not running")
        self._next_id += 1
        self.calls += 1
        t0 = time.monotonic()
        req_id = str(self._next_id)
        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}, "id": req_id})
        try:
            async with self._write_lock:
                self._proc.stdin.write(line.encode() + b"\n")
                await self._proc.stdin.drain()
            result = await asyncio.wait_for(fut, timeout)
        except (BrokenPipeError, ConnectionResetError) as e:
            self.call_errors += 1
            logger.warning("signal-cli RPC %s (id %s): pipe closed (%s)", method, req_id, type(e).__name__)
            raise ProcessGone(f"signal-cli is not running ({e})") from e
        except asyncio.TimeoutError:
            self.call_errors += 1
            logger.warning("signal-cli RPC %s (id %s) timed out after %.0fs", method, req_id, timeout)
            raise
        except RpcError as e:
            self.call_errors += 1
            logger.info(
                "signal-cli RPC %s (id %s) failed in %.2fs: %s code=%s", method, req_id, time.monotonic() - t0,
                type(e).__name__, e.code,
            )
            raise
        finally:
            self._pending.pop(req_id, None)
        logger.debug("signal-cli RPC %s (id %s) ok in %.2fs", method, req_id, time.monotonic() - t0)
        return result

    async def stop(self, timeout: float = 5.0) -> None:
        """Close stdin (signal-cli exits cleanly on EOF), then terminate and
        finally kill a child that doesn't."""
        proc = self._proc
        if proc is None:
            return
        logger.info("Stopping signal-cli (pid %s, returncode %s)", proc.pid, proc.returncode)
        if proc.returncode is None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                logger.debug("Closing signal-cli stdin failed", exc_info=True)
        for signal_child in (None, proc.terminate, proc.kill):
            if proc.returncode is not None:
                break
            if signal_child is not None:
                logger.info("signal-cli (pid %s) still running; sending %s", proc.pid, signal_child.__name__)
                try:
                    signal_child()
                except ProcessLookupError:
                    logger.debug("signal-cli (pid %s) already gone", proc.pid)
                    break
            try:
                await asyncio.wait_for(proc.wait(), timeout)
            except asyncio.TimeoutError:
                continue  # escalate to the next signal
        await asyncio.gather(*self._readers, return_exceptions=True)
        self._fail_pending(ProcessGone("signal-cli stopped"))
        logger.info("signal-cli (pid %s) stopped with code %s", proc.pid, proc.returncode)

    def _fail_pending(self, exc: Exception) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            try:
                raw = await self._proc.stdout.readline()
            except ValueError:  # a line over STREAM_LIMIT: skip what's buffered
                logger.warning("signal-cli sent an oversized line; skipped")
                continue
            if not raw:
                logger.debug("signal-cli stdout closed")
                return
            try:
                msg = json.loads(raw)
            except ValueError:
                safe = scrub_line(raw[:200].decode(errors="replace"))
                logger.debug("signal-cli stdout (not JSON): %s", safe if safe is not None else "<dropped>")
                continue
            if not isinstance(msg, dict):
                logger.debug("signal-cli stdout: JSON %s, not an object; ignored", type(msg).__name__)
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                fut = self._pending.get(str(msg["id"]))
                if fut is None or fut.done():
                    logger.debug("signal-cli response for unknown/finished request id %s", msg.get("id"))
                    continue
                err = msg.get("error")
                if err:
                    fut.set_exception(RpcError(str(err.get("message") or err), err.get("code"), err.get("data")))
                else:
                    fut.set_result(msg.get("result"))
            elif msg.get("method"):
                self.last_notification_at = time.monotonic()
                try:
                    await self._on_notification(msg["method"], msg.get("params") or {})
                except Exception:
                    logger.exception("Signal notification handler failed")

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while True:
            try:
                raw = await self._proc.stderr.readline()
            except ValueError:
                logger.debug("signal-cli stderr line over the stream limit; skipped")
                continue
            if not raw:
                return
            line = raw.decode(errors="replace").rstrip()
            self.stderr_tail.append(line)
            safe = scrub_line(line)
            if safe is not None and safe.strip():
                logger.info("signal-cli stderr: %s", safe)
