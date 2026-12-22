"""全业务 SQLAlchemy ORM 实体定义（覆盖 FR-01 ~ FR-13）。"""
from __future__ import annotations

import time
from uuid import uuid4

from sqlalchemy import Boolean, CheckConstraint, Float, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now_ts() -> float:
    return time.time()


def new_id() -> str:
    return uuid4().hex


class Base(DeclarativeBase):
    pass


class User(Base):
    """FR-01 / FR-10 账号：仅管理员(admin)与普通关员(officer)两档。"""

    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="officer")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)

    __table_args__ = (
        CheckConstraint("role IN ('admin', 'officer')", name="ck_users_role"),
    )


class UserSession(Base):
    """FR-01 会话：支持禁用账号立即全量撤销。"""

    __tablename__ = "user_sessions"
    token: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)


class AppPersonnelSchema(Base):
    """Version marker for additive app-native archive schema changes."""

    __tablename__ = "app_personnel_schema"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)


class AppLiveSchema(Base):
    """Version marker for additive app-native live/review state."""

    __tablename__ = "app_live_schema"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)


class ArchiveSubject(Base):
    """App-native personnel/object archive, isolated from legacy backend DB."""

    __tablename__ = "archive_subjects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="face", server_default="face")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)

    __table_args__ = (
        CheckConstraint("mode IN ('face', 'object')", name="ck_archive_subject_mode"),
    )


class ArchiveTerm(Base):
    __tablename__ = "archive_terms"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    name_key: Mapped[str] = mapped_column(String(160), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("archive_terms.id", ondelete="RESTRICT"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")

    __table_args__ = (
        CheckConstraint("kind IN ('person_type', 'department', 'position', 'tag')", name="ck_archive_term_kind"),
        CheckConstraint("kind = 'department' OR parent_id IS NULL", name="ck_archive_term_parent_kind"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_archive_term_not_self_parent"),
        Index("uq_archive_term_name", "kind", func.coalesce(parent_id, ""), "name_key", unique=True),
    )


class ArchiveProfile(Base):
    __tablename__ = "archive_profiles"
    subject_id: Mapped[str] = mapped_column(ForeignKey("archive_subjects.id", ondelete="CASCADE"), primary_key=True)
    external_code: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    person_type_id: Mapped[str | None] = mapped_column(ForeignKey("archive_terms.id", ondelete="RESTRICT"))
    department_id: Mapped[str | None] = mapped_column(ForeignKey("archive_terms.id", ondelete="RESTRICT"))
    position_id: Mapped[str | None] = mapped_column(ForeignKey("archive_terms.id", ondelete="RESTRICT"))


class ArchiveTag(Base):
    __tablename__ = "archive_tags"
    subject_id: Mapped[str] = mapped_column(ForeignKey("archive_subjects.id", ondelete="CASCADE"), primary_key=True)
    tag_id: Mapped[str] = mapped_column(ForeignKey("archive_terms.id", ondelete="RESTRICT"), primary_key=True)


class ArchivePhoto(Base):
    __tablename__ = "archive_photos"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    subject_id: Mapped[str] = mapped_column(ForeignKey("archive_subjects.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(160), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)

    __table_args__ = (
        Index("uq_archive_photo_digest", "subject_id", "digest", unique=True),
    )


class ChannelPresence(Base):
    """FR-03/04/06/08/09 分频道在线记录（office/screening/flow）。"""

    __tablename__ = "channel_presences"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    joined_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)
    last_seen_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)

    __table_args__ = (
        CheckConstraint("channel IN ('office', 'screening', 'flow')", name="ck_presence_channel"),
        Index("uq_presence_channel_user", "channel", "user_id", unique=True),
    )


class ModelVersion(Base):
    """FR-03 / FR-13 YOLO11n / YOLO11l 权重版本与按模式生效映射。"""

    __tablename__ = "model_versions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    tier: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # YOLO11n | YOLO11l
    version_name: Mapped[str] = mapped_column(String(128), nullable=False)
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    active_modes: Mapped[str] = mapped_column(String(256), nullable=False, default="")  # CSV: static_image,video_file,lan_camera,flow
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)

    __table_args__ = (
        CheckConstraint("tier IN ('YOLO11n', 'YOLO11l')", name="ck_model_tier"),
    )


class ScreeningTask(Base):
    """FR-03 / FR-04 / FR-05 / FR-08 四类筛查任务。"""

    __tablename__ = "screening_tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    task_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    operator_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    operator_name: Mapped[str] = mapped_column(String(64), nullable=False)
    source_label: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    model_tier: Mapped[str] = mapped_column(String(16), nullable=False)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")  # running|completed|stopped|failed
    total_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    started_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)
    ended_at: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "task_type IN ('static_image', 'video_file', 'lan_camera', 'camera_flow_alert')",
            name="ck_screening_task_type",
        ),
    )


