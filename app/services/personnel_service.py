"""App-native personnel archive services.

This module deliberately uses the current app database and session model.  It
does not import or attach the legacy ``backend`` application.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError
from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.database import DatabaseManager
from app.models.entities import (
    ArchivePhoto, ArchiveProfile, ArchiveSubject, ArchiveTag, ArchiveTerm,
    AuditLog, User, UserSession, now_ts,
)
from app.services.security_service import AuthUser

KINDS = ("person_type", "department", "position", "tag")
KIND_KEYS = {
    "person_type": "person_type_id", "department": "department_id",
    "position": "position_id", "tag": "tag_ids",
}
CAPABILITIES = {
    "admin": frozenset({"subjects.read", "subjects.write", "accounts.manage"}),
    "officer": frozenset({"subjects.read"}),
}
MAX_TAGS = 20
MAX_PHOTO_COUNT = 20
MAX_PHOTO_BYTES = 20 * 1024 * 1024
MAX_PHOTO_BATCH_BYTES = 63 * 1024 * 1024
CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def _name_key(value: str) -> str:
    return unicodedata.normalize("NFC", value.strip()).casefold()


@contextmanager
def _write(db: DatabaseManager) -> Iterator[Session]:
    """Serialize authorization and mutation on SQLite's write transaction."""
    session = db.SessionLocal()
    try:
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _authorize(session: Session, actor: AuthUser, capability: str) -> User:
    role_caps = CAPABILITIES.get(actor.role)
    if role_caps is None or capability not in role_caps:
        raise HTTPException(403, "当前账号无权执行该操作")
    row = session.execute(
        select(User, UserSession).join(UserSession, UserSession.user_id == User.id)
        .where(User.id == actor.id, UserSession.token == actor.session_token)
    ).first()
    if row is None:
        raise HTTPException(401, "请先登录或重新验证会话")
    user, session_row = row
    if (not user.enabled or session_row.revoked or session_row.expires_at <= now_ts()
            or user.role != actor.role or user.username != actor.username):
        raise HTTPException(401, "请先登录或重新验证会话")
    if capability not in CAPABILITIES.get(user.role, frozenset()):
        raise HTTPException(403, "当前账号无权执行该操作")
    return user


def _need_kind(kind: str) -> str:
    if kind not in KINDS:
        raise HTTPException(404, "找不到分类项")
    return kind


def _term(db: Session, kind: str, term_id: str | None, *, assignable: bool = False,
          allow_existing: bool = False) -> ArchiveTerm | None:
    if term_id is None:
        return None
    item = db.get(ArchiveTerm, term_id)
    if item is None or item.kind != kind:
        raise HTTPException(422, "分类项不存在或类别不匹配")
    if assignable and not allow_existing and not selectable(db, item):
        raise HTTPException(409, "分类项已停用，不能新分配")
    return item


def selectable(db: Session, item: ArchiveTerm) -> bool:
    if not item.enabled:
        return False
    if item.kind != "department":
        return True
    seen = {item.id}
    parent_id = item.parent_id
    while parent_id:
        parent = db.get(ArchiveTerm, parent_id)
        if parent is None or parent.kind != "department" or parent.id in seen or not parent.enabled:
            return False
        seen.add(parent.id)
        parent_id = parent.parent_id
    return True


def term_view(db: Session, item: ArchiveTerm) -> dict:
    return {"id": item.id, "kind": item.kind, "name": item.name,
            "parent_id": item.parent_id, "enabled": bool(item.enabled),
            "selectable": selectable(db, item)}


def _audit(db: Session, actor: User, action: str, target: str) -> None:
    db.add(AuditLog(actor_id=actor.id, actor_name=actor.username, action=action,
                    target=target, detail_json="{}", created_at=now_ts()))


