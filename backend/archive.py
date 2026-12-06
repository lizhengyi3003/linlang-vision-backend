import hashlib
from pathlib import Path, PurePath
from tempfile import TemporaryDirectory

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, StringConstraints, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing_extensions import Annotated

from .db import Alert, Photo, Subject, Template, TemplateJob, engine, identifier, log, remove_files, timestamp, write
from .personnel import PersonnelInput, TermId, allocate_code, apply_personnel, filter_subjects, personnel_views
from .runtime import queue_job
from .security import Actor, require
from .settings import BATCH_LIMIT, DATA, MAX_IMAGE, PHOTO_LIMIT, DetectionMode
from .vision import InvalidImage, decode, jpeg

router = APIRouter(prefix="/api/subjects", tags=["subjects"])
read = require("subjects.read")
edit = require("subjects.read", "subjects.write")


class SubjectEdit(BaseModel):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    notes: Annotated[str, StringConstraints(max_length=2000)] = ""
    enabled: bool = True
    mode: DetectionMode | None = None
    personnel: PersonnelInput | None = None


class SubjectCreate(SubjectEdit):
    code: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32,
                                          pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")] | None = None
    mode: DetectionMode = "face"

    @field_validator("code", mode="before")
    @classmethod
    def blank_code(cls, value):
        return None if isinstance(value, str) and not value.strip() else value


def subject_record(subject: Subject, personnel: dict | None) -> dict:
    return {
        "id": subject.id, "code": subject.code, "label": subject.label,
        "notes": subject.notes, "enabled": subject.enabled, "mode": subject.mode, "revision": subject.revision,
        "active_revision": subject.active_revision, "created_at": subject.created_at,
        "updated_at": subject.updated_at,
        "personnel": personnel,
    }


def get_subject(db: Session, subject_id: str) -> Subject:
    subject = db.get(Subject, subject_id)
    if subject is None:
        raise HTTPException(404, "找不到档案")
    return subject


@router.get("")
def list_subjects(actor: Actor = Depends(read), mode: DetectionMode | None = None, enabled: bool | None = None,
                  q: Annotated[str | None, Query(max_length=80)] = None,
                  person_type_id: TermId | None = None, department_id: TermId | None = None,
                  position_id: TermId | None = None,
                  tag_id: Annotated[list[TermId] | None, Query(max_length=20)] = None,
                  unclassified: bool | None = None, include_subdepartments: bool = False):
    with Session(engine) as db:
        query = filter_subjects(db, select(Subject), q=q, person_type_id=person_type_id,
                                department_id=department_id, position_id=position_id, tag_ids=tag_id or (),
                                unclassified=unclassified, include_subdepartments=include_subdepartments)
        if mode is not None:
            query = query.where(Subject.mode == mode)
        if enabled is not None:
            query = query.where(Subject.enabled == enabled)
        subjects = list(db.scalars(query.order_by(Subject.updated_at.desc())))
        views = personnel_views(db, subjects)
        return [subject_record(subject, views[subject.id]) for subject in subjects]


@router.post("", status_code=201)
def create_subject(payload: SubjectCreate, actor: Actor = Depends(edit)):
    try:
        with write() as db:
            values = payload.model_dump(exclude={"code", "personnel"})
            subject = Subject(**values, code=payload.code or allocate_code(db, payload.mode))
            db.add(subject)
            db.flush()
            apply_personnel(db, subject, payload.personnel)
            db.flush()
            log(db, actor.username, "subject.create", subject.id)
            result = subject_record(subject, personnel_views(db, [subject])[subject.id])
        return result
    except IntegrityError as exc:
        raise HTTPException(409, "档案编号已存在") from exc


