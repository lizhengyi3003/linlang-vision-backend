import asyncio
import json
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .archive import image_response
from .db import Alert, CameraHistory, engine, log, timestamp, write
from .security import COOKIE, Actor, authenticate, current_actor, require, valid_origin
from .settings import CAMERA, DATA, DAY, MAX_FRAME, DetectionMode

router = APIRouter()
AlertState = Literal["pending", "confirmed", "dismissed"]
camera_read = require("camera.read")
alerts_read = require("alerts.read")
alerts_review = require("alerts.read", "alerts.review")


def alert_view(row: Alert) -> dict:
    return {"id": row.id, "code": row.code, "label": row.label, "score": row.score,
            "camera_id": row.camera_id, "mode": row.mode, "revision": row.revision,
            "state": row.state, "review_note": row.review_note, "reviewed_at": row.reviewed_at,
            "created_at": row.created_at}


def state_counts(db: Session) -> dict:
    counts = dict(db.execute(select(Alert.state, func.count(Alert.id)).group_by(Alert.state)).all())
    return {state: counts.get(state, 0) for state in ("pending", "confirmed", "dismissed")}


@router.get("/api/camera")
def camera(request: Request, actor: Actor = Depends(camera_read)):
    return request.app.state.runtime.status(detailed="subjects.read" in actor.permissions)


class ModeBody(BaseModel):
    mode: DetectionMode


@router.put("/api/camera/mode")
async def update_mode(payload: ModeBody, request: Request, actor: Actor = Depends(require("camera.publish"))):
    runtime = request.app.state.runtime
    if payload.mode != runtime.mode:
        runtime.set_mode(payload.mode)
        with write() as db:
            log(db, actor.username, "camera.mode", payload.mode)
    return {"mode": runtime.mode}


@router.get("/api/camera/frame")
async def camera_frame(request: Request, v: int | None = None, actor: Actor = Depends(camera_read)):
    frame = request.app.state.runtime.preview(v)
    if frame is None:
        raise HTTPException(404, "当前摄像头没有画面")
    return image_response(frame)


@router.get("/api/camera/history")
def camera_history(start: float | None = None, end: float | None = None,
                   actor: Actor = Depends(camera_read)):
    with Session(engine) as db:
        rows = db.scalars(select(CameraHistory).where(
            CameraHistory.created_at >= (start if start is not None else (end or timestamp()) - DAY),
            CameraHistory.created_at <= (end if end is not None else timestamp())
        ).order_by(CameraHistory.created_at.desc()).limit(500))
        return [{"id": row.id, "state": row.state, "metrics": row.metrics, "created_at": row.created_at}
                for row in rows]


@router.get("/api/alerts")
def alerts(start: float | None = None, end: float | None = None, state: AlertState | None = None,
           mode: DetectionMode | None = None,
           limit: int = Query(100, ge=1, le=250), offset: int = Query(0, ge=0),
           actor: Actor = Depends(alerts_read)):
    with Session(engine) as db:
        query = select(Alert)
        if start is not None:
            query = query.where(Alert.created_at >= start)
        if end is not None:
            query = query.where(Alert.created_at <= end)
        if state:
            query = query.where(Alert.state == state)
        if mode:
            query = query.where(Alert.mode == mode)
        return [alert_view(row) for row in db.scalars(
            query.order_by(Alert.created_at.desc()).offset(offset).limit(limit)
        )]


@router.get("/api/alerts/counts")
def counts(actor: Actor = Depends(alerts_read)):
    with Session(engine) as db:
        return state_counts(db)


@router.get("/api/alerts/{alert_id}/image")
def alert_image(alert_id: str, actor: Actor = Depends(alerts_read)):
    with Session(engine) as db:
        alert = db.get(Alert, alert_id)
        if alert is None:
            raise HTTPException(404, "找不到告警")
        try:
            return image_response((DATA / alert.path).read_bytes())
        except FileNotFoundError as exc:
            raise HTTPException(404, "告警抓拍文件不可用") from exc


class Review(BaseModel):
    state: Literal["confirmed", "dismissed"]
    note: str = Field(default="", max_length=1000)


@router.put("/api/alerts/{alert_id}/review")
def review(alert_id: str, payload: Review, actor: Actor = Depends(alerts_review)):
    with write() as db:
        alert = db.get(Alert, alert_id)
        if alert is None:
            raise HTTPException(404, "找不到告警")
        if alert.state != "pending":
            raise HTTPException(409, "这条候选已复核")
        alert.state, alert.review_note = payload.state, payload.note.strip()
        alert.reviewer_id, alert.reviewed_at = actor.id, timestamp()
        log(db, actor.username, f"alert.{alert.state}", alert_id)
    return alert_view(alert)


@router.get("/api/events/live")
async def live(request: Request, actor: Actor = Depends(current_actor)):
    relevant = {"camera.read", "alerts.read"}
    if actor.permissions.isdisjoint(relevant):
        raise HTTPException(403, "当前账号没有实时查看权限")
    token = request.cookies.get(COOKIE)

    async def events():
        while not await request.is_disconnected():
            active = authenticate(token)
            if not active or active.permissions.isdisjoint(relevant):
                yield "event: revoked\ndata: {}\n\n"
                return
            packet = {}
            if "camera.read" in active.permissions:
                packet["camera"] = request.app.state.runtime.status(
                    detailed="subjects.read" in active.permissions
                )
            if "alerts.read" in active.permissions:
                with Session(engine) as db:
                    packet["counts"] = state_counts(db)
            yield "data: " + json.dumps(packet, ensure_ascii=False) + "\n\n"
            await asyncio.sleep(0.4)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.websocket("/ws/cameras/{camera_id}/ingest")
async def ingest(socket: WebSocket, camera_id: str):
    cookie = socket.cookies.get(COOKIE)
    actor = authenticate(cookie)
    if (camera_id != CAMERA or not valid_origin(socket.headers.get("origin"))
            or actor is None or "camera.publish" not in actor.permissions):
        await socket.close(code=4403)
        return
    runtime = socket.app.state.runtime
    publisher = object()
    await socket.accept()
    if not runtime.acquire(publisher):
        await socket.close(code=4409, reason="camera already in use")
        return
    last_frame = time.monotonic()
    try:
        while True:
            actor = authenticate(cookie)
            if not actor or "camera.publish" not in actor.permissions:
                await socket.close(code=4403, reason="permission revoked")
                break
            try:
                packet = await asyncio.wait_for(socket.receive(), timeout=1.0)
            except TimeoutError:
                if time.monotonic() - last_frame > 7:
                    await socket.close(code=4410, reason="camera timed out")
                    break
                continue
            if packet["type"] == "websocket.disconnect":
                break
            frame = packet.get("bytes")
            if not frame or len(frame) > MAX_FRAME:
                await socket.close(code=1009, reason="invalid frame")
                break
            now = time.monotonic()
            if now - last_frame >= 0.085 or runtime.received == 0:
                last_frame = now
                runtime.accept(publisher, frame)
            else:
                runtime.received += 1
                runtime.dropped += 1
            await socket.send_text("ack")
    finally:
        runtime.release(publisher)
