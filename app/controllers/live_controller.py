"""PR #5 compatible alert and current-camera HTTP routes."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
import mimetypes

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.controllers.deps import get_container, require_user
from app.services.live_service import LiveServiceError
from app.services.security_service import AuthUser
from app.services.vision_service import VisionService
from app.services.live_service import CAPABILITIES
import tornado.websocket
from starlette.background import BackgroundTask

router = APIRouter()


class AlertReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: str
    note: str = Field(default="", max_length=500)
    revision: StrictInt | None = None


def _translate(error: LiveServiceError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=error.detail)


@router.get("/api/alerts/counts")
def alert_counts(request: Request, actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).live.counts(actor)
    except LiveServiceError as exc:
        raise _translate(exc) from exc


@router.get("/api/alerts")
def alerts(
    request: Request,
    state: str | None = Query(None, pattern="^(pending|confirmed|dismissed)$"),
    mode: str | None = Query(None, pattern="^(face|object|unknown)$"),
    start: float | None = Query(None, ge=0),
    end: float | None = Query(None, ge=0),
    offset: int = Query(0, ge=0, le=10000),
    limit: int = Query(50, ge=1, le=100),
    actor: AuthUser = Depends(require_user),
):
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=422, detail="start 不能晚于 end")
    try:
        return get_container(request).live.list_alerts(
            actor, state=state, mode=mode, start=start, end=end, offset=offset, limit=limit)
    except LiveServiceError as exc:
        raise _translate(exc) from exc


@router.put("/api/alerts/{alert_id}/review")
def review_alert(alert_id: str, payload: AlertReviewPayload, request: Request,
                 actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).live.review(
            actor, alert_id, state=payload.state, note=payload.note, revision=payload.revision)
    except LiveServiceError as exc:
        raise _translate(exc) from exc


@router.get("/api/alerts/{alert_id}/image")
def alert_image(alert_id: str, request: Request, actor: AuthUser = Depends(require_user)):
    try:
        path = get_container(request).live.alert_image(actor, alert_id)
    except LiveServiceError as exc:
        raise _translate(exc) from exc
    media_type = mimetypes.guess_type(path.name)[0]
    if media_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(status_code=415, detail="抓拍文件类型不受支持")
    return FileResponse(Path(path), media_type=media_type)


class CameraModePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str


@router.get("/api/camera")
def camera_snapshot(request: Request, actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).live.camera_snapshot(actor)
    except LiveServiceError as exc:
        raise _translate(exc) from exc


@router.get("/api/camera/frame")
def camera_frame(request: Request, v: int | None = Query(None, ge=1), actor: AuthUser = Depends(require_user)):
    try:
        content, version = get_container(request).live.camera_frame(actor, v)
    except LiveServiceError as exc:
        raise _translate(exc) from exc
    return Response(content, media_type="image/jpeg", headers={
        "ETag": f'"camera-{version}"', "Cache-Control": "no-store",
        "X-Frame-Version": str(version),
    })


@router.put("/api/camera/mode")
def camera_mode(payload: CameraModePayload, request: Request, actor: AuthUser = Depends(require_user)):
    try:
        return get_container(request).live.set_camera_mode(actor, payload.mode)
    except LiveServiceError as exc:
        raise _translate(exc) from exc


@router.get("/api/camera/history")
def camera_history(request: Request, start: float | None = Query(None, ge=0),
                   end: float | None = Query(None, ge=0), actor: AuthUser = Depends(require_user)):
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=422, detail="start 不能晚于 end")
    try:
        return get_container(request).live.camera_history(actor, start=start, end=end)
    except LiveServiceError as exc:
        raise _translate(exc) from exc


@router.get("/api/events/live")
def live_events(request: Request, actor: AuthUser = Depends(require_user)):
    container = get_container(request)
    try:
        token, channel = container.live.subscribe_live(actor)
    except LiveServiceError as exc:
        raise _translate(exc) from exc
    return StreamingResponse(
        container.live.iter_sse(actor, token, channel), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
        # Also runs when the response is cancelled before the generator's first
        # iteration, where its `finally` block has not yet been entered.
        background=BackgroundTask(container.presence.unsubscribe_live, token),
    )


class CameraIngestWebSocketHandler(tornado.websocket.WebSocketHandler):
    """Authenticated, bounded browser JPEG ingress into the real screening pipeline."""

    def initialize(self, container):
        self.container = container
        self.actor = None
        self.task_id = None
        self.last_frame_at = 0.0
        self._frame_sequence = 0
        self._registered = False
        self._task_stop_lock = threading.Lock()

    def check_origin(self, origin: str) -> bool:
        from app.controllers.ws_handlers import allowed_ws_origin
        return allowed_ws_origin(origin, self.container.settings)

    def prepare(self):
        if self.container.settings.public_mode and not self.check_origin(self.request.headers.get("Origin", "")):
            raise tornado.web.HTTPError(403, reason="WebSocket origin is not allowed")

    def open(self):
        # Resolve only the existing HttpOnly session cookie; no browser query token here.
        cookie = self.get_cookie("smuggling_session")
        self.actor = self.container.security.get_user_by_token(cookie)
        if self.actor is None or "camera.publish" not in CAPABILITIES.get(self.actor.role, frozenset()):
            self.write_message(json.dumps({"type": "error", "detail": "未登录或无摄像头输入权限"}))
            self.close(code=4001, reason="unauthorized")
            return
        try:
            mode = self.container.live.selected_camera_mode(self.actor.id)
            started = self.container.screening.start_browser_camera(
                self.actor, source=f"browser-camera-user-{self.actor.id}",
                detection_mode=mode)
            self.task_id = started["id"]
            # Close the auth/open race: if the session was revoked while the
            # task was being created, do not leave an unauthenticated task live.
            fresh = self.container.security.get_user_by_token(self.actor.session_token)
            if fresh is None or fresh.id != self.actor.id:
                self.container.screening.stop_camera_screening(self.task_id)
                self.task_id = None
                self.close(code=4003, reason="session_revoked")
                return
            self.container.presence.register(
                self, channel="camera", user_id=fresh.id, username=fresh.username,
                role=fresh.role, loop=asyncio.get_running_loop(),
            )
            self._registered = True
            self.write_message(json.dumps({"type": "camera_status", "task_id": self.task_id,
                                           "state": "running", "mode": mode}))
        except (ValueError, RuntimeError) as exc:
            self.write_message(json.dumps({"type": "error", "detail": str(exc)}, ensure_ascii=False))
            self.close(code=1013, reason="camera_unavailable")

    def on_message(self, message):
        if self.actor is None or self.task_id is None:
            return
        fresh = self.container.security.get_user_by_token(self.actor.session_token)
        if fresh is None or fresh.id != self.actor.id or "camera.publish" not in CAPABILITIES.get(fresh.role, frozenset()):
            self.container.presence.revoke_live_user(self.actor.id, "会话已失效")
            self.close(code=4003, reason="session_revoked")
            return
        self._frame_sequence += 1
        sequence = self._frame_sequence
        now = time.monotonic()
        if now - self.last_frame_at < 0.2:
            self._ack_frame(sequence, "dropped", "rate_limited")
            return
        self.last_frame_at = now
        # Keep the protocol recoverable for malformed client frames. In
        # particular, Tornado delivers a non-binary WebSocket message as str;
        # it must receive the same bounded dropped ACK as a corrupt JPEG so
        # the browser's one-in-flight sender can advance to its next frame.
        if not isinstance(message, bytes):
            self._ack_frame(sequence, "dropped", "binary_jpeg_required")
            return
        if not message:
            self._ack_frame(sequence, "dropped", "empty_frame")
            return
        if len(message) > 2 * 1024 * 1024:
            self._ack_frame(sequence, "dropped", "frame_too_large")
            return
        try:
            frame = VisionService.decode_jpeg_bytes(message)
            height, width = frame.shape[:2]
            if width < 1 or height < 1 or width > 1280 or height > 720:
                raise ValueError("摄像头帧分辨率超过限制")
        except ValueError:
            self._ack_frame(sequence, "dropped", "invalid_jpeg_or_dimensions")
            return
        try:
            task_id = self.task_id
            result = self.container.screening.process_camera_frame(task_id, frame)
            version = self.container.live.camera_frame(self.actor, None, task_id=task_id)[1]
            self.write_message(json.dumps({"type": "frame_ack", "sequence": sequence,
                                           "status": "processed", "version": version,
                                           "processed": result["processed_items"]}, separators=(",", ":")))
        except Exception:
            # A runtime/model failure is terminal; continuing to accept input
            # would claim a live processor that is no longer producing results.
            try:
                self.container.screening.fail_camera_screening(self.task_id, "实时帧处理不可用")
            except Exception:
                pass
            self.close(code=1011, reason="frame_processing_failed")

    def _ack_frame(self, sequence: int, status: str, reason: str) -> None:
        self.container.live.note_dropped_camera_frame(self.task_id)
        self.write_message(json.dumps({"type": "frame_ack", "sequence": sequence,
                                       "status": status, "reason": reason}, separators=(",", ":")))

    def stop_owned_task_sync(self) -> None:
        """Stop the task before a cross-thread revocation schedules socket I/O."""
        with self._task_stop_lock:
            task_id = self.task_id
            if task_id:
                # Clear ownership only after the service confirms the stop; a
                # later on_close callback can retry if the DB transition fails.
                self.container.screening.stop_camera_screening(task_id)
                self.task_id = None

    def force_close_sync(self, notice: str) -> None:
        """Stop the owned task before PresenceHub closes a revoked socket."""
        try:
            self.stop_owned_task_sync()
        except Exception:
            # A failed cleanup must not prevent the revocation notice and
            # socket close.  The task service owns its own failure semantics.
            pass
        self.write_message(notice)
        self.close(code=4003, reason="account_disabled")

    def on_close(self):
        if self._registered:
            self.container.presence.unregister(self)
            self._registered = False
        try:
            self.stop_owned_task_sync()
        except Exception:
            pass
