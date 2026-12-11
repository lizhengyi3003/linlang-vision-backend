"""FR-07 缉私智能体控制器（文字问答、单图研判、会话留存与清空）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile

from app.controllers.deps import get_container, require_user
from app.services.security_service import AuthUser

router = APIRouter(prefix="/api/agent")


@router.get("/history")
def agent_history(request: Request, actor: AuthUser = Depends(require_user)):
    return {"messages": get_container(request).agent.list_history(actor)}


@router.post("/ask")
async def agent_ask(
    request: Request,
    question: str = Form(""),
    images: list[UploadFile] = File(default=[]),
    actor: AuthUser = Depends(require_user),
):
    parsed_images: list[tuple[str, bytes]] = []
    for img in images:
        if img.filename or img.size:
            raw = await img.read()
            parsed_images.append((img.filename or "image.jpg", raw))
    try:
        return get_container(request).agent.ask(actor, question=question, images=parsed_images)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.delete("/history")
def agent_clear(request: Request, actor: AuthUser = Depends(require_user)):
    cleared = get_container(request).agent.clear_history(actor)
    return {"ok": True, "cleared_count": cleared}
