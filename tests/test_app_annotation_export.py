from __future__ import annotations

import io
import json
import math
import tempfile
import unittest
import zipfile
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from sqlalchemy import select

from app.models.database import DatabaseManager
from app.models.entities import AnnotationSample, AuditLog, Base, ScreeningItem, ScreeningTask, User
from app.services.admin_service import AdminService


@dataclass
class TempSettings:
    data_dir: Path
    db_path: Path
    exports_dir: Path
    target_label: str = "周sir"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)


def image_bytes(size: tuple[int, int] = (100, 50), color: tuple[int, int, int] = (25, 80, 160)) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format="JPEG")
    return output.getvalue()


class AnnotationExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.settings = TempSettings(root / "data", root / "data" / "test.sqlite3", root / "exports")
        self.db = DatabaseManager(self.settings)
        Base.metadata.create_all(self.db.engine)
        with self.db.session() as session:
            user = User(username="export-admin", password_hash="unused", role="admin", enabled=True)
            session.add(user)
            session.flush()
            self.actor_id = user.id
            self.task = ScreeningTask(
                task_type="static_image", operator_id=user.id, operator_name=user.username,
                source_label="temporary fixture", model_tier="YOLO11n", model_version="fixture",
                status="completed", total_items=1, processed_items=1, hit_count=1,
            )
            session.add(self.task)
            session.flush()
            self.task_id = self.task.id
        self.actor = type("Actor", (), {"id": self.actor_id, "username": "export-admin"})()
        self.service = AdminService(self.settings, self.db, object(), object(), object(), object())

    def tearDown(self) -> None:
        self.db.dispose()
        self.tempdir.cleanup()

    def add_sample(
        self,
        *,
        label: str = "周sir",
        boxes: list[list[float]] | None = None,
        raw_bytes: bytes | None = None,
        capture_path: str | None = None,
        annotated_path: str = "",
        created_at: float = 1.0,
    ) -> str:
        item_id = f"item{created_at:g}".replace(".", "")
        if capture_path is None:
            capture_path = f"captures/raw-{item_id}.jpg"
        if raw_bytes is not None:
            source = self.settings.data_dir / capture_path
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(raw_bytes)
        with self.db.session() as session:
            item = ScreeningItem(
                id=item_id, task_id=self.task_id, ordinal=int(created_at), item_label=item_id,
                status="hit", capture_path=capture_path, annotated_path=annotated_path,
                detections_json="[]", created_at=created_at,
            )
            session.add(item)
            session.flush()
            sample = AnnotationSample(
                screening_item_id=item.id, label=label, bbox_json=json.dumps(boxes or [], allow_nan=True),
                notes="fixture", annotator_id=self.actor_id, annotator_name="export-admin",
                exported=False, created_at=created_at,
            )
            session.add(sample)
            session.flush()
            return sample.id

    def exported_flags(self, sample_ids: list[str]) -> list[bool]:
        with self.db.read_session() as session:
            rows = session.scalars(select(AnnotationSample).where(AnnotationSample.id.in_(sample_ids))).all()
            return [row.exported for row in rows]

    def assert_no_export_files(self) -> None:
        self.assertEqual(list(self.settings.exports_dir.iterdir()), [])

    def test_positive_and_negative_export_use_original_image_dimensions(self) -> None:
        raw_positive = image_bytes((100, 50), (30, 80, 150))
        raw_negative = image_bytes((72, 48), (80, 30, 100))
        annotated_bytes = image_bytes((100, 50), (220, 10, 10))
        (self.settings.data_dir / "captures").mkdir(parents=True, exist_ok=True)
        (self.settings.data_dir / "captures" / "annotated.png").write_bytes(annotated_bytes)
        positive_id = self.add_sample(
            boxes=[[10, 5, 50, 30]], raw_bytes=raw_positive, annotated_path="captures/annotated.png", created_at=1.0,
        )
        negative_id = self.add_sample(
            label="false_positive", boxes=[], raw_bytes=raw_negative, created_at=2.0,
        )

        zip_path, count = self.service.export_training_dataset(self.actor)

        self.assertEqual(count, 2)
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
            entries = {entry["sample_id"]: entry for entry in manifest}
            positive = entries[positive_id]
            negative = entries[negative_id]
            self.assertEqual(archive.read(f"images/train/{positive['stem']}.jpg"), raw_positive)
            self.assertEqual(archive.read(f"images/train/{negative['stem']}.jpg"), raw_negative)
            positive_fields = archive.read(f"labels/train/{positive['stem']}.txt").decode().split()
            self.assertEqual(len(positive_fields), 5)
            self.assertEqual(positive_fields[0], "0")
            values = [float(value) for value in positive_fields[1:]]
            self.assertTrue(all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in values))
            for actual, expected in zip(values, (0.3, 0.35, 0.4, 0.5)):
                self.assertAlmostEqual(actual, expected, places=9)
            self.assertGreater(values[2], 0.0)
            self.assertGreater(values[3], 0.0)
            self.assertEqual(archive.read(f"labels/train/{negative['stem']}.txt"), b"")
            yaml_text = archive.read("data.yaml").decode()
            self.assertIn("train: images/train", yaml_text)
            self.assertIn("val: images/val", yaml_text)
            self.assertIn("independent", yaml_text.lower())
            self.assertIn("images/val/", names)
            self.assertTrue(any(name.startswith("labels/train/") for name in names))

        self.assertEqual(self.exported_flags([positive_id, negative_id]), [True, True])
        with self.db.read_session() as session:
            audits = session.scalars(select(AuditLog).where(AuditLog.action == "annotation.export")).all()
            self.assertEqual(len(audits), 1)
            self.assertEqual(json.loads(audits[0].detail_json)["sample_count"], 2)

    def test_missing_raw_image_rejects_even_when_annotated_copy_exists(self) -> None:
        raw_annotated = image_bytes((100, 50), (255, 0, 0))
        annotated = self.settings.data_dir / "captures" / "annotated.jpg"
        annotated.parent.mkdir(parents=True, exist_ok=True)
        annotated.write_bytes(raw_annotated)
        sample_id = self.add_sample(
            boxes=[[10, 5, 50, 30]], capture_path="captures/missing-original.jpg",
            annotated_path="captures/annotated.jpg",
        )

        with self.assertRaisesRegex(ValueError, sample_id) as raised:
            self.service.export_training_dataset(self.actor)

        self.assertIn("原始抓拍", str(raised.exception))
        self.assertNotIn(str(self.settings.data_dir), str(raised.exception))
        self.assertEqual(self.exported_flags([sample_id]), [False])
        self.assert_no_export_files()

    def test_corrupt_original_image_rejects_without_changing_export_state(self) -> None:
        sample_id = self.add_sample(boxes=[[1, 1, 8, 8]], raw_bytes=b"not-an-image")

        with self.assertRaisesRegex(ValueError, sample_id):
            self.service.export_training_dataset(self.actor)

        self.assertEqual(self.exported_flags([sample_id]), [False])
        self.assert_no_export_files()

    def test_positive_sample_rejects_empty_or_invalid_boxes(self) -> None:
        for boxes in ([], [[30, 5, 10, 30]], [[-1, 0, 10, 10]], [[0, 0, float("nan"), 10]]):
            with self.subTest(boxes=boxes):
                with self.db.session() as session:
                    session.query(AnnotationSample).delete()
                    session.query(ScreeningItem).delete()
                sample_id = self.add_sample(boxes=boxes, raw_bytes=image_bytes())
                with self.assertRaisesRegex(ValueError, sample_id):
                    self.service.export_training_dataset(self.actor)
                self.assertEqual(self.exported_flags([sample_id]), [False])
                self.assert_no_export_files()

    def test_failed_later_sample_rejects_whole_batch_before_writing(self) -> None:
        first_id = self.add_sample(boxes=[[1, 1, 8, 8]], raw_bytes=image_bytes(), created_at=1.0)
        second_id = self.add_sample(boxes=[], label="false_positive", raw_bytes=None, created_at=2.0)

        with self.assertRaisesRegex(ValueError, second_id):
            self.service.export_training_dataset(self.actor)

        self.assertEqual(self.exported_flags([first_id, second_id]), [False, False])
        self.assert_no_export_files()

    def test_zip_write_failure_removes_temporary_archive_and_preserves_rows(self) -> None:
        sample_id = self.add_sample(boxes=[[1, 1, 8, 8]], raw_bytes=image_bytes())
        original_writestr = zipfile.ZipFile.writestr

        def fail_after_label(archive, name, data, *args, **kwargs):
            result = original_writestr(archive, name, data, *args, **kwargs)
            archive_name = name.filename if isinstance(name, zipfile.ZipInfo) else name
            if str(archive_name).startswith("labels/train/") and not str(archive_name).endswith("/"):
                raise OSError("simulated archive write failure")
            return result

        with patch("app.services.admin_service.zipfile.ZipFile.writestr", fail_after_label):
            with self.assertRaisesRegex(ValueError, sample_id) as raised:
                self.service.export_training_dataset(self.actor)

        self.assertNotIn(str(self.settings.data_dir), str(raised.exception))
        self.assertEqual(self.exported_flags([sample_id]), [False])
        self.assert_no_export_files()

    def test_audit_failure_rolls_back_exported_flag_and_removes_published_zip(self) -> None:
        sample_id = self.add_sample(boxes=[[1, 1, 8, 8]], raw_bytes=image_bytes())

        with patch.object(self.db, "record_audit", side_effect=RuntimeError("simulated audit failure")):
            with self.assertRaisesRegex(RuntimeError, "simulated audit failure"):
                self.service.export_training_dataset(self.actor)

        self.assertEqual(self.exported_flags([sample_id]), [False])
        self.assert_no_export_files()
        with self.db.read_session() as session:
            self.assertEqual(session.scalars(select(AuditLog)).all(), [])


if __name__ == "__main__":
    unittest.main()
