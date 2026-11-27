"""Single owner of logging: files on disk, levels, redaction, crash hooks,
and the asyncio task dump.

The packaged app has no console (stdout/stderr are /dev/null), so anything
not written here is lost. Two tiers:

- Always on: WARNING and above from every logger, uncaught exceptions in any
  thread, unretrieved asyncio exceptions, ``warnings``, and hard crashes
  (``faulthandler`` → ``crash.log``).
- Developer Mode (pref ``developer_mode``, on by default): Mingly's own
  loggers at DEBUG, Telethon and uvicorn at INFO, plus the diagnostics
  heartbeat (``backend.diagnostics``). Toggled at runtime, no restart.

Logs hold ids, counts, states and timings — never message text, email
bodies, phone numbers, tokens or secrets. Call sites follow that rule;
``RedactingFormatter`` is the safety net for what slips through (exception
messages, third-party log lines).

Debugging a stall without a debugger:
- ``format_tasks()`` / ``request_task_dump()``: every asyncio task on the
  server loop with its full await chain (file:line per frame), written to
  the log. Exposed in Settings › Developer Mode and on ``SIGUSR1``.
- ``SIGUSR2``: every thread's Python stack → ``crash.log`` (works even when
  the event loop itself is blocked).
"""

import asyncio
import faulthandler
import logging
import os
import re
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Any, Optional

from backend.config import DATA_DIR

logger = logging.getLogger(__name__)

LOG_DIR = DATA_DIR / "logs"
LOG_FILE = LOG_DIR / "mingly.log"
CRASH_FILE = LOG_DIR / "crash.log"
MAX_BYTES = 20 * 1024 * 1024
BACKUP_COUNT = 10

# Logger levels per tier: (developer mode on, off). Anything not listed
# inherits the root level (WARNING).
_LEVELS = {
    "backend": (logging.DEBUG, logging.WARNING),
    "telethon": (logging.INFO, logging.WARNING),
    "uvicorn.error": (logging.INFO, logging.WARNING),
    "uvicorn.access": (logging.WARNING, logging.WARNING),
    "py.warnings": (logging.WARNING, logging.WARNING),
}

_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s|%(task)s] %(name)s: %(message)s"

_configured = False
_developer_mode = False
_file_handler: Optional[logging.Handler] = None
_crash_file: Optional[IO[str]] = None
_server_loop: Optional[asyncio.AbstractEventLoop] = None


# ── Redaction ────────────────────────────────────────────────────────────────

_REDACTIONS = [
    # key=value / "key": "value" for anything secret-shaped
    (re.compile(
        r"""(?i)\b(access_token|refresh_token|id_token|token|api[_-]?key|apikey|password|passwd|secret|"""
        r"""client_secret|authorization|session(?:_string)?|cookie|code)(["']?\s*[:=]\s*["']?)([^\s"',;}&]+)"""
    ), r"\1\2<redacted>"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer <redacted>"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+"), "<email>"),
    # International phone numbers (+ prefix); bare digit runs stay (ids, timestamps)
    (re.compile(r"\+\d[\d\s\-()]{6,}\d"), "<phone>"),
    # Long opaque blobs (session strings, OAuth tokens, auth keys): 40+ token
    # characters mixing letters and digits, so dash-joined words (file and
    # folder names) survive
    (re.compile(r"(?=[A-Za-z0-9_\-+=]*\d)(?=[A-Za-z0-9_\-+=]*[A-Za-z])[A-Za-z0-9_\-+=]{40,}"), "<blob>"),
]


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Formats the full record (message + traceback), then redacts it."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _TaskNameFilter(logging.Filter):
    """Adds ``record.task``: the current asyncio task's name, or ``-``."""

    def filter(self, record: logging.LogRecord) -> bool:
        name = "-"
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is not None:
            name = task.get_name()
        record.task = name
        return True


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """Rotating file whose every generation is readable by the user only."""

    def _open(self):  # type: ignore[override]
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


# ── Setup ────────────────────────────────────────────────────────────────────

def _ensure_dir() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(LOG_DIR, 0o700)
    except OSError:
        pass


def _apply_levels(developer_mode: bool) -> None:
    for name, (on, off) in _LEVELS.items():
        logging.getLogger(name).setLevel(on if developer_mode else off)


