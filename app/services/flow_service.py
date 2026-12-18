"""FR-04 人流统计服务：YuNet 人脸框+5关键点 + MediaPipe 轨迹去重 + YOLO11n 嫌疑人告警联动。"""
from __future__ import annotations

import json
import re
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import cv2
import numpy as np
from sqlalchemy import desc, select

from app.config import AppSettings
from app.models.database import DatabaseManager
from app.models.entities import FlowEvent, FlowSession, ScreeningItem, ScreeningTask, now_ts
from app.services.presence_service import PresenceHub
from app.services.security_service import AuthUser
from app.services.vision_service import ActiveModelInfo, MediaPipeFaceFlowTracker, VisionService


@dataclass
class ActiveFlowJob:
    session_id: str
    task_id: str
    camera_source: str
    model_info: ActiveModelInfo
    tracker: MediaPipeFaceFlowTracker
    stop_event: threading.Event
    thread: threading.Thread | None = None
    frame_lock: Any = field(default_factory=threading.RLock)


class _StoppedFlowFrame(ValueError):
    """A stop won before this frame could commit; discard its in-flight work."""


class FlowService:
    def __init__(
        self,
        settings: AppSettings,
        db: DatabaseManager,
        vision: VisionService,
        presence: PresenceHub,
    ) -> None:
        self.settings = settings
        self.db = db
        self.vision = vision
        self.presence = presence
        self._lock = threading.RLock()
        self._jobs: dict[str, ActiveFlowJob] = {}

    @staticmethod
    def _serialize_session(row: FlowSession, error_message: str = "") -> dict[str, Any]:
        return {
            "id": row.id,
            "task_id": row.task_id,
            "camera_source": row.camera_source,
            "operator_id": row.operator_id,
            "operator_name": row.operator_name,
            "model_tier": row.model_tier,
            "model_version": row.model_version,
            "status": row.status,
            "error_message": error_message,
            "current_present": row.current_present,
            "count_10m": row.count_10m,
            "count_30m": row.count_30m,
            "count_60m": row.count_60m,
            "total_entries": row.total_entries,
            "alert_count": row.alert_count,
            "started_at": row.started_at,
            "ended_at": row.ended_at,
        }

    @staticmethod
    def _camera_label(source: str) -> str:
        # Persist/display a source label, never credentials, URL queries or local paths.
        try:
            parsed = urlsplit(source)
            if parsed.scheme and parsed.netloc:
                host = parsed.hostname or ""
                if not host:
                    return "摄像头来源"
                if ":" in host:
                    host = f"[{host}]"
                port = f":{parsed.port}" if parsed.port is not None else ""
                return f"{parsed.scheme}://{host}{port}"
        except ValueError:
            return "摄像头来源"
        return "摄像头来源" if any(c in source for c in "/\\@?#") else source[:256]

    def start_flow(
        self,
        actor: AuthUser,
        *,
        camera_source: str,
        open_stream: bool = True,
    ) -> dict[str, Any]:
        source = camera_source.strip()
        if not source:
            raise ValueError("请先填写摄像头来源")

        # FR-04 异常处理：YuNet 或 YOLO11 任一未就绪，不能开始统计
        yunet = self.vision.yunet_status()
        if not yunet["ready"]:
            raise RuntimeError("人脸检测模型未就绪")
        model_info = self.vision.resolve_active_model("flow")
        if not model_info.ready:
            raise RuntimeError("嫌疑人检测模型未就绪")

        cap = None
        try:
            tracker = MediaPipeFaceFlowTracker()
            if open_stream:
                src_arg: int | str = int(source) if source.isdigit() else source
                cap = cv2.VideoCapture(src_arg)
                if not cap.isOpened():
                    raise RuntimeError("摄像头无法打开")

            with self.db.session() as db:
                label = self._camera_label(source)
                task = ScreeningTask(
                    task_type="camera_flow_alert",
                    operator_id=actor.id,
                    operator_name=actor.username,
                    source_label=label,
                    model_tier=model_info.tier,
                    model_version=model_info.version_name,
                    status="running",
                )
                db.add(task)
                db.flush()
                flow_row = FlowSession(
                    camera_source=label,
                    operator_id=actor.id,
                    operator_name=actor.username,
                    model_tier=model_info.tier,
                    model_version=model_info.version_name,
                    status="running",
                    task_id=task.id,
                )
                db.add(flow_row)
                db.flush()
                session_id = flow_row.id
                task_id = task.id
                data = self._serialize_session(flow_row)
        except Exception:
            if cap is not None:
                cap.release()
            raise RuntimeError("人流统计启动失败，请检查摄像头和模型") from None

        stop_event = threading.Event()
        job = ActiveFlowJob(
            session_id=session_id,
            task_id=task_id,
            camera_source=source,
            model_info=model_info,
            tracker=tracker,
            stop_event=stop_event,
        )

        if cap is not None:
            def _worker() -> None:
                try:
                    while not stop_event.is_set():
                        ok, frame = cap.read()
                        if stop_event.is_set():
                            break
                        if not ok or frame is None:
                            self._finish_flow(session_id, status="failed", error_message="摄像头连接中断")
                            break
                        try:
                            self.process_flow_frame(session_id, frame)
                        except Exception:
                            break
                        stop_event.wait(0.2)
                except Exception:
                    if not stop_event.is_set():
                        self._finish_flow(session_id, status="failed", error_message="摄像头读取失败")
                finally:
                    try:
                        cap.release()
                    finally:
                        with self._lock:
                            if self._jobs.get(session_id) is job:
                                self._jobs.pop(session_id)

            t = threading.Thread(target=_worker, daemon=True, name=f"flow-{session_id[:6]}")
            job.thread = t
            with self._lock:
                self._jobs[session_id] = job
            try:
                t.start()
            except Exception:
                cap.release()
                self._finish_flow(session_id, status="failed", error_message="人流统计工作线程启动失败")
                raise RuntimeError("人流统计启动失败") from None
        else:
            with self._lock:
                self._jobs[session_id] = job

        self.presence.broadcast_metrics()
        return data

    def process_flow_frame(
        self,
        session_id: str,
        frame_bgr: np.ndarray,
        *,
        observed_at: float | None = None,
    ) -> dict[str, Any]:
        """同一画面同时运行 YuNet（人脸框+5关键点）+ MediaPipe 去重 + 当前生效档 YOLO11（默认 YOLO11n）。"""
        with self._lock:
            job = self._jobs.get(session_id)
        if job is None or job.stop_event.is_set():
            raise ValueError("该人流统计会话未运行或已停止")

        with job.frame_lock:
            if job.stop_event.is_set():
                raise ValueError("该人流统计会话未运行或已停止")
            try:
                return self._process_frame(job, frame_bgr, observed_at=observed_at)
            except _StoppedFlowFrame:
                raise ValueError("人流统计会话已结束") from None
            except Exception:
                self._finish_flow(session_id, status="failed", error_message="人流统计处理失败，请检查模型或输入")
                raise RuntimeError("人流统计处理失败，请检查模型或输入") from None

    def _process_frame(
        self,
        job: ActiveFlowJob,
        frame_bgr: np.ndarray,
        *,
        observed_at: float | None,
    ) -> dict[str, Any]:
        session_id = job.session_id
        ts = time.time() if observed_at is None else float(observed_at)
        faces = self.vision.detect_faces_yunet(frame_bgr)
        suspects, info = self.vision.detect_suspect(frame_bgr, mode="flow", model_info=job.model_info)

        flow_stats = job.tracker.update(faces, observed_at=ts)
        annotated = self.vision.annotate_frame(frame_bgr, suspects=suspects, faces=faces)
        frame_b64 = self.vision.encode_frame_b64(annotated)
        is_hit = len(suspects) > 0
        alert_item: dict[str, Any] | None = None

        with self.db.session() as db:
            f_row = db.get(FlowSession, session_id)
            if job.stop_event.is_set() or f_row is None or f_row.status != "running":
                raise _StoppedFlowFrame()
            f_row.current_present = flow_stats["current_present"]
            f_row.count_10m = flow_stats["count_10m"]
            f_row.count_30m = flow_stats["count_30m"]
            f_row.count_60m = flow_stats["count_60m"]
            f_row.total_entries = flow_stats["total_entries"]

            for tid, box_dict in flow_stats["new_entries"]:
                db.add(FlowEvent(
                    session_id=session_id,
                    track_id=tid,
                    entered_at=ts,
                    face_box_json=json.dumps(box_dict, ensure_ascii=False),
                ))

            t_row = db.get(ScreeningTask, job.task_id)
            if t_row is not None:
                t_row.processed_items += 1
                t_row.total_items = t_row.processed_items

            if is_hit:
                raw_rel, ann_rel = self.vision.save_capture_pair(
                    frame_bgr, suspects=suspects, faces=faces, prefix=f"flow_{session_id[:6]}"
                )
                f_row.alert_count += 1
                if t_row is not None:
                    t_row.hit_count += 1
                    item = ScreeningItem(
                        task_id=t_row.id,
                        ordinal=t_row.processed_items,
                        item_label=f"人流告警 · {f_row.camera_source} #{f_row.alert_count}",
                        status="hit",
                        detections_json=json.dumps([d.to_dict() for d in suspects], ensure_ascii=False),
                        capture_path=raw_rel,
                        annotated_path=ann_rel,
                        created_at=ts,
                    )
                    db.add(item)
                    db.flush()
                    alert_item = {
                        "id": item.id,
                        "task_id": t_row.id,
                        "source_label": f_row.camera_source,
                        "item_label": item.item_label,
                        "detections": [d.to_dict() for d in suspects],
                        "capture_url": f"/api/files/{raw_rel}",
                        "annotated_url": f"/api/files/{ann_rel}",
                        "pushed_to_office": False,
                        "created_at": item.created_at,
                    }

            payload = {
                "session": self._serialize_session(f_row),
                "model_tier": info.tier,
                "model_version": info.version_name,
                "faces": [f.to_dict() for f in faces],
                "suspects": [d.to_dict() for d in suspects],
                "frame_b64": frame_b64,
                "alert_item": alert_item,
                "observed_at": ts,
            }

        self.presence.broadcast_flow_frame(payload)
        if is_hit or flow_stats["new_entries"]:
            self.presence.broadcast_metrics()
        return payload

    def stop_flow(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(session_id)
        terminal = self._finish_flow(session_id, status="stopped")
        if job is not None:
            if (job.thread is not None and job.thread is not threading.current_thread()
                    and job.thread.is_alive()):
                job.thread.join(timeout=2.0)
        return terminal

    def _finish_flow(self, session_id: str, *, status: str, error_message: str = "") -> dict[str, Any]:
        if status not in {"stopped", "failed"}:
            raise ValueError("人流统计终态无效")
        with self._lock:
            job = self._jobs.get(session_id)
        if job is not None:
            job.stop_event.set()
        with job.frame_lock if job is not None else nullcontext():
            with self._lock:
                changed = False
                with self.db.session() as db:
                    f_row = db.get(FlowSession, session_id)
                    if f_row is None:
                        raise ValueError("人流统计会话不存在")
                    if f_row.status == "running":
                        changed = True
                        ended_at = now_ts()
                        f_row.status = status
                        f_row.ended_at = ended_at
                        if f_row.task_id:
                            t_row = db.get(ScreeningTask, f_row.task_id)
                            if t_row is not None and t_row.status == "running":
                                t_row.status = "completed" if status == "stopped" else "failed"
                                t_row.ended_at = ended_at
                                t_row.error_message = error_message if status == "failed" else ""
                    data = self._session_snapshot(db, f_row)
                if self._jobs.get(session_id) is job and job is not None:
                    self._jobs.pop(session_id)
                # Both channels observe a committed outcome; repeated stops do not emit it again.
                if changed:
                    self.presence.broadcast("flow", {"type": "flow_status", "data": {"latest_session": data}})
                    self.presence.broadcast_metrics()
                return data

    def _session_snapshot(self, db, row: FlowSession) -> dict[str, Any]:
        task = db.get(ScreeningTask, row.task_id) if row.task_id else None
        # Legacy exception strings may contain source credentials or filesystem paths.
        known_errors = {
            "摄像头连接中断", "摄像头读取失败", "人流统计处理失败，请检查模型或输入",
            "服务退出，人流统计中断", "人流统计工作线程启动失败",
        }
        error = task.error_message if task is not None else ""
        if error and error not in known_errors:
            error = "人流统计异常中断"
        data = self._serialize_session(row, error)
        data["camera_source"] = self._camera_label(row.camera_source)
        items = db.scalars(
            select(ScreeningItem)
            .where(ScreeningItem.task_id == row.task_id, ScreeningItem.status == "hit")
            .order_by(desc(ScreeningItem.created_at))
            .limit(20)
        ).all() if row.task_id else []
        data["alerts"] = [
            {
                "id": item.id,
                "task_id": item.task_id,
                "item_label": (item.item_label.replace(row.camera_source, data["camera_source"])
                               if row.camera_source else item.item_label),
                "annotated_url": f"/api/files/{item.annotated_path}" if item.annotated_path else "",
                "pushed_to_office": item.pushed_to_office,
                "created_at": item.created_at,
            }
            for item in items
        ]
        return data

    def owned_session(self, actor: AuthUser, session_id: str) -> dict[str, Any] | None:
        """Read one exact owned snapshot; missing/foreign IDs share the same absence result.

        The explicit read transaction keeps the task outcome and bounded alert list
        in the same SQLite snapshot. No commands, broadcasts or global fallback.
        """
        if not isinstance(session_id, str) or re.fullmatch(r"[0-9a-f]{32}", session_id) is None:
            raise ValueError("人流统计会话编号无效")
        with self.db.read_session() as db:
            db.connection().exec_driver_sql("BEGIN")
            row = db.scalar(select(FlowSession).where(
                FlowSession.id == session_id,
                FlowSession.operator_id == actor.id,
            ))
            return None if row is None else self._session_snapshot(db, row)

    def latest_session(self) -> dict[str, Any] | None:
        with self.db.read_session() as db:
            row = db.scalar(select(FlowSession).order_by(desc(FlowSession.started_at)).limit(1))
            if row is None:
                return None
            return self._session_snapshot(db, row)

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._jobs.keys())
        for sid in ids:
            try:
                with self._lock:
                    job = self._jobs.get(sid)
                self._finish_flow(sid, status="failed", error_message="服务退出，人流统计中断")
                if (job is not None and job.thread is not None
                        and job.thread is not threading.current_thread() and job.thread.is_alive()):
                    job.thread.join(timeout=2.0)
            except Exception:
                pass
