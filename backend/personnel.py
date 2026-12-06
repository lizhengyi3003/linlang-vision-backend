"""Archive metadata only: classification never changes recognition or auth roles."""

from typing import Literal
import unicodedata

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing_extensions import Annotated

from .db import PersonnelProfile, PersonnelTag, PersonnelTerm, Subject, engine, identifier, log, write
from .security import Actor, actor_for_session, authorize, require

Kind = Literal["person_type", "department", "position", "tag"]
KINDS = ("person_type", "department", "position", "tag")
TermId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
router = APIRouter(prefix="/api/personnel/dictionaries", tags=["personnel"])
read = require("subjects.read")
MANAGE = ("subjects.read", "subjects.write", "accounts.manage")
manage = require(*MANAGE)


class PersonnelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_code: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    person_type_id: TermId | None = None
    department_id: TermId | None = None
    position_id: TermId | None = None
    tag_ids: list[TermId] = Field(default_factory=list, max_length=20)

    @field_validator("external_code")
    @classmethod
    def blank_external_code(cls, value):
        return value or None

    @field_validator("tag_ids")
    @classmethod
    def unique_tags(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("标签不能重复")
        return value

    def empty(self):
        return not (self.external_code or self.person_type_id or self.department_id or self.position_id or self.tag_ids)


class TermInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    enabled: bool = True
    parent_id: TermId | None = None

    @field_validator("name")
    @classmethod
    def normalized_name(cls, value):
        value = unicodedata.normalize("NFC", value)
        if any(unicodedata.category(c).startswith("C") for c in value):
            raise ValueError("分类名称不能包含控制字符")
        return value


def term_index(db: Session):
    return {term.id: term for term in db.scalars(select(PersonnelTerm))}


def selectable(term: PersonnelTerm, terms: dict) -> bool:
    seen = set()
    while term is not None:
        if not term.enabled or term.id in seen:
            return False
        seen.add(term.id)
        if term.parent_id is None:
            return True
        term = terms.get(term.parent_id)
    return False


def term_record(term: PersonnelTerm, terms: dict) -> dict:
    return {"id": term.id, "kind": term.kind, "name": term.name, "parent_id": term.parent_id,
            "enabled": term.enabled, "selectable": selectable(term, terms)}


def find_term(terms: dict, term_id: str, kind: str):
    term = terms.get(term_id)
    if term is None or term.kind != kind:
        raise HTTPException(422, "分类项不存在或类别不符")
    return term


def personnel_views(db: Session, subjects: list[Subject]) -> dict:
    """Batch optional metadata without changing the old subject-list envelope."""
    result = {subject.id: None for subject in subjects}
    ids = [subject.id for subject in subjects if subject.mode == "face"]
    if not ids:
        return result
    terms, profiles, tags = term_index(db), {}, {}
    for offset in range(0, len(ids), 400):
        chunk = ids[offset:offset + 400]
        profiles.update({p.subject_id: p for p in db.scalars(
            select(PersonnelProfile).where(PersonnelProfile.subject_id.in_(chunk)))})
        for tag in db.scalars(select(PersonnelTag).where(PersonnelTag.subject_id.in_(chunk))):
            tags.setdefault(tag.subject_id, []).append(tag.tag_id)
    for subject_id in ids:
        profile = profiles.get(subject_id)
        item = {key: getattr(profile, key, None) for key in (
            "external_code", "person_type_id", "department_id", "position_id")}
        item["tag_ids"] = sorted(tags.get(subject_id, []))
        for kind in ("person_type", "department", "position"):
            term = terms.get(item[kind + "_id"])
            item[kind] = term_record(term, terms) if term else None
        item["tags"] = [term_record(terms[key], terms) for key in item["tag_ids"]]
        result[subject_id] = item
    return result


def apply_personnel(db: Session, subject: Subject, data: PersonnelInput | None) -> None:
    data = data or PersonnelInput()
    if subject.mode != "face" and not data.empty():
        raise HTTPException(422, "物体档案不能设置人员分类")
    current = db.get(PersonnelProfile, subject.id)
    old_tags = set(db.scalars(select(PersonnelTag.tag_id).where(PersonnelTag.subject_id == subject.id)))
    terms = term_index(db)
    for kind in ("person_type", "department", "position"):
        term_id = getattr(data, kind + "_id")
        if term_id is not None:
            term = find_term(terms, term_id, kind)
            if term_id != getattr(current, kind + "_id", None) and not selectable(term, terms):
                raise HTTPException(409, "分类项已停用，不能新分配")
    for term_id in data.tag_ids:
        term = find_term(terms, term_id, "tag")
        if term_id not in old_tags and not selectable(term, terms):
            raise HTTPException(409, "分类项已停用，不能新分配")
    db.execute(delete(PersonnelTag).where(PersonnelTag.subject_id == subject.id))
    if data.empty():
        if current is not None:
            db.delete(current)
        return
    if current is None:
        current = PersonnelProfile(subject_id=subject.id)
        db.add(current)
    for key in ("external_code", "person_type_id", "department_id", "position_id"):
        setattr(current, key, getattr(data, key))
    for term_id in data.tag_ids:
        db.add(PersonnelTag(subject_id=subject.id, tag_id=term_id))


def allocate_code(db: Session, mode: str) -> str:
    # Call only inside write()'s BEGIN IMMEDIATE. The DB unique constraint is
    # still authoritative; names/categories never form part of this identifier.
    for _ in range(8):
        code = ("P-" if mode == "face" else "O-") + identifier()[:20].upper()
        if db.scalar(select(Subject.id).where(Subject.code == code)) is None:
            return code
    raise HTTPException(503, "暂时无法生成档案编号，请重试")


def filter_subjects(db: Session, query, *, q=None, person_type_id=None, department_id=None,
                    position_id=None, tag_ids=(), unclassified=None, include_subdepartments=False):
    if include_subdepartments and department_id is None:
        raise HTTPException(422, "包含子部门时必须选择部门")
    if len(set(tag_ids)) != len(tag_ids):
        raise HTTPException(422, "标签不能重复")
    query = query.outerjoin(PersonnelProfile, PersonnelProfile.subject_id == Subject.id)
    if q and (text := q.strip()):
        query = query.where(or_(Subject.code.icontains(text, autoescape=True),
                                Subject.label.icontains(text, autoescape=True),
                                PersonnelProfile.external_code.icontains(text, autoescape=True)))
    criteria = {"person_type": person_type_id, "department": department_id, "position": position_id}
    if any(value is not None for value in criteria.values()) or tag_ids or unclassified is not None:
        query = query.where(Subject.mode == "face")
    terms = term_index(db) if any(value is not None for value in criteria.values()) or tag_ids else {}
    for kind, value in criteria.items():
        if value is None:
            continue
        find_term(terms, value, kind)
        values = {value}
        if kind == "department" and include_subdepartments:
            while children := {t.id for t in terms.values() if t.parent_id in values} - values:
                values.update(children)
        query = query.where(getattr(PersonnelProfile, kind + "_id").in_(values))
    for value in tag_ids:
        find_term(terms, value, "tag")
        query = query.where(exists().where(PersonnelTag.subject_id == Subject.id, PersonnelTag.tag_id == value))
    if unclassified is not None:
        classified = or_(PersonnelProfile.person_type_id.is_not(None), PersonnelProfile.department_id.is_not(None),
                         PersonnelProfile.position_id.is_not(None), exists().where(PersonnelTag.subject_id == Subject.id))
        query = query.where(~classified if unclassified else classified)
    return query


def validate_parent(terms, kind, term_id, parent_id):
    if kind != "department" and parent_id is not None:
        raise HTTPException(422, "仅部门可设置上级")
    seen = {term_id}
    while parent_id is not None:
        if parent_id in seen:
            raise HTTPException(422, "部门层级不能形成循环")
        seen.add(parent_id)
        parent_id = find_term(terms, parent_id, "department").parent_id


@router.get("")
def list_dictionaries(actor: Actor = Depends(read)):
    with Session(engine) as db:
        terms = term_index(db)
        return {kind: [term_record(t, terms) for t in sorted(terms.values(), key=lambda t: (t.name_key, t.id))
                       if t.kind == kind] for kind in KINDS}


@router.post("/{kind}", status_code=201)
def create_term(kind: Kind, payload: TermInput, actor: Actor = Depends(manage)):
    try:
        with write() as db:
            authorize(actor_for_session(db, actor.session_id), *MANAGE)
            terms = term_index(db)
            term_id = identifier()
            validate_parent(terms, kind, term_id, payload.parent_id)
            term = PersonnelTerm(id=term_id, kind=kind, name=payload.name, name_key=payload.name.casefold(),
                                 enabled=payload.enabled, parent_id=payload.parent_id)
            db.add(term)
            db.flush()
            terms[term.id] = term
            result = term_record(term, terms)
            log(db, actor.username, "personnel.dictionary.create", term.id)
        return result
    except IntegrityError as exc:
        raise HTTPException(409, "同类别同上级的分类名称已存在") from exc


@router.put("/{kind}/{term_id}")
def update_term(kind: Kind, term_id: str, payload: TermInput, actor: Actor = Depends(manage)):
    try:
        with write() as db:
            authorize(actor_for_session(db, actor.session_id), *MANAGE)
            terms = term_index(db)
            term = terms.get(term_id)
            if term is None or term.kind != kind:
                raise HTTPException(404, "找不到分类项")
            validate_parent(terms, kind, term_id, payload.parent_id)
            term.name, term.name_key = payload.name, payload.name.casefold()
            term.enabled, term.parent_id = payload.enabled, payload.parent_id
            db.flush()
            result = term_record(term, terms)
            log(db, actor.username, "personnel.dictionary.update", term_id)
        return result
    except IntegrityError as exc:
        raise HTTPException(409, "同类别同上级的分类名称已存在") from exc


@router.delete("/{kind}/{term_id}", status_code=204)
def delete_term(kind: Kind, term_id: str, actor: Actor = Depends(manage)):
    with write() as db:
        authorize(actor_for_session(db, actor.session_id), *MANAGE)
        term = db.get(PersonnelTerm, term_id)
        if term is None or term.kind != kind:
            raise HTTPException(404, "找不到分类项")
        referenced = (db.scalar(select(PersonnelProfile.subject_id).where(or_(
            PersonnelProfile.person_type_id == term_id, PersonnelProfile.department_id == term_id,
            PersonnelProfile.position_id == term_id)).limit(1)) is not None
            or db.scalar(select(PersonnelTag.subject_id).where(PersonnelTag.tag_id == term_id).limit(1)) is not None
            or db.scalar(select(PersonnelTerm.id).where(PersonnelTerm.parent_id == term_id).limit(1)) is not None)
        if referenced:
            raise HTTPException(409, "分类项仍被档案或子部门引用，请停用")
        db.delete(term)
        log(db, actor.username, "personnel.dictionary.delete", term_id)
    return Response(status_code=204)
