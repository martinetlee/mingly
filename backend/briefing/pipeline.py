"""The briefing pipeline, shared by the manual endpoint, entry regeneration
and the background scheduler.

    load_targets()  → which conversations / important people to brief
    load_lines()    → newest messages of a target in [since, until]
    build_transcript(lines, char_budget) → newest lines that fit, numbered
    summarize()     → typed SummaryResult (ok | empty | llm_unavailable |
                      model_missing | timeout | llm_error)
    run_briefing(job) → persists the run incrementally, emits SSE events

Infrastructure failures (no model, model missing) abort the run with an
``error`` event; nothing placeholder-like is ever stored as a summary.
"""

import asyncio
import json
import logging
import re
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Optional

from backend import prefs
from backend.aio import LoopLock
from backend.briefing.settings import (
    get_briefing_max_tokens,
    get_briefing_prompt_override,
    get_briefing_prompt_overrides,
)
from backend.db import crud
from backend.db.database import AsyncSessionLocal
from backend.llm.base import BaseLLMProvider, ChatMessage, LLMError
from backend.llm.budget import estimate_tokens, prompt_budget_tokens
from backend.llm.briefing_prompts import (
    DEFAULT_BRIEFING_CHAT_PROMPT,
    DEFAULT_IMPORTANT_CONTACT_PROMPT,
    DEFAULT_TRACKED_CHAT_PROMPT,
)
from backend.llm.resolve import error_kind, error_message, get_provider
from backend.org_context import get_user_organization_ids, get_user_organizations, OrgDirectory
from backend.serialization import iso_utc
from backend.serializers import channel_of
from backend.briefing.events import get_event_job, start_event_job
from backend.db.models import BriefingRun, Message
from backend.telegram.sync import sync_conversations_since

logger = logging.getLogger(__name__)

BRIEFING_JOB_KEY = "briefing"
LLM_ROLE = "briefing"

MAX_LINE_CHARS = 500
OUTPUT_RESERVE = 1500  # answer tokens reserved in the context window
CHAT_MESSAGE_LIMIT = 400
CONTACT_MESSAGE_LIMIT = 200
ENTRY_DEADLINE_S = 600.0
PRESYNC_TIMEOUT_S = 120.0

NO_MESSAGES = "No messages in this period."
NO_TEXT_MESSAGES = "No text messages in this period."

CITATION_INSTRUCTION = (
    "Each message line starts with a reference number in square brackets, e.g. [12]. "
    "After each point you make, cite the lines it is based on with their reference "
    "numbers, e.g. [3][7]. Only use reference numbers that appear in the messages."
)


# ---------------------------------------------------------------------------
# Settings snapshot (prefs are read once per run)
# ---------------------------------------------------------------------------

@dataclass
class BriefingSettings:
    max_tokens: int = 4000
    prompt_override: Optional[str] = None
    category_prompts: dict = field(default_factory=dict)
    user_orgs: list = field(default_factory=list)
    user_org_ids: Optional[list] = None

    @classmethod
    def load(cls) -> "BriefingSettings":
        return cls(
            max_tokens=get_briefing_max_tokens(),
            prompt_override=get_briefing_prompt_override(),
            category_prompts=get_briefing_prompt_overrides(),
            user_orgs=get_user_organizations(),
            user_org_ids=get_user_organization_ids(),
        )

    def system_prompt(self, category: str) -> str:
        if category == "important_contact":
            return DEFAULT_IMPORTANT_CONTACT_PROMPT
        if self.prompt_override:
            return self.prompt_override
        if category == "tracked":
            return self.category_prompts.get("tracked") or DEFAULT_TRACKED_CHAT_PROMPT
        return self.category_prompts.get("briefing") or DEFAULT_BRIEFING_CHAT_PROMPT


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

MEETINGS_CATEGORY = "meetings"
MEETINGS_TITLE = "Today's meetings"
MEETING_NAMES_MAX = 8


