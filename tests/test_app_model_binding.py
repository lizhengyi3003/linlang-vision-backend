from __future__ import annotations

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
from app.models.entities import AuditLog, Base, ModelVersion, ScreeningTask, User
from app.services.admin_service import AdminService
from app.services.vision_service import VisionService


@dataclass
class TempSettings:
    data_dir: Path
    db_path: Path
    yolo11n_weights: Path
    yolo11l_weights: Path
    yunet_model: Path
    vision_device: str = "cpu"
    target_label: str = "周sir"

    def ensure_dirs(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)


class ModelBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.settings = TempSettings(root / "data", root / "data/app.sqlite3", root / "n.marker",
                                     root / "l.marker", root / "yunet.not-loaded")
        self.db = DatabaseManager(self.settings)
        Base.metadata.create_all(self.db.engine)
        with self.db.session() as session:
            user = User(username="binding-admin", role="admin", enabled=True, password_hash="unused")
            session.add(user)
            session.flush()
            self.actor = SimpleNamespace(id=user.id, username=user.username)
        # A marker is deliberately NOT a serialized model. Never load or predict with it.
        self.old_n = self.add_version("n-old", "YOLO11n", "lan_camera,flow", True, created_at=1)
        self.old_l = self.add_version("l-old", "YOLO11l", "static_image,video_file", True, created_at=2)
        self.new_n = self.add_version("n-new", "YOLO11n", created_at=3)
        self.new_l = self.add_version("l-new", "YOLO11l", created_at=4)
        self.vision = VisionService(self.settings, self.db)
        self.seen_predictions = []

        def fake_detector(frame, tier, version):
            self.seen_predictions.append((tier, version))
            return []

        self.vision.set_test_detectors(yolo_detector=fake_detector)
        self.service = AdminService(self.settings, self.db, None, None, None, self.vision)
        self.no_real_loader = patch("app.services.vision_service.YOLO", side_effect=AssertionError("real model loading forbidden"))
        self.no_real_loader.start()

    def tearDown(self) -> None:
        self.no_real_loader.stop()
        self.db.dispose()
        self.tempdir.cleanup()

    def add_version(self, name, tier, modes="", active=False, *, created_at=1):
        marker = self.settings.data_dir / f"{name}.marker"
        marker.write_bytes(b"synthetic non-model marker")
        with self.db.session() as session:
            row = ModelVersion(tier=tier, version_name=name, file_path=str(marker), active_modes=modes,
                               is_active=active, created_at=created_at)
            session.add(row)
            session.flush()
            return row.id

    def version_path(self, version_id):
        with self.db.read_session() as session:
            return Path(session.get(ModelVersion, version_id).file_path)

    def mapping(self):
        return {mode: self.vision.resolve_active_model(mode).version_name for mode in self.vision.DEFAULT_MODE_TIER}

    def snapshot(self):
        with self.db.read_session() as session:
            models = [(r.id, r.tier, r.file_path, r.active_modes, r.is_active) for r in
                      session.scalars(select(ModelVersion).order_by(ModelVersion.id)).all()]
            audits = [(r.id, r.action, r.target, r.detail_json) for r in
                      session.scalars(select(AuditLog).order_by(AuditLog.id)).all()]
            tasks = [(r.id, r.model_tier, r.model_version, r.status) for r in
                     session.scalars(select(ScreeningTask).order_by(ScreeningTask.id)).all()]
        return models, audits, tasks

    def assert_list_matches_resolution(self):
        listing = self.service.list_model_versions()
        owners = {}
        for row in listing:
            self.assertEqual(row["is_active"], bool(row["active_modes"]))
            for mode in row["active_modes"]:
                self.assertEqual(self.vision.DEFAULT_MODE_TIER[mode], row["tier"])
                self.assertNotIn(mode, owners)
                owners[mode] = row["version_name"]
        self.assertEqual(owners, self.mapping())

    def test_n_partial_switch_preserves_camera_binding(self):
        before = self.mapping()
        result = self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        self.assertEqual(self.mapping(), {**before, "flow": "n-new"})
        self.assertEqual(result["modes"]["lan_camera"]["version_name"], "n-old")
        self.assert_list_matches_resolution()

    def test_l_partial_switch_preserves_static_binding(self):
        before = self.mapping()
        self.service.activate_model_version(self.actor, self.new_l, modes=["video_file"])
        self.assertEqual(self.mapping(), {**before, "video_file": "l-new"})
        self.assert_list_matches_resolution()

    def test_repeat_binding_and_target_union_preserve_other_modes(self):
        self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        expected = self.mapping()
        self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        self.assertEqual(self.mapping(), expected)
        self.service.activate_model_version(self.actor, self.new_n, modes=["lan_camera"])
        self.assertEqual(self.mapping()["flow"], "n-new")
        self.assertEqual(self.mapping()["lan_camera"], "n-new")
        self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        self.assertEqual(self.mapping()["lan_camera"], "n-new")
        self.assert_list_matches_resolution()

    def test_omitted_modes_switch_entire_tier_and_keep_other_tier(self):
        before = self.mapping()
        self.service.activate_model_version(self.actor, self.new_n)
        self.assertEqual(self.mapping(), {**before, "flow": "n-new", "lan_camera": "n-new"})
        self.service.activate_model_version(self.actor, self.new_l)
        self.assertEqual(self.mapping(), {"flow": "n-new", "lan_camera": "n-new",
                                          "static_image": "l-new", "video_file": "l-new"})
        self.assert_list_matches_resolution()

    def test_explicit_empty_cross_tier_mixed_and_bad_types_are_rejected_atomically(self):
        cases = (
            (self.new_n, []), (self.new_l, []),
            (self.new_n, ["static_image"]), (self.new_n, ["flow", "video_file"]),
            (self.new_l, ["lan_camera"]), (self.new_l, ["video_file", "no-such-mode"]),
            (self.new_l, [None]), (self.new_n, "flow"), (self.new_n, [True]),
            (self.new_l, ["video_file", []]),
        )
        for version_id, modes in cases:
            with self.subTest(version_id=version_id, modes=modes):
                before = self.snapshot()
                mapping = self.mapping()
                with self.assertRaises(ValueError):
                    self.service.activate_model_version(self.actor, version_id, modes=modes)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.mapping(), mapping)

    def test_missing_empty_directory_and_missing_version_preserve_bindings(self):
        path = self.version_path(self.new_n)
        for state in ("missing", "empty", "directory"):
            with self.subTest(state=state):
                if path.is_file(): path.unlink()
                if state == "empty": path.write_bytes(b"")
                if state == "directory": path.mkdir()
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.mapping()["flow"], "n-old")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.service.activate_model_version(self.actor, "nonexistent-version", modes=["flow"])
        self.assertEqual(self.snapshot(), before)

    def test_unavailable_loader_and_preparation_failure_preserve_old_state(self):
        for stage in ("unavailable", "prepare"):
            with self.subTest(stage=stage):
                self.vision.set_test_detectors()
                old_cached = object()
                self.vision._yolo_cache[str(self.version_path(self.old_n))] = old_cached
                before = self.snapshot()
                with patch("app.services.vision_service.YOLO", None if stage == "unavailable" else object()):
                    with patch.object(self.vision, "_load_yolo", side_effect=RuntimeError("synthetic preparation failure")) as loader:
                        with self.assertRaises(ValueError):
                            self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
                        self.assertEqual(loader.call_count, 0 if stage == "unavailable" else 1)
                self.assertEqual(self.snapshot(), before)
                self.assertIs(self.vision._yolo_cache[str(self.version_path(self.old_n))], old_cached)
                self.assertEqual(self.mapping()["flow"], "n-old")

    def test_successful_prepare_occurs_before_binding_and_does_not_evict_old_cache(self):
        self.vision.set_test_detectors()
        old_cached = object()
        self.vision._yolo_cache[str(self.version_path(self.old_n))] = old_cached
        before = self.mapping()

        def prepared(path):
            self.assertEqual(path, str(self.version_path(self.new_n)))
            self.assertEqual(self.mapping(), before)
            return object()

        with patch.object(self.vision, "_load_yolo", side_effect=prepared) as loader:
            self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        loader.assert_called_once()
        self.assertIs(self.vision._yolo_cache[str(self.version_path(self.old_n))], old_cached)
        self.assertEqual(self.mapping()["flow"], "n-new")

    def test_audit_failure_rolls_back_mapping_without_evicting_running_model(self):
        old_cached = object()
        self.vision._yolo_cache[str(self.version_path(self.old_n))] = old_cached
        before = self.snapshot()
        before_mapping = self.mapping()
        with patch.object(self.db, "record_audit", side_effect=RuntimeError("synthetic audit failure")):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.mapping(), before_mapping)
        self.assertIs(self.vision._yolo_cache[str(self.version_path(self.old_n))], old_cached)

    def test_inflight_model_snapshot_and_historical_task_do_not_switch(self):
        in_flight = self.vision.resolve_active_model("flow")
        with self.db.session() as session:
            task = ScreeningTask(task_type="camera_flow_alert", operator_id=self.actor.id,
                                 operator_name=self.actor.username, model_tier=in_flight.tier,
                                 model_version=in_flight.version_name, status="running")
            session.add(task)
        self.service.activate_model_version(self.actor, self.new_n, modes=["flow"])
        _, same_info = self.vision.detect_suspect(np.zeros((2, 2, 3), dtype=np.uint8), mode="flow", model_info=in_flight)
        self.assertIs(same_info, in_flight)
        self.assertEqual(self.seen_predictions[-1], ("YOLO11n", "n-old"))
        self.assertEqual(self.vision.resolve_active_model("flow").version_name, "n-new")
        self.assertEqual(self.snapshot()[2][0][2], "n-old")

    def test_unbound_mode_never_falls_back_to_another_active_version(self):
        with self.db.session() as session:
            session.get(ModelVersion, self.old_n).active_modes = "flow"
        missing = self.vision.resolve_active_model("lan_camera")
        self.assertFalse(missing.ready)
        self.assertTrue(missing.reason)
        self.assertNotEqual(missing.version_name, "n-old")
        self.assertEqual(self.vision.resolve_active_model("flow").version_name, "n-old")

    def test_resolver_and_list_ignore_inactive_or_cross_tier_claims(self):
        with self.db.session() as session:
            session.get(ModelVersion, self.old_l).active_modes += ",flow"
            session.get(ModelVersion, self.new_n).active_modes = "lan_camera"
        self.assert_list_matches_resolution()
        rows = {row["id"]: row for row in self.service.list_model_versions()}
        self.assertEqual(rows[self.new_n]["active_modes"], [])
        self.assertNotIn("flow", rows[self.old_l]["active_modes"])

    def test_duplicate_owners_and_unknown_modes_fail_closed(self):
        with self.db.session() as session:
            row = session.get(ModelVersion, self.new_n)
            row.is_active = True
            row.active_modes = "flow"
        self.assertFalse(self.vision.resolve_active_model("flow").ready)
        self.assertEqual(self.vision.resolve_active_model("lan_camera").version_name, "n-old")
        self.assertTrue(all("flow" not in row["active_modes"] for row in self.service.list_model_versions()))
        for mode in ("not-a-mode", "", None):
            with self.subTest(mode=mode):
                with self.assertRaises(ValueError):
                    self.vision.resolve_active_model(mode)

    def test_repeated_mode_values_have_one_effective_binding(self):
        self.service.activate_model_version(self.actor, self.new_n, modes=["flow", "flow"])
        rows = {row["id"]: row for row in self.service.list_model_versions()}
        self.assertEqual(rows[self.new_n]["active_modes"], ["flow"])
        self.assertEqual(rows[self.old_n]["active_modes"], ["lan_camera"])
        self.assert_list_matches_resolution()

    def test_two_concurrent_partial_switches_preserve_each_other(self):
        another_n = self.add_version("n-second", "YOLO11n", created_at=5)
        barrier = threading.Barrier(2)
        errors = []

        def activate(version, mode):
            try:
                barrier.wait(timeout=3)
                self.service.activate_model_version(self.actor, version, modes=[mode])
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=activate, args=(self.new_n, "flow")),
                   threading.Thread(target=activate, args=(another_n, "lan_camera"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.mapping()["flow"], "n-new")
        self.assertEqual(self.mapping()["lan_camera"], "n-second")
        self.assert_list_matches_resolution()


if __name__ == "__main__":
    unittest.main()
