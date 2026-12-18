from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app.controllers.flow_controller import router
from app.models.database import DatabaseManager
from app.models.entities import Base, FlowSession, ScreeningItem, ScreeningTask, User, UserSession
from app.services.flow_service import FlowService
from app.services.security_service import AuthUser, SecurityService


@dataclass
class TempSettings:
    data_dir: Path
    db_path: Path
    secret_key: str = "synthetic-owned-status-only"

    def ensure_dirs(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)


class FlowOwnedStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        settings = TempSettings(root / "data", root / "data/status.sqlite3")
        self.db = DatabaseManager(settings)
        Base.metadata.create_all(self.db.engine)
        self.actors = {}
        with self.db.session() as session:
            for name, role in (("actor-a", "officer"), ("actor-b", "officer"), ("admin", "admin")):
                user = User(username=name, role=role, enabled=True, password_hash="unused-fixture")
                session.add(user)
                session.flush()
                token = f"synthetic-session-{name}"
                session.add(UserSession(token=token, user_id=user.id, expires_at=10**12, revoked=False))
                self.actors[name] = AuthUser(user.id, name, role, True, token)
        self.models = {"modes": {"flow": {"ready": False, "reason": "synthetic/unknown"}}}
        self.vision = SimpleNamespace(model_status_summary=Mock(return_value=self.models))
        self.presence = Mock()
        self.flow = FlowService(settings, self.db, self.vision, self.presence)
        app = FastAPI()
        app.state.container = SimpleNamespace(
            flow=self.flow, vision=self.vision, security=SecurityService(settings, self.db),
        )
        app.include_router(router)
        self.client = TestClient(app)
        self.number = 0

    def tearDown(self) -> None:
        self.client.close()
        self.db.dispose()
        self.tempdir.cleanup()

    def add_session(self, owner="actor-a", *, status="running", error="", alerts=0, source="fixture-camera"):
        self.number += 1
        session_id = f"{self.number:032x}"
        actor = self.actors[owner]
        with self.db.session() as session:
            task = ScreeningTask(
                task_type="camera_flow_alert", operator_id=actor.id, operator_name=actor.username,
                source_label=source, model_tier="YOLO11n", model_version="synthetic",
                status={"running": "running", "stopped": "completed", "failed": "failed"}[status],
                processed_items=7, total_items=7, hit_count=alerts, error_message=error,
                started_at=float(self.number), ended_at=None if status == "running" else 100.0 + self.number,
            )
            session.add(task)
            session.flush()
            row = FlowSession(
                id=session_id, task_id=task.id, operator_id=actor.id, operator_name=actor.username,
                camera_source=source, model_tier="YOLO11n", model_version="synthetic",
                status=status, current_present=2, count_10m=3, count_30m=4,
                count_60m=5, total_entries=6, alert_count=alerts,
                started_at=task.started_at, ended_at=task.ended_at,
            )
            session.add(row)
            for index in range(alerts):
                session.add(ScreeningItem(
                    id=f"{self.number:08x}{index:024x}", task_id=task.id, ordinal=index + 1,
                    item_label=f"人流告警 · {source} #{index + 1}", status="hit",
                    capture_path=f"captures/{index}.jpg", annotated_path=f"captures/{index}-ann.jpg",
                    created_at=float(index + 1),
                ))
        return session_id, task.id

    def get(self, session_id=None, *, actor="actor-a", explicit=True):
        params = {"session_id": session_id} if explicit else None
        return self.client.get("/api/flow/status", params=params,
                               headers={"Authorization": f"Bearer {self.actors[actor].session_token}"})

    def database_state(self):
        with self.db.read_session() as session:
            return {
                cls.__tablename__: [tuple(getattr(row, column.name) for column in cls.__table__.columns)
                                    for row in session.scalars(select(cls).order_by(cls.id)).all()]
                for cls in (FlowSession, ScreeningTask, ScreeningItem)
            }

    def test_own_running_session_is_exact_when_another_user_is_latest(self):
        own, task_id = self.add_session(alerts=2)
        latest, _ = self.add_session("actor-b")

        response = self.get(own)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), {"models", "latest_session"})
        self.assertEqual(response.json()["models"], self.models)
        snapshot = response.json()["latest_session"]
        self.assertEqual(snapshot["id"], own)
        self.assertNotEqual(snapshot["id"], latest)
        self.assertEqual(snapshot["task_id"], task_id)
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual(snapshot["error_message"], "")
        self.assertEqual([snapshot[key] for key in ("current_present", "count_10m", "count_30m", "count_60m", "total_entries", "alert_count")],
                         [2, 3, 4, 5, 6, 2])
        self.assertEqual(len(snapshot["alerts"]), 2)
        self.assertTrue(all(item["task_id"] == task_id for item in snapshot["alerts"]))

    def test_owned_stopped_snapshot_matches_stop_response_after_other_user_starts(self):
        own, _ = self.add_session(alerts=1)
        terminal = self.flow.stop_flow(own)
        self.presence.reset_mock()
        self.add_session("actor-b")

        response = self.get(own)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest_session"], terminal)
        self.assertEqual(terminal["status"], "stopped")
        self.assertEqual(terminal["error_message"], "")
        self.assertEqual(self.presence.mock_calls, [])

    def test_owned_failed_snapshot_uses_safe_error_and_source_without_secrets(self):
        own, task_id = self.add_session(
            status="failed", alerts=1,
            source="rtsp://private-user:private-password@fixture.invalid:554/private-camera?token=private-token",
            error="/private/model/path failed token=private-token",
        )
        self.add_session("actor-b", status="stopped")

        response = self.get(own)

        self.assertEqual(response.status_code, 200)
        snapshot = response.json()["latest_session"]
        self.assertEqual(snapshot["id"], own)
        self.assertEqual(snapshot["task_id"], task_id)
        self.assertEqual(snapshot["status"], "failed")
        self.assertEqual(snapshot["error_message"], "人流统计异常中断")
        self.assertEqual(snapshot["camera_source"], "rtsp://fixture.invalid:554")
        self.assertEqual(snapshot["alert_count"], 1)
        for secret in ("private-user", "private-password", "private-camera", "private-token", "/private/model"):
            self.assertNotIn(secret, response.text)

    def test_known_failure_reason_is_preserved(self):
        own, _ = self.add_session(status="failed", error="摄像头连接中断")
        self.add_session("actor-b")
        response = self.get(own)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest_session"]["error_message"], "摄像头连接中断")

    def test_foreign_and_missing_ids_have_same_generic_response_without_model_read(self):
        own, _ = self.add_session()
        foreign, _ = self.add_session("actor-b", alerts=2)
        with patch.object(self.flow, "latest_session", side_effect=AssertionError("global fallback forbidden")):
            foreign_response = self.get(foreign)
            missing_response = self.get("f" * 32)
        self.assertEqual(foreign_response.status_code, 404)
        self.assertEqual(missing_response.status_code, 404)
        self.assertEqual(foreign_response.json(), missing_response.json())
        self.assertEqual(set(foreign_response.json()), {"detail"})
        self.assertNotIn(own, foreign_response.text)
        self.assertNotIn(foreign, foreign_response.text)
        self.vision.model_status_summary.assert_not_called()

    def test_admin_cannot_use_owned_query_for_someone_elses_session(self):
        officer_session, _ = self.add_session()
        admin_session, _ = self.add_session("admin")
        self.assertEqual(self.get(officer_session, actor="admin").status_code, 404)
        response = self.get(admin_session, actor="admin")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest_session"]["id"], admin_session)

    def test_explicit_empty_or_malformed_id_is_rejected_without_global_fallback(self):
        self.add_session("actor-b")
        with patch.object(self.flow, "latest_session", side_effect=AssertionError("global fallback forbidden")):
            for value in ("", " ", "g" * 32, "1" * 31, "1" * 33, "A" * 32,
                          "../../../private", "00000000-0000-0000-0000-000000000001", "1\n"):
                with self.subTest(value=value):
                    response = self.get(value)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {"detail": "人流统计会话编号无效"})
        self.vision.model_status_summary.assert_not_called()

    def test_duplicate_id_parameters_do_not_select_a_different_context(self):
        own, _ = self.add_session()
        other, _ = self.add_session("actor-b")
        response = self.client.get(
            "/api/flow/status", params=[("session_id", own), ("session_id", other)],
            headers={"Authorization": f"Bearer {self.actors['actor-a'].session_token}"},
        )
        self.assertEqual(response.status_code, 400)
        self.vision.model_status_summary.assert_not_called()

    def test_omitted_id_keeps_global_latest_shape_and_sharing(self):
        self.add_session(status="stopped")
        latest, _ = self.add_session("actor-b", status="failed", error="摄像头读取失败")
        expected = self.flow.latest_session()
        for name in self.actors:
            with self.subTest(actor=name):
                response = self.get(actor=name, explicit=False)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"models": self.models, "latest_session": expected})
                self.assertEqual(response.json()["latest_session"]["id"], latest)

    def test_omitted_id_with_no_sessions_still_returns_null(self):
        response = self.get(explicit=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"models": self.models, "latest_session": None})
        self.assertEqual(self.get("f" * 32).status_code, 404)

    def test_unauthenticated_revoked_expired_or_disabled_user_is_rejected_first(self):
        own, _ = self.add_session()
        self.assertEqual(self.client.get("/api/flow/status", params={"session_id": own}).status_code, 401)
        for state in ("revoked", "expired", "disabled"):
            with self.subTest(state=state):
                with self.db.session() as session:
                    token = session.get(UserSession, self.actors["actor-a"].session_token)
                    token.revoked = state == "revoked"
                    token.expires_at = 0 if state == "expired" else 10**12
                    session.get(User, self.actors["actor-a"].id).enabled = state != "disabled"
                with patch.object(self.flow, "latest_session", side_effect=AssertionError("read before auth")):
                    self.assertEqual(self.get(own).status_code, 401)
        self.vision.model_status_summary.assert_not_called()

    def test_exact_read_is_bounded_scoped_and_has_no_write_command_or_broadcast(self):
        own, task_id = self.add_session(status="failed", alerts=25, error="服务退出，人流统计中断")
        self.add_session("actor-b", alerts=3)
        before = self.database_state()
        statements = []

        def capture_sql(connection, cursor, statement, parameters, context, executemany):
            statements.append((statement, parameters))

        event.listen(self.db.engine, "before_cursor_execute", capture_sql)
        try:
            response = self.get(own)
        finally:
            event.remove(self.db.engine, "before_cursor_execute", capture_sql)

        self.assertEqual(response.status_code, 200)
        snapshot = response.json()["latest_session"]
        self.assertEqual(snapshot["id"], own)
        self.assertEqual(snapshot["alert_count"], 25)
        self.assertEqual(len(snapshot["alerts"]), 20)
        self.assertEqual([entry["created_at"] for entry in snapshot["alerts"]], list(range(25, 5, -1)))
        self.assertTrue(all(entry["task_id"] == task_id for entry in snapshot["alerts"]))
        flow_reads = [(sql, params) for sql, params in statements if "FROM flow_sessions" in sql]
        self.assertEqual(len(flow_reads), 1)
        sql, params = flow_reads[0]
        self.assertIn("flow_sessions.id =", sql)
        self.assertIn("flow_sessions.operator_id =", sql)
        self.assertIn(own, params)
        self.assertIn(self.actors["actor-a"].id, params)
        self.assertTrue(all(sql.lstrip().upper().startswith(("SELECT", "BEGIN")) for sql, _ in statements))
        self.assertLessEqual(sum(sql.lstrip().upper().startswith("SELECT") for sql, _ in statements), 5)
        self.assertEqual(self.database_state(), before)
        self.assertEqual(self.presence.mock_calls, [])
        self.assertEqual(self.flow._jobs, {})

    def test_task_and_alert_reads_share_the_selected_session_snapshot(self):
        own, task_id = self.add_session()
        updated = False

        def complete_after_selection(connection, cursor, statement, parameters, context, executemany):
            nonlocal updated
            if updated or "FROM flow_sessions" not in statement:
                return
            updated = True
            # A separate synthetic writer commits after selection, before task/alert reads.
            with self.db.session() as session:
                row = session.get(FlowSession, own)
                row.status = "failed"
                row.ended_at = 500.0
                task = session.get(ScreeningTask, task_id)
                task.status = "failed"
                task.error_message = "摄像头读取失败"
                task.ended_at = 500.0

        event.listen(self.db.engine, "after_cursor_execute", complete_after_selection)
        try:
            response = self.get(own)
        finally:
            event.remove(self.db.engine, "after_cursor_execute", complete_after_selection)

        self.assertTrue(updated)
        self.assertEqual(response.status_code, 200)
        snapshot = response.json()["latest_session"]
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual(snapshot["error_message"], "")
        self.assertIsNone(snapshot["ended_at"])
        current = self.get(own).json()["latest_session"]
        self.assertEqual(current["status"], "failed")
        self.assertEqual(current["error_message"], "摄像头读取失败")


if __name__ == "__main__":
    unittest.main()
