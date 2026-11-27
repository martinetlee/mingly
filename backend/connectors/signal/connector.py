"""Signal as a ``Connector``, through a supervised ``signal-cli`` child.

Sign-in links Mingly as a secondary device of the user's phone
(``signal-cli link`` → a ``sgnl://linkdevice`` QR code to scan in Signal →
Settings → Linked devices). A linked device only receives messages sent
after linking; there is no history backfill (signal-cli can't receive
Signal's link-time history transfer). The groups the user is in are listed
as conversations when the process comes up.

At runtime one ``signal-cli -a <number> jsonRpc`` process per account
streams envelopes, which ``envelopes.parse_envelope`` turns into events and
this class persists through ``backend.ingest.service``. The process is
restarted with exponential backoff when it dies; state changes are broadcast
as ``connector_status`` events.

signal-cli has already acknowledged an envelope to the Signal server when it
hands it over, and a linked device can't fetch history, so an envelope that
isn't stored is gone: ``stop`` first ends the child (no new input), then
lets the consumer store what is queued (bounded by ``drain_timeout``), and
a transient failure (a locked database, a timed-out signal-cli call) is
retried a few times instead of dropping the envelope. Only a crash of Mingly
itself can still lose queued envelopes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from backend import config
from backend.connectors.base import (
    AuthFlowError, AuthStep, Capability, Connector, ConnectorStatus, OutgoingMessage, SetupStatus,
)
from backend.connectors.signal import cli, desktop, desktop_import, install
from backend.connectors.sync_state import load_sync_state
from backend.connectors.signal.envelopes import (
    Address,
    attachment_kind,
    ConvRef,
    DeleteEvent,
    extension_for,
    message_key,
    MessageEvent,
    parse_envelope,
    ReactionEvent,
    ReceiptEvent,
    split_message_key,
    utc,
)
from backend.connectors.signal.rpc import JsonRpcProcess, ProcessGone, RpcError, scrub_line
from backend.db import crud
from backend.db.database import AsyncSessionLocal
from backend.db.models import Account, Conversation, Message, MessageAttachment
from backend.ingest import fanout, service as ingest_service
from backend.ingest.normalized import (
    NormalizedAttachment,
    NormalizedConversation,
    NormalizedIdentity,
    NormalizedMessage,
    reaction_summary,
)
from backend.media import MediaNotFound
from backend.tasks import spawn
from backend.ws.manager import ws_manager
from backend.serializers import media_url

logger = logging.getLogger(__name__)

DEVICE_NAME = "Mingly"
MAX_OPEN_FLOWS = 4
LINK_URI_TIMEOUT = 90  # JVM start + provisioning request
LINK_TIMEOUT = 600  # the phone has this long to scan the code
POLL_WAIT = 1.0  # continue_auth waits this long for the link to finish before answering "still waiting"
READ_RECEIPT_BATCH = 100  # mark_read acknowledges at most this many incoming messages
NO_HISTORY_NOTE = (
    "Signal only shares messages with a linked device from the moment it is linked, "
    "so earlier conversations stay on your phone."
)
_UNAUTHORIZED = re.compile(r"not registered|does not exist|authorization failed|deviceremoved|unregistered", re.I)
_ASSOCIATED = re.compile(r"Associated with:?\s*(\+\d{6,15})")
_DELIVERY_RANK = {"sending": 0, "sent": 1, "delivered": 2, "read": 3}


@dataclass
class _LinkFlow:
    proc: asyncio.subprocess.Process
    started: float
    uri: Optional[str] = None
    stdout: list = field(default_factory=list)
    stderr: deque = field(default_factory=lambda: deque(maxlen=20))
    readers: list = field(default_factory=list)
    watchdog: Optional[asyncio.Task] = None  # ends ``signal-cli link`` at LINK_TIMEOUT
    expired: bool = False


def _install_progress(st: install.InstallState) -> tuple[str, float]:
    """What a running setup is doing, and how far along it is (0–1), for the
    progress step and the channel list alike."""
    if st.status == "downloading":
        total = st.total or 1
        message = f"Downloading signal-cli and Java ({st.downloaded // 1_000_000} of {total // 1_000_000} MB)…"
        progress = min(st.downloaded / total, 1.0) * 0.9
    elif st.status == "unpacking":
        message, progress = "Unpacking…", 0.93
    else:
        message, progress = "Checking that it runs…", 0.97
    return ("Cancelling…" if st.cancel_requested else message), progress


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        logger.info("Killing signal-cli (pid %s)", proc.pid)
        try:
            proc.kill()
        except ProcessLookupError:
            logger.debug("signal-cli (pid %s) already gone", proc.pid)


def _safe(text: Optional[str]) -> Optional[str]:
    """An error / stderr text for the log: numbers and uuids masked."""
    if text is None:
        return None
    return scrub_line(text) or "<redacted>"


@dataclass
class _Contact:
    aci: Optional[str]
    number: Optional[str]
    name: Optional[str]
    is_contact: bool


def _contact_from(raw: dict) -> Optional[_Contact]:
    aci, number = raw.get("uuid") or None, raw.get("number") or None
    if not aci and not number:
        return None
    given = " ".join(p for p in (raw.get("givenName"), raw.get("familyName")) if p).strip()
    contact_name = raw.get("name") or given or raw.get("nickName") or None
    profile = raw.get("profile") or {}
    profile_name = " ".join(p for p in (profile.get("givenName"), profile.get("familyName")) if p).strip() or None
    return _Contact(aci, number, contact_name or profile_name or raw.get("username"), bool(contact_name))


class SignalConnector(Connector):
    channel = "signal"
    display_name = "Signal"
    multi_account = True
    capabilities = frozenset({
        Capability.SEND, Capability.REPLY, Capability.REACT, Capability.MEDIA_SEND, Capability.READ_RECEIPTS,
    })

    # Supervisor restart delays (seconds); a process that stayed up this long resets the backoff.
    backoff_initial = 2.0
    backoff_max = 300.0
    healthy_after = 60.0
    # Envelope handling: waits before retrying a transient failure, and how
    # long ``stop`` lets the consumer store what is already queued.
    retry_delays: tuple = (0.5, 2.0, 5.0)
    drain_timeout = 15.0

    def __init__(self, account_id: Optional[int] = None) -> None:
        super().__init__(account_id)
        self._flows: OrderedDict[str, _LinkFlow] = OrderedDict()
        # Sign-in flows on the setup steps: flow id -> "setup" | "repair" | "installing"
        self._setup_flows: OrderedDict[str, str] = OrderedDict()
        # The Signal Desktop history import's record (accounts.sync_state_json), once done
        self.desktop_import: Optional[dict] = None
        self._state = "stopped"
        self._error: Optional[str] = None
        self._number: Optional[str] = None
        self._aci: Optional[str] = None
        self._rpc: Optional[JsonRpcProcess] = None
        self._queue: Optional[asyncio.Queue] = None
        self._supervisor: Optional[asyncio.Task] = None
        self._consumer: Optional[asyncio.Task] = None
        self._stopping = False
        self._contacts: dict[str, _Contact] = {}  # by ACI and by number
        self._groups: dict[str, dict] = {}  # group id -> {"name", "members_count", "joined"}
        self._groups_looked_up: set[str] = set()  # unknown group ids already re-listed for
        # Liveness for diagnostics() (monotonic timestamps; no content)
        self._last_envelope_at: Optional[float] = None
        self._envelopes_received = 0
        self._envelopes_stored = 0
        self._envelopes_failed = 0
        self._restarts = 0
        self._last_exit_code: Optional[int] = None

    # -- state -----------------------------------------------------------------


    def history_note(self) -> Optional[str]:
        if self.desktop_import:
            when = str(self.desktop_import.get("at") or "")[:10]
            return (
                f"Messages from before Mingly was linked were imported from Signal Desktop on {when}, as far back "
                "as Signal Desktop had them; anything older stays on your phone."
            )
        return NO_HISTORY_NOTE

    def account_actions(self) -> list[dict]:
        if desktop.detect() is None or desktop_import.state().running:
            return []
        label = "Import again from Signal Desktop" if self.desktop_import else "Import from Signal Desktop"
        return [{"id": "desktop_import", "label": label, "params": {"desktop_import": True}}]

    def is_configured(self) -> bool:
        return self.account_id is not None and (Path(config.DATA_DIR) / "signal" / "data").is_dir()

    def status(self) -> ConnectorStatus:
        return ConnectorStatus(self._state, self._error)

    def diagnostics(self) -> dict[str, Any]:
        try:
            now = time.monotonic()
            rpc = self._rpc
            return {
                "signal_cli_pid": rpc.pid if rpc is not None else None,
                "signal_cli_alive": rpc is not None and rpc.pid is not None and rpc.returncode is None,
                "rpc_pending": rpc.pending_count if rpc is not None else None,
                "rpc_calls": rpc.calls if rpc is not None else None,
                "rpc_errors": rpc.call_errors if rpc is not None else None,
                "last_notification_age_s": (
                    round(now - rpc.last_notification_at, 1)
                    if rpc is not None and rpc.last_notification_at is not None else None
                ),
                "last_envelope_age_s": round(now - self._last_envelope_at, 1) if self._last_envelope_at else None,
                "envelopes_received": self._envelopes_received,
                "envelopes_stored": self._envelopes_stored,
                "envelopes_failed": self._envelopes_failed,
                "queue_size": self._queue.qsize() if self._queue is not None else None,
                "receive_task_running": self._supervisor is not None and not self._supervisor.done(),
                "consumer_task_running": self._consumer is not None and not self._consumer.done(),
                "restarts": self._restarts,
                "last_exit_code": self._last_exit_code,
                "open_flows": len(self._flows) + len(self._setup_flows),
            }
        except Exception as e:
            return {"diagnostics_error": repr(e)}

    async def _set_state(self, state: str, error: Optional[str] = None) -> None:
        if (state, error) == (self._state, self._error):
            return
        log = logger.info if state not in ("error", "unauthorized") else logger.warning
        log("Signal %s state %s -> %s%s", self.account_key, self._state, state, f" ({_safe(error)})" if error else "")
        self._state, self._error = state, error
        await ws_manager.broadcast({
            "type": "connector_status", "channel": self.channel, "account_key": self.account_key,
            "state": state, "error": error,
        })

    @property
    def _self_key(self) -> Optional[str]:
        return self._aci or self._number

    def _is_self(self, addr: Address) -> bool:
        return bool((addr.aci and addr.aci == self._aci) or (addr.number and addr.number == self._number))

    # -- lifecycle ---------------------------------------------------------------

    async def start(self) -> bool:
        generation = self._stop_generation
        async with self._lifecycle():
            return await self._start_locked(generation)

    async def _start_locked(self, generation: int) -> bool:
        """Start under the lifecycle lock; spawns nothing when a stop was
        requested after the start (``generation``) was."""
        if self._stop_generation != generation:
            logger.debug("Signal %s start skipped: stop requested meanwhile", self.account_key)
            return False
        if self._supervisor is not None and not self._supervisor.done():
            logger.debug("Signal %s already running", self.account_key)
            return True
        if self.account_id is None:
            logger.debug("Signal provisional connector not started (no account)")
            return False
        async with AsyncSessionLocal() as db:
            account = await crud.get_account(db, self.account_id)
            self_ident = (
                await crud.get_identity(db, account.self_identity_id)
                if account is not None and account.self_identity_id else None
            )
        if self._stop_generation != generation:
            logger.debug("Signal %s start skipped: stop requested meanwhile", self.account_key)
            return False
        if account is None or not account.external_id:
            logger.info("Signal %s: account row missing or has no number", self.account_key)
            await self._set_state("unauthorized")
            return False
        self._number = account.external_id
        if self_ident is not None and not self_ident.external_id.startswith("+"):
            self._aci = self_ident.external_id
        exe = cli.find_signal_cli()
        if exe is None:
            await self._set_state("error", "Signal support isn't set up on this Mac. Reconnect Signal to set it up.")
            return False
        linked = await cli.list_accounts(exe)
        if self._stop_generation != generation:
            logger.debug("Signal %s start skipped: stop requested meanwhile", self.account_key)
            return False
        if linked is None:
            logger.info("Signal %s: could not list linked accounts; starting anyway", self.account_key)
        if linked is not None and self._number not in linked:
            logger.warning("Signal %s: number not among signal-cli's %d linked account(s)", self.account_key, len(linked))
            await self._set_state("unauthorized", "This device is no longer linked. Link it again from Connections.")
            return False
        aci = cli.account_aci(self._number)
        if aci and aci != self._aci:
            await self._learn_aci(aci)
        self.desktop_import = (await load_sync_state(self.account_id)).get("desktop_import")
        if self._stop_generation != generation:
            logger.debug("Signal %s start skipped: stop requested meanwhile", self.account_key)
            return False

        self._stopping = False
        self._queue = asyncio.Queue()
        await self._set_state("starting")
        self._consumer = spawn(self._consume(self._queue), name=f"signal_consume:{self.account_key}")
        self._supervisor = spawn(self._supervise(exe), name=f"signal_supervise:{self.account_key}")
        logger.info("Signal %s started (aci known=%s)", self.account_key, bool(self._aci))
        return True

    async def stop(self) -> None:
        self._stop_generation += 1
        async with self._lifecycle():
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        logger.info("Signal %s stopping", self.account_key)
        t0 = time.monotonic()
        self._stopping = True
        rpc = self._rpc
        if rpc is not None:
            await rpc.stop()  # no new envelopes; the reader queued every line the child wrote
        supervisor = self._supervisor
        if supervisor is not None and not supervisor.done():
            supervisor.cancel()  # the supervisor stops a child it started meanwhile
            await asyncio.gather(supervisor, return_exceptions=True)
        await self._drain()
        consumer = self._consumer
        if consumer is not None and not consumer.done():
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)
        self._supervisor = self._consumer = None
        self._rpc = None
        await self._set_state("stopped")
        logger.info(
            "Signal %s stopped in %.2fs (envelopes received=%d stored=%d failed=%d)", self.account_key,
            time.monotonic() - t0, self._envelopes_received, self._envelopes_stored, self._envelopes_failed,
        )

    async def _restart(self) -> None:
        logger.info("Signal %s restarting", self.account_key)
        generation = self._stop_generation
        async with self._lifecycle():
            await self._stop_locked()
            await self._start_locked(generation)

    async def _drain(self) -> None:
        """Let the consumer store the envelopes already received."""
        queue, consumer = self._queue, self._consumer
        if queue is None or consumer is None or consumer.done():
            return
        if queue.qsize():
            logger.info("Signal %s: draining %d queued envelope(s)", self.account_key, queue.qsize())
        try:
            await asyncio.wait_for(queue.join(), self.drain_timeout)
        except asyncio.TimeoutError:
            logger.error("Signal %s stopped with %d received envelopes not stored", self.account_key, queue.qsize())

    async def _supervise(self, exe: str) -> None:
        loop = asyncio.get_running_loop()
        delay = self.backoff_initial
        while not self._stopping:
            assert self._number is not None
            rpc = JsonRpcProcess([exe, *cli.config_args(), "-a", self._number, "jsonRpc"], self._on_notification)
            started = loop.time()
            received_before = self._envelopes_received
            try:
                await rpc.start()
            except OSError as e:
                logger.warning("Signal %s: could not spawn signal-cli", self.account_key, exc_info=True)
                error = f"Could not start signal-cli: {e}"
            else:
                logger.info("Signal %s: signal-cli jsonRpc up (pid %s)", self.account_key, rpc.pid)
                self._rpc = rpc
                up: Optional[asyncio.Task] = None
                try:
                    await self._set_state("syncing")
                    up = spawn(self._on_process_up(rpc), name=f"signal_directory:{self.account_key}")
                    code = await rpc.wait()
                except asyncio.CancelledError:  # stop() came while the child was starting
                    logger.info("Signal %s supervisor cancelled (pid %s)", self.account_key, rpc.pid)
                    if up is not None:
                        up.cancel()
                    await rpc.stop()
                    raise
                up.cancel()
                self._rpc = None
                self._last_exit_code = code
                error = rpc.last_error() or f"signal-cli exited with code {code}"
                logger.info(
                    "Signal %s: signal-cli (pid %s) exited %s after %.0fs; %d envelope(s) received, %d RPC call(s), "
                    "%d RPC error(s)", self.account_key, rpc.pid, code, loop.time() - started,
                    self._envelopes_received - received_before, rpc.calls, rpc.call_errors,
                )
            if self._stopping:
                logger.debug("Signal %s supervisor exits (stopping)", self.account_key)
                return
            if _UNAUTHORIZED.search(error):
                logger.warning("Signal %s: signal-cli reports the device unlinked/unregistered", self.account_key)
                await self._set_state("unauthorized", error)
                return
            if loop.time() - started >= self.healthy_after:
                delay = self.backoff_initial
            self._restarts += 1
            logger.warning(
                "signal-cli for %s exited (%s); restart #%d in %.0fs", self.account_key, _safe(error),
                self._restarts, delay,
            )
            await self._set_state("reconnecting", error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.backoff_max)

    async def _on_process_up(self, rpc: JsonRpcProcess) -> None:
        try:
            await self._refresh_directory(rpc)
        except ProcessGone:
            logger.info("Signal %s: signal-cli exited during the directory refresh", self.account_key)
            return
        except Exception:
            logger.warning("Signal contact/group refresh failed for %s", self.account_key, exc_info=True)
        if self._rpc is rpc:
            await self._set_state("ready")
        else:
            logger.debug("Signal %s: directory refreshed for a process no longer current", self.account_key)

    async def sync_now(self) -> None:
        logger.debug("Signal %s: sync requested now (running=%s)", self.account_key, self._rpc is not None)
        if self._rpc is not None:
            await self._refresh_directory(self._rpc)

    async def _on_notification(self, method: str, params: dict) -> None:
        if method == "receive" and self._queue is not None:
            self._last_envelope_at = time.monotonic()
            self._envelopes_received += 1
            self._queue.put_nowait(params)
            logger.debug("Signal %s: envelope queued (queue %d)", self.account_key, self._queue.qsize())
        else:
            logger.debug("Signal %s: notification %s ignored (queue=%s)", self.account_key, method, self._queue is not None)

    async def _consume(self, queue: asyncio.Queue) -> None:
        while True:
            params = await queue.get()
            try:
                await self._handle_with_retry(params)
            finally:
                queue.task_done()

    async def _handle_with_retry(self, params: dict) -> None:
        """Store one envelope; a transient failure is retried, since the
        envelope can't be received again."""
        for delay in (*self.retry_delays, None):
            try:
                await self.handle_receive(params)
                self._envelopes_stored += 1
                return
            except (OperationalError, asyncio.TimeoutError) as e:
                if delay is None:
                    self._envelopes_failed += 1
                    logger.error("Signal envelope for %s dropped after retries: %s", self.account_key, type(e).__name__)
                    return
                logger.warning(
                    "Signal envelope for %s failed (%s); retrying in %.1fs", self.account_key, type(e).__name__, delay,
                )
                await asyncio.sleep(delay)
            except Exception:
                self._envelopes_failed += 1
                logger.exception("Signal envelope handling failed for %s", self.account_key)
                return

    # -- address book --------------------------------------------------------------

    async def _refresh_directory(self, rpc: JsonRpcProcess) -> None:
        """Contacts → identities (phone contact points link people across
        channels); the groups the user is in → group conversations, listed
        before anyone posts (like Telegram's dialogs). Direct conversations
        start with their first message. Titles of stored conversations follow
        the address book."""
        t0 = time.monotonic()
        contacts = [c for c in (_contact_from(r) for r in (await rpc.call("listContacts") or [])
                                if isinstance(r, dict)) if c]
        groups = await rpc.call("listGroups") or []
        self._contacts = {}
        for c in contacts:
            for k in (c.aci, c.number):
                if k:
                    self._contacts[k] = c
        self._set_groups(groups)
        async with AsyncSessionLocal() as db:
            for c in contacts:
                if self._is_self(Address(c.aci, c.number)):
                    continue
                await ingest_service.upsert_identity(db, self.channel, self._identity(Address(c.aci, c.number)))
                if c.name:
                    await db.execute(
                        update(Conversation)
                        .where(Conversation.account_id == self.account_id, Conversation.kind == "direct",
                               Conversation.external_id.in_([k for k in (c.aci, c.number) if k]))
                        .values(title=c.name)
                    )
            created: list[int] = []
            for gid, g in self._groups.items():
                if g["joined"]:
                    known = await crud.get_conversation_by_external(db, self.account_id, gid) is not None
                    conv = await ingest_service.upsert_conversation(db, self.account_id, self.channel, NormalizedConversation(
                        external_id=gid, kind="group", title=g["name"] or "Signal group",
                        members_count=g["members_count"],
                    ))
                    if not known:
                        await db.flush()
                        created.append(conv.id)
                    continue
                # Left or blocked: never listed, but a stored one keeps its history
                values = {k: v for k, v in (("title", g["name"]), ("members_count", g["members_count"])) if v}
                if values:
                    await db.execute(
                        update(Conversation)
                        .where(Conversation.account_id == self.account_id, Conversation.external_id == gid)
                        .values(**values)
                    )
            await db.commit()
        logger.info(
            "Signal %s directory refreshed in %.2fs: %d contact(s), %d group(s) (%d joined), %d new group conversation(s)",
            self.account_key, time.monotonic() - t0, len(contacts), len(self._groups),
            sum(1 for g in self._groups.values() if g["joined"]), len(created),
        )
        if created:
            await ws_manager.broadcast({"type": "conversations_synced", "conversation_ids": created})

    def _set_groups(self, groups: list) -> None:
        self._groups = {
            str(g["id"]): {
                "name": g.get("name") or None,
                "members_count": len(g.get("members") or []) or None,
                "joined": g.get("isMember", True) is not False and not g.get("isBlocked"),
            }
            for g in groups if isinstance(g, dict) and g.get("id")
        }

    def _contact(self, addr: Address) -> Optional[_Contact]:
        return self._contacts.get(addr.aci or "") or self._contacts.get(addr.number or "")

    def _identity(self, addr: Address) -> NormalizedIdentity:
        if self._is_self(addr):
            return self._self_identity()
        c = self._contact(addr)
        number = addr.number or (c.number if c else None)
        return NormalizedIdentity(
            external_id=addr.aci or (c.aci if c else None) or number or "",
            display_name=(c.name if c else None) or addr.name or number,
            phone=number,
            is_contact=c.is_contact if c else None,
        )

    def _self_identity(self) -> NormalizedIdentity:
        return NormalizedIdentity(external_id=self._self_key or "", phone=self._number, is_self=True)

    async def _learn_aci(self, aci: str) -> None:
        """The account's ACI became known: key the self identity by it."""
        logger.info("Signal %s: learned the account's ACI (had one before=%s)", self.account_key, bool(self._aci))
        self._aci = aci
        await self._record_self()

    async def _record_self(self) -> None:
        """Store the self identity (by ACI, else number) as the account owner."""
        if self.account_id is None or self._number is None:
            return
        async with AsyncSessionLocal() as db:
            ident_id = await ingest_service.upsert_identity(db, self.channel, self._self_identity())
            await db.commit()
            await crud.set_account_owner(
                db, self.account_id, external_id=self._number, label=self._number, self_identity_id=ident_id,
            )

    # -- envelopes -----------------------------------------------------------------

    async def handle_receive(self, params: dict) -> None:
        if params.get("exception"):
            exc = params["exception"]
            logger.info(
                "signal-cli could not decrypt a message for %s: %s", self.account_key,
                exc.get("type") if isinstance(exc, dict) else type(exc).__name__,
            )
        envelope = params.get("envelope")
        if not isinstance(envelope, dict):
            logger.debug("Signal %s: receive without an envelope; ignored", self.account_key)
            return
        if (envelope.get("syncMessage") and envelope.get("sourceUuid")
                and envelope.get("sourceNumber") == self._number and envelope["sourceUuid"] != self._aci):
            await self._learn_aci(envelope["sourceUuid"])
        events = parse_envelope(envelope, Address(self._aci, self._number))
        logger.debug(
            "Signal %s: envelope -> %s", self.account_key, [type(e).__name__ for e in events] or "no events",
        )
        for event in events:
            if isinstance(event, MessageEvent):
                await self._on_message(event)
            elif isinstance(event, DeleteEvent):
                await ingest_service.delete_messages(self.account_id, event.conv.external_id, [event.target_external_id])
            elif isinstance(event, ReactionEvent):
                await self._apply_reaction(event.conv.external_id, event.target_external_id,
                                           event.reactor, event.emoji, event.remove)
            elif isinstance(event, ReceiptEvent):
                await self._apply_receipt(event)

    async def _conversation(self, ref: ConvRef) -> NormalizedConversation:
        async with AsyncSessionLocal() as db:
            stored = await crud.get_conversation_by_external(db, self.account_id, ref.external_id)
        stored_title = stored.title if stored is not None else None
        if ref.kind == "group":
            rpc = self._rpc
            if ref.external_id not in self._groups and ref.external_id not in self._groups_looked_up and rpc:
                self._groups_looked_up.add(ref.external_id)  # joined since start: list groups again, once
                logger.info("Signal %s: message in an unknown group; listing groups again", self.account_key)
                try:
                    self._set_groups(await rpc.call("listGroups") or [])
                except (RpcError, asyncio.TimeoutError):  # the message is stored with a fallback title
                    logger.debug("listGroups failed", exc_info=True)
            g = self._groups.get(ref.external_id, {})
            return NormalizedConversation(
                external_id=ref.external_id, kind="group",
                title=g.get("name") or ref.group_name or stored_title or "Signal group",
                members_count=g.get("members_count"),
            )
        peer_addr = ref.peer or Address()
        if self._is_self(peer_addr) or ref.external_id == self._self_key:
            return NormalizedConversation(ref.external_id, "direct", title="Note to Self", peer=self._self_identity())
        peer = self._identity(peer_addr)
        c = self._contact(peer_addr)
        title = (c.name if c else None) or peer_addr.name or stored_title or peer.display_name or "Signal user"
        return NormalizedConversation(ref.external_id, "direct", title=title, peer=peer)

    async def _on_message(self, ev: MessageEvent) -> None:
        conv = await self._conversation(ev.conv)
        meta = dict(ev.meta)
        # Re-delivered or edited: ingest keeps what the event doesn't carry
        # (reactions, an edit's unchanged attachments); the per-reactor map in
        # meta is merged here since the event's meta replaces the stored one.
        async with AsyncSessionLocal() as db:
            stored_conv = await crud.get_conversation_by_external(db, self.account_id, ev.conv.external_id)
            stored = (await crud.get_message_by_external(db, stored_conv.id, ev.external_id)
                      if stored_conv is not None else None)
            if stored is not None:
                old_meta = json.loads(stored.meta_json) if stored.meta_json else {}
                if old_meta.get("signal_reactions"):
                    meta["signal_reactions"] = old_meta["signal_reactions"]
        msg = NormalizedMessage(
            external_id=ev.external_id,
            date=ev.date,
            seq=ev.seq,
            sender=self._self_identity() if ev.is_outgoing else self._identity(ev.sender),
            text=ev.text,
            is_outgoing=ev.is_outgoing,
            is_edited=ev.is_edit or bool(stored is not None and stored.is_edited),
            reply_to_external_id=ev.reply_to_external_id,
            attachments=list(ev.attachments) or None,
            meta=meta,
        )
        res = await ingest_service.ingest(self.account_id, self.channel, conv, [msg], source="realtime")
        logger.debug(
            "Signal %s: message stored in conversation %s (created=%s updated=%s, %d attachment(s), outgoing=%s)",
            self.account_key, res.conversation_id, res.created, res.updated, len(ev.attachments), ev.is_outgoing,
        )
        if res.updated:
            async with AsyncSessionLocal() as db:
                updated = await crud.get_messages_by_ids(db, res.updated)
            for mid in res.updated:
                await fanout.message_edited(res.conversation_id, updated[mid], text_changed=ev.is_edit)

    async def _apply_reaction(
        self, conv_external_id: str, target_external_id: str, reactor: Address, emoji: Optional[str], remove: bool,
    ) -> None:
        mine = self._is_self(reactor)
        reactor_key = self._self_key if mine else reactor.key
        if not reactor_key:
            logger.debug("Signal %s: reaction without a reactor key; ignored", self.account_key)
            return
        async with AsyncSessionLocal() as db:
            conv = await crud.get_conversation_by_external(db, self.account_id, conv_external_id)
            msg = await crud.get_message_by_external(db, conv.id, target_external_id) if conv is not None else None
            if msg is None:
                logger.debug("Signal %s: reaction to a message not stored; ignored", self.account_key)
                return
            meta = json.loads(msg.meta_json) if msg.meta_json else {}
            by_reactor = dict(meta.get("signal_reactions") or {})
            if remove or not emoji:
                by_reactor.pop(reactor_key, None)
            else:
                by_reactor[reactor_key] = emoji
            if by_reactor:
                meta["signal_reactions"] = by_reactor
            else:
                meta.pop("signal_reactions", None)
            msg.meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
            msg.reactions_json = reaction_summary(by_reactor)
            if mine:
                msg.my_reaction = None if remove else emoji
            await db.commit()
            await db.refresh(msg)
            conversation_id = conv.id
        await fanout.message_edited(conversation_id, msg, text_changed=False)

    async def _apply_receipt(self, ev: ReceiptEvent) -> None:
        keys = [k for k in (self._aci, self._number) if k]
        ext_ids = [message_key(k, ts) for k in keys for ts in ev.timestamps]
        if not ext_ids:
            return
        rank = _DELIVERY_RANK[ev.state]
        async with AsyncSessionLocal() as db:
            msgs = list((await db.execute(
                select(Message).join(Conversation, Conversation.id == Message.conversation_id)
                .where(Conversation.account_id == self.account_id, Message.is_outgoing == True,  # noqa: E712
                       Message.external_id.in_(ext_ids))
            )).scalars().all())
            changed = [m for m in msgs if _DELIVERY_RANK.get(m.delivery_state or "", -1) < rank]
            for m in changed:
                m.delivery_state = ev.state
            await db.commit()
            logger.debug(
                "Signal %s: %s receipt for %d timestamp(s): %d stored, %d advanced", self.account_key, ev.state,
                len(ev.timestamps), len(msgs), len(changed),
            )
            for m in changed:
                await db.refresh(m)
        for m in changed:
            await fanout.message_edited(m.conversation_id, m, text_changed=False)

    # -- outgoing ------------------------------------------------------------------

    def _require_rpc(self) -> JsonRpcProcess:
        if self._rpc is None or self._self_key is None:
            raise RuntimeError("Signal is not connected")
        return self._rpc

    def _target(self, conversation: Any) -> dict:
        if conversation.kind == "group":
            return {"groupId": conversation.external_id}
        recipient = self._number if conversation.external_id == self._self_key else conversation.external_id
        return {"recipient": [recipient]}

    async def send(self, conversation: Any, draft: OutgoingMessage) -> list[int]:
        rpc = self._require_rpc()
        if not draft.text and not draft.files:
            raise ValueError("Nothing to send")
        params = self._target(conversation)
        if draft.text:
            params["message"] = draft.text
        if draft.files:
            params["attachments"] = [f.path for f in draft.files]
        reply_ext = None
        if draft.reply_to_message_id is not None:
            async with AsyncSessionLocal() as db:
                quoted = await crud.get_message(db, draft.reply_to_message_id)
            if quoted is not None and quoted.conversation_id == conversation.id:
                author, ts = split_message_key(quoted.external_id)
                params.update(quoteTimestamp=ts, quoteAuthor=author, quoteMessage=quoted.text or "")
                reply_ext = quoted.external_id
        result = await rpc.call("send", params) or {}
        results = result.get("results") or []
        logger.info(
            "Signal %s: send to conversation %s (%s, %d file(s), reply=%s) -> %s", self.account_key, conversation.id,
            conversation.kind, len(draft.files), reply_ext is not None,
            sorted({str(r.get("type")) for r in results if isinstance(r, dict)}),
        )
        if results and not any(r.get("type") == "SUCCESS" for r in results if isinstance(r, dict)):
            raise RuntimeError(f"Signal could not deliver the message ({results[0].get('type', 'failed')})")
        ts = int(result["timestamp"])

        attachments = []
        for f in draft.files:
            mime = f.mime_type or mimetypes.guess_type(f.filename)[0]
            size = os.path.getsize(f.path) if os.path.exists(f.path) else None
            attachments.append(NormalizedAttachment(attachment_kind(mime), f.filename, mime, size))
        msg = NormalizedMessage(
            external_id=message_key(self._self_key, ts), date=utc(ts), seq=ts, sender=self._self_identity(),
            text=draft.text or None, is_outgoing=True, reply_to_external_id=reply_ext, attachments=attachments,
        )
        conv = NormalizedConversation(conversation.external_id, conversation.kind, title=conversation.title)
        res = await ingest_service.ingest(self.account_id, self.channel, conv, [msg], source="realtime")
        ids = res.created + res.updated
        if draft.files and ids:
            await self._keep_sent_files(res.conversation_id, ids[0], draft)
        return ids

    async def _keep_sent_files(self, conversation_id: int, message_id: int, draft: OutgoingMessage) -> None:
        """signal-cli doesn't keep what it sent: copy the files into media/
        now, while the caller's temp files still exist."""

        async with AsyncSessionLocal() as db:
            atts = list((await db.execute(
                select(MessageAttachment).where(MessageAttachment.message_id == message_id)
                .order_by(MessageAttachment.position)
            )).scalars().all())
        for att, f in zip(atts, draft.files):
            rel = self._media_rel(conversation_id, att.id, extension_for(f.filename, att.mime_type))
            try:
                await asyncio.to_thread(_copy_atomic, Path(f.path), Path(config.DATA_DIR) / rel)
            except OSError:
                logger.warning("Could not keep sent Signal file for attachment %s", att.id, exc_info=True)
                continue
            async with AsyncSessionLocal() as db:
                await crud.set_attachment_local_path(db, att.id, rel)
            await ws_manager.broadcast({
                "type": "media_ready", "conversation_id": conversation_id, "message_id": message_id,
                "attachment_id": att.id, "kind": att.kind, "url": media_url(rel),
            })

    async def react(self, conversation: Any, message: Any, emoji: Optional[str]) -> None:
        """Set (or with ``emoji=None`` remove) the user's reaction."""
        rpc = self._require_rpc()
        previous = message.my_reaction
        if emoji is None and not previous:
            return
        author, ts = split_message_key(message.external_id)
        params = self._target(conversation)
        params.update(emoji=emoji or previous, targetAuthor=author, targetTimestamp=ts, remove=emoji is None)
        logger.info("Signal %s: reaction on message %s (remove=%s)", self.account_key, message.id, emoji is None)
        await rpc.call("sendReaction", params)
        await self._apply_reaction(conversation.external_id, message.external_id,
                                   Address(self._aci, self._number), emoji, emoji is None)

    async def mark_read(self, conversation: Any) -> None:
        """Send read receipts for incoming messages not yet acknowledged
        (the newest ``READ_RECEIPT_BATCH``), one ``sendReceipt`` per sender.
        The acknowledged position is kept per conversation in
        ``accounts.sync_state_json`` so a message is receipted once."""
        rpc = self._rpc
        if rpc is None:
            logger.debug("Signal %s: mark_read skipped (not running)", self.account_key)
            return
        async with AsyncSessionLocal() as db:
            account = await crud.get_account(db, self.account_id)
            state = json.loads(account.sync_state_json) if account and account.sync_state_json else {}
            read_through = (state.get("read_through") or {}).get(conversation.external_id, 0)
            msgs = list((await db.execute(
                select(Message).where(Message.conversation_id == conversation.id,
                                      Message.is_outgoing == False,  # noqa: E712
                                      Message.seq > read_through)
                .order_by(Message.seq.desc()).limit(READ_RECEIPT_BATCH)
            )).scalars().all())
        if not msgs:
            return
        by_sender: dict[str, list[int]] = {}
        for m in msgs:
            author, ts = split_message_key(m.external_id)
            by_sender.setdefault(author, []).append(ts)
        logger.debug(
            "Signal %s: read receipts for conversation %s: %d message(s), %d sender(s)", self.account_key,
            conversation.id, len(msgs), len(by_sender),
        )
        for author, stamps in by_sender.items():
            await rpc.call("sendReceipt", {"recipient": [author], "targetTimestamp": sorted(stamps), "type": "read"})
        async with AsyncSessionLocal() as db:
            account = await crud.get_account(db, self.account_id)
            if account is None:
                logger.info("Signal %s: account gone while marking read", self.account_key)
                return
            state = json.loads(account.sync_state_json) if account.sync_state_json else {}
            marks = state.setdefault("read_through", {})
            marks[conversation.external_id] = max(marks.get(conversation.external_id, 0), msgs[0].seq)
            account.sync_state_json = json.dumps(state)
            await db.commit()

    # -- attachments ---------------------------------------------------------------

    @staticmethod
    def _media_rel(conversation_id: int, attachment_id: int, ext: str) -> str:
        return f"media/{conversation_id}/{attachment_id}{ext}"

    async def fetch_attachment(self, attachment: Any, message: Any, conversation: Any) -> str:

        ref = attachment.external_ref
        if not ref or Path(ref).name != ref or ref in (".", ".."):
            logger.info("Signal attachment %s has no usable reference", attachment.id)
            raise MediaNotFound("This Signal attachment can't be downloaded")
        src = cli.attachments_dir() / ref
        if not src.is_file():
            logger.info("Signal attachment %s is no longer in signal-cli's storage", attachment.id)
            raise MediaNotFound("The attachment is no longer in signal-cli's storage")
        rel = self._media_rel(conversation.id, attachment.id, extension_for(attachment.filename, attachment.mime_type))
        await asyncio.to_thread(_copy_atomic, src, Path(config.DATA_DIR) / rel)
        async with AsyncSessionLocal() as db:
            await crud.set_attachment_local_path(db, attachment.id, rel)
        logger.debug("Signal attachment %s copied to media", attachment.id)
        return rel

    # -- sign-in (device linking) ------------------------------------------------------

    def _qr_step(self, flow_id: str, flow: _LinkFlow) -> AuthStep:
        return AuthStep(
            flow_id, "qr", title="Link Signal",
            message="On your phone open Signal → Settings → Linked devices → Link new device, and scan this code.",
            qr_payload=flow.uri, poll=True,
        )

    def _error_step(self, flow_id: str, message: str, title: str = "Signal") -> AuthStep:
        return AuthStep(flow_id, "error", title=title, message=message)

    def _drop_flow(self, flow_id: str) -> None:
        flow = self._flows.pop(flow_id, None)
        if flow is not None:
            logger.info("Signal link flow %s dropped (pid %s)", flow_id, flow.proc.pid)
            _kill(flow.proc)
            if flow.watchdog is not None:
                flow.watchdog.cancel()

    async def abandon_flow(self, flow_id: str, *, stop: bool = False) -> None:
        self._drop_flow(flow_id)
        phase = self._setup_flows.pop(flow_id, None)
        logger.info("Signal flow %s abandoned (phase=%s, stop=%s)", flow_id, phase, stop)
        if stop and phase == "installing":
            install.cancel()
        if stop and phase == "desktop_importing":
            desktop_import.cancel()

    async def close_flows(self) -> None:
        if self._flows or self._setup_flows:
            logger.info(
                "Signal %s: closing %d link flow(s), %d setup flow(s)", self.account_key, len(self._flows),
                len(self._setup_flows),
            )
        for flow_id in list(self._flows):
            self._drop_flow(flow_id)
        self._setup_flows.clear()

    async def _expire_link(self, flow: _LinkFlow) -> None:
        """End ``signal-cli link`` once the code expired, whether or not the
        sign-in dialog is still polling (an abandoned one isn't)."""
        remaining = LINK_TIMEOUT - (time.monotonic() - flow.started)
        try:
            await asyncio.wait_for(asyncio.shield(flow.proc.wait()), max(remaining, 0.0))
        except asyncio.TimeoutError:
            logger.info("Signal link code expired after %ds (pid %s)", LINK_TIMEOUT, flow.proc.pid)
            flow.expired = True
            _kill(flow.proc)

    # -- setup (app-managed signal-cli, see install.py) -------------------------

    def _setup_step(self, flow_id: str, missing: cli.SignalCliMissing) -> AuthStep:
        self._setup_flows[flow_id] = "repair" if missing.broken else "setup"
        logger.info("Signal flow %s: signal-cli %s; offering setup", flow_id, "broken" if missing.broken else "missing")
        while len(self._setup_flows) > MAX_OPEN_FLOWS:
            evicted, _ = self._setup_flows.popitem(last=False)
            logger.info("Signal setup flow %s evicted (over %d)", evicted, MAX_OPEN_FLOWS)
        try:
            size_mb = round(install.download_size() / 1_000_000)
        except install.InstallError as e:
            logger.warning("Signal flow %s: setup unavailable on this Mac (%s)", flow_id, e)
            return self._error_step(flow_id, str(e))
        intro = (
            f"{missing} " if missing.broken else ""
        ) + (
            "Mingly connects to Signal through signal-cli, an open-source Signal client, "
            "which runs on Java. Both are downloaded once from their official releases "
            f"(about {size_mb} MB) and checked before use."
        )
        return AuthStep(
            flow_id, "fields",
            title="Repair Signal support" if missing.broken else "Set up Signal support",
            message=intro, submit_label="Repair" if missing.broken else "Set up",
        )

    def _install_step(self, flow_id: str) -> AuthStep:
        self._setup_flows[flow_id] = "installing"
        st = install.state()
        message, progress = _install_progress(st)
        if st.cancel_requested:
            return AuthStep(flow_id, "progress", title="Setting up Signal support", message=message,
                            progress=progress, poll=True)
        return AuthStep(
            flow_id, "progress", title="Setting up Signal support",
            message=message + "\nYou can leave this screen; setup continues in the background.",
            progress=progress, poll=True, stop_label="Cancel setup",
        )

    @classmethod
    def setup_status(cls) -> Optional[SetupStatus]:
        st = install.state()
        if st.running:
            message, progress = _install_progress(st)
            return SetupStatus("cancelling" if st.cancel_requested else "running", progress=progress, message=message)
        if st.status == "done":
            return SetupStatus("ready", message="Ready to link")
        if st.status == "error":
            return SetupStatus("failed", message=st.error)
        return None

    async def _continue_setup(self, flow_id: str) -> AuthStep:
        phase = self._setup_flows[flow_id]
        st = install.state()
        if not st.running and (phase == "repair" or (phase == "setup" and install.installed() is None)):
            logger.info("Signal flow %s: starting signal-cli setup (%s)", flow_id, phase)
            st = install.start()
        if st.running:
            return self._install_step(flow_id)
        self._setup_flows.pop(flow_id, None)
        logger.info("Signal flow %s: setup phase over (status=%s)", flow_id, st.status)
        if st.status == "error":
            return self._error_step(flow_id, f"Setting up Signal support failed: {st.error}", title="Signal setup failed")
        return await self._begin_link(flow_id)

    async def begin_auth(self, params: dict[str, Any]) -> AuthStep:
        flow_id = secrets.token_urlsafe(12)
        logger.info(
            "Signal sign-in flow %s begun for %s (desktop_import=%s, setup running=%s)", flow_id, self.account_key,
            bool(params.get("desktop_import")), install.state().running,
        )
        if params.get("desktop_import"):
            if desktop_import.state().running:
                return self._desktop_progress_step(flow_id)
            return await self._desktop_offer_step(flow_id)
        if install.state().running:
            return self._install_step(flow_id)
        return await self._begin_link(flow_id)

    async def _begin_link(self, flow_id: str) -> AuthStep:
        try:
            exe, _version = await cli.check_installed()
        except cli.SignalCliMissing as e:
            return self._setup_step(flow_id, e)
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, *cli.config_args(), "link", "-n", DEVICE_NAME,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=cli.child_env(),
            )
        except OSError as e:
            logger.warning("Signal flow %s: could not spawn signal-cli link", flow_id, exc_info=True)
            return self._error_step(flow_id, f"Could not start signal-cli: {e}")
        logger.info("Signal flow %s: signal-cli link spawned (pid %s)", flow_id, proc.pid)
        flow = _LinkFlow(proc, time.monotonic())
        got_uri = asyncio.Event()

        async def read_stdout() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                flow.stdout.append(line)
                if flow.uri is None and (line.startswith("sgnl://") or line.startswith("tsdevice:")):
                    flow.uri = line
                    got_uri.set()

        async def read_stderr() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                flow.stderr.append(raw.decode(errors="replace").rstrip())

        flow.readers = [spawn(read_stdout(), name="signal_link_stdout"), spawn(read_stderr(), name="signal_link_stderr")]
        uri_wait = asyncio.ensure_future(got_uri.wait())
        exited = asyncio.ensure_future(proc.wait())
        await asyncio.wait({uri_wait, exited}, timeout=LINK_URI_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        uri_wait.cancel()
        exited.cancel()
        if flow.uri is None:
            if proc.returncode is None:
                proc.kill()
            await asyncio.gather(*flow.readers, return_exceptions=True)
            detail = next((ln for ln in reversed(flow.stderr) if ln.strip()), None) or "no link code received"
            logger.warning(
                "Signal flow %s: no link URI (pid %s exit %s): %s", flow_id, proc.pid, proc.returncode, _safe(detail),
            )
            return self._error_step(flow_id, f"signal-cli could not start linking: {detail}")
        logger.info("Signal flow %s: link code ready after %.1fs", flow_id, time.monotonic() - flow.started)
        self._flows[flow_id] = flow
        flow.watchdog = spawn(self._expire_link(flow), name="signal_link_watchdog")
        while len(self._flows) > MAX_OPEN_FLOWS:
            logger.info("Signal: evicting oldest link flow (over %d)", MAX_OPEN_FLOWS)
            self._drop_flow(next(iter(self._flows)))
        return self._qr_step(flow_id, flow)

    async def continue_auth(self, flow_id: str, data: dict[str, Any]) -> AuthStep:
        if self._setup_flows.get(flow_id) in ("desktop_offer", "desktop_importing"):
            return await self._continue_desktop_import(flow_id)
        if flow_id in self._setup_flows:
            return await self._continue_setup(flow_id)
        flow = self._flows.get(flow_id)
        if flow is None:
            logger.info("Signal sign-in flow %s unknown/expired", flow_id)
            raise AuthFlowError("Unknown or expired sign-in flow")
        if flow.expired:
            logger.info("Signal flow %s: link code expired", flow_id)
            self._drop_flow(flow_id)
            return self._error_step(flow_id, "The link code expired. Start again to get a new one.")
        if flow.proc.returncode is None:
            try:
                await asyncio.wait_for(asyncio.shield(flow.proc.wait()), POLL_WAIT)
            except asyncio.TimeoutError:
                if time.monotonic() - flow.started > LINK_TIMEOUT:
                    logger.info("Signal flow %s: link timed out", flow_id)
                    self._drop_flow(flow_id)
                    return self._error_step(flow_id, "The link code expired. Start again to get a new one.")
                return self._qr_step(flow_id, flow)
        self._flows.pop(flow_id, None)
        await asyncio.gather(*flow.readers, return_exceptions=True)
        logger.info("Signal flow %s: signal-cli link exited %s", flow_id, flow.proc.returncode)
        if flow.proc.returncode != 0:
            detail = next((ln for ln in reversed(flow.stderr) if ln.strip()), None) or f"exit code {flow.proc.returncode}"
            logger.warning("Signal flow %s: linking failed: %s", flow_id, _safe(detail))
            return self._error_step(flow_id, f"Linking failed: {detail}")
        number = None
        for line in flow.stdout:
            m = _ASSOCIATED.search(line)
            if m:
                number = m.group(1)
        if number is None:
            logger.info("Signal flow %s: link output named no number; asking signal-cli", flow_id)
            number = await self._newly_linked_number()
        if number is None:
            logger.warning("Signal flow %s: linked but the number could not be determined", flow_id)
            return self._error_step(flow_id, "Linked, but signal-cli did not report the phone number.")
        return await self._finish_link(flow_id, number)

    async def _newly_linked_number(self) -> Optional[str]:
        exe = cli.find_signal_cli()
        numbers = await cli.list_accounts(exe) if exe else None
        if not numbers:
            return None
        async with AsyncSessionLocal() as db:
            known = {a.external_id for a in await crud.get_accounts(db, self.channel)}
        fresh = [n for n in numbers if n not in known]
        return fresh[0] if len(fresh) == 1 else (numbers[0] if len(numbers) == 1 else None)

    async def _finish_link(self, flow_id: str, number: str) -> AuthStep:
        was_registered = self.account_id is not None
        async with AsyncSessionLocal() as db:
            existing = (await db.execute(
                select(Account).where(Account.channel == self.channel, Account.external_id == number)
            )).scalar_one_or_none()
            if existing is not None and existing.id != self.account_id:
                logger.info("Signal flow %s: number already connected as account %s", flow_id, existing.id)
                return self._error_step(flow_id, f"{number} is already connected.")
            if self.account_id is None:
                account = Account(channel=self.channel, external_id=number, label=number)
                db.add(account)
                await db.commit()
                self.account_id = account.id
        self._number = number
        self._aci = cli.account_aci(number)
        await self._record_self()
        logger.info(
            "Signal flow %s: linked account %s (re-link=%s, aci known=%s)", flow_id, self.account_id, was_registered,
            bool(self._aci),
        )
        if was_registered:  # re-linked an account the manager already runs
            spawn(self._restart(), name=f"signal_restart:{self.account_key}")
        if desktop.detect() is not None:
            return await self._desktop_offer_step(flow_id, linked=number)
        return AuthStep(flow_id, "done", title="Signal linked", message=f"Linked {number}. {NO_HISTORY_NOTE}")

    # -- Signal Desktop history import (desktop_import.py) ----------------------

    async def _desktop_offer_step(self, flow_id: str, linked: Optional[str] = None) -> AuthStep:
        install_ = desktop.detect()
        if install_ is None:
            return self._error_step(flow_id, "Signal Desktop isn't installed on this Mac.")
        self._setup_flows[flow_id] = "desktop_offer"
        size_mb = round(await asyncio.to_thread(install_.attachments_size) / 1_000_000)
        intro = (f"Linked {linked}. Signal only sends Mingly new messages, but Signal Desktop on this Mac "
                 "has your earlier history.\n\n" if linked else "")
        return AuthStep(
            flow_id, "fields",
            title="Signal linked" if linked else "Import from Signal Desktop",
            message=intro + "\n".join((
                "• Imports conversations, messages, reactions and attachments",
                f"• Copies about {size_mb:,} MB of attachments into Mingly",
                "• Only reads Signal Desktop's data, never changes it",
                "• macOS will ask to allow access to \"Signal Safe Storage\" (Signal Desktop's key)",
            )),
            submit_label="Import history",
            cancel_label="Skip" if linked else None,
        )

    def _desktop_progress_step(self, flow_id: str) -> AuthStep:
        self._setup_flows[flow_id] = "desktop_importing"
        st = desktop_import.state()
        if st.messages_total:
            message = (f"{st.stage}\n{st.conversations_done} of {st.conversations_total} conversations · "
                       f"{st.messages_done:,} of {st.messages_total:,} messages · {st.files:,} files")
        else:
            message = st.stage
        if st.cancel_requested:
            return AuthStep(flow_id, "progress", title="Importing from Signal Desktop", message="Stopping…",
                            progress=st.progress, poll=True)
        return AuthStep(
            flow_id, "progress", title="Importing from Signal Desktop",
            message=message + "\nYou can leave this screen; the import continues in the background.",
            progress=st.progress, poll=True, stop_label="Stop import",
        )

    async def _continue_desktop_import(self, flow_id: str) -> AuthStep:
        st = desktop_import.state()
        if self._setup_flows.get(flow_id) == "desktop_offer" and not st.running:
            logger.info("Signal flow %s: starting the Signal Desktop import for %s", flow_id, self.account_key)
            st = desktop_import.start(self)
        if st.running:
            return self._desktop_progress_step(flow_id)
        self._setup_flows.pop(flow_id, None)
        logger.info("Signal flow %s: desktop import over (status=%s)", flow_id, st.status)
        if st.status == "error":
            return self._error_step(flow_id, st.error or "The import failed", title="Signal Desktop import failed")
        if st.status == "cancelled":
            return AuthStep(flow_id, "done", title="Import stopped",
                            message=f"Stopped after {st.messages_imported:,} messages; run it again any time to finish.")
        skipped = f" {st.files_skipped:,} attachments Signal Desktop no longer had were skipped." if st.files_skipped else ""
        return AuthStep(
            flow_id, "done", title="Signal history imported",
            message=(f"Imported {st.messages_imported:,} messages in {st.conversations_done} conversations and "
                     f"{st.files:,} attachments from Signal Desktop.{skipped}"),
        )

    async def logout(self) -> None:
        """Stop, unlink this device and delete its local Signal data."""
        logger.info("Signal %s signing out (unregister + delete local data)", self.account_key)
        await self.stop()
        exe = cli.find_signal_cli()
        if exe and self._number:
            base = [*cli.config_args(), "-a", self._number]
            for args in (["unregister"], ["deleteLocalAccountData", "--ignore-registered"]):
                try:
                    res = await cli.run(exe, *base, *args)
                    if res.returncode != 0:
                        logger.warning(
                            "signal-cli %s failed (exit %s): %s", args[0], res.returncode,
                            _safe(res.stderr.strip()[-300:]),
                        )
                    else:
                        logger.info("signal-cli %s ok for %s", args[0], self.account_key)
                except (OSError, asyncio.TimeoutError):
                    logger.warning("signal-cli %s failed", args[0], exc_info=True)
        await self._set_state("unauthorized")


def _copy_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