def list_dictionaries(dbm: DatabaseManager, actor: AuthUser) -> dict:
    with dbm.read_session() as db:
        _authorize(db, actor, "subjects.read")
        items = db.scalars(select(ArchiveTerm).order_by(ArchiveTerm.kind, ArchiveTerm.name_key, ArchiveTerm.id)).all()
        result = {kind: [] for kind in KINDS}
        for item in items:
            result[item.kind].append(term_view(db, item))
        return result


def create_dictionary(dbm: DatabaseManager, actor: AuthUser, kind: str, payload: dict) -> dict:
    _need_kind(kind)
    name = payload["name"].strip()
    if not name or len(name) > 80 or any(unicodedata.category(char) == "Cc" for char in name):
        raise HTTPException(422, "分类名称无效")
    parent_id = payload.get("parent_id")
    if kind != "department" and parent_id is not None:
        raise HTTPException(422, "仅部门分类允许设置上级")
    try:
        with _write(dbm) as db:
            user = _authorize(db, actor, "subjects.write")
            _authorize(db, actor, "accounts.manage")
            if parent_id is not None:
                parent = _term(db, "department", parent_id, assignable=True)
            else:
                parent = None
            item = ArchiveTerm(id=uuid4().hex, kind=kind, name=name,
                               name_key=_name_key(name), parent_id=parent.id if parent else None,
                               enabled=payload.get("enabled", True))
            db.add(item)
            db.flush()
            _audit(db, user, "personnel.dictionary.create", item.id)
            view = term_view(db, item)
        return view
    except IntegrityError as exc:
        raise HTTPException(409, "同类别同上级的分类名称已存在") from exc


def update_dictionary(dbm: DatabaseManager, actor: AuthUser, kind: str, term_id: str, payload: dict) -> dict:
    _need_kind(kind)
    name = payload["name"].strip()
    if not name or len(name) > 80 or any(unicodedata.category(char) == "Cc" for char in name):
        raise HTTPException(422, "分类名称无效")
    parent_id = payload.get("parent_id")
    if kind != "department" and parent_id is not None:
        raise HTTPException(422, "仅部门分类允许设置上级")
    try:
        with _write(dbm) as db:
            user = _authorize(db, actor, "subjects.write")
            _authorize(db, actor, "accounts.manage")
            item = db.get(ArchiveTerm, term_id)
            if item is None or item.kind != kind:
                raise HTTPException(404, "找不到分类项")
            if parent_id == term_id:
                raise HTTPException(422, "部门不能设置自身为上级")
            parent = _term(db, "department", parent_id, assignable=True) if parent_id else None
            # A proposed parent must not be this department or any descendant.
            current = parent
            seen: set[str] = set()
            while current is not None:
                if current.id == item.id or current.id in seen:
                    raise HTTPException(422, "部门层级不能形成循环")
                seen.add(current.id)
                current = db.get(ArchiveTerm, current.parent_id) if current.parent_id else None
            item.name = name
            item.name_key = _name_key(name)
            item.parent_id = parent.id if parent else None
            item.enabled = payload.get("enabled", True)
            db.flush()
            _audit(db, user, "personnel.dictionary.update", item.id)
            view = term_view(db, item)
        return view
    except IntegrityError as exc:
        raise HTTPException(409, "同类别同上级的分类名称已存在") from exc


def delete_dictionary(dbm: DatabaseManager, actor: AuthUser, kind: str, term_id: str) -> None:
    _need_kind(kind)
    with _write(dbm) as db:
        user = _authorize(db, actor, "subjects.write")
        _authorize(db, actor, "accounts.manage")
        item = db.get(ArchiveTerm, term_id)
        if item is None or item.kind != kind:
            raise HTTPException(404, "找不到分类项")
        refs = or_(ArchiveProfile.person_type_id == item.id,
                   ArchiveProfile.department_id == item.id,
                   ArchiveProfile.position_id == item.id)
        referenced = db.scalar(select(exists().where(refs))) or db.scalar(
            select(exists().where(ArchiveTag.tag_id == item.id)))
        child = db.scalar(select(exists().where(ArchiveTerm.parent_id == item.id)))
        if referenced or child:
            raise HTTPException(409, "分类项仍被档案或子部门引用，请停用")
        db.delete(item)
        _audit(db, user, "personnel.dictionary.delete", item.id)


