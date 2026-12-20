"""FastAPI 依赖注入：容器获取、会话校验与角色守卫。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import HTTPException, Request

from app.services.security_service import AuthUser, SESSION_COOKIE

if TYPE_CHECKING:
    from app.application import AppContainer


def get_container(request: Request) -> "AppContainer":
    return request.app.state.container


def extract_token(request: Request) -> str | None:
    cookie_token = request.cookies.get(SESSION_COOKIE)
    if cookie_token:
        return cookie_token
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return request.query_params.get("token")


def optional_user(request: Request) -> AuthUser | None:
    container = get_container(request)
    return container.security.get_user_by_token(extract_token(request))


def require_user(request: Request) -> AuthUser:
    user = optional_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录或重新验证会话")
    return user


def require_admin(request: Request) -> AuthUser:
    user = require_user(request)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="仅管理员可执行该操作或访问合规管理端")
    return user
