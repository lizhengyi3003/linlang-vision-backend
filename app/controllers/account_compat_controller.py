"""Read-only preset roles and atomic app-native account compatibility routes."""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Request

from app.controllers.deps import get_container, require_admin
from app.services.account_compat_service import AccountCompatService
from app.services.security_service import AuthUser

router = APIRouter(prefix="/api")


def _service(request: Request) -> AccountCompatService:
    container = get_container(request)
    return AccountCompatService(container.db, container.security, container.presence)


@router.get("/roles")
def roles(request: Request, actor: AuthUser = Depends(require_admin)):
    return _service(request).roles(actor)


@router.get("/accounts")
def accounts(request: Request, actor: AuthUser = Depends(require_admin)):
    return _service(request).list(actor)


@router.post("/accounts", status_code=201)
def create_account(request: Request, payload: dict = Body(...), actor: AuthUser = Depends(require_admin)):
    return _service(request).create(actor, payload)


@router.put("/accounts/{account_id}")
def update_account(account_id: str, request: Request, payload: dict = Body(...),
                   actor: AuthUser = Depends(require_admin)):
    return _service(request).update(actor, account_id, payload)