def _profile(db: Session, subject_id: str) -> ArchiveProfile | None:
    return db.get(ArchiveProfile, subject_id)


def _profile_view(db: Session, subject: ArchiveSubject) -> dict | None:
    if subject.mode == "object":
        return None
    profile = _profile(db, subject.id)
    tag_ids = db.scalars(select(ArchiveTag.tag_id).where(ArchiveTag.subject_id == subject.id)
                         .order_by(ArchiveTag.tag_id)).all()
    if profile is None:
        return {"external_code": None, "person_type_id": None, "department_id": None,
                "position_id": None, "tag_ids": [], "person_type": None,
                "department": None, "position": None, "tags": []}
    ids = [profile.person_type_id, profile.department_id, profile.position_id, *tag_ids]
    terms = {t.id: t for t in db.scalars(select(ArchiveTerm).where(ArchiveTerm.id.in_([i for i in ids if i]))).all()}
    return {
        "external_code": profile.external_code,
        "person_type_id": profile.person_type_id,
        "department_id": profile.department_id,
        "position_id": profile.position_id,
        "tag_ids": tag_ids,
        "person_type": term_view(db, terms[profile.person_type_id]) if profile.person_type_id in terms else None,
        "department": term_view(db, terms[profile.department_id]) if profile.department_id in terms else None,
        "position": term_view(db, terms[profile.position_id]) if profile.position_id in terms else None,
        "tags": [term_view(db, terms[x]) for x in tag_ids if x in terms],
    }


def _apply_profile(db: Session, subject: ArchiveSubject, payload: dict | None, *, preserve: bool = False) -> None:
    if preserve:
        return
    if subject.mode == "object":
        if payload is not None and any(payload.get(k) for k in
                                       ("external_code", "person_type_id", "department_id", "position_id", "tag_ids")):
            raise HTTPException(422, "物体档案不能设置人员分类")
        old = _profile(db, subject.id)
        if old is not None:
            db.delete(old)
        db.execute(delete(ArchiveTag).where(ArchiveTag.subject_id == subject.id))
        return
    data = payload or {}
    external = data.get("external_code")
    external = external.strip() if isinstance(external, str) and external.strip() else None
    if external is not None and len(external) > 80:
        raise HTTPException(422, "工号或外部编号最长 80 字符")
    type_id = data.get("person_type_id")
    department_id = data.get("department_id")
    position_id = data.get("position_id")
    tag_ids = data.get("tag_ids", [])
    if len(tag_ids) > MAX_TAGS or len(set(tag_ids)) != len(tag_ids):
        raise HTTPException(422, "标签不能重复且最多 20 项")
    old = _profile(db, subject.id)
    old_tag_ids = set(db.scalars(select(ArchiveTag.tag_id).where(ArchiveTag.subject_id == subject.id)).all())
    _term(db, "person_type", type_id, assignable=True, allow_existing=bool(old and old.person_type_id == type_id))
    _term(db, "department", department_id, assignable=True, allow_existing=bool(old and old.department_id == department_id))
    _term(db, "position", position_id, assignable=True, allow_existing=bool(old and old.position_id == position_id))
    for tag_id in tag_ids:
        _term(db, "tag", tag_id, assignable=True, allow_existing=tag_id in old_tag_ids)
    profile = old
    if profile is None:
        profile = ArchiveProfile(subject_id=subject.id)
        db.add(profile)
    profile.external_code = external
    profile.person_type_id, profile.department_id, profile.position_id = type_id, department_id, position_id
    db.execute(delete(ArchiveTag).where(ArchiveTag.subject_id == subject.id))
    db.add_all([ArchiveTag(subject_id=subject.id, tag_id=tag_id) for tag_id in tag_ids])


