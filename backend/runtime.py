import asyncio
import logging
import math
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

import numpy as np
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .db import (
    Alert, CameraHistory, Photo, PhotoFeature, Subject, Template, TemplateJob, cleanup, engine, identifier,
    log, remove_files, store, timestamp, write,
)
from .objects import ObjectVision, object_results
from .settings import CAMERA, DATA, THRESHOLD, DetectionMode
from .vision import GalleryEntry, InvalidImage, REASONS, Vision, decode, jpeg, results

logger = logging.getLogger(__name__)
FEATURE_PIPELINES = {"face": "sface-1", "object": "efficientnet-b0-1"}


def queue_job(db: Session, subject: Subject) -> None:
    db.execute(update(TemplateJob).where(
        TemplateJob.subject_id == subject.id, TemplateJob.state.in_(["queued", "running"])
    ).values(state="superseded", finished_at=timestamp()))
    subject.revision += 1
    subject.updated_at = timestamp()
    db.add(TemplateJob(subject_id=subject.id, revision=subject.revision, mode=subject.mode))


def gallery(mode: DetectionMode = "face") -> list[GalleryEntry]:
    with Session(engine) as db:
        rows = db.execute(select(Subject, Template).join(
            Template, (Template.subject_id == Subject.id)
            & (Template.revision == Subject.active_revision)
        ).where(Subject.enabled.is_(True), Subject.mode == mode)).all()
        return [GalleryEntry(subject.id, subject.code, subject.label, template.revision,
                             np.asarray(template.vectors, dtype=np.float32))
                for subject, template in rows]


def finish_job(db: Session, job: TemplateJob, vectors: list[list[float]]) -> None:
    subject = db.get(Subject, job.subject_id)
    job.finished_at = timestamp()
    if subject is None or subject.revision != job.revision:
        job.state = "superseded"
    elif len(vectors) < 3:
        job.state = "failed"
        job.error = f"至少需要 3 张通过处理的不同图片，本次通过 {len(vectors)} 张"
    else:
        db.add(Template(subject_id=subject.id, revision=job.revision, vectors=vectors))
        subject.active_revision = job.revision
        subject.updated_at = timestamp()
        job.state = "published"
    log(db, "system", f"template.{job.state}", job.subject_id)


