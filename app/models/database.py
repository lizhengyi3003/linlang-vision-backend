"""SQLite 数据库连接管理、事务封装与初始引导数据。"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import AppSettings, DEFAULT_SYSTEM_PROMPT
from app.models.entities import (
    AppLiveSchema,
    AppPersonnelSchema,
    ArchiveTerm,
    AuditLog,
    Base,
    LlmConfig,
    LiveAlert,
    ModelVersion,
    SystemConfig,
    User,
    now_ts,
)


class DatabaseManager:
    PERSONNEL_SCHEMA_VERSION = 1
    LIVE_SCHEMA_VERSION = 1
    PERSONNEL_TABLES = frozenset({
        "app_personnel_schema", "archive_subjects", "archive_terms",
        "archive_profiles", "archive_tags", "archive_photos",
    })
    PERSONNEL_UNIQUE_INDEXES = {
        "archive_terms": "uq_archive_term_name",
        "archive_photos": "uq_archive_photo_digest",
    }
    LIVE_TABLES = frozenset({"app_live_schema", "live_alerts"})
    PERSONNEL_TYPES = (
        ("person_type_internal", "编内"),
        ("person_type_external", "编外"),
        ("person_type_visitor", "临时来访"),
        ("person_type_other", "其他"),
    )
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
        existing_tables = set(inspect(self.engine).get_table_names())
        live_tables = {name for name in existing_tables if name.startswith("app_live_") or name.startswith("live_")}
        if "app_live_schema" in existing_tables:
            if live_tables != self.LIVE_TABLES:
                raise RuntimeError("实时告警 schema 表集合不完整或包含未知表，拒绝初始化")
            inspector = inspect(self.engine)
            for table_name in self.LIVE_TABLES:
                columns = {column["name"] for column in inspector.get_columns(table_name)}
                expected = set(Base.metadata.tables[table_name].columns.keys())
                if columns != expected:
                    raise RuntimeError(f"实时告警 schema 表结构不匹配：{table_name}")
            with self.engine.connect() as connection:
                rows = connection.execute(text("SELECT id, version FROM app_live_schema ORDER BY id")).all()
            if len(rows) != 1 or rows[0][0] != 1 or type(rows[0][1]) is not int or rows[0][1] != self.LIVE_SCHEMA_VERSION:
                raise RuntimeError("当前 app 实时告警 schema 版本无效或没有已批准的升级路径")
        elif live_tables:
            raise RuntimeError("发现没有版本标记的实时告警表，拒绝自动认领或补齐")

        marker_name = AppPersonnelSchema.__tablename__
        prior_version = None
        personnel_tables = {
            name for name in existing_tables
            if name.startswith("archive_") or name.startswith("app_personnel_")
        }
        if marker_name in existing_tables:
            if personnel_tables != self.PERSONNEL_TABLES:
                raise RuntimeError("人员档案 schema 表集合不完整或包含未知表，拒绝初始化")
            inspector = inspect(self.engine)
            for table_name in self.PERSONNEL_TABLES:
                columns = {column["name"] for column in inspector.get_columns(table_name)}
                expected = set(Base.metadata.tables[table_name].columns.keys())
                if columns != expected:
                    raise RuntimeError(f"人员档案 schema 表结构不匹配：{table_name}")
            with self.engine.connect() as connection:
                for table_name, index_name in self.PERSONNEL_UNIQUE_INDEXES.items():
                    indexes = connection.exec_driver_sql(f'PRAGMA index_list("{table_name}")').all()
                    if not any(row[1] == index_name and row[2] == 1 for row in indexes):
                        raise RuntimeError(f"人员档案 schema 唯一索引缺失：{table_name}")
            with self.engine.connect() as connection:
                rows = connection.execute(text(
                    "SELECT id, version FROM app_personnel_schema ORDER BY id"
                )).all()
            if len(rows) != 1 or rows[0][0] != 1:
                raise RuntimeError("人员档案 schema 版本记录缺失或无效")
            prior_version = rows[0][1]
            if type(prior_version) is not int or prior_version > self.PERSONNEL_SCHEMA_VERSION:
                raise RuntimeError("应用 schema 版本更新于当前代码，拒绝初始化")
            if prior_version < 0:
                raise RuntimeError("应用 schema 版本无效")
        else:
            if personnel_tables:
                raise RuntimeError("发现没有版本标记的人员档案表，拒绝自动认领或补齐")
            if existing_tables and not {"users", "user_sessions", "screening_tasks"} <= existing_tables:
                raise RuntimeError("现有 SQLite 文件不是可识别的应用数据库，拒绝添加人员档案 schema")

        Base.metadata.create_all(self.engine)
        with self.session() as db:
            live_marker = db.get(AppLiveSchema, 1)
            if live_marker is None:
                db.add(AppLiveSchema(id=1, version=self.LIVE_SCHEMA_VERSION))
                # Existing hit rows are real detections but have never been reviewed
                # in this app. Import only as pending overlays with unknown mode.
                db.execute(text(
                    "INSERT OR IGNORE INTO live_alerts "
                    "(id, item_id, mode, state, revision, review_note, created_at) "
                    "SELECT lower(hex(randomblob(16))), id, 'unknown', 'pending', 1, '', created_at "
                    "FROM screening_items WHERE status='hit'"
                ))
            elif live_marker.version != self.LIVE_SCHEMA_VERSION:
                raise RuntimeError("当前 app 实时告警 schema 没有已批准的升级路径")

            marker = db.get(AppPersonnelSchema, 1)
            if marker is None:
                marker = AppPersonnelSchema(id=1, version=self.PERSONNEL_SCHEMA_VERSION)
                db.add(marker)
                if db.scalar(select(ArchiveTerm.id).limit(1)) is None:
                    db.add_all([
                        ArchiveTerm(id=term_id, kind="person_type", name=name, name_key=name,
                                    parent_id=None, enabled=True)
                        for term_id, name in self.PERSONNEL_TYPES
                    ])
            elif marker.version != self.PERSONNEL_SCHEMA_VERSION:
                raise RuntimeError("当前 app 人员档案 schema 版本没有已批准的升级路径")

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