def _subject_view(db: Session, subject: ArchiveSubject, *, detail: bool = False) -> dict:
    result = {"id": subject.id, "code": subject.code, "label": subject.label,
              "notes": subject.notes, "enabled": subject.enabled, "mode": subject.mode,
              "revision": subject.revision, "active_revision": subject.active_revision,
              "created_at": subject.created_at, "updated_at": subject.updated_at,
              "personnel": _profile_view(db, subject)}
    if detail:
        photos = db.scalars(select(ArchivePhoto).where(ArchivePhoto.subject_id == subject.id)
                            .order_by(ArchivePhoto.created_at, ArchivePhoto.id)).all()
        result.update(photo_limit=MAX_PHOTO_COUNT, batch_limit=MAX_PHOTO_COUNT,
                      photos=[{"id": p.id, "filename": p.filename, "created_at": p.created_at}
                              for p in photos], jobs=[])
    return result


def _get_subject(db: Session, subject_id: str) -> ArchiveSubject:
    subject = db.get(ArchiveSubject, subject_id)
    if subject is None:
        raise HTTPException(404, "找不到档案")
    return subject


def _validate_filters(db: Session, person_type_id, department_id, position_id, tag_ids, include_subdepartments):
    _term(db, "person_type", person_type_id)
    _term(db, "department", department_id)
    _term(db, "position", position_id)
    if include_subdepartments and not department_id:
        raise HTTPException(422, "包含下级部门时必须指定 department_id")
    if len(tag_ids) > MAX_TAGS or len(set(tag_ids)) != len(tag_ids):
        raise HTTPException(422, "标签筛选项不能重复且最多 20 项")
    for tag_id in tag_ids:
        _term(db, "tag", tag_id)


def list_subjects(dbm: DatabaseManager, actor: AuthUser, *, mode=None, enabled=None, q=None,
                  person_type_id=None, department_id=None, position_id=None, tag_ids=(),
                  unclassified=None, include_subdepartments=False) -> list[dict]:
    with dbm.read_session() as db:
        _authorize(db, actor, "subjects.read")
        _validate_filters(db, person_type_id, department_id, position_id, tag_ids, include_subdepartments)
        query = select(ArchiveSubject)
        if mode is not None:
            query = query.where(ArchiveSubject.mode == mode)
        if enabled is not None:
            query = query.where(ArchiveSubject.enabled == enabled)
        if q and q.strip():
            needle = q.strip()
            escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            profile_exists = exists(select(1).where(ArchiveProfile.subject_id == ArchiveSubject.id,
                                               ArchiveProfile.external_code.ilike(f"%{escaped}%", escape="\\")))
            query = query.where(or_(ArchiveSubject.code.ilike(f"%{escaped}%", escape="\\"),
                                    ArchiveSubject.label.ilike(f"%{escaped}%", escape="\\"), profile_exists))
        classified_filter = any((person_type_id, department_id, position_id, tag_ids, unclassified is not None))
        if classified_filter:
            query = query.where(ArchiveSubject.mode == "face")
        if person_type_id:
            query = query.where(exists(select(1).where(ArchiveProfile.subject_id == ArchiveSubject.id,
                                                       ArchiveProfile.person_type_id == person_type_id)))
        if position_id:
            query = query.where(exists(select(1).where(ArchiveProfile.subject_id == ArchiveSubject.id,
                                                       ArchiveProfile.position_id == position_id)))
        if department_id:
            ids = [department_id]
            if include_subdepartments:
                all_depts = db.scalars(select(ArchiveTerm).where(ArchiveTerm.kind == "department")).all()
                children: dict[str, list[str]] = {}
                for item in all_depts:
                    if item.parent_id:
                        children.setdefault(item.parent_id, []).append(item.id)
                todo = [department_id]
                seen = set(todo)
                while todo:
                    parent = todo.pop()
                    for child_id in children.get(parent, []):
                        if child_id not in seen:
                            seen.add(child_id)
                            ids.append(child_id)
                            todo.append(child_id)
            query = query.where(exists(select(1).where(ArchiveProfile.subject_id == ArchiveSubject.id,
                                                       ArchiveProfile.department_id.in_(ids))))
        for tag_id in tag_ids:
            query = query.where(exists(select(1).where(ArchiveTag.subject_id == ArchiveSubject.id,
                                                       ArchiveTag.tag_id == tag_id)))
        if unclassified is not None:
            any_profile_value = exists(select(1).where(
                ArchiveProfile.subject_id == ArchiveSubject.id,
                or_(ArchiveProfile.person_type_id.is_not(None), ArchiveProfile.department_id.is_not(None),
                    ArchiveProfile.position_id.is_not(None))))
            has_tags = exists(select(1).where(ArchiveTag.subject_id == ArchiveSubject.id))
            condition = and_(~any_profile_value, ~has_tags)
            query = query.where(condition if unclassified else ~condition)
        subjects = db.scalars(query.order_by(ArchiveSubject.updated_at.desc(), ArchiveSubject.id)).all()
        return [_subject_view(db, subject) for subject in subjects]


