"""SQLite 数据库连接管理、事务封装与初始引导数据。"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import AppSettings, DEFAULT_SYSTEM_PROMPT
from app.models.entities import (
    AuditLog,
    Base,
    LlmConfig,
    ModelVersion,
    SystemConfig,
    User,
    now_ts,
)


class DatabaseManager:
    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.settings.ensure_dirs()
        self.engine = create_engine(
            f"sqlite:///{self.settings.db_path}",
            connect_args={"timeout": 15, "check_same_thread": False},
            future=True,
        )

        @event.listens_for(self.engine, "connect")
        def _configure_sqlite(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.execute("PRAGMA journal_mode = WAL")
            cursor.execute("PRAGMA synchronous = NORMAL")
            cursor.close()

        self.SessionLocal = sessionmaker(bind=self.engine, expire_on_commit=False, class_=Session)

    @contextmanager
    def session(self) -> Iterator[Session]:
        db = self.SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def read_session(self) -> Iterator[Session]:
        db = self.SessionLocal()
        try:
            yield db
        finally:
            db.close()

    def init_db(self, hash_password_fn, encrypt_secret_fn) -> None:
        Base.metadata.create_all(self.engine)
        with self.session() as db:
            # 1. 默认系统配置
            if db.get(SystemConfig, 1) is None:
                db.add(SystemConfig(
                    id=1,
                    system_name="海关缉私嫌疑人筛查综合系统",
                    workbench_footer="海关缉私嫌疑人筛查综合系统",
                    admin_footer="合规管控",
                    icon_path="",
                    updated_by="system",
                ))

            # 2. 默认大模型配置（读取环境变量如有）
            if db.get(LlmConfig, 1) is None:
                env_base = os.getenv("OPENAI_BASE_URL", "").strip()
                env_model = os.getenv("OPENAI_MODEL", "").strip()
                env_key = os.getenv("OPENAI_API_KEY", "").strip()
                db.add(LlmConfig(
                    id=1,
                    api_base=env_base,
                    api_key_encrypted=encrypt_secret_fn(env_key) if env_key else "",
                    model_name=env_model,
                    system_prompt=DEFAULT_SYSTEM_PROMPT,
                    updated_by="system",
                ))

            # 3. 默认管理员账号（仅在尚无管理员时创建）
            existing_admin = db.scalar(select(User).where(User.role == "admin").limit(1))
            if existing_admin is None:
                admin = User(
                    username=self.settings.default_admin_username,
                    password_hash=hash_password_fn(self.settings.default_admin_password),
                    role="admin",
                    enabled=True,
                )
                db.add(admin)
                db.flush()
                self.record_audit(
                    db,
                    actor_id=admin.id,
                    actor_name="system",
                    action="account.bootstrap_admin",
                    target=admin.username,
                    detail={"role": "admin"},
                )

            # 4. 默认 YOLO11n / YOLO11l 模型版本记录
            existing_versions = db.scalars(select(ModelVersion)).all()
            if not existing_versions:
                db.add(ModelVersion(
                    tier="YOLO11n",
                    version_name="YOLO11n-default",
                    file_path=str(self.settings.yolo11n_weights),
                    active_modes="lan_camera,flow",
                    is_active=True,
                    notes="实时摄像头比对与人流统计默认权重档",
                ))
                db.add(ModelVersion(
                    tier="YOLO11l",
                    version_name="YOLO11l-default",
                    file_path=str(self.settings.yolo11l_weights),
                    active_modes="static_image,video_file",
                    is_active=True,
                    notes="静态图片批量比对与视频抽帧默认权重档",
                ))

    @staticmethod
    def record_audit(
        db: Session,
        *,
        actor_id: int | None,
        actor_name: str,
        action: str,
        target: str = "",
        detail: dict[str, Any] | None = None,
    ) -> AuditLog:
        row = AuditLog(
            actor_id=actor_id,
            actor_name=actor_name,
            action=action,
            target=target,
            detail_json=json.dumps(detail or {}, ensure_ascii=False),
            created_at=now_ts(),
        )
        db.add(row)
        return row

    def dispose(self) -> None:
        self.engine.dispose()