def setup_logging(developer_mode: bool, *, console: Optional[bool] = None) -> None:
    """Configure logging once per process. ``console`` (default: when not a
    packaged app) also echoes to stderr."""
    global _configured, _file_handler, _crash_file
    if _configured:
        set_developer_mode(developer_mode)
        return
    _ensure_dir()

    formatter = RedactingFormatter(_FORMAT)
    task_filter = _TaskNameFilter()

    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    # Replace whatever a library or basicConfig installed: one owner.
    for h in list(root.handlers):
        root.removeHandler(h)

    _file_handler = _PrivateRotatingFileHandler(
        LOG_FILE, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8",
    )
    _file_handler.setFormatter(formatter)
    _file_handler.addFilter(task_filter)
    root.addHandler(_file_handler)

    if console is None:
        console = not getattr(sys, "frozen", False)
    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        stream.addFilter(task_filter)
        root.addHandler(stream)

    # uvicorn and others must propagate to root instead of owning handlers.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "telethon"):
        lg = logging.getLogger(name)
        for h in list(lg.handlers):
            lg.removeHandler(h)
        lg.propagate = True

    logging.captureWarnings(True)
    _install_excepthooks()

    try:
        _crash_file = open(CRASH_FILE, "a", encoding="utf-8")
        os.chmod(CRASH_FILE, 0o600)
        faulthandler.enable(file=_crash_file, all_threads=True)
    except OSError:
        logger.warning("Could not enable crash log at %s", CRASH_FILE, exc_info=True)

    _configured = True
    set_developer_mode(developer_mode, announce=False)


def set_developer_mode(enabled: bool, *, announce: bool = True) -> None:
    """Switch the verbose tier on or off at runtime."""
    global _developer_mode
    changed = enabled != _developer_mode
    _developer_mode = enabled
    _apply_levels(enabled)
    if announce and changed:
        # WARNING so the switch itself is recorded in either tier.
        logger.warning("Developer mode %s", "enabled" if enabled else "disabled")


def developer_mode_enabled() -> bool:
    return _developer_mode


def log_files() -> list[dict[str, Any]]:
    """Log files on disk (newest generation first) with their sizes."""
    if not LOG_DIR.exists():
        return []
    files = sorted(LOG_DIR.iterdir(), key=lambda p: p.name)
    out = []
    for p in files:
        if p.is_file():
            try:
                out.append({"name": p.name, "bytes": p.stat().st_size})
            except OSError:
                continue
    return out


# ── Uncaught exceptions ──────────────────────────────────────────────────────

