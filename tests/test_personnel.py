"""Classification routes and reversible migration on isolated SQLite fixtures."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]


def run_case(name):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import hashlib
    from threading import Barrier
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    data = Path(os.environ["APP_DATA_DIR"]).resolve()
    assert data.name.startswith("linlang-personnel-"), "An isolated data directory is required"
    sys.path.insert(0, str(ROOT))
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from sqlalchemy import func, select
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    from backend.db import (
        Account, Alert, Audit, Login, PersonnelProfile, PersonnelTag, PersonnelTerm,
        Photo, PhotoFeature, Role, Subject, Template, TemplateJob, engine, timestamp, write,
    )
    from backend.cli import migrate
    from backend.main import app
    from backend.security import COOKIE, presets
    from backend.settings import DATA

    assert DATA == data and not (ROOT / ".env").exists()
    data.mkdir(exist_ok=True)
    config = Config(str(ROOT / "alembic.ini"))
    command.upgrade(config, "0003")
    # Seed a legacy archive at the previous schema, with real FK relationships
    # but only inert bytes; no model workers, image decode or network are used.
    with write() as db:
        presets(db)
        db.add_all([
            Subject(id="legacy-face", code="LEGACY-001", label="旧档案", notes="原备注", mode="face",
                    revision=2, active_revision=2),
            Subject(id="legacy-object", code="OLD-OBJ", label="旧物体", mode="object"),
        ])
        db.flush()
        db.add_all([
            Photo(id="legacy-photo", subject_id="legacy-face", filename="fixture.jpg", digest="fixture",
                  path="photos/fixture.jpg"),
            Template(subject_id="legacy-face", revision=2, vectors=[[1.0, 0.0]]),
            TemplateJob(id="legacy-job", subject_id="legacy-face", revision=2, state="done", mode="face"),
            Alert(id="legacy-alert", subject_id="legacy-face", code="LEGACY-001", label="历史姓名",
                  camera_id="fixture", mode="face", score=0.9, revision=2, path="alerts/fixture.jpg"),
        ])
        db.flush()
        db.add(PhotoFeature(photo_id="legacy-photo", pipeline="fixture", vector=[1.0, 0.0]))
    (data / "photos").mkdir()
    (data / "photos/fixture.jpg").write_bytes(b"inert-photo-fixture")
    (data / "alerts").mkdir()
    (data / "alerts/fixture.jpg").write_bytes(b"inert-alert-fixture")
    with engine.connect() as connection:
        core_schema = dict(connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name <> 'alembic_version'").all())
    migrate()
    tokens = {user: char * 43 for user, char in (
        ("admin", "A"), ("writer", "B"), ("reader", "C"), ("account-only", "D"), ("custom-manager", "E"),
    )}
    role_map = {"admin": "administrator", "writer": "fixture-writer", "reader": "operator",
                "account-only": "fixture-account", "custom-manager": "fixture-manager"}
    with write() as db:
        for role_id, permissions in [
            ("fixture-writer", ["subjects.read", "subjects.write"]),
            ("fixture-account", ["accounts.manage"]),
            ("fixture-manager", ["subjects.read", "subjects.write", "accounts.manage"]),
        ]:
            db.add(Role(id=role_id, name=role_id, permissions=permissions))
        db.flush()
        for user in tokens:
            db.add(Account(id=user, username=user, role_id=role_map[user], password="unused-fixture-hash"))
        db.flush()
        for user, token in tokens.items():
            db.add(Login(id=hashlib.sha256(token.encode()).hexdigest(), account_id=user,
                         expires_at=timestamp() + 3600))

    runtime = SimpleNamespace(jobs_changed=asyncio.Event(), invalidate_gallery=Mock())
    app.state.runtime = runtime

    def client(user="admin"):
        # Deliberately never enter the app lifespan / GPU runtime.
        return TestClient(app, headers={"Origin": "http://testserver"},
                          cookies={COOKIE: tokens[user]} if user else {})

    clients = {user: client(user) for user in tokens}
    admin = clients["admin"]
    base = "/api/personnel/dictionaries"

    def request(method, path, *, status=200, user="admin", **kwargs):
        response = (clients[user] if user else client(None)).request(method, path, **kwargs)
        assert response.status_code == status, (method, path, response.status_code, response.text)
        return response.json() if response.content else None

    def term(kind, name, **kwargs):
        return request("POST", f"{base}/{kind}", status=201, json={"name": name, **kwargs})

    def change(item, **kwargs):
        return request("PUT", f"{base}/{item['kind']}/{item['id']}",
                       json={"name": item["name"], "enabled": item["enabled"], "parent_id": item["parent_id"], **kwargs})

    def create(**kwargs):
        return request("POST", "/api/subjects", status=201, json={"label": "测试姓名", **kwargs})

    def edit(subject_id="legacy-face", **kwargs):
        return request("PUT", f"/api/subjects/{subject_id}", json={"label": "新姓名", **kwargs})

    def detail(subject_id="legacy-face"):
        return request("GET", f"/api/subjects/{subject_id}")

    def query(**kwargs):
        return {row["id"] for row in request("GET", "/api/subjects", params=kwargs)}

    def count(model):
        with Session(engine) as db:
            return db.scalar(select(func.count()).select_from(model))

    def legacy_intact():
        with Session(engine) as db:
            subject = db.get(Subject, "legacy-face")
            assert (subject.id, subject.code, subject.revision, subject.active_revision) == ("legacy-face", "LEGACY-001", 2, 2)
            assert db.get(Photo, "legacy-photo").subject_id == subject.id
            assert db.get(PhotoFeature, ("legacy-photo", "fixture")).vector == [1.0, 0.0]
            assert db.get(Template, (subject.id, 2)).vectors == [[1.0, 0.0]]
            assert db.get(TemplateJob, "legacy-job").state == "done"
            alert = db.get(Alert, "legacy-alert")
            assert (alert.subject_id, alert.code, alert.label, alert.path) == (
                "legacy-face", "LEGACY-001", "历史姓名", "alerts/fixture.jpg")

    def contract_legacy():
        legacy = detail()
        assert (legacy["code"], legacy["label"], legacy["notes"]) == ("LEGACY-001", "旧档案", "原备注")
        assert legacy["personnel"]["tag_ids"] == []
        assert all(legacy["personnel"][key] is None for key in (
            "external_code", "person_type_id", "department_id", "position_id", "person_type", "department", "position"))
        assert detail("legacy-object")["personnel"] is None
        assert count(PersonnelProfile) == 0
        generated = [create(**values) for values in ({}, {"code": None}, {"code": "  "})]
        assert len({p["code"] for p in generated}) == 3
        assert all(p["code"].startswith("P-") and len(p["code"]) == 22 for p in generated)
        assert create(mode="object")["code"].startswith("O-")
        manual = create(code="MANUAL-1")
        assert manual["code"] == "MANUAL-1"
        request("POST", "/api/subjects", status=409, json={"code": "MANUAL-1", "label": "重复"})
        for values in ({"code": "bad/code", "label": "姓名"}, {"label": " "}):
            request("POST", "/api/subjects", status=422, json=values)
        legacy_intact()

    def profile_lifecycle():
        department = term("department", "开发组")
        position = term("position", "项目经理")
        tag = term("tag", "主管")
        fields = {"person_type_id": "person_type_internal", "department_id": department["id"],
                  "position_id": position["id"], "tag_ids": [tag["id"]], "external_code": "  EMP-9  "}
        result = edit(personnel=fields)
        view = result["personnel"]
        assert view["external_code"] == "EMP-9" and view["department"]["name"] == "开发组"
        assert view["position"]["id"] == position["id"] and view["tags"][0]["id"] == tag["id"]
        assert detail()["personnel"] == view
        assert next(row for row in request("GET", "/api/subjects") if row["id"] == "legacy-face")["personnel"] == view
        assert edit(notes="仅改备注")["personnel"] == view
        changed = change(department, name="研发组")
        assert changed["id"] == department["id"]
        assert detail()["personnel"]["department"]["name"] == "研发组"
        legacy_intact()
        other = create(personnel=fields)
        assert other["personnel"]["external_code"] == "EMP-9"  # External numbers need not be globally unique.
        replaced = edit(personnel={"external_code": "ONLY"})["personnel"]
        assert replaced["external_code"] == "ONLY" and replaced["department_id"] is None and replaced["tag_ids"] == []
        cleared = edit(personnel=None)["personnel"]
        assert cleared["external_code"] is None and cleared["tags"] == []
        with Session(engine) as db:
            assert db.get(PersonnelProfile, "legacy-face") is None

    def permissions():
        for user, status in ((None, 401), ("account-only", 403), ("reader", 200), ("writer", 200)):
            request("GET", base, status=status, user=user)
        for user in ("reader", "writer", "account-only"):
            request("POST", f"{base}/tag", status=403, user=user, json={"name": "不能新增"})
        item = request("POST", f"{base}/position", status=201, user="custom-manager", json={"name": "管理员岗位"})
        result = request("POST", "/api/subjects", status=201, user="writer",
                         json={"label": "岗位不授角色", "personnel": {"position_id": item["id"]}})
        assert result["personnel"]["position_id"] == item["id"]
        me = request("GET", "/api/me", user="writer")
        assert "accounts.manage" not in me["permissions"] and me["role_id"] == "fixture-writer"
        request("PUT", f"{base}/position/{item['id']}", status=403, user="writer", json={"name": "不允许"})
        request("DELETE", f"{base}/position/{item['id']}", status=403, user="writer")
        request("PUT", "/api/subjects/legacy-face", status=403, user="reader", json={"label": "只读"})
        request("POST", "/api/subjects", status=401, user=None, json={"label": "未登录"})

    def dictionary_lifecycle():
        assert {t["name"] for t in request("GET", base)["person_type"]} == {"编内", "编外", "临时来访", "其他"}
        root = term("department", "开发部")
        child = term("department", "小组", parent_id=root["id"])
        other = term("department", "其他部门")
        term("department", "小组", parent_id=other["id"])
        tag = term("tag", "VIP")
        request("POST", f"{base}/tag", status=409, json={"name": " vip "})
        term("position", "VIP")
        term("tag", "é")
        request("POST", f"{base}/tag", status=409, json={"name": "e\u0301"})
        for data in ({"name": "新", "parent_id": root["id"]}, {"name": "新", "kind": "tag"}, {"name": "\u0001"}):
            request("POST", f"{base}/position", status=422, json=data)
        for parent in (root["id"], child["id"]):
            request("PUT", f"{base}/department/{root['id']}", status=422, json={"name": root["name"], "parent_id": parent})
        for parent in (tag["id"], "not-found"):
            request("POST", f"{base}/department", status=422, json={"name": "无效上级", "parent_id": parent})
        request("DELETE", f"{base}/department/{root['id']}", status=409)
        edit(personnel={"department_id": child["id"], "tag_ids": [tag["id"]]})
        for kind, key in (("department", child["id"]), ("tag", tag["id"])):
            request("DELETE", f"{base}/{kind}/{key}", status=409)
        request("DELETE", f"{base}/position/{tag['id']}", status=404)
        unused = term("tag", "可删除")
        request("DELETE", f"{base}/tag/{unused['id']}", status=204)
        request("DELETE", f"{base}/tag/{unused['id']}", status=404)
        with Session(engine) as db:
            actions = {(r.action, r.target) for r in db.scalars(select(Audit))}
        assert ("personnel.dictionary.create", unused["id"]) in actions
        assert ("personnel.dictionary.delete", unused["id"]) in actions

    def disabled_terms():
        root = term("department", "根部门")
        child = term("department", "子部门", parent_id=root["id"])
        tag = term("tag", "临时标签")
        fields = {"person_type_id": "person_type_internal", "department_id": child["id"], "tag_ids": [tag["id"]]}
        edit(personnel=fields)
        person_type = next(t for t in request("GET", base)["person_type"] if t["id"] == "person_type_internal")
        for item in (person_type, root, tag):
            change(item, enabled=False)
        unchanged = edit(personnel=fields)["personnel"]
        assert not unchanged["person_type"]["selectable"] and not unchanged["department"]["selectable"]
        assert not unchanged["tags"][0]["selectable"]
        for data in ({"person_type_id": person_type["id"]}, {"department_id": child["id"]}, {"tag_ids": [tag["id"]]}):
            request("POST", "/api/subjects", status=409, json={"label": "不能分配", "personnel": data})
        assert "legacy-face" in query(department_id=child["id"])
        change(root, enabled=True)
        assert detail()["personnel"]["department"]["selectable"]
        edit(personnel=None)
        request("PUT", "/api/subjects/legacy-face", status=409, json={"label": "不能重分配", "personnel": fields})
        request("POST", "/api/subjects", status=422, json={"label": "错类", "personnel": {"position_id": tag["id"]}})

    def filters():
        root = term("department", "开发部")
        child = term("department", "开发组", parent_id=root["id"])
        position = term("position", "项目经理")
        first, second = term("tag", "主管"), term("tag", "项目A")
        all_fields = {"person_type_id": "person_type_internal", "department_id": child["id"],
                      "position_id": position["id"], "tag_ids": [first["id"], second["id"]], "external_code": "EMP_9%"}
        selected = create(label="Developer", code="DEV-42", personnel=all_fields)
        parent_person = create(label="Parent", personnel={"department_id": root["id"], "tag_ids": [first["id"]]})
        disabled = create(label="Disabled", enabled=False, personnel={"person_type_id": "person_type_external"})
        external_only = create(personnel={"external_code": "No classification"})
        assert query(department_id=root["id"]) == {parent_person["id"]}
        assert query(department_id=root["id"], include_subdepartments=True) == {parent_person["id"], selected["id"]}
        assert query(person_type_id="person_type_internal", department_id=child["id"], position_id=position["id"],
                     tag_id=[first["id"], second["id"]], enabled=True, mode="face") == {selected["id"]}
        assert query(tag_id=[first["id"], second["id"]]) == {selected["id"]}
        assert query(enabled=False) == {disabled["id"]}
        for text in (" developer ", "dev-42", "emp_9%", "_"):
            assert query(q=text) == {selected["id"]}, text
        assert query(q="%") == {selected["id"]}  # SQL wildcards are literals.
        assert query(unclassified=True) == {"legacy-face", external_only["id"]}
        assert query(unclassified=False) == {selected["id"], parent_person["id"], disabled["id"]}
        assert query(mode="object", unclassified=True) == set()
        for params in ({"department_id": "missing"}, {"position_id": first["id"]},
                       {"include_subdepartments": True}, {"tag_id": [first["id"], first["id"]]}):
            request("GET", "/api/subjects", status=422, params=params)

    def mode_separation():
        for values in ({"person_type_id": "person_type_internal"}, {"external_code": "object-must-not-have"}):
            request("POST", "/api/subjects", status=422, json={"label": "物体", "mode": "object", "personnel": values})
        obj = create(mode="object", personnel={})
        assert obj["personnel"] is None
        fields = {"person_type_id": "person_type_internal"}
        edit(personnel=fields)
        request("PUT", "/api/subjects/legacy-face", status=422, json={"label": "不应改变", "mode": "object"})
        assert detail()["mode"] == "face" and detail()["personnel"]["person_type_id"] == "person_type_internal"
        changed = edit(mode="object", personnel=None)
        assert changed["personnel"] is None and changed["mode"] == "object" and changed["code"] == "LEGACY-001"
        assert detail()["jobs"][0]["mode"] == "object"
        back = edit(mode="face")
        assert back["mode"] == "face" and back["personnel"]["person_type_id"] is None
        assert runtime.jobs_changed.is_set()

    def deletion_cleanup():
        tag = term("tag", "关联标签")
        edit(personnel={"person_type_id": "person_type_internal", "tag_ids": [tag["id"]]})
        request("DELETE", "/api/subjects/legacy-face", status=204)
        assert count(PersonnelProfile) == count(PersonnelTag) == 0
        with Session(engine) as db:
            assert db.get(Subject, "legacy-object") is not None
            assert db.get(Photo, "legacy-photo") is None and db.get(Template, ("legacy-face", 2)) is None
            alert = db.get(Alert, "legacy-alert")
            assert (alert.subject_id, alert.code, alert.label) == (None, "LEGACY-001", "历史姓名")
            assert db.get(PersonnelTerm, tag["id"]) is not None
        assert not (data / "photos/fixture.jpg").exists() and (data / "alerts/fixture.jpg").exists()
        request("DELETE", f"{base}/tag/{tag['id']}", status=204)

    def concurrent_codes():
        barrier = Barrier(6)

        def add(index):
            barrier.wait(timeout=15)
            local = client()
            try:
                response = local.post("/api/subjects", json={"label": f"并发人员{index}"})
                assert response.status_code == 201, response.text
                return response.json()
            finally:
                local.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(add, range(18)))
        assert len({r["id"] for r in results}) == len({r["code"] for r in results}) == 18
        assert count(Subject) == 20

    def dictionary_sqlite_uniqueness():
        parent = term("department", "约束父部门")
        for index, parent_id in enumerate((None, parent["id"])):
            current = term("department", "Scoped Name", parent_id=parent_id)
            before_terms, before_audit = count(PersonnelTerm), count(Audit)
            # Bypass the HTTP handler: a real SQLite expression index must
            # reject the duplicate even when the scope's parent is NULL.
            try:
                with write() as db:
                    db.add(PersonnelTerm(id=f"duplicate-scope-{index}", kind="department",
                                         name="SCOPED NAME", name_key="scoped name", parent_id=parent_id))
                    db.flush()
            except IntegrityError:
                pass
            else:
                raise AssertionError("SQLite did not enforce scoped dictionary uniqueness")
            failure = request("POST", f"{base}/department", status=409,
                              json={"name": " scoped name ", "parent_id": parent_id})
            assert failure == {"detail": "同类别同上级的分类名称已存在"}
            assert (count(PersonnelTerm), count(Audit)) == (before_terms, before_audit)
            other = term("department", "Distinct Name", parent_id=parent_id)
            request("PUT", f"{base}/department/{other['id']}", status=409,
                    json={"name": "SCOPED NAME", "parent_id": parent_id})
            with Session(engine) as db:
                assert db.get(PersonnelTerm, current["id"]).name == "Scoped Name"
                assert db.get(PersonnelTerm, other["id"]).name == "Distinct Name"
        with engine.connect() as connection:
            definition = connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_personnel_term_name'").scalar()
            assert "coalesce(parent_id, '')" in definition.lower()
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []

    def concurrent_dictionary_names():
        parent = term("department", "并发父部门")
        for parent_id in (None, parent["id"]):
            barrier = Barrier(6)
            before_terms, before_audit = count(PersonnelTerm), count(Audit)

            def add(index):
                local = client()
                try:
                    barrier.wait(timeout=15)
                    response = local.post(f"{base}/department", json={
                        "name": ("Race-Name", " RACE-NAME ", "race-name")[index % 3], "parent_id": parent_id,
                    })
                    return response.status_code, response.json()
                finally:
                    local.close()

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(add, range(6)))
            assert sorted(status for status, _ in results) == [201, 409, 409, 409, 409, 409], results
            assert all(body == {"detail": "同类别同上级的分类名称已存在"}
                       for status, body in results if status == 409)
            assert (count(PersonnelTerm), count(Audit)) == (before_terms + 1, before_audit + 1)
            with Session(engine) as db:
                assert db.scalar(select(func.count()).select_from(PersonnelTerm).where(
                    PersonnelTerm.kind == "department", PersonnelTerm.parent_id == parent_id,
                    PersonnelTerm.name_key == "race-name")) == 1

    def duplicate_code_rollback_and_reference_numbers():
        tag = term("tag", "编号回滚标签")
        edit(personnel={"external_code": "LEGACY-REF", "person_type_id": "person_type_internal", "tag_ids": [tag["id"]]})
        tables = ("subjects", "personnel_profiles", "personnel_tags", "photos", "photo_features",
                  "template_jobs", "templates", "alerts", "audit")

        def snapshot():
            with engine.connect() as connection:
                return {table: connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY 1, 2").all()
                        for table in tables}

        before = snapshot()
        for _ in range(2):
            failure = request("POST", "/api/subjects", status=409, json={
                "code": "LEGACY-001", "label": "不能覆盖旧档案", "personnel": {
                    "external_code": "REF-SHARED", "person_type_id": "person_type_external", "tag_ids": [tag["id"]],
                },
            })
            assert failure == {"detail": "档案编号已存在"} and snapshot() == before
        legacy_intact()
        first = create(label="同参考号甲", personnel={"external_code": "REF-SHARED"})
        second = create(label="同参考号乙", personnel={"external_code": "REF-SHARED"})
        assert first["id"] != second["id"] and first["code"] != second["code"]
        assert query(q="REF-SHARED") == {first["id"], second["id"]}
        saved_second = detail(second["id"])
        edit(first["id"], label="只按内部ID更新甲")
        assert detail(second["id"]) == saved_second
        request("GET", "/api/subjects/REF-SHARED", status=404)
        request("PUT", "/api/subjects/REF-SHARED", status=404, json={"label": "不能按工号更新"})
        assert detail(second["id"]) == saved_second
        legacy_intact()

    def collisions_and_input():
        create(code="P-" + "A" * 20)
        before = count(Subject)
        with patch("backend.personnel.identifier", return_value="a" * 32):
            failure = request("POST", "/api/subjects", status=503, json={"label": "碰撞"})
        assert failure == {"detail": "暂时无法生成档案编号，请重试"} and count(Subject) == before
        with patch("backend.personnel.identifier", side_effect=["a" * 32, "b" * 32]):
            assert create()["code"] == "P-" + "B" * 20
        tag = term("tag", "验证")
        for values in ({"tag_ids": [tag["id"], tag["id"]]}, {"unknown": "wrong"}, {"tag_ids": ["x"] * 21},
                       {"person_type_id": "unknown"}, {"external_code": "x" * 81}):
            request("POST", "/api/subjects", status=422, json={"label": "无效", "personnel": values})
        assert create(personnel={"external_code": "  "})["personnel"]["external_code"] is None

    def migration_roundtrip():
        root = term("department", "一级")
        child = term("department", "二级", parent_id=root["id"])
        leaf = term("department", "三级", parent_id=child["id"])
        term("department", "二级", parent_id=leaf["id"])
        tag = term("tag", "迁移标签")
        edit(personnel={"department_id": leaf["id"], "tag_ids": [tag["id"]]})
        generated = create()
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == "0004"
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            after = dict(connection.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type='table'").all())
            assert all(after[key] == value for key, value in core_schema.items())
        command.downgrade(config, "0003")
        legacy_intact()
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert connection.exec_driver_sql("PRAGMA integrity_check").scalar() == "ok"
            assert connection.exec_driver_sql("SELECT code FROM subjects WHERE id=?", (generated["id"],)).scalar() == generated["code"]
            names = set(connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'").scalars())
            assert not names.intersection({"personnel_terms", "personnel_profiles", "personnel_tags"})
        command.upgrade(config, "head")
        assert count(PersonnelTerm) == 4 and count(PersonnelProfile) == count(PersonnelTag) == 0
        assert detail()["personnel"]["department_id"] is None
        legacy_intact()

    def failed_writes_atomic():
        tag = term("tag", "原标签")
        edit(personnel={"tag_ids": [tag["id"]], "external_code": "KEEP"})
        before = detail()
        audit_count = count(Audit)
        runtime.invalidate_gallery.reset_mock()
        request("PUT", "/api/subjects/legacy-face", status=422, json={
            "label": "不能落库", "personnel": {"tag_ids": ["missing"], "person_type_id": "person_type_external"},
        })
        assert detail() == before and count(Audit) == audit_count and not runtime.invalidate_gallery.called
        with Session(engine) as db:
            try:
                db.delete(db.get(PersonnelTerm, tag["id"]))
                db.commit()
            except IntegrityError:
                db.rollback()
            else:
                raise AssertionError("Referenced dictionary deletion must be rejected by SQLite")
        assert detail()["personnel"]["tag_ids"] == [tag["id"]]
        legacy_intact()

    try:
        locals()[name]()
    finally:
        for value in clients.values():
            value.close()
        engine.dispose()


class PersonnelTests(unittest.TestCase):
    def check_case(self, name):
        with TemporaryDirectory(prefix="linlang-personnel-") as directory:
            env = {**os.environ, "APP_DATA_DIR": directory, "APP_ORIGINS": "http://testserver",
                   "APP_PUBLIC_MODE": "0", "VISION_DEVICE": "cpu", "APP_MODEL_DIR": str(Path(directory) / "models"),
                   "OPENAI_API_KEY": "", "OPENAI_MODEL": "", "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--case", name],
                                    cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_legacy_contract_and_default_identifiers(self): self.check_case("contract_legacy")
    def test_create_replace_preserve_clear_and_rename_metadata(self): self.check_case("profile_lifecycle")
    def test_granular_permissions_and_no_auth_escalation(self): self.check_case("permissions")
    def test_dictionary_names_hierarchy_references_and_audit(self): self.check_case("dictionary_lifecycle")
    def test_disabled_references_remain_but_cannot_be_newly_assigned(self): self.check_case("disabled_terms")
    def test_combined_filters_descendants_all_tags_and_literal_search(self): self.check_case("filters")
    def test_objects_cannot_acquire_personnel_metadata(self): self.check_case("mode_separation")
    def test_subject_delete_cascades_metadata_and_preserves_alert_snapshots(self): self.check_case("deletion_cleanup")
    def test_parallel_auto_codes_are_unique(self): self.check_case("concurrent_codes")
    def test_dictionary_sqlite_uniqueness_at_root_and_parent(self): self.check_case("dictionary_sqlite_uniqueness")
    def test_parallel_dictionary_names_are_rejected_at_root_and_parent(self): self.check_case("concurrent_dictionary_names")
    def test_duplicate_explicit_code_rolls_back_and_reference_numbers_do_not_locate(self): self.check_case("duplicate_code_rollback_and_reference_numbers")
    def test_identifier_collisions_and_invalid_payloads_fail_cleanly(self): self.check_case("collisions_and_input")
    def test_upgrade_downgrade_preserves_legacy_schema_and_relationships(self): self.check_case("migration_roundtrip")
    def test_invalid_edits_are_atomic_and_database_references_are_enforced(self): self.check_case("failed_writes_atomic")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--case":
        run_case(sys.argv[2])
    else:
        unittest.main()
