"""Tornado WebSocket 实时推送处理器（第 6 节实时通信与第 8 节技术约束）。"""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import tornado.web
import tornado.websocket

from app.services.security_service import AuthUser, SESSION_COOKIE

if TYPE_CHECKING:
    from app.application import AppContainer


def allowed_ws_origin(origin: str, settings: object) -> bool:
    """Allow configured public origins, or loopback-only local development."""
    if not origin:
        return False
    try:
        parsed = urlsplit(origin.strip().rstrip("/"))
    except ValueError:
        return False
    if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        return False
    normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    configured = getattr(settings, "app_origins", ())
    if configured:
        return normalized in configured
    return parsed.hostname in {"127.0.0.1", "localhost", "::1"}


class BaseAuthWebSocketHandler(tornado.websocket.WebSocketHandler):
    """通用鉴权 Tornado WebSocket 基类：验证有效启用会话并注册到 PresenceHub。"""

    channel_name: str = ""

    def initialize(self, container: "AppContainer") -> None:
        self.container = container
        self.auth_user: AuthUser | None = None

    def check_origin(self, origin: str) -> bool:
        return allowed_ws_origin(origin, self.container.settings)

    def prepare(self) -> None:
        # Tornado otherwise permits non-browser requests with no Origin.
        if self.container.settings.public_mode and not self.check_origin(self.request.headers.get("Origin", "")):
            raise tornado.web.HTTPError(403, reason="WebSocket origin is not allowed")

    def _resolve_token(self) -> str | None:
        if self.container.settings.ws_token_query_enabled:
            token = self.get_argument("token", default="")
            if token:
                return token
        cookie = self.get_cookie(SESSION_COOKIE)
        if cookie:
            return cookie
        return None

    def open(self) -> None:
        token = self._resolve_token()
        user = self.container.security.get_user_by_token(token)
        if user is None:
            self.write_message(json.dumps({"type": "error", "detail": "未登录或账号已禁用"}, ensure_ascii=False))
            self.close(code=4001, reason="unauthorized")
            return
        self.auth_user = user
        loop = asyncio.get_running_loop()
        first_join = self.container.presence.register(
            self,
            channel=self.channel_name,
            user_id=user.id,
            username=user.username,
            role=user.role,
            loop=loop,
        )
        self.on_authenticated_open(user, first_join)

    def on_authenticated_open(self, user: AuthUser, first_join: bool) -> None:
        self.container.presence.broadcast_presence()

    def on_close(self) -> None:
        removed = self.container.presence.unregister(self)
        if removed is not None:
            self.container.presence.broadcast_presence()


class OfficeWebSocketHandler(BaseAuthWebSocketHandler):
    """FR-06 缉私办通实时 WebSocket：收发文本/表情、在线列表与入群系统提示。"""

    channel_name = "office"

    def on_authenticated_open(self, user: AuthUser, first_join: bool) -> None:
        # 先下发当前在线快照
        self.write_message(json.dumps({
            "type": "presence",
            "data": self.container.presence.online_snapshot(),
        }, ensure_ascii=False))
        # FR-06 规则 5：首次进入群聊出现「某某加入了群聊」系统提示
        if first_join:
            self.container.office.record_join_notice(user.id, user.username, user.role)
        self.container.presence.broadcast_presence()

    def on_message(self, message: str) -> None:
        if self.auth_user is None:
            return
        # 每次发言前实时校验账号仍启用且会话未撤销
        fresh_user = self.container.security.get_user_by_token(self.auth_user.session_token)
        if fresh_user is None:
            self.write_message(json.dumps({"type": "force_logout", "reason": "会话已失效或账号已禁用"}, ensure_ascii=False))
            self.close(code=4003, reason="account_disabled")
            return
        try:
            data = json.loads(message)
        except Exception:
            return
        action = data.get("type", "")
        if action == "ping":
            self.write_message(json.dumps({"type": "pong"}, ensure_ascii=False))
            return
        if action in ("text", "emoji"):
            try:
                self.container.office.send_text_or_emoji(
                    fresh_user,
                    msg_type=action,
                    content=str(data.get("content", "")),
                )
            except ValueError as exc:
                self.write_message(json.dumps({"type": "error", "detail": str(exc)}, ensure_ascii=False))


class ScreeningWebSocketHandler(BaseAuthWebSocketHandler):
    """FR-03 智能筛查在线频道 + 实时画面与检测框推送。"""

    channel_name = "screening"

    def on_authenticated_open(self, user: AuthUser, first_join: bool) -> None:
        self.write_message(json.dumps({
            "type": "model_status",
            "data": self.container.vision.model_status_summary(),
        }, ensure_ascii=False))
        self.container.presence.broadcast_presence()

    def on_message(self, message: str) -> None:
        if message == "ping":
            self.write_message(json.dumps({"type": "pong"}))


class FlowWebSocketHandler(BaseAuthWebSocketHandler):
    """FR-04 人流统计在线频道 + 实时人脸框/嫌疑人框/在场人数与时段人流量推送。"""

    channel_name = "flow"

    def on_authenticated_open(self, user: AuthUser, first_join: bool) -> None:
        self.write_message(json.dumps({
            "type": "flow_status",
            "data": {
                "models": self.container.vision.model_status_summary(),
                "latest_session": self.container.flow.latest_session(),
            },
        }, ensure_ascii=False))
        self.container.presence.broadcast_presence()

    def on_message(self, message: str) -> None:
        if message == "ping":
            self.write_message(json.dumps({"type": "pong"}))


class BigScreenWebSocketHandler(BaseAuthWebSocketHandler):
    """FR-08 数智指挥大屏实时指标推送通道。"""

    channel_name = "big_screen"

    def on_authenticated_open(self, user: AuthUser, first_join: bool) -> None:
        metrics = self.container.metrics.build_metrics()
        self.write_message(json.dumps({"type": "metrics", "data": metrics}, ensure_ascii=False))

    def on_message(self, message: str) -> None:
        try:
            data = json.loads(message)
        except Exception:
            data = {}
        if data.get("type") in ("refresh", "ping"):
            metrics = self.container.metrics.build_metrics()
            self.write_message(json.dumps({"type": "metrics", "data": metrics}, ensure_ascii=False))
