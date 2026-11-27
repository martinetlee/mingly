"""backend/logs.py: files, levels, redaction, crash hooks, task dump; and the
Developer Mode / diagnostics routes."""

import asyncio
import logging
import stat
import sys
import threading

import pytest

from backend import diagnostics, logs
from backend import prefs as prefs_mod


@pytest.fixture
def fresh_logging(monkeypatch):
    """Run setup_logging for real, then restore the process's logging state."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    saved_levels = {name: logging.getLogger(name).level for name in logs._LEVELS}
    saved_hooks = (sys.excepthook, threading.excepthook)
    monkeypatch.setattr(logs, "_configured", False)
    monkeypatch.setattr(logs, "_developer_mode", False)
    monkeypatch.setattr(logs, "_file_handler", None)
    monkeypatch.setattr(logs, "_crash_file", None)
    yield
    for h in list(root.handlers):
        if h not in saved_handlers:
            h.close()
        root.removeHandler(h)
    for h in saved_handlers:
        root.addHandler(h)
    root.setLevel(saved_level)
    for name, level in saved_levels.items():
        logging.getLogger(name).setLevel(level)
    sys.excepthook, threading.excepthook = saved_hooks
    logging.captureWarnings(False)
    import faulthandler
    faulthandler.disable()
    if logs._crash_file is not None:
        logs._crash_file.close()


def _flush():
    for h in logging.getLogger().handlers:
        h.flush()


def _log_text() -> str:
    _flush()
    return logs.LOG_FILE.read_text()


def test_files_are_private(fresh_logging):
    logs.setup_logging(True, console=False)
    logging.getLogger("backend.test").warning("hello")
    assert logs.LOG_FILE.exists() and logs.CRASH_FILE.exists()
    assert stat.S_IMODE(logs.LOG_DIR.stat().st_mode) == 0o700
    assert stat.S_IMODE(logs.LOG_FILE.stat().st_mode) == 0o600
    assert stat.S_IMODE(logs.CRASH_FILE.stat().st_mode) == 0o600
    assert logs._file_handler.maxBytes == logs.MAX_BYTES
    assert logs._file_handler.backupCount == logs.BACKUP_COUNT


def test_developer_mode_controls_verbosity_at_runtime(fresh_logging):
    logs.setup_logging(True, console=False)
    log = logging.getLogger("backend.test")
    log.debug("verbose-on")
    logs.set_developer_mode(False)
    log.debug("verbose-off")
    log.warning("warning-off")
    logging.getLogger("thirdparty").info("thirdparty-info")
    text = _log_text()
    assert "verbose-on" in text
    assert "verbose-off" not in text
    assert "warning-off" in text  # errors tier is always on
    assert "thirdparty-info" not in text
    assert "Developer mode disabled" in text  # the switch itself is recorded


def test_redaction_covers_messages_and_tracebacks(fresh_logging):
    logs.setup_logging(True, console=False)
    log = logging.getLogger("backend.test")
    log.warning("user a.b@gmail.com phone +886 933 592 674 token=abc123 conv 580703296")
    try:
        raise ValueError("Bearer eyJhbGciOiJIUzI1NiJ9.payload for x@y.com")
    except ValueError:
        log.exception("failed")
    text = _log_text()
    for leaked in ("a.b@gmail.com", "933 592 674", "abc123", "eyJhbGci", "x@y.com"):
        assert leaked not in text
    assert "<email>" in text and "<phone>" in text and "token=<redacted>" in text
    assert "conv 580703296" in text  # ids survive


def test_uncaught_thread_exception_is_logged(fresh_logging):
    logs.setup_logging(False, console=False)

    def boom():
        raise RuntimeError("thread blew up")

    t = threading.Thread(target=boom, name="worker-x")
    t.start()
    t.join()
    text = _log_text()
    assert "Uncaught exception in thread worker-x" in text
    assert "RuntimeError: thread blew up" in text


def test_lines_carry_the_asyncio_task_name(fresh_logging):
    logs.setup_logging(True, console=False)

    async def main():
        logging.getLogger("backend.test").info("inside task")

    async def runner():
        await asyncio.create_task(main(), name="my_named_task")

    asyncio.run(runner())
    assert "|my_named_task] backend.test: inside task" in _log_text()


@pytest.mark.asyncio
async def test_task_dump_shows_the_innermost_await():
    fut = asyncio.get_running_loop().create_future()

    async def inner():
        await fut

    async def outer():
        await inner()

    async def agen():
        while True:
            await asyncio.sleep(3600)
            yield 1

    async def consumer():
        async for _ in agen():
            pass

    t1 = asyncio.create_task(outer(), name="hung_on_future")
    t2 = asyncio.create_task(consumer(), name="hung_in_async_for")
    await asyncio.sleep(0)
    try:
        text = logs.format_tasks()
        block = text.split("- hung_on_future")[1].split("\n- ")[0]
        assert "in outer" in block and "in inner" in block and "awaiting <Future pending" in block
        block = text.split("- hung_in_async_for")[1].split("\n- ")[0]
        assert "in consumer" in block and "in agen" in block and "in sleep" in block
    finally:
        t1.cancel()
        t2.cancel()


def test_loop_exception_handler_logs_unretrieved_errors(fresh_logging):
    logs.setup_logging(False, console=False)

    async def fails():
        raise KeyError("lost")

    async def main():
        logs.attach_to_loop(asyncio.get_running_loop())
        t = asyncio.ensure_future(fails())
        await asyncio.sleep(0.01)
        del t  # never awaited: asyncio reports it through the handler on GC
        import gc
        gc.collect()

    asyncio.run(main())
    text = _log_text()
    assert "Task exception was never retrieved" in text
    assert "KeyError: 'lost'" in text


def test_request_task_dump_without_loop_is_a_noop(monkeypatch):
    monkeypatch.setattr(logs, "_server_loop", None)
    assert logs.request_task_dump("test") is False


# ── Routes ───────────────────────────────────────────────────────────────────

@pytest.fixture
def isolated_prefs(tmp_path, monkeypatch):
    monkeypatch.setattr(prefs_mod, "PREFS_FILE", tmp_path / "prefs.json")
    prefs_mod.invalidate_cache()
    yield
    prefs_mod.invalidate_cache()


@pytest.mark.asyncio
async def test_developer_mode_defaults_on_and_switches(api, isolated_prefs, monkeypatch):
    calls = []
    monkeypatch.setattr(logs, "set_developer_mode", lambda on, **_: calls.append(("logs", on)))
    monkeypatch.setattr(diagnostics, "set_heartbeat", lambda on: calls.append(("heartbeat", on)))

    r = await api.get("/api/settings/prefs/developer-mode")
    assert r.status_code == 200 and r.json() == {"enabled": True}

    r = await api.post("/api/settings/prefs/developer-mode", json={"enabled": False})
    assert r.json() == {"enabled": False}
    assert prefs_mod.get_developer_mode() is False
    assert calls == [("logs", False), ("heartbeat", False)]


@pytest.mark.asyncio
async def test_diagnostics_info_and_dump(api, isolated_prefs):
    logs.LOG_DIR.mkdir(parents=True, exist_ok=True)
    (logs.LOG_DIR / "mingly.log").write_text("x" * 10)
    r = await api.get("/api/settings/diagnostics")
    body = r.json()
    assert body["developer_mode"] is True
    assert body["log_dir"] == str(logs.LOG_DIR)
    assert {"name": "mingly.log", "bytes": 10} in body["log_files"]

    r = await api.post("/api/settings/diagnostics/dump")
    assert r.status_code == 200
    body = r.json()
    assert body["tasks"].startswith("asyncio task dump:")
    assert isinstance(body["connectors"], list)


@pytest.mark.asyncio
async def test_heartbeat_reports_each_connector(monkeypatch):
    from backend.connectors.base import ConnectorStatus
    from backend.connectors.manager import manager

    class Fake:
        account_key = "fake:7"
        account_id = 7

        def status(self):
            return ConnectorStatus(state="ready")

        def diagnostics(self):
            return {"loop_running": False}

    class Broken(Fake):
        account_key = "broken:8"

        def diagnostics(self):
            raise RuntimeError("nope")

    async def last():
        return {}

    monkeypatch.setattr(manager, "all", lambda: [Fake(), Broken()])
    monkeypatch.setattr(diagnostics, "_last_message_by_account", last)
    snaps = await diagnostics.heartbeat()
    assert snaps[0] == {"account": "fake:7", "state": "ready", "error": None,
                        "last_stored_message_age": None, "messages": 0, "loop_running": False}
    assert snaps[1]["diagnostics_error"] == "RuntimeError('nope')"


def test_sigusr1_dumps_tasks_while_main_thread_is_in_native_code(tmp_path):
    """In the app the main thread sits in pywebview's Cocoa loop, where Python
    signal handlers never run; the sigwait thread must still deliver the dump.
    The subprocess parks its main thread in a native lock wait meanwhile, and
    must also exit cleanly (no shutdown deadlock in the loop exception handler)."""
    import os
    import subprocess
    import textwrap

    script = textwrap.dedent('''
        import asyncio, os, signal, sys, threading
        from backend import logs
        logs.setup_logging(True, console=False)
        logs.install_signal_handlers()

        async def parked():
            await asyncio.Event().wait()

        def serve():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            async def main():
                logs.attach_to_loop(asyncio.get_running_loop())
                asyncio.create_task(parked(), name="parked_forever")
                ready.set()
                await asyncio.sleep(30)
            loop.run_until_complete(main())

        ready = threading.Event()
        threading.Thread(target=serve, daemon=True).start()
        ready.wait(10)
        os.kill(os.getpid(), signal.SIGUSR1)
        held = threading.Lock(); held.acquire()
        held.acquire(True, 3)  # 3 s native wait on the main thread, like a Cocoa run loop
        logs._file_handler.flush()
    ''')
    data = tmp_path / "data"
    data.mkdir()
    env = dict(os.environ, MINGLY_DATA_DIR=str(data))
    r = subprocess.run([sys.executable, "-c", script], env=env, cwd=str(__import__("pathlib").Path(__file__).parent.parent),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    text = (data / "logs" / "mingly.log").read_text()
    assert "Task dump (SIGUSR1)" in text
    assert "parked_forever" in text and "in parked" in text
