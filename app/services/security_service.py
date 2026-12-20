"""安全服务：密码哈希、会话令牌、密钥加密掩码与权限守卫。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import AppSettings
from app.models.database import DatabaseManager
from app.models.entities import User, UserSession, now_ts

SESSION_COOKIE = "smuggling_session"


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    role: str
    enabled: bool
    session_token: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def role_label(self) -> str:
        return "管理员" if self.role == "admin" else "普通关员"


class SecurityService:
    def __init__(self, settings: AppSettings, db: DatabaseManager) -> None:
        self.settings = settings
        self.db = db
        self._fernet = self._build_fernet()

    def _build_fernet(self) -> Fernet:
        raw_secret = self.settings.secret_key.strip()
        if not raw_secret:
            key_file = self.settings.data_dir / ".secret.key"
            if key_file.is_file():
                raw_secret = key_file.read_text(encoding="utf-8").strip()
            else:
                raw_secret = Fernet.generate_key().decode("ascii")
                key_file.write_text(raw_secret, encoding="utf-8")
        try:
            return Fernet(raw_secret.encode("ascii"))
        except Exception:
            digest = hashlib.sha256(raw_secret.encode("utf-8")).digest()
            return Fernet(base64.urlsafe_b64encode(digest))

    @staticmethod
    def hash_password(password: str) -> str:
        salt = secrets.token_bytes(16)
        derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
        return f"scrypt${base64.b64encode(salt).decode('ascii')}${base64.b64encode(derived).decode('ascii')}"

    @staticmethod
    def verify_password(password: str, stored_hash: str) -> bool:
        try:
            algo, salt_b64, key_b64 = stored_hash.split("$", 2)
            if algo != "scrypt":
                return False
            salt = base64.b64decode(salt_b64.encode("ascii"))
            expected = base64.b64decode(key_b64.encode("ascii"))
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=len(expected))
            return hmac.compare_digest(actual, expected)
        except Exception:
            return False

    def encrypt_secret(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_secret(self, token: str) -> str:
        if not token:
            return ""
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken:
            return ""

    @staticmethod
    def mask_secret(plaintext: str) -> str:
        if not plaintext:
            return ""
        if len(plaintext) <= 6:
            return "*" * len(plaintext)
        return f"{plaintext[:3]}{'*' * max(4, len(plaintext) - 7)}{plaintext[-4:]}"

    def authenticate(self, username: str, password: str) -> tuple[AuthUser | None, str]:
        uname = username.strip()
        if not uname or not password:
            return None, "请输入用户名和密码"
        with self.db.session() as db:
            user = db.scalar(select(User).where(User.username == uname))
            if user is None or not self.verify_password(password, user.password_hash):
                return None, "用户名或密码错误"
            if not user.enabled:
                return None, "该账号已被禁用，无法登录"
            token = secrets.token_urlsafe(32)
            db.add(UserSession(
                token=token,
                user_id=user.id,
                expires_at=now_ts() + self.settings.session_ttl_seconds,
                revoked=False,
            ))
            self.db.record_audit(
                db,
                actor_id=user.id,
                actor_name=user.username,
                action="account.login",
                target=user.username,
                detail={"role": user.role},
            )
            return AuthUser(
                id=user.id,
                username=user.username,
                role=user.role,
                enabled=user.enabled,
                session_token=token,
            ), ""

    def get_user_by_token(self, token: str | None) -> AuthUser | None:
        if not token:
            return None
        with self.db.read_session() as db:
            row = db.get(UserSession, token)
            if row is None or row.revoked or row.expires_at <= now_ts():
                return None
            user = db.get(User, row.user_id)
            if user is None or not user.enabled:
                return None
            return AuthUser(
                id=user.id,
                username=user.username,
                role=user.role,
                enabled=user.enabled,
                session_token=token,
            )

    def logout(self, token: str, actor: AuthUser | None = None) -> None:
        with self.db.session() as db:
            row = db.get(UserSession, token)
            if row is not None:
                row.revoked = True
            if actor is not None:
                self.db.record_audit(
                    db,
                    actor_id=actor.id,
                    actor_name=actor.username,
                    action="account.logout",
                    target=actor.username,
                )

    def revoke_all_user_sessions(self, db: Session, user_id: int) -> None:
        db.execute(
            update(UserSession)
            .where(UserSession.user_id == user_id, UserSession.revoked == False)  # noqa: E712
            .values(revoked=True)
        )
