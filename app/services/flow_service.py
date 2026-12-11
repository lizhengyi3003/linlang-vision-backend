"""FR-04 人流统计服务：YuNet 人脸框+5关键点 + MediaPipe 轨迹去重 + YOLO11n 嫌疑人告警联动。"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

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
    def _serialize_session(row: FlowSession) -> dict[str, Any]:
        return {
            "id": row.id,
            "task_id": row.task_id,
            "camera_source": row.camera_source,
            "operator_id": row.operator_id,
            "operator_name": row.operator_name,
            "model_tier": row.model_tier,
            "model_version": row.model_version,
            "status": row.status,
            "current_present": row.current_present,
            "count_10m": row.count_10m,
            "count_30m": row.count_30m,
            "count_60m": row.count_60m,
            "total_entries": row.total_entries,
            "alert_count": row.alert_count,
            "started_at": row.started_at,
            "ended_at": row.ended_at,
        }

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
            raise RuntimeError(yunet["label"])
        model_info = self.vision.resolve_active_model("flow")
        if not model_info.ready:
            raise RuntimeError(f"嫌疑人检测模型未就绪：{model_info.reason}")

        cap = None
        if open_stream:
            src_arg: int | str = int(source) if source.isdigit() else source
            cap = cv2.VideoCapture(src_arg)
            if not cap.isOpened():
                cap.release()
                raise RuntimeError(f"摄像头无法打开：{source}")

        with self.db.session() as db:
            task = ScreeningTask(
                task_type="camera_flow_alert",
                operator_id=actor.id,
                operator_name=actor.username,
                source_label=source,
                model_tier=model_info.tier,
                model_version=model_info.version_name,
                status="running",
            )
            db.add(task)
            db.flush()
            flow_row = FlowSession(
                camera_source=source,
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

        stop_event = threading.Event()
        job = ActiveFlowJob(
            session_id=session_id,
            task_id=task_id,
            camera_source=source,
            model_info=model_info,
            tracker=MediaPipeFaceFlowTracker(),
            stop_event=stop_event,
        )

        if cap is not None:
            def _worker() -> None:
                try:
                    while not stop_event.is_set():
                        ok, frame = cap.read()
                        if not ok or frame is None:
                            self._finish_flow(session_id, status="stopped")
                            break
                        try:
                            self.process_flow_frame(session_id, frame)
                        except Exception:
                            self._finish_flow(session_id, status="stopped")
                            break
                        stop_event.wait(0.2)
                finally:
                    cap.release()
                    with self._lock:
                        self._jobs.pop(session_id, None)

            t = threading.Thread(target=_worker, daemon=True, name=f"flow-{session_id[:6]}")
            job.thread = t
            with self._lock:
                self._jobs[session_id] = job
            t.start()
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

        ts = time.time() if observed_at is None else float(observed_at)
        try:
            faces = self.vision.detect_faces_yunet(frame_bgr)
            suspects, info = self.vision.detect_suspect(frame_bgr, mode="flow", model_info=job.model_info)
        except Exception:
            self._finish_flow(session_id, status="stopped")
            raise

        flow_stats = job.tracker.update(faces, observed_at=ts)
        annotated = self.vision.annotate_frame(frame_bgr, suspects=suspects, faces=faces)
        frame_b64 = self.vision.encode_frame_b64(annotated)
        is_hit = len(suspects) > 0
        alert_item: dict[str, Any] | None = None

        with self.db.session() as db:
            f_row = db.get(FlowSession, session_id)
            if f_row is None or f_row.status != "running":
                raise ValueError("人流统计会话已结束")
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
            job = self._jobs.pop(session_id, None)
        if job is not None:
            job.stop_event.set()
            if job.thread is not None and job.thread.is_alive():
                job.thread.join(timeout=2.0)
        return self._finish_flow(session_id, status="stopped")

    def _finish_flow(self, session_id: str, *, status: str) -> dict[str, Any]:
        with self.db.session() as db:
            f_row = db.get(FlowSession, session_id)
            if f_row is None:
                raise ValueError("人流统计会话不存在")
            if f_row.status == "running":
                f_row.status = status
                f_row.ended_at = now_ts()
            if f_row.task_id:
                t_row = db.get(ScreeningTask, f_row.task_id)
                if t_row is not None and t_row.status == "running":
                    t_row.status = status
                    t_row.ended_at = now_ts()
            data = self._serialize_session(f_row)
        self.presence.broadcast_metrics()
        return data

    def latest_session(self) -> dict[str, Any] | None:
        with self.db.read_session() as db:
            row = db.scalar(select(FlowSession).order_by(desc(FlowSession.started_at)).limit(1))
            if row is None:
                return None
            alerts = []
            if row.task_id:
                items = db.scalars(
                    select(ScreeningItem)
                    .where(ScreeningItem.task_id == row.task_id, ScreeningItem.status == "hit")
                    .order_by(desc(ScreeningItem.created_at))
                    .limit(20)
                ).all()
                alerts = [
                    {
                        "id": i.id,
                        "task_id": i.task_id,
                        "item_label": i.item_label,
                        "annotated_url": f"/api/files/{i.annotated_path}" if i.annotated_path else "",
                        "pushed_to_office": i.pushed_to_office,
                        "created_at": i.created_at,
                    }
                    for i in items
                ]
            data = self._serialize_session(row)
            data["alerts"] = alerts
            return data

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._jobs.keys())
        for sid in ids:
            try:
                self.stop_flow(sid)
            except Exception:
                pass