def get_subject(dbm: DatabaseManager, actor: AuthUser, subject_id: str) -> dict:
    with dbm.read_session() as db:
        _authorize(db, actor, "subjects.read")
        return _subject_view(db, _get_subject(db, subject_id), detail=True)


def create_subject(dbm: DatabaseManager, actor: AuthUser, payload: dict) -> dict:
    mode = payload.get("mode", "face")
    label = payload["label"].strip()
    if (not label or len(label) > 80
            or any(unicodedata.category(char) == "Cc" for char in label)):
        raise HTTPException(422, "档案名称无效")
    code = payload.get("code")
    code = code.strip() if isinstance(code, str) and code.strip() else None
    if code is not None and not CODE_RE.fullmatch(code):
        raise HTTPException(422, "档案编号格式无效")
    try:
        with _write(dbm) as db:
            user = _authorize(db, actor, "subjects.write")
            if code is None:
                prefix = "P-" if mode == "face" else "O-"
                for _ in range(8):
                    candidate = prefix + uuid4().hex[:20].upper()
                    if not db.scalar(select(exists().where(ArchiveSubject.code == candidate))):
                        code = candidate
                        break
                if code is None:
                    raise HTTPException(503, "暂时无法分配唯一档案编号，请稍后重试")
            subject = ArchiveSubject(code=code, label=label, notes=payload.get("notes", ""),
                                     mode=mode, enabled=payload.get("enabled", True),
                                     created_at=now_ts(), updated_at=now_ts())
            db.add(subject)
            db.flush()
            _apply_profile(db, subject, payload.get("personnel"))
            db.flush()
            _audit(db, user, "subject.create", subject.id)
            result = _subject_view(db, subject)
        return result
    except IntegrityError as exc:
        raise HTTPException(409, "档案编号已存在") from exc


def update_subject(dbm: DatabaseManager, actor: AuthUser, subject_id: str, payload: dict, fields_set: set[str]) -> dict:
    for key in ("label", "notes", "enabled", "mode"):
        if key in fields_set and payload.get(key) is None:
            raise HTTPException(422, f"{key} 不能为 null")
    if "label" in fields_set and (
        not payload["label"].strip() or len(payload["label"].strip()) > 80
        or any(unicodedata.category(char) == "Cc" for char in payload["label"])
    ):
        raise HTTPException(422, "档案名称无效")
    try:
        with _write(dbm) as db:
            user = _authorize(db, actor, "subjects.write")
            subject = _get_subject(db, subject_id)
            target_mode = payload.get("mode") or subject.mode
            if target_mode not in {"face", "object"}:
                raise HTTPException(422, "档案类型无效")
            supplied_personnel = "personnel" in fields_set
            old_profile = _profile_view(db, subject)
            if target_mode == "object" and subject.mode == "face" and old_profile and any(
                old_profile[key] for key in ("external_code", "person_type_id", "department_id", "position_id", "tag_ids")
            ) and not supplied_personnel:
                raise HTTPException(422, "切换为物体档案前须显式清空人员分类")
            if target_mode == "object" and supplied_personnel and payload.get("personnel") is not None:
                raise HTTPException(422, "切换为物体档案前须显式清空人员分类")
            for key in ("label", "notes", "enabled"):
                if key in fields_set:
                    setattr(subject, key, payload[key])
            changed_mode = target_mode != subject.mode
            if changed_mode:
                subject.mode = target_mode
                subject.active_revision = None
                subject.revision += 1
            if supplied_personnel or changed_mode:
                _apply_profile(db, subject, payload.get("personnel"), preserve=False)
            subject.updated_at = now_ts()
            _audit(db, user, "subject.update", subject.id)
            db.flush()
            result = _subject_view(db, subject)
        return result
    except IntegrityError as exc:
        raise HTTPException(409, "档案数据冲突") from exc


