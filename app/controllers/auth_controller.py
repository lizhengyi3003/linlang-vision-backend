"""FR-01 / FR-02 认证会话接口、受保护文件访问以及前后台 HTML 页面入口。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

from app.controllers.deps import get_container, optional_user, require_user
from app.services.security_service import AuthUser, SESSION_COOKIE
from app.services.live_service import LiveService

router = APIRouter()


class LoginPayload(BaseModel):
    username: str
    password: str


def _template_ctx(request: Request, user: AuthUser | None = None, **extra):
    container = get_container(request)
    sys_cfg = container.admin.get_system_config()
    return {
        "request": request,
        "user": user,
        "sys_cfg": sys_cfg,
        "csp_nonce": getattr(request.state, "csp_nonce", ""),
        "ws_port": container.settings.ws_port,
        "ws_token_query_enabled": container.settings.ws_token_query_enabled,
        "ws_public_base": container.settings.ws_public_base,
        "workbench_version": container.settings.workbench_version,
        "admin_version": container.settings.admin_version,
        **extra,
    }


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    user = optional_user(request)
    if user is not None:
        return RedirectResponse(url="/", status_code=302)
    container = get_container(request)
    return container.templates.TemplateResponse(request=request, name="login.html", context=_template_ctx(request))


@router.get("/", response_class=HTMLResponse)
def workbench_page(request: Request):
    user = optional_user(request)
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    container = get_container(request)
    return container.templates.TemplateResponse(
        request=request,
        name="index.html",
        context=_template_ctx(request, user=user, active_page="workbench"),
    )


@router.get("/big-screen", response_class=HTMLResponse)
def big_screen_page(request: Request):
    user = optional_user(request)
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    container = get_container(request)
    from_admin = request.query_params.get("from") == "admin" and user.is_admin
    return container.templates.TemplateResponse(
        request=request,
        name="big_screen.html",
        context=_template_ctx(request, user=user, from_admin=from_admin),
    )


def _render_admin_page(request: Request, template_name: str, active_nav: str):
    user = optional_user(request)
    if user is None:
        return RedirectResponse(url="/login", status_code=302)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="普通关员无权访问合规管理端")
    container = get_container(request)
    return container.templates.TemplateResponse(
        request=request,
        name=template_name,
        context=_template_ctx(request, user=user, active_nav=active_nav),
    )


@router.get("/admin", response_class=HTMLResponse)
@router.get("/admin/overview", response_class=HTMLResponse)
def admin_overview_page(request: Request):
    return _render_admin_page(request, "admin/overview.html", "overview")


@router.get("/admin/users", response_class=HTMLResponse)
def admin_users_page(request: Request):
    return _render_admin_page(request, "admin/users.html", "users")


@router.get("/admin/chat-audit", response_class=HTMLResponse)
def admin_chat_audit_page(request: Request):
    return _render_admin_page(request, "admin/chat_audit.html", "chat_audit")


@router.get("/admin/llm-config", response_class=HTMLResponse)
def admin_llm_config_page(request: Request):
    return _render_admin_page(request, "admin/llm_config.html", "llm_config")


@router.get("/admin/annotations", response_class=HTMLResponse)
def admin_annotations_page(request: Request):
    return _render_admin_page(request, "admin/annotations.html", "annotations")


@router.post("/api/auth/login")
def api_login(payload: LoginPayload, request: Request, response: Response):
    return _login(payload, request, response, compat=False)


@router.post("/api/login")
def api_compat_login(payload: LoginPayload, request: Request, response: Response):
    return _login(payload, request, response, compat=True)


def _login(payload: LoginPayload, request: Request, response: Response, *, compat: bool):
    container = get_container(request)
    user, err = container.security.authenticate(payload.username, payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail=err or "登录失败")
    if compat:
        try:
            identity = _compat_identity(user)
        except HTTPException:
            # authenticate has already issued this session. Revoke only it.
            container.security.logout(user.session_token)
            raise
    response.set_cookie(
        key=SESSION_COOKIE,
        value=user.session_token,
        httponly=True,
        samesite="lax",
        max_age=container.settings.session_ttl_seconds,
        path="/",
        secure=container.settings.session_cookie_secure,
    )
    if compat:
        return identity
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "role_label": user.role_label,
        "token": user.session_token,
    }


@router.post("/api/auth/logout")
@router.post("/api/logout")
def api_logout(request: Request, response: Response, actor: AuthUser = Depends(require_user)):
    container = get_container(request)
    container.security.logout(actor.session_token, actor=actor)
    container.presence.force_disconnect_user(actor.id, reason="用户已退出登录")
    response.delete_cookie(SESSION_COOKIE, path="/", secure=container.settings.session_cookie_secure)
    return {"ok": True}


@router.get("/api/auth/me")
def api_me(request: Request, actor: AuthUser = Depends(require_user)):
    container = get_container(request)
    return {
        "id": actor.id,
        "username": actor.username,
        "role": actor.role,
        "role_label": actor.role_label,
        "is_admin": actor.is_admin,
        # Public same-origin WebSocket mode authenticates with the HttpOnly
        # cookie; do not expose the session token to page JavaScript there.
        "ws_token": actor.session_token if container.settings.ws_token_query_enabled else None,
        "ws_port": container.settings.ws_port,
        "ws_public_base": container.settings.ws_public_base,
        "ws_token_query_enabled": container.settings.ws_token_query_enabled,
        "system_config": container.admin.get_system_config(),
    }


@router.get("/api/me")
def api_compat_me(actor: AuthUser = Depends(require_user)):
    """PR5 projection over the current app identity; never creates a legacy session."""
    return _compat_identity(actor)


def _compat_identity(actor: AuthUser):
    permissions = LiveService.permissions(actor.role)
    if permissions is None:
        raise HTTPException(status_code=403, detail="当前账号角色不受支持")
    return {
        "id": str(actor.id),
        "username": actor.username,
        "role": actor.role,
        "role_id": actor.role,
        "permissions": sorted(permissions),
    }


@router.get("/api/system/config")
def api_system_config(request: Request):
    return get_container(request).admin.get_system_config()


@router.get("/api/files/{file_path:path}")
def api_serve_file(file_path: str, request: Request):
    container = get_container(request)
    # 系统图标允许登录页公开读取，其他上传与抓拍需已登录校验
    norm = Path(file_path).as_posix().lstrip("/")
    sys_cfg = container.admin.get_system_config()
    is_public_icon = bool(sys_cfg.get("icon_url")) and sys_cfg["icon_url"] == f"/api/files/{norm}"
    if not is_public_icon:
        require_user(request)

    base = container.settings.data_dir.resolve()
    target = (base / norm).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="非法文件路径") from exc
    # 禁止直接读取数据库或密钥文件
    if target.name.startswith(".") or target.suffix.lower() in {".sqlite3", ".db", ".key"}:
        raise HTTPException(status_code=403, detail="无权访问系统内部文件")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="原图或文件不可用")
    return FileResponse(target)
