from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from app.models.database import DatabaseManager
from app.models.entities import Base, FlowSession, ScreeningItem, ScreeningTask, User
from app.services.screening_service import ScreeningService


@dataclass
class TempSettings:
    data_dir: Path
    db_path: Path

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)


class ScreeningHistoryMissFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        settings = TempSettings(data_dir=root / "data", db_path=root / "data" / "history.sqlite3")
        self.db = DatabaseManager(settings)
        Base.metadata.create_all(self.db.engine)
        with self.db.session() as session:
            user = User(username="history-test", password_hash="unused", role="admin", enabled=True)
            session.add(user)
            session.flush()
            self.operator_id = user.id
        self.service = ScreeningService(settings, self.db, SimpleNamespace(), SimpleNamespace(), SimpleNamespace())

    def tearDown(self) -> None:
        self.db.dispose()
        self.tempdir.cleanup()

    def add_task(
        self,
        *,
        task_type: str = "static_image",
        status: str = "completed",
        total: int = 1,
        processed: int = 1,
        hits: int = 0,
        error: str = "",
        started: float = 100.0,
        ended: float | None = 200.0,
        items: tuple[tuple[str, str, float], ...] = (("miss", "", 150.0),),
    ) -> str:
        with self.db.session() as session:
            task = ScreeningTask(
                task_type=task_type,
                operator_id=self.operator_id,
                operator_name="history-test",
                source_label=f"source-{task_type}",
                model_tier="YOLO11n",
                model_version="test-version",
                status=status,
                total_items=total,
                processed_items=processed,
                hit_count=hits,
                error_message=error,
                started_at=started,
                ended_at=ended,
            )
            session.add(task)
            session.flush()
            task_id = task.id
            for ordinal, (item_status, item_error, created_at) in enumerate(items, start=1):
                session.add(ScreeningItem(
                    task_id=task_id,
                    ordinal=ordinal,
                    item_label=f"item-{ordinal}",
                    status=item_status,
                    error_reason=item_error,
                    created_at=created_at,
                ))
            if task_type == "camera_flow_alert":
                session.add(FlowSession(
                    camera_source="fixture-camera",
                    operator_id=self.operator_id,
                    operator_name="history-test",
                    model_tier="YOLO11n",
                    model_version="test-version",
                    status="stopped" if status != "running" else "running",
                    task_id=task_id,
                    started_at=started,
                    ended_at=ended,
                ))
        return task_id

    def query(self, **filters):
        return self.service.query_history(**filters)

    def test_miss_tasks_require_completed_full_successful_zero_hit_evaluation(self) -> None:
        valid_static = self.add_task(task_type="static_image", total=2, processed=2,
                                     items=(("miss", "", 101.0), ("miss", "", 102.0)))
        valid_video = self.add_task(task_type="video_file", total=2, processed=2, started=99.0,
                                   items=(("miss", "", 103.0), ("miss", "", 104.0)))
        self.add_task(status="running", total=2, processed=1)
        self.add_task(status="failed", error="worker failed")
        self.add_task(total=0, processed=0, ended=200.0, items=())
        self.add_task(total=2, processed=1)
        self.add_task(total=1, processed=1, error="evaluation error")
        self.add_task(total=1, processed=1, ended=None)
        self.add_task(total=1, processed=1, items=(("miss", "capture metadata error", 110.0),))
        self.add_task(total=2, processed=2, items=(("miss", "", 105.0), ("failed", "decode error", 106.0)))
        self.add_task(total=2, processed=2, items=(("miss", "", 107.0), ("hit", "", 108.0)))
        self.add_task(task_type="video_file", total=1, processed=1,
                      items=(("failed", "all samples failed", 109.0),))

        result = self.query(hit_filter="miss")

        self.assertEqual({task["id"] for task in result["tasks"]}, {valid_static, valid_video})
        self.assertTrue(all(task["status"] == "completed" for task in result["tasks"]))
        self.assertTrue(all(task["processed_items"] > 0 for task in result["tasks"]))

    def test_camera_miss_requires_a_clean_explicit_stop_and_flow_is_not_inferred(self) -> None:
        normal_camera = self.add_task(task_type="lan_camera", status="stopped", total=4, processed=4,
                                      started=90.0, ended=180.0, items=())
        self.add_task(task_type="lan_camera", status="stopped", total=4, processed=4,
                      error="摄像头连接中断", started=91.0, ended=181.0, items=())
        self.add_task(task_type="lan_camera", status="failed", total=4, processed=4,
                      error="inference failed", started=92.0, ended=182.0, items=())
        self.add_task(task_type="lan_camera", status="stopped", total=4, processed=3,
                      started=93.0, ended=183.0, items=())
        self.add_task(task_type="camera_flow_alert", status="stopped", total=4, processed=4,
                      started=94.0, ended=184.0, items=())

        result = self.query(hit_filter="miss")

        self.assertEqual([task["id"] for task in result["tasks"]], [normal_camera])

    def test_task_and_item_filters_remain_independent_and_apply_before_limit(self) -> None:
        mixed_task = self.add_task(total=2, processed=2, hits=1, started=100.0,
                                   items=(("hit", "", 120.0), ("miss", "", 220.0)))
        clean_task = self.add_task(total=1, processed=1, started=110.0,
                                   items=(("miss", "", 300.0),))

        filtered = self.query(task_type="static_image", hit_filter="miss", start_ts=90.0,
                              end_ts=120.0, limit=1)
        bounded_items = self.query(task_type="static_image", hit_filter="miss", start_ts=200.0,
                                   end_ts=300.0, limit=1)
        all_items = self.query(task_type="static_image", hit_filter=None, start_ts=100.0,
                               end_ts=300.0, limit=10)

        self.assertEqual([task["id"] for task in filtered["tasks"]], [clean_task])
        self.assertEqual(filtered["items"], [])
        self.assertEqual(bounded_items["tasks"], [])
        self.assertEqual([item["created_at"] for item in bounded_items["items"]], [300.0])
        self.assertEqual({item["status"] for item in all_items["items"]}, {"hit", "miss"})
        self.assertEqual(len(all_items["tasks"]), 2)
        self.assertIn(mixed_task, {item["task_id"] for item in all_items["items"]})


if __name__ == "__main__":
    unittest.main()
