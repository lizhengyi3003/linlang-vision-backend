"""App-native account compatibility: real HTTP, sessions and temporary SQLite."""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.application import create_container, create_fastapi_app
from app.models.entities import AuditLog, User, UserSession
from app.services.live_service import CAPABILITIES
from app.services.security_service import SESSION_COOKIE


class AccountCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-accounts-compat-")
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {
            "APP_PUBLIC_MODE": "0", "APP_ORIGINS": "http://testserver",
            "APP_WORKSPACE_DIR": str(Path(self.tmp.name) / "workspace"),
            "APP_SECRET_KEY": "synthetic-account-compat-key",
            "DEFAULT_ADMIN_USERNAME": "admin", "DEFAULT_ADMIN_PASSWORD": "admin123456",
            "SESSION_COOKIE_SECURE": "0", "WS_TOKEN_QUERY_ENABLED": "0",
            "WS_PUBLIC_BASE": "", "APP_DB_PATH": "",
        }))
        self.enterContext(patch("dotenv.load_dotenv", return_value=False))
        self.container = create_container(data_dir_override=self.tmp.name)
        self.addCleanup(self.container.shutdown)
        self.app = create_fastapi_app(self.container)
        self.client = self.enterContext(TestClient(self.app))
        login = self.client.post("/api/login", json={"username": "admin", "password": "admin123456"})
        self.assertEqual(login.status_code, 200, login.text)
        self.admin_id = login.json()["id"]
        self.actor = self.container.security.get_user_by_token(self.client.cookies[SESSION_COOKIE])

    def _native_user(self, username="target", role="officer", enabled=True):
        with self.container.db.session() as db:
            row = User(username=username, role=role, enabled=enabled,
                       password_hash=self.container.security.hash_password("target123456"))
            db.add(row)
            db.flush()
            return row.id

    def _login(self, username="target", password="target123456"):
        client = self.enterContext(TestClient(self.app))
        response = client.post("/api/login", json={"username": username, "password": password})
        self.assertEqual(response.status_code, 200, response.text)
        return client

    def _snapshot(self):
        with self.container.db.read_session() as db:
            return (
                [(u.id, u.username, u.role, u.enabled, u.password_hash, u.updated_at)
                 for u in db.scalars(select(User).order_by(User.id))],
                [(s.token, s.user_id, s.revoked, s.expires_at)
                 for s in db.scalars(select(UserSession).order_by(UserSession.token))],
                [(a.id, a.action, a.target, a.detail_json)
                 for a in db.scalars(select(AuditLog).order_by(AuditLog.id))],
            )

    def _service(self):
        from app.services.account_compat_service import AccountCompatService
        return AccountCompatService(self.container.db, self.container.security, self.container.presence)

    def test_visible_spa_roles_then_accounts_exact_projection(self):
        roles = self.client.get("/api/roles")
        self.assertEqual(roles.status_code, 200, roles.text)
        data = roles.json()
        self.assertEqual(set(data), {"roles", "permissions"})
        self.assertEqual([r["id"] for r in data["roles"]], ["admin", "officer"])
        for role in data["roles"]:
            self.assertEqual(set(role), {"id", "name", "permissions", "preset"})
            self.assertIs(role["preset"], True)
            self.assertEqual(role["permissions"], sorted(CAPABILITIES[role["id"]]))
            self.assertTrue(role["name"])
        self.assertEqual(set(data["permissions"]), set(CAPABILITIES["admin"]))
        self.assertTrue(all(isinstance(x, str) and x for x in data["permissions"].values()))
        accounts = self.client.get("/api/accounts")
        self.assertEqual(accounts.status_code, 200, accounts.text)
        self.assertEqual(accounts.json(), [{"id": self.admin_id, "username": "admin",
                                            "role_id": "admin", "enabled": True}])

    def test_create_disabled_user_persists_and_cannot_login(self):
        response = self.client.post("/api/accounts", json={"username": " new ", "role_id": "officer",
                                                          "enabled": False, "password": "123456"})
        self.assertEqual(response.status_code, 201, response.text)
        value = response.json()
        self.assertEqual(set(value), {"id", "username", "role_id", "enabled"})
        self.assertTrue(value["id"].isdigit())
        self.assertEqual(value["username"], "new")
        self.assertFalse(value["enabled"])
        with self.container.db.read_session() as db:
            row = db.get(User, int(value["id"]))
            self.assertFalse(row.enabled)
            self.assertEqual(row.role, "officer")
            self.assertTrue(self.container.security.verify_password("123456", row.password_hash))
            log = db.scalars(select(AuditLog).where(AuditLog.action == "account.create")).one()
            self.assertEqual(log.target, "new")
            self.assertNotIn("password", json.loads(log.detail_json))
        with TestClient(self.app) as other:
            self.assertEqual(other.post("/api/login", json={"username": "new", "password": "123456"}).status_code, 401)

    def test_create_default_enabled_and_native_username_password_policy(self):
        response = self.client.post("/api/accounts", json={"username": " x ", "role_id": "officer", "password": "123456"})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["username"], "x")
        self.assertTrue(response.json()["enabled"])
        self._login("x", "123456")

    def test_anonymous_and_officer_cannot_read_or_write_management(self):
        self._native_user()
        officer = self._login()
        for client, status in ((officer, 403), (self.enterContext(TestClient(self.app)), 401)):
            for method, url, body in (("GET", "/api/roles", None), ("GET", "/api/accounts", None),
                                      ("POST", "/api/accounts", {"username": "x", "role_id": "officer", "password": "123456"}),
                                      ("PUT", "/api/accounts/1", {"enabled": False})):
                with self.subTest(status=status, url=url, method=method):
                    response = client.request(method, url, json=body) if body is not None else client.request(method, url)
                    self.assertEqual(response.status_code, status, response.text)

    def test_invalid_create_roles_types_and_native_policy_never_mutate(self):
        before = self._snapshot()
        base = {"username": "x", "role_id": "officer", "password": "123456"}
        for change in ({"role_id": "operator"}, {"role_id": "future"}, {"role_id": None},
                       {"username": "  "}, {"username": 2}, {"password": "12345"},
                       {"password": None}, {"enabled": "false"}, {"enabled": 0}, {"unknown": True}):
            with self.subTest(change=change):
                response = self.client.post("/api/accounts", json={**base, **change})
                self.assertIn(response.status_code, (400, 422), response.text)
                self.assertEqual(self._snapshot(), before)

    def test_duplicate_username_is_409_and_rolls_back(self):
        before = self._snapshot()
        response = self.client.post("/api/accounts", json={"username": " admin ", "role_id": "officer", "password": "123456"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self._snapshot(), before)

    def test_combined_update_commits_role_status_password_and_audit_together(self):
        replacement_password = secrets.token_urlsafe(18)
        target_id = self._native_user()
        target = self._login()
        token = target.cookies[SESSION_COOKIE]
        before = self._snapshot()
        notifications = []
        def disconnected(user_id, **kwargs):
            with self.container.db.read_session() as db:
                user = db.get(User, user_id)
                self.assertEqual(user.role, "admin")
                self.assertFalse(user.enabled)
                self.assertTrue(db.get(UserSession, token).revoked)
                self.assertTrue(self.container.security.verify_password(replacement_password, user.password_hash))
            notifications.append(user_id)
        with patch.object(self.container.presence, "force_disconnect_user", side_effect=disconnected):
            response = self.client.put(f"/api/accounts/{target_id}", json={
                "username": "target", "role_id": "admin", "enabled": False, "password": replacement_password})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"id": str(target_id), "username": "target", "role_id": "admin", "enabled": False})
        self.assertEqual(notifications, [target_id])
        after = self._snapshot()
        self.assertEqual(len(after[2]), len(before[2]) + 1)
        self.assertEqual(after[2][-1][1], "account.update")
        self.assertNotIn(replacement_password, after[2][-1][3])
        self.assertNotIn(token, after[2][-1][3])
        self.assertEqual(target.get("/api/me").status_code, 401)

    def test_omitted_fields_and_noop_preserve_password_sessions_and_audit(self):
        target_id = self._native_user()
        self._login()
        before = self._snapshot()
        for body in ({}, {"username": "target"}, {"role_id": "officer", "enabled": True}):
            response = self.client.put(f"/api/accounts/{target_id}", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self._snapshot(), before)

    def test_bad_combined_update_is_atomic(self):
        target_id = self._native_user()
        self._login()
        before = self._snapshot()
        for change in ({"password": "short"}, {"role_id": "operator"}, {"username": "renamed"},
                       {"enabled": None}, {"enabled": 1}, {"password": None}, {"role_id": 1}, {"extra": True}):
            with self.subTest(change=change):
                response = self.client.put(f"/api/accounts/{target_id}", json={"role_id": "admin", "enabled": False, **change})
                self.assertIn(response.status_code, (400, 422), response.text)
                self.assertEqual(self._snapshot(), before)

    def test_canonical_ids_missing_target_and_no_role_writes(self):
        before = self._snapshot()
        for bad_id in ("0", "-1", "01", "1.0", "true", "9223372036854775808"):
            with self.subTest(bad_id=bad_id):
                self.assertEqual(self.client.put("/api/accounts/" + bad_id, json={"enabled": False}).status_code, 422)
        self.assertEqual(self.client.put("/api/accounts/999999", json={"enabled": False}).status_code, 404)
        self.assertEqual(self.client.post("/api/roles", json={"name": "role"}).status_code, 405)
        self.assertEqual(self.client.put("/api/roles/admin", json={"permissions": []}).status_code, 404)
        self.assertEqual(self._snapshot(), before)

    def test_self_disable_and_password_reset_are_rejected(self):
        self._native_user("other-admin", "admin")
        before = self._snapshot()
        for body in ({"enabled": False}, {"password": "new123456"}, {"role_id": "officer", "password": "new123456"}):
            response = self.client.put("/api/accounts/" + self.admin_id, json=body)
            self.assertEqual(response.status_code, 400, response.text)
            self.assertEqual(self._snapshot(), before)

    def test_last_enabled_admin_cannot_be_demoted(self):
        self._native_user("disabled-admin", "admin", False)
        before = self._snapshot()
        response = self.client.put("/api/accounts/" + self.admin_id, json={"role_id": "officer"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self._snapshot(), before)

    def test_self_demotion_with_another_enabled_admin_revokes_own_session(self):
        self._native_user("other-admin", "admin")
        response = self.client.put("/api/accounts/" + self.admin_id, json={"role_id": "officer"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["role_id"], "officer")
        self.assertEqual(self.client.get("/api/me").status_code, 401)

    def test_sensitive_changes_revoke_all_target_sessions(self):
        target_id = self._native_user()
        first = self._login()
        second = self._login()
        response = self.client.put(f"/api/accounts/{target_id}", json={"password": "replacement"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(first.get("/api/me").status_code, 401)
        self.assertEqual(second.get("/api/me").status_code, 401)
        with self.container.db.read_session() as db:
            self.assertTrue(all(s.revoked for s in db.scalars(select(UserSession).where(UserSession.user_id == target_id))))
        self._login(password="replacement")

    def test_sensitive_update_revokes_real_presence_after_database_commit(self):
        target_id = self._native_user()
        target = self._login()
        token = target.cookies[SESSION_COOKIE]
        hub = self.container.presence
        subscription, events = hub.subscribe_live(target_id)
        self.addCleanup(hub.unsubscribe_live, subscription)
        calls = []
        case = self
        class OwnedConnection:
            def stop_owned_task_sync(self):
                with case.container.db.read_session() as db:
                    case.assertTrue(db.get(UserSession, token).revoked)
                    case.assertEqual(db.get(User, target_id).role, "admin")
                calls.append("stop")

            def force_close_sync(self, notice):
                calls.append(json.loads(notice)["type"])
        handler = OwnedConnection()
        hub.register(handler, channel="camera", user_id=target_id, username="target", role="officer")
        self.addCleanup(hub.unregister, handler)
        response = self.client.put(f"/api/accounts/{target_id}", json={"role_id": "admin"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(calls, ["stop", "force_logout"])
        self.assertEqual(events.get_nowait()["event"], "revoked")
        self.assertFalse(hub.live_subscription_active(subscription, target_id, events))

    def test_stale_actor_revoked_expired_disabled_or_demoted_cannot_mutate(self):
        target_id = self._native_user()
        service = self._service()
        for kind in ("revoked", "expired", "disabled", "demoted", "wrong-name"):
            with self.subTest(kind=kind):
                with self.container.db.session() as db:
                    user = db.get(User, self.actor.id)
                    session = db.get(UserSession, self.actor.session_token)
                    user.role = "officer" if kind == "demoted" else "admin"
                    user.enabled = kind != "disabled"
                    user.username = "changed-name" if kind == "wrong-name" else "admin"
                    session.revoked = kind == "revoked"
                    session.expires_at = 0 if kind == "expired" else 9999999999
                before = self._snapshot()
                with self.assertRaises(HTTPException) as caught:
                    service.update(self.actor, str(target_id), {"enabled": False})
                self.assertIn(caught.exception.status_code, (401, 403))
                self.assertEqual(self._snapshot(), before)

    def test_session_revoked_during_password_preparation_is_rechecked(self):
        service = self._service()
        real_hash = self.container.security.hash_password
        def revoke_during_hash(password):
            value = real_hash(password)
            with self.container.db.session() as db:
                db.get(UserSession, self.actor.session_token).revoked = True
            return value
        with patch.object(self.container.security, "hash_password", side_effect=revoke_during_hash):
            with self.assertRaises(HTTPException) as caught:
                service.create(self.actor, {"username": "not-created", "role_id": "officer", "password": "123456"})
        self.assertEqual(caught.exception.status_code, 401)
        with self.container.db.read_session() as db:
            self.assertIsNone(db.scalar(select(User).where(User.username == "not-created")))
            self.assertFalse(any(a.action == "account.create" for a in db.scalars(select(AuditLog))))

    def test_audit_write_failure_rolls_back_user_password_and_session_revocation(self):
        target_id = self._native_user()
        self._login()
        before = self._snapshot()
        with patch.object(self.container.db, "record_audit", side_effect=RuntimeError("synthetic audit failure")), \
                patch.object(self.container.presence, "force_disconnect_user") as notify:
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self._service().update(self.actor, str(target_id), {"role_id": "admin", "enabled": False, "password": "new123456"})
            notify.assert_not_called()
        self.assertEqual(self._snapshot(), before)

    def test_create_audit_failure_has_no_partial_user(self):
        before = self._snapshot()
        with patch.object(self.container.db, "record_audit", side_effect=RuntimeError("synthetic audit failure")):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self._service().create(self.actor, {"username": "partial", "role_id": "officer", "password": "123456"})
        self.assertEqual(self._snapshot(), before)

    def test_concurrent_self_demotions_leave_one_enabled_admin(self):
        other_id = self._native_user("other-admin", "admin")
        other = self._login("other-admin")
        other_actor = self.container.security.get_user_by_token(other.cookies[SESSION_COOKIE])
        barrier = Barrier(2)
        def demote(actor):
            barrier.wait(timeout=5)
            try:
                self._service().update(actor, str(actor.id), {"role_id": "officer"})
                return 200
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(demote, (self.actor, other_actor)))
        self.assertEqual(sorted(results), [200, 409])
        with self.container.db.read_session() as db:
            admins = list(db.scalars(select(User.id).where(User.role == "admin", User.enabled.is_(True))))
            self.assertEqual(len(admins), 1)
            self.assertIn(admins[0], (self.actor.id, other_id))

    def test_concurrent_duplicate_creates_have_one_user_and_one_create_audit(self):
        barrier = Barrier(2)
        def create(_):
            barrier.wait(timeout=5)
            try:
                self._service().create(self.actor, {"username": "concurrent", "role_id": "officer", "password": "123456"})
                return 201
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(create, range(2))), [201, 409])
        with self.container.db.read_session() as db:
            self.assertEqual(len(list(db.scalars(select(User).where(User.username == "concurrent")))), 1)
            logs = list(db.scalars(select(AuditLog).where(AuditLog.action == "account.create")))
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].target, "concurrent")

    def test_http_rechecks_actor_after_route_dependency_before_mutation(self):
        from app.controllers import account_compat_controller
        target_id = self._native_user()
        service = self._service()
        before = self._snapshot()
        def revoke_after_dependency(request):
            with self.container.db.session() as db:
                db.get(UserSession, self.actor.session_token).revoked = True
            return service
        with patch.object(account_compat_controller, "_service", side_effect=revoke_after_dependency):
            response = self.client.put(f"/api/accounts/{target_id}", json={"enabled": False})
        self.assertEqual(response.status_code, 401, response.text)
        after = self._snapshot()
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])

    def test_unknown_role_or_token_for_other_user_cannot_use_trusted_actor_object(self):
        self._native_user()
        other = self._login()
        service = self._service()
        before = self._snapshot()
        for actor in (replace(self.actor, role="future"),
                      replace(self.actor, session_token=other.cookies[SESSION_COOKIE])):
            with self.assertRaises(HTTPException) as caught:
                service.create(actor, {"username": "forbidden", "role_id": "officer", "password": "123456"})
            self.assertIn(caught.exception.status_code, (401, 403))
        self.assertEqual(self._snapshot(), before)

    def test_native_jinja_auth_and_permissions_remain_unchanged(self):
        for path in ("/", "/admin", "/admin/users"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("users", self.client.get("/api/admin/users").json())
        self.assertIn("logs", self.client.get("/api/admin/audit-logs").json())
        me = self.client.get("/api/me").json()
        self.assertEqual(me["permissions"], sorted(CAPABILITIES["admin"]))
        self.assertNotIn("roles.manage", me["permissions"])
        self.assertNotIn("audit.read", me["permissions"])
        self.assertNotIn("agent.use", me["permissions"])
        with TestClient(self.app) as native:
            login = native.post("/api/auth/login", json={"username": "admin", "password": "admin123456"})
            self.assertIs(type(login.json()["id"]), int)
            self.assertNotIn("permissions", login.json())

    def test_compat_revocation_prevents_all_late_native_account_writes(self):
        target_id = self._native_user("untouched")
        for change in ("demote", "disable", "password"):
            actor_name = "late-native-" + change
            actor_id = self._native_user(actor_name, "admin")
            client = self._login(actor_name)
            old_actor = self.container.security.get_user_by_token(client.cookies[SESSION_COOKIE])
            payload = ({"role_id": "officer"} if change == "demote" else
                       {"enabled": False} if change == "disable" else
                       {"password": secrets.token_urlsafe(18)})
            self._service().update(self.actor, str(actor_id), payload)
            for operation in ("create", "reset", "disable"):
                with self.subTest(change=change, operation=operation):
                    before = self._snapshot()
                    with self.assertRaises(HTTPException) as caught:
                        self._native_operation(operation, old_actor, target_id)
                    self.assertEqual(caught.exception.status_code, 401)
                    self.assertEqual(self._snapshot(), before)

    def _native_operation(self, operation, actor, target_id):
        admin = self.container.admin
        if operation == "create":
            return admin.create_user(actor, username="late-created-" + secrets.token_hex(4), role="officer",
                                     password=secrets.token_urlsafe(18))
        if operation == "reset":
            return admin.reset_password(actor, target_id, secrets.token_urlsafe(18))
        return admin.set_user_enabled(actor, target_id, False)

    def test_native_reset_or_disable_prevents_late_compat_writes(self):
        target_id = self._native_user("untouched")
        for change in ("reset", "disable"):
            actor_name = "late-compat-" + change
            actor_id = self._native_user(actor_name, "admin")
            client = self._login(actor_name)
            old_actor = self.container.security.get_user_by_token(client.cookies[SESSION_COOKIE])
            self._native_operation(change, self.actor, actor_id)
            for operation in ("create", "update"):
                with self.subTest(change=change, operation=operation):
                    before = self._snapshot()
                    with self.assertRaises(HTTPException) as caught:
                        if operation == "create":
                            self._service().create(old_actor, {"username": "compat-late",
                                "role_id": "officer", "password": secrets.token_urlsafe(18)})
                        else:
                            self._service().update(old_actor, str(target_id), {"enabled": False})
                    self.assertEqual(caught.exception.status_code, 401)
                    self.assertEqual(self._snapshot(), before)

    def test_mixed_entrypoint_last_admin_cannot_be_removed_by_old_actor(self):
        other_id = self._native_user("remaining-admin", "admin")
        other = self._login("remaining-admin")
        other_actor = self.container.security.get_user_by_token(other.cookies[SESSION_COOKIE])
        self._service().update(other_actor, self.admin_id, {"enabled": False})
        before = self._snapshot()
        with self.assertRaises(HTTPException) as caught:
            self.container.admin.set_user_enabled(self.actor, other_id, False)
        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(self._snapshot(), before)
        with self.container.db.read_session() as db:
            enabled = list(db.scalars(select(User.id).where(User.role == "admin", User.enabled.is_(True))))
            self.assertEqual(enabled, [other_id])

    def test_concurrent_mixed_requests_with_native_continuation_after_compat_demotion(self):
        other_id = self._native_user("concurrent-native", "admin")
        other = self._login("concurrent-native")
        old_native = self.container.security.get_user_by_token(other.cookies[SESSION_COOKIE])
        captured = Event()
        committed = Event()
        def late_native():
            captured.set()
            self.assertTrue(committed.wait(timeout=5))
            try:
                self.container.admin.set_user_enabled(old_native, self.actor.id, False)
                return 200
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            late = pool.submit(late_native)
            self.assertTrue(captured.wait(timeout=5))
            try:
                changed = pool.submit(self._service().update, self.actor, str(other_id), {"role_id": "officer"})
                self.assertEqual(changed.result(timeout=5)["role_id"], "officer")
            finally:
                committed.set()
            self.assertEqual(late.result(timeout=5), 401)
        with self.container.db.read_session() as db:
            self.assertTrue(db.get(User, self.actor.id).enabled)
            self.assertEqual(db.get(User, other_id).role, "officer")

    def test_native_reset_revokes_all_sessions_before_postcommit_disconnect(self):
        target_id = self._native_user()
        clients = [self._login(), self._login()]
        tokens = [c.cookies[SESSION_COOKIE] for c in clients]
        password = secrets.token_urlsafe(18)
        def disconnected(user_id, **kwargs):
            self.assertEqual(user_id, target_id)
            with self.container.db.read_session() as db:
                self.assertTrue(self.container.security.verify_password(password, db.get(User, target_id).password_hash))
                self.assertTrue(all(db.get(UserSession, token).revoked for token in tokens))
        with patch.object(self.container.presence, "force_disconnect_user", side_effect=disconnected) as notify:
            result = self.container.admin.reset_password(self.actor, target_id, password)
            notify.assert_called_once()
        self.assertEqual(result["id"], target_id)
        for client in clients:
            self.assertEqual(client.get("/api/me").status_code, 401)
        self._login(password=password)

    def test_native_mutations_recheck_expired_identity_and_reject_unknown_actor(self):
        target_id = self._native_user()
        with self.container.db.session() as db:
            db.get(UserSession, self.actor.session_token).expires_at = 0
        for actor in (self.actor, replace(self.actor, role="future")):
            for operation in ("create", "reset", "disable"):
                with self.subTest(role=actor.role, operation=operation):
                    before = self._snapshot()
                    with self.assertRaises(HTTPException) as caught:
                        self._native_operation(operation, actor, target_id)
                    self.assertIn(caught.exception.status_code, (401, 403))
                    self.assertEqual(self._snapshot(), before)

    def test_native_all_account_audit_failures_roll_back_without_notification(self):
        target_id = self._native_user()
        self._login()
        for operation in ("create", "reset", "disable"):
            with self.subTest(operation=operation):
                before = self._snapshot()
                with patch.object(self.container.db, "record_audit", side_effect=RuntimeError("native audit failure")), \
                        patch.object(self.container.presence, "force_disconnect_user") as notify:
                    with self.assertRaisesRegex(RuntimeError, "native audit failure"):
                        self._native_operation(operation, self.actor, target_id)
                    notify.assert_not_called()
                self.assertEqual(self._snapshot(), before)

    def test_native_preparation_rechecks_session_revoked_during_hash(self):
        target_id = self._native_user()
        real_hash = self.container.security.hash_password
        for operation in ("create", "reset"):
            with self.subTest(operation=operation):
                with self.container.db.session() as db:
                    db.get(UserSession, self.actor.session_token).revoked = False
                before = self._snapshot()
                def revoked_hash(password):
                    result = real_hash(password)
                    with self.container.db.session() as db:
                        db.get(UserSession, self.actor.session_token).revoked = True
                    return result
                with patch.object(self.container.security, "hash_password", side_effect=revoked_hash):
                    with self.assertRaises(HTTPException) as caught:
                        self._native_operation(operation, self.actor, target_id)
                self.assertEqual(caught.exception.status_code, 401)
                after = self._snapshot()
                self.assertEqual(after[0], before[0])
                self.assertEqual(after[2], before[2])

    def test_native_http_requests_recheck_revocation_after_dependency(self):
        from app.controllers import admin_controller
        target_id = self._native_user()
        def revoke_after_dependency(request):
            with self.container.db.session() as db:
                db.get(UserSession, self.actor.session_token).revoked = True
            return self.container
        for method, url, payload in (
            ("POST", "/api/admin/users", {"username": "not-created-http", "role": "officer", "password": secrets.token_urlsafe(18)}),
            ("POST", f"/api/admin/users/{target_id}/reset-password", {"password": secrets.token_urlsafe(18)}),
            ("PUT", f"/api/admin/users/{target_id}/status", {"enabled": False}),
        ):
            with self.subTest(url=url):
                with self.container.db.session() as db:
                    db.get(UserSession, self.actor.session_token).revoked = False
                before = self._snapshot()
                with patch.object(admin_controller, "get_container", side_effect=revoke_after_dependency):
                    response = self.client.request(method, url, json=payload)
                self.assertEqual(response.status_code, 401, response.text)
                after = self._snapshot()
                self.assertEqual(after[0], before[0])
                self.assertEqual(after[2], before[2])

    def test_simultaneous_native_and_compat_writers_cannot_remove_both_admins(self):
        other_id = self._native_user("other-mixed-admin", "admin")
        other = self._login("other-mixed-admin")
        other_actor = self.container.security.get_user_by_token(other.cookies[SESSION_COOKIE])
        barrier = Barrier(2)
        def remove_other(entry):
            barrier.wait(timeout=5)
            try:
                if entry == "native":
                    self.container.admin.set_user_enabled(self.actor, other_id, False)
                else:
                    self._service().update(other_actor, self.admin_id, {"role_id": "officer"})
                return 200
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = sorted(pool.map(remove_other, ("native", "compat")))
        self.assertEqual(results, [200, 401])
        with self.container.db.read_session() as db:
            enabled = list(db.scalars(select(User.id).where(User.role == "admin", User.enabled.is_(True))))
            self.assertEqual(len(enabled), 1)

    def test_native_postcommit_notification_failure_does_not_undo_commit(self):
        for operation in ("reset", "disable"):
            with self.subTest(operation=operation):
                name = "notification-" + operation
                target_id = self._native_user(name)
                client = self._login(name)
                token = client.cookies[SESSION_COOKIE]
                before = self._snapshot()
                with patch.object(self.container.presence, "force_disconnect_user", side_effect=RuntimeError("notification failure")):
                    with self.assertRaisesRegex(RuntimeError, "notification failure"):
                        self._native_operation(operation, self.actor, target_id)
                after = self._snapshot()
                self.assertEqual(len(after[2]), len(before[2]) + 1)
                with self.container.db.read_session() as db:
                    self.assertTrue(db.get(UserSession, token).revoked)
                    row = db.get(User, target_id)
                    if operation == "disable":
                        self.assertFalse(row.enabled)
                    else:
                        self.assertFalse(self.container.security.verify_password("target123456", row.password_hash))


if __name__ == "__main__":
    unittest.main()