@router.get("/{subject_id}")
def subject_detail(subject_id: str, actor: Actor = Depends(read)):
    with Session(engine) as db:
        subject = get_subject(db, subject_id)
        photos = db.scalars(select(Photo).where(Photo.subject_id == subject_id)
                            .order_by(Photo.created_at)).all()
        jobs = db.scalars(select(TemplateJob).where(TemplateJob.subject_id == subject_id)
                          .order_by(TemplateJob.created_at.desc()).limit(20)).all()
        return {
            **subject_record(subject, personnel_views(db, [subject])[subject.id]),
            "photo_limit": PHOTO_LIMIT,
            "batch_limit": BATCH_LIMIT,
            "photos": [{"id": p.id, "filename": p.filename, "created_at": p.created_at} for p in photos],
            "jobs": [{"id": j.id, "revision": j.revision, "state": j.state, "error": j.error,
                      "progress": j.progress, "total": j.total, "issues": j.issues, "mode": j.mode,
                      "created_at": j.created_at, "finished_at": j.finished_at} for j in jobs],
        }


@router.put("/{subject_id}")
async def update_subject(subject_id: str, payload: SubjectEdit, request: Request, actor: Actor = Depends(edit)):
    with write() as db:
        subject = get_subject(db, subject_id)
        changed_mode = payload.mode is not None and payload.mode != subject.mode
        if changed_mode and payload.mode == "object" and "personnel" not in payload.model_fields_set:
            view = personnel_views(db, [subject])[subject.id]
            if view and any(view[key] for key in (
                "external_code", "person_type_id", "department_id", "position_id", "tag_ids")):
                raise HTTPException(422, "切换为物体档案前须显式清空人员分类")
        if changed_mode:
            subject.mode = payload.mode
        if "personnel" in payload.model_fields_set or changed_mode:
            apply_personnel(db, subject, payload.personnel)
        subject.label, subject.notes, subject.enabled = payload.label, payload.notes, payload.enabled
        subject.updated_at = timestamp()
        if changed_mode:
            subject.active_revision = None
            queue_job(db, subject)
        log(db, actor.username, "subject.update", subject_id)
        db.flush()
        result = subject_record(subject, personnel_views(db, [subject])[subject.id])
    request.app.state.runtime.invalidate_gallery()
    if changed_mode:
        request.app.state.runtime.jobs_changed.set()
    return result


@router.delete("/{subject_id}", status_code=204)
async def delete_subject(subject_id: str, request: Request, actor: Actor = Depends(edit)):
    with write() as db:
        subject = get_subject(db, subject_id)
        photo_paths = [DATA / path for path in db.scalars(
            select(Photo.path).where(Photo.subject_id == subject_id)
        )]
        db.execute(update(Alert).where(Alert.subject_id == subject_id).values(subject_id=None))
        db.execute(delete(TemplateJob).where(TemplateJob.subject_id == subject_id))
        db.execute(delete(Template).where(Template.subject_id == subject_id))
        db.execute(delete(Photo).where(Photo.subject_id == subject_id))
        db.delete(subject)
        log(db, actor.username, "subject.delete", subject_id)
    request.app.state.runtime.jobs_changed.set()
    request.app.state.runtime.invalidate_gallery()
    remove_files(photo_paths)
    return Response(status_code=204)


async def read_upload(file: UploadFile) -> bytes:
    try:
        content = await file.read(MAX_IMAGE + 1)
        if len(content) > MAX_IMAGE:
            raise HTTPException(413, "图片大小上限为 10 MiB")
        return content
    finally:
        await file.close()


