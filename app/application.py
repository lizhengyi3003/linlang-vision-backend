"""应用装配模块：统一构建 FastAPI（REST/页面）与 Tornado（WebSocket 实时推送）并共享服务容器。"""
from __future__ import annotations

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import tornado.httpserver
import tornado.web
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.config import AppSettings, load_settings
from app.controllers import (
    account_compat_controller,
    admin_controller,
    agent_controller,
    auth_controller,
    flow_controller,
    live_controller,
    office_controller,
    personnel_controller,
    screen_controller,
    screening_controller,
)
from app.controllers.ws_handlers import (
    BigScreenWebSocketHandler,
    FlowWebSocketHandler,
    OfficeWebSocketHandler,
    ScreeningWebSocketHandler,
)
from app.models.database import DatabaseManager
from app.services.admin_service import AdminService
from app.services.agent_service import AgentService
from app.services.flow_service import FlowService
from app.services.metrics_service import MetricsService
from app.services.live_service import LiveService
from app.services.office_service import OfficeService
from app.services.presence_service import PresenceHub
from app.services.screening_service import ScreeningService
from app.services.security_service import SecurityService
from app.services.vision_service import VisionService


@dataclass
class AppContainer:
    settings: AppSettings
    db: DatabaseManager
    security: SecurityService
    presence: PresenceHub
    vision: VisionService
    office: OfficeService
    screening: ScreeningService
    live: LiveService
    flow: FlowService
    agent: AgentService
    metrics: MetricsService
    admin: AdminService
    templates: Jinja2Templates

    def shutdown(self) -> None:
        self.screening.stop_all()
        self.flow.stop_all()
        self.live.close()
        self.db.dispose()


def create_container(data_dir_override: str | Path | None = None) -> AppContainer:
    settings = load_settings(data_dir_override=data_dir_override)
    db = DatabaseManager(settings)
    security = SecurityService(settings, db)
    db.init_db(security.hash_password, security.encrypt_secret)

    presence = PresenceHub(db)
    vision = VisionService(settings, db)
    office = OfficeService(settings, db, presence)
    screening = ScreeningService(settings, db, vision, presence, office)
    live = LiveService(settings, db, presence)
    screening.set_live_service(live)
    live.bind_screening(screening)
    flow = FlowService(settings, db, vision, presence)
    agent = AgentService(settings, db, security)
    metrics = MetricsService(db, presence)
    presence.set_metrics_provider(metrics.build_metrics)
    admin = AdminService(settings, db, security, presence, office, vision)
    templates = Jinja2Templates(directory=str(settings.templates_dir))

    return AppContainer(
        settings=settings,
        db=db,
        security=security,
        presence=presence,
        vision=vision,
        office=office,
        screening=screening,
        live=live,
        flow=flow,
        agent=agent,
        metrics=metrics,
        admin=admin,
        templates=templates,
    )


def create_fastapi_app(container: AppContainer | None = None) -> FastAPI:
    owned_container = container is None
    app_container = container or create_container()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if owned_container:
                app_container.shutdown()

    fastapi_app = FastAPI(
        title="海关缉私嫌疑人筛查综合系统",
        version=app_container.settings.workbench_version,
        lifespan=lifespan,
    )
    fastapi_app.state.container = app_container

    @fastapi_app.middleware("http")
    async def security_headers(request, call_next):
        request.state.csp_nonce = secrets.token_urlsafe(18)
        response = await call_next(request)
        if response.headers.get("content-type", "").lower().startswith("text/html"):
            nonce = request.state.csp_nonce
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "connect-src 'self' ws: wss:; "
                "font-src 'self' data:; object-src 'none'; "
                "base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
            )
        return response

    fastapi_app.mount(
        "/static",
        StaticFiles(directory=str(app_container.settings.static_dir)),
        name="static",
    )

    for router in (
        auth_controller.router,
        account_compat_controller.router,
        screening_controller.router,
        flow_controller.router,
        office_controller.router,
        agent_controller.router,
        screen_controller.router,
        admin_controller.router,
        personnel_controller.router,
        live_controller.router,
    ):
        fastapi_app.include_router(router)

    @fastapi_app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "release": os.getenv("APP_RELEASE_SHA", "unknown"),
            "system_name": app_container.admin.get_system_config()["system_name"],
            "ws_port": app_container.settings.ws_port,
            "models": app_container.vision.model_status_summary(),
        }

    return fastapi_app


def create_tornado_app(container: AppContainer) -> tornado.web.Application:
    return tornado.web.Application([
        (r"/ws/cameras/laptop/ingest", live_controller.CameraIngestWebSocketHandler, {"container": container}),
        (r"/ws/office", OfficeWebSocketHandler, {"container": container}),
        (r"/ws/screening", ScreeningWebSocketHandler, {"container": container}),
        (r"/ws/flow", FlowWebSocketHandler, {"container": container}),
        (r"/ws/big-screen", BigScreenWebSocketHandler, {"container": container}),
    ], websocket_max_message_size=2 * 1024 * 1024)


async def run_servers(container: AppContainer | None = None) -> None:
    """在同一 asyncio 事件循环中同时启动 FastAPI(HTTP) 与 Tornado(WebSocket)。"""
    app_container = container or create_container()
    fastapi_app = create_fastapi_app(app_container)
    tornado_app = create_tornado_app(app_container)

    ws_server = tornado.httpserver.HTTPServer(tornado_app)
    ws_server.listen(app_container.settings.ws_port, address=app_container.settings.host)

    # FR-08：分钟级周期推送大屏指标（默认 30 秒心跳 + 变更即时推）
    async def _periodic_metrics_push() -> None:
        while True:
            await asyncio.sleep(30)
            app_container.presence.broadcast_metrics()

    heartbeat_task = asyncio.create_task(_periodic_metrics_push())

    uv_config = uvicorn.Config(
        app=fastapi_app,
        host=app_container.settings.host,
        port=app_container.settings.port,
        log_level="info",
    )
    uv_server = uvicorn.Server(uv_config)

    print(
        f"[海关缉私嫌疑人筛查综合系统] 启动完成：\n"
        f"  工作台入口:     http://{app_container.settings.host}:{app_container.settings.port}/\n"
        f"  合规管理端入口: http://{app_container.settings.host}:{app_container.settings.port}/admin\n"
        f"  数智大屏入口:   http://{app_container.settings.host}:{app_container.settings.port}/big-screen\n"
        f"  Tornado WS:     ws://{app_container.settings.host}:{app_container.settings.ws_port}/ws/{{office,screening,flow,big-screen}}"
    )
    try:
        await uv_server.serve()
    finally:
        heartbeat_task.cancel()
        ws_server.stop()
        app_container.shutdown()
