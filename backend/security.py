import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Account, Login, Role, engine, log, timestamp, write
from .settings import ORIGINS

COOKIE = "port_session"
PERMISSIONS = {
    "accounts.manage": "管理账号",
    "roles.manage": "管理角色",
    "subjects.read": "查看档案",
    "subjects.write": "编辑档案",
    "camera.read": "查看摄像头",
    "camera.publish": "发布摄像头",
    "alerts.read": "查看告警",
    "alerts.review": "复核告警",
    "agent.use": "使用智能体",
    "audit.read": "查看审计日志",
}
PRESETS = {
    "administrator": ("管理员", list(PERMISSIONS)),
    "operator": ("值班员", ["subjects.read", "camera.read", "camera.publish",
                        "alerts.read", "alerts.review", "agent.use"]),
    "auditor": ("审计员", ["audit.read"]),
}
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")


@dataclass(frozen=True)
class Actor:
    id: str
    username: str
    role: str
    role_id: str
    permissions: frozenset[str]
    session_id: str


def presets(db: Session) -> None:
    for key, (name, permissions) in PRESETS.items():
        if db.get(Role, key) is None:
            db.add(Role(id=key, name=name, permissions=permissions, preset=True))
    db.flush()


def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = secrets.token_bytes(16) if salt is None else salt
    value = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)
    return f"{salt.hex()}:{value.hex()}"


def password_matches(password: str, stored: str | None) -> bool:
    dummy = "00" * 16 + ":" + "00" * 64
    stored_hash = stored or dummy
    return hmac.compare_digest(
        password_hash(password, bytes.fromhex(stored_hash.split(":")[0])), stored_hash
    )


def actor_for_session(db: Session, session_id: str) -> Actor | None:
    result = db.execute(
        select(Account, Role).join(Login, Login.account_id == Account.id)
        .join(Role, Role.id == Account.role_id)
        .where(Login.id == session_id, Login.expires_at > timestamp(), Account.enabled.is_(True))
    ).first()
    if result is not None:
        account, role = result
        return Actor(account.id, account.username, role.name, role.id,
                     frozenset(role.permissions), session_id)
    return None


def authenticate(token: str | None) -> Actor | None:
    if not token or not TOKEN_RE.fullmatch(token):
        return None
    with Session(engine) as db:
        return actor_for_session(db, hashlib.sha256(token.encode()).hexdigest())


def authorize(actor: Actor | None, *permissions: str) -> Actor:
    if actor is None:
        raise HTTPException(401, "请先登录")
    if not actor.permissions.issuperset(permissions):
        raise HTTPException(403, "当前账号没有此权限")
    return actor


def current_actor(request: Request) -> Actor:
    return authorize(authenticate(request.cookies.get(COOKIE)))


def require(*permissions: str):
    def check(request: Request) -> Actor:
        return authorize(authenticate(request.cookies.get(COOKIE)), *permissions)
    return check


def valid_origin(origin: str | None) -> bool:
    return origin in ORIGINS


def create_login(username: str, password: str, response: Response, secure: bool) -> Actor:
    with Session(engine) as db:
        account = db.scalar(select(Account).where(Account.username == username))
        verified_hash = account.password if account and account.enabled else None
        if not password_matches(password, verified_hash) or account is None or not account.enabled:
            raise HTTPException(401, "用户名或密码错误")
        account_id = account.id
    token = secrets.token_urlsafe(32)
    session_id = hashlib.sha256(token.encode()).hexdigest()
    with write() as db:
        account = db.get(Account, account_id)
        if not account or not account.enabled or account.password != verified_hash:
            raise HTTPException(401, "请重新登录")
        db.add(Login(id=session_id, account_id=account.id, expires_at=timestamp() + 8 * 3600))
        log(db, username, "account.login", account.id)
        db.flush()
        actor = authorize(actor_for_session(db, session_id))
    response.set_cookie(COOKIE, token, max_age=8 * 3600, httponly=True, samesite="strict", secure=secure)
    return actor


def actor_view(actor: Actor) -> dict:
    return {"id": actor.id, "username": actor.username, "role": actor.role,
            "role_id": actor.role_id, "permissions": sorted(actor.permissions)}
