"""FR-08 数智指挥大屏 & FR-09 管理端概览实时指标聚合服务。"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy import func, select

from app.models.database import DatabaseManager
from app.models.entities import (
    FlowSession,
    OfficeMessage,
    ScreeningItem,
    ScreeningTask,
    User,
)
from app.services.presence_service import PresenceHub

TASK_TYPES = ("static_image", "video_file", "lan_camera", "camera_flow_alert")
BUSINESS_MSG_TYPES = ("text", "image", "emoji", "alert")


class MetricsService:
    def __init__(self, db: DatabaseManager, presence: PresenceHub) -> None:
        self.db = db
        self.presence = presence

    def build_metrics(self) -> dict[str, Any]:
        now = time.time()
        cutoff_24h = now - 86400.0
        online = self.presence.online_snapshot()

        with self.db.read_session() as db:
            # 1. 账号统计（严格满足 total == enabled + disabled == admin + officer）
            users = db.scalars(select(User)).all()
            total_users = len(users)
            enabled_users = sum(1 for u in users if u.enabled)
            disabled_users = total_users - enabled_users
            admin_users = sum(1 for u in users if u.role == "admin")
            officer_users = sum(1 for u in users if u.role == "officer")

            # 2. 四类筛查任务分布（四类之和严格等于筛查任务总数）
            task_rows = db.execute(
                select(ScreeningTask.task_type, func.count(ScreeningTask.id)).group_by(ScreeningTask.task_type)
            ).all()
            task_dist = {t: 0 for t in TASK_TYPES}
            for t_type, cnt in task_rows:
                if t_type in task_dist:
                    task_dist[t_type] = int(cnt)
            total_tasks = sum(task_dist.values())

            # 3. 命中统计（严格区分：筛查任务命中、摄像头人流告警、人流检测累计人次三项分列不相加）
            hit_rows = db.execute(
                select(ScreeningTask.task_type, func.count(ScreeningItem.id))
                .join(ScreeningTask, ScreeningItem.task_id == ScreeningTask.id)
                .where(ScreeningItem.status == "hit")
                .group_by(ScreeningTask.task_type)
            ).all()
            hits_by_type = {t: 0 for t in TASK_TYPES}
            for t_type, cnt in hit_rows:
                if t_type in hits_by_type:
                    hits_by_type[t_type] = int(cnt)

            screening_task_hits = (
                hits_by_type["static_image"]
                + hits_by_type["video_file"]
                + hits_by_type["lan_camera"]
            )
            camera_flow_alerts = hits_by_type["camera_flow_alert"]
            total_suspect_hits = screening_task_hits + camera_flow_alerts

            hits_24h = int(
                db.scalar(
                    select(func.count(ScreeningItem.id)).where(
                        ScreeningItem.status == "hit",
                        ScreeningItem.created_at >= cutoff_24h,
                    )
                )
                or 0
            )

            flow_cumulative_entries = int(
                db.scalar(select(func.coalesce(func.sum(FlowSession.total_entries), 0))) or 0
            )

            # 4. 办通消息构成（四类之和严格等于累计消息量，不含 system 提示）
            msg_rows = db.execute(
                select(OfficeMessage.msg_type, func.count(OfficeMessage.id))
                .where(OfficeMessage.msg_type.in_(BUSINESS_MSG_TYPES))
                .group_by(OfficeMessage.msg_type)
            ).all()
            msg_dist = {m: 0 for m in BUSINESS_MSG_TYPES}
            for m_type, cnt in msg_rows:
                if m_type in msg_dist:
                    msg_dist[m_type] = int(cnt)
            total_messages = sum(msg_dist.values())

            messages_24h = int(
                db.scalar(
                    select(func.count(OfficeMessage.id)).where(
                        OfficeMessage.msg_type.in_(BUSINESS_MSG_TYPES),
                        OfficeMessage.created_at >= cutoff_24h,
                    )
                )
                or 0
            )

        return {
            "updated_at": now,
            "system_status": "normal",
            "hits": {
                "total": total_suspect_hits,
                "last_24h": hits_24h,
                # FR-08 规则 6：三项分列，绝不把人流累计人次加到命中总数中
                "composition": {
                    "screening_task_hits": screening_task_hits,
                    "camera_flow_alerts": camera_flow_alerts,
                    "flow_cumulative_entries": flow_cumulative_entries,
                },
            },
            "tasks": {
                "total": total_tasks,
                "distribution": task_dist,
            },
            "messages": {
                "total": total_messages,
                "last_24h": messages_24h,
                "composition": msg_dist,
            },
            "online": online,
            "accounts": {
                "total": total_users,
                "enabled": enabled_users,
                "disabled": disabled_users,
                "admin": admin_users,
                "officer": officer_users,
            },
        }
