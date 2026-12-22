"""Real FastAPI/SQLite tests for the app-native PR #5 compatibility layer."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, inspect, select, text

from app.application import create_container, create_fastapi_app
from app.config import load_settings
from app.models.database import DatabaseManager
from app.models.entities import AppPersonnelSchema, ArchivePhoto, AuditLog, User, UserSession
from app.services.personnel_service import create_dictionary, upload_photos
from app.services.security_service import AuthUser


def image_bytes(fmt="JPEG", size=(48, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (22, 91, 174)).save(buf, format=fmt)
    return buf.getvalue()


class PersonnelHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-personnel-http-")
        self.env = patch.dict(os.environ, {
            "APP_PUBLIC_MODE": "0",
            "APP_WORKSPACE_DIR": str(Path(self.tmp.name) / "workspace"),
            "APP_SECRET_KEY": "personnel-test-key-not-production",
            "DEFAULT_ADMIN_USERNAME": "admin",
            "DEFAULT_ADMIN_PASSWORD": "admin123456",
        }, clear=False)
        self.env.start()
        self.container = create_container(data_dir_override=self.tmp.name)
        self.client = TestClient(create_fastapi_app(self.container))
        response = self.client.post("/api/login", json={"username": "admin", "password": "admin123456"})
        self.assertEqual(response.status_code, 200, response.text)
        self.admin_id = response.json()["id"]

    def tearDown(self):
        self.client.close()
        self.container.shutdown()
        self.env.stop()
        self.tmp.cleanup()

    def _create_subject(self, label="档案甲", **extra):
        payload = {"label": label, **extra}
        response = self.client.post("/api/subjects", json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _term(self, kind, name, parent_id=None):
        response = self.client.post("/api/personnel/dictionaries/" + kind,
                                    json={"name": name, "enabled": True, "parent_id": parent_id})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_schema_is_additive_idempotent_and_fails_closed_on_newer_version(self):
        names = set(inspect(self.container.db.engine).get_table_names())
        self.assertTrue({"users", "user_sessions", "screening_tasks", "archive_subjects",
                         "archive_terms", "archive_profiles", "archive_tags", "archive_photos",
                         "app_personnel_schema"} <= names)
        with self.container.db.session() as db:
            marker = db.get(AppPersonnelSchema, 1)
            self.assertEqual(marker.version, 1)
            admin = db.get(User, int(self.admin_id))
        before = admin.id
        self.container.db.init_db(lambda _: "unused", lambda _: "unused")
        with self.container.db.read_session() as db:
            self.assertIsNotNone(db.get(User, before))
            self.assertEqual(db.get(AppPersonnelSchema, 1).version, 1)
        with self.container.db.engine.begin() as conn:
            conn.execute(text("UPDATE app_personnel_schema SET version=99 WHERE id=1"))
        with self.assertRaisesRegex(RuntimeError, "更新于当前代码"):
            self.container.db.init_db(lambda _: "unused", lambda _: "unused")

    def test_schema_partial_archive_without_marker_fails_closed(self):
        with self.container.db.engine.begin() as conn:
            conn.execute(text("DROP TABLE app_personnel_schema"))
        with self.assertRaisesRegex(RuntimeError, "没有版本标记"):
            self.container.db.init_db(lambda _: "unused", lambda _: "unused")
        self.assertNotIn("app_personnel_schema", inspect(self.container.db.engine).get_table_names())

    def test_schema_marker_with_missing_archive_table_is_not_silently_repaired(self):
        with self.container.db.engine.begin() as conn:
            conn.execute(text("DROP TABLE archive_photos"))
        with self.assertRaisesRegex(RuntimeError, "表集合不完整"):
            self.container.db.init_db(lambda _: "unused", lambda _: "unused")
        self.assertNotIn("archive_photos", inspect(self.container.db.engine).get_table_names())

    def test_auth_alias_and_permission_projection_use_current_session_identity(self):
        me = self.client.get("/api/me")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["id"], str(self.admin_id))
        self.assertEqual(me.json()["role_id"], "admin")
        self.assertEqual(me.json()["permissions"], sorted({
            "subjects.read", "subjects.write", "accounts.manage",
            "camera.read", "camera.publish", "alerts.read", "alerts.review",
        }))
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)
        logout = self.client.post("/api/logout")
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(self.client.get("/api/me").status_code, 401)
        relogin = self.client.post("/api/auth/login", json={"username": "admin", "password": "admin123456"})
        self.assertEqual(relogin.status_code, 200)

    def test_auth_required_officer_read_only_and_unknown_role_denied(self):
        self.client.post("/api/logout")
        self.assertEqual(self.client.get("/api/personnel/dictionaries").status_code, 401)
        with self.container.db.session() as db:
            officer = User(username="officer", password_hash=self.container.security.hash_password("officer-pass"),
                           role="officer", enabled=True)
            db.add(officer)
        officer_client = TestClient(create_fastapi_app(self.container))
        try:
            login = officer_client.post("/api/login", json={"username": "officer", "password": "officer-pass"})
            self.assertEqual(login.status_code, 200)
            self.assertEqual(officer_client.get("/api/personnel/dictionaries").status_code, 200)
            denied = officer_client.post("/api/personnel/dictionaries/tag", json={"name": "主管"})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(officer_client.post("/api/subjects", json={"label": "x"}).status_code, 403)
        finally:
            officer_client.close()
        unknown = AuthUser(id=int(self.admin_id), username="admin", role="future", enabled=True,
                           session_token="not-used")
        with self.assertRaises(HTTPException) as caught:
            create_dictionary(self.container.db, unknown, "tag", {"name": "x", "enabled": True})
        self.assertEqual(caught.exception.status_code, 403)

    def test_write_rechecks_revoked_session_inside_transaction(self):
        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        self.assertIsNotNone(actor)
        with self.container.db.session() as db:
            session = db.get(UserSession, actor.session_token)
            session.revoked = True
        with self.assertRaises(HTTPException) as caught:
            create_dictionary(self.container.db, actor, "tag", {"name": "不应写入", "enabled": True})
        self.assertEqual(caught.exception.status_code, 401)
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(text("count(*)")).select_from(text("archive_terms"))), 4)

    def test_dictionary_kinds_hierarchy_casefold_and_cycle(self):
        first = self._term("department", "研发")
        duplicate = self.client.post("/api/personnel/dictionaries/department", json={"name": "研發"})
        self.assertEqual(duplicate.status_code, 201)  # different spelling remains distinct
        normalized_duplicate = self.client.post("/api/personnel/dictionaries/department", json={"name": "研发"})
        self.assertEqual(normalized_duplicate.status_code, 409)
        child = self._term("department", "算法组", first["id"])
        wrong_parent = self.client.post("/api/personnel/dictionaries/tag", json={"name": "x", "parent_id": first["id"]})
        self.assertEqual(wrong_parent.status_code, 422)
        cycle = self.client.put(f"/api/personnel/dictionaries/department/{first['id']}",
                                json={"name": "研发", "parent_id": child["id"], "enabled": True})
        self.assertEqual(cycle.status_code, 422)
        values = self.client.get("/api/personnel/dictionaries").json()
        self.assertEqual(set(values), {"person_type", "department", "position", "tag"})
        self.assertEqual(len(values["person_type"]), 4)

    def test_dictionary_and_subject_names_reject_control_characters(self):
        response = self.client.post("/api/personnel/dictionaries/tag", json={"name": "运营\n主管"})
        self.assertEqual(response.status_code, 422)
        response = self.client.post("/api/subjects", json={"label": "人员\u0000甲"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/api/personnel/dictionaries").json()["tag"], [])

    def test_dictionary_disable_retains_reference_and_delete_is_restricted(self):
        term = self._term("position", "项目经理")
        subject = self._create_subject(personnel={"position_id": term["id"]})
        disabled = self.client.put(f"/api/personnel/dictionaries/position/{term['id']}",
                                   json={"name": "项目经理", "enabled": False})
        self.assertEqual(disabled.status_code, 200)
        self.assertFalse(disabled.json()["selectable"])
        kept = self.client.put(f"/api/subjects/{subject['id']}",
                               json={"personnel": {"position_id": term["id"]}})
        self.assertEqual(kept.status_code, 200, kept.text)
        self.assertEqual(kept.json()["personnel"]["position_id"], term["id"])
        reject_new = self.client.post("/api/subjects", json={"label": "乙", "personnel": {"position_id": term["id"]}})
        self.assertEqual(reject_new.status_code, 409)
        self.assertEqual(self.client.delete(f"/api/personnel/dictionaries/position/{term['id']}").status_code, 409)
        self.assertEqual(self.client.delete(f"/api/personnel/dictionaries/tag/{term['id']}").status_code, 404)

    def test_subject_auto_explicit_code_metadata_and_put_semantics(self):
        person_type = self.client.get("/api/personnel/dictionaries").json()["person_type"][0]
        subject = self._create_subject(code=" ", personnel={"external_code": " EMP-1 ",
                                                               "person_type_id": person_type["id"]})
        self.assertRegex(subject["code"], r"^P-[A-F0-9]{20}$")
        self.assertEqual(subject["personnel"]["external_code"], "EMP-1")
        repeated_ref = self._create_subject(label="另一个", personnel={"external_code": "EMP-1"})
        self.assertNotEqual(subject["id"], repeated_ref["id"])
        preserve = self.client.put(f"/api/subjects/{subject['id']}", json={"label": "改名"})
        self.assertEqual(preserve.json()["personnel"]["person_type_id"], person_type["id"])
        self.assertEqual(self.client.put(f"/api/subjects/{subject['id']}", json={"mode": "object"}).status_code, 422)
        clear = self.client.put(f"/api/subjects/{subject['id']}", json={"personnel": None})
        self.assertIsNone(clear.json()["personnel"]["person_type_id"])
        object_subject = self._create_subject(label="物体", mode="object")
        self.assertIsNone(object_subject["personnel"])
        denied = self.client.put(f"/api/subjects/{object_subject['id']}",
                                 json={"personnel": {"external_code": "x"}})
        self.assertEqual(denied.status_code, 422)
        self.assertEqual(self.client.put(f"/api/subjects/{subject['id']}",
                                         json={"mode": "object", "personnel": None}).status_code, 200)

    def test_auto_code_collision_retries_boundedly(self):
        self._create_subject(code="P-AAAAAAAAAAAAAAAAAAAA")
        with patch("app.services.personnel_service.uuid4", side_effect=[
            SimpleNamespace(hex="A" * 32), SimpleNamespace(hex="B" * 32),
        ]):
            created = self.client.post("/api/subjects", json={"label": "自动编号重试"})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["code"], "P-BBBBBBBBBBBBBBBBBBBB")
        with patch("app.services.personnel_service.uuid4", return_value=SimpleNamespace(hex="A" * 32)) as generate:
            exhausted = self.client.post("/api/subjects", json={"label": "编号冲突上限"})
        self.assertEqual(exhausted.status_code, 503)
        self.assertEqual(generate.call_count, 8)
        self.assertEqual(len(self.client.get("/api/subjects").json()), 2)

    def test_subject_put_explicit_null_is_validation_error_without_mutation(self):
        subject = self._create_subject(label="保留名称", notes="保留说明")
        with self.container.db.read_session() as db:
            audit_before = db.scalar(select(func.count()).select_from(AuditLog))
        for payload in ({"label": None}, {"notes": None}, {"enabled": None}, {"mode": None}):
            response = self.client.put(f"/api/subjects/{subject['id']}", json=payload)
            self.assertEqual(response.status_code, 422, response.text)
        current = self.client.get(f"/api/subjects/{subject['id']}").json()
        self.assertEqual(current["label"], "保留名称")
        self.assertEqual(current["notes"], "保留说明")
        self.assertTrue(current["enabled"])
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(AuditLog)), audit_before)

    def test_subject_filters_combine_hierarchy_all_tags_and_literal_q(self):
        root = self._term("department", "总署")
        child = self._term("department", "开发组", root["id"])
        pt = self._term("person_type", "外聘")
        pos = self._term("position", "主管")
        tag_a = self._term("tag", "项目经理")
        tag_b = self._term("tag", "夜班")
        first = self._create_subject(label="A%_人", code="P-LITERAL", personnel={
            "external_code": "STAFF-9", "person_type_id": pt["id"], "department_id": child["id"],
            "position_id": pos["id"], "tag_ids": [tag_a["id"], tag_b["id"]]})
        self._create_subject(label="对象", mode="object")
        params = {"department_id": root["id"], "include_subdepartments": "true",
                  "person_type_id": pt["id"], "position_id": pos["id"],
                  "tag_id": [tag_a["id"], tag_b["id"]], "q": "%_"}
        result = self.client.get("/api/subjects", params=params)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([item["id"] for item in result.json()], [first["id"]])
        self.assertEqual(self.client.get("/api/subjects", params={"unclassified": "true", "mode": "object"}).json(), [])
        self.assertEqual(self.client.get("/api/subjects", params={"include_subdepartments": "true"}).status_code, 422)
        self.assertEqual(self.client.get("/api/subjects", params={"person_type_id": tag_a["id"]}).status_code, 422)

    def test_duplicate_code_rolls_back_archive_profile_and_audit(self):
        first = self._create_subject(code="FIXED-1")
        with self.container.db.read_session() as db:
            before_audit = db.scalar(select(text("count(*)")).select_from(text("audit_logs")))
        response = self.client.post("/api/subjects", json={"label": "不会残留", "code": "FIXED-1",
                                                            "personnel": {"external_code": "X"}})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(self.client.get("/api/subjects").json()), 1)
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(text("count(*)")).select_from(text("archive_profiles"))), 1)
            self.assertEqual(db.scalar(select(text("count(*)")).select_from(text("archive_subjects"))), 1)
            self.assertEqual(db.scalar(select(text("count(*)")).select_from(text("audit_logs"))), before_audit)

    def test_photo_batch_validation_read_delete_and_archive_cleanup(self):
        subject = self._create_subject()
        good = image_bytes("PNG")
        uploaded = self.client.post(f"/api/subjects/{subject['id']}/photos/batch", files=[
            ("files", ("../safe.png", good, "image/png")),
            ("files", ("bad.png", b"not-image", "image/png")),
        ])
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        self.assertEqual(len(uploaded.json()["accepted"]), 1)
        self.assertEqual(uploaded.json()["errors"], [{
            "filename": "bad.png", "status": 422, "detail": "图片文件损坏或格式无效",
        }])
        photo = uploaded.json()["accepted"][0]
        self.assertEqual(photo["filename"], "safe.png")
        read = self.client.get(f"/api/subjects/{subject['id']}/photos/{photo['id']}")
        self.assertEqual(read.status_code, 200)
        self.assertEqual(read.content, good)
        self.assertEqual(read.headers["cache-control"], "no-store")
        duplicate = self.client.post(f"/api/subjects/{subject['id']}/photos/batch", files=[
            ("files", ("copy.png", good, "image/png")),
            ("files", ("new.png", image_bytes("JPEG", (49, 31)), "image/jpeg")),
        ])
        self.assertEqual(duplicate.status_code, 201, duplicate.text)
        self.assertEqual([item["filename"] for item in duplicate.json()["accepted"]], ["new.png"])
        self.assertEqual(duplicate.json()["errors"], [{
            "filename": "copy.png", "status": 409, "detail": "相同内容的图片已存在",
        }])
        self.assertEqual(self.client.delete(f"/api/subjects/{subject['id']}/photos/{photo['id']}").status_code, 204)
        self.assertEqual(self.client.get(f"/api/subjects/{subject['id']}/photos/{photo['id']}").status_code, 404)
        photo2 = self.client.post(f"/api/subjects/{subject['id']}/photos", files={"file": ("face.jpg", image_bytes())})
        self.assertEqual(photo2.status_code, 201)
        invalid_single = self.client.post(f"/api/subjects/{subject['id']}/photos",
                                          files={"file": ("bad.jpg", b"bad", "image/jpeg")})
        self.assertEqual(invalid_single.status_code, 422)
        self.assertEqual(self.client.delete(f"/api/subjects/{subject['id']}").status_code, 204)
        self.assertEqual(self.client.get("/api/subjects").json(), [])

    def test_photo_write_failure_cleans_temp_files_and_database_rows(self):
        subject = self._create_subject()
        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        with patch("app.services.personnel_service.os.fsync", side_effect=OSError("synthetic disk failure")):
            with self.assertRaisesRegex(OSError, "synthetic disk failure"):
                upload_photos(self.container.db, actor, subject["id"],
                              [("partial.png", image_bytes("PNG"))])
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(ArchivePhoto)), 0)
        root = self.container.settings.data_dir / "personnel_photos" / subject["id"]
        self.assertTrue(root.is_dir())
        self.assertEqual(list(root.iterdir()), [])

    def test_photo_batch_total_byte_limit_rejects_before_database_or_file_changes(self):
        subject = self._create_subject()
        good = image_bytes("PNG")
        with patch("app.controllers.personnel_controller.MAX_PHOTO_BATCH_BYTES", len(good) + 1):
            response = self.client.post(f"/api/subjects/{subject['id']}/photos/batch", files=[
                ("files", ("first.png", good, "image/png")),
                ("files", ("second.png", good, "image/png")),
            ])
        self.assertEqual(response.status_code, 413, response.text)
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(ArchivePhoto)), 0)
        root = self.container.settings.data_dir / "personnel_photos"
        self.assertFalse(root.exists())

        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        with patch("app.services.personnel_service.MAX_PHOTO_BATCH_BYTES", len(good) + 1):
            with self.assertRaisesRegex(HTTPException, "63 MiB"):
                upload_photos(self.container.db, actor, subject["id"], [
                    ("first.png", good), ("second.png", good),
                ])
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(ArchivePhoto)), 0)

    def test_late_photo_batch_write_failure_rolls_back_prior_files_and_rows(self):
        subject = self._create_subject()
        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        real_fsync = os.fsync
        calls = 0

        def fail_second_fsync(fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic second-file failure")
            return real_fsync(fd)

        files = [
            ("first.png", image_bytes("PNG", (48, 32))),
            ("second.png", image_bytes("PNG", (49, 32))),
        ]
        with patch("app.services.personnel_service.os.fsync", side_effect=fail_second_fsync):
            with self.assertRaisesRegex(OSError, "synthetic second-file failure"):
                upload_photos(self.container.db, actor, subject["id"], files)
        self.assertEqual(calls, 2)
        with self.container.db.read_session() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(ArchivePhoto)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(AuditLog)
                                       .where(AuditLog.action == "personnel.photo.add")), 0)
        root = self.container.settings.data_dir / "personnel_photos" / subject["id"]
        self.assertTrue(root.is_dir())
        self.assertEqual(list(root.iterdir()), [])

    def test_rebuild_is_explicitly_unavailable_and_does_not_mutate_revision(self):
        subject = self._create_subject()
        before = subject["revision"]
        response = self.client.post(f"/api/subjects/{subject['id']}/rebuild")
        self.assertEqual(response.status_code, 503)
        after = self.client.get(f"/api/subjects/{subject['id']}").json()
        self.assertEqual(after["revision"], before)
        self.assertEqual(after["jobs"], [])

    def test_concurrent_dictionary_name_is_database_unique(self):
        actor = self.container.security.get_user_by_token(self.client.cookies.get("smuggling_session"))
        payload = {"name": "并发根项", "enabled": True, "parent_id": None}
        def create():
            try:
                create_dictionary(self.container.db, actor, "tag", payload)
                return "ok"
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: create(), range(2)))
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(results.count(409), 1)


if __name__ == "__main__":
    unittest.main()
