"""Current-app compatibility routes for PR #5 personnel/archive screens."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from typing_extensions import Annotated as TypeAnnotated
from typing import Literal
import unicodedata

from app.controllers.deps import get_container, require_user
from app.services.personnel_service import (
    MAX_PHOTO_BATCH_BYTES, MAX_PHOTO_BYTES, create_dictionary, create_subject,
    delete_dictionary, delete_photo,
    delete_subject, get_subject, list_dictionaries, list_subjects, read_photo,
    rebuild_unavailable, update_dictionary, update_subject, upload_photos,
)
from app.services.security_service import AuthUser

router = APIRouter()
ShortId = TypeAnnotated[str, StringConstraints(min_length=1, max_length=64)]
Label = TypeAnnotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class PersonnelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_code: TypeAnnotated[str, StringConstraints(strip_whitespace=True, max_length=80)] | None = None
    person_type_id: ShortId | None = None
    department_id: ShortId | None = None
    position_id: ShortId | None = None
    tag_ids: list[ShortId] = Field(default_factory=list, max_length=20)


class SubjectCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Label
    notes: TypeAnnotated[str, StringConstraints(max_length=2000)] = ""
    enabled: bool = True
    mode: Literal["face", "object"] = "face"
    code: TypeAnnotated[str, StringConstraints(strip_whitespace=True, max_length=32)] | None = None
    personnel: PersonnelPayload | None = None

    @field_validator("label")
    @classmethod
    def label_has_no_controls(cls, value: str) -> str:
        if any(unicodedata.category(char) == "Cc" for char in value):
            raise ValueError("档案名称不能包含控制字符")
        return value


class SubjectUpdatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Label | None = None
    notes: TypeAnnotated[str, StringConstraints(max_length=2000)] | None = None
    enabled: bool | None = None
    mode: Literal["face", "object"] | None = None
    personnel: PersonnelPayload | None = None

    @field_validator("label")
    @classmethod
    def label_has_no_controls(cls, value: str | None) -> str | None:
        if value is not None and any(unicodedata.category(char) == "Cc" for char in value):
            raise ValueError("档案名称不能包含控制字符")
        return value


class DictionaryPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Label
    enabled: bool = True
    parent_id: ShortId | None = None

    @field_validator("name")
    @classmethod
    def name_has_no_controls(cls, value: str) -> str:
        if any(unicodedata.category(char) == "Cc" for char in value):
            raise ValueError("分类名称不能包含控制字符")
        return value


@router.get("/api/personnel/dictionaries")
def dictionaries(request: Request, actor: AuthUser = Depends(require_user)):
    return list_dictionaries(get_container(request).db, actor)


@router.post("/api/personnel/dictionaries/{kind}", status_code=201)
def dictionary_create(kind: str, payload: DictionaryPayload, request: Request,
                      actor: AuthUser = Depends(require_user)):
    return create_dictionary(get_container(request).db, actor, kind, payload.model_dump())


@router.put("/api/personnel/dictionaries/{kind}/{term_id}")
def dictionary_update(kind: str, term_id: str, payload: DictionaryPayload, request: Request,
                      actor: AuthUser = Depends(require_user)):
    return update_dictionary(get_container(request).db, actor, kind, term_id, payload.model_dump())


@router.delete("/api/personnel/dictionaries/{kind}/{term_id}", status_code=204)
def dictionary_delete(kind: str, term_id: str, request: Request,
                      actor: AuthUser = Depends(require_user)):
    delete_dictionary(get_container(request).db, actor, kind, term_id)
    return Response(status_code=204)


@router.get("/api/subjects")
def subjects_list(request: Request, actor: AuthUser = Depends(require_user),
                  mode: str | None = None, enabled: bool | None = None,
                  q: Annotated[str | None, Query(max_length=80)] = None,
                  person_type_id: ShortId | None = None, department_id: ShortId | None = None,
                  position_id: ShortId | None = None,
                  tag_id: Annotated[list[ShortId] | None, Query(max_length=20)] = None,
                  unclassified: bool | None = None, include_subdepartments: bool = False):
    if mode is not None and mode not in {"face", "object"}:
        raise HTTPException(422, "档案类型无效")
    return list_subjects(get_container(request).db, actor, mode=mode, enabled=enabled, q=q,
                         person_type_id=person_type_id, department_id=department_id,
                         position_id=position_id, tag_ids=tag_id or (), unclassified=unclassified,
                         include_subdepartments=include_subdepartments)


@router.post("/api/subjects", status_code=201)
def subject_create(payload: SubjectCreatePayload, request: Request,
                   actor: AuthUser = Depends(require_user)):
    if payload.mode not in {"face", "object"}:
        raise HTTPException(422, "档案类型无效")
    return create_subject(get_container(request).db, actor, payload.model_dump())


@router.get("/api/subjects/{subject_id}")
def subject_detail(subject_id: str, request: Request, actor: AuthUser = Depends(require_user)):
    return get_subject(get_container(request).db, actor, subject_id)


@router.put("/api/subjects/{subject_id}")
def subject_update(subject_id: str, payload: SubjectUpdatePayload, request: Request,
                   actor: AuthUser = Depends(require_user)):
    if payload.mode is not None and payload.mode not in {"face", "object"}:
        raise HTTPException(422, "档案类型无效")
    return update_subject(get_container(request).db, actor, subject_id,
                          payload.model_dump(exclude_unset=True), set(payload.model_fields_set))


@router.delete("/api/subjects/{subject_id}", status_code=204)
def subject_delete(subject_id: str, request: Request, actor: AuthUser = Depends(require_user)):
    delete_subject(get_container(request).db, actor, subject_id)
    return Response(status_code=204)


@router.post("/api/subjects/{subject_id}/photos", status_code=201)
async def subject_photo_add(subject_id: str, request: Request,
                            file: UploadFile = File(...), actor: AuthUser = Depends(require_user)):
    content = await file.read(20 * 1024 * 1024 + 1)
    await file.close()
    result = upload_photos(get_container(request).db, actor, subject_id,
                           [(file.filename or "参考图片", content)])
    if not result["accepted"]:
        item_error = result["errors"][0] if result["errors"] else {
            "status": 422, "detail": "图片未被接受",
        }
        raise HTTPException(status_code=item_error["status"], detail=item_error["detail"])
    return {"id": result["accepted"][0]["id"]}


@router.post("/api/subjects/{subject_id}/photos/batch", status_code=201)
async def subject_photo_batch(subject_id: str, request: Request,
                              files: Annotated[list[UploadFile], File(...)],
                              actor: AuthUser = Depends(require_user)):
    if len(files) > 20:
        for file in files:
            await file.close()
        raise HTTPException(413, "单次最多上传 20 张图片")
    try:
        content = []
        total = 0
        for file in files:
            remaining = MAX_PHOTO_BATCH_BYTES - total
            limit = min(MAX_PHOTO_BYTES + 1, remaining + 1)
            data = await file.read(limit)
            if len(data) > remaining:
                raise HTTPException(413, "单次上传图片内容不能超过 63 MiB")
            total += len(data)
            content.append((file.filename or "参考图片", data))
    finally:
        for file in files:
            await file.close()
    return upload_photos(get_container(request).db, actor, subject_id, content)


@router.get("/api/subjects/{subject_id}/photos/{photo_id}")
def subject_photo_get(subject_id: str, photo_id: str, request: Request,
                      actor: AuthUser = Depends(require_user)):
    content, media_type = read_photo(get_container(request).db, actor, subject_id, photo_id)
    return Response(content, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.delete("/api/subjects/{subject_id}/photos/{photo_id}", status_code=204)
def subject_photo_delete(subject_id: str, photo_id: str, request: Request,
                         actor: AuthUser = Depends(require_user)):
    delete_photo(get_container(request).db, actor, subject_id, photo_id)
    return Response(status_code=204)


@router.post("/api/subjects/{subject_id}/rebuild", status_code=202)
def subject_rebuild(subject_id: str, request: Request, actor: AuthUser = Depends(require_user)):
    rebuild_unavailable(get_container(request).db, actor, subject_id)
