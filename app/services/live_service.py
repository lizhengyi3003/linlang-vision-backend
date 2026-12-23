"""Persistent app-native alert review and bounded live state adapters."""
from __future__ import annotations

import json
import math
import queue
import threading
import time
from collections import deque
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import AppSettings
from app.models.database import DatabaseManager
from app.models.entities import AuditLog, LiveAlert, ScreeningItem, ScreeningTask, User, UserSession
from app.services.security_service import AuthUser

CAPABILITIES = {
    "admin": frozenset({"camera.read", "camera.publish", "alerts.read", "alerts.review",
                         "subjects.read", "subjects.write", "accounts.manage"}),
    "officer": frozenset({"camera.read", "camera.publish", "alerts.read", "subjects.read"}),
}


class LiveServiceError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class LiveService:
    """Owns persistent review overlays; a hit is not a person identity match."""

    def __init__(self, settings: AppSettings, db: DatabaseManager, presence) -> None:
        self.settings = settings
        self.db = db
        self.presence = presence
        self.screening = None
        self._camera_lock = threading.RLock()
        self._camera_modes: dict[int, str] = {}
        self._frame_version = 0
        self._camera_frames: OrderedDict[str, dict] = OrderedDict()
        self._camera_drops: OrderedDict[str, int] = OrderedDict()

    def close(self) -> None:
        # SSE subscribers own their bounded queue and unsubscribe in request finally.
        return None

    def bind_screening(self, screening) -> None:
        self.screening = screening

    @staticmethod
    def _finite_number(value) -> float | None:
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None

    def set_camera_mode(self, actor: AuthUser, mode: str) -> dict:
        with self.db.read_session() as session:
            self._authorize(session, actor, "camera.publish")
        if mode not in {"face", "object"}:
            raise LiveServiceError(422, "mode 必须为 face 或 object")
        if self.screening is None:
            raise LiveServiceError(503, "摄像头筛查服务未就绪")
        try:
            self.screening.set_active_camera_mode(mode, user_id=actor.id)
        except RuntimeError as exc:
            raise LiveServiceError(503, str(exc)) from exc
        with self._camera_lock:
            self._camera_modes[actor.id] = mode
        self.presence.publish_live_event({"kind": "camera-mode"})
        return {"mode": mode}

    def selected_camera_mode(self, user_id: int) -> str:
        with self._camera_lock:
            return self._camera_modes.get(user_id, "face")

    def record_camera_frame(self, task_id: str, *, frame_b64: str, width: int, height: int,
                            detections: list[dict], latency_ms: float, processed: int, mode: str) -> None:
        prefix = "data:image/jpeg;base64,"
        if not frame_b64.startswith(prefix):
            raise LiveServiceError(503, "处理后的帧不是有效 JPEG")
        import base64
        try:
            payload = base64.b64decode(frame_b64[len(prefix):], validate=True)
        except (ValueError, TypeError):
            raise LiveServiceError(503, "处理后的帧编码无效") from None
        if not payload or len(payload) > 5 * 1024 * 1024:
            raise LiveServiceError(413, "处理后的帧超过上限")
        now = time.monotonic()
        normalized_detections = []
        for detection in detections[:100]:
            item = dict(detection)
            if "score" not in item and isinstance(item.get("confidence"), (int, float)):
                item["score"] = item["confidence"]
            if "box" not in item and isinstance(item.get("bbox"), (list, tuple)):
                item["box"] = list(item["bbox"])
            normalized_detections.append(item)
        with self._camera_lock:
            prior = self._camera_frames.get(task_id)
            samples = deque(prior["latencies"] if prior else (), maxlen=60)
            samples.append(max(0.0, float(latency_ms)))
            count = (prior["received"] if prior else 0) + 1
            first = prior["first_monotonic"] if prior else now
            # Dashboard requests identify a frame by version alone. A new
            # task may restart its counters but must not recycle a cached URL.
            self._frame_version += 1
            self._camera_frames[task_id] = {
                "bytes": payload, "version": self._frame_version, "width": int(width), "height": int(height),
                "detections": normalized_detections, "faces": normalized_detections if mode == "face" else [],
                "received": count, "processed": int(processed),
                "dropped": self._camera_drops.get(task_id, 0), "first_monotonic": first,
                "last_monotonic": now, "latencies": tuple(samples),
                "mode": mode,
            }
            while len(self._camera_frames) > 8:
                evicted_id, _ = self._camera_frames.popitem(last=False)
                self._camera_drops.pop(evicted_id, None)
            self._camera_drops[task_id] = self._camera_drops.get(task_id, 0)
            self._camera_drops.move_to_end(task_id)
            while len(self._camera_drops) > 32:
                self._camera_drops.popitem(last=False)
        self.presence.publish_live_event({"kind": "camera-frame"})

    def note_dropped_camera_frame(self, task_id: str) -> None:
        with self._camera_lock:
            dropped = self._camera_drops.get(task_id, 0) + 1
            self._camera_drops[task_id] = dropped
            self._camera_drops.move_to_end(task_id)
            frame = self._camera_frames.get(task_id)
            if frame is not None:
                frame["dropped"] = dropped
            while len(self._camera_drops) > 32:
                evicted_id, _ = self._camera_drops.popitem(last=False)
                self._camera_frames.pop(evicted_id, None)

    def _camera_task(self, actor: AuthUser, task_id: str | None = None) -> tuple[ScreeningTask | None, str | None]:
        """Select the same owned task for a snapshot and its preview, or the sender's exact task."""
        with self.db.read_session() as session:
            self._authorize(session, actor, "camera.read")
            query = select(ScreeningTask).where(
                ScreeningTask.task_type == "lan_camera", ScreeningTask.operator_id == actor.id)
            if task_id is not None:
                query = query.where(ScreeningTask.id == task_id)
            active = self.screening.active_camera_task_ids() if self.screening else set()
            if active:
                running = (ScreeningTask.status == "running") & ScreeningTask.id.in_(active)
                query = query.order_by(running.desc())
            task = session.scalar(query.order_by(ScreeningTask.started_at.desc(), ScreeningTask.id.desc()).limit(1))
            if task is not None and task.status == "running" and task.id in active:
                return task, self.screening.camera_task_mode(task.id)
            return task, None

    def camera_frame(self, actor: AuthUser, version: int | None, *, task_id: str | None = None) -> tuple[bytes, int]:
        task, active_mode = self._camera_task(actor, task_id)
        if task is None:
            raise LiveServiceError(404, "当前账号没有可读取的摄像头帧")
        with self._camera_lock:
            frame = self._camera_frames.get(task.id)
            if frame is None or (version is not None and version != frame["version"]):
                raise LiveServiceError(404, "当前帧不存在或版本已过期")
            # A sender can still acknowledge work that finished during a mode
            # switch. Public preview must wait for a matching processed frame.
            if task_id is None and active_mode is not None and frame["mode"] != active_mode:
                raise LiveServiceError(404, "当前模式尚无可用画面")
            return frame["bytes"], frame["version"]

    def camera_snapshot(self, actor: AuthUser) -> dict:
        task, active_mode = self._camera_task(actor)
        if task is None:
            return self._empty_camera_snapshot(self.selected_camera_mode(actor.id))
        is_active = active_mode is not None
        with self._camera_lock:
            frame = self._camera_frames.get(task.id)
            received = frame["received"] if frame else 0
            dropped = frame["dropped"] if frame else self._camera_drops.get(task.id, 0)
            if is_active:
                mode = active_mode
                if frame and frame["mode"] != mode:
                    frame = None
            elif frame:
                mode = frame["mode"]
            elif task.model_tier == "YuNet":
                mode = "face"
            elif task.model_tier:
                # lan_camera tasks are created from either the explicit YuNet
                # path or the configured YOLO target path; the stored model tier
                # is enough to distinguish object mode without guessing from a
                # detection payload that contains no mode field.
                mode = "object"
            else:
                mode = self.selected_camera_mode(actor.id)
        if mode not in {"face", "object"}:
            mode = self.selected_camera_mode(actor.id)
        now = time.time()
        duration = max(0.0, (now - task.started_at) if is_active else
                       ((task.ended_at or task.started_at) - task.started_at))
        latencies = frame["latencies"] if frame else ()
        ordered = sorted(latencies)
        p95 = ordered[min(len(ordered) - 1, max(0, math.ceil(len(ordered) * .95) - 1))] if ordered else None
        elapsed = (frame["last_monotonic"] - frame["first_monotonic"]) if frame else 0
        fps = ((frame["received"] - 1) / elapsed) if frame and elapsed > 0 else None
        model_status = self.screening.vision.model_status_summary() if self.screening else {}
        mode_status = model_status.get("modes", {})
        yunet_status = model_status.get("yunet", {})
        models = {
            "face": "ready" if yunet_status.get("ready") else "unknown",
            "object": "ready" if mode_status.get("lan_camera", {}).get("ready") else "unknown",
        }
        session_snapshot = {"id": task.id, "state": task.status, "mode": mode,
                            "started_at": task.started_at, "ended_at": task.ended_at} if task else None
        # The fixed PR #5 Dashboard enables preview and live controls only for
        # `camera.state === "online"`. A task becomes online only after an
        # actual processed frame is available; active-without-frame and
        # terminal task states remain non-online.
        camera_state = "online" if is_active and frame else "awaiting_frame" if is_active else "offline"
        return {
            "id": "laptop",
            "state": camera_state,
            "vision": "ready" if frame else "unknown",
            "frame_version": frame["version"] if frame else None,
            "faces": frame["faces"] if frame else [],
            "detections": frame["detections"] if frame else [],
            "mode": mode if is_active else self.selected_camera_mode(actor.id), "models": models,
            "size": [frame["width"], frame["height"]] if frame else [],
            "received": received,
            "processed": task.processed_items,
            "dropped": dropped,
            "fps": self._finite_number(fps) or 0.0, "latency_ms": latencies[-1] if latencies else None,
            "p95_ms": p95, "duration_s": duration, "last_session": session_snapshot,
        }

    @staticmethod
    def _empty_camera_snapshot(mode: str = "face") -> dict:
        safe_mode = mode if mode in {"face", "object"} else "face"
        return {"id": "laptop", "state": "offline", "vision": "unknown",
                "frame_version": None, "faces": [], "detections": [], "mode": safe_mode,
                "models": {"face": "unknown", "object": "unknown"},
                "size": [], "received": 0, "processed": 0, "dropped": 0,
                "fps": 0.0, "latency_ms": None, "p95_ms": None, "duration_s": 0.0,
                "last_session": None}

    def camera_history(self, actor: AuthUser, *, start: float | None, end: float | None) -> list[dict]:
        with self.db.read_session() as session:
            self._authorize(session, actor, "camera.read")
            query = select(ScreeningTask).where(
                ScreeningTask.task_type == "lan_camera", ScreeningTask.operator_id == actor.id)
            if start is not None:
                query = query.where(ScreeningTask.started_at >= start)
            if end is not None:
                query = query.where(ScreeningTask.started_at <= end)
            rows = session.scalars(query.order_by(ScreeningTask.started_at.desc()).limit(100)).all()
            return [{"id": row.id, "state": row.status, "created_at": row.started_at,
                     "metrics": {"received": row.processed_items, "processed": row.processed_items,
                                 "hits": row.hit_count, "total": row.total_items}}
                    for row in rows]

    def live_snapshot(self, actor: AuthUser) -> dict:
        with self.db.read_session() as session:
            self._authorize(session, actor, "alerts.read")
            rows = session.execute(select(LiveAlert.state, func.count()).group_by(LiveAlert.state)).all()
        counts = {state: 0 for state in ("pending", "confirmed", "dismissed")}
        counts.update({state: amount for state, amount in rows if state in counts})
        return {"camera": self.camera_snapshot(actor), "counts": counts}

    def subscribe_live(self, actor: AuthUser, *, capacity: int = 16):
        with self.db.read_session() as session:
            self._authorize(session, actor, "alerts.read")
        try:
            token, channel = self.presence.subscribe_live(actor.id, capacity=capacity)
        except (ValueError, RuntimeError) as exc:
            raise LiveServiceError(503, "实时订阅容量已满") from exc
        return token, channel

    def iter_sse(self, actor: AuthUser, token: str, channel):
        def subscribed() -> bool:
            return self.presence.live_subscription_active(token, actor.id, channel)

        try:
            event = {}
            while True:
                if event.get("event") == "revoked" or not subscribed():
                    yield "event: revoked\ndata: {}\n\n"
                    return
                try:
                    data = self.live_snapshot(actor)
                except LiveServiceError:
                    yield "event: revoked\ndata: {}\n\n"
                    return
                reset = event.get("event") == "reset-required"
                if reset:
                    data["reset_required"] = True
                message = "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n"
                # The hub can disconnect a stream while its snapshot is being
                # assembled, even when the underlying login remains valid.
                if not subscribed():
                    yield "event: revoked\ndata: {}\n\n"
                    return
                # Only an unnamed message reaches the browser's onmessage timer.
                refresh_at = time.monotonic() + 5.0
                yield message
                if reset:
                    return

                while True:
                    try:
                        event = channel.get(timeout=0.5)
                        break
                    except queue.Empty:
                        if time.monotonic() >= refresh_at:
                            # live_snapshot rechecks both capabilities before sending.
                            event = {}
                            break
                        try:
                            with self.db.read_session() as session:
                                self._authorize(session, actor, "alerts.read")
                        except LiveServiceError:
                            yield "event: revoked\ndata: {}\n\n"
                            return
                        yield ": keepalive\n\n"
        finally:
            self.presence.unsubscribe_live(token)

    @staticmethod
    def permissions(role: str) -> frozenset[str] | None:
        return CAPABILITIES.get(role)

    @staticmethod
    def _authorize(session: Session, actor: AuthUser, capability: str) -> User:
        row = session.execute(
            select(User, UserSession).join(UserSession, UserSession.user_id == User.id)
            .where(UserSession.token == actor.session_token)
        ).first()
        if row is None:
            raise LiveServiceError(401, "会话已失效，请重新登录")
        user, user_session = row
        if (user.id != actor.id or not user.enabled or user_session.revoked
                or user_session.expires_at <= time.time()):
            raise LiveServiceError(401, "会话已失效，请重新登录")
        capabilities = CAPABILITIES.get(user.role)
        if capabilities is None or capability not in capabilities:
            raise LiveServiceError(403, "当前账号无权执行此操作")
        return user

    @contextmanager
    def _write(self) -> Iterator[Session]:
        session = self.db.SessionLocal()
        try:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    @staticmethod
    def _detection(item: ScreeningItem) -> dict:
        try:
            value = json.loads(item.detections_json or "[]")
        except (TypeError, ValueError):
            value = []
        return value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else {}

    def _serialize(self, alert: LiveAlert, item: ScreeningItem, task: ScreeningTask) -> dict:
        detection = self._detection(item)
        raw_score = detection.get("score", detection.get("confidence"))
        score = raw_score if isinstance(raw_score, (int, float)) and math.isfinite(raw_score) else None
        return {
            "id": alert.id,
            "code": detection.get("code") if isinstance(detection.get("code"), str) else item.id[:12].upper(),
            "label": detection.get("label") if isinstance(detection.get("label"), str) else item.item_label,
            "score": score,
            "camera_id": task.source_label or task.task_type,
            "revision": alert.revision,
            "mode": alert.mode,
            "state": alert.state,
            "review_note": alert.review_note,
            "reviewed_at": alert.reviewed_at,
            "created_at": alert.created_at,
            "identity_match": False,
        }

    @staticmethod
    def _filtered_query(*, state: str | None, mode: str | None, start: float | None, end: float | None):
        query = (select(LiveAlert, ScreeningItem, ScreeningTask)
                 .join(ScreeningItem, ScreeningItem.id == LiveAlert.item_id)
                 .join(ScreeningTask, ScreeningTask.id == ScreeningItem.task_id))
        if state is not None:
            query = query.where(LiveAlert.state == state)
        if start is not None:
            query = query.where(LiveAlert.created_at >= start)
        if end is not None:
            query = query.where(LiveAlert.created_at <= end)
        if mode is not None:
            query = query.where(LiveAlert.mode == mode)
        return query.order_by(LiveAlert.created_at.desc(), LiveAlert.id.desc())

    def counts(self, actor: AuthUser) -> dict[str, int]:
        with self.db.read_session() as session:
            self._authorize(session, actor, "alerts.read")
            rows = session.execute(select(LiveAlert.state, func.count()).group_by(LiveAlert.state)).all()
        counts = {state: 0 for state in ("pending", "confirmed", "dismissed")}
        counts.update({state: amount for state, amount in rows if state in counts})
        return counts

    def list_alerts(self, actor: AuthUser, *, state: str | None, mode: str | None,
                    start: float | None, end: float | None, offset: int, limit: int) -> list[dict]:
        with self.db.read_session() as session:
            self._authorize(session, actor, "alerts.read")
            query = self._filtered_query(state=state, mode=mode, start=start, end=end)
            rows = session.execute(query.offset(offset).limit(limit)).all()
            return [self._serialize(*row) for row in rows]

    def sync_screening_item(self, item_id: str, *, mode: str | None = None) -> str | None:
        """Create exactly one pending overlay for a newly committed real hit."""
        with self._write() as session:
            item = session.get(ScreeningItem, item_id)
            if item is None or item.status != "hit":
                return None
            existing = session.scalar(select(LiveAlert).where(LiveAlert.item_id == item_id))
            if existing is not None:
                return existing.id
            actual_mode = mode if mode in {"face", "object"} else "unknown"
            alert = LiveAlert(item_id=item_id, mode=actual_mode, state="pending", revision=1,
                              created_at=item.created_at)
            session.add(alert)
            session.flush()
            alert_id = alert.id
        self.presence.publish_live_event({"type": "snapshot", "counts_dirty": True})
        return alert_id

    def review(self, actor: AuthUser, alert_id: str, *, state: str, note: str,
               revision: int | None) -> dict:
        if state not in {"confirmed", "dismissed"}:
            raise LiveServiceError(422, "state 必须为 confirmed 或 dismissed")
        clean_note = note.strip()
        if len(clean_note) > 500 or any(ord(char) < 32 and char not in "\t" for char in clean_note):
            raise LiveServiceError(422, "复核备注无效或超过 500 字")
        expected = 1 if revision is None else revision
        if type(expected) is not int or expected < 1:
            raise LiveServiceError(422, "revision 必须为正整数")
        with self._write() as session:
            user = self._authorize(session, actor, "alerts.review")
            alert = session.get(LiveAlert, alert_id)
            if alert is None:
                raise LiveServiceError(404, "告警不存在")
            changed = session.execute(
                update(LiveAlert)
                .where(LiveAlert.id == alert_id, LiveAlert.state == "pending", LiveAlert.revision == expected)
                .values(state=state, review_note=clean_note, revision=expected + 1,
                        reviewed_by_id=user.id, reviewed_at=time.time())
            ).rowcount
            if changed != 1:
                raise LiveServiceError(409, "告警已被复核或 revision 已过期")
            session.add(AuditLog(actor_id=user.id, actor_name=user.username, action="live.alert.review",
                                 target=alert_id,
                                 detail_json=json.dumps({"state": state, "revision": expected + 1},
                                                        ensure_ascii=False)))
            session.flush()
            refreshed = session.get(LiveAlert, alert_id)
            item = session.get(ScreeningItem, refreshed.item_id)
            task = session.get(ScreeningTask, item.task_id)
            result = self._serialize(refreshed, item, task)
        self.presence.publish_live_event({"kind": "alert", "alert": result})
        return result

    def alert_image(self, actor: AuthUser, alert_id: str) -> Path:
        with self.db.read_session() as session:
            self._authorize(session, actor, "alerts.read")
            row = session.execute(select(ScreeningItem).join(LiveAlert, LiveAlert.item_id == ScreeningItem.id)
                                  .where(LiveAlert.id == alert_id)).scalar_one_or_none()
            if row is None:
                raise LiveServiceError(404, "告警不存在")
            if not row.capture_path:
                raise LiveServiceError(404, "该告警没有可用抓拍")
            candidate = (self.settings.data_dir / row.capture_path).resolve()
            root = self.settings.data_dir.resolve()
            if root not in candidate.parents or not candidate.is_file():
                raise LiveServiceError(404, "该告警没有可用抓拍")
            if candidate.stat().st_size > 20 * 1024 * 1024:
                raise LiveServiceError(413, "抓拍文件超过读取上限")
            if candidate.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
                raise LiveServiceError(415, "抓拍文件类型不受支持")
            return candidate
