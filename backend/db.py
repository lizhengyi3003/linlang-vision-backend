import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, create_engine, event, func
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .settings import DATA, DAY


def timestamp() -> float:
    return time.time()


def identifier() -> str:
    return uuid4().hex


def prepare_storage() -> None:
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        DATA.chmod(0o700)


engine = create_engine(f"sqlite:///{DATA / 'app.sqlite3'}", connect_args={"timeout": 10})


@event.listens_for(engine, "connect")
def configure_sqlite(connection, _record):
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA secure_delete = ON")


class Base(DeclarativeBase):
    pass


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    name: Mapped[str] = mapped_column(unique=True)
    permissions: Mapped[list[str]] = mapped_column(JSON)
    preset: Mapped[bool] = mapped_column(default=False)


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    username: Mapped[str] = mapped_column(unique=True)
    password: Mapped[str]
    role_id: Mapped[str] = mapped_column(ForeignKey("roles.id"))
    enabled: Mapped[bool] = mapped_column(default=True)


class Login(Base):
    __tablename__ = "logins"
    id: Mapped[str] = mapped_column(primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    expires_at: Mapped[float] = mapped_column(index=True)


class Subject(Base):
    __tablename__ = "subjects"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    code: Mapped[str] = mapped_column(unique=True)
    label: Mapped[str]
    notes: Mapped[str] = mapped_column(default="")
    mode: Mapped[str] = mapped_column(default="face", server_default="face")
    enabled: Mapped[bool] = mapped_column(default=True)
    revision: Mapped[int] = mapped_column(default=0)
    active_revision: Mapped[int | None]
    created_at: Mapped[float] = mapped_column(default=timestamp)
    updated_at: Mapped[float] = mapped_column(default=timestamp)


class PersonnelTerm(Base):
    __tablename__ = "personnel_terms"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    kind: Mapped[str]
    name: Mapped[str]
    name_key: Mapped[str]
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("personnel_terms.id", ondelete="RESTRICT"))
    enabled: Mapped[bool] = mapped_column(default=True, server_default="1")
    __table_args__ = (
        CheckConstraint("kind IN ('person_type', 'department', 'position', 'tag')", name="ck_personnel_kind"),
        CheckConstraint("kind = 'department' OR parent_id IS NULL", name="ck_personnel_parent_kind"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_personnel_not_self_parent"),
        Index("uq_personnel_term_name", "kind", func.coalesce(parent_id, ""), "name_key", unique=True),
    )


class PersonnelProfile(Base):
    __tablename__ = "personnel_profiles"
    subject_id: Mapped[str] = mapped_column(ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True)
    external_code: Mapped[str | None]
    person_type_id: Mapped[str | None] = mapped_column(ForeignKey("personnel_terms.id", ondelete="RESTRICT"))
    department_id: Mapped[str | None] = mapped_column(ForeignKey("personnel_terms.id", ondelete="RESTRICT"))
    position_id: Mapped[str | None] = mapped_column(ForeignKey("personnel_terms.id", ondelete="RESTRICT"))


class PersonnelTag(Base):
    __tablename__ = "personnel_tags"
    subject_id: Mapped[str] = mapped_column(ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True)
    tag_id: Mapped[str] = mapped_column(ForeignKey("personnel_terms.id", ondelete="RESTRICT"), primary_key=True)


class Photo(Base):
    __tablename__ = "photos"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    subject_id: Mapped[str] = mapped_column(ForeignKey("subjects.id"), index=True)
    filename: Mapped[str]
    digest: Mapped[str]
    path: Mapped[str]
    created_at: Mapped[float] = mapped_column(default=timestamp)


class TemplateJob(Base):
    __tablename__ = "template_jobs"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    subject_id: Mapped[str] = mapped_column(ForeignKey("subjects.id"), index=True)
    revision: Mapped[int]
    mode: Mapped[str] = mapped_column(default="face", server_default="face")
    state: Mapped[str] = mapped_column(default="queued", index=True)
    progress: Mapped[int] = mapped_column(default=0)
    total: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None]
    issues: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    created_at: Mapped[float] = mapped_column(default=timestamp)
    finished_at: Mapped[float | None]


