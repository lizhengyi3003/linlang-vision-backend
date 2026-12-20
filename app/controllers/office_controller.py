"""FR-06 缉私办通 REST 控制器（历史消息、在线人数、文本/表情与图片上传）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from app.controllers.deps import get_container, require_user
from app.services.security_service import AuthUser

router = APIRouter(prefix="/api/office")


class TextMessagePayload(BaseModel):
    msg_type: str = "text"  # text | emoji
    content: str


@router.get("/messages")
def list_messages(request: Request, limit: int = Query(100, ge=1, le=500), _actor: AuthUser = Depends(require_user)):
    return {"messages": get_container(request).office.list_recent_messages(limit=limit)}


@router.get("/online")
def online_users(request: Request, _actor: AuthUser = Depends(require_user)):
    return get_container(request).presence.online_snapshot()


@router.post("/messages")
def send_message(payload: TextMessagePayload, request: Request, actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).office.send_text_or_emoji(
            actor,
            msg_type=payload.msg_type,
            content=payload.content,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/messages/image")
async def send_image(
    request: Request,
    file: UploadFile = File(...),
    caption: str = Form(""),
    actor: AuthUser = Depends(require_user),
):
    raw = await file.read()
    try:
        return get_container(request).office.send_image(
            actor,
            filename=file.filename or "image.jpg",
            raw_bytes=raw,
            caption=caption,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
