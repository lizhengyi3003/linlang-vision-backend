"""FR-09/10/11/12/13 合规管理端控制器。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.controllers.deps import get_container, require_admin
from app.services.security_service import AuthUser

router = APIRouter(prefix="/api/admin")


class UserCreatePayload(BaseModel):
    username: str
    role: str = "officer"
    password: str


class ResetPasswordPayload(BaseModel):
    password: str


class UserStatusPayload(BaseModel):
    enabled: bool


class LlmConfigPayload(BaseModel):
    api_base: str
    api_key: str = ""
    model_name: str
    system_prompt: str = ""


class AnnotationCreatePayload(BaseModel):
    screening_item_id: str
    label: str  # 周sir | false_positive
    bbox: list[list[float]] | None = None
    notes: str = ""


class ModelActivatePayload(BaseModel):
    modes: list[str] | None = None


@router.get("/overview")
def admin_overview(request: Request, actor: AuthUser = Depends(require_admin)):
    container = get_container(request)
    metrics = container.metrics.build_metrics()
    return {
        "admin_username": actor.username,
        "accounts": metrics["accounts"],
        "online": metrics["online"],
        "models": container.vision.model_status_summary(),
        "system_config": container.admin.get_system_config(),
        "updated_at": metrics["updated_at"],
    }


@router.get("/users")
def admin_list_users(
    request: Request,
    keyword: str = Query(""),
    role: str = Query(""),
    status: str = Query(""),
    actor: AuthUser = Depends(require_admin),
):
    return {"users": get_container(request).admin.list_users(actor, keyword=keyword, role=role, status=status)}


@router.post("/users", status_code=201)
def admin_create_user(payload: UserCreatePayload, request: Request, actor: AuthUser = Depends(require_admin)):
    try:
        return get_container(request).admin.create_user(
            actor,
            username=payload.username,
            role=payload.role,
            password=payload.password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/users/{user_id}/reset-password")
def admin_reset_password(
    user_id: int,
    payload: ResetPasswordPayload,
    request: Request,
    actor: AuthUser = Depends(require_admin),
):
    try:
        return get_container(request).admin.reset_password(actor, user_id, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/users/{user_id}/status")
def admin_set_user_status(
    user_id: int,
    payload: UserStatusPayload,
    request: Request,
    actor: AuthUser = Depends(require_admin),
):
    try:
        return get_container(request).admin.set_user_enabled(actor, user_id, payload.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/chat-audit")
def admin_chat_audit(
    request: Request,
    start_ts: float | None = Query(None),
    end_ts: float | None = Query(None),
    sender: str = Query(""),
    msg_type: str = Query(""),
    keyword: str = Query(""),
    limit: int = Query(200, ge=1, le=500),
    actor: AuthUser = Depends(require_admin),
):
    rows = get_container(request).admin.query_chat_audit(
        actor,
        start_ts=start_ts,
        end_ts=end_ts,
        sender=sender,
        msg_type=msg_type,
        keyword=keyword,
        limit=limit,
    )
    return {"messages": rows, "total": len(rows)}


@router.get("/llm-config")
def admin_get_llm_config(request: Request, _actor: AuthUser = Depends(require_admin)):
    return get_container(request).admin.get_llm_config()


@router.put("/llm-config")
def admin_save_llm_config(payload: LlmConfigPayload, request: Request, actor: AuthUser = Depends(require_admin)):
    try:
        return get_container(request).admin.save_llm_config(
            actor,
            api_base=payload.api_base,
            api_key=payload.api_key,
            model_name=payload.model_name,
            system_prompt=payload.system_prompt,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/annotations")
def admin_list_annotations(request: Request, _actor: AuthUser = Depends(require_admin)):
    return {"samples": get_container(request).admin.list_annotations()}


@router.post("/annotations", status_code=201)
def admin_create_annotation(payload: AnnotationCreatePayload, request: Request, actor: AuthUser = Depends(require_admin)):
    try:
        return get_container(request).admin.create_annotation(
            actor,
            screening_item_id=payload.screening_item_id,
            label=payload.label,
            bbox=payload.bbox,
            notes=payload.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/annotations/export")
def admin_export_annotations(request: Request, actor: AuthUser = Depends(require_admin)):
    try:
        zip_path, count = get_container(request).admin.export_training_dataset(actor)
        return FileResponse(
            path=zip_path,
            media_type="application/zip",
            filename=zip_path.name,
            headers={"X-Sample-Count": str(count)},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/models")
def admin_list_models(request: Request, _actor: AuthUser = Depends(require_admin)):
    container = get_container(request)
    return {
        "versions": container.admin.list_model_versions(),
        "active_summary": container.vision.model_status_summary(),
    }


@router.post("/models", status_code=201)
async def admin_register_model(
    request: Request,
    tier: str = Form(...),
    version_name: str = Form(...),
    file_path: str = Form(""),
    notes: str = Form(""),
    file: UploadFile | None = File(default=None),
    actor: AuthUser = Depends(require_admin),
):
    upload_bytes = None
    upload_name = ""
    if file is not None and file.filename:
        upload_bytes = await file.read()
        upload_name = file.filename
    try:
        return get_container(request).admin.register_model_version(
            actor,
            tier=tier,
            version_name=version_name,
            file_path=file_path,
            upload_bytes=upload_bytes,
            upload_filename=upload_name,
            notes=notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/models/{version_id}/activate")
def admin_activate_model(
    version_id: str,
    payload: ModelActivatePayload,
    request: Request,
    actor: AuthUser = Depends(require_admin),
):
    try:
        return get_container(request).admin.activate_model_version(actor, version_id, modes=payload.modes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/system-config")
def admin_get_system_config(request: Request, _actor: AuthUser = Depends(require_admin)):
    return get_container(request).admin.get_system_config()


@router.post("/system-config")
async def admin_update_system_config(
    request: Request,
    system_name: str = Form(...),
    workbench_footer: str = Form(""),
    admin_footer: str = Form(""),
    icon: UploadFile | None = File(default=None),
    actor: AuthUser = Depends(require_admin),
):
    icon_bytes = None
    icon_name = ""
    if icon is not None and icon.filename:
        icon_bytes = await icon.read()
        icon_name = icon.filename
    try:
        return get_container(request).admin.update_system_config(
            actor,
            system_name=system_name,
            workbench_footer=workbench_footer,
            admin_footer=admin_footer,
            icon_bytes=icon_bytes,
            icon_filename=icon_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/audit-logs")
def admin_audit_logs(request: Request, limit: int = Query(100, ge=1, le=500), _actor: AuthUser = Depends(require_admin)):
    return {"logs": get_container(request).admin.list_audit_logs(limit=limit)}