class Template(Base):
    __tablename__ = "templates"
    subject_id: Mapped[str] = mapped_column(ForeignKey("subjects.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    vectors: Mapped[list[list[float]]] = mapped_column(JSON)
    created_at: Mapped[float] = mapped_column(default=timestamp)


class PhotoFeature(Base):
    __tablename__ = "photo_features"
    photo_id: Mapped[str] = mapped_column(ForeignKey("photos.id", ondelete="CASCADE"), primary_key=True)
    pipeline: Mapped[str] = mapped_column(primary_key=True)
    vector: Mapped[list[float] | None] = mapped_column(JSON)
    issue: Mapped[str | None]


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    subject_id: Mapped[str | None] = mapped_column(ForeignKey("subjects.id"), index=True)
    code: Mapped[str]
    label: Mapped[str]
    camera_id: Mapped[str]
    mode: Mapped[str] = mapped_column(default="face", server_default="face")
    score: Mapped[float]
    revision: Mapped[int]
    path: Mapped[str]
    state: Mapped[str] = mapped_column(default="pending", index=True)
    reviewer_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.id"))
    review_note: Mapped[str] = mapped_column(default="")
    reviewed_at: Mapped[float | None]
    created_at: Mapped[float] = mapped_column(default=timestamp, index=True)


class CameraHistory(Base):
    __tablename__ = "camera_history"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    state: Mapped[str]
    created_at: Mapped[float] = mapped_column(default=timestamp, index=True)
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)


class Attachment(Base):
    __tablename__ = "attachments"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    source: Mapped[str]
    path: Mapped[str]
    expires_at: Mapped[float] = mapped_column(index=True)


class Chat(Base):
    __tablename__ = "chats"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    question: Mapped[str]
    answer: Mapped[str]
    results: Mapped[list[dict]] = mapped_column(JSON)
    permissions: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[float] = mapped_column(default=timestamp, index=True)


class AgentConnection(Base):
    __tablename__ = "agent_connections"
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    provider: Mapped[str]
    label: Mapped[str]
    base_url: Mapped[str]
    model: Mapped[str]
    api_key_encrypted: Mapped[str]
    reasoning_encrypted: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[float] = mapped_column(default=timestamp)


class Audit(Base):
    __tablename__ = "audit"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    actor: Mapped[str]
    action: Mapped[str]
    target: Mapped[str]
    created_at: Mapped[float] = mapped_column(default=timestamp, index=True)


@contextmanager
def write() -> Iterator[Session]:
    with Session(engine, expire_on_commit=False) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield db
        db.commit()


def log(db: Session, actor: str, action: str, target: str = "") -> None:
    db.add(Audit(actor=actor, action=action, target=target))


def store(relative: str, content: bytes) -> None:
    path = DATA / relative
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("xb") as output:
            output.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def cleanup(db: Session, *, demo: bool = False) -> list[Path]:
    from sqlalchemy import delete, select

    now = timestamp()
    files: list[Path] = []
    for model, expiration in (
        (Attachment, Attachment.expires_at < now),
        (Alert, Alert.created_at < now - 7 * DAY),
    ):
        rows = db.scalars(select(model) if demo else select(model).where(expiration))
        for row in rows:
            files.append(DATA / row.path)
            db.delete(row)
    for model, expiration in (
        (Chat, Chat.created_at < now - 7 * DAY),
        (CameraHistory, CameraHistory.created_at < now - 7 * DAY),
        (Audit, Audit.created_at < now - 30 * DAY),
        (Login, Login.expires_at < now),
    ):
        db.execute(delete(model) if demo and model is not Login else delete(model).where(expiration))
    if demo:
        files.extend(DATA / path for path in db.scalars(select(Photo.path)))
        for model in (TemplateJob, Template, Photo, Subject):
            db.execute(delete(model))
    return files


def remove_files(paths: list[Path]) -> None:
    for path in paths:
        path.unlink(missing_ok=True)
