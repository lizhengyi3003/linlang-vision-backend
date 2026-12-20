"""FR-07 缉私智能体服务：OpenAI 兼容接口 + 视觉语言大模型单图研判 + 会话留存与清空。"""
from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import httpx
from sqlalchemy import select, update

from app.config import AppSettings, DEFAULT_SYSTEM_PROMPT, MANDATORY_DISCLAIMER
from app.models.database import DatabaseManager
from app.models.entities import AgentMessage, LlmConfig, now_ts
from app.services.security_service import AuthUser, SecurityService
from app.services.vision_service import VisionService


class AgentService:
    def __init__(
        self,
        settings: AppSettings,
        db: DatabaseManager,
        security: SecurityService,
        llm_transport: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.security = security
        self._llm_transport = llm_transport

    def set_llm_transport(
        self,
        transport: Callable[[str, dict[str, str], dict[str, Any]], dict[str, Any]] | None,
    ) -> None:
        self._llm_transport = transport

    def _serialize(self, row: AgentMessage) -> dict[str, Any]:
        img_url = ""
        if row.image_path and (self.settings.data_dir / row.image_path).is_file():
            img_url = f"/api/files/{row.image_path}"
        return {
            "id": row.id,
            "role": row.role,
            "content": row.content,
            "image_name": row.image_name,
            "image_url": img_url,
            "created_at": row.created_at,
        }

    def list_history(self, actor: AuthUser) -> list[dict[str, Any]]:
        with self.db.read_session() as db:
            rows = db.scalars(
                select(AgentMessage)
                .where(AgentMessage.user_id == actor.id, AgentMessage.cleared == False)  # noqa: E712
                .order_by(AgentMessage.created_at.asc())
            ).all()
        return [self._serialize(r) for r in rows]

    def clear_history(self, actor: AuthUser) -> int:
        """FR-07 规则 5：仅清空当前账号的智能体可见会话，不影响办通消息与筛查历史。"""
        with self.db.session() as db:
            res = db.execute(
                update(AgentMessage)
                .where(AgentMessage.user_id == actor.id, AgentMessage.cleared == False)  # noqa: E712
                .values(cleared=True)
            )
            return int(res.rowcount or 0)

    def _load_active_llm_config(self) -> tuple[str, str, str, str]:
        with self.db.read_session() as db:
            cfg = db.get(LlmConfig, 1)
            if cfg is None:
                return "", "", "", DEFAULT_SYSTEM_PROMPT
            api_base = cfg.api_base.strip().rstrip("/")
            api_key = self.security.decrypt_secret(cfg.api_key_encrypted).strip()
            model_name = cfg.model_name.strip()
            prompt = cfg.system_prompt.strip() or DEFAULT_SYSTEM_PROMPT
            return api_base, api_key, model_name, prompt

    def ask(
        self,
        actor: AuthUser,
        *,
        question: str,
        images: list[tuple[str, bytes]] | None = None,
    ) -> dict[str, Any]:
        imgs = images or []
        text = (question or "").strip()
        if not text and not imgs:
            raise ValueError("请输入提问内容或附带一张研判图片")
        if len(imgs) > 1:
            raise ValueError("单次提问最多只能附带 1 张图片")

        image_rel = ""
        image_name = ""
        image_data_url = ""
        if imgs:
            fname, raw = imgs[0]
            if not raw:
                raise ValueError("附带图片为空，请更换图片")
            if len(raw) > self.settings.max_chat_image_bytes:
                raise ValueError("附带图片不能超过 10MB")
            try:
                VisionService.decode_image_bytes(raw)
            except Exception as exc:
                raise ValueError("图片无法读取或格式损坏，请更换图片") from exc
            image_name = os.path.basename(fname or "suspect.jpg")
            ext = Path(image_name).suffix.lower()
            mime = "image/png" if ext == ".png" else "image/jpeg"
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                ext = ".jpg"
            stored = self.settings.uploads_dir / f"agent_{actor.id}_{uuid4().hex[:10]}{ext}"
            stored.write_bytes(raw)
            image_rel = str(stored.relative_to(self.settings.data_dir)).replace("\\", "/")
            image_data_url = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"

        api_base, api_key, model_name, system_prompt = self._load_active_llm_config()
        if not api_base or not api_key or not model_name:
            raise RuntimeError("大模型尚未配置完整，请联系管理员在「大模型配置」中填写服务地址、密钥与模型名")

        # 组装 OpenAI 兼容多模态/纯文本消息（附带当前账号近期未清空上下文）
        with self.db.read_session() as db:
            recent = db.scalars(
                select(AgentMessage)
                .where(AgentMessage.user_id == actor.id, AgentMessage.cleared == False)  # noqa: E712
                .order_by(AgentMessage.created_at.desc())
                .limit(6)
            ).all()
        recent = list(reversed(recent))

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for prev in recent:
            messages.append({"role": prev.role, "content": prev.content})

        if image_data_url:
            user_content: Any = [
                {"type": "text", "text": text or "请结合该抓拍/照片进行缉私研判辅助说明。"},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ]
        else:
            user_content = text
        messages.append({"role": "user", "content": user_content})

        endpoint = api_base if api_base.endswith("/chat/completions") else f"{api_base}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": model_name,
            "messages": messages,
            "temperature": 0.3,
        }

        try:
            if self._llm_transport is not None:
                resp_json = self._llm_transport(endpoint, headers, body)
            else:
                with httpx.Client(timeout=60.0) as client:
                    resp = client.post(endpoint, headers=headers, json=body)
                if resp.status_code >= 400:
                    raise RuntimeError(f"大模型服务返回异常状态码 {resp.status_code}")
                resp_json = resp.json()
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"大模型服务连接失败或超时：{exc}") from exc

        answer = ""
        try:
            choices = resp_json.get("choices") or []
            if choices:
                msg_obj = choices[0].get("message") or {}
                content_val = msg_obj.get("content", "")
                if isinstance(content_val, list):
                    answer = "".join(
                        part.get("text", "") for part in content_val if isinstance(part, dict)
                    ).strip()
                else:
                    answer = str(content_val).strip()
        except Exception:
            answer = ""
        if not answer:
            raise RuntimeError("大模型未返回有效研判内容，请稍后重试")

        # FR-07 规则 4：强制附带人工核验提示
        if "人工核验" not in answer:
            answer = f"{answer}\n\n{MANDATORY_DISCLAIMER}"

        ts = now_ts()
        with self.db.session() as db:
            u_msg = AgentMessage(
                user_id=actor.id,
                role="user",
                content=text or "（图像研判）",
                image_path=image_rel,
                image_name=image_name,
                created_at=ts,
            )
            a_msg = AgentMessage(
                user_id=actor.id,
                role="assistant",
                content=answer,
                created_at=ts + 0.001,
            )
            db.add(u_msg)
            db.add(a_msg)
            db.flush()
            return {
                "user_message": self._serialize(u_msg),
                "assistant_message": self._serialize(a_msg),
                "model_name": model_name,
            }
