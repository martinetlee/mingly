import logging
import json
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.lookups import conversation_or_404
from backend.db import crud
from backend.db.database import get_db

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _tag_dict(t, conversation_count: Optional[int] = None) -> dict:
    d = {"id": t.id, "name": t.name, "color": t.color, "category": t.category, "is_default": t.is_default}
    if conversation_count is not None:
        d["conversation_count"] = conversation_count
    return d


# ---------------------------------------------------------------------------
# Global tag management — /api/tags
# ---------------------------------------------------------------------------

class CreateTagRequest(BaseModel):
    name: str
    color: Optional[str] = "slate"
    category: Optional[str] = None


class UpdateTagRequest(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    category: Optional[str] = None


def _locked(e: "crud.StageTagLocked") -> HTTPException:
    return HTTPException(status_code=409, detail={"code": e.code, "message": str(e)})


@router.get("/tags")
async def list_tags(include_stage: bool = False, db: AsyncSession = Depends(get_db)):
    """User tags. Board-column stage tags are internal and only listed with
    include_stage=true (e.g. column-name autocomplete)."""
    rows = await crud.get_all_tags_with_counts(db, include_stage=include_stage)
    return [_tag_dict(t, conversation_count=count) for t, count in rows]


@router.post("/tags")
async def create_tag(req: CreateTagRequest, db: AsyncSession = Depends(get_db)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Tag name cannot be empty")
    color = req.color or "slate"
    category = req.category.strip() if req.category else None
    try:
        tag = await crud.create_tag(db, name=name, color=color, category=category)
    except crud.NameConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _tag_dict(tag)


@router.put("/tags/{tag_id}")
async def update_tag(tag_id: int, req: UpdateTagRequest, db: AsyncSession = Depends(get_db)):
    try:
        tag = await crud.update_tag(db, tag_id, name=req.name, color=req.color, category=req.category)
    except crud.StageTagLocked as e:
        raise _locked(e)
    except crud.NameConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not tag:
        raise HTTPException(status_code=404, detail="Tag not found")
    return _tag_dict(tag)


@router.delete("/tags/{tag_id}")
async def delete_tag(tag_id: int, db: AsyncSession = Depends(get_db)):
    try:
        deleted = await crud.delete_tag(db, tag_id)
    except crud.StageTagLocked as e:
        raise _locked(e)
    if not deleted:
        raise HTTPException(status_code=404, detail="Tag not found")
    return {"success": True}


# ---------------------------------------------------------------------------
# Per-conversation tags — /api/conversations/{conversation_id}/tags
# ---------------------------------------------------------------------------

class AddTagRequest(BaseModel):
    tag_id: int


@router.get("/conversations/{conversation_id}/tags")
async def get_conversation_tags(conversation_id: int, db: AsyncSession = Depends(get_db)):
    await conversation_or_404(db, conversation_id)
    # Board placement (stage tags) is shown on boards, not as conversation tags
    tags = await crud.get_tags_for_conversation(db, conversation_id, include_stage=False)
    return [_tag_dict(t) for t in tags]


@router.post("/conversations/{conversation_id}/tags")
async def add_tag(conversation_id: int, req: AddTagRequest, db: AsyncSession = Depends(get_db)):
    await conversation_or_404(db, conversation_id)
    try:
        ct = await crud.add_tag_to_conversation(db, conversation_id, req.tag_id)
    except crud.StageTagLocked as e:
        raise _locked(e)
    if ct is None:
        raise HTTPException(status_code=404, detail="Tag not found")
    return {"success": True}


@router.delete("/conversations/{conversation_id}/tags/{tag_id}")
async def remove_tag(conversation_id: int, tag_id: int, db: AsyncSession = Depends(get_db)):
    try:
        removed = await crud.remove_tag_from_conversation(db, conversation_id, tag_id)
    except crud.StageTagLocked as e:
        raise _locked(e)
    if not removed:
        raise HTTPException(status_code=404, detail="Tag not assigned to this conversation")
    return {"success": True}


# ---------------------------------------------------------------------------
# LLM tag suggestion — /api/conversations/{conversation_id}/tags/suggest
# ---------------------------------------------------------------------------

@router.post("/conversations/{conversation_id}/tags/suggest")
async def suggest_tags(conversation_id: int, db: AsyncSession = Depends(get_db)):
    """Ask the LLM to suggest tags for a conversation based on its title and recent messages."""
    conv = await conversation_or_404(db, conversation_id)

    # Stage tags are board internals: never offered, never suggested
    all_tags = [t for t in await crud.get_all_tags(db) if t.category != crud.STAGE_CATEGORY]
    conv_tags = await crud.get_tags_for_conversation(db, conversation_id, include_stage=False)
    conv_tag_names = {t.name for t in conv_tags}
    conv_tag_keys = {t.name.strip().lower() for t in conv_tags}
    all_tag_names = [t.name for t in all_tags]

    window = await crud.get_message_window(db, conversation_id, limit=20)
    messages_text = "\n".join(
        f"{m.sender_name or 'Me'}: {(m.text or '').strip()[:120]}"
        for m, *_ in window["rows"] if (m.text or "").strip()
    ) or "(no messages yet)"

    system_prompt = (
        "You are a chat organizer. Given a conversation's name and recent messages, "
        "suggest 1–3 relevant tags from the provided list or propose new short ones. "
        "If the conversation is a group, its name typically implies many of the tags. "
        "Respond ONLY with a JSON array: "
        '[{"name": "...", "color": "...", "reason": "..."}]. '
        "Use color values from: indigo, emerald, rose, amber, violet, sky, slate. "
        "Do not include tags already assigned to the conversation."
    )
    user_prompt = (
        f"Conversation name: {conv.title}\n"
        f"Already assigned tags: {', '.join(conv_tag_names) or 'none'}\n"
        f"Available tags: {', '.join(all_tag_names) or 'none'}\n"
        f"Recent messages:\n{messages_text}"
    )

    await db.commit()  # end the read transaction before the (slow) LLM call

    # Try LLM — fall back gracefully
    try:
        from backend.llm.base import ChatMessage
        from backend.llm.resolve import LLMUnavailable, get_provider

        try:
            provider = get_provider()
        except LLMUnavailable:
            logger.debug("Tag suggestions skipped: no LLM configured")
            return []
        response = await provider.complete(
            [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=user_prompt),
            ],
            max_tokens=256,
            temperature=0.4,
        )
        raw = response.content.strip()

        # Extract JSON array from response (handle markdown code blocks)
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        if not match:
            logger.info("Tag suggestions: LLM reply had no JSON array (%d chars)", len(raw))
            return []

        suggestions = json.loads(match.group())
        valid_colors = {"indigo", "emerald", "rose", "amber", "violet", "sky", "slate"}
        result = []
        for s in suggestions:
            if not isinstance(s, dict) or "name" not in s:
                continue
            name = str(s.get("name", "")).strip()
            color = str(s.get("color", "slate")).strip()
            reason = str(s.get("reason", "")).strip()
            if not name or name.lower() in conv_tag_keys:
                continue
            if color not in valid_colors:
                color = "slate"
            result.append({"name": name, "color": color, "reason": reason})
        logger.debug("Tag suggestions: %d valid of %d proposed", len(result), len(suggestions))
        return result[:3]

    except Exception:
        logger.warning("Tag suggestions failed", exc_info=True)
        return []
