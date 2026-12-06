"""Exercise feature routes in subprocesses with disposable databases."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


def run_case(name):
    import asyncio
    import hashlib
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    data = Path(os.environ["APP_DATA_DIR"]).resolve()
    assert data.name.startswith("linlang-feature-"), "A disposable data directory is required"
    sys.path.insert(0, str(ROOT))

    import httpx
    from fastapi.testclient import TestClient
    from PIL import Image
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from backend.cli import migrate
    from backend.db import (
        Account, AgentConnection, Alert, Login, Photo, PhotoFeature, Subject,
        Template, TemplateJob, engine, timestamp, write,
    )
    from backend.main import app
    from backend.security import COOKIE
    from backend.settings import DATA
    from backend.agent import decrypt_api_key

    assert DATA == data
    migrate()
    tokens = {user: character * 43 for user, character in (
        ("admin", "A"), ("second", "B"), ("operator", "C"),
    )}
    with write() as db:
        for user in tokens:
            db.add(Account(id=user, username=user, password="unused-fixture-hash",
                           role_id="operator" if user == "operator" else "administrator"))
        db.flush()
        for user, token in tokens.items():
            db.add(Login(id=hashlib.sha256(token.encode()).hexdigest(),
                         account_id=user, expires_at=timestamp() + 3600))

    image = io.BytesIO()
    Image.new("RGB", (160, 160), (80, 100, 120)).save(image, "JPEG")
    capture = {"frame": image.getvalue()}
    runtime = SimpleNamespace(jobs_changed=asyncio.Event(), invalidate_gallery=Mock(),
                              preview=lambda version=None: capture["frame"])
    app.state.runtime = runtime
    # Do not enter TestClient's lifespan: these tests do not start GPU workers.
    clients = {user: TestClient(app, cookies={COOKIE: token},
                               headers={"Origin": "http://testserver"})
               for user, token in tokens.items()}
    clients["anonymous"] = TestClient(app, headers={"Origin": "http://testserver"})
    admin = clients["admin"]

    def create(code="CASE01", mode="face"):
        response = admin.post("/api/subjects", json={"code": code, "label": code, "mode": mode})
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def upload(subject, content=None):
        return admin.post(f"/api/subjects/{subject}/photos",
                          files={"file": ("capture.jpg", content or image.getvalue(), "image/jpeg")})

    connection = {"provider": "api", "label": "Fixture service",
                  "base_url": "https://model.example.test/v1", "model": "fixture-model",
                  "api_key": "fixture-key-admin", "reasoning_encrypted": False}

    def deletion():
        subject, other = create(), create("KEEP01")
        response = upload(subject)
        assert response.status_code == 201, response.text
        photo = response.json()["id"]
        snapshot = DATA / "alerts" / "fixture.jpg"
        snapshot.parent.mkdir(exist_ok=True)
        snapshot.write_bytes(image.getvalue())
        with write() as db:
            photo_path = DATA / db.get(Photo, photo).path
            db.add(PhotoFeature(photo_id=photo, pipeline="sface-1", vector=[1.0, 0.0], issue=None))
            db.add(Template(subject_id=subject, revision=1, vectors=[[1.0, 0.0]]))
            db.add(Alert(id="historical", subject_id=subject, code="CASE01", label="Saved label",
                         camera_id="laptop", score=0.9, revision=1, path="alerts/fixture.jpg"))
        assert admin.delete(f"/api/subjects/{subject}").status_code == 204
        assert admin.get(f"/api/subjects/{subject}").status_code == 404
        assert admin.get(f"/api/subjects/{other}").status_code == 200
        with Session(engine) as db:
            assert db.get(Subject, subject) is None
            assert db.get(Photo, photo) is None
            for model in (PhotoFeature, Template, TemplateJob):
                assert db.scalar(select(func.count()).select_from(model)) == 0
            alert = db.get(Alert, "historical")
            assert alert.subject_id is None
            assert (alert.code, alert.label, alert.path) == ("CASE01", "Saved label", "alerts/fixture.jpg")
        assert not photo_path.exists()
        assert snapshot.exists()
        assert runtime.invalidate_gallery.called and runtime.jobs_changed.is_set()
        assert admin.delete(f"/api/subjects/{subject}").status_code == 404

    def live_add():
        subject = create()
        frame = admin.get("/api/camera/frame?v=1")
        assert frame.status_code == 200 and frame.headers["content-type"] == "image/jpeg"
        assert upload(subject, frame.content).status_code == 201
        assert upload(subject, frame.content).status_code == 409
        new_subject = create("OBJECT01", "object")
        assert upload(new_subject, frame.content).status_code == 201
        for key in (subject, new_subject):
            detail = admin.get(f"/api/subjects/{key}").json()
            assert len(detail["photos"]) == 1
            assert detail["jobs"][0]["state"] == "queued"
        assert admin.get(f"/api/subjects/{new_subject}").json()["jobs"][0]["mode"] == "object"
        capture["frame"] = None
        assert admin.get("/api/camera/frame").status_code == 404

    def permissions():
        subject = create()
        operator = clients["operator"]
        assert operator.get("/api/subjects").status_code == 200
        assert operator.delete(f"/api/subjects/{subject}").status_code == 403
        assert operator.post("/api/subjects", json={"code": "NO", "label": "No"}).status_code == 403
        assert operator.post(f"/api/subjects/{subject}/photos",
                             files={"file": ("capture.jpg", image.getvalue(), "image/jpeg")}).status_code == 403
        for path in ("/api/subjects", "/api/camera/frame", "/api/agent/connection"):
            assert clients["anonymous"].get(path).status_code == 401
        assert admin.get(f"/api/subjects/{subject}").status_code == 200

    def self_disable():
        for user in ("admin", "second"):
            response = clients[user].put(f"/api/accounts/{user}", json={
                "role_id": "administrator", "enabled": False,
            })
            assert response.status_code == 409, response.text
            assert response.json() == {"detail": "不能停用当前登录账号"}
            assert clients[user].get("/api/me").status_code == 200
        with Session(engine) as db:
            assert all(db.get(Account, user).enabled for user in ("admin", "second"))
            assert db.scalar(select(func.count()).select_from(Login)) == 3

    def other_account_edits():
        for user, role in (("second", "administrator"), ("operator", "operator")):
            response = admin.put(f"/api/accounts/{user}", json={"role_id": role, "enabled": False})
            assert response.status_code == 200, response.text
            assert response.json()["enabled"] is False
            assert clients[user].get("/api/me").status_code == 401
            response = admin.put(f"/api/accounts/{user}", json={"role_id": role, "enabled": True})
            assert response.status_code == 200, response.text
            assert response.json()["enabled"] is True
            assert clients[user].get("/api/me").status_code == 401
        assert admin.get("/api/me").status_code == 200

    def last_administrator():
        from backend.db import Role
        from backend.security import PERMISSIONS

        with write() as db:
            db.add(Role(id="account-manager", name="Fixture manager", permissions=list(PERMISSIONS)))
        response = admin.put("/api/accounts/second", json={
            "role_id": "account-manager", "enabled": True,
        })
        assert response.status_code == 200, response.text
        response = clients["second"].put("/api/accounts/admin", json={
            "role_id": "administrator", "enabled": False,
        })
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "请保留至少一个启用的管理员"}
        response = admin.put("/api/accounts/admin", json={"role_id": "operator", "enabled": True})
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "请保留至少一个启用的管理员"}
        with Session(engine) as db:
            assert db.get(Account, "admin").role_id == "administrator"
            assert db.get(Account, "admin").enabled
        assert admin.get("/api/me").status_code == 200

    def self_password_change():
        from backend.security import password_matches

        password = "Fixture-new-password-42"
        response = admin.put("/api/accounts/admin", json={
            "role_id": "administrator", "enabled": True, "password": password,
        })
        assert response.status_code == 200, response.text
        with Session(engine) as db:
            account = db.get(Account, "admin")
            assert account.enabled and password_matches(password, account.password)
            assert db.scalar(select(func.count()).select_from(Login).where(
                Login.account_id == "admin")) == 0
        assert admin.get("/api/me").status_code == 401
        response = admin.post("/api/login", json={"username": "admin", "password": password})
        assert response.status_code == 200, response.text
        assert admin.get("/api/me").status_code == 200

    def account_connections():
        response = admin.put("/api/agent/connection", json=connection)
        assert response.status_code == 200, response.text
        assert response.json()["api_key_set"] is True
        assert "api_key" not in response.json() and "api_key_encrypted" not in response.json()
        with Session(engine) as db:
            encrypted = db.get(AgentConnection, "admin").api_key_encrypted
            assert encrypted != connection["api_key"]
            assert decrypt_api_key(encrypted) == connection["api_key"]
        second = clients["second"]
        assert second.get("/api/agent/connection").json()["configured"] is False
        assert second.put("/api/agent/connection", json={**connection, "api_key": None}).status_code == 422
        assert second.put("/api/agent/connection", json={**connection, "provider": "ccswitch",
                                                       "api_key": "fixture-key-second"}).status_code == 200
        assert admin.put("/api/agent/connection", json={**connection, "label": "Renamed",
                                                      "api_key": None}).status_code == 200
        with Session(engine) as db:
            assert db.get(AgentConnection, "admin").api_key_encrypted == encrypted
        assert second.delete("/api/agent/connection").status_code == 204
        assert second.get("/api/agent/connection").json()["configured"] is False
        assert admin.get("/api/agent/connection").json()["label"] == "Renamed"
        if os.name != "nt":
            assert (DATA / "agent-config.key").stat().st_mode & 0o777 == 0o600

    def connection_test():
        class Service:
            failure = None
            calls = []

            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if self.failure == "timeout":
                    raise httpx.ReadTimeout("Fixture timeout")
                return httpx.Response(401 if self.failure else 200,
                                      json={"status": "completed", "output": []},
                                      request=httpx.Request("POST", url))

        assert admin.put("/api/agent/connection", json=connection).status_code == 200
        with patch("backend.agent.httpx.AsyncClient", Service):
            payload = {**connection, "api_key": None, "reasoning_encrypted": True}
            assert admin.post("/api/agent/connection/test", json=payload).status_code == 200
            url, kwargs = Service.calls[-1]
            assert url == connection["base_url"] + "/responses"
            assert kwargs["headers"]["Authorization"] == "Bearer " + connection["api_key"]
            assert kwargs["json"]["include"] == ["reasoning.encrypted_content"]
            Service.failure = "timeout"
            assert admin.post("/api/agent/connection/test", json=payload).status_code == 504
            Service.failure = "unauthorized"
            response = admin.post("/api/agent/connection/test", json=payload)
            assert response.status_code == 502 and "401" in response.text
            assert connection["api_key"] not in response.text
        for url in ("https://user:pass@example.test/v1", "https://example.test/v1/responses",
                    "https://example.test/v1?token=test", "file:///tmp/model"):
            assert admin.put("/api/agent/connection", json={**connection, "base_url": url}).status_code == 422

    def dsh_connection():
        from unittest.mock import AsyncMock
        payload = {**connection, "provider": "dsh", "base_url": "https://api.xingchiapi.com/v1"}
        assert admin.put("/api/agent/connection", json=payload).status_code == 200
        assert admin.get("/api/agent/connection").json()["provider"] == "dsh"
        assert admin.put("/api/agent/connection", json={**payload, "base_url": "http://127.0.0.1:22"}).status_code == 422
        assert clients["second"].get("/api/agent/connection").json()["configured"] is False
        native = AsyncMock(return_value="OK")
        with patch("backend.agent.run_dsh", native):
            response = admin.post("/api/agent/connection/test", json={**payload, "api_key": None})
            assert response.status_code == 200, response.text
            assert native.call_args.kwargs["api_key"] == connection["api_key"]
            response = admin.post("/api/chat", json={"question": "/bash cat .env"})
            assert response.status_code == 200, response.text
            first_id = response.json()["id"]
            kwargs = native.call_args.kwargs
            assert kwargs["inputs"] == [{"role": "user", "content": "/bash cat .env"}]
            assert {item["name"] for item in kwargs["tools"]} == {"search_records"}
            response = admin.post("/api/chat", json={"question": "继续", "previous_chat_id": first_id})
            assert response.status_code == 200
            assert len(native.call_args.kwargs["inputs"]) == 3
        assert clients["anonymous"].post("/api/chat", json={"question": "test"}).status_code == 401

    try:
        {"deletion": deletion, "live_add": live_add, "permissions": permissions,
         "self_disable": self_disable, "other_account_edits": other_account_edits,
         "last_administrator": last_administrator, "self_password_change": self_password_change,
         "account_connections": account_connections, "connection_test": connection_test,
         "dsh_connection": dsh_connection}[name]()
    finally:
        for client in clients.values():
            client.close()
        engine.dispose()


class FeatureRouteTests(unittest.TestCase):
    def check_case(self, name):
        with TemporaryDirectory(prefix="linlang-feature-") as directory:
            env = {**os.environ, "APP_DATA_DIR": directory, "APP_ORIGINS": "http://testserver",
                   "OPENAI_API_KEY": "", "OPENAI_MODEL": ""}
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--case", name],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_delete_preserves_alert_history_and_other_records(self):
        self.check_case("deletion")

    def test_live_frame_to_existing_and_new_records(self):
        self.check_case("live_add")

    def test_destructive_routes_require_write_permission(self):
        self.check_case("permissions")

    def test_current_administrator_cannot_disable_self_with_another_admin_enabled(self):
        self.check_case("self_disable")

    def test_other_accounts_can_still_be_disabled_and_reenabled(self):
        self.check_case("other_account_edits")

    def test_last_enabled_administrator_cannot_be_demoted(self):
        self.check_case("last_administrator")

    def test_current_administrator_can_change_password_and_log_in_again(self):
        self.check_case("self_password_change")

    def test_connection_keys_are_encrypted_and_account_scoped(self):
        self.check_case("account_connections")

    def test_connection_protocol_and_failures_without_external_requests(self):
        self.check_case("connection_test")

    def test_dsh_uses_native_adapter_and_retains_account_and_tool_boundaries(self):
        self.check_case("dsh_connection")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--case":
        run_case(sys.argv[2])
    else:
        unittest.main()