class ScreeningItem(Base):
    """FR-03 / FR-05 逐条检测结果与命中抓拍记录（只读不可篡改）。"""

    __tablename__ = "screening_items"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    task_id: Mapped[str] = mapped_column(String(32), ForeignKey("screening_tasks.id", ondelete="CASCADE"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    item_label: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # hit|miss|failed
    error_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    detections_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    capture_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    annotated_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    pushed_to_office: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    push_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_pushed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_pushed_by: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)

    __table_args__ = (
        CheckConstraint("status IN ('hit', 'miss', 'failed')", name="ck_screening_item_status"),
    )


class LiveAlert(Base):
    """Persistent review overlay for a real screening hit; never an identity match."""

    __tablename__ = "live_alerts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    item_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("screening_items.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="unknown", server_default="unknown")
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    review_note: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    reviewed_by_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)

    __table_args__ = (
        CheckConstraint("state IN ('pending', 'confirmed', 'dismissed')", name="ck_live_alert_state"),
        CheckConstraint("mode IN ('face', 'object', 'unknown')", name="ck_live_alert_mode"),
        CheckConstraint("revision >= 1", name="ck_live_alert_revision"),
    )


class FlowSession(Base):
    """FR-04 人流统计会话。"""

    __tablename__ = "flow_sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    camera_source: Mapped[str] = mapped_column(String(256), nullable=False)
    operator_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    operator_name: Mapped[str] = mapped_column(String(64), nullable=False)
    model_tier: Mapped[str] = mapped_column(String(16), nullable=False, default="YOLO11n")
    model_version: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    current_present: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_10m: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_30m: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_60m: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_entries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    alert_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    task_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("screening_tasks.id", ondelete="SET NULL"), nullable=True)
    started_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)
    ended_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class FlowEvent(Base):
    """FR-04 去重后的人流进入事件（不包含任何人脸身份标识）。"""

    __tablename__ = "flow_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(32), ForeignKey("flow_sessions.id", ondelete="CASCADE"), index=True)
    track_id: Mapped[str] = mapped_column(String(64), nullable=False)
    entered_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)
    face_box_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class OfficeMessage(Base):
    """FR-06 / FR-11 缉私办通群聊消息（落库不可删，供合规聊天审计）。"""

    __tablename__ = "office_messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    sender_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    sender_name: Mapped[str] = mapped_column(String(64), nullable=False)
    sender_role: Mapped[str] = mapped_column(String(16), nullable=False, default="officer")
    msg_type: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # text|image|emoji|alert|system
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    file_name: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    file_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    screening_item_id: Mapped[str | None] = mapped_column(String(32), ForeignKey("screening_items.id", ondelete="SET NULL"), nullable=True)
    alert_push_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)

    __table_args__ = (
        CheckConstraint("msg_type IN ('text', 'image', 'emoji', 'alert', 'system')", name="ck_office_msg_type"),
    )


class AgentMessage(Base):
    """FR-07 缉私智能体会话记录（按账号隔离，支持清空可见会话）。"""

    __tablename__ = "agent_messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user|assistant
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    image_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    image_name: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    cleared: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)


class LlmConfig(Base):
    """FR-12 在线大模型配置（全局单行生效，密钥加密存库）。"""

    __tablename__ = "llm_configs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    api_base: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    api_key_encrypted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")


class SystemConfig(Base):
    """任务二：动态配置系统名称与图标。"""

    __tablename__ = "system_configs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    system_name: Mapped[str] = mapped_column(String(128), nullable=False, default="海关缉私嫌疑人筛查综合系统")
    workbench_footer: Mapped[str] = mapped_column(String(128), nullable=False, default="海关缉私嫌疑人筛查综合系统")
    admin_footer: Mapped[str] = mapped_column(String(128), nullable=False, default="合规管控")
    icon_path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")


class AnnotationSample(Base):
    """FR-13 数据标注样本（嫌疑人「周sir」正样本或误报样本）。"""

    __tablename__ = "annotation_samples"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    screening_item_id: Mapped[str] = mapped_column(String(32), ForeignKey("screening_items.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(32), nullable=False)  # 周sir | false_positive
    bbox_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    annotator_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"))
    annotator_name: Mapped[str] = mapped_column(String(64), nullable=False)
    exported: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)

    __table_args__ = (
        CheckConstraint("label IN ('周sir', 'false_positive')", name="ck_annotation_label"),
    )


class AuditLog(Base):
    """第 5 节：全链路操作审计留痕。"""

    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    detail_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=now_ts, index=True)