def delete_subject(dbm: DatabaseManager, actor: AuthUser, subject_id: str) -> list[Path]:
    with _write(dbm) as db:
        user = _authorize(db, actor, "subjects.write")
        subject = _get_subject(db, subject_id)
        photos = db.scalars(select(ArchivePhoto).where(ArchivePhoto.subject_id == subject_id)).all()
        paths = [_photo_path(dbm, photo.relative_path) for photo in photos]
        db.delete(subject)
        _audit(db, user, "subject.delete", subject_id)
    for path in paths:
        path.unlink(missing_ok=True)
    return paths


def _photo_root(dbm: DatabaseManager, *, create: bool = False) -> Path:
    base = dbm.settings.data_dir.resolve()
    root = base / "personnel_photos"
    if root.is_symlink():
        raise HTTPException(404, "照片文件不可用")
    if not root.exists():
        if not create:
            return root
        root.mkdir(mode=0o700)
    if not root.is_dir() or root.resolve(strict=True) != root:
        raise HTTPException(404, "照片文件不可用")
    return root


def _photo_path(dbm: DatabaseManager, relative_path: str) -> Path:
    root = _photo_root(dbm)
    rel = Path(relative_path)
    if rel.is_absolute() or len(rel.parts) != 2 or any(part in {"", ".", ".."} for part in rel.parts):
        raise HTTPException(404, "照片文件不可用")
    lexical = root / rel
    cursor = root
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise HTTPException(404, "照片文件不可用")
    target = lexical.resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise HTTPException(404, "照片文件不可用") from exc
    return target


def _validate_image(content: bytes) -> tuple[str, str]:
    if not content or len(content) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "图片大小必须在 1 字节至 20 MiB 之间")
    try:
        with Image.open(io.BytesIO(content)) as image:
            fmt = image.format
            image.verify()
        if fmt not in {"JPEG", "PNG"}:
            raise HTTPException(422, "仅支持 JPEG 或 PNG 图片")
        media = "image/jpeg" if fmt == "JPEG" else "image/png"
        ext = ".jpg" if fmt == "JPEG" else ".png"
        return media, ext
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "图片文件损坏或格式无效") from exc


def _safe_filename(filename: str) -> str:
    normalized = filename.replace("\\", "/")
    basename = Path(normalized).name
    printable = "".join(char for char in basename if unicodedata.category(char) != "Cc").strip()
    return printable[:160] or "参考图片"


