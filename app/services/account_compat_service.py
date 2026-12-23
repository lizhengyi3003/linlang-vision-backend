"""Fixed-role SPA account projections over the current app identity store."""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Iterator

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.database import DatabaseManager
from app.models.entities import User, UserSession, now_ts
from app.services.live_service import CAPABILITIES
from app.services.security_service import AuthUser, SecurityService

PERMISSION_LABELS = {
    "accounts.manage": "管理账号",
    "alerts.read": "查看告警",
    "alerts.review": "复核告警",
    "camera.publish": "上传摄像头画面",
    "camera.read": "查看摄像头",
    "subjects.read": "查看识别档案",
    "subjects.write": "管理识别档案",
}
ROLE_NAMES = {"admin": "管理员", "officer": "普通关员"}
ACCOUNT_FIELDS = frozenset({"username", "role_id", "enabled", "password"})


@contextmanager
def _write(dbm: DatabaseManager) -> Iterator[Session]:
    """Serialize identity rechecks, last-admin checks and the entire mutation."""
    db = dbm.SessionLocal()
    try:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _authorize(db: Session, actor: AuthUser) -> User:
    if actor.role != "admin":
        raise HTTPException(403, "仅管理员可管理账号")
    row = db.execute(
        select(User, UserSession).join(UserSession, UserSession.user_id == User.id)
        .where(User.id == actor.id, UserSession.token == actor.session_token)
    ).first()
    if row is None:
        raise HTTPException(401, "请先登录或重新验证会话")
    user, session = row
    if (not user.enabled or session.revoked or session.expires_at <= now_ts()
            or user.role != actor.role or user.username != actor.username):
        raise HTTPException(401, "请先登录或重新验证会话")
    if "accounts.manage" not in CAPABILITIES.get(user.role, frozenset()):
        raise HTTPException(403, "仅管理员可管理账号")
    return user


def _view(user: User) -> dict:
    return {"id": str(user.id), "username": user.username,
            "role_id": user.role, "enabled": bool(user.enabled)}


def _ensure_admin_remains(db: Session, row: User, *, role: str, enabled: bool) -> None:
    """Shared by both account entrypoints while holding the SQLite write lock."""
    if row.role == "admin" and row.enabled and (role != "admin" or not enabled):
        count = db.scalar(select(func.count()).select_from(User)
                          .where(User.role == "admin", User.enabled.is_(True)))
        if count <= 1:
            raise HTTPException(409, "必须保留至少一个启用的管理员账号")


def _validate(payload: dict, *, create: bool) -> dict:
    if type(payload) is not dict or payload.keys() - ACCOUNT_FIELDS:
        raise HTTPException(422, "账号请求字段无效")
    if create and not {"username", "role_id", "password"} <= payload.keys():
        raise HTTPException(422, "创建账号需要用户名、角色和密码")
    values = dict(payload)
    for field in ("username", "role_id", "password"):
        if field in values and type(values[field]) is not str:
            raise HTTPException(422, "账号文本字段类型无效")
    if "enabled" in values and type(values["enabled"]) is not bool:
        raise HTTPException(422, "账号启用状态必须为布尔值")
    if "role_id" in values and values["role_id"] not in ROLE_NAMES:
        raise HTTPException(400, "角色仅支持管理员或普通关员")
    if "username" in values:
        # Native account creation trims and rejects an empty username. Update
        # compares the original string with the stored, immutable username.
        if not values["username"].strip():
            raise HTTPException(400, "用户名不能为空")
        if create:
            values["username"] = values["username"].strip()
    if "password" in values and len(values["password"]) < 6:
        raise HTTPException(400, "密码不能为空且不少于 6 位")
    return values


def _target_id(value: str) -> int:
    if (type(value) is not str or re.fullmatch(r"[1-9][0-9]{0,18}", value) is None
            or int(value) > 2**63 - 1):
        raise HTTPException(422, "账号编号无效")
    return int(value)


class AccountCompatService:
    def __init__(self, db: DatabaseManager, security: SecurityService, presence) -> None:
        self.db = db
        self.security = security
        self.presence = presence

    def roles(self, actor: AuthUser) -> dict:
        with self.db.read_session() as db:
            _authorize(db, actor)
        return {
            "roles": [{"id": role, "name": label, "permissions": sorted(CAPABILITIES[role]),
                       "preset": True} for role, label in ROLE_NAMES.items()],
            "permissions": dict(PERMISSION_LABELS),
        }

    def list(self, actor: AuthUser) -> list[dict]:
        with self.db.read_session() as db:
            _authorize(db, actor)
            return [_view(row) for row in db.scalars(select(User).order_by(User.id))]

    def create(self, actor: AuthUser, payload: dict) -> dict:
        values = _validate(payload, create=True)
        # Hashing is preparation, never authorization. The write transaction
        # below rereads the live actor and session after hashing completes.
        password_hash = self.security.hash_password(values["password"])
        try:
            with _write(self.db) as db:
                current = _authorize(db, actor)
                row = User(username=values["username"], role=values["role_id"],
                           enabled=values.get("enabled", True), password_hash=password_hash)
                db.add(row)
                db.flush()
                self.db.record_audit(db, actor_id=current.id, actor_name=current.username,
                                     action="account.create", target=row.username,
                                     detail={"role": row.role, "enabled": row.enabled})
                result = _view(row)
        except IntegrityError as exc:
            raise HTTPException(409, "用户名已存在，请使用其他用户名") from exc
        self.presence.broadcast_metrics()
        return result

    def update(self, actor: AuthUser, account_id: str, payload: dict) -> dict:
        target_id = _target_id(account_id)
        values = _validate(payload, create=False)
        password_hash = (self.security.hash_password(values["password"])
                         if "password" in values else None)
        with _write(self.db) as db:
            current = _authorize(db, actor)
            row = db.get(User, target_id)
            if row is None:
                raise HTTPException(404, "账号不存在")
            if "username" in values and values["username"] != row.username:
                raise HTTPException(400, "账号用户名不可修改")
            role = values.get("role_id", row.role)
            enabled = values.get("enabled", row.enabled)
            if row.id == current.id:
                if not enabled:
                    raise HTTPException(400, "当前登录的管理员账号不可被禁用或强制下线")
                if password_hash is not None:
                    raise HTTPException(400, "当前登录账号不可在此重置密码")
            _ensure_admin_remains(db, row, role=role, enabled=enabled)
            changes = []
            if role != row.role:
                row.role = role
                changes.append("role_id")
            if enabled != row.enabled:
                row.enabled = enabled
                changes.append("enabled")
            if password_hash is not None:
                row.password_hash = password_hash
                changes.append("password")
            if changes:
                row.updated_at = now_ts()
                self.security.revoke_all_user_sessions(db, row.id)
                self.db.record_audit(db, actor_id=current.id, actor_name=current.username,
                                     action="account.update", target=row.username,
                                     detail={"fields": changes, "role": row.role, "enabled": row.enabled})
            result = _view(row)
        # Only committed changes may end live resources. Failure above cannot
        # disconnect a user or leave a partial password/session/audit mutation.
        if changes:
            self.presence.force_disconnect_user(target_id, reason="账号信息已更新，请重新登录")
        return result