class Runtime:
    def __init__(self) -> None:
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vision")
        self.model: Vision | None = None
        self.object_model: ObjectVision | None = None
        self.vision_state = "loading"
        self.object_state = "loading"
        self.mode: DetectionMode = "face"
        self.mode_version = 0
        self.galleries: dict[str, list[GalleryEntry]] = {}
        self.publisher: object | None = None
        self.camera_state = "offline"
        self.pending: tuple[object, bytes, float] | None = None
        self.frame: bytes | None = None
        self.previews: deque[tuple[int, bytes]] = deque(maxlen=4)
        self.frame_time = 0.0
        self.faces: list[dict] = []
        self.frame_version = 0
        self.size = [1280, 720]
        self.hits: deque[set[tuple[str, int]]] = deque(maxlen=5)
        self.cooldown: dict[str, float] = {}
        self.timings: deque[tuple[float, float]] = deque(maxlen=4000)
        self.received = self.processed = self.dropped = 0
        self.stream_started = 0.0
        self.last_session: dict | None = None
        self.tasks: list[asyncio.Task] = []
        self.changed = asyncio.Event()
        self.jobs_changed = asyncio.Event()
        self.interactive = asyncio.Semaphore(2)

    async def run(self, function, *args):
        return await asyncio.get_running_loop().run_in_executor(self.executor, function, *args)

    async def start(self) -> None:
        with write() as db:
            db.execute(update(TemplateJob).where(TemplateJob.state == "running")
                       .values(state="queued", progress=0, issues={}))
        self.tasks = [asyncio.create_task(self.load()), asyncio.create_task(self.load_objects()),
                      asyncio.create_task(self.frames()),
                      asyncio.create_task(self.jobs()), asyncio.create_task(self.maintenance())]

    async def stop(self) -> None:
        if self.publisher is not None:
            self.release(self.publisher)
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with suppress(asyncio.CancelledError):
                await task
        self.executor.shutdown(wait=True, cancel_futures=True)

    async def load(self) -> None:
        try:
            self.model = await self.run(Vision)
            self.vision_state = "ready"
            self.jobs_changed.set()
        except Exception:
            self.vision_state = "error"
            logger.exception("Vision model startup failed")

    async def load_objects(self) -> None:
        try:
            self.object_model = await self.run(ObjectVision)
            self.object_state = "ready"
            self.jobs_changed.set()
        except Exception:
            self.object_state = "error"
            logger.exception("Object model startup failed")

    def set_mode(self, mode: DetectionMode) -> None:
        if mode != self.mode:
            self.mode = mode
            self.mode_version += 1
            self.hits.clear()
            self.faces = []
            self.checkpoint("mode_changed")

    def invalidate_gallery(self) -> None:
        self.galleries.clear()
        self.hits.clear()
        self.faces = []

    def entries(self, mode: DetectionMode) -> list[GalleryEntry]:
        if mode not in self.galleries:
            self.galleries[mode] = gallery(mode)
        return self.galleries[mode]

    def ready(self, mode: DetectionMode) -> bool:
        return self.model is not None if mode == "face" else self.object_model is not None

    async def analyze(self, image: np.ndarray, mode: DetectionMode) -> list[dict]:
        if mode == "object" and self.object_model is not None:
            with_gallery = bool(self.entries(mode))
            regions = await self.run(lambda: self.object_model.inspect(image, with_gallery=with_gallery))
            return object_results(regions, self.entries(mode))
        if mode == "face" and self.model is not None:
            faces = await self.run(self.model.process, image)
            return results(faces, self.entries(mode), THRESHOLD)
        raise RuntimeError("所选模式的识别模型尚未就绪")

    def status(self, *, detailed: bool = True) -> dict:
        now = time.monotonic()
        elapsed = max(0.001, now - self.stream_started) if self.stream_started else 0
        recent = [delay for end, delay in self.timings if now - end <= 10]
        delays = sorted(delay for _, delay in self.timings)
        return {
            "id": CAMERA, "state": self.camera_state, "mode": self.mode,
            "vision": self.vision_state if self.mode == "face" else self.object_state,
            "models": {"face": self.vision_state, "object": self.object_state},
            "frame_version": self.frame_version, "size": self.size,
            "faces": self.faces if detailed and self.mode == "face" else [],
            "detections": self.faces if detailed else [
                {"status": "object_detected", "message": item["detector_label"], "box": item["box"]}
                for item in self.faces if item.get("detector_label")
            ],
            "received": self.received, "processed": self.processed, "dropped": self.dropped,
            "fps": round(len(recent) / max(1, min(10, elapsed)), 2),
            "latency_ms": round(recent[-1], 1) if recent else None,
            "p95_ms": round(delays[math.ceil(len(delays) * 0.95) - 1], 1) if delays else None,
            "duration_s": round(elapsed, 1), "last_session": self.last_session,
        }

    def checkpoint(self, state: str) -> None:
        metrics = self.status(detailed=False)
        keys = ("mode", "received", "processed", "dropped", "fps", "p95_ms", "duration_s")
        try:
            with write() as db:
                db.add(CameraHistory(state=state, metrics={key: metrics[key] for key in keys}))
        except Exception:
            logger.exception("Failed to store camera history")

    def acquire(self, token: object) -> bool:
        if self.publisher is not None:
            return False
        self.publisher = token
        self.camera_state = "connecting"
        self.stream_started = time.monotonic()
        self.received = self.processed = self.dropped = 0
        self.timings.clear()
        self.hits.clear()
        self.checkpoint("connected")
        return True

    def release(self, token: object) -> None:
        if self.publisher is not token:
            return
        if self.pending is not None:
            self.dropped += 1
        self.last_session = self.status(detailed=False)
        self.last_session.pop("last_session", None)
        self.checkpoint("offline")
        self.publisher = self.pending = self.frame = None
        self.previews.clear()
        self.faces = []
        self.camera_state = "offline"
        self.stream_started = 0
        self.timings.clear()
        self.hits.clear()
        self.frame_version += 1

    def accept(self, token: object, data: bytes) -> None:
        self.received += 1
        if self.pending is not None:
            self.dropped += 1
        self.pending = (token, data, time.monotonic())
        self.changed.set()

    def preview(self, version: int | None) -> bytes | None:
        if version is not None:
            return next((data for index, data in self.previews if index == version), self.frame)
        return self.frame

    def update_preview(self, image: np.ndarray, data: bytes, faces: list[dict]) -> None:
        self.camera_state = "online"
        self.frame = data
        self.frame_time = time.monotonic()
        self.size = list(reversed(image.shape[:2]))
        self.frame_version += 1
        self.faces = faces
        self.previews.append((self.frame_version, data))

    async def frames(self) -> None:
        while True:
            await self.changed.wait()
            self.changed.clear()
            pending, self.pending = self.pending, None
            if pending is None:
                continue
            token, data, received = pending
            mode, version = self.mode, self.mode_version
            try:
                image = await self.run(lambda: decode(data, frame=True))
                if self.publisher is not token:
                    continue
                if version != self.mode_version:
                    self.dropped += 1
                    continue
                if not self.ready(mode):
                    self.update_preview(image, data, [])
                    self.dropped += 1
                    continue
                matches = await self.analyze(image, mode)
                if self.publisher is not token:
                    continue
                if version != self.mode_version:
                    self.dropped += 1
                    continue
                self.update_preview(image, data, matches)
                self.record_alerts(image)
                end = time.monotonic()
                self.timings.append((end, (end - received) * 1000))
                self.processed += 1
            except InvalidImage:
                if self.publisher is token:
                    self.dropped += 1
                    self.faces = [{"status": "invalid_frame", "message": "收到无效画面"}]
            except Exception:
                logger.exception("Frame processing failed")
                if self.publisher is token:
                    self.dropped += 1
                    self.faces = [{"status": "inference_error", "message": "画面分析失败"}]

    def record_alerts(self, image: np.ndarray) -> None:
        candidates: dict[str, dict] = {}
        for face in self.faces:
            if face["status"] == "candidate":
                key = face["subject_id"]
                if key not in candidates or face["score"] > candidates[key]["score"]:
                    candidates[key] = face
        self.hits.append({(subject_id, face["revision"]) for subject_id, face in candidates.items()})
        now = time.monotonic()
        self.cooldown = {key: end for key, end in self.cooldown.items() if now < end}
        for subject_id, face in candidates.items():
            key = (subject_id, face["revision"])
            if subject_id in self.cooldown or sum(key in hit for hit in self.hits) < 3:
                continue
            event_id = identifier()
            relative = f"alerts/{event_id}.jpg"
            x1, y1, x2, y2 = face["box"]
            saved = False
            try:
                content = jpeg(image[y1:y2, x1:x2])
                with write() as db:
                    subject = db.get(Subject, subject_id)
                    if not subject or not subject.enabled or subject.active_revision != face["revision"]:
                        continue
                    store(relative, content)
                    saved = True
                    db.add(Alert(id=event_id, subject_id=subject_id, code=subject.code,
                                 label=subject.label, camera_id=CAMERA, mode=subject.mode, score=face["score"],
                                 revision=face["revision"], path=relative))
                    log(db, "system", "alert.create", event_id)
            except Exception:
                if saved:
                    remove_files([DATA / relative])
                raise
            self.cooldown[subject_id] = now + 30

    async def identify(self, content: bytes, mode: DetectionMode = "face") -> list[dict]:
        if not self.ready(mode):
            raise RuntimeError("识别模型尚未就绪")
        async with self.interactive:
            return await self.analyze(await self.run(decode, content), mode)

    async def jobs(self) -> None:
        while True:
            self.jobs_changed.clear()
            if self.model is not None or self.object_model is not None:
                try:
                    if await self.next_job():
                        continue
                except Exception:
                    logger.exception("Template scheduler failed")
                    await asyncio.sleep(1)
                    continue
            await self.jobs_changed.wait()

    async def next_job(self) -> bool:
        ready_modes = [mode for mode in ("face", "object") if self.ready(mode)]
        with write() as db:
            job = db.scalar(select(TemplateJob).where(TemplateJob.state == "queued",
                                                      TemplateJob.mode.in_(ready_modes))
                            .order_by(TemplateJob.created_at).limit(1))
            if job is None:
                return False
            photos = db.scalars(select(Photo).where(Photo.subject_id == job.subject_id)
                                .order_by(Photo.created_at)).all()
            pipeline = FEATURE_PIPELINES[job.mode]
            existing = db.scalars(select(PhotoFeature).join(Photo, Photo.id == PhotoFeature.photo_id)
                                  .where(Photo.subject_id == job.subject_id,
                                         PhotoFeature.pipeline == pipeline))
            cached = {row.photo_id: (row.vector, row.issue) for row in existing}
            job.state = "running"
            job.total, job.progress, job.issues = len(photos), 0, {}
        vectors: list[list[float]] = []
        issues: dict[str, str] = {}
        try:
            for index, photo in enumerate(photos, start=1):
                known = photo.id in cached
                if not known and index > 1 and self.publisher is not None:
                    await asyncio.sleep(0.2)
                try:
                    vector, issue = cached[photo.id] if known else await self.run(
                        self.reference_feature, photo.path, job.mode
                    )
                except (InvalidImage, FileNotFoundError) as exc:
                    vector, issue = None, str(exc)
                    known = True
                if vector is not None:
                    vectors.append(vector)
                if issue:
                    issues[photo.id] = issue
                with write() as db:
                    current = db.get(TemplateJob, job.id)
                    if not current or current.state != "running":
                        return True
                    if not known:
                        db.merge(PhotoFeature(photo_id=photo.id, pipeline=pipeline, vector=vector, issue=issue))
                    current.progress, current.issues = index, dict(issues)
            published = False
            with write() as db:
                current = db.get(TemplateJob, job.id)
                if current and current.state == "running":
                    finish_job(db, current, vectors)
                    published = current.state == "published"
            if published:
                self.invalidate_gallery()
        except Exception:
            logger.exception("Template job failed")
            with write() as db:
                current = db.get(TemplateJob, job.id)
                if current and current.state == "running":
                    current.state, current.error = "failed", "模型处理失败，请检查服务后重试"
                    current.finished_at = timestamp()
                    log(db, "system", "template.failed", current.subject_id)
        return True

    def reference_feature(self, relative: str, mode: DetectionMode) -> tuple[list[float] | None, str | None]:
        image = decode((DATA / relative).read_bytes())
        if mode == "object":
            return self.object_model.enrollment(image).vector.tolist(), None
        faces = self.model.process(image, enrollment=True)
        if faces and faces[0].vector is not None:
            return faces[0].vector.tolist(), None
        return None, REASONS[faces[0].reason if faces else "no_face"]

    async def maintenance(self) -> None:
        while True:
            try:
                if self.publisher is not None:
                    self.checkpoint(self.camera_state)
                with write() as db:
                    files = cleanup(db)
                remove_files(files)
            except Exception:
                logger.exception("Scheduled maintenance failed")
            await asyncio.sleep(60)