def upload_photos(dbm: DatabaseManager, actor: AuthUser, subject_id: str,
                  files: list[tuple[str, bytes]]) -> dict:
    if len(files) > MAX_PHOTO_COUNT:
        raise HTTPException(413, "单次最多上传 20 张图片")
    if sum(len(content) for _, content in files) > MAX_PHOTO_BATCH_BYTES:
        raise HTTPException(413, "单次上传图片内容不能超过 63 MiB")
    prepared = []
    errors = []
    for filename, content in files:
        clean_name = _safe_filename(filename)
        try:
            media_type, ext = _validate_image(content)
        except HTTPException as exc:
            errors.append({"filename": clean_name, "status": exc.status_code,
                           "detail": str(exc.detail)})
            continue
        photo_id = uuid4().hex
        relative = f"{subject_id}/{photo_id}{ext}"
        prepared.append((photo_id, clean_name, content, media_type, relative,
                         hashlib.sha256(content).hexdigest()))
    saved: list[Path] = []
    temporary: list[Path] = []
    accepted: list[dict] = []
    try:
        with _write(dbm) as db:
            user = _authorize(db, actor, "subjects.write")
            subject = _get_subject(db, subject_id)
            existing = db.scalar(select(func.count()).select_from(ArchivePhoto)
                                 .where(ArchivePhoto.subject_id == subject_id)) or 0
            existing_digests = set(db.scalars(
                select(ArchivePhoto.digest).where(ArchivePhoto.subject_id == subject_id)
            ).all())
            accepted_digests: set[str] = set()
            _photo_root(dbm, create=True)
            for photo_id, filename, content, media_type, relative, digest in prepared:
                if digest in existing_digests or digest in accepted_digests:
                    errors.append({"filename": filename, "status": 409,
                                   "detail": "相同内容的图片已存在"})
                    continue
                if existing + len(accepted) >= MAX_PHOTO_COUNT:
                    errors.append({"filename": filename, "status": 409,
                                   "detail": "每份档案最多保存 20 张图片"})
                    continue
                path = _photo_path(dbm, relative)
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if path.parent.is_symlink() or path.parent.resolve(strict=True).parent != path.parents[1]:
                    raise HTTPException(404, "照片文件不可用")
                temp = path.with_name(path.name + ".tmp-" + uuid4().hex)
                temporary.append(temp)
                with temp.open("xb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                temp.replace(path)
                temporary.remove(temp)
                saved.append(path)
                db.add(ArchivePhoto(id=photo_id, subject_id=subject.id, filename=filename,
                                    relative_path=relative, digest=digest, media_type=media_type,
                                    size_bytes=len(content), created_at=now_ts()))
                _audit(db, user, "personnel.photo.add", photo_id)
                accepted.append({"id": photo_id, "filename": filename})
                accepted_digests.add(digest)
            db.flush()
            result = {"accepted": accepted, "errors": errors,
                      "photo_count": existing + len(accepted)}
        return result
    except Exception:
        for path in [*temporary, *saved]:
            path.unlink(missing_ok=True)
        raise


def read_photo(dbm: DatabaseManager, actor: AuthUser, subject_id: str, photo_id: str) -> tuple[bytes, str]:
    with dbm.read_session() as db:
        _authorize(db, actor, "subjects.read")
        row = db.get(ArchivePhoto, photo_id)
        if row is None or row.subject_id != subject_id:
            raise HTTPException(404, "找不到照片")
        path = _photo_path(dbm, row.relative_path)
        if not path.is_file() or path.is_symlink():
            raise HTTPException(404, "照片文件不可用")
        return path.read_bytes(), row.media_type


def delete_photo(dbm: DatabaseManager, actor: AuthUser, subject_id: str, photo_id: str) -> None:
    with _write(dbm) as db:
        user = _authorize(db, actor, "subjects.write")
        row = db.get(ArchivePhoto, photo_id)
        if row is None or row.subject_id != subject_id:
            raise HTTPException(404, "找不到照片")
        path = _photo_path(dbm, row.relative_path)
        db.delete(row)
        _audit(db, user, "personnel.photo.delete", photo_id)
    path.unlink(missing_ok=True)


def rebuild_unavailable(dbm: DatabaseManager, actor: AuthUser, subject_id: str) -> None:
    with dbm.read_session() as db:
        _authorize(db, actor, "subjects.write")
        _get_subject(db, subject_id)
    raise HTTPException(503, "身份模板重建服务不可用；当前 app 不具备档案身份模板存储与重建后端")
