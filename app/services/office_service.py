"""FR-06 缉私办通即时通信服务（消息落库、入群提示、图片上传与告警一键推送）。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from app.config import AppSettings
from app.models.database import DatabaseManager
from app.models.entities import OfficeMessage, now_ts
from app.services.presence_service import PresenceHub
from app.services.security_service import AuthUser
from app.services.vision_service import VisionService


class OfficeService:
    def __init__(self, settings: AppSettings, db: DatabaseManager, presence: PresenceHub) -> None:
        self.settings = settings
        self.db = db
        self.presence = presence

    def serialize_message(self, row: OfficeMessage) -> dict[str, Any]:
        file_missing = False
        file_url = ""
        if row.file_path:
            full = self.settings.data_dir / row.file_path
            if full.is_file():
                file_url = f"/api/files/{row.file_path}"
            else:
                file_missing = True
        return {
            "id": row.id,
            "sender_id": row.sender_id,
            "sender_name": row.sender_name,
            "sender_role": row.sender_role,
            "msg_type": row.msg_type,
            "content": row.content,
            "file_name": row.file_name,
            "file_url": file_url,
            "file_missing": file_missing,
            "screening_item_id": row.screening_item_id,
            "alert_push_seq": row.alert_push_seq,
            "created_at": row.created_at,
        }

    def list_recent_messages(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self.db.read_session() as db:
            rows = db.scalars(
                select(OfficeMessage).order_by(OfficeMessage.created_at.desc()).limit(limit)
            ).all()
        return [self.serialize_message(r) for r in reversed(rows)]

    def record_join_notice(self, user_id: int, username: str, role: str) -> dict[str, Any]:
        with self.db.session() as db:
            row = OfficeMessage(
                sender_id=user_id,
                sender_name=username,
                sender_role=role,
                msg_type="system",
                content=f"{username} 加入了群聊",
                created_at=now_ts(),
            )
            db.add(row)
            db.flush()
            payload = self.serialize_message(row)
        self.presence.broadcast_office_message(payload)
        return payload

    def send_text_or_emoji(self, actor: AuthUser, *, msg_type: str, content: str) -> dict[str, Any]:
        if msg_type not in ("text", "emoji"):
            raise ValueError("消息类型无效")
        cleaned = content.strip()
        if not cleaned:
            raise ValueError("消息内容不能为空")
        if len(cleaned) > 4000:
            raise ValueError("消息长度超出限制")
        with self.db.session() as db:
            row = OfficeMessage(
                sender_id=actor.id,
                sender_name=actor.username,
                sender_role=actor.role,
                msg_type=msg_type,
                content=cleaned,
                created_at=now_ts(),
            )
            db.add(row)
            db.flush()
            payload = self.serialize_message(row)
        self.presence.broadcast_office_message(payload)
        return payload

    def send_image(self, actor: AuthUser, *, filename: str, raw_bytes: bytes, caption: str = "") -> dict[str, Any]:
        if not raw_bytes:
            raise ValueError("图片内容为空")
        if len(raw_bytes) > self.settings.max_chat_image_bytes:
            raise ValueError("图片大小不能超过 10MB")
        # 校验为合法图片
        VisionService.decode_image_bytes(raw_bytes)
        safe_name = os.path.basename(filename or "image.jpg")
        ext = Path(safe_name).suffix.lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            ext = ".jpg"
        stored = self.settings.uploads_dir / f"chat_{uuid4().hex[:12]}{ext}"
        stored.write_bytes(raw_bytes)
        rel = str(stored.relative_to(self.settings.data_dir)).replace("\\", "/")

        with self.db.session() as db:
            row = OfficeMessage(
                sender_id=actor.id,
                sender_name=actor.username,
                sender_role=actor.role,
                msg_type="image",
                content=caption.strip(),
                file_name=safe_name,
                file_path=rel,
                created_at=now_ts(),
            )
            db.add(row)
            db.flush()
            payload = self.serialize_message(row)
        self.presence.broadcast_office_message(payload)
        return payload

    def send_alert_capture(
        self,
        actor: AuthUser,
        *,
        screening_item_id: str,
        file_path: str,
        file_name: str,
        source_label: str,
        push_seq: int,
        note: str = "",
    ) -> dict[str, Any]:
        prefix = "【嫌疑人告警抓拍】" if push_seq <= 1 else f"【再次通知 #{push_seq} · 同一告警】"
        summary = f"{prefix}检出目标「{self.settings.target_label}」｜来源：{source_label}"
        if note.strip():
            summary = f"{summary}｜备注：{note.strip()}"
        with self.db.session() as db:
            row = OfficeMessage(
                sender_id=actor.id,
                sender_name=actor.username,
                sender_role=actor.role,
                msg_type="alert",
                content=summary,
                file_name=file_name,
                file_path=file_path,
                screening_item_id=screening_item_id,
                alert_push_seq=push_seq,
                created_at=now_ts(),
            )
            db.add(row)
            db.flush()
            payload = self.serialize_message(row)
        self.presence.broadcast_office_message(payload)
        return payload
