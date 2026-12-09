import asyncio
import logging
import sys
import threading

from backend import logs, prefs as _prefs

# First, before anything can log: the packaged app has no console, so a log
# file is the only place errors survive (backend/logs.py). Tests keep their
# own logging.
if "pytest" not in sys.modules:
    logs.setup_logging(_prefs.get_developer_mode())

from backend.api.router import create_app  # noqa: E402
from backend.config import API_HOST, API_PORT  # noqa: E402
from backend.db.startup import init_db  # noqa: E402
from backend.connectors.manager import manager  # noqa: E402
from backend.llm.registry import get_registry  # noqa: E402
from backend.llm.config import load_registry_config  # noqa: E402
from backend.briefing_scheduler import start_briefing_scheduler  # noqa: E402
from backend.catchup_summary_scheduler import start_catchup_summary_scheduler  # noqa: E402
from backend.scam.pipeline import init_pipeline_manager  # noqa: E402
from backend.scam.service import init_scam_service  # noqa: E402
from backend.tasks import spawn  # noqa: E402
from backend.features import shield_enabled  # noqa: E402

logger = logging.getLogger("backend.main")

app = create_app()


def _log_startup_banner() -> None:
    import os
    import platform
    from datetime import datetime

    from backend.config import DATA_DIR

    build = "dev"
    if getattr(sys, "frozen", False):
        try:
            build = datetime.fromtimestamp(os.path.getmtime(sys.executable)).isoformat(timespec="seconds")
        except OSError:
            build = "unknown"
    from importlib import metadata

    def version(dist: str) -> str:
        try:
            return metadata.version(dist)
        except metadata.PackageNotFoundError:
            return "?"
    # WARNING so the banner lands in the log in either tier: every session
    # in the file starts with what was running.
    logger.warning(
        "Mingly starting: pid=%s port=%s build=%s data_dir=%s python=%s macos=%s "
        "telethon=%s fastapi=%s sqlalchemy=%s developer_mode=%s",
        os.getpid(), API_PORT, build, DATA_DIR, platform.python_version(), platform.mac_ver()[0] or "?",
        version("telethon"), version("fastapi"), version("sqlalchemy"), logs.developer_mode_enabled(),
    )


def _start_shield() -> None:
    """Scam detection: tool registry (loads the ML ensemble), pipeline, cloud
    sync (owns its daily loop via vault unlock/lock listeners), the detection
    client, and resuming interrupted checks. Skipped while Shield is disabled."""
    import importlib
    importlib.import_module("backend.scam.tools")  # triggers auto-registration of tools
    init_pipeline_manager()

    from backend.scam.cloud_sync import init_cloud_sync_manager
    init_cloud_sync_manager()

    from backend.scam.settings import build_scam_client
    init_scam_service(build_scam_client())
    from backend.scam.queue import resume_pending_checks
    spawn(resume_pending_checks(), name="resume_pending_scam_requests")


@app.on_event("startup")
async def on_startup():
    logs.attach_to_loop(asyncio.get_running_loop())
    _log_startup_banner()
    await init_db()
    logger.info("Database ready")

    # Restore LLM registry from persisted config
    cfg = load_registry_config()
    registry = get_registry()
    for instance_cfg in cfg.instances:
        try:
            registry.add(instance_cfg)
        except Exception:
            logger.warning("Skipping LLM instance %r from config", getattr(instance_cfg, "name", "?"), exc_info=True)
    # Start the background briefing scheduler (runs regardless of Telegram auth)
    start_briefing_scheduler()
    # Start the catch-up summary scheduler
    start_catchup_summary_scheduler()

    if shield_enabled():
        _start_shield()

    # Clear media files truncated by the old non-atomic downloader before the
    # UI can be served them (local-only; no Telegram needed).
    from backend.media import audit_media_files
    spawn(audit_media_files(), name="media_audit")

    # The vault is normally still locked here (credentials unavailable), in
    # which case unlock starts the connectors. If it is already unlocked (dev
    # reload), start now — in the background so startup never blocks on it.
    from backend.secrets import vault_status
    if vault_status() == "unlocked":
        spawn(manager.start_all(), name="startup_connectors")

    from backend.diagnostics import start_diagnostics
    start_diagnostics()
    logger.info("Startup complete")


@app.on_event("shutdown")
async def on_shutdown():
    logger.warning("Mingly shutting down")
    await manager.stop_all()

if __name__ == "__main__":
    import uvicorn
    import webview

    from backend.instance import (
        InstanceAlreadyRunning, acquire_instance_lock, focus_existing_instance,
        set_focus_callback, wait_until_ready,
    )

    # Single instance: a second launch focuses the running window instead of
    # silently starting on another port (which would change the origin).
    try:
        acquire_instance_lock(API_PORT)
    except InstanceAlreadyRunning as e:
        logger.warning("Another instance is running (pid %s, port %s); focusing it and exiting", e.pid, e.port)
        focus_existing_instance(e.port)
        sys.exit(0)

    logs.install_signal_handlers()
    # log_config=None: uvicorn logs through our handlers (backend/logs.py)
    # instead of installing its own stderr config.
    server = uvicorn.Server(uvicorn.Config(app, host=API_HOST, port=API_PORT, log_config=None))

    def run_server():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(server.serve())

    t = threading.Thread(target=run_server, daemon=True)
    t.start()

    # Wait for the readiness signal (migrations may take a while); bail out
    # if the server thread died during startup.
    if not wait_until_ready(API_PORT, t):
        logger.critical("Mingly failed to start (server never became ready); see the traceback above")
        sys.exit(1)

    # Expose Python functions to JavaScript via window.pywebview.api
    import webbrowser

    class JsApi:
        def open_url(self, url):
            """Open an external URL in the system's default browser."""
            if url and (url.startswith("http://") or url.startswith("https://")):
                webbrowser.open(url)

        def save_file_dialog(self, temp_path, suggested_name):
            """Open a native save dialog, copy temp file to user-chosen location."""
            import shutil
            try:
                result = window.create_file_dialog(
                    webview.SAVE_DIALOG,
                    save_filename=suggested_name,
                )
                if result:
                    dest = result if isinstance(result, str) else result[0]
                    shutil.copy2(temp_path, dest)
                    return dest
            except Exception:
                logger.exception("Save dialog failed")
            return None

    window = webview.create_window(
        "Mingly",
        f"http://{API_HOST}:{API_PORT}",
        width=1280,
        height=800,
        min_size=(900, 600),
        js_api=JsApi(),
    )

    set_focus_callback(lambda: (window.restore(), window.show()))

    # Cmd+W / the close button minimize to the Dock; Cmd+Q quits.
    from backend.window_close import minimize_on_close
    window.events.closing += minimize_on_close(window)

    # Register the window so notification clicks can navigate to chats
    from backend.notify import set_webview_window
    set_webview_window(window)

    webview.start()

    # Window closed: let uvicorn run its lifespan shutdown (connectors stop,
    # WebSocket close, engine.dispose) instead of killing the daemon thread
    # mid-write. Bounded so a stuck shutdown can't hang the quit.
    server.should_exit = True
    t.join(timeout=15)
    if t.is_alive():
        logger.error("Server shutdown timed out after 15s; exiting anyway")
        logs.dump_threads("shutdown timed out")  # where it hung, for next time