def import_batch(subject_id: str, files: list[UploadFile], actor: Actor) -> dict:
    with Session(engine) as db:
        get_subject(db, subject_id)
    errors = []
    accepted = []
    saved = []
    with TemporaryDirectory(prefix="upload-", dir=DATA) as directory:
        temporary = Path(directory)
        staged = []
        for file in files:
            name = PurePath((file.filename or "参考图片").replace("\\", "/")).name[:160]
            try:
                raw = file.file.read(MAX_IMAGE + 1)
                if len(raw) > MAX_IMAGE:
                    errors.append({"filename": name, "status": 413, "detail": "图片大小上限为 10 MiB"})
                    continue
                sanitized = jpeg(decode(raw))
            except InvalidImage as exc:
                errors.append({"filename": name, "status": 422, "detail": str(exc)})
                continue
            photo_id = identifier()
            (temporary / photo_id).write_bytes(sanitized)
            staged.append((photo_id, name, hashlib.sha256(sanitized).hexdigest()))
        try:
            with write() as db:
                subject = get_subject(db, subject_id)
                digests = db.scalars(select(Photo.digest).where(Photo.subject_id == subject_id)).all()
                known, count = set(digests), len(digests)
                for photo_id, name, digest in staged:
                    detail = ""
                    if digest in known:
                        detail = "此图片已登记，请使用不同图片"
                    elif count >= PHOTO_LIMIT:
                        detail = f"每份档案最多保存 {PHOTO_LIMIT} 张图片"
                    if detail:
                        errors.append({"filename": name, "status": 409, "detail": detail})
                        continue
                    relative = f"subjects/{subject.id}/{photo_id}.jpg"
                    destination = DATA / relative
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    (temporary / photo_id).replace(destination)
                    saved.append(destination)
                    db.add(Photo(id=photo_id, subject_id=subject.id, filename=name,
                                 path=relative, digest=digest))
                    known.add(digest)
                    count += 1
                    accepted.append({"id": photo_id, "filename": name})
                    log(db, actor.username, "photo.add", photo_id)
                if accepted:
                    queue_job(db, subject)
                revision = subject.revision
        except Exception:
            remove_files(saved)
            raise
    return {"accepted": accepted, "errors": errors, "revision": revision, "photo_count": count}


async def save_uploads(subject_id: str, files: list[UploadFile], request: Request, actor: Actor) -> dict:
    try:
        result = await run_in_threadpool(import_batch, subject_id, files, actor)
    finally:
        for file in files:
            await file.close()
    if result["accepted"]:
        request.app.state.runtime.jobs_changed.set()
    return result


@router.post("/{subject_id}/photos", status_code=201)
async def add_photo(subject_id: str, file: UploadFile, request: Request, actor: Actor = Depends(edit)):
    result = await save_uploads(subject_id, [file], request, actor)
    if result["errors"]:
        error = result["errors"][0]
        raise HTTPException(error["status"], error["detail"])
    return {"id": result["accepted"][0]["id"]}


@router.post("/{subject_id}/photos/batch", status_code=201)
async def add_photos(subject_id: str, files: list[UploadFile], request: Request, actor: Actor = Depends(edit)):
    if len(files) > BATCH_LIMIT:
        raise HTTPException(413, f"单次最多上传 {BATCH_LIMIT} 张图片")
    return await save_uploads(subject_id, files, request, actor)


def photo_record(db: Session, subject_id: str, photo_id: str) -> Photo:
    photo = db.get(Photo, photo_id)
    if photo is None or photo.subject_id != subject_id:
        raise HTTPException(404, "找不到照片")
    return photo


def image_response(content: bytes) -> Response:
    return Response(content, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/{subject_id}/photos/{photo_id}")
def get_photo(subject_id: str, photo_id: str, actor: Actor = Depends(read)):
    with Session(engine) as db:
        photo = photo_record(db, subject_id, photo_id)
        try:
            return image_response((DATA / photo.path).read_bytes())
        except FileNotFoundError as exc:
            raise HTTPException(404, "照片文件不可用") from exc


@router.delete("/{subject_id}/photos/{photo_id}", status_code=204)
async def delete_photo(subject_id: str, photo_id: str, request: Request, actor: Actor = Depends(edit)):
    with write() as db:
        subject = get_subject(db, subject_id)
        photo = photo_record(db, subject_id, photo_id)
        path = DATA / photo.path
        db.delete(photo)
        subject.active_revision = None
        db.execute(delete(Template).where(Template.subject_id == subject_id))
        queue_job(db, subject)
        log(db, actor.username, "photo.delete", photo_id)
    request.app.state.runtime.jobs_changed.set()
    request.app.state.runtime.invalidate_gallery()
    remove_files([path])
    return Response(status_code=204)


@router.post("/{subject_id}/rebuild", status_code=202)
async def rebuild(subject_id: str, request: Request, actor: Actor = Depends(edit)):
    with write() as db:
        subject = get_subject(db, subject_id)
        queue_job(db, subject)
        log(db, actor.username, "template.retry", subject_id)
    request.app.state.runtime.jobs_changed.set()
    return {"revision": subject.revision}
