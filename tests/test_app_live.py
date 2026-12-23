"""HTTP/SQLite regressions for app-native alert review persistence."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.application import create_container, create_fastapi_app
from app.models.entities import AuditLog, LiveAlert, ScreeningItem, ScreeningTask, User, UserSession
from app.services.live_service import LiveServiceError


class AlertReviewHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-live-alert-")
        self.env = patch.dict(os.environ, {
            "APP_PUBLIC_MODE": "0", "APP_WORKSPACE_DIR": str(Path(self.tmp.name) / "workspace"),
            "APP_SECRET_KEY": "live-test-key-not-production", "DEFAULT_ADMIN_USERNAME": "admin",
            "DEFAULT_ADMIN_PASSWORD": "admin123456",
        }, clear=False)
        self.env.start()
        self.container = create_container(data_dir_override=self.tmp.name)
        self.client = TestClient(create_fastapi_app(self.container))
        self.assertEqual(self.client.post("/api/login", json={
            "username": "admin", "password": "admin123456"}).status_code, 200)
        with self.container.db.session() as db:
            task = ScreeningTask(id="task-live-1", task_type="static_image", operator_id=1,
                                 operator_name="admin", source_label="camera-A", model_tier="YOLO11l",
                                 model_version="test-model", status="completed", total_items=1,
                                 processed_items=1, hit_count=1, started_at=100.0, ended_at=101.0)
            db.add(task)
            db.flush()
            item = ScreeningItem(id="item-live-1", task_id=task.id, ordinal=1, item_label="样本甲",
                                 status="hit", detections_json=json.dumps([{
                                     "label": "周sir", "confidence": 0.91, "mode": "face", "bbox": [1, 2, 20, 30]
                                 }]), capture_path="captures/live-alert.jpg", created_at=100.5)
            db.add(item)
            db.flush()
            db.add(LiveAlert(id="alert-live-1", item_id=item.id,
                             mode="face", state="pending", revision=1, created_at=100.5))
        self.capture = self.container.settings.data_dir / "captures" / "live-alert.jpg"
        self.capture.parent.mkdir(parents=True, exist_ok=True)
        self.capture.write_bytes(b"\xff\xd8synthetic-jpeg\xff\xd9")

    def tearDown(self):
        self.client.close()
        self.container.shutdown()
        self.env.stop()
        self.tmp.cleanup()

    def test_counts_list_filters_before_pagination_and_image_is_authenticated(self):
        counts = self.client.get("/api/alerts/counts")
        self.assertEqual(counts.status_code, 200, counts.text)
        self.assertEqual(counts.json(), {"pending": 1, "confirmed": 0, "dismissed": 0})
        rows = self.client.get("/api/alerts", params={"state": "pending", "mode": "face",
                                                        "start": 100, "end": 101,
                                                        "offset": 0, "limit": 10})
        self.assertEqual(rows.status_code, 200, rows.text)
        self.assertEqual(len(rows.json()), 1)
        self.assertEqual(rows.json()[0]["revision"], 1)
        self.assertFalse(rows.json()[0]["identity_match"])
        self.assertEqual(self.client.get("/api/alerts/alert-live-1/image").content,
                         b"\xff\xd8synthetic-jpeg\xff\xd9")
        png_path = self.container.settings.data_dir / "captures" / "live-alert.png"
        png_path.write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")
        with self.container.db.session() as db:
            db.add(ScreeningItem(id="item-live-png", task_id="task-live-1", ordinal=2,
                                 item_label="PNG", status="hit", detections_json="[]",
                                 capture_path="captures/live-alert.png", created_at=100.6))
            db.flush()
            db.add(LiveAlert(id="alert-live-png", item_id="item-live-png", mode="unknown",
                             state="pending", revision=1, created_at=100.6))
        png = self.client.get("/api/alerts/alert-live-png/image")
        self.assertEqual(png.status_code, 200)
        self.assertEqual(png.headers["content-type"], "image/png")
        self.client.post("/api/logout")
        self.assertEqual(self.client.get("/api/alerts/counts").status_code, 401)
        self.assertEqual(self.client.get("/api/alerts/alert-live-1/image").status_code, 401)

    def test_review_is_one_shot_revision_checked_audited_and_persistent(self):
        reviewed = self.client.put("/api/alerts/alert-live-1/review",
                                   json={"state": "dismissed", "note": "误报", "revision": 1})
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["state"], "dismissed")
        self.assertEqual(reviewed.json()["revision"], 2)
        stale = self.client.put("/api/alerts/alert-live-1/review",
                                json={"state": "confirmed", "note": "", "revision": 1})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get("/api/alerts/counts").json(),
                         {"pending": 0, "confirmed": 0, "dismissed": 1})
        with self.container.db.read_session() as db:
            alert = db.get(LiveAlert, "alert-live-1")
            self.assertEqual((alert.state, alert.revision, alert.review_note), ("dismissed", 2, "误报"))
            self.assertEqual(db.scalar(select(func.count()).select_from(AuditLog)
                                       .where(AuditLog.action == "live.alert.review")), 1)
        with self.container.db.session() as db:
            officer = User(username="officer", password_hash=self.container.security.hash_password("officer-pass"),
                           role="officer", enabled=True)
            db.add(officer)
        officer = TestClient(create_fastapi_app(self.container))
        try:
            self.assertEqual(officer.post("/api/login", json={"username": "officer",
                                                               "password": "officer-pass"}).status_code, 200)
            self.assertEqual(officer.get("/api/alerts/counts").status_code, 200)
            self.assertEqual(officer.put("/api/alerts/alert-live-1/review",
                                         json={"state": "confirmed", "note": ""}).status_code, 403)
        finally:
            officer.close()

        restarted = create_container(data_dir_override=self.tmp.name)
        restarted_client = TestClient(create_fastapi_app(restarted))
        try:
            self.assertEqual(restarted_client.post("/api/login", json={
                "username": "admin", "password": "admin123456"}).status_code, 200)
            self.assertEqual(restarted_client.get("/api/alerts/counts").json(),
                             {"pending": 0, "confirmed": 0, "dismissed": 1})
        finally:
            restarted_client.close()
            restarted.shutdown()

    def test_concurrent_revision_compare_and_set_allows_only_one_reviewer(self):
        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        self.assertIsNotNone(actor)
        from concurrent.futures import ThreadPoolExecutor

        def review(state):
            try:
                self.container.live.review(actor, "alert-live-1", state=state, note="", revision=1)
                return "ok"
            except LiveServiceError as exc:
                return exc.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(review, ("confirmed", "dismissed")))
        self.assertCountEqual(outcomes, ["ok", 409])
        with self.container.db.read_session() as db:
            row = db.get(LiveAlert, "alert-live-1")
            self.assertEqual(row.revision, 2)

    def test_write_rechecks_revoked_session_inside_transaction(self):
        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        self.assertIsNotNone(actor)
        with self.container.db.session() as db:
            session = db.get(UserSession, actor.session_token)
            session.revoked = True
        with self.assertRaises(LiveServiceError) as caught:
            self.container.live.review(actor, "alert-live-1", state="confirmed", note="", revision=1)
        self.assertEqual(caught.exception.status_code, 401)
        with self.container.db.read_session() as db:
            row = db.get(LiveAlert, "alert-live-1")
            self.assertEqual((row.state, row.revision), ("pending", 1))

    def test_invalid_state_and_note_do_not_mutate_alert_or_audit(self):
        for payload in ({"state": "pending", "note": ""},
                        {"state": "confirmed", "note": "x" * 501},
                        {"state": "dismissed", "note": "", "revision": True}):
            response = self.client.put("/api/alerts/alert-live-1/review", json=payload)
            self.assertEqual(response.status_code, 422, response.text)
        with self.container.db.read_session() as db:
            alert = db.get(LiveAlert, "alert-live-1")
            self.assertEqual((alert.state, alert.revision), ("pending", 1))
            self.assertEqual(db.scalar(select(func.count()).select_from(AuditLog)
                                       .where(AuditLog.action == "live.alert.review")), 0)

    def test_new_real_hit_gets_one_pending_overlay_but_miss_does_not(self):
        with self.container.db.session() as db:
            db.add(ScreeningItem(id="item-live-2", task_id="task-live-1", ordinal=2,
                                 item_label="新命中", status="hit",
                                 detections_json=json.dumps([{"label": "周sir", "confidence": 0.8,
                                                              "mode": "face"}]),
                                 capture_path="captures/live-alert.jpg", created_at=102.0))
            db.add(ScreeningItem(id="item-live-3", task_id="task-live-1", ordinal=3,
                                 item_label="未命中", status="miss", detections_json="[]", created_at=103.0))
        alert_id = self.container.live.sync_screening_item("item-live-2")
        self.assertIsNotNone(alert_id)
        self.assertEqual(self.container.live.sync_screening_item("item-live-2"), alert_id)
        self.assertIsNone(self.container.live.sync_screening_item("item-live-3"))
        with self.container.db.read_session() as db:
            rows = db.scalars(select(LiveAlert).where(LiveAlert.item_id == "item-live-2")).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0].state, rows[0].revision), ("pending", 1))

if __name__ == "__main__":
    unittest.main()
