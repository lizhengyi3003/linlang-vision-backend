"""实时连接中心与分频道在线状态服务（桥接 FastAPI 与 Tornado WebSocket）。"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import delete, select

from app.models.database import DatabaseManager
from app.models.entities import ChannelPresence, now_ts

BUSINESS_CHANNELS = ("office", "screening", "flow")
ALL_WS_CHANNELS = ("office", "screening", "flow", "big_screen", "camera")


@dataclass
class ConnectedClient:
    handler: Any
    channel: str
    user_id: int
    username: str
    role: str
    loop: asyncio.AbstractEventLoop | None = None


class PresenceHub:
    """管理 Tornado WebSocket 连接、按频道去重在线人数与实时广播。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self._lock = threading.RLock()
        self._clients: dict[str, set[Any]] = defaultdict(set)
        self._meta: dict[Any, ConnectedClient] = {}
        self._user_handlers: dict[int, set[Any]] = defaultdict(set)
        self._metrics_provider: Callable[[], dict[str, Any]] | None = None
        self._live_subscribers: dict[str, tuple[int, queue.Queue[dict[str, Any]]]] = {}

    def subscribe_live(self, user_id: int, *, capacity: int = 16) -> tuple[str, queue.Queue[dict[str, Any]]]:
        if capacity < 1 or capacity > 32:
            raise ValueError("live subscription capacity must be 1..32")
        token = __import__("secrets").token_urlsafe(18)
        channel: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=capacity)
        with self._lock:
            if len(self._live_subscribers) >= 256:
                raise RuntimeError("live subscriber limit reached")
            self._live_subscribers[token] = (user_id, channel)
        return token, channel

    def unsubscribe_live(self, token: str) -> bool:
        with self._lock:
            return self._live_subscribers.pop(token, None) is not None

    def live_subscription_active(self, token: str, user_id: int, channel: queue.Queue) -> bool:
        with self._lock:
            entry = self._live_subscribers.get(token)
            return entry is not None and entry[0] == user_id and entry[1] is channel

    def publish_live_event(self, event: dict[str, Any]) -> int:
        with self._lock:
            subscribers = [channel for _, channel in self._live_subscribers.values()]
        sent = 0
        for channel in subscribers:
            try:
                channel.put_nowait(event)
                sent += 1
            except queue.Full:
                # The endpoint is snapshot-only, not a replay log. Replace a stale queue
                # with a reset signal so consumers fetch a fresh HTTP snapshot.
                try:
                    while True:
                        channel.get_nowait()
                except queue.Empty:
                    pass
                try:
                    channel.put_nowait({"event": "reset-required"})
                except queue.Full:
                    pass
        return sent

    def revoke_live_user(self, user_id: int, reason: str) -> int:
        with self._lock:
            channels = [(token, channel) for token, (owner, channel) in self._live_subscribers.items()
                        if owner == user_id]
            # Revocation is terminal even if a pending notification or queue
            # overflow wins the race with the wake-up message below.
            for token, _ in channels:
                del self._live_subscribers[token]
        for _, channel in channels:
            try:
                channel.put_nowait({"event": "revoked", "reason": reason[:160]})
            except queue.Full:
                pass  # A full queue already wakes the reader.
        return len(channels)

    def set_metrics_provider(self, provider: Callable[[], dict[str, Any]]) -> None:
        self._metrics_provider = provider

    def register(
        self,
        handler: Any,
        *,
        channel: str,
        user_id: int,
        username: str,
        role: str,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> bool:
        """注册连接；返回该用户是否首次进入该频道（用于触发「某某加入了群聊」）。"""
        if channel not in ALL_WS_CHANNELS:
            raise ValueError(f"Unsupported channel: {channel}")
        with self._lock:
            was_in_channel = any(
                self._meta[h].user_id == user_id
                for h in self._clients[channel]
                if h in self._meta
            )
            client = ConnectedClient(
                handler=handler,
                channel=channel,
                user_id=user_id,
                username=username,
                role=role,
                loop=loop,
            )
            self._clients[channel].add(handler)
            self._meta[handler] = client
            self._user_handlers[user_id].add(handler)

        if channel in BUSINESS_CHANNELS and not was_in_channel:
            self._sync_db_join(channel, user_id)
        return not was_in_channel

    def unregister(self, handler: Any) -> ConnectedClient | None:
        with self._lock:
            meta = self._meta.pop(handler, None)
            if meta is None:
                return None
            self._clients[meta.channel].discard(handler)
            self._user_handlers[meta.user_id].discard(handler)
            still_in_channel = any(
                self._meta[h].user_id == meta.user_id
                for h in self._clients[meta.channel]
                if h in self._meta
            )
        if meta.channel in BUSINESS_CHANNELS and not still_in_channel:
            self._sync_db_leave(meta.channel, meta.user_id)
        return meta

    def _sync_db_join(self, channel: str, user_id: int) -> None:
        try:
            with self.db.session() as db:
                row = db.scalar(
                    select(ChannelPresence).where(
                        ChannelPresence.channel == channel,
                        ChannelPresence.user_id == user_id,
                    )
                )
                ts = now_ts()
                if row is None:
                    db.add(ChannelPresence(channel=channel, user_id=user_id, joined_at=ts, last_seen_at=ts))
                else:
                    row.last_seen_at = ts
        except Exception:
            pass

    def _sync_db_leave(self, channel: str, user_id: int) -> None:
        try:
            with self.db.session() as db:
                db.execute(
                    delete(ChannelPresence).where(
                        ChannelPresence.channel == channel,
                        ChannelPresence.user_id == user_id,
                    )
                )
        except Exception:
            pass

    def _clear_db_user(self, user_id: int) -> None:
        try:
            with self.db.session() as db:
                db.execute(delete(ChannelPresence).where(ChannelPresence.user_id == user_id))
        except Exception:
            pass

    def online_snapshot(self) -> dict[str, Any]:
        """返回各频道去重在线名单与跨频道去重总在线名单。"""
        with self._lock:
            per_channel: dict[str, dict[int, dict[str, Any]]] = {ch: {} for ch in BUSINESS_CHANNELS}
            unique_users: dict[int, dict[str, Any]] = {}
            for ch in BUSINESS_CHANNELS:
                for h in list(self._clients[ch]):
                    meta = self._meta.get(h)
                    if meta is None:
                        continue
                    info = {"id": meta.user_id, "username": meta.username, "role": meta.role}
                    per_channel[ch][meta.user_id] = info
                    if meta.user_id not in unique_users:
                        unique_users[meta.user_id] = {**info, "channels": [ch]}
                    elif ch not in unique_users[meta.user_id]["channels"]:
                        unique_users[meta.user_id]["channels"].append(ch)
            return {
                "total_online": len(unique_users),
                "by_channel": {
                    "office": len(per_channel["office"]),
                    "screening": len(per_channel["screening"]),
                    "flow": len(per_channel["flow"]),
                },
                "channel_users": {
                    ch: sorted(users.values(), key=lambda x: x["username"])
                    for ch, users in per_channel.items()
                },
                "online_officers": sorted(unique_users.values(), key=lambda x: x["username"]),
            }

    @staticmethod
    def _send_to_client(client: ConnectedClient, payload_text: str) -> None:
        def _do_write() -> None:
            try:
                if getattr(client.handler, "ws_connection", None) is not None:
                    client.handler.write_message(payload_text)
                elif hasattr(client.handler, "send_text_sync"):
                    client.handler.send_text_sync(payload_text)
            except Exception:
                pass

        if client.loop is not None and not client.loop.is_closed():
            try:
                client.loop.call_soon_threadsafe(_do_write)
                return
            except RuntimeError:
                pass
        _do_write()

    def broadcast(self, channel: str, message: dict[str, Any]) -> int:
        payload_text = json.dumps(message, ensure_ascii=False)
        with self._lock:
            targets = [self._meta[h] for h in list(self._clients[channel]) if h in self._meta]
        for client in targets:
            self._send_to_client(client, payload_text)
        return len(targets)

    def broadcast_presence(self) -> None:
        snapshot = self.online_snapshot()
        self.broadcast("office", {"type": "presence", "data": snapshot})
        self.broadcast("big_screen", {"type": "presence", "data": snapshot})
        self.broadcast_metrics()

    def broadcast_metrics(self) -> None:
        if self._metrics_provider is None:
            return
        try:
            metrics = self._metrics_provider()
        except Exception:
            return
        self.broadcast("big_screen", {"type": "metrics", "data": metrics})

    def broadcast_office_message(self, message_dict: dict[str, Any]) -> None:
        self.broadcast("office", {"type": "chat_message", "data": message_dict})
        self.broadcast_metrics()

    def broadcast_screening_frame(self, payload: dict[str, Any]) -> None:
        self.broadcast("screening", {"type": "screening_frame", "data": payload})

    def broadcast_flow_frame(self, payload: dict[str, Any]) -> None:
        self.broadcast("flow", {"type": "flow_frame", "data": payload})

    def force_disconnect_user(self, user_id: int, reason: str = "账号已被管理员禁用，会话已强制结束") -> int:
        """FR-01/FR-10：禁用账号时立即踢出全部在线频道并关闭 WebSocket。"""
        with self._lock:
            handlers = list(self._user_handlers.get(user_id, set()))
            clients = [self._meta[h] for h in handlers if h in self._meta]
            for h in handlers:
                meta = self._meta.pop(h, None)
                if meta is not None:
                    self._clients[meta.channel].discard(h)
            self._user_handlers.pop(user_id, None)

        self._clear_db_user(user_id)
        self.revoke_live_user(user_id, reason)
        notice = json.dumps({"type": "force_logout", "reason": reason}, ensure_ascii=False)
        for client in clients:
            # Stop any resource owned by the connection before scheduling the
            # socket close.  CameraIngestWebSocketHandler owns a live task;
            # waiting for Tornado's later on_close callback leaves a window in
            # which the task is still observable as running after revocation.
            # This method only changes the task state and is safe to call from
            # the revocation thread; actual socket I/O remains on the handler's
            # event loop below.
            try:
                stop_owned = getattr(client.handler, "stop_owned_task_sync", None)
                if stop_owned is not None:
                    stop_owned()
            except Exception:
                pass

            def _close_client(c: ConnectedClient = client) -> None:
                try:
                    if hasattr(c.handler, "force_close_sync"):
                        c.handler.force_close_sync(notice)
                    elif getattr(c.handler, "ws_connection", None) is not None:
                        c.handler.write_message(notice)
                        c.handler.close(code=4003, reason="account_disabled")
                except Exception:
                    pass

            if client.loop is not None and not client.loop.is_closed():
                try:
                    client.loop.call_soon_threadsafe(_close_client)
                    continue
                except RuntimeError:
                    pass
            _close_client()

        self.broadcast_presence()
        return len(clients)
