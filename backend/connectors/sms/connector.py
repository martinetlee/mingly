"""SMS / iMessage as a read-only ``Connector`` over macOS Messages' database.

Messages on a Mac signed in to the user's Apple ID keeps every iMessage (and,
with Text Message Forwarding, every SMS) in ``~/Library/Messages/chat.db``.
Mingly reads it in place, read-only, which requires Full Disk Access.

Connecting checks the database can be read and creates the one ``accounts``
row (``channel="sms"``). At runtime the last ``sms_backfill_days`` (pref,
default 90) are imported once, then new rows (ROWID above the last one seen,
kept in ``accounts.sync_state_json``) are polled every ``poll_interval``
seconds and ingested as live messages. Tapbacks become reactions on their
target message, ``thread_originator_guid`` a reply, group events (rename,
member added / removed, left) service messages. Edits made after a message
was imported are not picked up (they change rows instead of adding them).

Sending is not supported (Messages has no API for it; AppleScript later).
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
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import phonenumbers
from sqlalchemy import select, update

from backend import config
from backend.connectors.base import AuthFlowError, AuthStep, Capability, Connector, ConnectorStatus
from backend.connectors.sms import chatdb
from backend.connectors.sms.chatdb import Batch, ChatDbUnavailable, RawAttachment, RawChat, RawMessage
from backend.db import crud
from backend.db.database import AsyncSessionLocal
from backend.db.models import Message, MessageAttachment
from backend.ingest import fanout
from backend.ingest import service as ingest_service
from backend.ingest.normalized import (
    NormalizedAttachment, NormalizedConversation, NormalizedIdentity, NormalizedMessage,
    reaction_summary,
)
from backend.media import MediaNotFound
from backend.tasks import spawn
from backend.ws.manager import ws_manager

logger = logging.getLogger(__name__)

CHANNEL = "sms"
ACCOUNT_EXTERNAL_ID = "local"
ACCOUNT_LABEL = "Messages on this Mac"
DEFAULT_BACKFILL_DAYS = 90
CHUNK = 1000  # messages read from chat.db per batch
# A message older than this when the poll first sees it (the app was closed)
# is stored quietly instead of notifying like a live one.
REALTIME_MAX_AGE = timedelta(hours=1)
GROUP_STYLE = 43
SELF_KEY = "me"  # reactor key of the user's own tapbacks
# iPhone photos are HEIC, which browsers can't show: converted to JPEG on fetch.
HEIC_MIMES = ("image/heic", "image/heif")
HEIC_EXTS = (".heic", ".heif")
SIPS_TIMEOUT = 60.0

TAPBACKS = {0: "❤️", 1: "👍", 2: "👎", 3: "😂", 4: "‼️", 5: "❓"}
_CUSTOM_EMOJI = 6  # iOS 17+: any emoji, in ``associated_message_emoji``
_ATTACHMENT_FILLER = "￼"  # where an attachment sits in the text
_EXT = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_LOCALE_REGION = re.compile(r"^[a-z]{2,3}[_-]([A-Z]{2})\b")

FDA_HELP = (
    "Mingly reads your Messages history from this Mac, which macOS only allows with Full Disk Access. "
    "Open System Settings → Privacy & Security → Full Disk Access, add Mingly and turn it on "
    "(when running Mingly from source, add the Terminal or editor app that starts it instead), "
    "then quit and reopen Mingly and connect again."
)
DONE_MESSAGE = (
    "Mingly now reads your iMessage and SMS conversations from Messages on this Mac (the last {days} days, "
    "then new messages as they arrive). This connection is read-only: replying from Mingly isn't supported "
    "yet, so answer in Messages."
)


def backfill_days() -> int:
    from backend.prefs import get_pref
    try:
        days = int(get_pref("sms_backfill_days", DEFAULT_BACKFILL_DAYS))
    except (TypeError, ValueError):
        logger.warning("Pref sms_backfill_days is not a number; using %d", DEFAULT_BACKFILL_DAYS)
        days = DEFAULT_BACKFILL_DAYS
    return max(1, min(days, 3650))


# -- translation (pure) ---------------------------------------------------------------

def _default_region() -> Optional[str]:
    """Country for national-format numbers (``0912 345 678``) from the locale."""
    for var in ("LC_ALL", "LC_CTYPE", "LANG"):
        m = _LOCALE_REGION.match(os.environ.get(var) or "")
        if m:
            return m.group(1)
    return None


def normalize_handle(raw: str) -> tuple[str, Optional[str]]:
    """``(external_id, e164 phone or None)`` of a Messages handle: E.164 for
    phone numbers, lowercased email, else the handle as is (short codes)."""
    handle = raw.strip()
    if "@" in handle:
        return handle.lower(), None
    phone = None
    if handle.startswith("+") or handle.startswith("00"):
        phone = crud.normalize_phone(handle)
    elif re.fullmatch(r"[\d\s().\-]{7,}", handle):
        region = _default_region()
        phone = crud.normalize_phone(handle, region) if region else None
    return (phone, phone) if phone else (handle.lower(), None)


def handle_identity(raw: str) -> NormalizedIdentity:
    external_id, phone = normalize_handle(raw)
    display = raw.strip()
    if phone:
        display = phonenumbers.format_number(phonenumbers.parse(phone), phonenumbers.PhoneNumberFormat.INTERNATIONAL)
    return NormalizedIdentity(external_id=external_id, display_name=display, phone=phone)


def self_identity(own_handle: Optional[str] = None) -> NormalizedIdentity:
    phone = normalize_handle(own_handle)[1] if own_handle else None
    return NormalizedIdentity(external_id=SELF_KEY, display_name="Me", phone=phone, is_self=True)


def to_conversation(chat: RawChat) -> NormalizedConversation:
    members = [handle_identity(h) for h in chat.members]
    if chat.style == GROUP_STYLE or len(members) > 1:
        names = ", ".join(m.display_name or m.external_id for m in members[:3])
        if len(members) > 3:
            names += f" +{len(members) - 3}"
        return NormalizedConversation(
            chat.guid, "group", title=chat.display_name or names or "Group conversation",
            members_count=len(members) + 1,
        )
    peer = members[0] if members else handle_identity(chat.chat_identifier or chat.guid)
    return NormalizedConversation(chat.guid, "direct", title=chat.display_name or peer.display_name, peer=peer)


def _clean(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    text = text.replace(_ATTACHMENT_FILLER, "").strip()
    return text or None


def attachment_kind(mime: Optional[str], name: Optional[str]) -> str:
    mime = (mime or "").lower()
    if mime == "image/gif":
        return "gif"
    if mime.startswith("image/"):
        return "photo"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        # Audio messages recorded in Messages are .caf files.
        return "voice" if (name or "").lower().endswith(".caf") else "audio"
    return "document"


def extension_for(name: Optional[str], mime: Optional[str]) -> str:
    m = _EXT.search(name or "")
    if m:
        return m.group(0).lower()
    return (mimetypes.guess_extension(mime) if mime else None) or ""


def _attachments(raws: list[RawAttachment]) -> list[NormalizedAttachment]:
    out = []
    for a in raws:
        name = a.transfer_name or (os.path.basename(a.filename) if a.filename else None)
        if name and name.endswith(".pluginPayloadAttachment"):  # link-preview data, not a file
            continue
        mime = a.mime_type or (mimetypes.guess_type(name)[0] if name else None)
        out.append(NormalizedAttachment(
            attachment_kind(mime, name), filename=name, mime_type=mime, size=a.total_bytes,
            external_ref=a.filename or None,
        ))
    return out


def _actor(raw: RawMessage) -> str:
    if raw.is_from_me:
        return "You"
    return handle_identity(raw.handle).display_name if raw.handle else "Someone"


def service_text(raw: RawMessage) -> Optional[str]:
    """Text of a group event, None for events not worth showing."""
    actor = _actor(raw)
    other = handle_identity(raw.other_handle).display_name if raw.other_handle else "someone"
    if raw.item_type == 1:
        return f"{actor} {'removed' if raw.group_action_type == 1 else 'added'} {other}"
    if raw.item_type == 2:
        return f"{actor} named the conversation “{raw.group_title}”" if raw.group_title else \
            f"{actor} removed the conversation name"
    if raw.item_type == 3:
        if raw.group_action_type == 0:
            return f"{actor} left the conversation"
        return f"{actor} changed the group photo" if raw.group_action_type == 1 else f"{actor} removed the group photo"
    return None  # location sharing, kept audio, … — not conversation content


def strip_part(guid: str) -> str:
    """``p:0/<guid>`` / ``bp:<guid>`` (a part of a message) → ``<guid>``."""
    if guid.startswith("p:") and "/" in guid:
        return guid.split("/", 1)[1]
    if guid.startswith("bp:"):
        return guid[3:]
    return guid


@dataclass
class Reaction:
    target_guid: str
    reactor: str  # SELF_KEY or the reactor's identity external_id
    emoji: str
    remove: bool


def reaction_of(raw: RawMessage) -> Optional[Reaction]:
    t = raw.associated_type
    if 2000 <= t < 2100:
        kind, remove = t - 2000, False
    elif 3000 <= t < 3100:
        kind, remove = t - 3000, True
    else:
        return None
    emoji = raw.associated_emoji if kind == _CUSTOM_EMOJI else TAPBACKS.get(kind)
    if not emoji or not raw.associated_guid:
        return None
    reactor = SELF_KEY if raw.is_from_me else (normalize_handle(raw.handle)[0] if raw.handle else None)
    if reactor is None:
        return None
    return Reaction(strip_part(raw.associated_guid), reactor, emoji, remove)


def is_reaction_row(raw: RawMessage) -> bool:
    return 2000 <= raw.associated_type < 4000


def to_message(raw: RawMessage, attachments: list[RawAttachment], me: NormalizedIdentity) -> Optional[NormalizedMessage]:
    """A message row → NormalizedMessage; None for rows with nothing to show
    (tapbacks are ``reaction_of``'s)."""
    if is_reaction_row(raw):
        return None
    kind, files = "message", []
    if raw.item_type:
        kind, text = "service", service_text(raw)
        if text is None:
            return None
    else:
        text, files = _clean(raw.text), _attachments(attachments)
        if text is None and not files:
            return None
    sender = me if raw.is_from_me else (handle_identity(raw.handle) if raw.handle else None)
    return NormalizedMessage(
        external_id=raw.guid,
        date=raw.date or datetime.utcnow(),
        seq=raw.rowid,
        sender=sender,
        text=text,
        is_outgoing=raw.is_from_me,
        is_edited=raw.is_edited,
        kind=kind,
        reply_to_external_id=strip_part(raw.thread_originator_guid) if raw.thread_originator_guid else None,
        attachments=files,
        meta={"service": raw.service} if raw.service else {},
    )


# -- connector ------------------------------------------------------------------------

class SmsConnector(Connector):
    channel = CHANNEL
    display_name = "SMS / iMessage"
    capabilities = frozenset({Capability.HISTORY_BACKFILL})

    poll_interval = 10.0
    backoff_max = 300.0

    def __init__(self, db_path: Optional[Path] = None, attachments_root: Optional[Path] = None) -> None:
        super().__init__(account_id=None)
        self._db_path = Path(db_path) if db_path is not None else None
        self._attachments_root = Path(attachments_root) if attachments_root is not None else None
        self._state = "stopped"
        self._error: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._me = self_identity()
        # Liveness for diagnostics() (monotonic timestamps; no content)
        self._last_poll_at: Optional[float] = None
        self._last_poll_ok: Optional[bool] = None
        self._last_error_kind: Optional[str] = None
        self._last_rowid: Optional[int] = None
        self._consecutive_failures = 0
        self._last_new_rows_at: Optional[float] = None

    @property
    def account_key(self) -> str:
        # One Messages database per Mac.
        return "sms:default"

    @property
    def db_path(self) -> Path:
        return self._db_path or chatdb.default_db_path()

    @property
    def attachments_root(self) -> Path:
        return self._attachments_root or chatdb.default_attachments_root()

    # -- state -----------------------------------------------------------------------

    def is_configured(self) -> bool:
        # The manager's load_accounts sets account_id from the signed-in row.
        return self.account_id is not None

    def status(self) -> ConnectorStatus:
        return ConnectorStatus(self._state, self._error)

    def history_note(self) -> Optional[str]:
        return (
            f"Mingly imported the last {backfill_days()} days of Messages history from this Mac when it "
            "connected, and every message since; older messages stay in Messages."
        )

    def conversation_capabilities(self, conversation: Any) -> frozenset[Capability]:
        """The account imports its history from chat.db; a conversation has
        no older history to page in (HISTORY_BACKFILL is the account's)."""
        return self.capabilities - {Capability.HISTORY_BACKFILL}

    def diagnostics(self) -> dict[str, Any]:
        try:
            now = time.monotonic()
            return {
                "last_poll_age_s": round(now - self._last_poll_at, 1) if self._last_poll_at is not None else None,
                "last_poll_ok": self._last_poll_ok,
                "last_error_kind": self._last_error_kind,
                "last_rowid": self._last_rowid,
                "last_new_rows_age_s": (
                    round(now - self._last_new_rows_at, 1) if self._last_new_rows_at is not None else None
                ),
                "poll_task_running": self._task is not None and not self._task.done(),
                "consecutive_failures": self._consecutive_failures,
            }
        except Exception as e:
            return {"diagnostics_error": repr(e)}

    async def _set_state(self, state: str, error: Optional[str] = None) -> None:
        if (state, error) == (self._state, self._error):
            return
        log = logger.info if state not in ("error", "unauthorized") else logger.warning
        # FDA_HELP is long and fixed: log its kind, not the text
        shown = "Full Disk Access needed" if error == FDA_HELP else error
        log("SMS state %s -> %s%s", self._state, state, f" ({shown})" if error else "")
        self._state, self._error = state, error
        await ws_manager.broadcast({
            "type": "connector_status", "channel": self.channel, "account_key": self.account_key,
            "state": state, "error": error,
        })

    async def _load_state(self) -> dict:
        async with AsyncSessionLocal() as db:
            account = await crud.get_account(db, self.account_id)
        return json.loads(account.sync_state_json) if account and account.sync_state_json else {}

    async def _save_state(self, state: dict) -> None:
        async with AsyncSessionLocal() as db:
            account = await crud.get_account(db, self.account_id)
            if account is None:
                logger.info("SMS account %s gone; sync state not saved", self.account_id)
                return
            account.sync_state_json = json.dumps(state)
            await db.commit()

    # -- lifecycle -------------------------------------------------------------------

    async def start(self) -> bool:
        generation = self._stop_generation
        async with self._lifecycle():
            return await self._start_locked(generation)

    async def _start_locked(self, generation: int) -> bool:
        if self._stop_generation != generation:  # a stop came after this start was asked for
            logger.debug("SMS start skipped: stop requested meanwhile")
            return False
        if self._task is not None and not self._task.done():
            logger.debug("SMS already running")
            return True
        if self.account_id is None:
            logger.debug("SMS not started: not connected")
            return False
        self._wake = asyncio.Event()
        await self._set_state("syncing")
        self._task = spawn(self._run(), name="sms_sync")
        logger.info("SMS started for account %s (poll every %.0fs)", self.account_id, self.poll_interval)
        return True

    async def stop(self) -> None:
        self._stop_generation += 1
        async with self._lifecycle():
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._set_state("stopped")
        logger.info("SMS stopped")

    async def sync_now(self) -> None:
        logger.debug("SMS: sync requested now")
        if self._wake is not None:
            self._wake.set()

    async def _run(self) -> None:
        delay = self.poll_interval
        logger.info("SMS poll loop started")
        while True:
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                logger.info("SMS poll loop cancelled")
                raise
            except ChatDbUnavailable as e:
                self._last_poll_ok, self._last_error_kind = False, f"chatdb_{e.reason}"
                self._consecutive_failures += 1
                if e.reason == "denied":
                    await self._set_state("unauthorized", FDA_HELP)
                else:
                    await self._set_state("error", e.message)
                delay = min(max(delay, self.poll_interval) * 2, self.backoff_max)
                logger.warning(
                    "SMS poll failed: chat.db %s; failure #%d, next try in %.0fs",
                    e.reason, self._consecutive_failures, delay,
                )
            except Exception as e:
                logger.exception("Messages sync failed")
                self._last_poll_ok, self._last_error_kind = False, type(e).__name__
                self._consecutive_failures += 1
                await self._set_state("error", f"Reading Messages failed: {e}")
                delay = min(max(delay, self.poll_interval) * 2, self.backoff_max)
                logger.info("SMS failure #%d, next try in %.0fs", self._consecutive_failures, delay)
            else:
                self._last_poll_ok, self._last_error_kind = True, None
                self._consecutive_failures = 0
                await self._set_state("ready")
                delay = self.poll_interval
            self._last_poll_at = time.monotonic()
            assert self._wake is not None
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
                logger.debug("SMS poll woken early")
            except asyncio.TimeoutError:
                pass  # the normal poll interval elapsed
            self._wake.clear()

    async def sync_once(self) -> None:
        """Finish the initial import if needed, then ingest every new row."""
        t0 = time.monotonic()
        state = await self._load_state()
        if not state.get("backfilled"):
            await self._backfill(state)
        last = start = int(state.get("last_rowid") or 0)
        self._last_rowid = last
        rows = batches = 0
        while True:
            batch = await asyncio.to_thread(chatdb.read_after, self.db_path, last, CHUNK)
            if not batch.messages:
                break
            batches += 1
            rows += len(batch.messages)
            await self._ingest_batch(batch, realtime=True)
            last = batch.last_rowid
            state["last_rowid"] = last
            await self._save_state(state)
            self._last_rowid = last
        if rows:
            self._last_new_rows_at = time.monotonic()
        log = logger.info if rows else logger.debug
        log(
            "SMS poll in %.2fs: %d new row(s) in %d batch(es); max ROWID %d -> %d (advanced=%s)",
            time.monotonic() - t0, rows, batches, start, last, last != start,
        )

    async def _backfill(self, state: dict) -> None:
        days = backfill_days()
        since = datetime.utcnow() - timedelta(days=days)
        snapshot = await asyncio.to_thread(chatdb.max_rowid, self.db_path)
        last = int(state.get("backfill_rowid") or 0)
        t0 = time.monotonic()
        rows = batches = 0
        logger.info(
            "SMS backfill %s: %d days, snapshot max ROWID %d, from ROWID %d",
            "resuming" if last else "starting", days, snapshot, last,
        )
        while True:
            batch = await asyncio.to_thread(chatdb.read_after, self.db_path, last, CHUNK, since)
            if not batch.messages:
                break
            tb = time.monotonic()
            await self._ingest_batch(batch, realtime=False)
            last = batch.last_rowid
            batches += 1
            rows += len(batch.messages)
            state["backfill_rowid"] = last  # resume point if interrupted
            await self._save_state(state)
            logger.debug(
                "SMS backfill batch %d: %d row(s), %d chat(s) in %.2fs; ROWID now %d",
                batches, len(batch.messages), len(batch.chats), time.monotonic() - tb, last,
            )
        # Rows past the snapshot that the date filter skipped are old history
        # synced in late; the poll must not import them as new.
        state.pop("backfill_rowid", None)
        state.update(backfilled=True, last_rowid=max(last, snapshot))
        await self._save_state(state)
        logger.info(
            "SMS backfill done in %.1fs: %d row(s) in %d batch(es); polling from ROWID %d",
            time.monotonic() - t0, rows, batches, state["last_rowid"],
        )

    async def _ingest_batch(self, batch: Batch, *, realtime: bool) -> None:
        by_chat: OrderedDict[int, list[RawMessage]] = OrderedDict()
        orphans = 0
        for raw in batch.messages:
            if raw.chat_id is not None and raw.chat_id in batch.chats:
                by_chat.setdefault(raw.chat_id, []).append(raw)
            else:
                orphans += 1
        if orphans:
            logger.debug("SMS batch: %d row(s) without a known chat skipped", orphans)
        live_after = datetime.utcnow() - REALTIME_MAX_AGE
        n_msgs = n_live = n_reactions = 0
        for chat_id, raws in by_chat.items():
            conv = to_conversation(batch.chats[chat_id])
            reactions = [r for r in (reaction_of(raw) for raw in raws) if r is not None]
            msgs = [m for m in (to_message(raw, batch.attachments.get(raw.rowid, []), self._me) for raw in raws) if m]
            if msgs:
                await self._carry_reactions(conv.external_id, msgs)
                live = [m for m in msgs if realtime and m.date >= live_after]
                quiet = [m for m in msgs if not (realtime and m.date >= live_after)]
                if quiet:
                    await ingest_service.ingest(self.account_id, self.channel, conv, quiet, source="backfill")
                if live:
                    await ingest_service.ingest(self.account_id, self.channel, conv, live, source="realtime")
                n_msgs += len(msgs)
                n_live += len(live)
            if reactions:
                await self._apply_reactions(conv.external_id, reactions, live=realtime)
                n_reactions += len(reactions)
        logger.debug(
            "SMS batch ingested: %d row(s), %d chat(s), %d message(s) (%d live), %d reaction(s), realtime=%s",
            len(batch.messages), len(by_chat), n_msgs, n_live, n_reactions, realtime,
        )

    async def _carry_reactions(self, conv_external_id: str, msgs: list[NormalizedMessage]) -> None:
        """A message imported again keeps its per-reactor map (its meta is
        replaced; ingest itself keeps the stored reaction summary)."""
        async with AsyncSessionLocal() as db:
            conv = await crud.get_conversation_by_external(db, self.account_id, conv_external_id)
            if conv is None:
                return
            stored = {
                m.external_id: m for m in (await db.execute(
                    select(Message).where(Message.conversation_id == conv.id,
                                          Message.external_id.in_([m.external_id for m in msgs]))
                )).scalars().all()
            }
        for m in msgs:
            old = stored.get(m.external_id)
            if old is None:
                continue
            old_meta = json.loads(old.meta_json) if old.meta_json else {}
            if old_meta.get("sms_reactions"):
                m.meta = {**(m.meta or {}), "sms_reactions": old_meta["sms_reactions"]}

    async def _apply_reactions(self, conv_external_id: str, reactions: list[Reaction], *, live: bool) -> None:
        changed: dict[int, Message] = {}
        async with AsyncSessionLocal() as db:
            conv = await crud.get_conversation_by_external(db, self.account_id, conv_external_id)
            if conv is None:
                logger.debug("SMS: %d reaction(s) for a conversation not stored; ignored", len(reactions))
                return
            for r in reactions:
                msg = await crud.get_message_by_external(db, conv.id, r.target_guid)
                if msg is None:  # the target is older than what was imported
                    continue
                meta = json.loads(msg.meta_json) if msg.meta_json else {}
                by_reactor = dict(meta.get("sms_reactions") or {})
                if r.remove:
                    if by_reactor.get(r.reactor) != r.emoji:
                        continue
                    by_reactor.pop(r.reactor)
                else:
                    by_reactor[r.reactor] = r.emoji
                if by_reactor:
                    meta["sms_reactions"] = by_reactor
                else:
                    meta.pop("sms_reactions", None)
                msg.meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
                msg.reactions_json = reaction_summary(by_reactor)
                if r.reactor == SELF_KEY:
                    msg.my_reaction = None if r.remove else r.emoji
                changed[msg.id] = msg
            await db.commit()
            for msg in changed.values():
                await db.refresh(msg)
            conversation_id = conv.id
        if not changed:
            return
        if live:
            for msg in changed.values():
                await fanout.message_edited(conversation_id, msg, text_changed=False)
        else:
            await ws_manager.broadcast({"type": "conversations_synced", "conversation_ids": [conversation_id]})

    # -- attachments -------------------------------------------------------------------

    def _attachment_source(self, ref: Optional[str]) -> Path:

        if not ref:
            logger.info("SMS attachment never downloaded to this Mac")
            raise MediaNotFound("This attachment was never downloaded to this Mac")
        root = Path(os.path.normpath(self.attachments_root))
        path = Path(os.path.normpath(os.path.expanduser(ref)))
        if not path.is_absolute() or root not in path.parents:
            logger.warning("SMS attachment path outside Messages' attachments folder; refused")
            raise MediaNotFound("Not a Messages attachment")
        try:
            resolved = path.resolve(strict=True)
            real_root = root.resolve(strict=True)
        except (OSError, RuntimeError) as e:
            logger.info("SMS attachment file is gone (%s)", type(e).__name__)
            raise MediaNotFound("The attachment is no longer on this Mac")
        if real_root not in resolved.parents or not resolved.is_file():
            logger.warning("SMS attachment resolves outside Messages' folder or is not a file; refused")
            raise MediaNotFound("Not a Messages attachment")
        return resolved

    async def fetch_attachment(self, attachment: Any, message: Any, conversation: Any) -> str:
        try:
            src = self._attachment_source(attachment.external_ref)
        except MediaNotFound:
            logger.info("SMS attachment %s unavailable", attachment.id)
            raise
        base = f"media/{conversation.id}/{attachment.id}"
        if is_heic(attachment.mime_type, attachment.filename or src.name):
            rel = f"{base}.jpg"
            if await _convert_to_jpeg(src, Path(config.DATA_DIR) / rel):
                async with AsyncSessionLocal() as db:
                    await db.execute(
                        update(MessageAttachment).where(MessageAttachment.id == attachment.id)
                        .values(mime_type="image/jpeg")
                    )
                    await crud.set_attachment_local_path(db, attachment.id, rel)  # commits both
                logger.debug("SMS attachment %s converted from HEIC", attachment.id)
                return rel
            logger.info("SMS attachment %s: HEIC conversion failed; keeping the original", attachment.id)
        rel = base + extension_for(attachment.filename or src.name, attachment.mime_type)
        try:
            await asyncio.to_thread(_copy_atomic, src, Path(config.DATA_DIR) / rel)
        except OSError:
            logger.warning("SMS attachment %s copy failed", attachment.id, exc_info=True)
            raise
        async with AsyncSessionLocal() as db:
            await crud.set_attachment_local_path(db, attachment.id, rel)
        logger.debug("SMS attachment %s copied to media", attachment.id)
        return rel

    # -- sign-in ---------------------------------------------------------------------------

    async def begin_auth(self, params: dict[str, Any]) -> AuthStep:
        flow_id = secrets.token_urlsafe(12)
        logger.info("SMS connect flow %s begun", flow_id)
        try:
            own_handle = await asyncio.to_thread(chatdb.probe, self.db_path)
        except ChatDbUnavailable as e:
            logger.info("SMS connect flow %s: chat.db unavailable (%s)", flow_id, e.reason)
            if e.reason == "denied":
                return AuthStep(flow_id, "error", title="Full Disk Access needed", message=FDA_HELP)
            return AuthStep(flow_id, "error", title="Messages", message=e.message)
        self._me = self_identity(own_handle)
        async with AsyncSessionLocal() as db:
            account = await crud.get_or_create_channel_account(db, CHANNEL)
            self_id = await ingest_service.upsert_identity(db, CHANNEL, self._me)
            await db.commit()
            await crud.set_account_owner(
                db, account.id, external_id=ACCOUNT_EXTERNAL_ID, label=ACCOUNT_LABEL, self_identity_id=self_id,
            )
        self.account_id = account.id
        logger.info("SMS connect flow %s done: account %s (own handle known=%s)", flow_id, account.id, bool(own_handle))
        spawn(self._restart(), name="sms_restart")
        return AuthStep(
            flow_id, "done", title="Messages connected", message=DONE_MESSAGE.format(days=backfill_days()),
        )

    async def continue_auth(self, flow_id: str, data: dict[str, Any]) -> AuthStep:
        logger.info("SMS continue_auth for flow %s: connecting is a single step", flow_id)
        raise AuthFlowError("Unknown or expired sign-in flow")  # connecting is a single step

    async def _restart(self) -> None:
        logger.info("SMS restarting")
        generation = self._stop_generation
        async with self._lifecycle():
            await self._stop_locked()
            await self._start_locked(generation)

    async def logout(self) -> None:
        """Stop reading Messages. What was imported stays; connecting again
        continues from where the import stopped."""
        logger.info("SMS disconnecting account %s", self.account_id)
        await self.stop()
        if self.account_id is not None:
            async with AsyncSessionLocal() as db:
                account = await crud.get_account(db, self.account_id)
                if account is not None:
                    account.external_id = None
                    await db.commit()
        self.account_id = None


def is_heic(mime: Optional[str], name: Optional[str]) -> bool:
    return (mime or "").lower() in HEIC_MIMES or (name or "").lower().endswith(HEIC_EXTS)


async def _convert_to_jpeg(src: Path, dest: Path) -> bool:
    """HEIC → JPEG with macOS's ``sips``, written atomically. False (and
    nothing written) when sips is missing or fails; the caller then keeps
    the original."""
    sips = shutil.which("sips")
    if sips is None:
        logger.info("sips not found; HEIC kept as is")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.stem}.part.jpg")
    try:
        proc = await asyncio.create_subprocess_exec(
            sips, "-s", "format", "jpeg", str(src), "--out", str(tmp),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        logger.warning("Could not run sips to convert a %s file", src.suffix.lower(), exc_info=True)
        return False
    try:
        _, err = await asyncio.wait_for(proc.communicate(), SIPS_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning("sips (pid %s) timed out after %.0fs; killed", proc.pid, SIPS_TIMEOUT)
        proc.kill()
        await proc.wait()
        err, ok = b"timed out", False
    else:
        ok = proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0
    if not ok:
        logger.warning(
            "sips could not convert a %s file (exit %s): %s", src.suffix.lower(), proc.returncode,
            (err or b"").decode(errors="replace").replace(str(src), "<src>").strip()[-300:],
        )
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, dest)
    return True


def _copy_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
