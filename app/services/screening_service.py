"""FR-03 智能筛查（静态图片/视频抽帧/局域网摄像头实时）& FR-05 筛查历史与一键推送服务。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from sqlalchemy import and_, desc, func, or_, select

from app.config import AppSettings
from app.models.database import DatabaseManager
from app.models.entities import FlowSession, ScreeningItem, ScreeningTask, now_ts
from app.services.office_service import OfficeService
from app.services.presence_service import PresenceHub
from app.services.security_service import AuthUser
from app.services.vision_service import ActiveModelInfo, VisionService

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
TASK_TYPE_LABELS = {
    "static_image": "静态图片",
    "video_file": "视频文件",
    "lan_camera": "局域网摄像头实时",
    "camera_flow_alert": "摄像头实时告警",
}


@dataclass
class ActiveCameraJob:
    task_id: str
    source: str
    model_info: ActiveModelInfo | None
    stop_event: threading.Event
    user_id: int = 0
    camera_mode: str = "object"
    thread: threading.Thread | None = None


class ScreeningService:
    def __init__(
        self,
        settings: AppSettings,
        db: DatabaseManager,
        vision: VisionService,
        presence: PresenceHub,
        office: OfficeService,
    ) -> None:
        self.settings = settings
        self.db = db
        self.vision = vision
        self.presence = presence
        self.office = office
        self.live = None
        self._lock = threading.RLock()
        self._camera_jobs: dict[str, ActiveCameraJob] = {}

    def set_live_service(self, live) -> None:
        self.live = live

    def active_camera_task_ids(self) -> set[str]:
        with self._lock:
            return {task_id for task_id, job in self._camera_jobs.items()
                    if not job.stop_event.is_set() and (job.thread is None or job.thread.is_alive())}

    def camera_task_mode(self, task_id: str) -> str | None:
        with self._lock:
            job = self._camera_jobs.get(task_id)
            return job.camera_mode if job is not None and not job.stop_event.is_set() else None

    def start_client_camera(self, actor: AuthUser, *, source: str) -> dict[str, Any]:
        """Start a real task for authenticated browser-frame input (no physical camera claim)."""
        with self._lock:
            existing = next((job for job in self._camera_jobs.values()
                             if job.user_id == actor.id and not job.stop_event.is_set()), None)
            if existing is not None:
                return {"id": existing.task_id, "status": "running", "source_label": existing.source,
                        "mode": existing.camera_mode}
        return self.start_camera_screening(actor, camera_source=source, open_stream=False, detection_mode="face")

    def start_browser_camera(self, actor: AuthUser, *, source: str, detection_mode: str) -> dict[str, Any]:
        with self._lock:
            if any(not job.stop_event.is_set() for job in self._camera_jobs.values()):
                raise RuntimeError("已有摄像头筛查会话正在运行")
        return self.start_camera_screening(actor, camera_source=source, open_stream=False,
                                           detection_mode=detection_mode)

    def set_active_camera_mode(self, mode: str, *, user_id: int) -> None:
        if mode == "face":
            if not self.vision.yunet_status()["ready"]:
                raise RuntimeError("人脸检测模型未就绪")
            model_info = None
        elif mode == "object":
            model_info = self.vision.resolve_active_model("lan_camera")
            if not model_info.ready:
                raise RuntimeError("当前模式未绑定唯一有效实时模型版本")
        else:
            raise ValueError("不支持的摄像头检测模式")
        with self._lock:
            jobs = [job for job in self._camera_jobs.values() if not job.stop_event.is_set()]
            if any(job.user_id != user_id for job in jobs):
                raise RuntimeError("其他账号的摄像头会话正在运行")
            if not jobs:
                return
            for job in jobs:
                job.camera_mode = mode
                job.model_info = model_info

    def _sync_live_hit(self, item_id: str | None, *, detection_mode: str | None = None) -> None:
        if item_id and self.live is not None:
            self.live.sync_screening_item(item_id, mode=detection_mode)

    def _serialize_item(self, item: ScreeningItem, task: ScreeningTask | None = None) -> dict[str, Any]:
        detections = []
        try:
            detections = json.loads(item.detections_json or "[]")
        except Exception:
            detections = []
        capture_missing = False
        capture_url = ""
        annotated_url = ""
        if item.capture_path:
            if (self.settings.data_dir / item.capture_path).is_file():
                capture_url = f"/api/files/{item.capture_path}"
            else:
                capture_missing = True
        if item.annotated_path:
            if (self.settings.data_dir / item.annotated_path).is_file():
                annotated_url = f"/api/files/{item.annotated_path}"
            else:
                capture_missing = True
        payload = {
            "id": item.id,
            "task_id": item.task_id,
            "ordinal": item.ordinal,
            "item_label": item.item_label,
            "status": item.status,
            "error_reason": item.error_reason,
            "detections": detections,
            "capture_url": capture_url,
            "annotated_url": annotated_url,
            "capture_missing": capture_missing,
            "pushed_to_office": item.pushed_to_office,
            "push_count": item.push_count,
            "last_pushed_at": item.last_pushed_at,
            "last_pushed_by": item.last_pushed_by,
            "created_at": item.created_at,
        }
        if task is not None:
            payload.update({
                "task_type": task.task_type,
                "task_type_label": TASK_TYPE_LABELS.get(task.task_type, task.task_type),
                "source_label": task.source_label,
                "operator_name": task.operator_name,
                "model_tier": task.model_tier,
                "model_version": task.model_version,
            })
        return payload

    def _serialize_task(self, task: ScreeningTask, items: list[ScreeningItem] | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": task.id,
            "task_type": task.task_type,
            "task_type_label": TASK_TYPE_LABELS.get(task.task_type, task.task_type),
            "operator_id": task.operator_id,
            "operator_name": task.operator_name,
            "source_label": task.source_label,
            "model_tier": task.model_tier,
            "model_version": task.model_version,
            "status": task.status,
            "total_items": task.total_items,
            "processed_items": task.processed_items,
            "hit_count": task.hit_count,
            "error_message": task.error_message,
            "started_at": task.started_at,
            "ended_at": task.ended_at,
        }
        if items is not None:
            data["items"] = [self._serialize_item(i, task) for i in items]
        return data

    # --- FR-03 模式 1：静态图片批量比对 ---
    def run_static_batch(
        self,
        actor: AuthUser,
        files: list[tuple[str, bytes]],
    ) -> dict[str, Any]:
        if not files:
            raise ValueError("请先选择至少一张图片")
        if len(files) > self.settings.max_static_images:
            raise ValueError(f"单次最多上传 {self.settings.max_static_images} 张图片")

        model_info = self.vision.resolve_active_model("static_image")
        if not model_info.ready:
            raise RuntimeError(f"模型未就绪：{model_info.reason}")

        with self.db.session() as db:
            task = ScreeningTask(
                task_type="static_image",
                operator_id=actor.id,
                operator_name=actor.username,
                source_label=f"静态图片批量（{len(files)} 张）",
                model_tier=model_info.tier,
                model_version=model_info.version_name,
                status="running",
                total_items=len(files),
                processed_items=0,
                hit_count=0,
            )
            db.add(task)
            db.flush()
            task_id = task.id

        item_results: list[dict[str, Any]] = []
        processed = 0
        hits = 0

        for idx, (filename, raw) in enumerate(files, start=1):
            safe_name = os.path.basename(filename or f"image_{idx}.jpg")
            ext = Path(safe_name).suffix.lower()
            err = ""
            if ext not in ALLOWED_IMAGE_EXTS:
                err = "格式不符，仅支持 jpg/png 图片"
            elif not raw:
                err = "文件内容为空"
            elif len(raw) > self.settings.max_static_image_bytes:
                err = "单张图片大小超过 20MB 上限"

            if err:
                with self.db.session() as db:
                    item = ScreeningItem(
                        task_id=task_id,
                        ordinal=idx,
                        item_label=safe_name,
                        status="failed",
                        error_reason=err,
                    )
                    db.add(item)
                    db.flush()
                    t_row = db.get(ScreeningTask, task_id)
                    assert t_row is not None
                    processed += 1
                    t_row.processed_items = processed
                    item_results.append(self._serialize_item(item, t_row))
                continue

            try:
                frame = self.vision.decode_image_bytes(raw)
                detections, _ = self.vision.detect_suspect(frame, mode="static_image", model_info=model_info)
                is_hit = len(detections) > 0
                raw_rel, ann_rel = self.vision.save_capture_pair(
                    frame, suspects=detections, prefix=f"static_{task_id[:6]}_{idx}"
                )
                with self.db.session() as db:
                    item = ScreeningItem(
                        task_id=task_id,
                        ordinal=idx,
                        item_label=safe_name,
                        status="hit" if is_hit else "miss",
                        detections_json=json.dumps([d.to_dict() for d in detections], ensure_ascii=False),
                        capture_path=raw_rel,
                        annotated_path=ann_rel,
                    )
                    db.add(item)
                    db.flush()
                    t_row = db.get(ScreeningTask, task_id)
                    assert t_row is not None
                    processed += 1
                    if is_hit:
                        hits += 1
                    t_row.processed_items = processed
                    t_row.hit_count = hits
                    serialized = self._serialize_item(item, t_row)
                    item_results.append(serialized)
                    self.presence.broadcast_screening_frame({
                        "task_id": task_id,
                        "mode": "static_image",
                        "ordinal": idx,
                        "total": len(files),
                        "item": serialized,
                    })
                if is_hit:
                    # This path invokes the configured YOLO target detector, so
                    # the alert projection can state object mode from the call
                    # site rather than relying on DetectionBox.to_dict metadata.
                    self._sync_live_hit(item.id, detection_mode="object")
            except Exception as exc:
                with self.db.session() as db:
                    item = ScreeningItem(
                        task_id=task_id,
                        ordinal=idx,
                        item_label=safe_name,
                        status="failed",
                        error_reason=str(exc),
                    )
                    db.add(item)
                    db.flush()
                    t_row = db.get(ScreeningTask, task_id)
                    assert t_row is not None
                    processed += 1
                    t_row.processed_items = processed
                    item_results.append(self._serialize_item(item, t_row))

        with self.db.session() as db:
            t_row = db.get(ScreeningTask, task_id)
            assert t_row is not None
            t_row.status = "completed"
            t_row.processed_items = processed
            t_row.hit_count = hits
            t_row.ended_at = now_ts()
            summary = self._serialize_task(t_row)
            summary["items"] = item_results

        self.presence.broadcast_metrics()
        return summary

    # --- FR-03 模式 2：动态视频文件抽帧比对 ---
    def run_video_screening(
        self,
        actor: AuthUser,
        *,
        filename: str,
        raw_bytes: bytes,
        sample_interval: int = 10,
        max_samples: int = 120,
    ) -> dict[str, Any]:
        safe_name = os.path.basename(filename or "video.mp4")
        if not raw_bytes:
            raise ValueError("视频文件内容为空")
        if len(raw_bytes) > self.settings.max_video_bytes:
            raise ValueError("视频文件超过 200MB 限制")

        model_info = self.vision.resolve_active_model("video_file")
        if not model_info.ready:
            raise RuntimeError(f"模型未就绪：{model_info.reason}")

        suffix = Path(safe_name).suffix.lower() or ".mp4"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix, dir=str(self.settings.uploads_dir)) as tmp:
                tmp.write(raw_bytes)
                tmp_path = Path(tmp.name)

            cap = cv2.VideoCapture(str(tmp_path))
            if not cap.isOpened():
                cap.release()
                raise ValueError("视频无法解码，请检查视频编码格式或文件完整性")

            # 先尝试读取首帧确认确实可解码
            ok_first, first_frame = cap.read()
            if not ok_first or first_frame is None:
                cap.release()
                raise ValueError("视频无可解码画面帧，整段检测失败")

            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            if fps <= 0 or fps > 240:
                fps = 25.0
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            step = max(1, min(sample_interval, max(1, int(round(fps / 2.0)))))
            if total_frames > 0 and total_frames // step > max_samples:
                step = max(1, total_frames // max_samples)

            with self.db.session() as db:
                task = ScreeningTask(
                    task_type="video_file",
                    operator_id=actor.id,
                    operator_name=actor.username,
                    source_label=safe_name,
                    model_tier=model_info.tier,
                    model_version=model_info.version_name,
                    status="running",
                    total_items=0,
                    processed_items=0,
                    hit_count=0,
                )
                db.add(task)
                db.flush()
                task_id = task.id

            items_out: list[dict[str, Any]] = []
            frame_idx = 0
            sampled = 0
            hits = 0
            prev_gray: np.ndarray | None = None

            current_frame: np.ndarray | None = first_frame
            while current_frame is not None and sampled < max_samples:
                gray = cv2.cvtColor(current_frame, cv2.COLOR_BGR2GRAY)
                gray_small = cv2.resize(gray, (64, 36))
                scene_changed = False
                if prev_gray is not None:
                    diff = float(np.mean(cv2.absdiff(gray_small, prev_gray)))
                    scene_changed = diff >= 18.0
                if frame_idx == 0 or (frame_idx % step == 0) or scene_changed:
                    sampled += 1
                    prev_gray = gray_small
                    detections, _ = self.vision.detect_suspect(current_frame, mode="video_file", model_info=model_info)
                    is_hit = len(detections) > 0
                    raw_rel, ann_rel = "", ""
                    if is_hit or sampled <= 30:
                        raw_rel, ann_rel = self.vision.save_capture_pair(
                            current_frame, suspects=detections, prefix=f"vid_{task_id[:6]}_{frame_idx}"
                        )
                    ts_sec = frame_idx / fps
                    label = f"第 {frame_idx + 1} 帧 ({ts_sec:.1f}s)"
                    with self.db.session() as db:
                        item = ScreeningItem(
                            task_id=task_id,
                            ordinal=sampled,
                            item_label=label,
                            status="hit" if is_hit else "miss",
                            detections_json=json.dumps([d.to_dict() for d in detections], ensure_ascii=False),
                            capture_path=raw_rel,
                            annotated_path=ann_rel,
                        )
                        db.add(item)
                        db.flush()
                        t_row = db.get(ScreeningTask, task_id)
                        assert t_row is not None
                        if is_hit:
                            hits += 1
                        t_row.total_items = sampled
                        t_row.processed_items = sampled
                        t_row.hit_count = hits
                        serialized = self._serialize_item(item, t_row)
                        items_out.append(serialized)
                        self.presence.broadcast_screening_frame({
                            "task_id": task_id,
                            "mode": "video_file",
                            "ordinal": sampled,
                            "item": serialized,
                        })
                    if is_hit:
                        self._sync_live_hit(item.id, detection_mode="object")

                ok_next, next_frame = cap.read()
                frame_idx += 1
                current_frame = next_frame if ok_next else None

            cap.release()
            with self.db.session() as db:
                t_row = db.get(ScreeningTask, task_id)
                assert t_row is not None
                t_row.status = "completed"
                t_row.total_items = sampled
                t_row.processed_items = sampled
                t_row.hit_count = hits
                t_row.ended_at = now_ts()
                summary = self._serialize_task(t_row)
                summary["items"] = items_out

            self.presence.broadcast_metrics()
            return summary
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # --- FR-03 模式 3：局域网摄像头实时比对 ---
    def start_camera_screening(
        self,
        actor: AuthUser,
        *,
        camera_source: str,
        open_stream: bool = True,
        detection_mode: str = "object",
    ) -> dict[str, Any]:
        source = camera_source.strip()
        if not source:
            raise ValueError("请先填写局域网摄像头来源")

        if detection_mode == "face":
            status = self.vision.yunet_status()
            if not status["ready"]:
                raise RuntimeError("人脸检测模型未就绪")
            model_info = None
            model_tier, model_version = "YuNet", "YuNet"
        elif detection_mode == "object":
            model_info = self.vision.resolve_active_model("lan_camera")
            if not model_info.ready:
                raise RuntimeError(f"模型未就绪：{model_info.reason}")
            model_tier, model_version = model_info.tier, model_info.version_name
        else:
            raise ValueError("不支持的摄像头检测模式")

        cap = None
        if open_stream:
            src_arg: int | str = int(source) if source.isdigit() else source
            cap = cv2.VideoCapture(src_arg)
            if not cap.isOpened():
                cap.release()
                raise RuntimeError(f"摄像头来源无法打开：{source}")

        with self.db.session() as db:
            task = ScreeningTask(
                task_type="lan_camera",
                operator_id=actor.id,
                operator_name=actor.username,
                source_label=source,
                model_tier=model_tier,
                model_version=model_version,
                status="running",
            )
            db.add(task)
            db.flush()
            task_id = task.id
            summary = self._serialize_task(task)

        stop_event = threading.Event()
        job = ActiveCameraJob(task_id=task_id, source=source, model_info=model_info, stop_event=stop_event,
                              user_id=actor.id, camera_mode=detection_mode)

        if cap is not None:
            def _worker() -> None:
                try:
                    while not stop_event.is_set():
                        ok, frame = cap.read()
                        if not ok or frame is None:
                            self._finish_camera_task(task_id, status="stopped", error_message="摄像头连接中断")
                            break
                        try:
                            self.process_camera_frame(task_id, frame)
                        except Exception as exc:
                            self._finish_camera_task(task_id, status="failed", error_message=str(exc))
                            break
                        stop_event.wait(0.2)
                finally:
                    cap.release()
                    with self._lock:
                        self._camera_jobs.pop(task_id, None)

            t = threading.Thread(target=_worker, daemon=True, name=f"cam-screen-{task_id[:6]}")
            job.thread = t
            with self._lock:
                self._camera_jobs[task_id] = job
            t.start()
        else:
            with self._lock:
                self._camera_jobs[task_id] = job

        self.presence.broadcast_metrics()
        return summary

    def process_camera_frame(self, task_id: str, frame_bgr: np.ndarray) -> dict[str, Any]:
        """对单帧执行摄像头实时推理（锁定任务开始时的权重档位，不因中途切换权重重算）。"""
        started = time.perf_counter()
        with self._lock:
            job = self._camera_jobs.get(task_id)
        if job is None or job.stop_event.is_set():
            raise ValueError("该摄像头实时任务未运行或已停止")

        with self._lock:
            camera_mode = job.camera_mode
            model_info_snapshot = job.model_info
        if camera_mode == "face":
            faces = self.vision.detect_faces_yunet(frame_bgr)
            detections = [{"bbox": list(face.bbox), "confidence": face.confidence,
                           "keypoints": {name: list(point) for name, point in face.keypoints.items()}}
                          for face in faces]
            info = {"tier": "YuNet", "version_name": "YuNet"}
            is_hit = False  # A detected face is not an identity/target match.
            annotated = self.vision.annotate_frame(frame_bgr, faces=faces)
        else:
            suspects, model_info = self.vision.detect_suspect(frame_bgr, mode="lan_camera", model_info=model_info_snapshot)
            detections = [d.to_dict() for d in suspects]
            info = {"tier": model_info.tier, "version_name": model_info.version_name}
            is_hit = bool(suspects)
            annotated = self.vision.annotate_frame(frame_bgr, suspects=suspects)
        frame_b64 = self.vision.encode_frame_b64(annotated)

        item_payload = None
        with self.db.session() as db:
            t_row = db.get(ScreeningTask, task_id)
            if t_row is None or t_row.status != "running":
                raise ValueError("任务已结束")
            t_row.processed_items += 1
            t_row.total_items = t_row.processed_items
            if is_hit:
                raw_rel, ann_rel = self.vision.save_capture_pair(
                    frame_bgr, suspects=detections, prefix=f"cam_{task_id[:6]}"
                )
                item = ScreeningItem(
                    task_id=task_id,
                    ordinal=t_row.processed_items,
                    item_label=f"{t_row.source_label} 实时帧 #{t_row.processed_items}",
                    status="hit",
                    detections_json=json.dumps(detections, ensure_ascii=False),
                    capture_path=raw_rel,
                    annotated_path=ann_rel,
                )
                db.add(item)
                db.flush()
                t_row.hit_count += 1
                item_payload = self._serialize_item(item, t_row)

            ws_payload = {
                "task_id": task_id,
                "mode": "lan_camera",
                "source": t_row.source_label,
                "model_tier": info["tier"],
                "model_version": info["version_name"],
                "processed_items": t_row.processed_items,
                "hit_count": t_row.hit_count,
                "detections": detections,
                "faces": detections if camera_mode == "face" else None,
                "frame_b64": frame_b64,
                "hit_item": item_payload,
                "observed_at": time.time(),
            }

        self.presence.broadcast_screening_frame(ws_payload)
        if self.live is not None:
            height, width = frame_bgr.shape[:2]
            self.live.record_camera_frame(
                task_id, frame_b64=frame_b64, width=width, height=height,
                detections=detections,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                processed=ws_payload["processed_items"],
                mode=camera_mode,
            )
        if is_hit:
            self._sync_live_hit(item_payload["id"] if item_payload else None, detection_mode=camera_mode)
            self.presence.broadcast_metrics()
        return ws_payload

    def stop_camera_screening(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._camera_jobs.pop(task_id, None)
        if job is not None:
            job.stop_event.set()
            if job.thread is not None and job.thread.is_alive():
                job.thread.join(timeout=2.0)
        return self._finish_camera_task(task_id, status="stopped")

    def fail_camera_screening(self, task_id: str, reason: str) -> dict[str, Any]:
        """End a live task as failed when the frame-processing pipeline breaks."""
        with self._lock:
            job = self._camera_jobs.pop(task_id, None)
        if job is not None:
            job.stop_event.set()
            if job.thread is not None and job.thread.is_alive():
                job.thread.join(timeout=2.0)
        return self._finish_camera_task(task_id, status="failed", error_message=reason[:240])

    def _finish_camera_task(self, task_id: str, *, status: str, error_message: str = "") -> dict[str, Any]:
        with self.db.session() as db:
            t_row = db.get(ScreeningTask, task_id)
            if t_row is None:
                raise ValueError("任务不存在")
            if t_row.status == "running":
                t_row.status = status
                t_row.ended_at = now_ts()
                if error_message:
                    t_row.error_message = error_message
            summary = self._serialize_task(t_row)
        self.presence.broadcast_metrics()
        return summary

    # --- FR-02 首页最近命中摘要 & FR-05 筛查历史 ---
    def recent_hits(self, limit: int = 8) -> list[dict[str, Any]]:
        with self.db.read_session() as db:
            rows = db.execute(
                select(ScreeningItem, ScreeningTask)
                .join(ScreeningTask, ScreeningItem.task_id == ScreeningTask.id)
                .where(ScreeningItem.status == "hit")
                .order_by(desc(ScreeningItem.created_at))
                .limit(limit)
            ).all()
        return [self._serialize_item(item, task) for item, task in rows]

    def query_history(
        self,
        *,
        task_type: str | None = None,
        hit_filter: str | None = None,  # all | hit | miss
        start_ts: float | None = None,
        end_ts: float | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, 500))
        with self.db.read_session() as db:
            # 任务列表（支持包含无人命中的已完成任务）
            t_stmt = select(ScreeningTask).order_by(desc(ScreeningTask.started_at))
            if task_type and task_type in TASK_TYPE_LABELS:
                t_stmt = t_stmt.where(ScreeningTask.task_type == task_type)
            if start_ts is not None:
                t_stmt = t_stmt.where(ScreeningTask.started_at >= start_ts)
            if end_ts is not None:
                t_stmt = t_stmt.where(ScreeningTask.started_at <= end_ts)
            if hit_filter == "hit":
                t_stmt = t_stmt.where(ScreeningTask.hit_count > 0)
            elif hit_filter == "miss":
                valid_misses = (
                    select(func.count(ScreeningItem.id))
                    .where(
                        ScreeningItem.task_id == ScreeningTask.id,
                        ScreeningItem.status == "miss",
                        ScreeningItem.error_reason == "",
                    )
                    .correlate(ScreeningTask)
                    .scalar_subquery()
                )
                invalid_items = (
                    select(ScreeningItem.id)
                    .where(
                        ScreeningItem.task_id == ScreeningTask.id,
                        or_(ScreeningItem.status != "miss", ScreeningItem.error_reason != ""),
                    )
                    .correlate(ScreeningTask)
                    .exists()
                )
                any_items = (
                    select(ScreeningItem.id)
                    .where(ScreeningItem.task_id == ScreeningTask.id)
                    .correlate(ScreeningTask)
                    .exists()
                )
                common_success = and_(
                    ScreeningTask.hit_count == 0,
                    ScreeningTask.processed_items > 0,
                    ScreeningTask.processed_items == ScreeningTask.total_items,
                    func.trim(ScreeningTask.error_message) == "",
                    ScreeningTask.ended_at.is_not(None),
                )
                completed_file_miss = and_(
                    ScreeningTask.task_type.in_(("static_image", "video_file")),
                    ScreeningTask.status == "completed",
                    valid_misses == ScreeningTask.processed_items,
                    ~invalid_items,
                )
                clean_camera_stop = and_(
                    ScreeningTask.task_type == "lan_camera",
                    ScreeningTask.status == "stopped",
                    ~any_items,
                )
                clean_flow_session = (
                    select(FlowSession.id)
                    .where(
                        FlowSession.task_id == ScreeningTask.id,
                        FlowSession.status == "stopped",
                        FlowSession.ended_at == ScreeningTask.ended_at,
                        FlowSession.alert_count == 0,
                    )
                    .correlate(ScreeningTask)
                    .exists()
                )
                completed_flow_miss = and_(
                    ScreeningTask.task_type == "camera_flow_alert",
                    ScreeningTask.status == "completed",
                    clean_flow_session,
                    ~any_items,
                )
                # Legacy stopped/stopped flows do not prove a normal completion.
                t_stmt = t_stmt.where(common_success, or_(completed_file_miss, clean_camera_stop, completed_flow_miss))
            tasks = db.scalars(t_stmt.limit(limit)).all()

            # 抓拍/结果明细列表
            i_stmt = (
                select(ScreeningItem, ScreeningTask)
                .join(ScreeningTask, ScreeningItem.task_id == ScreeningTask.id)
                .order_by(desc(ScreeningItem.created_at))
            )
            if task_type and task_type in TASK_TYPE_LABELS:
                i_stmt = i_stmt.where(ScreeningTask.task_type == task_type)
            if hit_filter == "hit":
                i_stmt = i_stmt.where(ScreeningItem.status == "hit")
            elif hit_filter == "miss":
                i_stmt = i_stmt.where(ScreeningItem.status == "miss")
            if start_ts is not None:
                i_stmt = i_stmt.where(ScreeningItem.created_at >= start_ts)
            if end_ts is not None:
                i_stmt = i_stmt.where(ScreeningItem.created_at <= end_ts)
            item_rows = db.execute(i_stmt.limit(limit)).all()

        return {
            "tasks": [self._serialize_task(t) for t in tasks],
            "items": [self._serialize_item(item, task) for item, task in item_rows],
        }

    # --- FR-05 / FR-06 告警一键推送缉私办通 ---
    def push_item_to_office(self, actor: AuthUser, item_id: str, note: str = "") -> dict[str, Any]:
        with self.db.read_session() as db:
            item = db.get(ScreeningItem, item_id)
            if item is None:
                raise ValueError("抓拍记录不存在")
            if item.status != "hit":
                raise ValueError("仅命中记录允许推送告警到缉私办通")
            task = db.get(ScreeningTask, item.task_id)
            assert task is not None
            next_seq = item.push_count + 1
            file_path = item.annotated_path or item.capture_path
            file_name = os.path.basename(file_path) if file_path else f"alert_{item.id[:8]}.jpg"
            source_label = f"{TASK_TYPE_LABELS.get(task.task_type, task.task_type)} · {task.source_label}"

        # 先执行办通写入与广播；若失败则不改写 pushed_to_office 标记（符合 FR-05 异常处理）
        office_msg = self.office.send_alert_capture(
            actor,
            screening_item_id=item_id,
            file_path=file_path,
            file_name=file_name,
            source_label=source_label,
            push_seq=next_seq,
            note=note,
        )

        with self.db.session() as db:
            item_row = db.get(ScreeningItem, item_id)
            assert item_row is not None
            item_row.pushed_to_office = True
            item_row.push_count = next_seq
            item_row.last_pushed_at = now_ts()
            item_row.last_pushed_by = actor.username
            task_row = db.get(ScreeningTask, item_row.task_id)
            self.db.record_audit(
                db,
                actor_id=actor.id,
                actor_name=actor.username,
                action="alert.push_office",
                target=item_id,
                detail={"push_seq": next_seq, "office_message_id": office_msg["id"]},
            )
            updated_item = self._serialize_item(item_row, task_row)

        return {"item": updated_item, "office_message": office_msg}

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._camera_jobs.keys())
        for tid in ids:
            try:
                self.stop_camera_screening(tid)
            except Exception:
                pass
