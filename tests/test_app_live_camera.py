"""Synthetic HTTP, EventSource, and Tornado camera-ingress contracts."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import queue
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
import tornado.httpclient
import tornado.httpserver
import tornado.netutil
import tornado.websocket

from app.application import create_container, create_fastapi_app, create_tornado_app
from app.models.entities import ScreeningTask, User


def jpeg_bytes(width: int = 64, height: int = 32) -> bytes:
    image = Image.new("RGB", (width, height), (28, 78, 140))
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


class LiveCameraHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-live-camera-")
        self.env = patch.dict(os.environ, {
            "APP_PUBLIC_MODE": "0",
            "APP_ORIGINS": "http://127.0.0.1",
            "APP_WORKSPACE_DIR": str(Path(self.tmp.name) / "workspace"),
            "APP_SECRET_KEY": "synthetic-live-camera-test-key",
            "DEFAULT_ADMIN_USERNAME": "admin",
            "DEFAULT_ADMIN_PASSWORD": "admin123456",
        }, clear=False)
        self.env.start()
        self.container = create_container(data_dir_override=self.tmp.name)
        self.client = TestClient(create_fastapi_app(self.container))
        response = self.client.post("/api/login", json={"username": "admin", "password": "admin123456"})
        self.assertEqual(response.status_code, 200, response.text)
        self.actor = self.container.security.get_user_by_token(
            self.client.cookies.get("smuggling_session"))

    def tearDown(self):
        self.client.close()
        self.container.shutdown()
        self.env.stop()
        self.tmp.cleanup()

    def test_compat_login_and_refresh_expose_exact_live_permissions(self):
        with self.container.db.session() as db:
            db.add(User(username="operator", role="officer", enabled=True,
                        password_hash=self.container.security.hash_password("operator-pass")))
        for username, password, role, expected in (
            ("admin", "admin123456", "admin",
             {"subjects.read", "subjects.write", "accounts.manage", "alerts.read",
              "alerts.review", "camera.read", "camera.publish"}),
            ("operator", "operator-pass", "officer",
             {"subjects.read", "alerts.read", "camera.read", "camera.publish"}),
        ):
            with self.subTest(role=role), TestClient(self.client.app) as client:
                login = client.post("/api/login", json={"username": username, "password": password})
                self.assertEqual(login.status_code, 200)
                self.assertIn("httponly", login.headers["set-cookie"].lower())
                actor = self.container.security.get_user_by_token(client.cookies["smuggling_session"])
                self.assertIsNotNone(actor)
                self.assertEqual(set(login.json()), {"id", "username", "role", "role_id", "permissions"})
                identity = login.json()
                self.assertEqual(identity, client.get("/api/me").json())
                self.assertEqual(identity["id"], str(actor.id))
                self.assertEqual(identity["username"], username)
                self.assertEqual((identity["role"], identity["role_id"]), (role, role))
                permissions = identity["permissions"]
                self.assertEqual(permissions, sorted(expected))
                # PR #5 bindEvents and the two page gates.
                self.assertTrue("camera.read" in permissions or "alerts.read" in permissions)
                for path in ("/api/camera", "/api/alerts/counts"):
                    self.assertEqual(client.get(path).status_code, 200)
                if role == "officer":
                    denied = client.put("/api/alerts/missing/review",
                                        json={"state": "confirmed", "revision": 1})
                    self.assertEqual(denied.status_code, 403)
                    self.assertEqual(client.post("/api/subjects", json={"label": "x"}).status_code, 403)

    def test_compat_unknown_role_denied_on_refresh_and_login(self):
        # SQLite currently limits stored roles. Simulate a future auth provider
        # while still creating a real, distinct session for the login attempt.
        security = self.container.security
        with patch.object(security, "get_user_by_token", return_value=replace(self.actor, role="future")):
            self.assertEqual(self.client.get("/api/me").status_code, 403)
        issued, _ = security.authenticate("admin", "admin123456")
        with TestClient(self.client.app) as client, patch.object(
            security, "authenticate", return_value=(replace(issued, role="future"), "")
        ):
            response = client.post("/api/login", json={"username": "admin", "password": "admin123456"})
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("smuggling_session", client.cookies)
        self.assertIsNone(security.get_user_by_token(issued.session_token))
        self.assertEqual(security.get_user_by_token(self.actor.session_token), self.actor)

    def test_native_login_keeps_native_identity_and_cookie(self):
        login = self.client.post("/api/auth/login", json={"username": "admin", "password": "admin123456"})
        self.assertEqual(login.status_code, 200)
        self.assertEqual(set(login.json()), {"id", "username", "role", "role_label", "token"})
        self.assertIs(type(login.json()["id"]), int)
        self.assertTrue(login.json()["token"] == self.client.cookies["smuggling_session"])
        native = self.client.get("/api/auth/me").json()
        self.assertEqual(native["id"], login.json()["id"])
        self.assertTrue(native["is_admin"])
        self.assertNotIn("permissions", native)

    def test_camera_empty_mode_and_owner_isolation_contract(self):
        empty = self.client.get("/api/camera")
        self.assertEqual(empty.status_code, 200, empty.text)
        camera = empty.json()
        self.assertEqual(camera["state"], "offline")
        self.assertEqual(camera["size"], [])
        self.assertEqual(camera["faces"], [])
        self.assertEqual(camera["detections"], [])
        self.assertIn(camera["mode"], {"face", "object"})
        self.assertIsInstance(camera["vision"], str)
        self.assertEqual(set(camera["models"]), {"face", "object"})
        self.assertTrue(all(isinstance(value, str) for value in camera["models"].values()))
        self.assertIsInstance(camera["fps"], (int, float))
        self.assertTrue(math.isfinite(camera["fps"]))
        self.assertEqual(self.client.get("/api/camera/frame").status_code, 404)

        # The initial active snapshot has a supported mode and finite metrics
        # even before the first frame; it must remain non-online until a frame.
        with patch.object(self.container.vision, "yunet_status", return_value={"ready": True}):
            task = self.container.screening.start_camera_screening(
                self.actor, camera_source="synthetic-awaiting-frame", open_stream=False,
                detection_mode="face")
        awaiting = self.client.get("/api/camera").json()
        self.assertEqual(awaiting["state"], "awaiting_frame")
        self.assertEqual(awaiting["mode"], "face")
        self.assertIsInstance(awaiting["fps"], (int, float))
        self.assertTrue(math.isfinite(awaiting["fps"]))
        self.container.screening.stop_camera_screening(task["id"])
        with self.container.db.session() as db:
            db.delete(db.get(ScreeningTask, task["id"]))

        self.assertEqual(self.client.put("/api/camera/mode", json={"mode": "bogus"}).status_code, 422)
        with patch.object(self.container.screening, "set_active_camera_mode",
                          side_effect=RuntimeError("模型未就绪")):
            unavailable = self.client.put("/api/camera/mode", json={"mode": "object"})
        self.assertEqual(unavailable.status_code, 503, unavailable.text)

        with self.container.db.session() as db:
            officer = User(username="camera-officer",
                           password_hash=self.container.security.hash_password("officer-pass"),
                           role="officer", enabled=True)
            db.add(officer)
            db.flush()
            officer_id = officer.id
            db.add(ScreeningTask(id="camera-admin", task_type="lan_camera", operator_id=self.actor.id,
                                 operator_name="admin", source_label="synthetic-A", model_tier="YuNet",
                                 model_version="YuNet", status="stopped", started_at=200.0, ended_at=201.0))
            db.add(ScreeningTask(id="camera-officer", task_type="lan_camera", operator_id=officer_id,
                                 operator_name="camera-officer", source_label="synthetic-B", model_tier="YuNet",
                                 model_version="YuNet", status="stopped", started_at=202.0, ended_at=203.0))

        encoded = base64.b64encode(jpeg_bytes()).decode("ascii")
        self.container.live.record_camera_frame(
            "camera-admin", frame_b64="data:image/jpeg;base64," + encoded, width=64, height=32,
            detections=[{"score": .8, "bbox": [1, 2, 20, 24]}], latency_ms=4.0,
            processed=1, mode="face")

        officer_client = TestClient(create_fastapi_app(self.container))
        try:
            login = officer_client.post("/api/login", json={
                "username": "camera-officer", "password": "officer-pass"})
            self.assertEqual(login.status_code, 200, login.text)
            own = officer_client.get("/api/camera").json()
            self.assertEqual(own["last_session"]["id"], "camera-officer")
            self.assertEqual(own["faces"], [])
            self.assertEqual(own["detections"], [])
            self.assertEqual(own["size"], [])
            self.assertIn(own["mode"], {"face", "object"})
            self.assertIsInstance(own["fps"], (int, float))
            self.assertTrue(math.isfinite(own["fps"]))
            self.assertEqual(officer_client.get("/api/camera/frame").status_code, 404)
            history = officer_client.get("/api/camera/history")
            self.assertEqual(history.status_code, 200, history.text)
            self.assertEqual([row["id"] for row in history.json()], ["camera-officer"])
        finally:
            officer_client.close()

        frame = self.client.get("/api/camera/frame")
        self.assertEqual(frame.status_code, 200, frame.text)
        self.assertEqual(frame.headers["x-frame-version"], "1")
        own = self.client.get("/api/camera").json()
        self.assertEqual(own["size"], [64, 32])
        self.assertEqual(own["faces"][0]["bbox"], [1, 2, 20, 24])

    def _start_preview(self, width):
        with patch.object(self.container.vision, "yunet_status", return_value={"ready": True}):
            task = self.container.screening.start_camera_screening(
                self.actor, camera_source="synthetic-preview", open_stream=False, detection_mode="face")
        frame = jpeg_bytes(width, 32)
        self.container.live.record_camera_frame(
            task["id"], frame_b64="data:image/jpeg;base64," + base64.b64encode(frame).decode("ascii"),
            width=width, height=32, detections=[], latency_ms=2.0, processed=1, mode="face")
        return task["id"], frame

    def test_preview_and_frame_choose_same_active_task_over_newer_history(self):
        active_id, expected = self._start_preview(32)
        newer_id, _ = self._start_preview(64)
        self.container.screening.stop_camera_screening(newer_id)
        snapshot = self.client.get("/api/camera").json()
        self.assertEqual(snapshot["state"], "online")
        self.assertEqual(snapshot["last_session"]["id"], active_id)
        self.assertEqual(snapshot["size"], [32, 32])
        preview = self.client.get("/api/camera/frame", params={"v": snapshot["frame_version"]})
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.content == expected, "preview came from another task")
        self.assertTrue(self.client.get("/api/camera/frame").content == expected)

    def test_new_camera_session_cannot_reuse_previous_frame_version(self):
        old_id, _ = self._start_preview(32)
        previous = self.client.get("/api/camera").json()["frame_version"]
        self.container.screening.stop_camera_screening(old_id)
        new_id, expected = self._start_preview(48)
        snapshot = self.client.get("/api/camera").json()
        self.assertEqual(snapshot["last_session"]["id"], new_id)
        self.assertEqual(snapshot["received"], 1)
        self.assertEqual(self.client.get("/api/camera/frame", params={"v": previous}).status_code, 404)
        self.assertNotEqual(snapshot["frame_version"], previous)
        frame = self.client.get("/api/camera/frame", params={"v": snapshot["frame_version"]})
        self.assertEqual(frame.status_code, 200)
        self.assertEqual(frame.content, expected)

    def test_offline_mode_selection_does_not_relabel_the_last_session(self):
        old_id, _ = self._start_preview(32)
        self.container.screening.stop_camera_screening(old_id)
        with patch.object(self.container.vision, "resolve_active_model", return_value=SimpleNamespace(ready=True)):
            response = self.client.put("/api/camera/mode", json={"mode": "object"})
        self.assertEqual(response.status_code, 200, response.text)
        snapshot = self.client.get("/api/camera").json()
        self.assertEqual(snapshot["state"], "offline")
        self.assertEqual(snapshot["mode"], "object")
        self.assertEqual(snapshot["last_session"]["mode"], "face")

    def test_camera_switch_waits_for_a_frame_from_the_selected_mode(self):
        task_id, _ = self._start_preview(32)
        old = self.client.get("/api/camera").json()
        with patch.object(self.container.vision, "resolve_active_model", return_value=SimpleNamespace(ready=True)):
            response = self.client.put("/api/camera/mode", json={"mode": "object"})
        self.assertEqual(response.status_code, 200)
        waiting = self.client.get("/api/camera").json()
        self.assertEqual((waiting["mode"], waiting["state"]), ("object", "awaiting_frame"))
        self.assertIsNone(waiting["frame_version"])
        self.assertEqual((waiting["size"], waiting["faces"], waiting["detections"]), ([], [], []))
        self.assertEqual(waiting["received"], old["received"])
        self.assertEqual(self.client.get("/api/camera/frame", params={"v": old["frame_version"]}).status_code, 404)
        self.assertEqual(self.client.get("/api/camera/frame").status_code, 404)
        self.container.live.record_camera_frame(
            task_id, frame_b64="data:image/jpeg;base64," + base64.b64encode(jpeg_bytes()).decode("ascii"),
            width=64, height=32, detections=[], latency_ms=3.0, processed=2, mode="object")
        ready = self.client.get("/api/camera").json()
        self.assertEqual((ready["mode"], ready["state"]), ("object", "online"))
        self.assertNotEqual(old["frame_version"], ready["frame_version"])
        self.assertEqual(self.client.get("/api/camera/frame", params={"v": ready["frame_version"]}).status_code, 200)

    def test_revoke_takes_priority_over_pending_full_and_reset_queues(self):
        live, hub = self.container.live, self.container.presence
        for capacity, pending in ((2, 1), (1, 1), (1, 2)):
            with self.subTest(capacity=capacity, pending=pending), ExitStack() as cleanup:
                token, channel = live.subscribe_live(self.actor, capacity=capacity)
                stream = live.iter_sse(self.actor, token, channel)
                cleanup.callback(stream.close)
                self.assertTrue(next(stream).startswith("data: "))
                for _ in range(pending):
                    hub.publish_live_event({"kind": "camera-frame"})
                self.assertEqual(hub.revoke_live_user(self.actor.id, "disconnect"), 1)
                hub.publish_live_event({"kind": "late"})
                self.assertEqual(next(stream).splitlines()[0], "event: revoked")
                with self.assertRaises(StopIteration):
                    next(stream)
                self.assertNotIn(token, hub._live_subscribers)

    def test_revoke_before_and_during_first_snapshot_never_sends_data(self):
        live, hub = self.container.live, self.container.presence
        read = live.live_snapshot

        def revoke_while_reading(actor):
            data = read(actor)
            hub.revoke_live_user(actor.id, "disconnect")
            return data

        for before in (True, False):
            with self.subTest(before=before), ExitStack() as cleanup:
                token, channel = live.subscribe_live(self.actor)
                stream = live.iter_sse(self.actor, token, channel)
                cleanup.callback(stream.close)
                if before:
                    hub.revoke_live_user(self.actor.id, "disconnect")
                with patch.object(live, "live_snapshot", side_effect=revoke_while_reading) as snapshot:
                    self.assertEqual(next(stream).splitlines()[0], "event: revoked")
                    self.assertEqual(snapshot.call_count, 0 if before else 1)
                with self.assertRaises(StopIteration):
                    next(stream)
                self.assertNotIn(token, hub._live_subscribers)

    def _idle_stream(self):
        live = self.container.live
        token, channel = live.subscribe_live(self.actor)
        clock = SimpleNamespace(now=100.0)

        def idle(timeout):
            self.assertEqual(timeout, 0.5)
            clock.now += timeout
            raise queue.Empty

        self.enterContext(patch.object(channel, "get", side_effect=idle))
        self.enterContext(patch("app.services.live_service.time.monotonic", lambda: clock.now))
        stream = live.iter_sse(self.actor, token, channel)
        self.addCleanup(stream.close)
        return token, stream, clock

    def test_idle_stream_refreshes_real_snapshots_beyond_frontend_timeout(self):
        _, stream, clock = self._idle_stream()
        live = self.container.live
        with patch.object(live, "live_snapshot", wraps=live.live_snapshot) as snapshots:
            first = json.loads(next(stream).removeprefix("data: "))
            self.assertIsNone(first["camera"]["last_session"])
            # Change persisted state without a queue notification.
            with self.container.db.session() as db:
                db.add(ScreeningTask(id="idle-history", task_type="lan_camera", operator_id=self.actor.id,
                                     operator_name="admin", source_label="synthetic", model_tier="YuNet",
                                     model_version="YuNet", status="stopped", started_at=200.0, ended_at=201.0))
            delivered = []
            for _ in range(32):
                message = next(stream)
                if message.startswith(":"):
                    continue
                self.assertTrue(message.startswith("data: "))
                data = json.loads(message.removeprefix("data: "))
                self.assertEqual(data["camera"]["last_session"]["id"], "idle-history")
                self.assertEqual(data["counts"], first["counts"])
                delivered.append(clock.now)
            self.assertEqual(delivered, [105.0, 110.0, 115.0])
            self.assertEqual(snapshots.call_count, 4)

    def test_idle_db_revocation_closes_before_next_snapshot(self):
        for ticks in (0, 9):
            with self.subTest(ticks=ticks):
                token, stream, _ = self._idle_stream()
                self.assertTrue(next(stream).startswith("data: "))
                for _ in range(ticks):
                    self.assertTrue(next(stream).startswith(":"))
                self.container.security.logout(self.actor.session_token)
                self.assertEqual(next(stream), "event: revoked\ndata: {}\n\n")
                with self.assertRaises(StopIteration):
                    next(stream)
                self.assertNotIn(token, self.container.presence._live_subscribers)
                if ticks == 0:
                    self.actor, _ = self.container.security.authenticate("admin", "admin123456")

    def test_eventsource_snapshot_revocation_overflow_and_disconnect_cleanup(self):
        token, channel = self.container.live.subscribe_live(self.actor)
        stream = self.container.live.iter_sse(self.actor, token, channel)
        first = next(stream)
        self.assertTrue(first.startswith("data: "))
        self.assertNotIn("event:", first)
        data = json.loads(first.removeprefix("data: ").strip())
        self.assertIn("camera", data)
        self.assertEqual(data["camera"]["size"], [])
        self.container.presence.revoke_live_user(self.actor.id, "session revoked")
        self.assertTrue(next(stream).startswith("event: revoked\n"))
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertNotIn(token, self.container.presence._live_subscribers)

        token, channel = self.container.live.subscribe_live(self.actor, capacity=1)
        stream = self.container.live.iter_sse(self.actor, token, channel)
        next(stream)
        self.container.presence.publish_live_event({"kind": "first"})
        self.container.presence.publish_live_event({"kind": "overflow"})
        reset = next(stream)
        self.assertTrue(reset.startswith("data: "))
        self.assertTrue(json.loads(reset.removeprefix("data: ").strip())["reset_required"])
        with self.assertRaises(StopIteration):
            next(stream)
        self.assertNotIn(token, self.container.presence._live_subscribers)

        token, channel = self.container.live.subscribe_live(self.actor)
        stream = self.container.live.iter_sse(self.actor, token, channel)
        next(stream)
        stream.close()
        self.assertNotIn(token, self.container.presence._live_subscribers)


class CameraIngestWebSocketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-live-ws-")
        self.env = patch.dict(os.environ, {
            "APP_PUBLIC_MODE": "0",
            "APP_ORIGINS": "http://127.0.0.1",
            "APP_WORKSPACE_DIR": str(Path(self.tmp.name) / "workspace"),
            "APP_SECRET_KEY": "synthetic-live-websocket-test-key",
            "DEFAULT_ADMIN_USERNAME": "admin",
            "DEFAULT_ADMIN_PASSWORD": "admin123456",
        }, clear=False)
        self.env.start()
        self.container = create_container(data_dir_override=self.tmp.name)
        self.client = TestClient(create_fastapi_app(self.container))
        response = self.client.post("/api/login", json={"username": "admin", "password": "admin123456"})
        self.assertEqual(response.status_code, 200, response.text)
        self.actor = self.container.security.get_user_by_token(
            self.client.cookies.get("smuggling_session"))

    def tearDown(self):
        self.client.close()
        self.container.shutdown()
        self.env.stop()
        self.tmp.cleanup()

    async def _with_server(self, scenario):
        sockets = tornado.netutil.bind_sockets(0, "127.0.0.1")
        port = sockets[0].getsockname()[1]
        server = tornado.httpserver.HTTPServer(create_tornado_app(self.container))
        server.add_sockets(sockets)
        try:
            await scenario(f"ws://127.0.0.1:{port}/ws/cameras/laptop/ingest")
        finally:
            server.stop()
            await server.close_all_connections()

    async def _connect(self, url):
        headers = {
            "Origin": "http://127.0.0.1",
            "Cookie": "smuggling_session=" + self.actor.session_token,
        }
        ws = await tornado.websocket.websocket_connect(
            tornado.httpclient.HTTPRequest(url, headers=headers, connect_timeout=3))
        status = json.loads(await asyncio.wait_for(ws.read_message(), 3))
        self.assertEqual(status["type"], "camera_status")
        self.assertEqual(status["mode"], "face")
        return ws, status["task_id"]

    async def _ack(self, ws, sequence: int, status: str):
        message = await asyncio.wait_for(ws.read_message(), 3)
        value = json.loads(message)
        self.assertEqual(value["type"], "frame_ack")
        self.assertEqual(value["sequence"], sequence)
        self.assertEqual(value["status"], status)
        return value

    def _patch_face_pipeline(self):
        # The returned face intentionally has no to_dict method. The application
        # converts this engine object into the JSON dictionaries consumed by PR #5.
        face = SimpleNamespace(bbox=(2, 3, 24, 27), confidence=.93,
                               keypoints={"nose": (13.0, 15.0)})
        return (
            patch.object(self.container.vision, "yunet_status", return_value={"ready": True}),
            patch.object(self.container.vision, "detect_faces_yunet", return_value=[face]),
            patch.object(self.container.vision, "annotate_frame", side_effect=lambda image, **_: image),
            patch.object(self.container.vision, "encode_frame_b64", return_value=
                         "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes()).decode("ascii")),
        )

    def test_ingest_route_registers_processes_faces_and_enforces_rate_and_dimensions(self):
        async def scenario(url):
            ws, task_id = await self._connect(url)
            try:
                with self.container.presence._lock:
                    self.assertTrue(any(meta.channel == "camera" and meta.user_id == self.actor.id
                                        for meta in self.container.presence._meta.values()))
                frame = jpeg_bytes()
                await ws.write_message(frame, binary=True)
                first_ack = await self._ack(ws, 1, "processed")
                self.assertEqual(first_ack["version"], 1)
                # An immediate second frame is dropped by the per-connection 5 fps gate.
                await ws.write_message(frame, binary=True)
                await self._ack(ws, 2, "dropped")
                await asyncio.sleep(.21)
                await ws.write_message(jpeg_bytes(1281, 1), binary=True)
                await self._ack(ws, 3, "dropped")
                await asyncio.sleep(.21)
                await ws.write_message(jpeg_bytes(1, 721), binary=True)
                await self._ack(ws, 4, "dropped")
                await asyncio.sleep(.21)
                # The default WebSocket opcode is text. Invalid frame messages
                # must receive a dropped ACK rather than terminating the stream.
                await ws.write_message(b"not-a-jpeg", binary=False)
                await self._ack(ws, 5, "dropped")
                await asyncio.sleep(.21)
                await ws.write_message(frame, binary=True)
                second_ack = await self._ack(ws, 6, "processed")
                self.assertEqual(second_ack["version"], 2)

                snapshot = self.container.live.camera_snapshot(self.actor)
                self.assertEqual(snapshot["state"], "online")
                # Match the fixed PR #5 Dashboard.vue consumer exactly: preview
                # and the live controls are enabled only by this projection.
                dashboard_online = snapshot.get("state") == "online"
                self.assertTrue(dashboard_online)
                self.assertIsInstance(snapshot["fps"], (int, float))
                self.assertTrue(math.isfinite(snapshot["fps"]))
                self.assertIn(snapshot["mode"], {"face", "object"})
                self.assertIsInstance(snapshot["vision"], str)
                self.assertEqual(set(snapshot["models"]), {"face", "object"})
                self.assertEqual(snapshot["mode"], "face")
                self.assertEqual(snapshot["size"], [64, 32])
                self.assertEqual(snapshot["received"], 2)
                self.assertEqual(snapshot["processed"], 2)
                self.assertEqual(snapshot["dropped"], 4)
                self.assertEqual(snapshot["faces"][0]["bbox"], [2, 3, 24, 27])
                self.assertAlmostEqual(snapshot["detections"][0]["score"], .93)
                self.assertGreaterEqual(snapshot["fps"] or 0, 0)
                with self.container.db.read_session() as db:
                    task = db.get(ScreeningTask, task_id)
                    self.assertEqual(task.operator_id, self.actor.id)
                    self.assertEqual(task.processed_items, 2)
                self.assertTrue(task.status == "running")
            finally:
                ws.close()
                self.assertIsNone(await asyncio.wait_for(ws.read_message(), 3))
            with self.container.db.read_session() as db:
                self.assertEqual(db.get(ScreeningTask, task_id).status, "stopped")
            with self.container.presence._lock:
                self.assertFalse(any(meta.channel == "camera" for meta in self.container.presence._meta.values()))

        patches = self._patch_face_pipeline()
        with patches[0], patches[1], patches[2], patches[3]:
            asyncio.run(self._with_server(scenario))

    def test_ingest_ack_uses_its_own_task_when_another_camera_starts(self):
        async def scenario(url):
            ws, task_id = await self._connect(url)
            try:
                newer = self.container.screening.start_camera_screening(
                    self.actor, camera_source="second-source", open_stream=False, detection_mode="face")
                await ws.write_message(jpeg_bytes(), binary=True)
                message = await asyncio.wait_for(ws.read_message(), 3)
                self.assertIsNotNone(message, f"unexpected close: {ws.close_code} {ws.close_reason}")
                ack = json.loads(message)
                self.assertEqual((ack["type"], ack["status"], ack["sequence"]),
                                 ("frame_ack", "processed", 1))
                self.container.screening.stop_camera_screening(newer["id"])
                snapshot = self.container.live.camera_snapshot(self.actor)
                self.assertEqual(snapshot["last_session"]["id"], task_id)
                self.assertEqual(snapshot["state"], "online")
                self.assertEqual(snapshot["frame_version"], ack["version"])
            finally:
                ws.close()
            self.assertIsNone(await asyncio.wait_for(ws.read_message(), 3))

        patches = self._patch_face_pipeline()
        with patches[0], patches[1], patches[2], patches[3]:
            asyncio.run(self._with_server(scenario))

    def test_ingest_status_reports_selected_object_mode_on_open(self):
        async def scenario(url):
            headers = {"Origin": "http://127.0.0.1", "Cookie": "smuggling_session=" + self.actor.session_token}
            ws = await tornado.websocket.websocket_connect(
                tornado.httpclient.HTTPRequest(url, headers=headers, connect_timeout=3))
            try:
                status = json.loads(await asyncio.wait_for(ws.read_message(), 3))
                self.assertEqual(status["type"], "camera_status")
                self.assertEqual(self.container.screening.camera_task_mode(status["task_id"]), "object")
                self.assertEqual(status["mode"], "object")
            finally:
                ws.close()
                self.assertIsNone(await asyncio.wait_for(ws.read_message(), 3))

        model = SimpleNamespace(ready=True, tier="YOLO11n", version_name="fixture")
        with patch.object(self.container.vision, "resolve_active_model", return_value=model):
            self.assertEqual(self.client.put("/api/camera/mode", json={"mode": "object"}).status_code, 200)
            asyncio.run(self._with_server(scenario))

    def test_ingest_rejects_png_even_when_pixels_are_decodable(self):
        from app.services.vision_service import VisionService
        png = io.BytesIO()
        Image.new("RGB", (4, 4), (1, 2, 3)).save(png, format="PNG")
        with self.assertRaisesRegex(ValueError, "JPEG"):
            VisionService.decode_jpeg_bytes(png.getvalue())

    def test_session_revocation_closes_socket_and_stops_its_task(self):
        async def scenario(url):
            ws, task_id = await self._connect(url)
            self.container.presence.force_disconnect_user(self.actor.id, "session revoked")
            forced = await asyncio.wait_for(ws.read_message(), 3)
            self.assertIn("force_logout", forced)
            self.assertIsNone(await asyncio.wait_for(ws.read_message(), 3))
            ws.close()
            with self.container.db.read_session() as db:
                self.assertEqual(db.get(ScreeningTask, task_id).status, "stopped")
            with self.container.presence._lock:
                self.assertFalse(any(meta.channel == "camera" for meta in self.container.presence._meta.values()))

        patches = self._patch_face_pipeline()
        with patches[0], patches[1], patches[2], patches[3]:
            asyncio.run(self._with_server(scenario))


if __name__ == "__main__":
    unittest.main()
