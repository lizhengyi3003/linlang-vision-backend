"""FR-04 人流统计控制器（YuNet + MediaPipe + YOLO11n）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from app.controllers.deps import get_container, require_user
from app.services.security_service import AuthUser
from app.services.vision_service import VisionService

router = APIRouter(prefix="/api/flow")


class FlowStartPayload(BaseModel):
    camera_source: str
    open_stream: bool = True


@router.get("/status")
def flow_status(
    request: Request,
    session_id: str | None = Query(None),
    actor: AuthUser = Depends(require_user),
):
    container = get_container(request)
    if session_id is None:
        latest_session = container.flow.latest_session()
    else:
        if len(request.query_params.getlist("session_id")) != 1:
            raise HTTPException(status_code=400, detail="人流统计会话编号无效")
        try:
            latest_session = container.flow.owned_session(actor, session_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="人流统计会话编号无效") from None
        if latest_session is None:
            raise HTTPException(status_code=404, detail="人流统计会话不存在或不可访问")
    return {
        "models": container.vision.model_status_summary(),
        "latest_session": latest_session,
    }


@router.post("/start")
def start_flow(payload: FlowStartPayload, request: Request, actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).flow.start_flow(
            actor,
            camera_source=payload.camera_source,
            open_stream=payload.open_stream,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/{session_id}/frame")
async def submit_flow_frame(
    session_id: str,
    request: Request,
    file: UploadFile = File(...),
    observed_at: float | None = Query(None),
    _actor: AuthUser = Depends(require_user),
):
    raw = await file.read()
    try:
        frame = VisionService.decode_image_bytes(raw)
        return get_container(request).flow.process_flow_frame(session_id, frame, observed_at=observed_at)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/{session_id}/stop")
def stop_flow(session_id: str, request: Request, _actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).flow.stop_flow(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
