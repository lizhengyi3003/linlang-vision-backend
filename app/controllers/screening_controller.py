"""FR-03 智能筛查（静态图片/视频抽帧/局域网摄像头实时）& FR-05 筛查历史控制器。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel

from app.controllers.deps import get_container, require_user
from app.services.security_service import AuthUser
from app.services.vision_service import VisionService

router = APIRouter(prefix="/api/screening")


class CameraStartPayload(BaseModel):
    camera_source: str
    open_stream: bool = True


class PushOfficePayload(BaseModel):
    note: str = ""


@router.get("/models/status")
def model_status(request: Request, _actor: AuthUser = Depends(require_user)):
    return get_container(request).vision.model_status_summary()


@router.get("/recent-hits")
def recent_hits(request: Request, limit: int = Query(8, ge=1, le=50), _actor: AuthUser = Depends(require_user)):
    return {"items": get_container(request).screening.recent_hits(limit=limit)}


@router.post("/static")
async def run_static_batch(
    request: Request,
    files: list[UploadFile] = File(default=[]),
    actor: AuthUser = Depends(require_user),
):
    if not files:
        raise HTTPException(status_code=400, detail="请先选择需要比对的 jpg/png 图片")
    payload: list[tuple[str, bytes]] = []
    for f in files:
        raw = await f.read()
        payload.append((f.filename or "image.jpg", raw))
    try:
        return get_container(request).screening.run_static_batch(actor, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/video")
async def run_video_screening(
    request: Request,
    file: UploadFile = File(...),
    actor: AuthUser = Depends(require_user),
):
    raw = await file.read()
    try:
        return get_container(request).screening.run_video_screening(
            actor,
            filename=file.filename or "video.mp4",
            raw_bytes=raw,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/camera/start")
def start_camera(payload: CameraStartPayload, request: Request, actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).screening.start_camera_screening(
            actor,
            camera_source=payload.camera_source,
            open_stream=payload.open_stream,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/camera/{task_id}/frame")
async def submit_camera_frame(
    task_id: str,
    request: Request,
    file: UploadFile = File(...),
    _actor: AuthUser = Depends(require_user),
):
    raw = await file.read()
    try:
        frame = VisionService.decode_image_bytes(raw)
        return get_container(request).screening.process_camera_frame(task_id, frame)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/camera/{task_id}/stop")
def stop_camera(task_id: str, request: Request, _actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).screening.stop_camera_screening(task_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/history")
def screening_history(
    request: Request,
    task_type: str | None = Query(None),
    hit_filter: str | None = Query(None),
    start_ts: float | None = Query(None),
    end_ts: float | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    _actor: AuthUser = Depends(require_user),
):
    return get_container(request).screening.query_history(
        task_type=task_type,
        hit_filter=hit_filter,
        start_ts=start_ts,
        end_ts=end_ts,
        limit=limit,
    )


@router.post("/items/{item_id}/push-office")
def push_item_to_office(
    item_id: str,
    payload: PushOfficePayload,
    request: Request,
    actor: AuthUser = Depends(require_user),
):
    try:
        return get_container(request).screening.push_item_to_office(actor, item_id, note=payload.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
