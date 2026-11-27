import asyncio
import logging
import subprocess
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend.connectors.manager import manager
from backend.secrets import (
    vault_status, initialize_vault, unlock as unlock_vault_fn, reset_vault, lock as lock_vault_fn,
)
from backend.api.dependencies import require_session_token, revoke_session
from backend.sessions import generate_session_token
from backend.tasks import spawn
from backend.api.mcp import clear_mcp_sessions

logger = logging.getLogger(__name__)

router = APIRouter()

# Every auth route except the vault bootstrap ones (status/init/unlock/reset)
# requires the session token: without it any web page could lock the vault or
# make the op CLI read secrets. Channel sign-in lives in ``/api/accounts``.
protected = [Depends(require_session_token)]

# How long unlock waits for the connectors to connect before answering
# anyway; the start keeps going in the background and reports via
# `connector_status` / `telegram_status`.
UNLOCK_START_TIMEOUT = 12


class ResolveRequest(BaseModel):
    reference: str


class VaultPasswordRequest(BaseModel):
    password: str


class VaultResetRequest(BaseModel):
    confirm: str = ""


async def _start_connectors_bounded() -> None:
    """Start every configured connector, waiting at most UNLOCK_START_TIMEOUT.

    Connect + authorize + handler registration are fast; syncing always runs in
    the background. A slow network must not hang the unlock screen, so after
    the timeout the start continues detached."""
    if not any(c.is_configured() for c in manager.all()):
        logger.info("Unlock: no configured connectors to start")
        return
    started = time.monotonic()
    task = spawn(manager.start_all(), name="connectors_start_all")
    try:
        await asyncio.wait_for(asyncio.shield(task), UNLOCK_START_TIMEOUT)
        logger.info("Unlock: connectors started in %.0fms", (time.monotonic() - started) * 1000)
    except asyncio.TimeoutError:
        logger.warning("Connector start still in progress after %ss; continuing in background", UNLOCK_START_TIMEOUT)


# ── Vault endpoints ───────────────────────────────────────────────────────────

@router.get("/vault-status")
async def get_vault_status():
    return {"status": vault_status()}


@router.post("/vault/init")
async def init_vault(req: VaultPasswordRequest):
    if vault_status() != "unset":
        logger.warning("Vault init refused: already initialized")
        raise HTTPException(status_code=400, detail="Vault already initialized")
    if len(req.password) < 6:
        logger.info("Vault init refused: password too short")
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    initialize_vault(req.password)
    token = generate_session_token()
    return {"success": True, "session_token": token}


@router.post("/vault/unlock")
async def do_unlock_vault(req: VaultPasswordRequest):
    already_unlocked = vault_status() == "unlocked"
    # VaultCorruptError propagates to the app-wide handler (409, code "vault_corrupt").
    if not unlock_vault_fn(req.password):
        raise HTTPException(status_code=400, detail={"message": "Incorrect password", "code": "vault_wrong_password"})
    token = generate_session_token()
    logger.info("Vault unlock via API (already unlocked: %s)", already_unlocked)
    if already_unlocked:
        # Re-unlock (second window, double Enter): only issue a token. The
        # runtime is idempotent, so make sure it is up without re-initialising.
        spawn(manager.start_all(), name="connectors_start_all")
    else:
        await _start_connectors_bounded()
    return {"success": True, "session_token": token}


@router.post("/vault/reset")
async def do_reset_vault(req: VaultResetRequest):
    """Destroy the vault. Callable without a session token (the user forgot
    the password), so it requires a typed confirmation instead."""
    if req.confirm != "RESET":
        logger.info("Vault reset refused: confirmation missing")
        raise HTTPException(status_code=400, detail='Type "RESET" to confirm')

    logger.warning("Vault reset via API: stopping connectors")
    await manager.stop_all()
    clear_mcp_sessions()
    reset_vault()
    # Revoke every session token and close every WebSocket.
    await revoke_session()
    return {"success": True}


@router.post("/lock", dependencies=protected)
async def do_lock_vault():
    """Lock the vault: stop every connector (dropping in-memory sessions),
    forget the decrypted secrets (lock listeners drop derived caches, tokens
    and MCP sessions), then revoke every session token and close every
    WebSocket."""
    logger.info("Vault lock via API: stopping connectors")
    await manager.stop_all()
    lock_vault_fn()
    await revoke_session()
    return {"success": True}


# ── Secret references ─────────────────────────────────────────────────────────

@router.post("/resolve-1password", dependencies=protected)
async def auth_resolve_1password(req: ResolveRequest):
    """Resolve a 1Password secret reference (op://vault/item/field) via the op CLI."""
    ref = req.reference.strip()
    if not ref.startswith("op://"):
        raise HTTPException(status_code=400, detail="Not a 1Password reference (must start with op://)")
    try:
        result = subprocess.run(
            ["op", "read", ref],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            logger.warning("1Password reference resolve failed (op exit %d)", result.returncode)
            raise HTTPException(
                status_code=400,
                detail=result.stderr.strip() or "Failed to resolve 1Password reference",
            )
        return {"value": result.stdout.strip()}
    except FileNotFoundError:
        logger.warning("1Password CLI (op) not found")
        raise HTTPException(status_code=400, detail="1Password CLI (op) not found. Install it from 1password.com/downloads/command-line/")
    except subprocess.TimeoutExpired:
        logger.warning("1Password CLI timed out")
        raise HTTPException(status_code=408, detail="1Password CLI timed out. Make sure 1Password is unlocked.")
