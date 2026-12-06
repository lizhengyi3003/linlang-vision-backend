from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing_extensions import Annotated

from .db import Account, Audit, Login, Role, engine, log, write
from .security import (
    COOKIE, PERMISSIONS, Actor, actor_for_session, actor_view, authorize, create_login,
    current_actor, password_hash, require,
)

router = APIRouter(prefix="/api")
username_type = Annotated[str, StringConstraints(min_length=2, max_length=48,
                                                pattern=r"^[A-Za-z0-9_.-]+$")]
password_type = Annotated[str, StringConstraints(min_length=10, max_length=128)]
manage_accounts = require("accounts.manage")
manage_roles = require("roles.manage")


class LoginBody(BaseModel):
    username: username_type
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class AccountEdit(BaseModel):
    role_id: str
    enabled: bool = True
    password: password_type | None = None


class AccountCreate(AccountEdit):
    username: username_type
    password: password_type


class RoleEdit(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    permissions: list[str]


@router.post("/login")
def login(payload: LoginBody, request: Request, response: Response):
    return actor_view(create_login(payload.username, payload.password, response, request.url.scheme == "https"))


@router.post("/logout", status_code=204)
def logout(response: Response, actor: Actor = Depends(current_actor)):
    with write() as db:
        db.execute(delete(Login).where(Login.id == actor.session_id))
        log(db, actor.username, "account.logout", actor.id)
    response.delete_cookie(COOKIE)
    response.status_code = 204
    return response


@router.get("/me")
def me(actor: Actor = Depends(current_actor)):
    return actor_view(actor)


def account_record(account: Account) -> dict:
    return {"id": account.id, "username": account.username,
            "role_id": account.role_id, "enabled": account.enabled}


def role_record(role: Role) -> dict:
    return {"id": role.id, "name": role.name, "permissions": role.permissions, "preset": role.preset}


def allowed_role(db: Session, role_id: str, actor: Actor) -> Role:
    role = db.get(Role, role_id)
    if role is None:
        raise HTTPException(422, "角色不存在")
    if not actor.permissions.issuperset(role.permissions):
        raise HTTPException(403, "所选角色的权限超出当前账号的授权范围")
    return role


@router.get("/accounts")
def accounts(actor: Actor = Depends(manage_accounts)):
    with Session(engine) as db:
        return [account_record(row) for row in db.scalars(select(Account).order_by(Account.username))]


@router.post("/accounts", status_code=201)
def create_account(payload: AccountCreate, actor: Actor = Depends(manage_accounts)):
    hashed = password_hash(payload.password)
    try:
        with write() as db:
            actor = authorize(actor_for_session(db, actor.session_id), "accounts.manage")
            allowed_role(db, payload.role_id, actor)
            account = Account(username=payload.username, password=hashed, role_id=payload.role_id,
                              enabled=payload.enabled)
            db.add(account)
            db.flush()
            log(db, actor.username, "account.create", account.id)
        return account_record(account)
    except IntegrityError as exc:
        raise HTTPException(409, "用户名已存在") from exc


@router.put("/accounts/{account_id}")
def update_account(account_id: str, payload: AccountEdit, actor: Actor = Depends(manage_accounts)):
    hashed = password_hash(payload.password) if payload.password else None
    with write() as db:
        actor = authorize(actor_for_session(db, actor.session_id), "accounts.manage")
        account = db.get(Account, account_id)
        if account is None:
            raise HTTPException(404, "找不到账号")
        allowed_role(db, account.role_id, actor)
        allowed_role(db, payload.role_id, actor)
        if account.id == actor.id and not payload.enabled:
            raise HTTPException(409, "不能停用当前登录账号")
        if account.enabled and account.role_id == "administrator" and (
            payload.role_id != "administrator" or not payload.enabled
        ):
            administrators = db.scalar(select(func.count()).select_from(Account).where(
                Account.role_id == "administrator", Account.enabled.is_(True)
            ))
            if administrators < 2:
                raise HTTPException(409, "请保留至少一个启用的管理员")
        account.role_id, account.enabled = payload.role_id, payload.enabled
        if hashed:
            account.password = hashed
        if not account.enabled or hashed:
            db.execute(delete(Login).where(Login.account_id == account_id))
        log(db, actor.username, "account.update", account_id)
    return account_record(account)


@router.get("/roles")
def roles(actor: Actor = Depends(current_actor)):
    if actor.permissions.isdisjoint({"accounts.manage", "roles.manage"}):
        raise HTTPException(403, "当前账号没有此权限")
    with Session(engine) as db:
        return {"permissions": PERMISSIONS, "roles": [role_record(row) for row in db.scalars(
            select(Role).order_by(Role.preset.desc(), Role.name)
        )]}


def save_role(payload: RoleEdit, actor: Actor, role_id: str | None = None) -> dict:
    permissions = set(payload.permissions)
    if permissions.difference(PERMISSIONS):
        raise HTTPException(422, "包含未知权限")
    try:
        with write() as db:
            actor = authorize(actor_for_session(db, actor.session_id), "roles.manage")
            if permissions.difference(actor.permissions):
                raise HTTPException(403, "所选权限超出当前账号的授权范围")
            if role_id:
                role = allowed_role(db, role_id, actor)
                if role.preset:
                    raise HTTPException(409, "可新建自定义角色用于调整权限")
                role.name, role.permissions = payload.name, sorted(permissions)
            else:
                role = Role(name=payload.name, permissions=sorted(permissions))
                db.add(role)
            db.flush()
            log(db, actor.username, "role.update" if role_id else "role.create", role.id)
        return role_record(role)
    except IntegrityError as exc:
        raise HTTPException(409, "角色名称已存在") from exc


@router.post("/roles", status_code=201)
def create_role(payload: RoleEdit, actor: Actor = Depends(manage_roles)):
    return save_role(payload, actor)


@router.put("/roles/{role_id}")
def update_role(role_id: str, payload: RoleEdit, actor: Actor = Depends(manage_roles)):
    return save_role(payload, actor, role_id)


@router.get("/audit")
def audit(actor: Actor = Depends(require("audit.read"))):
    with Session(engine) as db:
        return [{"id": row.id, "actor": row.actor, "action": row.action,
                 "target": row.target, "created_at": row.created_at}
                for row in db.scalars(select(Audit).order_by(Audit.created_at.desc()).limit(250))]