def _md(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", text)


async def todays_meetings(db, now: Optional[datetime] = None) -> Optional[str]:
    """Markdown list of today's calendar events (local day) with the people
    involved — None when no calendar is synced at all (no section then).
    ``now``: aware local time (default: the machine's)."""
    from datetime import time as dtime, timezone

    if not await crud.has_calendar_events(db):
        return None
    now = now or datetime.now().astimezone()
    tz = now.tzinfo
    day = now.date()
    next_day = day + timedelta(days=1)

    def utc(d) -> datetime:
        return datetime.combine(d, dtime.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)

    def local(dt: datetime) -> str:
        return dt.replace(tzinfo=timezone.utc).astimezone(tz).strftime("%H:%M")

    events = await crud.list_calendar_events(db, utc(day), utc(next_day), day_start=day, day_end=next_day)
    if not events:
        return "No meetings today."
    attendees = await crud.calendar_event_attendees(db, [e.id for e in events])
    lines = []
    for ev in events:
        if ev.all_day:
            when = "All day"
        else:
            when = local(ev.start_at) + (f"–{local(ev.end_at)}" if ev.end_at else "")
        names = []
        for att, ident, name in attendees.get(ev.id, []):
            if ident.is_self or att.response_status == "declined":
                continue
            label = name or ident.display_name or ident.external_id
            names.append(f"{label} (organizer)" if att.is_organizer else label)
        line = f"- **{when}** {_md(ev.title or '(no title)')}"
        if names:
            shown = ", ".join(_md(n) for n in names[:MEETING_NAMES_MAX])
            more = len(names) - MEETING_NAMES_MAX
            line += f" — with {shown}" + (f" and {more} more" if more > 0 else "")
        if ev.location:
            line += f" · {_md(ev.location)}"
        lines.append(line)
    return "\n".join(lines)

@dataclass
class Target:
    category: str  # 'tracked' | 'briefing' | 'important_contact'
    conversation_id: Optional[int]  # tracked / briefing
    person_id: Optional[int]  # important_contact
    name: str
    channel: Optional[str] = None  # the conversation's channel (tracked / briefing)
    kind: Optional[str] = None  # the conversation's kind (tracked / briefing)


@dataclass
class Line:
    conversation_id: int
    message_id: int
    sender: str
    text: str  # formatted transcript text without the reference prefix


def _person_name(person) -> str:
    return person.name or f"Person {person.id}"


def conversation_target(category: str, conv, name: Optional[str] = None) -> Target:
    return Target(
        category, conv.id, None, name or conv.title or f"Conversation {conv.id}",
        channel_of(conv), conv.kind,
    )


async def load_targets(db) -> list[Target]:
    tracked = await crud.get_tracked_conversations(db)
    briefing = await crud.get_briefing_conversations(db)
    people = await crud.get_important_people(db)
    targets: list[Target] = []
    seen: set[int] = set()
    for category, convs in (("tracked", tracked), ("briefing", briefing)):
        for c in convs:
            if c.id in seen or c.is_deactivated:
                continue
            seen.add(c.id)
            targets.append(conversation_target(category, c))
    for person in people:
        targets.append(Target("important_contact", None, person.id, _person_name(person)))
    return targets


async def target_for_entry(db, entry) -> Optional[Target]:
    """The target a stored entry was generated for (None if it is gone)."""
    if entry.category == "important_contact":
        if entry.person_id is None:
            return None
        return Target("important_contact", None, entry.person_id, entry.conversation_title)
    conv = await crud.get_conversation(db, entry.conversation_id) if entry.conversation_id is not None else None
    if conv is None:
        return None
    return conversation_target(entry.category, conv, entry.conversation_title)


def _clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


async def load_lines(db, target: Target, since: datetime, until: Optional[datetime]) -> list[Line]:
    lines: list[Line] = []
    if target.category == "important_contact":
        identity_ids = await crud.identity_ids_for_person(db, target.person_id)
        rows = await crud.get_messages_from_sender_since(
            db, identity_ids, since, limit=CONTACT_MESSAGE_LIMIT, until=until
        )
        for msg, conv, _reply_id, reply_sender, reply_text, _reply_kind in rows:
            if not msg.text:
                continue
            label = conv.title or f"Conversation {conv.id}"
            channel = channel_of(conv)
            if channel:
                label = f"{label} · {channel}"
            body = _clip(msg.text, MAX_LINE_CHARS)
            if reply_sender and reply_text:
                text = f'({label}) [↩ {reply_sender}: "{_clip(reply_text, 60)}"]: {body}'
            else:
                text = f"({label}) {body}"
            lines.append(Line(conv.id, msg.id, target.name, text))
        return lines

    rows = await crud.get_messages_since(db, target.conversation_id, since, limit=CHAT_MESSAGE_LIMIT, until=until)
    for m, _reply_id, reply_sender, reply_text, _reply_kind in rows:
        if not m.text:
            continue
        sender = "You" if m.is_outgoing else (m.sender_name or "Unknown")
        body = _clip(m.text, MAX_LINE_CHARS)
        if reply_sender and reply_text:
            text = f'{sender} [↩ {reply_sender}: "{_clip(reply_text, 60)}"]: {body}'
        else:
            text = f"{sender}: {body}"
        lines.append(Line(m.conversation_id, m.id, sender, text))
    return lines


def transcript_budget(provider: BaseLLMProvider, max_tokens: int, overhead_text: str = "") -> int:
    """Tokens available for the transcript within the provider's context
    window (answer reserved, safety margin, prompt overhead subtracted)."""
    budget = prompt_budget_tokens(getattr(provider, "context_tokens", None), min(max_tokens, OUTPUT_RESERVE))
    return max(500, budget - estimate_tokens(overhead_text))


def build_transcript(lines: list[Line], budget_tokens: int) -> tuple[str, dict[int, Line]]:
    """Keep the NEWEST lines that fit in ``budget_tokens``, oldest-first, each
    prefixed with a reference number. Returns (text, {ref: Line})."""
    kept: list[Line] = []
    used = 0
    for line in reversed(lines):
        cost = estimate_tokens(line.text) + 3  # "[nnn] " + newline
        if kept and used + cost > budget_tokens:
            break
        kept.append(line)
        used += cost
    kept.reverse()
    refs = {i: line for i, line in enumerate(kept, start=1)}
    text = "\n".join(f"[{i}] {line.text}" for i, line in refs.items())
    return text, refs


# ---------------------------------------------------------------------------
# Output post-processing
# ---------------------------------------------------------------------------

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CITE_GROUP_RE = re.compile(r"\[(?:id:)?\s*(\d+(?:\s*,\s*(?:id:)?\s*\d+)*)\s*\]")


def _unwrap_json(raw: str) -> str:
    """Some models answer {"summary": "..."} despite plain-text instructions."""
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
        except ValueError:
            logger.debug("Briefing summary looked like JSON but did not parse; using it as text", exc_info=True)
            return raw
        if isinstance(obj, dict):
            val = obj.get("summary") or obj.get("text") or obj.get("content")
            if isinstance(val, list):
                return "\n".join(f"- {v}" for v in val)
            if isinstance(val, str):
                return val
    return raw


def finalize_summary(raw: str, refs: dict[int, Line]) -> tuple[str, list[dict]]:
    """Strip hidden reasoning, map [n] citations to source messages and
    renumber them 1..k in order of first appearance. Markdown is preserved
    (the frontend renders it without raw HTML)."""
    text = _unwrap_json(_THINK_RE.sub("", raw)).strip()
    by_message_id = {line.message_id: line for line in refs.values()}
    order: dict[tuple[int, int], int] = {}
    sources: list[dict] = []

    def resolve(n: int) -> Optional[Line]:
        return refs.get(n) or by_message_id.get(n)

    def repl(m: re.Match) -> str:
        out = []
        for part in re.split(r"\s*,\s*", m.group(1)):
            part = part.replace("id:", "").strip()
            if not part.isdigit():
                continue
            line = resolve(int(part))
            if line is None:
                continue
            key = (line.conversation_id, line.message_id)
            if key not in order:
                order[key] = len(order) + 1
                sources.append({"conversation_id": line.conversation_id, "message_id": line.message_id})
            out.append(f"[{order[key]}]")
        return "".join(dict.fromkeys(out))

    text = _CITE_GROUP_RE.sub(repl, text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return text.strip(), sources


# ---------------------------------------------------------------------------
# Summarize
# ---------------------------------------------------------------------------

@dataclass
class SummaryResult:
    kind: str  # ok | empty | llm_unavailable | model_missing | timeout | llm_error
    summary: str = ""
    sources: list = field(default_factory=list)
    error: Optional[str] = None

    @property
    def persistable(self) -> bool:
        return self.kind in ("ok", "empty")

    @property
    def aborts_run(self) -> bool:
        return self.kind in ("llm_unavailable", "model_missing")


async def summarize(
    provider: BaseLLMProvider,
    target: Target,
    lines: list[Line],
    settings: BriefingSettings,
    org_context: Optional[str] = None,
    on_delta: Optional[Callable[[str, dict], None]] = None,
) -> SummaryResult:
    if not lines:
        return SummaryResult("empty", NO_TEXT_MESSAGES)
    if target.category == "important_contact":
        header = f"Person: {target.name}"
    else:
        about = ", ".join(x for x in (target.channel, target.kind) if x)
        header = f"Chat: {target.name}" + (f" ({about})" if about else "")
    preamble = header + "\n\n"
    if org_context:
        preamble += org_context + "\n\n"
    preamble += CITATION_INSTRUCTION + "\n\nMessages:\n"
    system = settings.system_prompt(target.category)
    budget = transcript_budget(provider, settings.max_tokens, system + preamble)
    transcript, refs = build_transcript(lines, budget)
    user_msg = preamble + transcript
    messages = [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user", content=user_msg),
    ]

    content = ""
    chunks = 0
    deadline = _time.monotonic() + ENTRY_DEADLINE_S
    try:
        async for delta in provider.stream(messages, max_tokens=settings.max_tokens, temperature=0.3):
            if delta.reasoning and on_delta:
                on_delta("thinking", {"conversation_title": target.name, "reasoning": delta.reasoning})
            if delta.content:
                content += delta.content
                chunks += 1
                if on_delta and chunks % 10 == 0:
                    on_delta("thinking", {"conversation_title": target.name, "tokens": chunks})
            if _time.monotonic() > deadline:
                logger.warning("Briefing summary hit the %ds deadline conversation_id=%s person_id=%s chunks=%d",
                               ENTRY_DEADLINE_S, target.conversation_id, target.person_id, chunks)
                return SummaryResult("timeout", error="The AI model took too long for this chat.")
    except LLMError as exc:
        logger.warning("Briefing summary failed conversation_id=%s person_id=%s kind=%s status=%s",
                       target.conversation_id, target.person_id, error_kind(exc), exc.status_code, exc_info=True)
        return SummaryResult(error_kind(exc), error=error_message(exc))
    if on_delta and chunks:
        on_delta("thinking", {"conversation_title": target.name, "tokens": chunks})

    summary, sources = finalize_summary(content, refs)
    if not summary:
        logger.warning("Briefing summary empty conversation_id=%s person_id=%s chunks=%d",
                       target.conversation_id, target.person_id, chunks)
        return SummaryResult("llm_error", error="The AI model returned an empty summary.")
    logger.debug("Briefing summary ok conversation_id=%s person_id=%s lines=%d refs=%d sources=%d chunks=%d",
                 target.conversation_id, target.person_id, len(lines), len(refs), len(sources), chunks)
    return SummaryResult("ok", summary, sources)


async def summarize_target(
    provider: BaseLLMProvider,
    target: Target,
    since: datetime,
    until: Optional[datetime],
    settings: BriefingSettings,
    orgs: Optional[OrgDirectory] = None,
    on_delta: Optional[Callable[[str, dict], None]] = None,
) -> SummaryResult:
    """Load a target's messages (short-lived session) and summarize them."""
    async with AsyncSessionLocal() as db:
        lines = await load_lines(db, target, since, until)
        if orgs is None:
            orgs = await OrgDirectory.load(db, settings.user_orgs, settings.user_org_ids)
    # Session closed: no SQLite read transaction is held across the LLM call.
    if not lines:
        has_any = await _has_messages(target, since, until)
        return SummaryResult("empty", NO_TEXT_MESSAGES if has_any else NO_MESSAGES)
    if target.category == "important_contact":
        org_ctx = orgs.for_person(target.name)
    else:
        org_ctx = orgs.for_senders([ln.sender for ln in lines if ln.sender not in ("You", "Unknown")])
    return await summarize(provider, target, lines, settings, org_ctx, on_delta)


async def _has_messages(target: Target, since: datetime, until: Optional[datetime]) -> bool:
    from sqlalchemy import func, select
    async with AsyncSessionLocal() as db:
        if target.category == "important_contact":
            scope = Message.sender_identity_id.in_(await crud.identity_ids_for_person(db, target.person_id))
        else:
            scope = Message.conversation_id == target.conversation_id
        q = select(func.count()).select_from(Message).where(scope, Message.date >= since)
        if until is not None:
            q = q.where(Message.date <= until)
        return bool((await db.execute(q)).scalar())


# ---------------------------------------------------------------------------
# Full run
# ---------------------------------------------------------------------------

@dataclass
class BriefingOutcome:
    status: str  # done | partial | empty | failed | cancelled
    run_id: Optional[int] = None
    ok: int = 0
    failed: int = 0
    error: Optional[str] = None
    error_kind: Optional[str] = None

    @property
    def succeeded(self) -> bool:
        return self.status in ("done", "partial", "empty")


async def presync(conversation_ids: list[int], since: datetime) -> None:
    """Pull fresh history for briefing conversations first (they are excluded
    from the automatic syncs). Best-effort: no connection is not an error, and
    conversations the sync engine doesn't own (non-Telegram, reported as
    "not_found") simply have nothing to sync."""
    if not conversation_ids:
        return
    try:
        await asyncio.wait_for(sync_conversations_since(conversation_ids, since), timeout=PRESYNC_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # not connected, FloodWait, timeout...
        logger.info("Briefing pre-sync skipped (%d conversations): %s", len(conversation_ids),
                    type(exc).__name__, exc_info=True)


def _mark_last_run() -> None:
    data = prefs.load_prefs()
    data["briefing_last_run"] = datetime.now().isoformat()
    prefs.save_prefs(data)


async def run_briefing(job, days: int, *, sync_first: bool = True) -> BriefingOutcome:
    """Generate, stream (via ``job.emit``) and persist a briefing."""
    emit = job.emit
    started = _time.monotonic()
    until = datetime.utcnow()
    since = until - timedelta(days=days)
    settings = BriefingSettings.load()

    async with AsyncSessionLocal() as db:
        targets = await load_targets(db)
        orgs = await OrgDirectory.load(db, settings.user_orgs, settings.user_org_ids)
        meetings = await todays_meetings(db)

    if not targets and meetings is None:
        # Nothing to summarize — completes without needing an LLM.
        emit("start", {"total": 0, "days": days, "run_id": None})
        emit("done", {"run_id": None, "status": "empty", "entries": 0, "failed": 0})
        _mark_last_run()
        logger.info("Briefing run skipped: no targets and no calendar (days=%d)", days)
        return BriefingOutcome("empty")

    # LLMUnavailable → error event via the job runner (today's meetings alone need no LLM)
    provider = get_provider(LLM_ROLE) if targets else None

    if sync_first and targets:
        emit("progress", {"current": 0, "total": len(targets), "conversation_title": "", "stage": "syncing"})
        await presync([t.conversation_id for t in targets if t.conversation_id is not None], since)

    async with AsyncSessionLocal() as db:
        run = await crud.create_briefing_run(db, days=days, status="running")
        run_id = run.id
    emit("start", {"total": len(targets), "days": days, "run_id": run_id})
    logger.info("Briefing run started run_id=%s days=%d targets=%d meetings=%s provider=%s",
                run_id, days, len(targets), meetings is not None,
                getattr(provider, "instance_name", None) if provider is not None else None)

    ok = failed = persisted = 0
    abort: Optional[SummaryResult] = None
    try:
        if meetings is not None:
            async with AsyncSessionLocal() as db:
                entry = await crud.add_briefing_entry(
                    db, run_id, conversation_id=None, person_id=None, conversation_title=MEETINGS_TITLE,
                    category=MEETINGS_CATEGORY, summary=meetings, sources_json=None,
                )
            persisted += 1
            emit("chat_done", {
                "entry_id": entry.id, "run_id": run_id, "conversation_id": None, "person_id": None,
                "conversation_title": MEETINGS_TITLE, "category": MEETINGS_CATEGORY, "summary": meetings,
                "sources": [],
            })
        for idx, target in enumerate(targets):
            emit("progress", {"current": idx + 1, "total": len(targets), "conversation_title": target.name})
            t_target = _time.monotonic()
            result = await summarize_target(provider, target, since, until, settings, orgs, emit)
            logger.debug("Briefing target %d/%d category=%s conversation_id=%s person_id=%s kind=%s ms=%d",
                         idx + 1, len(targets), target.category, target.conversation_id, target.person_id,
                         result.kind, (_time.monotonic() - t_target) * 1000)
            if result.persistable:
                async with AsyncSessionLocal() as db:
                    entry = await crud.add_briefing_entry(
                        db, run_id, conversation_id=target.conversation_id, person_id=target.person_id,
                        conversation_title=target.name, category=target.category, summary=result.summary,
                        sources_json=json.dumps(result.sources) if result.sources else None,
                    )
                persisted += 1
                ok += result.kind == "ok"
                emit("chat_done", {
                    "entry_id": entry.id, "run_id": run_id, "conversation_id": target.conversation_id,
                    "person_id": target.person_id, "conversation_title": target.name,
                    "category": target.category, "summary": result.summary, "sources": result.sources,
                })
                continue
            failed += 1
            emit("chat_error", {
                "conversation_id": target.conversation_id, "person_id": target.person_id,
                "conversation_title": target.name, "category": target.category,
                "kind": result.kind, "message": result.error,
            })
            if result.aborts_run:
                abort = result
                break
    except asyncio.CancelledError:
        logger.info("Briefing run cancelled run_id=%s ok=%d failed=%d persisted=%d", run_id, ok, failed, persisted)
        await _close_run(run_id, persisted, "partial", "Cancelled")
        raise

    if abort is not None or (failed and ok == 0):
        reason = abort or SummaryResult("llm_error", error="Every summary failed.")
        kept = await _close_run(run_id, persisted if ok else 0, "partial", reason.error)
        emit("error", {"message": reason.error, "kind": reason.kind, "run_id": kept})
        logger.warning("Briefing run failed run_id=%s kept=%s kind=%s ok=%d failed=%d aborted=%s ms=%d",
                       run_id, kept, reason.kind, ok, failed, abort is not None,
                       (_time.monotonic() - started) * 1000)
        return BriefingOutcome("failed", kept, ok, failed, reason.error, reason.kind)

    status = "partial" if failed else "done"
    async with AsyncSessionLocal() as db:
        await crud.finish_briefing_run(db, run_id, status)
    _mark_last_run()
    emit("done", {"run_id": run_id, "status": status, "entries": persisted, "failed": failed})
    logger.info("Briefing run finished run_id=%s status=%s entries=%d ok=%d failed=%d ms=%d",
                run_id, status, persisted, ok, failed, (_time.monotonic() - started) * 1000)
    return BriefingOutcome(status, run_id, ok, failed)


async def _close_run(run_id: int, keep_entries: int, status: str, error: Optional[str]) -> Optional[int]:
    """Keep a run only if it holds at least one real summary; otherwise delete it."""
    async with AsyncSessionLocal() as db:
        if keep_entries and await crud.count_briefing_entries(db, run_id):
            await crud.finish_briefing_run(db, run_id, status, error)
            return run_id
        await crud.delete_briefing_run(db, run_id)
        logger.debug("Briefing run %s deleted: no summaries kept", run_id)
        return None


def start_briefing_job(days: int, *, trigger: str = "manual"):
    """Start (or join) the single briefing job. Returns (EventJob, started)."""
    return start_event_job(
        BRIEFING_JOB_KEY,
        "briefing",
        lambda job: run_briefing(job, days),
        meta={"days": days, "trigger": trigger},
    )


_replace_lock = LoopLock()


async def replace_briefing_job(days: int):
    """Atomically cancel any running briefing, wait for it to finish its
    cleanup, and start a ``days`` run. Serialized by a lock so concurrent
    replaces can't interleave. Returns (EventJob, replaced_job_id | None)."""
    async with _replace_lock:
        old = get_event_job(BRIEFING_JOB_KEY)
        replaced = None
        if old is not None and old.task is not None:
            replaced = old.id
            logger.info("Briefing job %s replaced by a new %d-day run", old.id, days)
            old.task.cancel()
            await asyncio.wait([old.task])
        job, _ = start_briefing_job(days, trigger="manual")
        return job, replaced


async def cleanup_stale_runs() -> None:
    """Runs left 'running' by a crash: keep those with entries as 'partial'."""
    from sqlalchemy import select
    async with AsyncSessionLocal() as db:
        ids = list((await db.execute(
            select(BriefingRun.id).where(BriefingRun.status == "running")
        )).scalars().all())
    if ids:
        logger.info("Closing %d briefing run(s) left running by a previous process", len(ids))
    for run_id in ids:
        await _close_run(run_id, 1, "partial", "Interrupted")


# ---------------------------------------------------------------------------
# Regenerate one entry of a past run
# ---------------------------------------------------------------------------

async def regenerate_entry(job, run_id: int, entry_id: int) -> Optional[dict]:
    async with AsyncSessionLocal() as db:
        run = await crud.get_briefing_run(db, run_id)
        entry = await crud.get_briefing_entry(db, entry_id, run_id=run_id)
        target = await target_for_entry(db, entry) if entry is not None else None
    if run is None or entry is None:
        logger.info("Briefing regenerate skipped run_id=%s entry_id=%s: not found", run_id, entry_id)
        job.emit("error", {"message": "Briefing entry not found", "kind": "not_found"})
        return None
    if entry.category not in ("tracked", "briefing", "important_contact"):
        logger.info("Briefing regenerate skipped entry_id=%s: unsupported category %s", entry_id, entry.category)
        job.emit("error", {"message": f"Unsupported category: {entry.category}", "kind": "invalid"})
        return None
    if target is None:
        logger.info("Briefing regenerate skipped entry_id=%s: target gone", entry_id)
        job.emit("error", {"message": "This entry's conversation or person no longer exists", "kind": "not_found"})
        return None

    provider = get_provider(LLM_ROLE)
    settings = BriefingSettings.load()
    # The run's own window, not "now": regenerating last week's entry must
    # summarize last week.
    until = run.generated_at
    since = until - timedelta(days=run.days or 1)
    job.emit("start", {
        "entry_id": entry.id, "run_id": run_id, "conversation_title": entry.conversation_title,
        "category": entry.category,
    })

    def on_delta(event: str, data: dict) -> None:
        job.emit(event, {**data, "entry_id": entry.id})

    t0 = _time.monotonic()
    result = await summarize_target(provider, target, since, until, settings, None, on_delta)
    logger.info("Briefing regenerate run_id=%s entry_id=%s kind=%s ms=%d", run_id, entry_id, result.kind,
                (_time.monotonic() - t0) * 1000)
    if not result.persistable:
        job.emit("error", {"message": result.error, "kind": result.kind, "entry_id": entry.id})
        return None

    async with AsyncSessionLocal() as db:
        fresh = await crud.get_briefing_entry(db, entry_id)
        if fresh is not None:
            fresh.summary = result.summary
            fresh.sources_json = json.dumps(result.sources) if result.sources else None
            await db.commit()
    payload = {
        "id": entry.id, "run_id": run_id, "conversation_id": entry.conversation_id,
        "person_id": entry.person_id, "conversation_title": entry.conversation_title,
        "category": entry.category, "summary": result.summary, "sources": result.sources,
    }
    job.emit("done", {"entry": payload})
    return payload


def start_regenerate_job(run_id: int, entry_id: int):
    return start_event_job(
        f"briefing-entry:{entry_id}",
        "briefing_entry",
        lambda job: regenerate_entry(job, run_id, entry_id),
        meta={"run_id": run_id, "entry_id": entry_id},
        cancel_when_orphaned=True,
    )


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------

def entry_dict(e) -> dict:
    return {
        "id": e.id,
        "conversation_id": e.conversation_id,
        "person_id": e.person_id,
        "conversation_title": e.conversation_title,
        "category": e.category,
        "summary": e.summary,
        "sources": json.loads(e.sources_json) if e.sources_json else [],
    }


def run_dict(run, entries: list) -> dict:
    return {
        "id": run.id,
        "generated_at": iso_utc(run.generated_at),
        "finished_at": iso_utc(getattr(run, "finished_at", None)),
        "days": run.days,
        "status": getattr(run, "status", "done") or "done",
        "error": getattr(run, "error", None),
        "entries": [entry_dict(e) for e in entries],
    }
