from __future__ import annotations

import copy
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from sqlalchemy import select

from app.models.database import DatabaseManager
from app.models.entities import Base, FlowEvent, FlowSession, ScreeningItem, ScreeningTask, User
from app.services.flow_service import FlowService
from app.services.screening_service import ScreeningService
from app.services.vision_service import ActiveModelInfo, DetectionBox, FaceDetection


@dataclass
class TempSettings:
    data_dir: Path
    db_path: Path

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)


class FakeTracker:
    def __init__(self) -> None:
        self.entries = 0

    def update(self, faces, observed_at=None):
        self.entries += len(faces)
        return {
            "current_present": len(faces),
            "count_10m": self.entries, "count_30m": self.entries, "count_60m": self.entries,
            "total_entries": self.entries,
            "new_entries": [(f"track-{self.entries}", face.to_dict()) for face in faces],
        }


class FakeVision:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.hit = False
        self.fail = ""
        self.hook = None
        self.calls = 0
        self.info = ActiveModelInfo("YOLO11n", "synthetic", "not-opened", True)

    def yunet_status(self):
        return {"ready": True, "label": "synthetic"}

    def resolve_active_model(self, mode):
        return self.info

    def detect_faces_yunet(self, frame):
        if self.fail == "faces":
            raise RuntimeError("private /secret/model token=hidden")
        return [FaceDetection((1, 1, 8, 8), 0.9, {})]

    def detect_suspect(self, frame, **kwargs):
        self.calls += 1
        if self.hook:
            self.hook()
        if self.fail == "detect":
            raise RuntimeError("private /secret/model token=hidden")
        hits = [DetectionBox("周sir", 0.95, (1, 1, 8, 8))] if self.hit else []
        return hits, self.info

    def annotate_frame(self, frame, **kwargs):
        if self.fail == "annotate":
            raise ValueError("private /secret/capture token=hidden")
        return frame

    def encode_frame_b64(self, frame):
        if self.fail == "encode":
            raise RuntimeError("private /secret/frame token=hidden")
        return "synthetic-frame"

    def save_capture_pair(self, frame, **kwargs):
        if self.fail == "capture":
            raise OSError("private /secret/capture token=hidden")
        paths = (f"captures/{self.calls}-raw.jpg", f"captures/{self.calls}-annotated.jpg")
        for name in paths:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"synthetic capture")
        return paths


class FakePresence:
    def __init__(self) -> None:
        self.events = []
        self.observer = None

    def broadcast(self, channel, message):
        if self.observer:
            self.observer(channel, message)
        self.events.append((channel, copy.deepcopy(message)))

    def broadcast_flow_frame(self, payload):
        self.broadcast("flow", {"type": "flow_frame", "data": payload})

    def broadcast_metrics(self):
        pass


class FakeCapture:
    def __init__(self, reads=()) -> None:
        self.reads = iter(reads)
        self.releases = 0
        self.released = threading.Event()

    def isOpened(self):
        return True

    def read(self):
        value = next(self.reads, (False, None))
        if isinstance(value, Exception):
            raise value
        return value

    def release(self):
        self.releases += 1
        self.released.set()


class FlowTerminationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.settings = TempSettings(root / "data", root / "data" / "test.sqlite3")
        self.db = DatabaseManager(self.settings)
        Base.metadata.create_all(self.db.engine)
        with self.db.session() as session:
            user = User(username="flow-fixture", password_hash="unused", role="admin", enabled=True)
            session.add(user)
            session.flush()
            self.actor = SimpleNamespace(id=user.id, username=user.username)
        self.vision = FakeVision(self.settings.data_dir)
        self.presence = FakePresence()
        self.flow = FlowService(self.settings, self.db, self.vision, self.presence)
        self.history = ScreeningService(self.settings, self.db, self.vision, self.presence, None)
        self.tracker_patch = patch("app.services.flow_service.MediaPipeFaceFlowTracker", FakeTracker)
        self.tracker_patch.start()
        self.frame = np.zeros((12, 16, 3), dtype=np.uint8)
        self.threads = []

    def tearDown(self) -> None:
        self.flow.stop_all()
        for thread in self.threads:
            thread.join(timeout=3)
        self.tracker_patch.stop()
        self.db.dispose()
        self.tempdir.cleanup()

    def start(self, **kwargs):
        return self.flow.start_flow(self.actor, camera_source="fixture-camera", open_stream=False, **kwargs)

    def frame_once(self, sid):
        return self.flow.process_flow_frame(sid, self.frame, observed_at=100.0)

    def task(self, task_id):
        with self.db.read_session() as session:
            task = session.get(ScreeningTask, task_id)
            return {name: getattr(task, name) for name in (
                "status", "error_message", "processed_items", "total_items", "hit_count", "ended_at",
            )}

    def status_events(self):
        return [message["data"]["latest_session"] for channel, message in self.presence.events
                if channel == "flow" and message["type"] == "flow_status"]

    def test_manual_stop_commits_completed_task_and_same_terminal_snapshot(self) -> None:
        started = self.start()
        self.frame_once(started["id"])

        def observe(channel, message):
            if message["type"] == "flow_status":
                self.assertEqual(self.task(started["task_id"])["status"], "completed")

        self.presence.observer = observe
        stopped = self.flow.stop_flow(started["id"])

        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["error_message"], "")
        self.assertEqual(stopped["total_entries"], 1)
        self.assertEqual(stopped["count_10m"], 1)
        self.assertEqual(self.task(started["task_id"])["status"], "completed")
        self.assertEqual(stopped, self.flow.latest_session())
        self.assertEqual(self.status_events(), [stopped])
        self.assertNotIn(started["id"], self.flow._jobs)
        self.assertEqual([task["id"] for task in self.history.query_history(hit_filter="miss")["tasks"]],
                         [started["task_id"]])

    def test_repeated_stop_and_late_frame_do_not_change_terminal_or_emit_frame(self) -> None:
        started = self.start()
        self.frame_once(started["id"])
        stopped = self.flow.stop_flow(started["id"])
        before = copy.deepcopy(self.presence.events)

        self.assertEqual(self.flow.stop_flow(started["id"]), stopped)
        with self.assertRaises(ValueError):
            self.frame_once(started["id"])

        self.assertEqual(self.flow.latest_session(), stopped)
        self.assertEqual(self.presence.events, before)
        self.assertEqual(self.task(started["task_id"])["processed_items"], 1)

    def test_processing_failures_preserve_last_committed_counts_and_safe_error(self) -> None:
        for stage in ("faces", "detect", "tracker", "annotate", "encode", "capture"):
            with self.subTest(stage=stage):
                self.vision.fail = ""
                self.vision.hit = True
                started = self.start()
                self.frame_once(started["id"])
                previous = self.flow.latest_session()
                self.vision.fail = stage
                tracker = self.flow._jobs[started["id"]].tracker
                with patch.object(tracker, "update", side_effect=RuntimeError("private secret")) if stage == "tracker" else patch.object(self.vision, "fail", stage):
                    with self.assertRaises(RuntimeError) as raised:
                        self.frame_once(started["id"])
                terminal = self.flow.latest_session()

                self.assertEqual(terminal["status"], "failed")
                self.assertTrue(terminal["error_message"])
                self.assertNotIn("secret", str(raised.exception))
                self.assertNotIn("hidden", json_text := str(terminal))
                self.assertNotIn("/secret", json_text)
                self.assertEqual(terminal["total_entries"], previous["total_entries"])
                self.assertEqual(terminal["alert_count"], 1)
                self.assertEqual(len(terminal["alerts"]), 1)
                self.assertEqual(self.task(started["task_id"])["status"], "failed")
                self.assertEqual(self.task(started["task_id"])["processed_items"], 1)
                self.assertEqual(self.task(started["task_id"])["hit_count"], 1)
                self.assertNotIn(started["id"], self.flow._jobs)
                self.assertEqual(self.flow.stop_flow(started["id"]), terminal)
                with self.db.read_session() as session:
                    items = session.scalars(select(ScreeningItem).where(ScreeningItem.task_id == started["task_id"])).all()
                    self.assertEqual(len(items), 1)
                    self.assertTrue((self.settings.data_dir / items[0].capture_path).is_file())
                    self.assertEqual(len(session.scalars(select(FlowEvent).where(FlowEvent.session_id == started["id"])).all()), 1)

    def test_read_exhaustion_and_read_exception_fail_and_release_capture(self) -> None:
        for result in ((False, None), (True, None), RuntimeError("rtsp://user:secret@host/private?token=hidden")):
            with self.subTest(result=result):
                capture = FakeCapture(((True, self.frame), result))
                with patch("app.services.flow_service.cv2.VideoCapture", return_value=capture):
                    started = self.flow.start_flow(self.actor, camera_source="fixture-camera")
                    with self.flow._lock:
                        job = self.flow._jobs.get(started["id"])
                    if job:
                        self.threads.append(job.thread)
                        job.thread.join(timeout=3)
                        self.assertFalse(job.thread.is_alive())
                terminal = self.flow.latest_session()
                self.assertTrue(capture.released.wait(timeout=3))
                self.assertEqual(terminal["status"], "failed")
                self.assertTrue(terminal["error_message"])
                self.assertNotIn("secret", str(terminal))
                self.assertEqual(self.task(started["task_id"])["processed_items"], 1)
                self.assertEqual(capture.releases, 1)
                self.assertNotIn(started["id"], self.flow._jobs)
                self.assertNotIn(started["task_id"], {t["id"] for t in self.history.query_history(hit_filter="miss")["tasks"]})

    def test_worker_model_failure_releases_capture_and_keeps_failed_terminal(self) -> None:
        self.vision.fail = "detect"
        capture = FakeCapture(((True, self.frame),))
        with patch("app.services.flow_service.cv2.VideoCapture", return_value=capture):
            started = self.flow.start_flow(self.actor, camera_source="fixture-camera")
            job = self.flow._jobs.get(started["id"])
            if job:
                self.threads.append(job.thread)
                job.thread.join(timeout=3)
        terminal = self.flow.latest_session()
        self.assertTrue(capture.released.wait(timeout=3))
        self.assertEqual(terminal["status"], "failed")
        self.assertEqual(self.task(started["task_id"])["status"], "failed")
        self.assertEqual(capture.releases, 1)
        self.assertEqual(self.flow.stop_flow(started["id"]), terminal)

    def test_service_shutdown_is_failed_not_a_clean_miss(self) -> None:
        started = self.start()
        self.frame_once(started["id"])
        self.flow.stop_all()

        self.assertEqual(self.flow.latest_session()["status"], "failed")
        self.assertEqual(self.task(started["task_id"])["status"], "failed")
        self.assertTrue(self.task(started["task_id"])["error_message"])
        self.assertEqual(self.history.query_history(hit_filter="miss")["tasks"], [])
        self.assertEqual(self.flow._jobs, {})

    def test_empty_normal_stop_is_not_a_miss(self) -> None:
        started = self.start()
        stopped = self.flow.stop_flow(started["id"])
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(self.history.query_history(hit_filter="miss")["tasks"], [])

    def test_failed_flow_stays_in_all_history_and_hit_records_stay_visible(self) -> None:
        started = self.start()
        self.vision.hit = True
        self.frame_once(started["id"])
        self.vision.fail = "detect"
        with self.assertRaises(RuntimeError):
            self.frame_once(started["id"])
        self.assertEqual([t["id"] for t in self.history.query_history()["tasks"]], [started["task_id"]])
        hits = self.history.query_history(hit_filter="hit")
        self.assertEqual([t["id"] for t in hits["tasks"]], [started["task_id"]])
        self.assertEqual(len(hits["items"]), 1)
        self.assertEqual(self.history.query_history(hit_filter="miss")["tasks"], [])

    def test_history_requires_completed_task_and_matching_clean_session_before_limit(self) -> None:
        valid = self.start()
        self.frame_once(valid["id"])
        self.flow.stop_flow(valid["id"])
        invalid = self.start()
        self.frame_once(invalid["id"])
        self.flow.stop_flow(invalid["id"])
        with self.db.session() as session:
            session.get(ScreeningTask, valid["task_id"]).started_at = 100.0
            task = session.get(ScreeningTask, invalid["task_id"])
            task.started_at = 200.0
            task.status = "completed"
            session.get(FlowSession, invalid["id"]).status = "failed"
        result = self.history.query_history(task_type="camera_flow_alert", hit_filter="miss", start_ts=99.0, end_ts=201.0, limit=1)
        self.assertEqual([t["id"] for t in result["tasks"]], [valid["task_id"]])
        self.assertEqual(self.history.query_history(task_type="camera_flow_alert", hit_filter="miss", start_ts=101.0)["tasks"], [])
        self.assertEqual(self.history.query_history(task_type="static_image", hit_filter="miss")["tasks"], [])

    def test_legacy_stopped_and_inconsistent_flow_history_remain_unknown(self) -> None:
        for corruption in ("legacy", "no_session", "no_end", "alerts", "counter", "error", "item"):
            with self.subTest(corruption=corruption):
                started = self.start()
                self.frame_once(started["id"])
                self.flow.stop_flow(started["id"])
                with self.db.session() as session:
                    task = session.get(ScreeningTask, started["task_id"])
                    flow = session.get(FlowSession, started["id"])
                    task.status = "completed"
                    if corruption == "legacy": task.status = "stopped"
                    elif corruption == "no_session": session.delete(flow)
                    elif corruption == "no_end": flow.ended_at = None
                    elif corruption == "alerts": flow.alert_count = 1
                    elif corruption == "counter": task.total_items += 1
                    elif corruption == "error": task.error_message = "interrupted"
                    elif corruption == "item": session.add(ScreeningItem(task_id=task.id, status="failed", error_reason="failed frame"))
                self.assertNotIn(started["task_id"], {t["id"] for t in self.history.query_history(hit_filter="miss")["tasks"]})

    def test_stop_during_frame_prevents_late_commit_and_extra_frame_broadcast(self) -> None:
        started = self.start()
        self.frame_once(started["id"])
        self.vision.hook = lambda: self.flow.stop_flow(started["id"])
        frames_before = len([event for _, event in self.presence.events if event["type"] == "flow_frame"])
        with self.assertRaises((ValueError, RuntimeError)):
            self.frame_once(started["id"])
        self.assertEqual(self.task(started["task_id"])["processed_items"], 1)
        self.assertEqual(self.task(started["task_id"])["status"], "completed")
        self.assertEqual(len([event for _, event in self.presence.events if event["type"] == "flow_frame"]), frames_before)

    def test_concurrent_stop_discards_inflight_frame_and_serializes_terminal_event(self) -> None:
        started = self.start()
        self.frame_once(started["id"])
        job = self.flow._jobs[started["id"]]
        entered = threading.Event()
        resume = threading.Event()
        errors = []
        stopped = []

        def pause_detection():
            entered.set()
            if not resume.wait(timeout=3):
                raise RuntimeError("fixture timeout")

        def frame_worker():
            try:
                self.frame_once(started["id"])
            except Exception as exc:
                errors.append(exc)

        self.vision.hook = pause_detection
        frame_thread = threading.Thread(target=frame_worker)
        stop_thread = threading.Thread(target=lambda: stopped.append(self.flow.stop_flow(started["id"])))
        self.threads.extend((frame_thread, stop_thread))
        frame_thread.start()
        try:
            self.assertTrue(entered.wait(timeout=3))
            stop_thread.start()
            self.assertTrue(job.stop_event.wait(timeout=3))
        finally:
            resume.set()
        frame_thread.join(timeout=3)
        stop_thread.join(timeout=3)
        self.assertFalse(frame_thread.is_alive())
        self.assertFalse(stop_thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(self.task(started["task_id"])["processed_items"], 1)
        self.assertEqual(self.task(started["task_id"])["status"], "completed")
        self.assertEqual(self.status_events(), stopped)
        self.assertEqual(self.flow.latest_session(), stopped[0])

    def test_stop_while_camera_read_is_inflight_discards_late_frame_and_releases(self) -> None:
        entered = threading.Event()
        resume = threading.Event()
        fixture_frame = self.frame

        class PausedCapture(FakeCapture):
            def read(self):
                entered.set()
                if not resume.wait(timeout=3):
                    raise RuntimeError("fixture timeout")
                return True, fixture_frame

        capture = PausedCapture()
        with patch("app.services.flow_service.cv2.VideoCapture", return_value=capture):
            started = self.flow.start_flow(self.actor, camera_source="fixture-camera")
            job = self.flow._jobs[started["id"]]
            self.threads.append(job.thread)
            self.assertTrue(entered.wait(timeout=3))
            stops = []
            stop_thread = threading.Thread(target=lambda: stops.append(self.flow.stop_flow(started["id"])))
            self.threads.append(stop_thread)
            stop_thread.start()
            try:
                self.assertTrue(job.stop_event.wait(timeout=3))
            finally:
                resume.set()
            job.thread.join(timeout=3)
            stop_thread.join(timeout=3)

        self.assertFalse(job.thread.is_alive())
        self.assertFalse(stop_thread.is_alive())
        self.assertEqual(capture.releases, 1)
        self.assertEqual(self.task(started["task_id"])["processed_items"], 0)
        self.assertEqual(self.flow.latest_session(), stops[0])
        self.assertEqual(stops[0]["status"], "stopped")
        self.assertEqual(self.history.query_history(hit_filter="miss")["tasks"], [])

    def test_camera_source_credentials_and_queries_are_not_persisted_or_emitted(self) -> None:
        started = self.flow.start_flow(
            self.actor, camera_source="rtsp://user:secret@camera.invalid:554/private?token=hidden", open_stream=False,
        )
        self.frame_once(started["id"])
        stopped = self.flow.stop_flow(started["id"])
        self.assertEqual(started["camera_source"], "rtsp://camera.invalid:554")
        self.assertEqual(stopped["camera_source"], "rtsp://camera.invalid:554")
        with self.db.read_session() as session:
            self.assertEqual(session.get(FlowSession, started["id"]).camera_source, started["camera_source"])
            self.assertEqual(session.get(ScreeningTask, started["task_id"]).source_label, started["camera_source"])
        for forbidden in ("user", "secret", "private", "token=", "hidden"):
            self.assertNotIn(forbidden, str(self.presence.events))

    def test_start_failure_releases_camera_and_thread_failure_records_failed_outcome(self) -> None:
        capture = FakeCapture()
        with patch("app.services.flow_service.cv2.VideoCapture", return_value=capture):
            with patch.object(self.db, "session", side_effect=RuntimeError("private database failure")):
                with self.assertRaisesRegex(RuntimeError, "启动失败") as raised:
                    self.flow.start_flow(self.actor, camera_source="fixture-camera")
        self.assertEqual(capture.releases, 1)
        self.assertNotIn("private", str(raised.exception))
        self.assertEqual(self.flow._jobs, {})

        capture = FakeCapture()
        with patch("app.services.flow_service.cv2.VideoCapture", return_value=capture):
            with patch("app.services.flow_service.threading.Thread.start", side_effect=RuntimeError("private start failure")):
                with self.assertRaisesRegex(RuntimeError, "启动失败"):
                    self.flow.start_flow(self.actor, camera_source="fixture-camera")
        self.assertEqual(capture.releases, 1)
        self.assertEqual(self.flow.latest_session()["status"], "failed")
        self.assertEqual(self.flow._jobs, {})


if __name__ == "__main__":
    unittest.main()