def _install_excepthooks() -> None:
    previous_sys_hook = sys.excepthook

    def sys_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            previous_sys_hook(exc_type, exc, tb)
            return
        logging.getLogger("backend.uncaught").critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        thread = args.thread.name if args.thread else "?"
        logging.getLogger("backend.uncaught").critical(
            "Uncaught exception in thread %s", thread,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook


def loop_exception_handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    """asyncio's last resort: unretrieved task/future exceptions, callback errors."""
    if sys.is_finalizing():
        # Interpreter shutdown: pending tasks are garbage-collected ("Task was
        # destroyed but it is pending") while daemon threads are frozen,
        # possibly holding a handler's lock — logging here can deadlock the
        # exit. Nothing actionable is lost.
        return
    exc = context.get("exception")
    parts = [str(context.get("message") or "Unhandled asyncio error")]
    for key in ("task", "future", "handle"):
        if key in context:
            parts.append(f"{key}={context[key]!r}")
    logging.getLogger("backend.asyncio").error(
        "; ".join(parts), exc_info=(type(exc), exc, exc.__traceback__) if exc else None,
    )


def attach_to_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Remember the server loop (for task dumps) and route its unhandled
    exceptions here. Call from inside the loop at startup."""
    global _server_loop
    _server_loop = loop
    loop.set_exception_handler(loop_exception_handler)


# ── Task dump ────────────────────────────────────────────────────────────────

def _await_chain(coro: Any, limit: int = 60) -> list[str]:
    """Frames from a task's coroutine down to the innermost await.

    ``Task.get_stack()`` only returns the outermost frame of a suspended
    coroutine; walking ``cr_await`` / ``gi_yieldfrom`` / ``ag_await`` shows
    the exact line each nested coroutine is parked on.
    """
    lines: list[str] = []
    obj = coro
    for _ in range(limit):
        if obj is None:
            break
        frame = getattr(obj, "cr_frame", None) or getattr(obj, "gi_frame", None) or getattr(obj, "ag_frame", None)
        if frame is not None:
            code = frame.f_code
            lines.append(f"    {code.co_filename}:{frame.f_lineno} in {code.co_name}")
        nxt = getattr(obj, "cr_await", None)
        if nxt is None:
            nxt = getattr(obj, "gi_yieldfrom", None)
        if nxt is None:
            nxt = getattr(obj, "ag_await", None)
        if nxt is None:
            if frame is None:
                lines.append(f"    awaiting {type(obj).__name__}")
            break
        nxt = _unwrap_awaitable(nxt)
        if isinstance(nxt, asyncio.Future):
            lines.append(f"    awaiting {nxt!r}"[:400])
            break
        obj = nxt
    return lines


def _unwrap_awaitable(obj: Any) -> Any:
    """Python 3.9 hides what some awaitables wrap: ``await fut`` parks on a
    ``FutureIter`` and ``async for`` on an ``async_generator_asend``. Their
    GC referents are the future / async generator themselves."""
    if type(obj).__name__ not in ("FutureIter", "async_generator_asend", "async_generator_athrow"):
        return obj
    import gc

    for ref in gc.get_referents(obj):
        if isinstance(ref, asyncio.Future) or hasattr(ref, "ag_frame"):
            return ref
    return obj


def format_tasks(loop: Optional[asyncio.AbstractEventLoop] = None) -> str:
    """Every task on ``loop`` (default: the running one) with its await chain.
    Must run on the loop's own thread."""
    loop = loop or asyncio.get_running_loop()
    tasks = sorted(asyncio.all_tasks(loop), key=lambda t: t.get_name())
    out = [f"asyncio task dump: {len(tasks)} task(s)"]
    for t in tasks:
        state = "done" if t.done() else ("cancelling" if t.cancelled() else "pending")
        out.append(f"- {t.get_name()} [{state}] {getattr(t.get_coro(), '__qualname__', type(t.get_coro()).__name__)}")
        out.extend(_await_chain(t.get_coro()))
    return "\n".join(out)


def log_task_dump(reason: str) -> str:
    """Dump tasks of the running loop into the log (always, at WARNING)."""
    text = format_tasks()
    logger.warning("Task dump (%s)\n%s", reason, text)
    return text


def request_task_dump(reason: str) -> bool:
    """Thread-safe: schedule a dump on the server loop. False when no loop
    is attached or it is closed."""
    loop = _server_loop
    if loop is None or loop.is_closed():
        return False
    loop.call_soon_threadsafe(log_task_dump, reason)
    return True


def install_signal_handlers() -> None:
    """Main thread only, before any other thread starts. SIGUSR1 → asyncio
    task dump into mingly.log; SIGUSR2 → every thread's stack into crash.log
    (C level, works even when the event loop is blocked).

    Python runs signal handlers only on the main thread, which in the app is
    pywebview's Cocoa run loop (native code, so a handler would never run).
    SIGUSR1 is therefore blocked here — threads started later inherit the
    mask — and received by a dedicated ``sigwait`` thread instead. The
    handler stays installed so a thread that predates the mask can't take
    the default action (terminating the process)."""
    if threading.current_thread() is not threading.main_thread():
        return
    try:
        signal.signal(signal.SIGUSR1, lambda *_: request_task_dump("SIGUSR1"))
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        threading.Thread(target=_sigusr1_waiter, name="sigusr1-waiter", daemon=True).start()
    except (ValueError, OSError, AttributeError):
        logger.warning("Could not install SIGUSR1 task-dump handler", exc_info=True)
    if _crash_file is not None:
        try:
            faulthandler.register(signal.SIGUSR2, file=_crash_file, all_threads=True)
        except (ValueError, OSError, RuntimeError):
            logger.warning("Could not install SIGUSR2 thread-dump handler", exc_info=True)


def _sigusr1_waiter() -> None:
    while True:
        signal.sigwait({signal.SIGUSR1})
        if not request_task_dump("SIGUSR1"):
            logger.warning("SIGUSR1: no server event loop to dump yet")


def dump_threads(reason: str) -> None:
    """Every thread's Python stack into crash.log (no event loop needed)."""
    if _crash_file is None:
        return
    try:
        _crash_file.write(f"\n--- thread dump: {reason} ---\n")
        _crash_file.flush()
        faulthandler.dump_traceback(file=_crash_file, all_threads=True)
    except (OSError, ValueError):
        logger.warning("Thread dump to %s failed", CRASH_FILE, exc_info=True)


def log_dir() -> Path:
    return LOG_DIR
